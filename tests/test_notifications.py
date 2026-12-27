from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.modules.bookings import worker as expiry
from app.modules.bots import notifications, worker
from app.modules.bots.adapters import ProviderError
from tests.owner_support import admin, client
from tests.test_bookings import book, confirm, pytestmark, salon
from tests.test_bot_flow import Chat
from tests.test_bots import providers
from tests.test_calendar import c, replace, shift
from tests.test_catalog import Catalog
from tests.test_client_account import create, login
from tests.test_guest import parallel
from tests.test_lifecycle import change
from tests.test_team import enroll
from tests.test_manual_booking import manual

CLIENT = "/api/v1/client/notifications"
BUSINESS = "/api/v1/business/reminders"
START = datetime(2030, 1, 7, 8, tzinfo=timezone.utc)


def run(c, limit=100):
    state = c.http.app.state
    return worker.run(state.engine, c.slug, state.bots, limit)


def at(patch, hours):
    for module in (notifications, worker):
        patch.setattr(module, "clock", lambda db: START - timedelta(hours=hours))


def prepare(c, providers, admin, channel="telegram"):
    chat = Chat(c, providers, admin, channel)
    auth = login(c, {"email": chat.link()})
    assert "отключены" in chat.click("Уведомления")
    assert "сохранены" in chat.click("Этот чат")
    run(c)
    fake = providers[channel]
    assert len(fake.answers) == 2 and fake.buttons[-1]
    fake.sent.clear()
    return chat, auth, fake


def test_settings(salon, providers, admin):
    c = salon
    other = Catalog(c.http)
    _, staff = enroll(c, "staff")
    assert c.http.put(BUSINESS, headers=staff, json={"hours": []}).status_code == 403
    for hours in ([0], [1, 1], [True], [721]):
        assert c.http.put(BUSINESS, headers=c.auth, json={"hours": hours}).status_code == 422
    assert c.http.put(BUSINESS, headers=c.auth, json={"hours": []}).json() == {"hours": []}
    assert c.http.get(BUSINESS, headers=other.auth).json() == {"hours": [24, 2]}
    chat, auth, fake = prepare(c, providers, admin)
    assert c.http.get(CLIENT, headers={**auth, **other.public}).status_code == 401
    assert c.http.put(CLIENT, headers=auth, json={"channel": "max"}).status_code == 409
    assert c.http.put(CLIENT, headers=auth, json={"channel": "telegram",
                                                 "binding": str(uuid4())}).status_code == 409
    assert c.http.get(CLIENT, headers=auth).json()["selected"]["channel"] == "telegram"
    with c.http.app.state.engine.connect() as db:
        for table in ("notification_choice", "reminder_policy", "bot_reply"):
            assert db.scalar(text(f"SELECT count(*) FROM {table}")) == 0


@pytest.mark.parametrize("channel", ["telegram", "max"])
def test_delivery(salon, providers, admin, channel, monkeypatch, caplog):
    caplog.set_level("INFO", logger="app")
    c = salon
    chat, auth, fake = prepare(c, providers, admin, channel)
    chat.review()
    chat.click("Подтвердить")
    run(c)
    assert len([s for _, _, s in fake.sent if "Подтверждена" in s]) == 1
    fake.sent.clear()
    with admin.begin() as db:
        db.execute(text("UPDATE trial SET ends_at=now() WHERE company_id=:cid"), {"cid": c.cid})
    for n in (24, 2):
        at(monkeypatch, n)
        parallel(lambda: run(c), lambda: run(c))
        assert not run(c)
    assert len(fake.sent) == 2
    assert all(chat_id == (17 if channel == "telegram" else 117) and "Напоминание" in msg
               for _, chat_id, msg in fake.sent)
    otp = c.http.app.state.guest_channels["email"].messages[-1].code.get_secret_value()
    assert otp not in caplog.text and all(token not in caplog.text for token in fake.tokens)


