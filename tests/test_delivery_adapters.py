import json
import secrets
import smtplib
import ssl
from unittest.mock import Mock
from urllib.parse import parse_qs
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.modules.delivery import providers
from app.modules.delivery.email import Email
from app.modules.delivery.guest import Verification
from app.modules.delivery.queue import Delivery
from tests.test_email_mode import config


def settings():
    return config().model_copy(update=dict(
        app_env="production", delivery_key=SecretStr(Fernet.generate_key().decode()),
        otp_key=SecretStr(Fernet.generate_key().decode()), smtp_host="smtp.example.test",
        smtp_user="sender", smtp_from="sender@example.test", smtp_password=SecretStr(secrets.token_hex()),
        sms_ru_api_id=SecretStr(secrets.token_hex()), sms_ru_sender="Example"))


def test_modes(monkeypatch):
    cfg = settings()
    assert set(Delivery(cfg).providers) == {"email", "sms"}
    assert set(Delivery(cfg.model_copy(update={"smtp_password": None})).providers) == {"sms"}
    assert set(Delivery(cfg.model_copy(update={"sms_ru_sender": ""})).providers) == {"email"}
    assert not Delivery(cfg.model_copy(update={"otp_key": None})).providers
    with pytest.raises(RuntimeError):
        Delivery(cfg.model_copy(update={"otp_key": cfg.delivery_key}))
    for mode in ("development", "test"):
        delivery = Delivery(cfg.model_copy(update={"app_env": mode}))
        assert delivery.local and delivery.providers == delivery.channels


@pytest.mark.parametrize("error,outcome", [(None, "accepted"), (TimeoutError(), "uncertain"),
                                           (smtplib.SMTPDataError(451, b""), "temporary"),
                                           (smtplib.SMTPDataError(550, b""), "failed")])
def test_smtp(monkeypatch, caplog, error, outcome):
    cfg = settings()
    smtp = Mock()
    smtp.return_value.send_message.return_value = {}
    smtp.return_value.send_message.side_effect = error
    monkeypatch.setattr(providers.smtplib, "SMTP_SSL", smtp)
    token = SecretStr(secrets.token_urlsafe(32))
    msg = Email("test@example.test", "reset", "alpha.example.test", token)
    assert Delivery(cfg).send("email", msg) == outcome
    args = smtp.call_args.kwargs
    assert args["timeout"] > 0 and args["context"].check_hostname
    assert args["context"].verify_mode == ssl.CERT_REQUIRED
    letter = smtp.return_value.send_message.call_args.args[0]
    assert letter["From"] == cfg.smtp_from and "https://alpha.example.test/#reset=" in letter.get_content()
    assert token.get_secret_value() not in caplog.text
    assert cfg.smtp_password.get_secret_value() not in caplog.text


@pytest.mark.parametrize("result,expected", [("ok", "accepted"), ("error", "failed"),
                                             ("missing", "uncertain"), ("timeout", "uncertain"),
                                             ("rate", "temporary"), ("invalid", "uncertain")])
def test_sms_ru(monkeypatch, caplog, result, expected):
    cfg = settings()
    number = "999" + str(secrets.randbelow(10**9)).zfill(9)
    code = str(secrets.randbelow(10**6)).zfill(6)
    message = Verification(uuid4(), SecretStr("+" + number), SecretStr(code))
    http = Mock()
    monkeypatch.setattr(providers, "HTTPSConnection", http)
    response = http.return_value.getresponse.return_value
    response.status = 429 if result == "rate" else 200
    item = (dict(status="ERROR", status_code=207) if result == "error"
            else dict(status="OK", status_code=100, sms_id=uuid4().hex))
    body = dict(status="OK", status_code=100, sms={} if result == "missing" else {number: item})
    response.read.return_value = b"?" if result == "invalid" else json.dumps(body).encode()
    if result == "timeout":
        response.read.side_effect = TimeoutError(code)
    assert Delivery(cfg).send("sms", message) == expected
    assert http.call_args.args == ("sms.ru",)
    assert http.call_args.kwargs["context"].check_hostname
    method, path, raw, _ = http.return_value.request.call_args.args
    assert (method, path) == ("POST", "/sms/send")
    fields = parse_qs(raw)
    assert fields["to"] == [number] and code in fields["msg"][0] and fields["json"] == ["1"]
    assert fields["api_id"] == [cfg.sms_ru_api_id.get_secret_value()]
    assert all(value not in caplog.text for value in (number, code, fields["api_id"][0]))
