"""Проверки эффективных прав на физических соединениях PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, InvalidRequestError

from app.core.database import verify_runtime_role
from app.modules.access.security import digest
from tests.owner_support import API, admin, authenticated, challenge, client, confirm, create

pytestmark = pytest.mark.skipif(os.getenv("RUN_POSTGRES_TESTS") != "1", reason="requires PostgreSQL")


def denied(db, statement):
    with pytest.raises(DBAPIError) as error, db.begin_nested():
        db.execute(text(statement))
    assert error.value.orig.sqlstate == "42501"


@pytest.mark.parametrize("role", ["salon_app", "salon_platform"])
@pytest.mark.parametrize("unsafe", [
    "ALTER TABLE member_branch OWNER TO {role}",
    "CREATE VIEW public.future_view AS SELECT 1 AS n; ALTER VIEW future_view OWNER TO {role}",
    "GRANT CREATE ON SCHEMA public TO {role}",
    "GRANT SELECT(count) ON auth_attempt TO {role}",
    "GRANT UPDATE ON login_session TO {role}",
    "GRANT UPDATE(expires_at) ON login_session TO {role}",
    "GRANT UPDATE(revoked) ON guest_session TO {role}",
    "ALTER TABLE registration NO FORCE ROW LEVEL SECURITY",
    "ALTER ROLE {role} INHERIT",
    "ALTER ROLE {role} REPLICATION",
])
def test_unsafe_runtime_role(admin, role, unsafe):
    # Изменения каталога видны только в этой транзакции. Проверка откатывает её.
    with admin.connect() as conn:
        raw = conn.connection.driver_connection
        raw.execute(unsafe.format(role=role))
        raw.execute(f"SET LOCAL ROLE {role}")
        try:
            with pytest.raises(InvalidRequestError, match="Unsafe"):
                verify_runtime_role(raw, None, role=role)
        finally:
            raw.rollback()


def test_registration_and_session_sql(client):
    body, email = challenge(client)
    key = uuid4()
    company = confirm(client, body, key).json()["company_id"]
    assert confirm(client, body, key).json()["company_id"] == company
    auth = authenticated(client, body["slug"], dict(email=email, password=body["password"]))
    other, credentials = create(client)
    other_auth = authenticated(client, other, credentials)
    with client.app.state.engine.connect() as db:
        with db.begin():
            assert not db.scalar(text("SELECT count(*) FROM registration"))
            db.execute(text("SET LOCAL app.delivery_registration='on'"))
            db.execute(text("SELECT set_config('app.registration_digest',:key,true)"),
                       {"key": digest(body["token"])})
            assert db.scalars(text("SELECT email FROM registration")).all() == [email]
            db.execute(text("SELECT set_config('app.company_id',:cid,true)"), {"cid": company})
            assert not db.scalar(text("SELECT count(*) FROM registration"))
            assert not db.execute(text("UPDATE registration SET expires_at=now()")).rowcount
            denied(db, "INSERT INTO registration(digest,email,expires_at) "
                       "VALUES(gen_random_uuid()::text,'fixture',now())")
            assert db.scalar(text("SELECT count(*) FROM login_session")) == 1
            assert db.execute(text("UPDATE login_session SET revoked_at=now()")).rowcount == 1
            denied(db, "UPDATE login_session SET revoked_at=NULL")
        assert not db.scalar(text("SELECT count(*) FROM registration"))
        assert not db.scalar(text("SELECT count(*) FROM member"))
    assert client.get(API + "/me", headers=auth).status_code == 401
    assert client.get(API + "/me", headers=other_auth).status_code == 200


def test_column_grants(client):
    with client.app.state.engine.begin() as db:
        for table, columns in {
            "login_session": "member_id digest expires_at company_id",
            "guest_session": "expires_at revoked",
            "member": "email id company_id",
            "client": "contact id",
            "guest_challenge": "contact purpose",
            "company_profile": "company_id",
            "calendar_rule": "staff_id id",
            "staff_branch": "staff_id branch_id",
            "reminder_policy": "company_id",
            "notification_choice": "client_id company_id",
            "registration": "email",
            **dict.fromkeys(("branch", "staff", "service", "offering"), "id creation_key fingerprint"),
        }.items():
            for column in columns.split():
                denied(db, f"UPDATE {table} SET {column}={column}")
        db.execute(text("SET LOCAL app.company_id='00000000-0000-0000-0000-000000000001'"))
        assert not db.scalar(text("SELECT count(*) FROM public.lock_guest('fixture')"))
    with client.app.state.platform.begin() as db:
        denied(db, "UPDATE delivery_limits SET id=id")
        denied(db, "SELECT * FROM registration")
        denied(db, "SELECT * FROM public.lock_guest('fixture')")


@pytest.mark.parametrize("platform", [False, True])
def test_attempt_privileges(client, admin, platform):
    app = client.app.state
    engine = app.platform if platform else app.engine
    own, other = ("platform", "auth") if platform else ("auth", "platform")
    with engine.begin() as db:
        for table in ("auth_attempt", "platform_attempt", "delivery_bucket"):
            denied(db, f"SELECT * FROM {table}")
            denied(db, f"UPDATE {table} SET count=0")
            denied(db, f"INSERT INTO {table} VALUES ('fixture',now(),1)")
            denied(db, f"DELETE FROM {table}")
        denied(db, "SELECT * FROM bot_rate")
        denied(db, "UPDATE bot_rate SET until=now()")
        denied(db, "DELETE FROM bot_rate")
        denied(db, "INSERT INTO bot_rate VALUES ('fixture','{}',now())")
        denied(db, f"SELECT public.take_{other}_attempt(repeat('a',64))")
    key = digest(uuid4().hex)

    def take(_):
        with engine.begin() as db:
            return db.scalar(text(f"SELECT public.take_{own}_attempt(:key)"), {"key": key})

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(take, range(6))) == list(range(1, 7))
    with admin.begin() as db:
        db.execute(text(f"UPDATE {own}_attempt SET until=now() WHERE bucket=:key"), {"key": key})
    assert take(None) == 1
