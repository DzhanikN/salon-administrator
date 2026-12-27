import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.owner_support import API, admin, authenticated, client, create, headers

pytestmark = pytest.mark.skipif(os.getenv("RUN_POSTGRES_TESTS") != "1", reason="requires PostgreSQL")
BUSINESS = API + "/business/"
PUBLIC = API + "/public/"
BRANCH = {"name": "Центр", "address": "Улица 1", "email": "branch@example.org", "phone": "100"}
SERVICE = {"name": "Стрижка", "base_price_kopecks": 150099, "duration_minutes": 45}


class Catalog:
    def __init__(self, http):
        self.http = http
        slug, credentials = create(http)
        self.public = headers(slug)
        self.auth = authenticated(http, slug, credentials)
        self.cid = http.get(API + "/me", headers=self.auth).json()["company_id"]

    def add(self, path, body):
        response = self.http.post(BUSINESS + path, headers=self.auth, json=body)
        assert response.status_code == 201, response.text
        return response.json()

    def patch(self, path, changes):
        result = self.http.patch(BUSINESS + path, headers=self.auth, json=changes)
        assert result.status_code == 200, result.text
        return result.json()

    def get(self, path, **params):
        result = self.http.get(PUBLIC + path, headers=self.public, params=params)
        assert result.status_code == 200, result.text
        return result.json()

    def populate(self):
        self.branch = self.add("branches", BRANCH)["id"]
        self.staff = self.add("staff", {"name": "Анна", "branch_ids": [self.branch]})["id"]
        self.service = self.add("services", SERVICE)["id"]
        self.triple = dict(branch_id=self.branch, staff_id=self.staff, service_id=self.service)
        self.offering = self.add("offerings", self.triple)["id"]
        return self


@pytest.fixture
def catalog(client):
    return Catalog(client).populate()


def test_catalog_crud(client, catalog):
    c = catalog
    for resource, item_id, patch in [
        ("branches", c.branch, {"address": "Площадь 2"}),
        ("staff", c.staff, {"description": "Стилист"}),
        ("services", c.service, {"duration_minutes": 60}),
        ("offerings", c.offering, {"price_override_kopecks": 190099}),
    ]:
        path = f"{resource}/{item_id}"
        created = client.get(BUSINESS + resource, headers=c.auth).json()
        assert len(created) == 1 and created[0]["id"] == item_id
        assert client.get(BUSINESS + path, headers=c.auth).json() == created[0]
        changed = c.patch(path, patch)
        assert patch.items() <= changed.items()
        assert client.get(BUSINESS + path, headers=c.auth).json() == changed
        assert "company_id" not in c.get(path)
        assert client.delete(BUSINESS + path, headers=c.auth).status_code == 204
        assert client.delete(BUSINESS + path, headers=c.auth).status_code == 204
        assert not client.get(BUSINESS + path, headers=c.auth).json()["active"]
        assert client.get(PUBLIC + path, headers=c.public).status_code == 404
        assert c.get(resource) == []
        assert c.get("offerings") == []
        assert c.patch(path, {"active": True})["id"] == item_id
        assert c.get("offerings")[0]["id"] == c.offering


def test_branch_timezone(client, catalog):
    c = catalog
    path = "branches/" + c.branch
    assert c.get(path)["timezone"] == "Europe/Berlin"
    c.patch("profile", {"timezone": "Europe/Moscow"})
    assert c.get(path)["timezone"] == "Europe/Moscow"
    assert not c.patch(path, {"timezone": "Asia/Tokyo"})["inherits_timezone"]
    c.patch("profile", {"timezone": "UTC"})
    assert c.get(path)["timezone"] == "Asia/Tokyo"
    assert c.patch(path, {"timezone": None})["inherits_timezone"]
    assert c.get(path)["timezone"] == "UTC"
    assert client.patch(BUSINESS + path, headers=c.auth, json={"timezone": "Bad/Zone"}).status_code == 422


