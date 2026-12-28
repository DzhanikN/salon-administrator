import secrets
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app import maintenance
from app.modules.delivery.providers import content
from app.modules.subscriptions import alerts
from tests.owner_support import API, REGISTER, admin, client, create
from tests.test_bookings import pytestmark, salon
from tests.test_bots import providers
from tests.test_calendar import c
from tests.test_catalog import Catalog
from tests.test_guest import parallel
from tests.test_notifications import at, prepare
from tests.test_platform import operator, plan, post


def due(admin, slug, days):
    with admin.begin() as db:
        cid = db.scalar(text("SELECT resolve_company(:slug)"), dict(slug=slug))
        end = db.scalar(text("""
            UPDATE trial SET ends_at=now()+make_interval(days=>:days)
            WHERE company_id=:cid RETURNING ends_at
        """), dict(cid=cid, days=days))
        db.execute(text("""
            UPDATE subscription_outbox SET ends_at=:end, due_at=:end-days*interval '24 hours'
            WHERE company_id=:cid
        """), dict(cid=cid, end=end))


def cycle(client, stop=None):
    state = client.app.state
    return maintenance.serve(state.engine, state.delivery, state.bots, stop or Event(), once=True)


@pytest.mark.parametrize("days", [7, 1])
def test_parallel_restart(client, admin, days):
    slug, credentials = create(client)
    due(admin, slug, days)
    stopped = Event()
    stopped.set()
    assert cycle(client, stopped) == 0
    assert len(client.app.state.mail.messages) == 1
    assert parallel(lambda: cycle(client), lambda: cycle(client)) == [0, 0]
    assert cycle(client) == 0
    mail = client.app.state.mail.messages
    assert len(mail) == 2 and mail[-1].purpose == "subscription"
    recipient, title, body = content(mail[-1])
    assert recipient == credentials["email"] and slug in body and "UTC" in body


def test_new_tenant_and_failure(client, admin, monkeypatch):
    first, _ = create(client)
    state = client.app.state
    stop = Event()
    seen = []
    original = maintenance.bookings.run

    def process(engine, slug, limit):
        seen.append(slug)
        if slug == first:
            if len(seen) == 1:
                second, _ = create(client)
                due(admin, second, 1)
            raise RuntimeError
        return original(engine, slug, limit)

    monkeypatch.setattr(maintenance.bookings, "run", process)
    send = state.delivery.send

    def halt(channel, message):
        if getattr(message, "purpose", None) == "subscription":
            stop.set()
            return "uncertain"
        return send(channel, message)

    monkeypatch.setattr(state.delivery, "send", halt)
    # Ограничиваем число обходов также при регрессии обнаружения.
    wait = stop.wait
    monkeypatch.setattr(stop, "wait", lambda seconds: stop.set() if len(seen) > 4 else wait(seconds))
    assert maintenance.serve(state.engine, state.delivery, None, stop, delay=0) == 1
    assert len(set(seen)) == 2
    monkeypatch.setattr(maintenance.bookings, "run", original)
    monkeypatch.setattr(state.delivery, "send", send)
    assert cycle(client) == 0
    assert len(state.mail.messages) == 2
    with admin.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM contact_delivery "
                              "WHERE kind='subscription' AND state='uncertain'")) == 1


def test_renew_after_enqueue(client, admin, operator):
    company = Catalog(client)
    slug = company.public["Host"].split(".")[0]
    due(admin, slug, 7)
    state = client.app.state
    alerts.run(state.engine, state.delivery, slug)
    path = f"companies/{company.cid}/subscriptions"
    assert post(client, operator, path, plan(client, operator)).status_code == 201
    assert cycle(client) == 0
    with admin.begin() as db:
        assert db.scalar(text("SELECT state FROM contact_delivery "
                              "WHERE company_id=:id AND kind='subscription'"),
                         dict(id=company.cid)) == "cancelled"
    assert len(state.mail.messages) == 1


def test_reminders_after_expiry(salon, providers, admin, monkeypatch):
    chat, _, fake = prepare(salon, providers, admin)
    chat.review()
    chat.click("Подтвердить")
    for _ in range(2):
        assert cycle(salon.http) == 0
    assert any("Подтверждена" in msg for _, _, msg in fake.sent)
    fake.sent.clear()
    with admin.begin() as db:
        db.execute(text("UPDATE trial SET ends_at=now() WHERE company_id=:id"), dict(id=salon.cid))
    at(monkeypatch, 2)
    assert cycle(salon.http) == cycle(salon.http) == 0
    assert len(fake.sent) == 1 and "Напоминание" in fake.sent[0][-1]


