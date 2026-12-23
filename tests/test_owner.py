import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import build_engine
from app.core.migration_config import migration_settings
from app.main import create_app
from app.modules.access import registration
from app.modules.access.security import digest, matches
from app.modules.delivery.email import TestMailbox as Mailbox
from app.modules.subscriptions.models import trial_status

pytestmark = pytest.mark.skipif(os.getenv("RUN_POSTGRES_TESTS") != "1", reason="requires PostgreSQL")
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
    mail = Mailbox()
    app = create_app(Settings(app_env="test", base_domain="example.test"), mail)
    with TestClient(app, client=(uuid4().hex, 1234)) as http:
        yield http
    with admin.begin() as conn:
        for email in {msg.recipient for msg in mail.messages}:
            ids = conn.scalars(text("DELETE FROM registration WHERE email=:email RETURNING company_id"),
                               {"email": email}).all()
            for company_id in filter(None, ids):
                conn.execute(text("SELECT set_config('app.company_id', :id, true)"),
                             {"id": str(company_id)})
                for table in ("owner_event", "login_session", "member", "trial", "company_profile"):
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


def test_confirm_atomic_replay_and_hashes(client, admin):
    body, email = challenge(client)
    slug = body["slug"]
    path = API + "/registration/subdomains/" + slug
    assert client.get(path, headers=REGISTER).json()["available"]
    assert client.get(API + "/registration/subdomains/www", headers=REGISTER).json() == {"available": False}
    assert client.get(path, headers=headers(slug)).status_code == 404
    assert login(client, slug, {"email": email, "password": body["password"]}).status_code == 404
    key = uuid4()
    result = confirm(client, body, key)
    assert result.status_code == 201
    assert not client.get(path, headers=REGISTER).json()["available"]
    assert confirm(client, body, key).json() == result.json()
    assert confirm(client, {**body, "name": "Other"}, key).status_code == 409
    assert confirm(client, body).status_code == 400
    assert client.get(API + "/public/profile", headers=headers(slug)).json()["name"] == "Salon"
    auth = authenticated(client, slug, {"email": email.upper(), "password": body["password"]})
    with admin.begin() as conn:
        conn.execute(text("SELECT set_config('app.company_id', :id, true)"),
                     {"id": result.json()["company_id"]})
        row = conn.execute(text("""
            SELECT m.password_hash, m.verified_at, t.starts_at, r.digest, s.digest
            FROM member m JOIN trial t USING(company_id) JOIN registration r USING(company_id)
            JOIN login_session s USING(company_id) WHERE m.email=:email
        """), {"email": email}).one()
        assert row[0].startswith("$argon2id$") and matches(row[0], body["password"])
        assert row[1] == row[2]
        assert row[3] == digest(body["token"])
        assert row[4] == digest(auth["Authorization"].split()[1])


def test_parallel_confirmation_same_token(client):
    body, _ = challenge(client)
    key = uuid4()
    barrier = Barrier(2)

    def send():
        barrier.wait(timeout=10)
        return confirm(client, body, key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(send) for _ in range(2)]
        first, second = [future.result() for future in futures]
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    assert confirm(client, body).status_code == 400


def test_challenge_rate_limit(client):
    email = f"{uuid4().hex}@example.org"
    for _ in range(5):
        challenge(client, email)
    result = client.post(API + "/registration/challenges", headers=REGISTER, json={"email": email})
    assert result.status_code == 429
    assert len(client.app.state.mail.messages) == 5


def test_slug_race(client, admin):
    slug = uuid4().hex
    bodies = [challenge(client, slug=s)[0] for s in (slug, slug.upper())]
    barrier = Barrier(2)

    def send(body):
        barrier.wait(timeout=10)
        return confirm(client, body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, bodies))
    assert sorted(r.status_code for r in results) == [201, 409]
    assert next(r for r in results if r.status_code == 409).json()["code"] == "slug_taken"
    with admin.begin() as conn:
        cid = conn.scalar(text("SELECT id FROM company WHERE slug=:s"), {"s": slug})
        conn.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": str(cid)})
        for table in ("company_profile", "member", "trial", "owner_event"):
            assert conn.scalar(text(f"SELECT count(*) FROM {table} WHERE company_id=:id"), {"id": cid}) == 1


