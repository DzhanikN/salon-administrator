import secrets
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.main import create_app
from app.modules.delivery.email import TestMailbox as Mailbox


def config():
    return Settings(
        _env_file=None, postgres_host="127.0.0.1", postgres_port=55432,
        postgres_user="salon_app", postgres_db="salon_test",
        postgres_password=secrets.token_urlsafe(),
    )


@pytest.mark.parametrize("mode", ["development", "test"])
def test_explicit_local_mode_enables_mailbox(monkeypatch, mode):
    monkeypatch.setenv("APP_ENV", mode)
    with TestClient(create_app(config())) as client:
        assert isinstance(client.app.state.mail, Mailbox)


@pytest.mark.parametrize("mode", [None, "production"])
def test_production_no_implicit_mailbox(monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv("APP_ENV", raising=False)
    else:
        monkeypatch.setenv("APP_ENV", mode)
    settings = config()
    assert settings.app_env == "production"
    with TestClient(create_app(settings)) as client:
        assert client.app.state.mail is None
        assert not client.app.state.delivery.providers
    for injected in (Mailbox(), Mock()):
        with pytest.raises(RuntimeError, match="forbids injected"):
            with TestClient(create_app(settings, injected)):
                pytest.fail("Application accepted unsafe email configuration")


def test_unknown_mode_is_invalid(monkeypatch):
    monkeypatch.setenv("APP_ENV", "devlopment")
    with pytest.raises(ValidationError):
        config()
