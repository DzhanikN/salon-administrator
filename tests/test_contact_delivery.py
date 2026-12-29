import secrets
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.modules.delivery import worker
from app.modules.delivery.models import Job
from tests.owner_support import admin, client, create, headers, REGISTER
from tests.test_bookings import pytestmark, salon
from tests.test_bot_flow import Chat
from tests.test_bots import providers
from tests.test_calendar import c
from tests.test_client_account import origin
from tests.test_guest import ISSUE, parallel, verify
from tests.test_platform import operator
from tests.test_team import invitation

LIMITS = "/api/v1/platform/delivery-limits"


def phone():
    return "+999" + str(secrets.randbelow(10**9)).zfill(9)


def request(c, number, **extra):
    return c.http.post(ISSUE, headers={**c.public, **extra}, json=dict(purpose="booking", phone=number))


def run(c):
    state = c.http.app.state
    return worker.run(state.engine, state.delivery, c.slug)


def job(admin, key):
    with Session(admin) as db:
        return db.get(Job, UUID(key))


def configure(c, operator, **changes):
    old = c.http.get(LIMITS, headers=operator).json()
    auth = {**operator, "Idempotency-Key": str(uuid4())}
    new = {**old, **changes}
    for _ in range(2):
        result = c.http.put(LIMITS, headers=auth, json=new)
        assert result.status_code == 200 and result.json() == new
    assert c.http.put(LIMITS, headers=auth, json=old).status_code == 409


@pytest.mark.parametrize("scope", ["sms_company", "sms_platform", "sms_number"])
def test_concurrent_budget(salon, admin, operator, scope):
    c = salon
    second, _ = create(c.http)
    c.http.app.state.delivery.inline = False
    configure(c, operator, **{scope: 1})
    number = phone()
    a, b = parallel(lambda: request(c, number),
                    lambda: request(c, number if scope == "sms_number" else phone()))
    assert sorted([a.status_code, b.status_code]) == [202, 429]
    assert "email" in next(r for r in (a, b) if r.status_code == 429).json()["message"]
    with admin.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM guest_challenge WHERE company_id=:id AND contact LIKE '+%'"),
                         {"id": c.cid}) == 1
    other = c.http.post(ISSUE, headers=headers(second), json=dict(purpose="booking", phone=number))
    assert other.status_code == (202 if scope == "sms_company" else 429)
    parallel(lambda: run(c), lambda: run(c))
    assert len(c.http.app.state.guest_channels["sms"].messages) == 1
    assert c.http.post(ISSUE, headers=c.public, json=dict(purpose="booking",
                       email=uuid4().hex + "@example.org")).status_code == 202


def test_policy_access_and_scopes(salon, operator, admin):
    c = salon
    assert c.http.get(LIMITS, headers={**c.auth, **headers("platform")}).status_code == 401
    assert c.http.get(LIMITS, headers={**operator, **c.public}).status_code == 404
    assert c.http.app.openapi()["paths"][LIMITS]["put"]["security"] == [{"PlatformBearer": []}]
    with pytest.raises(DBAPIError), c.http.app.state.engine.begin() as db:
        db.execute(text("UPDATE delivery_limits SET sms_platform=1"))
    with pytest.raises(DBAPIError), c.http.app.state.platform.begin() as db:
        db.execute(text("SELECT * FROM contact_delivery"))
    with c.http.app.state.engine.begin() as db:
        assert not db.scalar(text("SELECT count(*) FROM contact_delivery"))
    configure(c, operator, contact=1, registration_source=1)
    number = phone()
    assert request(c, number).status_code == 202
    assert c.http.post("/api/v1/client/challenges", headers=origin(c), json={"phone": number}).status_code == 429
    # Регистрация компании уже израсходовала один запрос. Смена лимита не сбрасывает счётчик.
    assert c.http.post("/api/v1/registration/challenges", headers=REGISTER,
                       json={"email": uuid4().hex + "@example.org"}).status_code == 429
    configure(c, operator, source=1)
    assert request(c, phone(), **{"X-Forwarded-For": uuid4().hex}).status_code == 429