def test_rollback_allows_retry(client, admin, monkeypatch):
    body, email = challenge(client)
    original = registration.start_trial

    def fail(db, *args):
        original(db, *args)
        db.flush()
        raise RuntimeError("injected failure")

    with monkeypatch.context() as patch:
        patch.setattr(registration, "start_trial", fail)
        with pytest.raises(RuntimeError, match="injected"):
            confirm(client, body)
    with admin.begin() as conn:
        assert not conn.scalar(text("SELECT id FROM company WHERE slug=:s"), {"s": body["slug"]})
        assert conn.scalar(text("SELECT used_at IS NULL FROM registration WHERE email=:e"), {"e": email})
    assert confirm(client, body).status_code == 201


def test_wrong_password_and_rate_limit(client):
    slug, credentials = create(client)
    for _ in range(5):
        result = login(client, slug, {**credentials, "password": secrets.token_urlsafe()})
        assert result.status_code == 401
    assert login(client, slug, credentials).status_code == 429


def test_expired_and_replaced_registration(client, admin):
    first, email = challenge(client)
    second, _ = challenge(client, email=email)
    assert confirm(client, first).status_code == 400
    with admin.begin() as conn:
        conn.execute(text("UPDATE registration SET expires_at=now() WHERE email=:e"), {"e": email})
    assert confirm(client, second).status_code == 400
    invalid = confirm(client, {**second, "password": "x"})
    assert invalid.status_code == 422 and second["token"] not in invalid.text


def test_profile_tenant_boundary_and_logout(client):
    slug, credentials = create(client)
    other, other_creds = create(client)
    session = authenticated(client, slug, credentials)
    foreign = {**session, **headers(other)}
    profile = API + "/business/profile"
    for path in (API + "/me", profile):
        assert client.get(path, headers=headers(slug)).status_code == 401
        assert client.get(path, headers=foreign).status_code == 401
        assert client.get(path, headers=session).status_code == 200
    data = {"name": "New", "manual_confirmation": True}
    assert client.patch(profile, headers=foreign, json=data).status_code == 401
    assert client.patch(profile, headers=session, json=data).json()["manual_confirmation"]
    assert client.patch(profile, headers=session, json={"company_id": str(uuid4())}).status_code == 422
    assert client.get(profile, headers=authenticated(client, other, other_creds)).json()["name"] == "Salon"
    assert "manual_confirmation" not in client.get(API + "/public/profile", headers=headers(slug)).json()
    assert client.delete(API + "/auth/sessions/current", headers=session).status_code == 204
    assert client.get(API + "/me", headers=session).status_code == 401


@pytest.mark.parametrize("change", ["membership", "expiry"])
def test_membership_and_session_expiry(client, admin, change):
    slug, credentials = create(client)
    session = authenticated(client, slug, credentials)
    current = client.get(API + "/me", headers=session).json()
    with admin.begin() as conn:
        conn.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": current["company_id"]})
        sql = ("UPDATE member SET active=false WHERE id=:id" if change == "membership" else
               "UPDATE login_session SET expires_at=now() WHERE member_id=:id")
        conn.execute(text(sql), {"id": current["id"]})
    assert client.get(API + "/me", headers=session).status_code == 401


