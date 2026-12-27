"""Синхронный транспорт без перенаправлений, журналирования URL и слепых повторов."""

import json
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from copy import copy
from hashlib import sha256

from typing import Protocol
from urllib.parse import urlencode

from sqlalchemy import text


class ProviderError(Exception):
    def __init__(self, retry_after: int | None = None, *, uncertain=False):
        self.uncertain = uncertain
        self.retry_after = retry_after


@dataclass(frozen=True)
class Incoming:
    event_id: str
    chat_id: int
    user_id: int | None = None
    text: str = ""
    callback: str | None = None
    callback_id: str | None = None


def incoming(event, chat, user, text="", callback=None, callback_id=None):
    if callback_id is not None and (not isinstance(callback_id, str)
                                    or not 1 <= len(callback_id) <= 256 or "\x00" in callback_id):
        raise ValueError
    if (type(user) is not int or not 0 < user < 2**63 or type(chat) is not int
            or not -(2**63) <= chat < 2**63 or not isinstance(text, str)
            or (callback is not None and not isinstance(callback, str))):
        raise ValueError
    text.encode("utf-8")
    return Incoming(event, chat, user, text, callback, callback_id)


class Messenger(Protocol):
    header: str

    def identify(self, token: str) -> int: ...
    def hooks(self, token: str) -> set[str]: ...
    def install(self, token: str, url: str, secret: str) -> None: ...
    def remove(self, token: str, url: str) -> None: ...
    def parse(self, data: dict) -> Incoming | None: ...
    def reply(self, token: str, chat_id: int, text: str, buttons=()) -> None: ...
    def answer(self, token: str, callback_id: str) -> None: ...


def retry_delay(value, fallback):
    if re.fullmatch(r"[0-9]{1,9}", str(value)):
        return int(value)
    try:
        until = parsedate_to_datetime(value)
        return max(1, ceil((until - datetime.now(timezone.utc)).total_seconds()))
    except (ValueError, TypeError, OverflowError, AttributeError):
        return fallback


def request(host, method, path, headers, body):
    conn = HTTPSConnection(host, timeout=5)
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None,
                     {"Content-Type": "application/json", **headers})
        response = conn.getresponse()
        raw = response.read(1_048_577)
        if response.status == 429:
            delay = retry_delay(response.getheader("Retry-After"), 0)
            try:
                delay = max(delay, retry_delay(json.loads(raw)["parameters"]["retry_after"], 0))
            except (ValueError, KeyError, TypeError, RecursionError):
                pass
            raise ProviderError(delay or 60)
        if 500 <= response.status < 600:
            raise ProviderError(retry_delay(response.getheader("Retry-After"), 5))
        if response.status == 408 or len(raw) > 1_048_576:
            raise ProviderError(uncertain=True)
        if response.status != 200:
            raise ProviderError()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ProviderError(uncertain=True)
        if data.get("success") is False:
            raise ProviderError()
        return data
    except (HTTPException, OSError, ValueError, RecursionError):
        raise ProviderError(uncertain=True) from None
    finally:
        conn.close()


def identity(data, key):
    if isinstance(data, dict) and data.get("is_bot") is True:
        value = data.get(key)
        if type(value) is int and 0 < value < 2**63:
            return value
    raise ProviderError()


class Throttled(ProviderError):
    """Ограничитель остановил попытку до обращения к провайдеру."""


class Transport:
    connection_id = None

    def __init__(self, engine=None):
        self.engine = engine

    def connected(self, key):
        adapter = copy(self)
        adapter.connection_id = key
        return adapter

    def reserve(self, keys, pause=0):
        if self.engine is None:
            raise ProviderError()
        # Отказ откатывает все резервы. Сеть не удерживает блокировки счётчиков.
        with self.engine.begin() as db:
            for key, capacity in keys:
                delay = db.scalar(text("SELECT public.bot_slot(:key,:capacity,:pause)"),
                                  dict(key=sha256(key.encode()).hexdigest(),
                                       capacity=capacity, pause=pause))
                if delay:
                    raise Throttled(delay)

    def limited_call(self, token, chat, *args):
        identity = self.connection_id or sha256(token.encode()).hexdigest()
        bot = f"{self.channel}:{identity}"
        scopes = [(bot, 25)]
        if chat is not None:
            scopes.append((f"{bot}:chat:{chat}", 1))
        if self.channel == "max":
            scopes.append(("max:api", 30))

        self.reserve(scopes)
        try:
            return self.call(*args)
        except ProviderError as exc:
            if exc.retry_after is not None:
                self.reserve([(bot, 25)], max(1, exc.retry_after))
            raise

    def call(self, *args):
        return request(*args)

    @staticmethod
    def limit_reply(text):
        if not 1 <= len(text) <= 4000:
            raise ValueError("Invalid message length")


