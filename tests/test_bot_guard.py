import json
import os
from hashlib import sha256
from multiprocessing import get_context
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app import maintenance
from app.core.config import Settings
from app.core.database import build_engine
from app.modules.bots import adapters, worker
from app.modules.bots.service import Bots
from scripts import bot_guard_report as guard
from tests.owner_support import admin, client
from tests.test_bot_flow import Chat
from tests.test_bots import providers
from tests.test_catalog import Catalog, pytestmark


def crash_on_send(slug):
    settings = Settings(app_env="test")
    assert settings.postgres_db.endswith("_test")
    engine = build_engine(settings)
    vault = Mock()
    vault.get.return_value = (uuid4().hex, uuid4().hex)
    bots = Bots("example.test", vault, {"max": adapters.Max(engine)})
    # Завершаем дочерний процесс без finally после фиксации bot_begin.
    with patch.object(adapters, "request", side_effect=lambda *args: os._exit(23)):
        worker.run(engine, slug, bots)


@pytest.fixture
def queued(client, providers, admin):
    company = Catalog(client)
    chat = Chat(company, providers, admin, "max")
    chat.send("/start")
    state = client.app.state
    state.bots.adapters["max"] = adapters.Max(state.engine)
    key = chat.path.split("/")[-1]
    return state, company.public["Host"].split(".")[0], key


def test_process_death(queued, admin, monkeypatch, capsys):
    state, slug, key = queued
    process = get_context("spawn").Process(target=crash_on_send, args=(slug,))
    process.start()
    process.join(timeout=45)
    if process.is_alive():
        process.terminate()
        process.join()
    assert process.exitcode == 23

    bucket = sha256(f"max:{key}".encode()).hexdigest()
    ref = sha256(bucket.encode()).hexdigest()[:16]
    assert all(row["ref"] != ref for row in guard.report(admin)["review"])
    with admin.begin() as db:
        ticket = db.scalar(text("""UPDATE bot_rate SET starts=ARRAY[now()-interval '6 minutes']
            WHERE bucket=:bucket AND until='infinity' AND resume_after IS NULL RETURNING ticket"""),
            dict(bucket=bucket))
        assert ticket
        assert db.execute(text("""UPDATE bot_reply SET due_at=now()-interval '1 second'
            WHERE connection_id=:key AND phase='sending'"""), dict(key=key)).rowcount == 1

    maintenance.clean(state.engine)
    with patch.object(adapters, "request") as network:
        for _ in range(2):
            assert worker.run(state.engine, slug, state.bots) == 0
        with pytest.raises(adapters.Throttled):
            adapters.Max(state.engine).connected(key).limited_call(uuid4().hex, None)
        network.assert_not_called()

    monkeypatch.setattr("sys.argv", ["bot_guard_report"])
    capsys.readouterr()
    assert guard.main() == 1
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["stale"] >= 1 and result["oldest_seconds"] >= 360
    assert any(r["ref"] == ref and r["age_seconds"] >= 360 for r in result["review"])
    assert all(value not in output for value in (key, str(ticket), bucket, slug))
    monkeypatch.setattr("sys.argv", ["bot_guard_report", "--metrics"])
    assert guard.main() == 0
    metrics = capsys.readouterr().out
    assert f"salon_bot_guard_stale {result['stale']}\n" in metrics
    assert ref not in metrics and "{" not in metrics
    with admin.connect() as db:
        assert db.scalar(text("SELECT ticket FROM bot_rate WHERE bucket=:bucket"),
                         dict(bucket=bucket)) == ticket
        assert db.execute(text("SELECT phase,attempts FROM bot_reply WHERE connection_id=:key"),
                          dict(key=key)).one() == ("uncertain", 1)


def test_diagnostic_scope(client, admin):
    with pytest.raises(DBAPIError):
        guard.report(client.app.state.engine)
    with pytest.raises(DBAPIError):
        guard.report(client.app.state.platform)
    with pytest.raises(ValueError):
        guard.report(admin, 0)
    # Отдельная ручная пауза не является потерянной квитанцией.
    keys = [uuid4().hex * 2 for _ in range(2)]
    with admin.begin() as db:
        db.execute(text("""INSERT INTO bot_rate(bucket,starts,until,ticket,resume_after)
            VALUES (:held,ARRAY[now()-interval '1 hour'],'infinity',gen_random_uuid(),'infinity'),
                   (:missing,'{}','infinity',gen_random_uuid(),NULL)"""),
                   dict(held=keys[0], missing=keys[1]))
    try:
        report = guard.report(admin)
        refs = {row["ref"] for row in report["review"]}
        assert sha256(keys[0].encode()).hexdigest()[:16] not in refs
        assert sha256(keys[1].encode()).hexdigest()[:16] in refs
        assert report["unknown"] >= 1
    finally:
        with admin.begin() as db:
            db.execute(text("DELETE FROM bot_rate WHERE bucket IN (:a,:b)"), dict(a=keys[0], b=keys[1]))


def test_worker_429_after_receipt_failure(queued, admin):
    state, slug, key = queued
    writes = []

    def fail_once(conn, cursor, statement, *args):
        if "public.bot_finish" in statement:
            writes.append(True)
            if len(writes) == 1:
                raise SQLAlchemyError()

    response = Mock(status=429)
    response.getheader.return_value = "120"
    response.read.return_value = b"{}"
    event.listen(state.engine, "before_cursor_execute", fail_once)
    try:
        with patch.object(adapters, "HTTPSConnection") as http:
            http.return_value.getresponse.return_value = response
            assert worker.run(state.engine, slug, state.bots) == 1
            assert worker.run(state.engine, slug, state.bots) == 0
            assert http.return_value.request.call_count == 1
    finally:
        event.remove(state.engine, "before_cursor_execute", fail_once)
    assert len(writes) == 2
    with admin.connect() as db:
        assert db.execute(text("""SELECT phase,error,attempts,lease IS NULL,
            due_at>now()+interval '110 seconds' FROM bot_reply WHERE connection_id=:key"""),
            dict(key=key)).one() == ("ready", "temporary", 1, True, True)
        assert db.scalar(text("""SELECT ticket IS NULL AND until>now()+interval '110 seconds'
            FROM bot_rate WHERE bucket=:bucket"""),
            dict(bucket=sha256(f"max:{key}".encode()).hexdigest()))
