import secrets
from datetime import timedelta
from uuid import UUID, uuid4

import pyotp
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.modules.access.security import clock
from app.modules.companies.api import bind_company
from app.modules.platform import api, bootstrap
from app.modules.subscriptions.service import page_statuses, status
from tests.owner_support import API, admin, client, headers
from tests.test_bookings import book, confirm, parse, pytestmark, salon
from tests.test_calendar import c
from tests.test_catalog import BRANCH, BUSINESS, SERVICE, Catalog
from tests.test_guest import parallel
from tests.test_team import enroll
from tests.test_lifecycle import change

BASE = API + "/platform/"
LOGIN = BASE + "sessions"
OWNER = BUSINESS + "subscription"


@pytest.fixture
def operator(admin, client, monkeypatch):
    email = f"{uuid4().hex}@example.org"
    password, seed = secrets.token_urlsafe(24), pyotp.random_base32()
    with Session(admin) as db, db.begin():
        now = clock(db)
        monkeypatch.setattr(bootstrap, "clock", lambda _: now)
        args = (client.app.state.cipher, email, password, seed, pyotp.TOTP(seed).at(now))
        actor = bootstrap.initialize(db, *args)
        with pytest.raises(ValueError):
            bootstrap.initialize(db, *args)
    try:
        monkeypatch.setattr(api, "clock", lambda _: now + timedelta(seconds=30))
        body = dict(email=email, password=password, code=pyotp.TOTP(seed).at(now + timedelta(seconds=30)))
        host = headers("platform")
        assert client.post(LOGIN, headers=headers("register"), json=body).status_code == 404
        wrong = str((int(body["code"]) + 1) % 1000000).zfill(6)
        assert client.post(LOGIN, headers=host, json=dict(body, code=wrong)).status_code == 401
        result = client.post(LOGIN, headers=host, json=body)
        assert result.status_code == 200
        assert client.post(LOGIN, headers=host, json=body).status_code == 401
        yield headers("platform", result.json()["access_token"])
    finally:
        with admin.begin() as conn:
            for table, field in (("platform_audit", "actor"), ("platform_session", "actor"),
                                 ("platform_admin", "id")):
                conn.execute(text(f"DELETE FROM {table} WHERE {field}=:id"), {"id": actor})


def post(client, operator, path, body, key=None):
    return client.post(BASE + path, headers={**operator, "Idempotency-Key": str(key or uuid4())},
                       json=body)


def test_platform_isolation(client, operator, admin, salon):
    c = salon
    assert client.get(OWNER, headers=enroll(c, "branch_manager")[1]).status_code == 403
    assert client.get(OWNER, headers={**operator, **c.public}).status_code == 401
    url = BASE + "companies"
    assert client.get(url, headers={**c.auth, **headers("platform")}).status_code == 401
    assert client.get(url, headers={**operator, **c.public}).status_code == 404
    rows = client.get(url, headers=operator).json()
    company = next(row for row in rows if row["id"] == c.cid)
    assert set(company) == {"id", "state", "slug", "subscription"}
    assert company["subscription"]["status"] == "trial"
    for table in ("member", "client", "appointment", "login_session", "company_profile",
                  "client_account", "guest_challenge", "appointment_outbox"):
        with pytest.raises(DBAPIError) as err, client.app.state.platform.begin() as db:
            db.execute(text("SELECT set_config('app.company_id',:id,true)"), {"id": c.cid})
            db.execute(text(f"SELECT * FROM {table}"))
        assert err.value.orig.sqlstate == "42501"
    with pytest.raises(DBAPIError), client.app.state.engine.begin() as db:
        db.execute(text("SELECT * FROM platform_admin"))
    assert client.delete(LOGIN + "/current", headers=operator).status_code == 204
    assert client.get(url, headers=operator).status_code == 401
    assert client.get(OWNER, headers=c.auth).status_code == 200


def plan(client, operator, **changes):
    body = dict(code="t" + uuid4().hex, days=30, price_kopecks=0, branch_limit=1, staff_limit=1)
    body.update(changes)
    key = uuid4()
    result = post(client, operator, "plans", body, key)
    assert result.status_code == 201
    assert post(client, operator, "plans", body, key).json() == result.json()
    return dict(code=body["code"], version=result.json()["version"], reason="Проверка периода")


def test_periods_and_revocation(client, operator, admin):
    c = Catalog(client)
    path = f"companies/{c.cid}/subscriptions"
    first = plan(client, operator)
    second = plan(client, operator, code=first["code"], days=3)
    assert second["version"] == 2
    assert post(client, operator, path, dict(first, reason=" ")).status_code == 422
    key = uuid4()
    one = post(client, operator, path, first, key)
    assert one.status_code == 201
    assert post(client, operator, path, first, key).json() == one.json()
    assert post(client, operator, path, second, key).status_code == 409
    two = post(client, operator, path, second).json()
    history = client.get(BASE + path, headers=operator).json()
    assert history[1:] == [one.json(), two]
    assert history[0]["ends_at"] == history[1]["starts_at"]
    assert history[1]["ends_at"] == two["starts_at"]
    events = client.get(BASE + "audit", headers=operator, params={"company_id": c.cid}).json()
    assert len(events) == 2 and events[0]["reason"] == first["reason"]
    with Session(client.app.state.engine) as db, db.begin():
        tenant = bind_company(db, UUID(c.cid))
        step = timedelta(microseconds=1)
        for i, current in enumerate(history):
            start, end = parse(current["starts_at"]), parse(current["ends_at"])
            expected = "active" if i else "trial"
            for moment in (start, end - step, end, end + step):
                assert page_statuses(db, [tenant.company_id], moment)[tenant.company_id] == status(tenant, moment)
            assert status(tenant, start).status == expected
            assert status(tenant, end - step).status == expected
            assert status(tenant, end).status == ("expired" if i == 2 else "active")
            assert status(tenant, end + step).status == ("expired" if i == 2 else "active")
        assert status(tenant, parse(two["starts_at"])).version == 2
    with admin.begin() as db:
        rows = db.execute(text("SELECT days,due_at FROM subscription_outbox "
                               "WHERE company_id=:id AND NOT cancelled"), {"id": c.cid}).all()
        assert rows == [(1, parse(two["ends_at"]) - timedelta(days=1))]
        db.execute(text("UPDATE platform_admin SET active=false WHERE id=:id"), {"id": events[0]["actor"]})
    assert post(client, operator, path, first, key).status_code == 401


