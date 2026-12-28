import json
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest

from app.main import create_app
from app.modules.bots import adapters
from app.modules.bots.adapters import Max, ProviderError, Telegram


@pytest.fixture(autouse=True)
def isolated_http(monkeypatch):
    # Здесь проверяем HTTP без БД. Общие лимиты проверяет test_bot_throughput.
    monkeypatch.setattr(adapters.Transport, "reserve", lambda *args: None)


@pytest.mark.parametrize("adapter_type", [Max, Telegram])
def test_wire_contract(adapter_type, monkeypatch, caplog):
    token = str(secrets.randbelow(999999)) + ":" + secrets.token_urlsafe(32)
    url = "https://api.example.test/" + secrets.token_hex()
    secret = secrets.token_hex()
    tg = adapter_type is Telegram
    responses = iter([{"id" if tg else "user_id": 1, "is_bot": True},
                      {"url": ""} if tg else {"subscriptions": []},
                      True if tg else {"success": True}, {"message": {}},
                      True if tg else {"success": True}])
    calls = []

    class HTTP:
        status = 200

        def __init__(self, host, timeout):
            assert host == ("api.telegram.org" if tg else "platform-api2.max.ru")
            assert timeout > 0

        def request(self, method, path, body, headers):
            if tg:
                assert path.startswith("/bot" + token + "/")
            else:
                assert token not in path and headers["Authorization"] == token
            calls.append((method, path.split("/")[-1], json.loads(body) if body else {}))

        def getresponse(self):
            return self

        def read(self, size):
            response = next(responses)
            return json.dumps({"ok": True, "result": response} if tg else response).encode()

        def close(self):
            pass

    monkeypatch.setattr(adapters, "HTTPSConnection", HTTP)
    bot = adapter_type()
    assert bot.identify(token) == 1
    assert bot.hooks(token) == set()
    bot.install(token, url, secret)
    bot.reply(token, 15, "Тест")
    bot.remove(token, url)
    assert calls[2][2]["url"] == url
    assert calls[2][2]["secret_token" if tg else "secret"] == secret
    assert calls[3][2]["text"] == "Тест"
    if tg:
        assert [x[1] for x in calls] == [
            "getMe", "getWebhookInfo", "setWebhook", "sendMessage", "deleteWebhook"]
    else:
        assert [x[:2] for x in calls[:4]] == [
            ("GET", "me"), ("GET", "subscriptions"), ("POST", "subscriptions"),
            ("POST", "messages?chat_id=15")]
        assert calls[4][0] == "DELETE"
        assert parse_qs(urlsplit(calls[4][1]).query) == {"url": [url]}
    assert token not in caplog.text and secret not in caplog.text


def test_limits_and_errors(monkeypatch):
    class Response:
        status = 429

        def request(self, *args):
            pass

        def getresponse(self):
            return self

        def getheader(self, name):
            return "12"

        def read(self, size):
            return b'{"parameters":{"retry_after":15},"success":false}'

        def close(self):
            pass

    monkeypatch.setattr(adapters, "HTTPSConnection", lambda *a, **k: Response())
    bot = Max()
    with pytest.raises(ProviderError) as error:
        bot.identify(secrets.token_hex())
    assert error.value.retry_after == 15
    Response.status = 200
    with pytest.raises(ProviderError):
        Max().identify(secrets.token_hex())
    with pytest.raises(ValueError):
        bot.reply(secrets.token_hex(), 1, "x" * 4001)


def test_openapi_bots():
    spec = create_app().openapi()
    assert spec["info"]["version"] == "0.9.0"
    for path in ("client/notifications", "business/reminders"):
        for verb in ("get", "put"):
            route = spec["paths"]["/api/v1/" + path][verb]
            assert route["security"] and {"200", "401", "403", "409", "422"} <= route["responses"].keys()
    revoke = spec["paths"]["/api/v1/client/messengers/{channel}"]["delete"]
    assert revoke["security"] == [{"ClientCookie": []}]
    assert {"204", "401", "403", "404", "422", "503"} <= revoke["responses"].keys()
    assert "callback" in spec["paths"]["/api/v1/bots/webhook/{key}"]["post"]["description"]
    path = "/api/v1/business/bots/{channel}"
    assert spec["paths"][path]["put"]["security"]
    assert spec["paths"][path + "/rotate"]["post"]["security"]
    schemas = spec["components"]["schemas"]
    assert schemas["Token"]["properties"]["token"]["writeOnly"]
    assert "token" not in schemas["Info"]["properties"]


@pytest.mark.parametrize("kind", [Telegram, Max])
def test_keyboard_callback(kind, monkeypatch):
    adapter = kind()
    calls = []
    token = str(secrets.randbelow(999999)) + ":" + secrets.token_urlsafe()
    key = secrets.token_urlsafe(16)
    callback_id = secrets.token_hex()

    def call(host, method, path, headers, body):
        assert method == "POST"
        calls.append((path, body))
        if kind is Telegram:
            return dict(ok=True, result={} if len(calls) == 1 else True)
        return dict(message={}) if len(calls) == 1 else dict(success=True)

    monkeypatch.setattr(adapter, "call", call)
    adapter.reply(token, 17, "Выберите", [{"text": "Меню", "data": key}])
    adapter.answer(token, callback_id)
    (_, msg), (path, ack) = calls
    if kind is Telegram:
        assert msg["reply_markup"]["inline_keyboard"] == [[dict(text="Меню", callback_data=key)]]
        assert path.endswith("/answerCallbackQuery") and ack == {"callback_query_id": callback_id}
    else:
        keyboard, = msg["attachments"]
        assert keyboard["type"] == "inline_keyboard"
        assert keyboard["payload"]["buttons"] == [[dict(type="callback", text="Меню", payload=key)]]
        assert path == "/answers?callback_id=" + callback_id
        assert ack == {"notification": "Нажатие получено"}
