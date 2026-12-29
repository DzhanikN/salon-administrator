from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.modules.bots.outbox import deliver_next
from app.modules.bots.service import Bots
from tests.owner_support import admin, client, headers
from tests.test_bots import BASE, providers
from tests.test_bookings import book, counts, salon, pytestmark
from tests.test_calendar import c, MONDAY
from tests.test_catalog import Catalog
from tests.test_client_account import login
from tests.test_guest import issue, parallel, verify
from tests.test_manual_booking import manual


class Chat:
    def __init__(self, company, providers, admin, channel, bot=1, user=17):
        self.http, self.admin, self.cid = company.http, admin, company.cid
        self.user, self.channel = user, channel
        fake = providers[channel]
        if bot not in fake.webhooks:
            result = self.http.put(BASE + channel, headers=company.auth, json={"token": fake.issue(bot)})
            assert result.status_code == 200
        url, secret = fake.webhooks[bot]
        self.path = urlsplit(url).path
        self.headers = {"Host": "api.example.test", fake.header: secret}

    def event(self, value="", key=None, group=False):
        if self.channel == "telegram":
            msg = {"chat": {"id": self.user, "type": "group" if group else "private"}}
            sender = {"id": self.user, "username": "same"}
            data = {"update_id": uuid4().int % 2**31}
            if key:
                data["callback_query"] = {"id": uuid4().hex, "message": msg, "from": sender, "data": key}
            else:
                data["message"] = {**msg, "from": sender, "text": value}
            return data
        who = {"user_id": self.user}
        msg = {"recipient": {"chat_id": 100 + self.user, "chat_type": "chat" if group else "dialog"}}
        if key:
            return dict(update_type="message_callback", message=msg,
                        callback=dict(user=who, callback_id=uuid4().hex, payload=key))
        return dict(update_type="message_created",
                    message=dict(msg, sender=who, body=dict(mid=uuid4().hex, text=value)))

    def post(self, data):
        result = self.http.post(self.path, headers=self.headers, json=data)
        assert result.status_code == 200, result.text

    def last(self):
        with self.admin.connect() as db:
            return db.scalar(text("""
                SELECT payload FROM bot_reply WHERE company_id=:cid AND connection_id=:bot
                AND user_id=:uid ORDER BY id DESC LIMIT 1
            """), dict(cid=self.cid, bot=self.path.split("/")[-1], uid=self.user))

    def send(self, value="", key=None):
        self.post(self.event(value, key))
        return self.last()["text"]

    def key(self, label):
        return next(b["data"] for b in self.last()["buttons"] if b["text"].startswith(label))

    def click(self, label):
        return self.send(key=self.key(label))

    def link(self, contact=None):
        self.send("/start")
        contact = contact or uuid4().hex + "@example.org"
        assert "Введите код" in self.send(contact)
        code = self.http.app.state.guest_channels["email"].messages[-1].code.get_secret_value()
        assert "привязан" in self.send(code)
        return contact

    def review(self):
        for label in ("Записаться", "Центр", "Стрижка", "Анна"):
            self.click(label)
        self.send(MONDAY)
        return self.click("09:00")


@pytest.mark.parametrize("channel", ["telegram", "max"])
def test_dialog(salon, providers, admin, channel):
    a = Chat(salon, providers, admin, channel)
    b = Chat(Catalog(salon.http), providers, admin, channel, bot=2)
    a.post(a.event("/start", group=True))
    assert a.last() is None
    contact = a.link()
    assert "меню" in a.send("/start")
    assert "телефон" in b.send("/start")
    b.link(contact)
    assert "1500,99" in a.review()
    key = a.key("Подтвердить")
    assert "устарела" in b.send(key=key)
    event = a.event(key=key)
    parallel(lambda: a.post(event), lambda: a.post(event))
    assert "Подтверждена" in a.last()["text"]
    assert "устарела" in a.send(key=key)
    assert counts(admin, salon) == [1, 1, 1, 1]
    b.send("/start")
    assert "Нет доступных" in b.click("Мои записи")
    a.send("/start")
    a.click("Мои записи")
    a.click("07.01")
    a.click("Перенести")
    a.send(MONDAY)
    a.click("10:00")
    assert "Подтверждена" in a.click("Подтвердить")
    a.click("Мои записи")
    assert "10:00" in a.click("07.01")
    a.click("Отменить запись")
    assert "Отменена" in a.click("Подтвердить отмену")
    assert counts(admin, salon) == [1, 3, 3, 3]
    auth = login(salon, {"email": contact})
    path = "/api/v1/client/messengers/" + channel
    assert a.http.delete(path, headers=salon.auth).status_code == 401
    for _ in range(2):
        assert a.http.delete(path, headers=auth).status_code == 204
    assert "телефон" in a.send("/start")
    assert "меню" in b.send("/start")
    assert "отозвана" in b.click("Отвязать")
    assert "телефон" in b.send("/start")


