"""Одноразовая БД с отдельным непривилегированным владельцем для Alembic."""

import os
import secrets
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings
from app.core.database import build_engine
from app.core.migration_config import migration_settings
from tests.owner_support import admin

pytestmark = pytest.mark.skipif(os.getenv("RUN_POSTGRES_TESTS") != "1", reason="requires PostgreSQL")
config = Config("alembic.ini")


@pytest.fixture
def migrator(admin, monkeypatch):
    # Администратор тестового кластера только создаёт и убирает стенд.
    role = "owner_" + uuid4().hex
    name = role + "_test"
    password = secrets.token_hex(32)
    with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as setup:
        with setup.connection.driver_connection.cursor() as cur:
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}")
                        .format(sql.Identifier(role), sql.Literal(password)))
        try:
            setup.exec_driver_sql(f"CREATE DATABASE {name} OWNER {role}")
            monkeypatch.setenv("POSTGRES_DB", name)
            monkeypatch.setenv("MIGRATION_USER", role)
            monkeypatch.setenv("MIGRATION_PASSWORD", password)
            engine = build_engine(migration_settings(), migration=True)
            try:
                with engine.connect() as db:
                    assert db.scalar(text("""
                        SELECT current_user = session_user AND NOT rolsuper AND NOT rolbypassrls
                        FROM pg_roles WHERE rolname=current_user
                    """))
                yield engine
            finally:
                engine.dispose()
                setup.exec_driver_sql(f"DROP DATABASE {name}")
        finally:
            setup.exec_driver_sql(f"DROP ROLE {role}")


def companies(db):
    for slug in ("alpha", "beta"):
        db.execute(text("INSERT INTO company VALUES (gen_random_uuid(), :slug, 'active')"),
                   {"slug": slug})


def tenant(db, slug):
    return db.scalar(text("""
        SELECT set_config('app.company_id', id::text, true) FROM company WHERE slug=:slug
    """), {"slug": slug})


def challenge(db, cid, purpose):
    db.execute(text("""
        INSERT INTO guest_challenge VALUES
            (:cid, gen_random_uuid(), 'fixture', :purpose, '', 0, now())
    """), dict(cid=cid, purpose=purpose))


def assert_forced(db, table):
    assert db.scalar(text("""
        SELECT relrowsecurity AND relforcerowsecurity FROM pg_class
        WHERE oid=to_regclass(:name)
    """), {"name": table})


@pytest.mark.parametrize("version,previous,table,message", [
    ("0012", "0011", "client_account", "Cannot remove existing client accounts"),
    ("0015", "0014", "bot_dialog", "Disconnect bots before downgrade"),
])
def test_populated_downgrade(migrator, version, previous, table, message):
    command.upgrade(config, version)
    link = "link:" + str(uuid4()) + ":1"
    with migrator.begin() as db:
        companies(db)
        for slug in ("alpha", "beta"):
            cid = tenant(db, slug)
            challenge(db, cid, "booking")
        # Защищённая запись только во второй компании.
        if version == "0012":
            db.execute(text("""
                INSERT INTO client VALUES (:cid,gen_random_uuid(),'fixture',now())
            """), {"cid": cid})
            db.execute(text("INSERT INTO client_account SELECT company_id,id,now() FROM client"))
        else:
            db.execute(text("""
                INSERT INTO bot_connection VALUES
                (gen_random_uuid(),:cid,'telegram',1,gen_random_uuid(),1)
            """), {"cid": cid})
            db.execute(text("""
                INSERT INTO bot_dialog SELECT company_id,id,1,NULL,'{}',gen_random_uuid(),NULL
                FROM bot_connection
            """))
        before = db.scalar(text(f"SELECT to_jsonb(t) FROM {table} t"))
        assert before
    with pytest.raises(DBAPIError, match=message):
        command.downgrade(config, previous)
    with migrator.begin() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == version
        assert_forced(db, table)
        tenant(db, "beta")
        assert db.scalar(text(f"SELECT to_jsonb(t) FROM {table} t")) == before
        db.execute(text(f"DELETE FROM {table}"))
        for slug in ("alpha", "beta"):
            cid = tenant(db, slug)
            challenge(db, cid, "account")
            if version == "0015":
                challenge(db, cid, link)
    command.downgrade(config, previous)
    with migrator.begin() as db:
        assert_forced(db, "guest_challenge")
        for slug in ("alpha", "beta"):
            tenant(db, slug)
            assert db.scalars(text("SELECT purpose FROM guest_challenge ORDER BY purpose")).all() == (
                ["booking"] if previous == "0011" else ["account", "booking"]
            )
    command.upgrade(config, version)


