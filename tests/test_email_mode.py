import secrets
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.main import create_app
from app.modules.delivery.email import EmailDelivery, TestMailbox as Mailbox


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
@pytest.mark.parametrize("injected", [False, True])
def test_production_rejects_missing_or_test_delivery(monkeypatch, mode, injected):
    if mode is None:
        monkeypatch.delenv("APP_ENV", raising=False)
    else:
        monkeypatch.setenv("APP_ENV", mode)
    settings = config()
    assert settings.app_env == "production"
    with pytest.raises(RuntimeError, match="requires a real email delivery adapter"):
        with TestClient(create_app(settings, Mailbox() if injected else None)):
            pytest.fail("Application accepted unsafe email configuration")


def test_production_uses_supplied_delivery(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    delivery = Mock(spec=EmailDelivery)
    with TestClient(create_app(config(), delivery)) as client:
        assert client.app.state.mail is delivery
        delivery.send.assert_not_called()


def test_unknown_mode_is_invalid(monkeypatch):
    monkeypatch.setenv("APP_ENV", "devlopment")
    with pytest.raises(ValidationError):
        config()