def test_channel_and_revoke(salon, providers, admin):
    c = salon
    tg, mx = [Chat(c, providers, admin, name) for name in ("telegram", "max")]
    contact = mx.link(tg.link())
    auth = login(c, {"email": contact})
    run(c)
    for provider in providers.values():
        provider.sent.clear()
    for hour, channel in enumerate(("telegram", "max", "max"), 9):
        assert c.http.put(CLIENT, headers=auth, json={"channel": channel}).status_code == 200
        assert create(c, auth, hour).status_code == 201
        if channel == "telegram":
            continue
        if providers["max"].sent:
            assert c.http.delete("/api/v1/client/messengers/max", headers=auth).status_code == 204
        run(c)
    assert not providers["telegram"].sent
    assert len(providers["max"].sent) == 1
    assert c.http.get(CLIENT, headers=auth).json()["selected"]["channel"] is None


def test_reschedule_cancel(salon, providers, admin, monkeypatch):
    chat, auth, fake = prepare(salon, providers, admin)
    v = create(salon, auth).json()
    at(monkeypatch, 24)
    run(salon, 0)
    moved = change(salon, v, "reschedule", owner=True).json()
    run(salon)
    assert len(fake.sent) == 1 and "перенесена" in fake.sent[0][-1]
    at(monkeypatch, 22)
    run(salon, 0)
    assert change(salon, moved, owner=True).status_code == 200
    run(salon)
    assert len(fake.sent) == 2 and "отменена" in fake.sent[-1][-1]


def test_pending(salon, providers, admin):
    salon.patch("profile", {"manual_confirmation": True})
    chat, auth, fake = prepare(salon, providers, admin)
    v = create(salon, auth).json()
    assert not run(salon)
    assert confirm(salon, v).status_code == 200
    run(salon)
    assert "подтверждена" in fake.sent[0][-1]
    assert create(salon, auth, 11).status_code == 201
    with admin.begin() as db:
        db.execute(text("""UPDATE appointment SET created_at=now()-interval '3 hours',
            waiting_since=now()-interval '3 hours', confirmation_deadline=now()-interval '1 hour'
            WHERE company_id=:id AND status='pending'"""), {"id": salon.cid})
    assert expiry.run(salon.http.app.state.engine, salon.slug) == 1
    run(salon)
    assert len(fake.sent) == 2 and "истёк" in fake.sent[-1][-1]


def test_intervals(salon, providers, admin, monkeypatch):
    chat, auth, fake = prepare(salon, providers, admin)
    def set_hours(hours):
        assert salon.http.put(BUSINESS, headers=salon.auth, json={"hours": hours}).status_code == 200
    set_hours([3, 1])
    v = create(salon, auth).json()
    run(salon)
    at(monkeypatch, 24)
    assert not run(salon)
    at(monkeypatch, 3)
    run(salon, 0)
    set_hours([])
    run(salon)
    assert len(fake.sent) == 1
    set_hours([1])
    at(monkeypatch, 1)
    run(salon)
    assert len(fake.sent) == 2


def test_crash_and_retry(salon, providers, admin):
    c = salon
    chat, auth, fake = prepare(c, providers, admin)
    assert create(c, auth).status_code == 201
    engine = c.http.app.state.engine
    ticket = worker.claim(engine, c.slug, UUID(c.cid))
    def reset():
        with admin.begin() as db:
            db.execute(text("UPDATE bot_reply SET due_at=now() WHERE id=:id"), {"id": ticket[0]})
    def state():
        with admin.connect() as db:
            return db.execute(text("""SELECT phase,attempts,due_at>now()+interval '55 seconds'
                FROM bot_reply WHERE id=:id"""), {"id": ticket[0]}).one()
    reset()
    fake.failure = ProviderError(60)
    assert run(c) == 1 and state() == ("ready", 1, True)
    worker.deliver(engine, c.http.app.state.bots, c.slug, UUID(c.cid), ticket)
    assert not run(c)
    fake.failure = None
    reset()
    assert run(c) == 1 and len(fake.sent) == 1


@pytest.mark.parametrize("error,phase,count", [(TimeoutError(), "uncertain", 1),
                                               (ProviderError(), "failed", 1),
                                               (ProviderError(1), "failed", 5)])