def test_recovery(client, admin):
    slug, credentials = create(client)
    other, _ = create(client)
    sessions = [authenticated(client, slug, credentials) for _ in range(2)]
    path = API + "/auth/password-resets"
    unknown = client.post(path, headers=headers(slug), json={"email": "unknown@example.org"})

    def reset():
        response = client.post(path, headers=headers(slug), json={"email": credentials["email"]})
        assert response.status_code == unknown.status_code == 202 and response.json() == unknown.json()
        mail = client.app.state.mail.messages[-1]
        assert mail.purpose == "reset"
        return {"token": mail.token.get_secret_value(), "password": secrets.token_urlsafe(24)}

    expired = reset()
    cid = client.get(API + "/me", headers=sessions[0]).json()["company_id"]
    with admin.begin() as conn:
        conn.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": cid})
        assert conn.scalar(text("UPDATE member SET reset_until=now() WHERE company_id=:id "
                                "RETURNING reset_digest"), {"id": cid}) == digest(expired["token"])
    assert client.post(path + "/confirm", headers=headers(slug), json=expired).status_code == 400
    body = reset()
    assert client.post(path + "/confirm", headers=headers(other), json=body).status_code == 400
    assert client.post(path + "/confirm", headers=headers(slug), json=body).status_code == 204
    assert client.post(path + "/confirm", headers=headers(slug), json=body).status_code == 400
    for session in sessions:
        assert client.get(API + "/me", headers=session).status_code == 401
    assert login(client, slug, credentials).status_code == 401
    authenticated(client, slug, {**credentials, "password": body["password"]})


def test_owner_tables_rls(client):
    a, first = create(client)
    b, second = create(client)
    session_a = authenticated(client, a, first)
    session_b = authenticated(client, b, second)
    company_a = client.get(API + "/me", headers=session_a).json()["company_id"]
    company_b = client.get(API + "/me", headers=session_b).json()["company_id"]
    with client.app.state.engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": company_a})
        for table in ("member", "login_session", "trial"):
            assert conn.scalars(text(f"SELECT company_id FROM {table}")).all() == [UUID(company_a)]
        change = conn.execute(text("UPDATE member SET active=false WHERE company_id=:id"),
                              {"id": company_b})
        assert change.rowcount == 0
    assert client.get(API + "/me", headers=session_b).status_code == 200


def test_concurrent_recovery(client):
    slug, credentials = create(client)
    path = API + "/auth/password-resets"
    client.post(path, headers=headers(slug), json={"email": credentials["email"]})
    token = client.app.state.mail.messages[-1].token.get_secret_value()
    barrier = Barrier(2)

    def submit():
        barrier.wait(timeout=10)
        return client.post(path + "/confirm", headers=headers(slug),
                           json={"token": token, "password": secrets.token_urlsafe(24)}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit) for _ in range(2)]
        assert sorted(f.result() for f in futures) == [204, 400]


def test_exact_trial_boundary(client):
    slug, credentials = create(client)
    session = authenticated(client, slug, credentials)
    data = client.get(API + "/me", headers=session).json()
    start, end = [datetime.fromisoformat(data[k].replace("Z", "+00:00"))
                  for k in ("trial_start", "trial_end")]
    assert end - start == timedelta(hours=720)
    assert data["trial_active"]
    with Session(client.app.state.engine) as db, db.begin():
        db.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": data["company_id"]})
        step = timedelta(microseconds=1)
        for moment, expected in [(start - step, False), (start, True), (end - step, True),
                                 (end, False), (end + step, False)]:
            _, active = trial_status(db, UUID(data["company_id"]), moment)
            assert active is expected


@pytest.fixture
def custom_plan(admin):
    code = uuid4().hex
    with admin.begin() as conn:
        conn.execute(text("INSERT INTO plan_version VALUES (:code, 7)"), {"code": code})
    yield code
    with admin.begin() as conn:
        conn.execute(text("DELETE FROM plan_version WHERE code=:code"), {"code": code})


def test_custom_plan(custom_plan, client):
    body, _ = challenge(client)
    data = confirm(client, {**body, "plan": custom_plan}).json()
    start, end = [datetime.fromisoformat(data[k].replace("Z", "+00:00"))
                  for k in ("trial_start", "trial_end")]
    assert end - start == timedelta(days=7)
