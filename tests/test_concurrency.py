"""Этап Б. Независимые соединения, один слот и медленные имитаторы."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import perf_counter, sleep
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import build_engine
from app.modules.access.models import Member
from app.modules.access.permissions import Principal
from app.modules.access.security import digest, throttle
from app.modules.bots import worker as bots
from app.modules.catalog import commands, schemas
from app.modules.companies.api import bind_company
from app.modules.delivery import worker as delivery
from tests.owner_support import admin, client
from tests.test_bookings import book, counts, pytestmark, salon
from tests.test_bot_flow import Chat
from tests.test_bots import providers
from tests.test_calendar import c
from tests.test_catalog import BRANCH, BUSINESS, SERVICE, Catalog
from tests.test_guest import ISSUE, parallel
from tests.test_platform import operator, expire, plan, post
from tests.test_notifications import prepare
from tests.test_client_account import create as visit
from tests.test_lifecycle import change
from tests.test_team import enroll


def test_catalog_race(client, monkeypatch):
    company = Catalog(client)
    key = uuid4()
    entered = Event()
    save = commands.save

    def delayed(*args):
        entered.set()
        sleep(.2)
        save(*args)

    monkeypatch.setattr(commands, "save", delayed)

    def create():
        with Session(client.app.state.engine) as db, db.begin():
            tenant = bind_company(db, UUID(company.cid))
            owner = db.scalar(select(Member).where(Member.role == "owner"))
            user = Principal(tenant, owner, None, None)
            commands.create(user, commands.Service, schemas.ServiceCreate(**SERVICE), key)
            return db.scalar(select(commands.Service.id))

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(create)
        assert entered.wait(5)
        assert create() == first.result()


def test_pool_settings():
    settings = Settings(db_pool_size=1, db_max_overflow=0, db_statement_ms=7000,
                        db_lock_ms=2000, db_idle_ms=9000)
    engine = build_engine(settings)
    try:
        assert engine.pool.size() == 1
        with engine.connect() as db:
            for name, value in (("statement_timeout", "7s"), ("lock_timeout", "2s"),
                                ("idle_in_transaction_session_timeout", "9s")):
                assert db.scalar(text(f"SHOW {name}")) == value
    finally:
        engine.dispose()


@pytest.fixture
def small(client, monkeypatch):
    state = client.app.state
    engine = build_engine(Settings(db_pool_size=1, db_max_overflow=0, db_pool_timeout=.3))
    monkeypatch.setattr(state, "engine", engine)
    yield engine
    engine.dispose()


def test_nested_attempt(small, client, admin):
    source = uuid4().hex
    req = SimpleNamespace(app=client.app, client=SimpleNamespace(host=source))
    with small.connect() as db:
        db.execute(text("SELECT 1"))
        parallel(*[lambda: throttle(req, "account-verify") for _ in range(4)])
        db.rollback()
    with admin.connect() as db:
        assert db.scalar(text("SELECT count FROM auth_attempt WHERE bucket=:key"),
                         dict(key=digest(f"account-verify:ip:{source}"))) == 4


@pytest.mark.parametrize("role", ["owner", "staff", "platform"])
def test_shared_auth(salon, operator, admin, role):
    http = salon.http
    if role == "platform":
        auth, path = operator, "/api/v1/platform/plans"
        tables = ["platform_admin", "platform_session"]
        logout = "/api/v1/platform/sessions/current"
    else:
        auth = salon.auth if role == "owner" else enroll(salon, role)[1]
        path, tables = "/api/v1/me", ["member", "login_session"]
        logout = "/api/v1/auth/sessions/current"
    with ThreadPoolExecutor(1) as pool:
        with admin.begin() as db:
            for table in tables:
                db.execute(text(f"SELECT 1 FROM {table} FOR SHARE"))
            task = pool.submit(http.get, path, headers=auth)
            concurrent = task.result(timeout=2).status_code == 200
            assert concurrent
            revoke = pool.submit(http.delete, logout, headers=auth)
            sleep(.05)
            assert not revoke.done()
        assert revoke.result(timeout=3).status_code == 204
    assert http.get(path, headers=auth).status_code == 401


@pytest.mark.parametrize("channel", ["email", "telegram"])
def test_slow_provider(salon, providers, admin, small, monkeypatch, channel):
    state = salon.http.app.state
    entered = Event()

    def slow(*args):
        entered.set()
        sleep(.45)
        return "accepted"

    if channel == "telegram":
        Chat(salon, providers, admin, channel).send("/start")
        monkeypatch.setattr(providers[channel], "reply", slow)
        run = lambda: bots.run(small, salon.slug, state.bots)
    else:
        state.delivery.inline = False
        response = salon.http.post(ISSUE, headers=salon.public,
                                   json=dict(purpose="booking", email=uuid4().hex+"@example.org"))
        assert response.status_code == 202
        monkeypatch.setattr(state.delivery, "send", slow)
        run = lambda: delivery.run(small, state.delivery, salon.slug)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(run)
        assert entered.wait(5)
        start = perf_counter()
        try:
            with small.connect() as db:
                assert db.scalar(text("SELECT 1")) == 1
        finally:
            print(channel, "wait_ms", round((perf_counter()-start)*1000, 2))
        assert not task.done()
        assert task.result() == 1
    assert run() == 0


def test_booking_while_other_company_sends(salon, providers, admin, small, monkeypatch):
    sender = Catalog(salon.http)
    assert sender.cid != salon.cid
    slug = sender.public["Host"].split(".")[0]
    state = salon.http.app.state
    assert state.engine is small
    Chat(sender, providers, admin, "telegram").send("/start")
    fake = providers["telegram"]
    reply = fake.reply
    entered, release = Event(), Event()

    def blocked_reply(*args):
        entered.set()
        if not release.wait(timeout=15):
            raise TimeoutError("Не получено разрешение завершить отправку")
        reply(*args)

    monkeypatch.setattr(fake, "reply", blocked_reply)
    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(bots.run, small, slug, state.bots)
        try:
            assert entered.wait(timeout=5)
            key = uuid4()
            created = book(salon, key=key)
            assert created.status_code == 201
            repeated = book(salon, key=key)
            assert repeated.status_code == 201 and repeated.json() == created.json()
            assert counts(admin, salon) == [1, 1, 1, 1]
            assert counts(admin, sender) == [0, 0, 0, 0]
            assert not worker.done() and not fake.sent
        finally:
            release.set()
        assert worker.result(timeout=5) == 1

    assert bots.run(small, slug, state.bots) == 0
    assert len(fake.sent) == 1
    with admin.connect() as db:
        assert db.execute(text("SELECT phase, attempts FROM bot_reply WHERE company_id=:cid"),
                          {"cid": sender.cid}).one() == ("sent", 1)
    assert counts(admin, salon) == [1, 1, 1, 1]


def test_catalog_keys_and_capacity(client, operator, admin):
    company = Catalog(client)
    expire(admin, company)
    assert post(client, operator, f"companies/{company.cid}/subscriptions",
                plan(client, operator)).status_code == 201
    ids = {}
    for kind, body in (("branches", BRANCH), ("staff", {"name": "Мастер"}),
                       ("services", SERVICE), ("offerings", ids)):
        if kind == "staff":
            body["branch_ids"] = [ids["branch_id"]]
        key = str(uuid4())

        def send(payload=body, token=key):
            return client.post(BUSINESS + kind, json=payload,
                               headers={**company.auth, "Idempotency-Key": token})

        first, second = parallel(send, send)
        assert first.status_code == second.status_code == 201
        assert first.json() == second.json()
        repeat, mismatch = parallel(send, lambda: send(dict(body, active=False)))
        assert repeat.json() == first.json()
        assert mismatch.status_code == 409 and mismatch.json()["code"] == "idempotency_mismatch"
        if kind in ("branches", "staff"):
            assert send(token=str(uuid4())).json()["code"] == "limit_reached"
        if kind != "offerings":
            field = {"branches": "branch_id", "staff": "staff_id", "services": "service_id"}[kind]
            ids[field] = first.json()["id"]


def test_cancel_after_claim(salon, providers, admin):
    _, auth, fake = prepare(salon, providers, admin)
    appointment = visit(salon, auth).json()
    state = salon.http.app.state
    ticket = bots.claim(state.engine, salon.slug, UUID(salon.cid))
    assert change(salon, appointment, owner=True).status_code == 200
    bots.deliver(state.engine, state.bots, salon.slug, UUID(salon.cid), ticket)
    assert not fake.sent
    assert bots.run(state.engine, salon.slug, state.bots) == 1
    assert len(fake.sent) == 1 and "отменена" in fake.sent[0][-1]


def test_stale_bot_result(salon, providers, admin, monkeypatch):
    state = salon.http.app.state
    Chat(salon, providers, admin, "max").send("/start")
    cid = UUID(salon.cid)
    ticket = bots.claim(state.engine, salon.slug, cid)
    calls = []

    def lost(*args):
        calls.append(1)
        with admin.begin() as db:
            db.execute(text("UPDATE bot_reply SET due_at=now() WHERE id=:key"), {"key": ticket[0]})
        assert bots.claim(state.engine, salon.slug, cid) is None

    monkeypatch.setattr(providers["max"], "reply", lost)

    def send():
        bots.deliver(state.engine, state.bots, salon.slug, cid, ticket)

    parallel(send, send)
    assert calls == [1]
    with admin.connect() as db:
        assert db.scalar(text("SELECT phase FROM bot_reply WHERE id=:key"), {"key": ticket[0]}) == "uncertain"
    assert bots.run(state.engine, salon.slug, state.bots) == 0


def test_late_sms(salon, admin, monkeypatch):
    from tests.test_contact_delivery import phone, request

    state = salon.http.app.state
    state.delivery.inline = False
    key = request(salon, phone()).json()["challenge_id"]
    calls = []

    def late(*args):
        calls.append(1)
        with admin.begin() as db:
            db.execute(text("UPDATE contact_delivery SET due_at=now() WHERE id=:key"), {"key": key})
        delivery.run(state.engine, state.delivery, salon.slug, limit=0)
        return "temporary"

    monkeypatch.setattr(state.delivery, "send", late)
    assert delivery.run(state.engine, state.delivery, salon.slug) == 1
    with admin.connect() as db:
        assert db.scalar(text("SELECT state FROM contact_delivery WHERE id=:key"), {"key": key}) == "uncertain"
    assert delivery.run(state.engine, state.delivery, salon.slug) == 0
    assert calls == [1]