class Telegram(Transport):
    channel = "telegram"
    header = "X-Telegram-Bot-Api-Secret-Token"

    def api(self, token, method, **body):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ProviderError()
        data = self.limited_call(token, body.get("chat_id"), "api.telegram.org",
                                 "POST", f"/bot{token}/{method}", {}, body)
        if data.get("ok") is not True or "result" not in data:
            raise ProviderError(uncertain=data.get("ok") is not False)
        return data["result"]

    def identify(self, token):
        return identity(self.api(token, "getMe"), "id")

    def hooks(self, token):
        info = self.api(token, "getWebhookInfo")
        if not isinstance(info, dict) or not isinstance(info.get("url"), str):
            raise ProviderError()
        return {info["url"]} if info["url"] else set()

    def install(self, token, url, secret):
        if self.api(token, "setWebhook", url=url, secret_token=secret,
                    allowed_updates=["message", "callback_query"]) is not True:
            raise ProviderError()

    def remove(self, token, url):
        if self.api(token, "deleteWebhook") is not True:
            raise ProviderError()

    def parse(self, data):
        update = data["update_id"]
        if type(update) is not int or update < 0:
            raise ValueError
        if "callback_query" in data and ("message" in data or not isinstance(data["callback_query"], dict)):
            raise ValueError
        cb = data.get("callback_query")
        msg = (cb if cb is not None else data).get("message")
        if msg is None:
            return None
        chat = msg["chat"]
        if chat.get("type") != "private":
            return Incoming(str(update), chat["id"])
        value = cb.get("data") if cb is not None else msg.get("text")
        if value is None or isinstance(value, str) and not value.strip():
            return None
        if cb is not None and not cb.get("id"):
            raise ValueError
        sender = (cb if cb is not None else msg)["from"]
        if sender.get("is_bot") or sender["id"] != chat["id"] or "business_connection_id" in msg:
            return None
        return incoming(str(update), chat["id"], sender["id"],
                        "" if cb is not None else msg.get("text", ""),
                        cb["data"] if cb is not None else None, cb["id"] if cb else None)

    def reply(self, token, chat_id, text, buttons=()):
        self.limit_reply(text)
        body = dict(chat_id=chat_id, text=text)
        if buttons:
            body["reply_markup"] = {"inline_keyboard": [
                [dict(text=b["text"], callback_data=b["data"])] for b in buttons]}
        if not isinstance(self.api(token, "sendMessage", **body), dict):
            raise ProviderError(uncertain=True)

    def answer(self, token, callback_id):
        if self.api(token, "answerCallbackQuery", callback_query_id=callback_id) is not True:
            raise ProviderError()


class Max(Transport):
    channel = "max"
    header = "X-Max-Bot-Api-Secret"

    def api(self, token, method, path, body=None, **params):
        if not re.fullmatch(r"[!-~]+", token):
            raise ProviderError()
        if params:
            path += "?" + urlencode(params)
        return self.limited_call(token, params.get("chat_id"), "platform-api2.max.ru",
                                 method, path, {"Authorization": token}, body)

    def identify(self, token):
        return identity(self.api(token, "GET", "/me"), "user_id")

    def hooks(self, token):
        items = self.api(token, "GET", "/subscriptions").get("subscriptions")
        if not isinstance(items, list) or not all(
            isinstance(item, dict) and isinstance(item.get("url"), str) for item in items
        ):
            raise ProviderError()
        return {item["url"] for item in items}

    def install(self, token, url, secret):
        body = dict(url=url, secret=secret, update_types=["message_created", "message_callback", "bot_started"])
        if self.api(token, "POST", "/subscriptions", body).get("success") is not True:
            raise ProviderError()

    def remove(self, token, url):
        if self.api(token, "DELETE", "/subscriptions", url=url).get("success") is not True:
            raise ProviderError()

    def parse(self, data):
        kind = data["update_type"]
        if kind == "bot_started":
            user = data["user"]["user_id"]
            if type(data["timestamp"]) is not int or data["user"].get("is_bot"):
                return None
            return incoming(f"start:{user}:{data['timestamp']}", data["chat_id"], user, "/start")
        if kind not in ("message_created", "message_callback"):
            return None
        if kind == "message_callback" and isinstance(data.get("callback"), dict):
            if data["callback"].get("payload") is None:
                return None
        message = data["message"]
        recipient = message["recipient"]
        cb = data["callback"] if kind == "message_callback" else None
        if kind == "message_callback" and not isinstance(cb, dict):
            raise ValueError
        mid = cb["callback_id"] if cb is not None else message["body"]["mid"]
        if not isinstance(mid, str) or not 1 <= len(mid) <= 256:
            raise ValueError
        chat = recipient["chat_id"]
        if recipient.get("chat_type") != "dialog":
            return Incoming(mid, chat)
        value = cb.get("payload") if cb is not None else message["body"].get("text")
        if value is None or isinstance(value, str) and not value.strip():
            return None
        sender = cb["user"] if cb is not None else message["sender"]
        if sender.get("is_bot"):
            return None
        if cb is not None:
            return incoming("callback:" + mid, chat, sender["user_id"], callback=cb["payload"], callback_id=mid)
        return incoming(mid, chat, sender["user_id"], value)

    def reply(self, token, chat_id, text, buttons=()):
        self.limit_reply(text)
        body = {"text": text}
        if buttons:
            rows = [[dict(type="callback", text=b["text"], payload=b["data"])] for b in buttons]
            body["attachments"] = [dict(type="inline_keyboard", payload=dict(buttons=rows))]
        data = self.api(token, "POST", "/messages", body, chat_id=chat_id)
        if not isinstance(data.get("message"), dict):
            raise ProviderError(uncertain=True)

    def answer(self, token, callback_id):
        body = {"notification": "Нажатие получено"}
        if self.api(token, "POST", "/answers", body, callback_id=callback_id).get("success") is not True:
            raise ProviderError()