def test_catalog_prices_and_filters(client, catalog):
    c = catalog
    other = c.add("branches", BRANCH)["id"]
    master = c.add("staff", {"name": "Олег", "branch_ids": [c.branch, other]})["id"]
    second_service = c.add("services", {**SERVICE, "name": "Окрашивание"})["id"]
    c.add("offerings", {**c.triple, "staff_id": master, "price_override_kopecks": 200000})
    c.add("offerings", {**c.triple, "staff_id": master, "branch_id": other,
                        "service_id": second_service, "price_override_kopecks": 0})
    rows = c.get("offerings", branch_id=c.branch, service_id=c.service)
    assert {r["staff_id"]: r["price_kopecks"] for r in rows} == {master: 200000, c.staff: 150099}
    assert all(r["currency"] == "RUB" and "price_override_kopecks" not in r for r in rows)
    assert c.get("offerings", branch_id=other, staff_id=master)[0]["price_kopecks"] == 0
    assert c.get("staff", branch_id=other, service_id=c.service) == []
    filters = {"branch_id": other, "service_id": second_service}
    for path in ["staff", "offerings"]:
        owner_rows = client.get(BUSINESS + path, headers=c.auth, params=filters).json()
        assert [r["id"] for r in owner_rows] == [r["id"] for r in c.get(path, **filters)]
    assert [r["id"] for r in c.get("staff", branch_id=other)] == [master]
    assert [r["id"] for r in c.get("services", branch_id=other)] == [second_service]
    assert [r["id"] for r in c.get("branches", service_id=c.service)] == [c.branch]
    c.patch("services/" + c.service, {"base_price_kopecks": 12345})
    assert c.get("offerings/" + c.offering)["price_kopecks"] == 12345
    assert c.get("offerings", branch_id=c.branch, staff_id=master)[0]["price_kopecks"] == 200000
    path = "offerings/" + c.offering
    assert c.patch(path, {"price_override_kopecks": 0})["price_kopecks"] == 0
    assert c.patch(path, {"price_override_kopecks": None})["price_kopecks"] == 12345
    c.patch("branches/" + other, {"active": False})
    assert c.get("staff/" + master)["branch_ids"] == [c.branch]
    assert c.get("services", branch_id=other) == []


def test_same_master_same_service_different_branches(catalog):
    c = catalog
    other = c.add("branches", BRANCH)["id"]
    c.patch("staff/" + c.staff, {"branch_ids": [c.branch, other]})
    c.add("offerings", {**c.triple, "branch_id": other, "price_override_kopecks": 999})
    rows = c.get("offerings", service_id=c.service, staff_id=c.staff)
    assert {r["branch_id"]: r["price_kopecks"] for r in rows} == {c.branch: 150099, other: 999}
    assert all("base_price_kopecks" not in row for row in c.get("services"))


def test_invalid_assignments_and_unlink(client, catalog):
    c = catalog
    other = c.add("branches", BRANCH)["id"]
    url = BUSINESS + "offerings"
    invalid = {**c.triple, "branch_id": other}
    assert client.post(url, headers=c.auth, json=invalid).json()["code"] == "staff_not_in_branch"
    assert client.post(url, headers=c.auth, json=c.triple).json()["code"] == "offering_exists"
    path = "staff/" + c.staff
    assert client.patch(BUSINESS + path, headers=c.auth, json={"branch_ids": [other]}).status_code == 409
    assert c.get(path)["branch_ids"] == [c.branch]
    c.patch("offerings/" + c.offering, {"active": False})
    assert c.patch(path, {"branch_ids": [other]})["branch_ids"] == [other]
    assert client.patch(url + "/" + c.offering, headers=c.auth, json={"active": True}).status_code == 409
    c.patch("services/" + c.service, {"active": False})
    assert client.post(url, headers=c.auth, json=invalid).json()["code"] == "inactive_parent"


def test_invalid_amounts_and_duration(client, catalog):
    c = catalog
    for value in [-1, 1.5, 1.0, True, "100", 2**63]:
        for path, key in [("services/" + c.service, "base_price_kopecks"),
                          ("offerings/" + c.offering, "price_override_kopecks")]:
            assert client.patch(BUSINESS + path, headers=c.auth, json={key: value}).status_code == 422
    for minutes in (None, 0, -1, 2.5):
        result = client.patch(BUSINESS + "services/" + c.service, headers=c.auth,
                              json={"duration_minutes": minutes})
        assert result.status_code == 422


