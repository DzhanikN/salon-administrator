"""Сравнимый с 0020 проход очереди. Время подготовки не входит в замер."""
from functools import partial
from threading import Barrier
from time import perf_counter, sleep
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.modules.bots import adapters, worker
from tests.owner_support import admin, client
from tests.test_bot_flow import Chat
from tests.test_bots import providers
from tests.test_catalog import Catalog, pytestmark
from tests.test_guest import parallel


@pytest.mark.parametrize("bots, per_bot", [(1, 20), (2, 10), (2, 20)])
def test_delayed_batch(client, admin, providers, monkeypatch, bots, per_bot):
    state = client.app.state
    calls, slugs, companies = [], [], []
    fake = providers["telegram"]

    def issue(bot):
        token = f"{bot}:{uuid4().hex}"
        fake.tokens[token] = bot
        return token

    monkeypatch.setattr(fake, "issue", issue)
    for index in range(bots):
        company = Catalog(client)
        companies.append(company.cid)
        slugs.append(company.public["Host"].split(".")[0])
        for offset in range(per_bot):
            Chat(company, providers, admin, "telegram", bot=index + 1,
                 user=index * per_bot + offset + 1).send("/start")

    first = Barrier(bots)

    def network(host, method, path, headers, body):
        chat = body["chat_id"]
        # Первые запросы обоих подключений должны одновременно войти в сеть.
        if (chat - 1) % per_bot == 0:
            first.wait(timeout=10)
        sleep(0.05)
        calls.append(chat)
        return dict(ok=True, result={})

    monkeypatch.setattr(adapters, "request", network)
    state.bots.adapters["telegram"] = adapters.Telegram(state.engine)
    runs = [partial(worker.run, state.engine, slug, state.bots) for slug in slugs]
    start = perf_counter()
    counts = parallel(*runs)
    elapsed = perf_counter() - start
    assert counts == [per_bot] * bots
    assert sorted(calls) == list(range(1, bots * per_bot + 1))
    with admin.connect() as db:
        for cid in companies:
            assert db.scalar(text("""SELECT count(*) FROM bot_reply WHERE company_id=:cid
                AND phase='sent' AND sent AND attempts=1"""), dict(cid=cid)) == per_bot
    print(f"batch {bots}x{per_bot} delay=50ms total={elapsed:.3f}s")