def expire(admin, c):
    with admin.begin() as db:
        db.execute(text("UPDATE trial SET starts_at=now()-interval '720 hours',ends_at=now() "
                        "WHERE company_id=:cid"), {"cid": c.cid})


def test_last_place(client, operator, admin):
    c = Catalog(client)
    other = Catalog(client)
    expire(admin, c)
    assert client.get(OWNER, headers=c.auth).json()["status"] == "expired"
    assert client.post(BUSINESS + "branches", headers=c.auth, json=BRANCH).status_code == 403
    c.add("services", SERVICE)
    c.add("branches", dict(BRANCH, active=False))
    path = f"companies/{c.cid}/subscriptions"
    assert post(client, operator, path, plan(client, operator)).status_code == 201
    assert client.get(OWNER, headers=other.auth).json()["status"] == "trial"
    for kind, body in (("branches", BRANCH), ("staff", {"name": "Мастер"})):
        url = BUSINESS + kind

        def create():
            return client.post(url, headers=c.auth, json=body)

        results = sorted(parallel(create, create), key=lambda r: r.status_code)
        assert results[0].status_code == 201 and results[1].status_code == 409
        assert results[1].json()["code"] == "limit_reached"
        archived = c.add(kind, dict(body, active=False))
        target = url + "/" + archived["id"]
        assert client.patch(target, headers=c.auth, json={"active": True}).status_code == 409
        assert client.delete(url + "/" + results[0].json()["id"], headers=c.auth).status_code == 204
        c.patch(kind + "/" + archived["id"], {"active": True})
    view = client.get(OWNER, headers=c.auth).json()
    assert view["branches"] == view["staff"] == 1 and view["status"] == "active"


def test_reduced_limits(client, operator, admin):
    c = Catalog(client)
    c.add("branches", BRANCH)
    c.add("branches", BRANCH)
    expire(admin, c)
    post(client, operator, f"companies/{c.cid}/subscriptions", plan(client, operator))
    view = client.get(OWNER, headers=c.auth).json()
    assert view["branches"] == 2 and view["branch_limit"] == 1
    assert client.post(BUSINESS + "branches", headers=c.auth, json=BRANCH).status_code == 409


def test_expired_catalog_and_visit(salon, admin, operator):
    c = salon
    branch = c.add("branches", BRANCH)
    c.patch("profile", {"manual_confirmation": True})
    visit = book(c).json()
    expire(admin, c)
    assert book(c, start="11:00").status_code == 403
    assert change(c, visit, "reschedule").status_code == 403
    assert confirm(c, visit).status_code == 200
    c.patch("staff/" + c.staff, {"branch_ids": [c.branch, branch["id"]]})
    service = c.add("services", SERVICE)
    c.add("offerings", dict(c.triple, service_id=service["id"]))
    path = f"companies/{c.cid}/subscriptions"
    assert post(c.http, operator, path, plan(c.http, operator)).status_code == 201
    assert book(c, start="11:00").status_code == 201


def test_platform_openapi():
    from app.main import app
    spec = app.openapi()["paths"]
    assert spec[BASE + "plans"]["post"]["security"] == [{"PlatformBearer": []}]
    assert spec[OWNER]["get"]["security"] == [{"HTTPBearer": []}]


def test_company_page_queries(client, operator):
    for _ in range(5):
        Catalog(client)
    counts = []
    statements = []

    def count(*args):
        statements.append(args[2])

    engine = client.app.state.platform
    event.listen(engine, "before_cursor_execute", count)
    try:
        for limit in (1, 5):
            statements.clear()
            response = client.get(BASE + "companies", headers=operator, params={"limit": limit})
            assert response.status_code == 200
            assert len(response.json()) == limit
            counts.append(len(statements))
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert counts == [6, 6]


def test_safe_validation_details(client):
    secret = secrets.token_urlsafe(32)
    key = uuid4().hex
    body = {"email": secret, "password": secret * 7, "code": secret, key: secret, "token": secret}
    for data in ({"json": body}, {"content": '{"' + key + '":"' + secret}):
        response = client.post(LOGIN, headers=headers("platform"), **data)
        assert response.status_code == 422
        assert secret not in response.text and key not in response.text
        error = response.json()
        assert set(error) == {"code", "request_id", "message", "details"}
        assert error["code"] == "invalid_input"
        assert error["details"] == ([
            {"field": "body.email", "reason": "invalid"},
            {"field": "body.password", "reason": "out_of_range"},
            {"field": "body.code", "reason": "out_of_range"},
        ] if "json" in data else [])