def test_race_and_price(salon, providers, admin):
    a, b = [Chat(salon, providers, admin, channel) for channel in ("telegram", "max")]
    for chat in (a, b):
        chat.link()
        chat.review()
    salon.patch("offerings/" + salon.offering, {"price_override_kopecks": 0})
    assert "изменилась" in a.click("Подтвердить")
    b.send("/start")
    for chat in (a, b):
        assert "0,00" in chat.review()
    answers = parallel(lambda: a.click("Подтвердить"), lambda: b.click("Подтвердить"))
    assert sum("Подтверждена" in answer for answer in answers) == 1
    assert counts(admin, salon) == [1, 1, 1, 1]
    with admin.begin() as db:
        db.execute(text("UPDATE trial SET ends_at=now() WHERE company_id=:id"), {"id": salon.cid})
    assert "недоступна" in a.click("Записаться")


def test_restart_pending_and_outbox(salon, providers, admin):
    salon.patch("profile", {"manual_confirmation": True})
    a = Chat(salon, providers, admin, "max")
    a.link()
    a.click("Записаться")
    a.click("Центр")
    a.click("Назад")
    a.click("Отмена")
    a.review()
    state = a.http.app.state
    state.engine.dispose()
    state.bots = Bots("example.test", state.bots.vault, providers)
    assert "Ожидает подтверждения" in a.click("Подтвердить")
    with admin.connect() as db:
        assert db.scalar(text("""SELECT confirmation_deadline - created_at = interval '2 hours'
                                 FROM appointment WHERE company_id=:id"""), {"id": salon.cid})
    args = state.engine, UUID(a.cid), UUID(a.path.split("/")[-1]), a.user
    seen = []

    def fail(*item):
        seen.append(item)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        deliver_next(*args, fail)
    assert deliver_next(*args, lambda *item: seen.append(item))
    assert seen[0] == seen[1]
    a.send("/unlink")
    assert deliver_next(*args, lambda *item: seen.append(item))
    assert "отозвана" in seen[-1][-1]["text"]
    assert not deliver_next(*args, fail)
    with state.engine.connect() as db:
        for table in ("bot_dialog", "bot_reply"):
            assert db.scalar(text(f"SELECT count(*) FROM {table}")) == 0


def test_binding_scope_and_limits(salon, providers, admin):
    a, b = [Chat(salon, providers, admin, "telegram", user=i) for i in (27, 28)]
    email = uuid4().hex + "@example.org"
    a.send(email)
    channel = a.http.app.state.guest_channels["email"]
    code = channel.messages[-1].code.get_secret_value()
    b.send(email)
    wrong = str((int(channel.messages[-1].code.get_secret_value()) + 1) % 10**6).zfill(6)
    for _ in range(4):
        assert "Неверный" in b.send(wrong)
    assert "исчерпаны" in b.send(wrong)
    assert "телефон" in b.send(code)
    assert "привязан" in a.send(code)
    assert "устарела" in b.send(key=a.key("Мои записи"))
    a.send("/unlink")
    assert "телефон" in a.send(code)
    assert "Подождите" in a.send(email)
    d = Chat(salon, providers, admin, "max")
    d.send(email)
    expired = channel.messages[-1]
    with admin.begin() as db:
        db.execute(text("UPDATE guest_challenge SET expires_at=now() WHERE id=:id"),
                   {"id": expired.challenge_id})
    assert "новый код" in d.send(expired.code.get_secret_value())


def test_rollback_before_reply(salon, providers, admin, monkeypatch):
    from app.modules.bots import flow

    a = Chat(salon, providers, admin, "telegram")
    a.link()
    a.review()
    event = a.event(key=a.key("Подтвердить"))

    def fail(**values):
        raise RuntimeError("outbox unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(flow, "Reply", fail)
        result = a.http.post(a.path, headers=a.headers, json=event)
        assert result.status_code == 500 and result.json()["code"] == "internal_error"
    assert counts(admin, salon) == [0, 0, 0, 0]
    a.post(event)
    assert counts(admin, salon) == [1, 1, 1, 1]


def test_unlinked_history_and_expired_button(salon, providers, admin):
    email = uuid4().hex + "@example.org"
    http, slug = salon.http, salon.slug
    token = verify(http, slug, issue(http, slug, email=email)).json()["access_token"]
    assert book(salon, headers(slug, token)).status_code == 201
    assert manual(salon, email=email, starts_at="2030-01-07T12:00:00+01:00").status_code == 201
    a = Chat(salon, providers, admin, "telegram")
    a.link(email)
    assert "Нет доступных" in a.click("Мои записи")
    a.click("Главное меню")
    key = a.key("Отвязать")
    with admin.begin() as db:
        db.execute(text("""UPDATE bot_dialog SET state=jsonb_set(state,'{until}','0')
                           WHERE company_id=:id"""), {"id": a.cid})
    assert "устарела" in a.send(key=key)
    assert "меню" in a.send("/start")
