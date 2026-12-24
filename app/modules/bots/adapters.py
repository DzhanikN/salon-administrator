"""Синхронный транспорт без перенаправлений, журналирования URL и слепых повторов."""

import json
import re
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from threading import Lock
from time import monotonic, sleep
from typing import Protocol
from urllib.parse import urlencode


class ProviderError(Exception):
    def __init__(self, retry_after: int | None = None):
        self.retry_after = retry_after


@dataclass(frozen=True)
class Incoming:
    event_id: str
    chat_id: int


class Messenger(Protocol):
    header: str

    def identify(self, token: str) -> int: ...
    def hooks(self, token: str) -> set[str]: ...
    def install(self, token: str, url: str, secret: str) -> None: ...
    def remove(self, token: str, url: str) -> None: ...
    def parse(self, data: dict) -> Incoming | None: ...
    def reply(self, token: str, chat_id: int, text: str) -> None: ...


def request(host, method, path, headers, body):
    conn = HTTPSConnection(host, timeout=5)
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None,
                     {"Content-Type": "application/json", **headers})
        response = conn.getresponse()
        raw = response.read(1_048_577)
        if response.status == 429:
            delay = response.getheader("Retry-After")
            try:
                delay = json.loads(raw)["parameters"]["retry_after"]
            except (ValueError, KeyError, TypeError, RecursionError):
                pass
            raise ProviderError(int(delay) if re.fullmatch(r"[0-9]{1,9}", str(delay)) else 60)
        if response.status != 200 or len(raw) > 1_048_576:
            raise ProviderError()
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("success") is False:
            raise ProviderError()
        return data
    except (HTTPException, OSError, ValueError, RecursionError):
        raise ProviderError() from None
    finally:
        conn.close()


def identity(data, key):
    if isinstance(data, dict) and data.get("is_bot") is True:
        value = data.get(key)
        if type(value) is int and 0 < value < 2**63:
            return value
    raise ProviderError()


class Transport:
    def __init__(self):
        self.lock = Lock()
        self.next_request = 0.0
        self.next_reply = 0.0

    def call(self, *args):
        with self.lock:
            now = monotonic()
            if self.next_request - now > 0.1:
                raise ProviderError(int(self.next_request - now) + 1)
            sleep(max(0, self.next_request - now))
            self.next_request = monotonic() + 0.04
        try:
            return request(*args)
        except ProviderError as error:
            if error.retry_after is not None:
                with self.lock:
                    self.next_request = monotonic() + max(1, error.retry_after)
            raise

    def limit_reply(self, text):
        if not 1 <= len(text) <= 4000:
            raise ValueError("Invalid message length")
        with self.lock:
            if monotonic() < self.next_reply:
                raise ProviderError(3)
            self.next_reply = monotonic() + 3.01


class Telegram(Transport):
    header = "X-Telegram-Bot-Api-Secret-Token"

    def api(self, token, method, **body):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ProviderError()
        data = self.call("api.telegram.org", "POST", f"/bot{token}/{method}", {}, body)
        if data.get("ok") is not True or "result" not in data:
            raise ProviderError()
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
                    allowed_updates=["message"]) is not True:
            raise ProviderError()

    def remove(self, token, url):
        if self.api(token, "deleteWebhook") is not True:
            raise ProviderError()

    def parse(self, data):
        update = data["update_id"]
        if type(update) is not int or update < 0:
            raise ValueError
        if "message" not in data:
            return None
        return Incoming(str(update), data["message"]["chat"]["id"])

    def reply(self, token, chat_id, text):
        self.limit_reply(text)
        if not isinstance(self.api(token, "sendMessage", chat_id=chat_id, text=text), dict):
            raise ProviderError()


class Max(Transport):
    header = "X-Max-Bot-Api-Secret"

    def api(self, token, method, path, body=None, **params):
        if not re.fullmatch(r"[!-~]+", token):
            raise ProviderError()
        if params:
            path += "?" + urlencode(params)
        return self.call("platform-api2.max.ru", method, path, {"Authorization": token}, body)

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
        body = dict(url=url, secret=secret, update_types=["message_created"])
        if self.api(token, "POST", "/subscriptions", body).get("success") is not True:
            raise ProviderError()

    def remove(self, token, url):
        if self.api(token, "DELETE", "/subscriptions", url=url).get("success") is not True:
            raise ProviderError()

    def parse(self, data):
        if data["update_type"] != "message_created":
            return None
        message = data["message"]
        mid = message["body"]["mid"]
        if not isinstance(mid, str) or not 1 <= len(mid) <= 256:
            raise ValueError
        return Incoming(mid, message["recipient"]["chat_id"])

    def reply(self, token, chat_id, text):
        self.limit_reply(text)
        data = self.api(token, "POST", "/messages", {"text": text}, chat_id=chat_id)
        if not isinstance(data.get("message"), dict):
            raise ProviderError()
