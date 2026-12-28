from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from hashlib import sha256
from multiprocessing import get_context
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from fastapi.exceptions import RequestValidationError
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from starlette.requests import Request

from app import maintenance
from app.modules.access.security import field_errors
from app.modules.bots import adapters
from app.modules.delivery import worker
from app.modules.subscriptions import alerts
from tests.owner_support import admin, client, create
from tests.test_calendar import c, pytestmark, shift
from tests.test_maintenance import due


@pytest.mark.parametrize("value, expected", [
    ("0", 1), (-1, 60), ("bad", 60), ("3599", 3599), (3600, 3600),
    (3601, None), ("9" * 5000, None), ("Fri, 31 Dec 9999 23:59:59 GMT", None),
])
def test_delay(value, expected):
    assert adapters.retry_delay(value, 60) == expected


def test_date():
    now = datetime.now(timezone.utc)
    assert 58 <= adapters.retry_delay(format_datetime(now + timedelta(minutes=1)), 60) <= 60
    assert adapters.retry_delay(format_datetime(now - timedelta(days=1)), 60) == 1


@pytest.mark.parametrize("pause", [-1, 3601, 2147483647])
def test_sql_bound(client, pause):
    with pytest.raises(DBAPIError), client.app.state.engine.begin() as db:
        db.scalar(text("SELECT bot_slot(:key,25,:pause)"), dict(key=uuid4().hex * 2, pause=pause))


def test_sql_max(client):
    key = uuid4().hex * 2
    with client.app.state.engine.begin() as db:
        slot = text("SELECT bot_slot(:key,25,:pause)")
        assert db.scalar(slot, dict(key=key, pause=3600)) == 0
        assert db.scalar(slot, dict(key=key, pause=1)) == 0
        assert 3598 <= db.scalar(slot, dict(key=key, pause=0)) <= 3600


def test_long_hold(client, admin, caplog):
    engine = client.app.state.engine
    key = uuid4()
    token = uuid4().hex
    response = Mock(status=429)
    response.getheader.return_value = "7200"
    response.read.return_value = b'{"parameters":{"retry_after":1}}'
    with patch.object(adapters, "HTTPSConnection") as http:
        http.return_value.getresponse.return_value = response
        with pytest.raises(adapters.ProviderError) as err:
            adapters.Telegram(engine).connected(key).limited_call(token, None, "host", "GET", "/", {}, None)
        assert err.value.retry_after is None and not err.value.uncertain
    with patch.object(adapters, "request", return_value={}) as send:
        with pytest.raises(adapters.Throttled):
            adapters.Telegram(engine).connected(key).limited_call(token, None)
        adapters.Telegram(engine).connected(uuid4()).limited_call(token, None)
        assert send.call_count == 1
    assert token not in caplog.text and "7200" in caplog.text
    bucket = sha256(f"telegram:{key}".encode()).hexdigest()
    maintenance.clean(engine)
    with admin.begin() as db:
        ticket = db.scalar(text("""SELECT ticket FROM bot_rate WHERE bucket=:key
            AND resume_after>now()+interval '119 minutes'"""), {"key": bucket})
        assert ticket
        params = dict(key=bucket, ticket=ticket)
        resume = text("""UPDATE bot_rate SET ticket=NULL,resume_after=NULL,until=clock_timestamp()
            WHERE bucket=:key AND ticket=:ticket AND resume_after<=clock_timestamp()""")
        assert db.execute(resume, params).rowcount == 0
        db.execute(text("UPDATE bot_rate SET resume_after=now() WHERE bucket=:key"), params)
        assert db.execute(resume, params).rowcount == 1
        assert db.execute(resume, params).rowcount == 0
    with patch.object(adapters, "request", return_value={}) as send:
        adapters.Telegram(engine).connected(key).limited_call(token, None)
        assert send.call_count == 1


def test_before_network(client, monkeypatch, caplog):
    bot = adapters.Telegram(client.app.state.engine)
    token = uuid4().hex
    monkeypatch.setattr(bot, "reserve", Mock(side_effect=SQLAlchemyError(token)))
    with patch.object(bot, "call") as call, pytest.raises(adapters.Throttled) as err:
        bot.limited_call(token, None)
    assert not err.value.uncertain and not call.called and token not in caplog.text


def test_uncertain_receipt(client, monkeypatch):
    bot = adapters.Telegram(client.app.state.engine).connected(uuid4())
    error = adapters.ProviderError(uncertain=True)
    call = Mock(side_effect=error)
    monkeypatch.setattr(bot, "call", call)
    monkeypatch.setattr(bot, "reserve", Mock(side_effect=[uuid4(), SQLAlchemyError(), SQLAlchemyError()]))
    with pytest.raises(adapters.ProviderError) as err:
        bot.limited_call("", None)
    assert err.value is error and call.call_count == 1


