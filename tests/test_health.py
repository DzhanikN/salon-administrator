import os
import secrets
import socket
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.main import create_app


@pytest.fixture
def settings(monkeypatch):
    for name, value in {
        "APP_ENV": "test",
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": "55432",
        "POSTGRES_USER": "salon",
        "POSTGRES_DB": "salon_test",
        "POSTGRES_PASSWORD": secrets.token_hex(16),
    }.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=None)


def test_empty_password_is_invalid(settings, monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_live_does_not_connect(settings):
    app = create_app(settings)
    with TestClient(app) as client, patch.object(app.state.engine, "connect") as connect:
        response = client.get("/health/live")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        connect.assert_not_called()


def test_ready_queries_database(settings):
    app = create_app(settings)
    with TestClient(app) as client, patch.object(app.state.engine, "connect") as connect:
        connection = connect.return_value.__enter__.return_value
        connection.scalar.return_value = 1
        response = client.get("/health/ready")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        assert str(connection.scalar.call_args.args[0]) == "SELECT 1"


def test_db_connection_refused(settings):
    # Резервируем локальный порт без listen, чтобы к нему нельзя было подключиться.
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        settings.postgres_port = port.getsockname()[1]
        with TestClient(create_app(settings)) as client:
            response = client.get("/health/ready")
            assert response.status_code == 503
            assert response.json() == {"status": "unavailable"}
            assert client.get("/health/live").status_code == 200


@pytest.mark.skipif(os.getenv("RUN_POSTGRES_TESTS") != "1", reason="requires PostgreSQL")
def test_ready_with_postgresql():
    with TestClient(create_app(Settings(app_env="test"))) as client:
        response = client.get("/health/ready")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}


def test_openapi():
    paths = create_app().openapi()["paths"]
    assert {"/health/live", "/health/ready", "/api/v1/public/profile"} <= paths.keys()
    assert paths["/api/v1/me"]["get"]["security"]
    assert "404" in paths["/api/v1/public/profile"]["get"]["responses"]
    assert "503" in paths["/health/ready"]["get"]["responses"]