def test_cleanup(client, admin):
    company = Catalog(client)
    engine = client.app.state.engine
    key = secrets.token_hex(32)
    with engine.begin() as db:
        for query in ("SELECT * FROM company", "DELETE FROM login_session", "DELETE FROM bot_rate"):
            with pytest.raises(DBAPIError) as err, db.begin_nested():
                db.execute(text(query))
            assert err.value.orig.sqlstate == "42501"
        assert not db.scalar(text("SELECT count(*) FROM subscription_outbox"))
        assert db.scalar(text("SELECT bot_slot(:key,1,60)"), dict(key=key)) == 0
    with admin.begin() as db:
        db.execute(text("UPDATE login_session SET expires_at=now() WHERE company_id=:id"),
                   dict(id=company.cid))
        for table in ("auth_attempt", "platform_attempt"):
            db.execute(text(f"INSERT INTO {table} SELECT :key||lpad(n::text,3,'0'),now(),1 "
                            "FROM generate_series(1,101)n"), dict(key=key[:-3]))
    with admin.begin() as db:
        db.execute(text("SELECT * FROM login_session WHERE company_id=:id FOR SHARE"),
                   dict(id=company.cid))
        db.execute(text("SELECT take_auth_attempt(:k)"), dict(k=key[:-3]+"001"))
        maintenance.clean(engine)
        assert db.scalar(text("SELECT count(*) FROM login_session WHERE company_id=:id"),
                         dict(id=company.cid)) == 1
        assert db.scalar(text("SELECT count(*) FROM platform_attempt WHERE bucket LIKE :k"),
                         dict(k=key[:-3]+"%")) >= 1
    maintenance.clean(engine)
    with engine.begin() as db:
        assert db.scalar(text("SELECT bot_slot(:key,1,0)"), dict(key=key)) > 0
        assert db.scalar(text("SELECT take_auth_attempt(:k)"), dict(k=key[:-3]+"001")) == 2
    with admin.begin() as db:
        assert not db.scalar(text("SELECT count(*) FROM login_session WHERE company_id=:id"),
                             dict(id=company.cid))
        db.execute(text("UPDATE bot_rate SET starts=ARRAY[now()],until=now() WHERE bucket=:key"),
                   dict(key=key))
    maintenance.clean(engine)
    with admin.begin() as db:
        assert db.execute(text("UPDATE bot_rate SET starts=ARRAY[now()-interval '1 second'] "
                               "WHERE bucket=:key"), dict(key=key)).rowcount == 1
    maintenance.clean(engine)
    with admin.begin() as db:
        assert not db.scalar(text("SELECT count(*) FROM bot_rate WHERE bucket=:key"), dict(key=key))
        db.execute(text("INSERT INTO bot_rate VALUES (:key,'{}',now())"), dict(key=key))
    with engine.begin() as db:
        assert db.scalar(text("SELECT bot_slot(:key,1,60)"), dict(key=key)) == 0
        maintenance.clean(engine)
    with engine.begin() as db:
        assert db.scalar(text("SELECT bot_slot(:key,1,0)"), dict(key=key)) > 0


def test_paging_and_registration(client, admin, monkeypatch):
    seen, cleaned = [], []
    monkeypatch.setattr(maintenance, "clean", lambda engine: cleaned.append("service"))
    monkeypatch.setattr(maintenance.contacts, "clean_delivery", lambda engine: cleaned.append("delivery"))
    prefix = uuid4().hex
    monkeypatch.setattr(maintenance.bookings, "run", lambda engine, slug, limit: seen.append(slug))
    client.app.state.delivery.inline = False
    email = f"{prefix}@example.org"
    response = client.post(API + "/registration/challenges", headers=REGISTER, json={"email": email})
    assert response.status_code == 202 and not client.app.state.mail.messages
    with admin.begin() as db:
        db.execute(text("""
            INSERT INTO company SELECT gen_random_uuid(),:prefix||n,
                CASE WHEN n=0 THEN 'disabled' ELSE 'active' END FROM generate_series(0,35)n
        """), dict(prefix=prefix))
    try:
        assert cycle(client) == 0
        assert cleaned == ["service", "delivery"]
        assert sorted(seen) == sorted(prefix+str(n) for n in range(1, 36))
        assert [mail.recipient for mail in client.app.state.mail.messages] == [email]
    finally:
        with admin.begin() as db:
            db.execute(text("DELETE FROM company WHERE slug LIKE :prefix"), dict(prefix=prefix+"%"))
