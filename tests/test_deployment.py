import json
import secrets
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from deploy import runtime, watch


def counts():
    queue = dict(pending=0, age=0, uncertain=0, failed=0, limited=0)
    return dict(at=1000, heartbeat=1000, stale=0, paused=0, unknown=0,
                queues=dict(bot=queue.copy(), contact=queue.copy()))


def test_watchdog(tmp_path, monkeypatch):
    data = counts()
    assert watch.snapshot(data, 1001) == []
    assert watch.snapshot(data, 1120) == ["нет свежих данных"]
    assert watch.snapshot(data, 999) == ["нет свежих данных"]
    data.update(heartbeat=800, paused=1, stale=1, unknown=1)
    data["queues"]["contact"].update(failed=1, age=360)
    data["queues"]["bot"].update(uncertain=1, pending=1001)
    assert set(watch.snapshot(data, 1010)) == {
        "paused", "stale", "unknown", "heartbeat", "contact.failed",
        "contact.age", "bot.uncertain", "bot.pending"}
    monkeypatch.setattr(watch.shutil, "disk_usage", lambda _: SimpleNamespace(free=0, total=100))
    (tmp_path / "metrics").mkdir()
    (tmp_path / "metrics/current").write_text("{}")
    assert set(watch.local(tmp_path, tmp_path)) == {
        "нет свежих данных", "мало места", "нет копии"}


@pytest.mark.parametrize("role", ["api", "scheduler"])
@pytest.mark.parametrize("bad", ["reuse", "mode", "smtp", "typo", "domain", "timeouts"])
def test_invalid_production(role, bad, monkeypatch):
    values = {k: Fernet.generate_key().decode() for k in ("otp", "vault", "delivery", "totp")}
    values.update(platform=secrets.token_urlsafe(), app=secrets.token_urlsafe(), channels="{}")
    if bad == "reuse":
        values["vault"] = values["otp"]
    if bad in ("smtp", "typo"):
        values["channels"] = json.dumps({"SMTP_HOST" if bad == "smtp" else "SMPT_HOST": "example.org"})
    monkeypatch.setattr(runtime, "secret", values.__getitem__)
    monkeypatch.setattr(runtime.os, "environ", dict(
        APP_ENV="test" if bad == "mode" else "production",
        BASE_DOMAIN="invalid" if bad == "domain" else "salon.test",
        POSTGRES_HOST="db", POSTGRES_PORT="5432", POSTGRES_DB="salon", POSTGRES_USER="salon_app",
        DB_LOCK_MS="20000" if bad == "timeouts" else "1000"))
    with pytest.raises(ValueError):
        runtime.configure(role)