@pytest.mark.parametrize("reason", ["expired", "used", "replaced", "attempts", "timeout"])
def test_stale(salon, admin, reason, caplog):
    c = salon
    delivery = c.http.app.state.delivery
    delivery.inline = False
    number = phone()
    key = request(c, number).json()["challenge_id"]
    row = job(admin, key)
    code = delivery.decode(row).code.get_secret_value()
    assert number.encode() not in row.payload and code.encode() not in row.payload
    if reason == "used":
        assert verify(c.http, c.slug, dict(challenge_id=key, code=code, purpose="booking")).status_code == 200
    elif reason == "replaced":
        assert request(c, number).status_code == 202
    else:
        with admin.begin() as db:
            if reason == "timeout":
                db.execute(text("UPDATE contact_delivery SET expires_at=now() WHERE id=:key"), {"key": key})
            else:
                clause = "attempts=5" if reason == "attempts" else "expires_at=now()"
                db.execute(text(f"UPDATE guest_challenge SET {clause} WHERE id=:key"), {"key": key})
    run(c)
    assert all(str(msg.challenge_id) != key for msg in delivery.channels["sms"].messages)
    row = job(admin, key)
    assert row.payload is None and row.state == "cancelled"
    assert code not in caplog.text and number not in caplog.text


@pytest.mark.parametrize("outcome,expected,total", [
    ("temporary", "failed", 3), ("uncertain", "uncertain", 1), ("failed", "failed", 1),
    ("crash", "uncertain", 0), ("exception", "uncertain", 1),
])
def test_failures(salon, admin, monkeypatch, caplog, outcome, expected, total):
    delivery = salon.http.app.state.delivery
    delivery.inline = False
    sent = []
    secret = secrets.token_urlsafe()

    def send(channel, message):
        sent.append(message.challenge_id)
        if outcome == "exception":
            raise TimeoutError(secret)
        return outcome

    monkeypatch.setattr(delivery, "send", send)
    key = request(salon, phone()).json()["challenge_id"]
    if outcome == "crash":
        with admin.begin() as db:
            db.execute(text("UPDATE contact_delivery SET state='sending',due_at=now() WHERE id=:id"), {"id": key})
    for _ in range(4):
        run(salon)
        assert not run(salon)
        with admin.begin() as db:
            db.execute(text("UPDATE contact_delivery SET due_at=now() WHERE id=:id"), {"id": key})
    row = job(admin, key)
    assert row.state == expected and row.payload is None and len(sent) == total
    assert secret not in caplog.text
    with admin.connect() as db:
        assert db.scalar(text("SELECT count FROM delivery_bucket WHERE bucket='sms_platform:all'")) == max(1, total)


def test_atomic_rollback(salon, admin, monkeypatch):
    from app.modules.clients import api
    number = phone()

    def fail(*args):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(api, "enqueue", fail)
    result = request(salon, number)
    assert result.status_code == 500 and result.json()["code"] == "internal_error"
    with admin.connect() as db:
        assert not db.scalar(text("SELECT count(*) FROM guest_challenge WHERE contact=:n"), {"n": number})
        assert not db.scalar(text("SELECT count(*) FROM delivery_bucket WHERE bucket='sms_platform:all'"))