def check_other_process(key):
    from app.core.config import Settings
    from app.core.database import build_engine

    engine = build_engine(Settings(app_env="test"))
    try:
        with patch.object(adapters, "request", return_value={}) as call:
            with pytest.raises(adapters.Throttled):
                adapters.Telegram(engine).connected(key).limited_call("", None)
            assert not call.called
    finally:
        engine.dispose()


@pytest.mark.parametrize("persistent", [False, True])
def test_lost_pause(client, monkeypatch, caplog, persistent):
    engine = client.app.state.engine
    key = uuid4()
    bot = adapters.Telegram(engine).connected(key)
    token = uuid4().hex
    error = adapters.ProviderError(120)
    original = bot.reserve
    failures = []

    def reserve(*args, **kwargs):
        if failures and (persistent or len(failures) == 1):
            failures.append(True)
            raise SQLAlchemyError(token)
        return original(*args, **kwargs)

    def rejected():
        failures.append(True)
        raise error

    monkeypatch.setattr(bot, "reserve", reserve)
    monkeypatch.setattr(bot, "call", rejected)
    with pytest.raises(adapters.ProviderError) as err:
        bot.limited_call(token, None)
    assert err.value is error and token not in caplog.text and len(failures) >= 2
    with get_context("spawn").Pool(1) as pool:
        pool.apply_async(check_other_process, (key,)).get(timeout=45)
    if not persistent:
        with pytest.raises(adapters.Throttled) as held:
            adapters.Telegram(engine).connected(key).limited_call(token, None)
        assert held.value.retry_after > 60


def test_nested(c):
    secret = uuid4().hex
    bad = dict(shift(c.branch), weekday=secret, **{secret: secret})
    response = c.http.put(c.path + "schedule", headers=c.auth, json={"shifts": [bad, bad], secret: secret})
    assert response.status_code == 422 and secret not in response.text
    details = response.json()["details"]
    assert [item["field"] for item in details] == ["body.shifts"]
    extra = dict(shift(c.branch), **{secret: secret})
    response = c.http.put(c.path + "schedule", headers=c.auth, json={"shifts": [extra]})
    assert response.status_code == 422 and response.json()["details"] == [] and secret not in response.text


def test_no_route():
    assert field_errors(Request({"type": "http"}), RequestValidationError([])) == []


def test_changed_domain(client, admin, monkeypatch):
    state = client.app.state
    slug, _ = create(client)
    due(admin, slug, 7)
    alerts.run(state.engine, state.delivery, slug)
    monkeypatch.setattr(state.delivery, "base", "changed.test")
    due(admin, slug, 1)
    alerts.run(state.engine, state.delivery, slug)
    assert worker.run(state.engine, state.delivery, slug) == 2
    with admin.connect() as db:
        assert db.execute(text("""SELECT state,payload IS NULL FROM contact_delivery
            WHERE company_id=resolve_company(:slug) AND kind='subscription' ORDER BY due_at"""),
            dict(slug=slug)).all() == [("cancelled", True), ("accepted", True)]
    assert len(state.mail.messages) == 2 and state.mail.messages[-1].host.endswith(".changed.test")


@pytest.mark.parametrize("interval, expected", [(60, 4), (15, 8)])
def test_cleanup_frequency(client, monkeypatch, interval, expected):
    state = client.app.state
    stop = Mock()
    ticks, queries, queues = [], [], []
    stop.is_set.side_effect = lambda: len(ticks) >= 31
    stop.wait.side_effect = ticks.append
    monkeypatch.setattr(maintenance, "monotonic", lambda: sum(ticks), raising=False)
    monkeypatch.setattr(maintenance.bookings, "run", lambda *args: queues.append(True))
    monkeypatch.setattr(alerts, "run", lambda *args: None)
    create(client)

    def count(conn, cursor, statement, *args):
        if "public.clean_" in statement:
            queries.append(statement)

    event.listen(state.engine, "before_cursor_execute", count)
    try:
        options = {} if interval == 60 else {"cleanup_interval": interval}
        assert maintenance.serve(state.engine, state.delivery, None, stop, **options) == 0
    finally:
        event.remove(state.engine, "before_cursor_execute", count)
    print("cleanup SQL", len(queries))
    assert ticks == [2] * 31 and len(queues) >= 31
    assert len(queries) == expected and len(set(queries)) == 2