def test_owner_only_and_cross_company(client, catalog):
    a, b = catalog, Catalog(client).populate()
    for path, other_id in [("branches", b.branch), ("services", b.service),
                           ("staff", b.staff), ("offerings", b.offering)]:
        url = BUSINESS + path + "/" + other_id
        assert client.get(url, headers=a.auth).status_code == 404
        assert client.get(PUBLIC + path + "/" + other_id, headers=a.public).status_code == 404
        assert client.patch(url, headers=a.auth, json={"active": False}).status_code == 404
        assert client.delete(url, headers=a.auth).status_code == 404
        assert client.get(BUSINESS + path, headers=a.public).status_code == 401
        assert client.get(url, headers={**a.auth, **b.public}).status_code == 401
    assert a.get("staff", branch_id=b.branch) == []
    assert a.get("offerings", service_id=b.service) == []
    for field in b.triple:
        data = {**a.triple, field: b.triple[field]}
        assert client.post(BUSINESS + "offerings", headers=a.auth, json=data).status_code == 404
    assert client.post(BUSINESS + "staff", headers=a.auth,
                       json={"name": "X", "branch_ids": [b.branch]}).status_code == 404
    assert len(a.get("staff")) == 1
    assert client.post(BUSINESS + "branches", headers=a.auth,
                       json={**BRANCH, "company_id": b.cid}).status_code == 422
    assert b.get("offerings")[0]["id"] == b.offering


def test_owner_role_rechecked(client, catalog, admin):
    c = catalog
    with admin.begin() as conn:
        conn.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": c.cid})
        with pytest.raises(IntegrityError), conn.begin_nested():
            conn.execute(text("UPDATE member SET role='viewer' WHERE company_id=:id"), {"id": c.cid})
        conn.execute(text("UPDATE member SET role='branch_manager' WHERE company_id=:id"),
                     {"id": c.cid})
    url = BUSINESS + "branches"
    assert client.get(url, headers=c.auth).json() == []
    assert client.post(url, headers=c.auth, json=BRANCH).status_code == 403
    assert client.delete(url + "/" + c.branch, headers=c.auth).status_code == 403
    assert len(c.get("branches")) == 1


def test_catalog_rls_and_foreign_keys(client, catalog, admin):
    a, b = catalog, Catalog(client).populate()
    engine = client.app.state.engine
    context = text("SELECT set_config('app.company_id', :id, true)")
    with engine.begin() as conn:
        assert not conn.scalar(text("SELECT count(*) FROM offering"))
        conn.execute(context, {"id": a.cid})
        for table in ("branch", "staff", "staff_branch", "service", "offering"):
            assert conn.scalars(text(f"SELECT company_id::text FROM {table}")).all() == [a.cid]
            assert conn.execute(text(f"UPDATE {table} SET active=false WHERE company_id=:b"),
                                {"b": b.cid}).rowcount == 0
    for query, value, code in [
        ("UPDATE offering SET service_id=:x", b.service, "23503"),
        ("UPDATE offering SET branch_id=:x", b.branch, "23503"),
        ("UPDATE staff_branch SET staff_id=:x", b.staff, "23503"),
        ("UPDATE service SET company_id=:x", b.cid, "42501"),
        ("UPDATE service SET base_price_kopecks=:x", -1, "23514"),
        ("UPDATE offering SET price_override_kopecks=:x", -1, "23514"),
        ("DELETE FROM offering WHERE id=:x", a.offering, "42501"),
    ]:
        # Рабочая роль больше не может изменять ключи. Отдельно проверяем
        # составные FK от имени владельца, чтобы 42501 не скрыл потерю ограничения.
        checks = [(engine, "42501"), (admin, code)] if code == "23503" else [(engine, code)]
        for connection, expected in checks:
            with pytest.raises(DBAPIError) as err, connection.begin() as conn:
                conn.execute(context, {"id": a.cid})
                conn.execute(text(query), {"x": value})
            assert err.value.orig.sqlstate == expected


def test_create_replay_and_trial_expiry(client, admin, catalog):
    c = catalog
    auth = {**c.auth, "Idempotency-Key": str(uuid4())}
    url = BUSINESS + "branches"
    first = client.post(url, headers=auth, json=BRANCH)
    assert first.status_code == 201
    assert client.post(url, headers=auth, json=BRANCH).json() == first.json()
    assert client.post(url, headers=auth, json={**BRANCH, "name": "X"}).status_code == 409
    with admin.begin() as conn:
        conn.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": c.cid})
        conn.execute(text("UPDATE trial SET starts_at=now()-interval '720 hours', ends_at=now() "
                          "WHERE company_id=:id"), {"id": c.cid})
    assert client.post(url, headers=c.auth, json=BRANCH).status_code == 403
    assert len(client.get(url, headers=c.auth).json()) == 2
    assert len(c.get("branches")) == 2
    assert client.delete(url + "/" + c.branch, headers=c.auth).status_code == 204
    assert client.patch(url + "/" + c.branch, headers=c.auth, json={"active": True}).status_code == 403
