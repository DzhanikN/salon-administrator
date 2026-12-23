import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError, InvalidRequestError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import build_engine
from app.core.migration_config import migration_settings
from app.main import create_app
from app.core.domains import RESERVED, normalize_slug, slug_from_host
from app.modules.companies.models import Company, CompanyProfile

PATH = "/api/v1/public/profile"
DOMAIN = "example.test"


def test_domains():
    assert slug_from_host("Alpha.EXAMPLE.test:8000", DOMAIN) == "alpha"
    for label in [*RESERVED, "", "-abc", "ab-", "a_b", "имя", "a" * 64, "a.b"]:
        with pytest.raises(ValueError):
            normalize_slug(label.upper())


@pytest.fixture(scope="module")
def config():
    if os.getenv("RUN_POSTGRES_TESTS") != "1":
        pytest.skip("requires PostgreSQL")
    settings = Settings(app_env="test", base_domain=DOMAIN)
    if not settings.postgres_db.endswith("_test"):
        pytest.fail("Use a dedicated database ending in _test")
    return settings


@pytest.fixture(scope="module")
def admin(config):
    engine = build_engine(migration_settings(), migration=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def runtime(config):
    engine = build_engine(config)
    try:
        yield engine
    finally:
        engine.dispose()


def set_tenant(connection, company_id):
    connection.execute(
        text("SELECT set_config('app.company_id', :id, true)"),
        {"id": str(company_id)},
    )


@pytest.fixture(scope="module")
def companies(admin):
    ids = {"Alpha": uuid4(), "Beta": uuid4()}
    with Session(admin) as session, session.begin():
        for name, company_id in ids.items():
            session.add(Company(id=company_id, slug=name))
            session.flush()
            set_tenant(session, company_id)
            session.add(CompanyProfile(
                company_id=company_id, name=name, timezone="UTC",
                public_email=f"{name.lower()}@example.test", manual_confirmation=True,
            ))
            session.flush()
    try:
        yield ids
    finally:
        with admin.begin() as conn:
            for company_id in ids.values():
                set_tenant(conn, company_id)
                conn.execute(delete(CompanyProfile).where(CompanyProfile.company_id == company_id))
                conn.execute(delete(Company).where(Company.id == company_id))


@pytest.fixture(scope="module")
def client(companies, config):
    with TestClient(create_app(config)) as test_client:
        yield test_client


def test_normalized_unique_slug(companies, admin):
    with pytest.raises(IntegrityError) as error, Session(admin) as session, session.begin():
        session.add(Company(slug="ALPHA"))
    assert error.value.orig.sqlstate == "23505"


def test_database_rejects_reserved_and_invalid_slugs(admin):
    for slug in [*RESERVED, "UPPER", "-bad", "a.b", "bad_"]:
        with pytest.raises(IntegrityError) as error, admin.begin() as conn:
            conn.execute(insert(Company).values(slug=slug))
        assert error.value.orig.sqlstate == "23514"


def test_public_fields_and_proxy_spoofing(client, companies):
    response = client.get(PATH, params={"company_id": str(companies["Beta"])}, headers={
        "Host": "ALPHA.example.test:8000",
        "X-Forwarded-Host": "beta.example.test",
        "Forwarded": "host=beta.example.test",
        "X-Company-ID": str(companies["Beta"]),
    })
    assert response.status_code == 200
    assert response.json() == {
        "name": "Alpha", "timezone": "UTC", "public_email": "alpha@example.test",
        "public_phone": None, "logo_url": None, "primary_color": None, "secondary_color": None,
    }


def test_invalid_unknown_and_duplicate_hosts(client):
    for host in [
        "missing.example.test", "admin.example.test", "example.test", "alpha.other.test",
        "alpha.example.test.evil", "a.alpha.example.test", "alpha.example.test:65536",
        "alpha.example.test:bad", "alpha.example.test.", "user@alpha.example.test",
        "beta.example.test,alpha.example.test", "alpha.example.test:80:90",
    ]:
        response = client.get(PATH, headers={"Host": host, "X-Forwarded-Host": "alpha.example.test"})
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"
    duplicate = [("Host", "alpha.example.test"), ("Host", "beta.example.test")]
    assert client.get(PATH, headers=duplicate).status_code == 404


def test_missing_profile_and_disabled_company(client, admin, companies):
    alpha = companies["Alpha"]
    missing = uuid4()
    with admin.begin() as conn:
        conn.execute(update(Company).where(Company.id == alpha).values(state="disabled"))
        conn.execute(insert(Company).values(id=missing, slug="empty"))
    try:
        for slug in ["alpha", "empty"]:
            response = client.get(PATH, headers={"Host": f"{slug}.{DOMAIN}"})
            assert response.status_code == 404
            assert response.json()["code"] == "not_found"
    finally:
        with admin.begin() as conn:
            conn.execute(update(Company).where(Company.id == alpha).values(state="active"))
            conn.execute(delete(Company).where(Company.id == missing))


def test_parallel_requests(client):
    def fetch(name):
        response = client.get(PATH, headers={"Host": f"{name.lower()}.{DOMAIN}"})
        return response.json()["name"]

    names = ["Alpha", "Beta"] * 10
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(fetch, names)) == names


def test_unsafe_role_refused(admin):
    engine = build_engine(migration_settings())
    try:
        with pytest.raises(InvalidRequestError, match="Unsafe"):
            engine.connect()
    finally:
        engine.dispose()


def test_runtime_cannot_list_registry(runtime):
    with pytest.raises(DBAPIError) as error, runtime.begin() as conn:
        conn.execute(select(Company))
    assert error.value.orig.sqlstate == "42501"


def test_rls_read_update_and_no_context(runtime, companies):
    with runtime.connect() as conn:
        assert conn.scalars(select(CompanyProfile.name)).all() == []
        set_tenant(conn, companies["Alpha"])
        assert conn.scalars(select(CompanyProfile.name)).all() == ["Alpha"]
        foreign = update(CompanyProfile).where(CompanyProfile.company_id == companies["Beta"])
        assert conn.execute(foreign.values(name="Wrong")).rowcount == 0
        assert conn.execute(update(CompanyProfile).values(name="Own")).rowcount == 1
        conn.rollback()


def test_rls_forbids_insert_and_reassignment(runtime, companies):
    other = companies["Beta"]
    for statement in (
        insert(CompanyProfile).values(company_id=other, name="Wrong", timezone="UTC"),
        update(CompanyProfile).values(company_id=other),
    ):
        with pytest.raises(DBAPIError) as error, runtime.begin() as conn:
            set_tenant(conn, companies["Alpha"])
            conn.execute(statement)
        assert error.value.orig.sqlstate == "42501"
    with pytest.raises(DBAPIError) as error, runtime.begin() as conn:
        conn.execute(insert(CompanyProfile).values(company_id=other, name="Wrong", timezone="UTC"))
    assert error.value.orig.sqlstate == "42501"


@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_pool_reuse(runtime, companies, finish):
    with runtime.connect() as conn:
        pid = conn.scalar(text("SELECT pg_backend_pid()"))
        set_tenant(conn, companies["Alpha"])
        assert conn.scalars(select(CompanyProfile.name)).all() == ["Alpha"]
        getattr(conn, finish)()
    with runtime.begin() as conn:
        assert conn.scalar(text("SELECT pg_backend_pid()")) == pid
        assert conn.scalars(select(CompanyProfile.name)).all() == []
        set_tenant(conn, companies["Beta"])
        assert conn.scalars(select(CompanyProfile.name)).all() == ["Beta"]
