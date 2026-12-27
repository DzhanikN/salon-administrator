import secrets
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.config import Settings
from app.core.database import build_engine
from app.core.migration_config import migration_settings
from app.main import create_app
from app.modules.delivery.email import TestMailbox as Mailbox

API = "/api/v1"
REGISTER = {"Host": "register.example.test"}


def headers(slug, token=None):
    result = {"Host": f"{slug}.example.test"}
    if token:
        result["Authorization"] = f"Bearer {token}"
    return result


@pytest.fixture(scope="module")
def admin():
    config = migration_settings()
    if not config.postgres_db.endswith("_test"):
        pytest.fail("Use a dedicated PostgreSQL database ending in _test")
    engine = build_engine(config, migration=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def client(admin):
    with admin.begin() as db:
        db.execute(text("""UPDATE delivery_limits SET sms_platform=10000,sms_company=100,
            sms_number=20,verification=10,contact=5,source=60,registration_source=60,registration_contact=5"""))
        db.execute(text("DELETE FROM delivery_bucket"))
    mail = Mailbox()
    app = create_app(Settings(app_env="test", base_domain="example.test",
                              platform_totp_key=Fernet.generate_key().decode()), mail)
    with TestClient(app, client=(uuid4().hex, 1234)) as http:
        yield http
    with admin.begin() as conn:
        for email in {msg.recipient for msg in mail.messages}:
            ids = conn.scalars(text("DELETE FROM registration WHERE email=:email RETURNING company_id"),
                               {"email": email}).all()
            for company_id in filter(None, ids):
                conn.execute(text("SELECT set_config('app.company_id', :id, true)"),
                             {"id": str(company_id)})
                for table in ("bot_connection", "platform_audit", "subscription_outbox", "subscription_period",
                              "appointment_outbox", "appointment_result", "appointment_history",
                              "appointment", "account_session", "client_account",
                              "guest_session", "guest_challenge", "client",
                              "member_branch", "owner_event", "login_session", "member",
                              "calendar_rule", "offering", "staff_branch", "staff", "branch", "service",
                              "trial", "company_profile"):
                    conn.execute(text(f"DELETE FROM {table} WHERE company_id=:id"), {"id": company_id})
                conn.execute(text("DELETE FROM company WHERE id=:id"), {"id": company_id})


def challenge(client, email=None, slug=None):
    email = email or f"{uuid4().hex}@example.org"
    response = client.post(API + "/registration/challenges", headers=REGISTER, json={"email": email})
    assert response.status_code == 202
    mail = client.app.state.mail.messages[-1]
    assert mail.recipient == email and mail.purpose == "register"
    token = mail.token.get_secret_value()
    assert token not in response.text
    return {
        "token": token, "password": secrets.token_urlsafe(24), "name": "Salon",
        "slug": slug or uuid4().hex, "timezone": "Europe/Berlin",
    }, email


def confirm(client, body, key=None):
    return client.post(API + "/companies", json=body,
                       headers={**REGISTER, "Idempotency-Key": str(key or uuid4())})


def create(client):
    body, email = challenge(client)
    response = confirm(client, body)
    assert response.status_code == 201
    return body["slug"], {"email": email, "password": body["password"]}


def login(client, slug, credentials):
    return client.post(API + "/auth/sessions", headers=headers(slug), json=credentials)


def authenticated(client, slug, credentials):
    result = login(client, slug, credentials)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    return headers(slug, result.json()["access_token"])