def test_errors(salon, providers, admin, error, phase, count):
    chat, auth, fake = prepare(salon, providers, admin)
    fake.failure = error
    create(salon, auth)
    for _ in range(count):
        with admin.begin() as db:
            db.execute(text("UPDATE bot_reply SET due_at=now() WHERE appointment_id IS NOT NULL"))
        assert run(salon) == 1
    with admin.connect() as db:
        assert db.execute(text("SELECT phase,attempts FROM bot_reply WHERE appointment_id IS NOT NULL")
                          ).one() == (phase, count)
    assert not run(salon)


def test_close_visit_and_privacy(salon, providers, admin, monkeypatch):
    c = salon
    chat, auth, fake = prepare(c, providers, admin)
    v = create(c, auth).json()
    assert book(c, start="10:00").status_code == 201
    assert manual(c, in_person=True, starts_at="2030-01-07T12:00:00+01:00").status_code == 201
    # Имитируем подтверждение всего за 90 минут до начала.
    with admin.begin() as db:
        db.execute(text("""UPDATE appointment_history SET occurred_at=:at
            WHERE appointment_id=:id"""), dict(at=START - timedelta(minutes=90), id=v["id"]))
    at(monkeypatch, 1)
    run(c)
    assert len(fake.sent) == 1 and "подтверждена" in fake.sent[0][-1]
    with admin.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM bot_reply WHERE appointment_id IS NOT NULL")) == 1


def test_companies(salon, providers, admin, monkeypatch):
    other = Catalog(salon.http).populate()
    other.slug = other.public["Host"].split(".")[0]
    other.path = f"/api/v1/business/staff/{other.staff}/"
    replace(other, shift(other.branch))
    for bot, company in enumerate((salon, other), 1):
        chat = Chat(company, providers, admin, "max", bot=bot)
        auth = login(company, {"email": chat.link()})
        chat.click("Уведомления")
        chat.click("Этот чат")
        assert create(company, auth).status_code == 201
        run(company)
    fake = providers["max"]
    fake.sent.clear()
    assert other.http.put(BUSINESS, headers=other.auth, json={"hours": [3]}).status_code == 200
    at(monkeypatch, 24)
    run(salon)
    run(other)
    assert [row[0] for row in fake.sent] == [1]
    at(monkeypatch, 3)
    run(salon)
    run(other)
    assert [row[0] for row in fake.sent] == [1, 2]


def test_crash_after_network_start(salon, providers, admin):
    chat, auth, fake = prepare(salon, providers, admin)
    create(salon, auth)
    with admin.begin() as db:
        db.execute(text("""UPDATE bot_reply SET phase='sending',due_at=now(),attempts=1
                           WHERE appointment_id IS NOT NULL"""))
    assert not run(salon) and not fake.sent
    with admin.connect() as db:
        assert db.scalar(text("SELECT phase FROM bot_reply WHERE appointment_id IS NOT NULL")) == "uncertain"


def test_opt_out_after_claim(salon, providers, admin):
    chat, auth, fake = prepare(salon, providers, admin)
    create(salon, auth)
    state = salon.http.app.state
    ticket = worker.claim(state.engine, salon.slug, UUID(salon.cid))
    for _ in range(2):
        response = salon.http.put(CLIENT, headers=auth, json={"channel": None})
        assert response.json()["selected"]["channel"] is None
    worker.deliver(state.engine, state.bots, salon.slug, UUID(salon.cid), ticket)
    assert not fake.sent


@pytest.mark.parametrize("channel", ["telegram", "max"])
def test_callback_unlink(salon, providers, admin, channel):
    chat, auth, fake = prepare(salon, providers, admin, channel)
    event = chat.event(key=chat.key("Отвязать"))
    chat.post(event)
    chat.post(event)
    run(salon)
    assert len(fake.answers) == 3
    assert len(fake.sent) == 1 and "отозвана" in fake.sent[0][-1]
    assert salon.http.get(CLIENT, headers=auth).json()["available"] == []