def test_email_superseded_and_revoked(salon, admin):
    c = salon
    state = c.http.app.state
    state.delivery.inline = False
    email = c.http.get("/api/v1/me", headers=c.auth).json()["email"]
    for _ in range(2):
        assert c.http.post("/api/v1/auth/password-resets", headers=c.public, json={"email": email}).status_code == 202
    pending = c.http.post("/api/v1/business/invitations", headers=c.auth, json=invitation(c))
    assert pending.status_code == 201
    assert c.http.delete("/api/v1/business/members/" + pending.json()["id"], headers=c.auth).status_code == 204
    before = len(state.mail.messages)
    run(c)
    assert [m.purpose for m in list(state.mail.messages)[before:]] == ["reset"]
    assert state.mail.messages[-1].host == c.public["Host"]
    with Session(admin) as db:
        rows = db.scalars(select(Job).where(Job.company_id == UUID(c.cid))).all()
        assert all(row.payload is None for row in rows)


def test_registration_scope(client, admin):
    state = client.app.state
    state.delivery.inline = False
    path = "/api/v1/registration/challenges"
    email = uuid4().hex + "@example.org"
    for _ in range(2):
        assert client.post(path, headers=REGISTER, json={"email": email}).status_code == 202
    assert worker.run(state.engine, state.delivery, "register") == 2
    assert len(state.mail.messages) == 1
    assert state.mail.messages[0].host == "register.example.test"


def test_bot_sms_and_unavailable(salon, admin, providers):
    state = salon.http.app.state
    chat = Chat(salon, providers, admin, "telegram")
    number = phone()
    assert "Введите код" in chat.send(number)
    code = state.guest_channels["sms"].messages[-1].code.get_secret_value()
    assert "привязан" in chat.send(code)
    state.delivery.providers.clear()
    assert request(salon, number).status_code == 503
    assert salon.http.post("/api/v1/auth/password-resets", headers=salon.public,
                           json={"email": uuid4().hex + "@example.org"}).status_code == 503
    assert "email" in Chat(salon, providers, admin, "max").send(phone())


def test_verification_survives_reissue(salon, operator):
    configure(salon, operator, verification=1)
    number = phone()
    first = request(salon, number).json()
    channel = salon.http.app.state.guest_channels["sms"]
    original = channel.messages[-1].code.get_secret_value()
    wrong = str((int(original) + 1) % 10**6).zfill(6)
    assert verify(salon.http, salon.slug, dict(first, code=wrong, purpose="booking")).status_code == 400
    second = request(salon, number).json()
    current = channel.messages[-1].code.get_secret_value()
    assert verify(salon.http, salon.slug, dict(second, code=current, purpose="booking")).status_code == 429


def test_retry_budget_exhausted(salon, admin, operator, monkeypatch):
    state = salon.http.app.state
    state.delivery.inline = False
    configure(salon, operator, sms_company=1)
    key = request(salon, phone()).json()["challenge_id"]
    monkeypatch.setattr(state.delivery, "send", lambda *args: "temporary")
    assert run(salon) == 1
    with admin.begin() as db:
        db.execute(text("UPDATE contact_delivery SET due_at=now() WHERE id=:key"), {"key": key})
    assert run(salon) == 1
    assert job(admin, key).state == "limited"
    assert request(salon, phone()).status_code == 429


def test_restart_keys_and_isolation(salon, admin, monkeypatch):
    from app.modules.delivery.queue import Delivery
    from tests.test_delivery_adapters import settings

    other, _ = create(salon.http)
    state = salon.http.app.state
    config = settings().model_copy(update={"base_domain": state.base_domain})
    producer, consumer = Delivery(config), Delivery(config)
    monkeypatch.setattr(state, "delivery", producer)
    monkeypatch.setattr(state, "guest_key", producer.otp_key)
    received = []

    def fake_send(channel, message):
        received.append(message)
        return "accepted"

    monkeypatch.setattr(consumer, "send", fake_send)
    result = request(salon, phone()).json()
    key = result["challenge_id"]
    assert worker.run(state.engine, consumer, other) == 0
    assert worker.run(state.engine, consumer, salon.slug) == 1
    assert job(admin, key).payload is None
    code = received[0].code.get_secret_value()
    assert verify(salon.http, salon.slug, dict(result, code=code, purpose="booking")).status_code == 200