def test_reply_backfill(migrator):
    command.upgrade(config, "0015")
    with migrator.begin() as db:
        companies(db)
        for bot, slug in enumerate(("alpha", "beta"), 1):
            cid = tenant(db, slug)
            db.execute(text("""
                INSERT INTO bot_connection VALUES
                    (gen_random_uuid(),:cid,'telegram',:bot,gen_random_uuid(),1)
            """), dict(cid=cid, bot=bot))
            db.execute(text("""
                INSERT INTO bot_dialog SELECT company_id,id,1,NULL,'{}',gen_random_uuid(),NULL
                FROM bot_connection WHERE company_id=:cid
            """), {"cid": cid})
            db.execute(text("""
                INSERT INTO bot_reply(company_id,connection_id,user_id,generation,chat_id,payload,sent)
                SELECT company_id,connection_id,user_id,generation,1,'{}',flag
                FROM bot_dialog CROSS JOIN (VALUES(false),(true)) t(flag)
            """))
    command.upgrade(config, "0016")
    with migrator.begin() as db:
        assert_forced(db, "bot_reply")
        for slug in ("alpha", "beta"):
            tenant(db, slug)
            assert db.scalars(text("SELECT phase FROM bot_reply ORDER BY sent")).all() == [
                "cancelled", "sent"]
            db.execute(text("""
                INSERT INTO bot_reply(company_id,connection_id,user_id,generation,chat_id,payload)
                SELECT company_id,connection_id,user_id,generation,1,'{"callback_id":"fixture"}'
                FROM bot_dialog
            """))
    command.downgrade(config, "0015")
    with migrator.begin() as db:
        assert_forced(db, "bot_reply")
        for slug in ("alpha", "beta"):
            tenant(db, slug)
            assert db.scalars(text("SELECT sent FROM bot_reply ORDER BY sent")).all() == [False, True]
    command.upgrade(config, "0017")
    # Воспроизводим результат старой 0016 и добавляем актуальное задание.
    with migrator.begin() as db:
        for slug in ("alpha", "beta"):
            tenant(db, slug)
            db.execute(text("UPDATE bot_reply SET phase='ready' WHERE sent"))
            db.execute(text("""
                INSERT INTO bot_reply(company_id,connection_id,user_id,generation,chat_id,payload)
                SELECT company_id,connection_id,user_id,generation,1,'{}' FROM bot_dialog
            """))
    command.upgrade(config, "head")
    with migrator.begin() as db:
        assert_forced(db, "bot_reply")
        for slug in ("alpha", "beta"):
            tenant(db, slug)
            assert db.scalars(text("SELECT phase FROM bot_reply ORDER BY id")).all() == [
                "cancelled", "sent", "ready"]
    command.check(config)


def snapshot(db):
    constraints = db.execute(text("""
        SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated
        FROM pg_constraint WHERE connamespace='public'::regnamespace
        ORDER BY 1,2
    """)).all()
    assert any("EXCLUDE" in row[2] and row[0] == "appointment" for row in constraints)
    counters = db.execute(text("""
        SELECT * FROM auth_attempt UNION ALL SELECT * FROM platform_attempt ORDER BY bucket
    """)).all()
    sessions = []
    for slug in ("alpha", "beta"):
        tenant(db, slug)
        sessions.append(db.scalar(text("SELECT to_jsonb(s) FROM login_session s")))
    assert all(sessions) and len(counters) == 2
    return constraints, counters, sessions


def test_hardening_round_trip(migrator):
    command.upgrade(config, "0017")
    with migrator.begin() as db:
        companies(db)
        for slug in ("alpha", "beta"):
            cid = tenant(db, slug)
            db.execute(text("""
                INSERT INTO member(company_id,id,email,role,active)
                VALUES (:cid,gen_random_uuid(),'fixture','branch_manager',false)
            """), {"cid": cid})
            db.execute(text("""
                INSERT INTO login_session
                SELECT company_id,gen_random_uuid()::text,id,now(),now() FROM member
            """))
        db.execute(text("INSERT INTO auth_attempt VALUES(repeat('a',64),now(),3)"))
        db.execute(text("INSERT INTO platform_attempt VALUES(repeat('b',64),now(),4)"))
        db.execute(text("""
            INSERT INTO registration(digest,email,expires_at)
            VALUES(repeat('c',64),'fixture',now())
        """))
        registration = db.scalar(text("SELECT to_jsonb(r) FROM registration r"))
        before = snapshot(db)
    for revision in ("0018", "0017", "0018"):
        hardened = revision == "0018"
        (command.upgrade if hardened else command.downgrade)(config, revision)
        with migrator.begin() as db:
            assert snapshot(db) == before
            for role, table in (("salon_app", "auth_attempt"), ("salon_platform", "platform_attempt")):
                assert db.scalar(text("SELECT has_table_privilege(:role,:tbl,'UPDATE')"),
                                 dict(role=role, tbl=table)) == (not hardened)
            assert db.scalar(text("SELECT has_table_privilege('salon_app','member','UPDATE')")) == (
                not hardened)
            if not hardened:
                assert db.scalar(text("SELECT to_jsonb(r) FROM registration r")) == registration
                continue
            assert_forced(db, "registration")
        runtime = build_engine(Settings())
        try:
            with runtime.begin() as db:
                db.execute(text("SET LOCAL app.delivery_registration='on'"))
                db.execute(text("SELECT set_config('app.registration_digest',repeat('c',64),true)"))
                assert db.scalar(text("SELECT to_jsonb(r) FROM registration r")) == registration
                tenant_id = db.scalar(text("SELECT public.resolve_company('beta')"))
                db.execute(text("SELECT set_config('app.company_id',:cid,true)"),
                           {"cid": str(tenant_id)})
                with pytest.raises(DBAPIError) as err, db.begin_nested():
                    db.execute(text("UPDATE member SET role='owner'"))
                assert err.value.orig.sqlstate == "42501"
        finally:
            runtime.dispose()
