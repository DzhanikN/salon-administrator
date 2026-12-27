"""Аудит А. Сеть подменена ниже уровня ограничителя."""
import secrets
from threading import Event
from time import perf_counter
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.modules.bots import adapters, worker
from tests.owner_support import admin, client
from tests.test_bookings import pytestmark, salon
from tests.test_bot_flow import Chat
from tests.test_bots import BASE, providers
from tests.test_catalog import Catalog
from tests.test_guest import parallel
from tests.test_calendar import c


def test_batch(client, monkeypatch):
    calls = []

    def provider(host, method, path, headers, body):
        calls.append(body["chat_id"])
        return dict(ok=True, result={})

    monkeypatch.setattr(adapters, "request", provider)
    bot = adapters.Telegram()
    bot.engine = client.app.state.engine
    bot.connection_id = uuid4()
    token = "1:" + secrets.token_urlsafe()
    start = perf_counter()
    for chat in range(1, 21):
        try:
            bot.reply(token, chat, "Тест")
        except adapters.Throttled:
            pass
    elapsed = perf_counter() - start
    print(f"batch={len(calls)}/20 elapsed={elapsed:.4f}s")
    assert calls == list(range(1, 21))
    with pytest.raises(adapters.Throttled):
        bot.reply(token, 1, "Тест")


def test_shared_ip(salon, providers, admin):
    for user in range(1, 62):
        chat = Chat(salon, providers, admin, "telegram", user=user)
        assert "Введите код" in chat.send(uuid4().hex + "@example.org")


def test_vault_reads(salon, providers, admin):
    chat = Chat(salon, providers, admin, "telegram")
    vault = salon.http.app.state.bots.vault
    with patch.object(vault, "get", wraps=vault.get) as read:
        chat.send("/start")
        assert read.call_count == 1


@pytest.mark.parametrize("channel", ["telegram", "max"])
def test_unsupported(salon, providers, admin, channel):
    chat = Chat(salon, providers, admin, channel)
    message = chat.event()
    callback = chat.event(key=uuid4().hex)
    tg = channel == "telegram"
    body = message["message"] if tg else message["message"]["body"]
    body.pop("text")
    cb = callback["callback_query" if tg else "callback"]
    cb.pop("data" if tg else "payload")
    chat.post(message)
    body["text"] = None
    chat.post(message)
    chat.post(callback)
    chat.post({"update_id": 45, "future": {}} if tg else {"update_type": "future"})
    assert chat.last() is None
    with admin.connect() as db:
        assert not db.scalar(text("SELECT count(*) FROM appointment WHERE company_id=:cid"),
                             {"cid": salon.cid})


@pytest.mark.parametrize("rotate", [True, False])
def test_change_during_body(salon, providers, admin, monkeypatch, rotate):
    from starlette.requests import Request

    chat = Chat(salon, providers, admin, "telegram")
    key = chat.path.split("/")[-1]
    stream = Request.stream
    vault = salon.http.app.state.bots.vault
    changes = []

    async def interrupt(request):
        async for part in stream(request):
            yield part
        if request.url.path == chat.path:
            with Session(admin) as db, db.begin():
                if rotate:
                    # Имитируем фиксацию новой версии с новым секретом вебхука.
                    ref = vault.put(db, UUID(key), secrets.token_urlsafe(), secrets.token_hex())
                    db.execute(text("UPDATE bot_connection SET version=version+1,secret_ref=:ref "
                                    "WHERE id=:id"), dict(ref=ref, id=key))
                else:
                    db.execute(text("DELETE FROM bot_connection WHERE id=:id"), dict(id=key))
            changes.append(key)

    monkeypatch.setattr(Request, "stream", interrupt)
    result = chat.http.post(chat.path, headers=chat.headers, json=chat.event("/start"))
    assert changes == [key]
    assert result.status_code == (403 if rotate else 404)
    assert chat.last() is None


def test_independent_workers(salon, providers, admin, monkeypatch):
    other = Catalog(salon.http)
    other.slug = other.public["Host"].split(".")[0]
    a = Chat(salon, providers, admin, "telegram")
    b = Chat(other, providers, admin, "telegram", bot=2)
    m = Chat(salon, providers, admin, "max")
    for chat in (a, m, b):
        chat.send("/start")
    state = salon.http.app.state
    entered, done_max, done_other = Event(), Event(), Event()
    fake = providers["telegram"]
    original = fake.reply

    def send(token, *args):
        if fake.identify(token) == 1:
            entered.set()
            assert done_max.wait(5) and done_other.wait(5)
        else:
            assert entered.wait(5)
            done_other.set()
        original(token, *args)

    monkeypatch.setattr(fake, "reply", send)
    monkeypatch.setattr(providers["max"], "reply", lambda *args: done_max.set())
    assert parallel(lambda: worker.run(state.engine, salon.slug, state.bots),
                    lambda: worker.run(state.engine, other.slug, state.bots)) == [2, 1]
    assert sorted(x[0] for x in fake.sent) == [1, 2]


