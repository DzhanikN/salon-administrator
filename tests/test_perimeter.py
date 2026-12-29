import json
import logging
import secrets
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings, WorkerSettings
from app.core.migration_config import migration_settings
from app.core.observability import SafeFormatter, request_id
from app.main import create_app
from app.modules.access.security import Failure
from app.modules.bots.adapters import ProviderError


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in ("APP_ENV", "PLATFORM_PASSWORD", "PLATFORM_TOTP_KEY", "MIGRATION_USER"):
        monkeypatch.delenv(name, raising=False)
    for name, value in dict(POSTGRES_HOST="localhost", POSTGRES_PORT="5432",
                            POSTGRES_DB="unused", POSTGRES_USER="salon_app",
                            POSTGRES_PASSWORD=secrets.token_hex()).items():
        monkeypatch.setenv(name, value)
    file = tmp_path / ".env"
    file.write_text("APP_ENV=test\nMIGRATION_USER=owner\n")
    return file


def test_lazy(env, monkeypatch):
    app = create_app()
    for mode in ("test", "production"):
        if mode == "production":
            monkeypatch.setenv("APP_ENV", mode)
        with TestClient(app) as client:
            assert app.state.production == (mode == "production")
            for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
                result = client.get(path)
                assert result.status_code == (404 if app.state.production else 200)
                if result.status_code == 200 and path != "/openapi.json":
                    assert "content-security-policy" not in result.headers
            assert app.openapi()["paths"]


def test_scopes(env, monkeypatch):
    secret = secrets.token_hex()
    monkeypatch.setenv("MIGRATION_PASSWORD", secret)
    env.write_text(f"POSTGRES_USER=other\nPOSTGRES_PASSWORD=unused\nMIGRATION_USER=owner\n"
                   "PLATFORM_PASSWORD=\nAPP_ENV=test")
    assert not hasattr(WorkerSettings(), "platform_password")
    with pytest.raises(ValidationError):
        Settings()
    config = migration_settings()
    assert config.postgres_user == "owner" and config.postgres_password.get_secret_value() == secret
    assert not hasattr(config, "platform_password")
    for key in ("APP_EN", "APP_ENV", "MIGRATION_PASSWORD"):
        env.write_text(f"{key}={secret}")
        with pytest.raises(ValueError) as error:
            Settings()
        assert secret not in str(error.value)


def test_errors(env, caplog):
    app = create_app()
    secret = secrets.token_hex()
    incoming = str(uuid4())
    barrier = Barrier(4)

    @app.get("/fail/{value}")
    def fail(value: str):
        barrier.wait(timeout=10)
        raise RuntimeError(value)

    @app.get("/number/{value}")
    def number(value: int):
        raise ProviderError(42)

    @app.get("/deny/{status}")
    def deny(status: int):
        raise Failure(status, "denied")

    @app.get("/busy")
    def busy():
        raise Failure(503, "busy")

    headers = {"X-Request-ID": incoming, "Cookie": "x="+secret, "Authorization": secret}
    with TestClient(app, headers=headers) as client, ThreadPoolExecutor(4) as pool:
        results = list(pool.map(client.get, [f"/fail/{secret}?q={secret}"] * 4))
        for result in results:
            assert result.status_code == 500 and result.json()["code"] == "internal_error"
        for path, status in [("/health/live", 200), ("/"+secret, 404),
                             ("/deny/401", 401), ("/deny/403", 403),
                             ("/number/"+secret, 422), ("/number/1", 429), ("/busy", 503)]:
            result = client.get(path)
            assert result.status_code == status
            results.append(result)
        assert results[-2].headers["retry-after"] == "42"
        assert results[-1].headers["retry-after"] == "1"
    records = [r for r in caplog.records if r.name == "app.http"]
    lines = [SafeFormatter().format(r) for r in records]
    assert secret not in caplog.text + "".join(lines)
    entries = {item["request_id"]: item for item in map(json.loads, lines)}
    assert len(entries) == len(records) == len(results)
    for result in results:
        rid = result.headers["x-request-id"]
        assert rid != incoming and UUID(rid).version == 4
        assert entries[rid]["status"] == result.status_code
        assert "strict-transport-security" not in result.headers
        assert result.headers["x-content-type-options"] == "nosniff"
        assert "default-src 'none'" in result.headers["content-security-policy"]
        if result.status_code >= 400:
            assert result.json()["request_id"] == rid and secret not in result.text
            assert result.headers["cache-control"] == "no-store"
        if result.status_code == 500:
            assert entries[rid]["route"] == "/fail/{value}" and entries[rid]["failed"]
    assert request_id.get() is None


def test_direct(env):
    with TestClient(create_app(Settings(app_env="production")),
                    base_url="https://mint.salon.test") as client:
        result = client.get("/health/live", headers={"X-Forwarded-Proto": "https",
                                                    "X-Forwarded-For": "127.0.0.1"})
        assert result.status_code == 400
        assert "strict-transport-security" not in result.headers


@pytest.mark.parametrize("name", ["uvicorn.error", "sqlalchemy.engine", "app.maintenance"])
def test_diagnostics(name):
    secret = secrets.token_hex()
    record = logging.LogRecord(name, logging.ERROR, "", 1, "failed %s", (secret,),
                               (RuntimeError, RuntimeError(secret), None))
    assert secret not in SafeFormatter().format(record)


def test_process_logs():
    # Настраиваем реальные обработчики отдельно от pytest и его caplog.
    marker = secrets.token_hex()
    result = subprocess.run([sys.executable, "-c", """
import logging, sys
from app.core.observability import configure_logging
configure_logging()
marker = sys.stdin.read()
for name in ("uvicorn.access", "uvicorn.error", "sqlalchemy.engine", "app.maintenance"):
    try:
        raise RuntimeError(marker)
    except RuntimeError:
        logging.getLogger(name).exception("failed %s", marker)
raise RuntimeError(marker)
"""], input=marker, capture_output=True, text=True)
    assert result.returncode != 0 and marker not in result.stderr + result.stdout
    lines = [json.loads(line) for line in result.stderr.splitlines()]
    assert len(lines) == 4 and all(line["event"] == "diagnostic" for line in lines)
