import secrets
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from app.modules.bots.adapters import Max, ProviderError, Telegram
from app.modules.bots.service import Bots
from app.modules.bots.vault import Vault
from tests.owner_support import admin, client
from tests.test_catalog import Catalog, pytestmark
from tests.test_guest import parallel
from tests.test_team import enroll

BASE = "/api/v1/business/bots/"


class Fake:
    def __init__(self, adapter):
        self.header = adapter.header
        self.parse = adapter.parse
        self.tokens = {}
        self.webhooks = {}
        self.sent = []
        self.answers = []
        self.buttons = []
        self.failure = None
        self.installs = 0

    def issue(self, bot):
        token = secrets.token_urlsafe(32)
        self.tokens[token] = bot
        return token

    def identify(self, token):
        if self.failure:
            raise self.failure
        if token not in self.tokens:
            raise ProviderError()
        return self.tokens[token]

    def hooks(self, token):
        hook = self.webhooks.get(self.identify(token))
        return {hook[0]} if hook else set()

    def install(self, token, url, secret):
        bot = self.identify(token)
        assert bot not in self.webhooks
        self.webhooks[bot] = url, secret
        self.installs += 1

    def remove(self, token, url):
        assert self.webhooks.pop(self.identify(token))[0] == url

    def answer(self, token, callback_id):
        self.answers.append((self.identify(token), callback_id))

    def reply(self, token, chat_id, text, buttons=()):
        self.buttons.append(buttons)
        self.sent.append((self.identify(token), chat_id, text))


@pytest.fixture
def providers(client, tmp_path):
    adapters = {"telegram": Fake(Telegram()), "max": Fake(Max())}
    vault = Vault(str(tmp_path), Fernet.generate_key().decode())
    client.app.state.bots = Bots("example.test", vault, adapters)
    return adapters


@pytest.mark.parametrize("channel", ["telegram", "max"])
def test_isolated_bots(client, providers, channel, tmp_path, caplog):
    a, b = Catalog(client), Catalog(client)
    fake = providers[channel]
    path = BASE + channel
    token, other = fake.issue(1), fake.issue(2)

    def put(auth, value):
        return client.put(path, headers=auth, json={"token": value})

    assert put({**a.auth, **b.public}, token).status_code == 401
    first = put(a.auth, token)
    assert first.status_code == 200 and token not in first.text
    info = first.json()
    assert put(a.auth, token).json() == info
    assert put(a.auth, other).status_code == 409
    assert put(b.auth, token).status_code == 409
    assert put(b.auth, other).status_code == 200
    assert fake.installs == 2
    url, secret = fake.webhooks[1]
    assert url.startswith("https://api.example.test/") and url != fake.webhooks[2][0]
    hook = urlsplit(url).path
    headers = {"Host": "api.example.test", fake.header: secret}
    data = ({"update_id": 10, "message": {"chat": {"id": 123}}} if channel == "telegram"
            else {"update_type": "message_created",
                  "message": {"body": {"mid": uuid4().hex}, "recipient": {"chat_id": 123}}})

    def deliver():
        return client.post(hook, headers=headers, json=data)

    assert client.post(hook, headers=a.public, json=data).status_code == 404
    assert client.post(hook, headers={"Host": headers["Host"]}, content=b"{").status_code == 403
    assert client.post(hook, headers=[*headers.items(), (fake.header, secret)],
                       json=data).status_code == 403
    assert client.post(hook, headers=headers, content=b"{").status_code == 400
    assert client.post(hook, headers={**headers, fake.header: fake.webhooks[2][1]},
                       content=b"{").status_code == 403
    assert client.post(hook, headers={**headers}, json=dict(data, company_id=b.cid)).status_code == 400
    assert [r.status_code for r in parallel(deliver, deliver)] == [200, 200]
    with client.app.state.engine.begin() as db:
        for cid, count in [(None, 0), (b.cid, 0), (a.cid, 1)]:
            if cid:
                db.execute(text("SELECT set_config('app.company_id',:id,true)"), {"id": cid})
            assert db.scalar(text("SELECT count(*) FROM bot_receipt")) == count
            assert db.scalar(text("SELECT count(*) FROM bot_connection")) == int(bool(cid))
    replacement = fake.issue(1)
    args = {"id": info["id"], "version": 1}
    for owner, value in [(b, replacement), (a, other)]:
        assert client.post(path + "/rotate", headers=owner.auth,
                           json=dict(args, token=value)).status_code == 409
    del fake.tokens[token]
    for _ in range(2):
        result = client.post(path + "/rotate", headers=a.auth, json=dict(args, token=replacement))
        assert result.json()["version"] == 2
    assert client.post(path + "/check", headers=a.auth).status_code == 200
    assert client.delete(path, headers=a.auth, params=args).status_code == 409
    for _ in range(2):
        assert client.delete(path, headers=a.auth, params=dict(args, version=2)).status_code == 204
    assert deliver().status_code == 404
    assert client.post(path + "/check", headers=b.auth).status_code == 200
    assert set(fake.webhooks) == {2}
    files = list(tmp_path.iterdir())
    assert len(files) == 1 and other.encode() not in files[0].read_bytes()
    for value in (token, replacement, secret, other):
        assert value not in caplog.text + first.text + result.text
    params = client.get(path, headers=b.auth).json()
    fake.failure = ProviderError()
    assert client.delete(path, headers=b.auth, params=params).status_code == 502
    assert client.delete(path, headers=b.auth, params=dict(params, local_only=True)).status_code == 204
    assert not list(tmp_path.iterdir())
    assert set(fake.webhooks) == {2}


def test_race_and_provider_errors(client, providers, monkeypatch):
    a, b = Catalog(client), Catalog(client)
    fake = providers["max"]
    token = fake.issue(1)
    path = BASE + "max"

    def put(c):
        return client.put(path, headers=c.auth, json={"token": token})

    fake.failure = ProviderError(17)
    assert put(a).headers["Retry-After"] == "17"
    fake.failure = ProviderError()
    assert put(a).status_code == 502
    fake.failure = None
    fake.webhooks[1] = ("https://other.invalid/", secrets.token_hex())
    assert put(a).status_code == 409
    assert fake.webhooks.pop(1)[0] == "https://other.invalid/"
    install = fake.install

    def lost(*args):
        install(*args)
        raise ProviderError()

    monkeypatch.setattr(fake, "install", lost)
    results = parallel(lambda: put(a), lambda: put(b))
    assert sorted(r.status_code for r in results) == [409, 502]
    owner = a if results[0].status_code == 502 else b
    assert put(owner).status_code == 200
    assert fake.installs == 1
    fake.webhooks[1] = ("https://other.invalid/", secrets.token_hex())
    assert client.post(path + "/check", headers=owner.auth).status_code == 409
    args = client.get(path, headers=owner.auth).json()
    assert client.delete(path, headers=owner.auth, params=args).status_code == 204
    assert fake.webhooks[1][0] == "https://other.invalid/"


def test_owner_only(client, providers):
    c = Catalog(client).populate()
    c.slug = c.public["Host"].split(".")[0]
    for role in ("branch_manager", "staff"):
        _, auth = enroll(c, role)
        token = providers["telegram"].issue(1)
        assert client.put(BASE + "telegram", headers=auth, json={"token": token}).status_code == 403
        assert client.get(BASE + "telegram", headers=auth).status_code == 403
    assert not providers["telegram"].webhooks