def test_restart_retry_and_uncertain(salon, providers, admin, monkeypatch):
    state = salon.http.app.state
    first = Chat(salon, providers, admin, "max")
    second = Chat(salon, providers, admin, "max", user=18)
    other = Catalog(salon.http)
    other.slug = other.public["Host"].split(".")[0]
    third = Chat(other, providers, admin, "max", bot=2)
    for chat in first, second, third:
        chat.send("/start")
    calls = []

    def provider(*args):
        calls.append(True)
        if len(calls) == 1:
            raise adapters.ProviderError(90)
        raise adapters.ProviderError(uncertain=True)

    monkeypatch.setattr(adapters, "request", provider)
    for company in (salon, other, salon, other):
        state.bots.adapters["max"] = adapters.Max(state.engine)
        worker.run(state.engine, company.slug, state.bots, limit=1)
    assert len(calls) == 2
    with admin.connect() as db:
        assert db.execute(text("""
            SELECT phase,attempts,due_at>now()+interval '75 seconds'
            FROM bot_reply WHERE company_id=:cid ORDER BY id
        """), dict(cid=salon.cid)).all() == [("ready", 1, True), ("ready", 0, True)]
        assert db.scalar(text("SELECT phase FROM bot_reply WHERE company_id=:cid"),
                         dict(cid=other.cid)) == "uncertain"


def test_concurrent_slots_and_cooldown(client, monkeypatch):
    engine = client.app.state.engine
    key = uuid4()
    token = "1:" + secrets.token_urlsafe()
    monkeypatch.setattr(adapters, "request", lambda *args: dict(ok=True, result={}))

    def attempt():
        try:
            adapters.Telegram(engine).connected(key).reply(token, 17, "Тест")
            return True
        except adapters.Throttled:
            return False

    assert sum(parallel(attempt, attempt)) == 1
    bot = adapters.Telegram(engine).connected(key)
    for chat in range(18, 42):
        bot.reply(token, chat, "Тест")
    with pytest.raises(adapters.Throttled):
        bot.reply(token, 42, "Тест")


def test_disconnect_after_claim(salon, providers, admin):
    chat = Chat(salon, providers, admin, "telegram")
    chat.send("/start")
    state = salon.http.app.state
    ticket = worker.claim(state.engine, salon.slug, UUID(salon.cid))
    response = salon.http.delete(BASE + "telegram", headers=salon.auth, params={
        "id": chat.path.split("/")[-1], "version": 1, "local_only": True})
    assert response.status_code == 204
    worker.deliver(state.engine, state.bots, salon.slug, UUID(salon.cid), ticket)
    assert not providers["telegram"].sent


def _limit_in_process(key):
    from app.core.config import Settings
    from app.core.database import build_engine

    settings = Settings(app_env="test")
    assert settings.postgres_db.endswith("_test")
    engine = build_engine(settings)
    try:
        with patch.object(adapters, "request", side_effect=adapters.ProviderError(120)):
            with pytest.raises(adapters.ProviderError) as error:
                adapters.Telegram(engine).connected(key).answer("1:" + secrets.token_urlsafe(), uuid4().hex)
            assert error.value.retry_after == 120
    finally:
        engine.dispose()


def test_process_restart(client, monkeypatch):
    from multiprocessing import get_context

    key = uuid4()
    with get_context("spawn").Pool(1) as process:
        process.apply_async(_limit_in_process, (key,)).get(timeout=45)
    bot = adapters.Telegram(client.app.state.engine).connected(key)
    monkeypatch.setattr(adapters, "request", lambda *args: pytest.fail("Повтор до Retry-After"))
    with pytest.raises(adapters.Throttled) as error:
        bot.reply("1:" + secrets.token_urlsafe(), 3, "Тест")
    assert error.value.retry_after > 60


def test_max_endpoint_limit(client, admin, monkeypatch):
    with admin.begin() as db:
        db.execute(text("DELETE FROM bot_rate"))
    monkeypatch.setattr(adapters, "request", lambda *args: dict(success=True))
    bot = adapters.Max(client.app.state.engine)
    for _ in range(2):
        connected = bot.connected(uuid4())
        token = secrets.token_urlsafe()
        for _ in range(15):
            connected.answer(token, uuid4().hex)
    with pytest.raises(adapters.Throttled):
        bot.connected(uuid4()).answer(secrets.token_urlsafe(), uuid4().hex)
