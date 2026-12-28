from uuid import uuid4

from sqlalchemy import text

from tests.owner_support import API, admin, client, headers
from tests.test_bookings import book, counts, pytestmark, read, salon
from tests.test_calendar import c, replace, shift
from tests.test_catalog import BRANCH, BUSINESS, Catalog
from tests.test_guest import issue, parallel, verify
from tests.test_lifecycle import change, reminders
from tests.test_team import VISITS, enroll


def manual(c, auth=None, key=None, **fields):
    body = dict(c.triple, client_name="Тест", starts_at="2030-01-07T09:00:00+01:00")
    h = {**(auth or c.auth), "Idempotency-Key": str(key or uuid4())}
    return c.http.post(VISITS, headers=h, json={**body, **fields})


def test_walk_in_and_replay(salon, admin):
    c = salon
    c.patch("profile", {"manual_confirmation": True})
    key = uuid4()
    a, b = parallel(*[lambda: manual(c, key=key, in_person=True)] * 2)
    assert a.status_code == b.status_code == 201
    v = a.json()
    assert v == b.json() and v["source"] == "manual"
    assert v["status"] == "confirmed" and v["confirmation_deadline"] is None
    assert a.headers["etag"] == '"1"' and a.headers["location"] == VISITS + "/" + v["id"]
    assert c.http.get(a.headers["location"], headers=c.auth).json() == dict(
        v, client_name="Тест", contact=None, contact_verified=False)
    assert manual(c, key=key, in_person=True, client_name="Другой").json()["code"] == "idempotency_mismatch"
    assert counts(admin, c) == [1, 1, 1, 1]
    assert not reminders(admin, c)


def test_manager_scope_and_actor(salon, admin):
    c = salon
    second = c.add("branches", BRANCH)["id"]
    c.patch("staff/" + c.staff, {"branch_ids": [c.branch, second]})
    c.add("offerings", dict(c.triple, branch_id=second))
    replace(c, shift(c.branch, end="12:00"), shift(second, "12:00", "15:00"))
    path, manager = enroll(c, "branch_manager")
    _, staff = enroll(c, "staff")
    assert manual(c, staff, in_person=True).status_code == 403
    assert manual(c, c.first, in_person=True).status_code == 401
    assert manual(c, manager, branch_id=second, in_person=True,
                  starts_at="2030-01-07T12:00:00+01:00").status_code == 404
    other = Catalog(c.http).populate()
    for field, value in other.triple.items():
        assert manual(c, in_person=True, **{field: value}).status_code == 404
    key = uuid4()
    phone = "+15550100101"
    result = manual(c, manager, key, phone=phone)
    assert result.status_code == 201
    with admin.connect() as db:
        row = db.execute(text("""
            SELECT a.client_name, a.unverified_contact, h.actor, h.snapshot
            FROM appointment a JOIN appointment_history h
              ON a.company_id=h.company_id AND a.id=h.appointment_id
            WHERE a.company_id=:id
        """), {"id": c.cid}).one()
        assert row.client_name == "Тест" and row.unverified_contact == phone
        assert str(row.actor) == path.split("/")[-1]
        assert row.snapshot == result.json() and phone not in result.text
    assert c.http.put(path + "/branches", headers=c.auth, json={"branch_ids": [second]}).status_code == 200
    assert manual(c, manager, key, phone=phone).status_code == 404
    assert counts(admin, c) == [1, 1, 1, 1]


def test_no_contact_link_or_delivery(salon, admin):
    c = salon
    email = f"{uuid4().hex}@example.org"

    def login():
        result = verify(c.http, c.slug, issue(c.http, c.slug, email=email))
        return headers(c.slug, result.json()["access_token"])

    existing = login()
    with admin.connect() as db:
        verified = db.scalar(text("SELECT verified_at FROM client WHERE company_id=:id AND contact=:email"),
                             {"id": c.cid, "email": email})
    channels = c.http.app.state.guest_channels
    before = [len(channel.messages) for channel in channels.values()]
    v = manual(c, email=email).json()
    assert email not in str(v) and read(c, v, existing).status_code == 404
    assert change(c, v, who=existing).status_code == 404
    moved = change(c, v, "reschedule", owner=True)
    assert moved.status_code == 200 and moved.json()["source"] == "manual"
    assert manual(c, email=email).status_code == 201
    assert [len(channel.messages) for channel in channels.values()] == before
    assert not reminders(admin, c)
    with admin.connect() as db:
        assert db.scalar(text("SELECT verified_at FROM client WHERE company_id=:id AND contact=:email"),
                         {"id": c.cid, "email": email}) == verified
    assert read(c, v, login()).status_code == 404
    with admin.connect() as db:
        assert db.scalar(text("""
            SELECT count(*) FROM appointment WHERE company_id=:id AND client_id IS NULL
            AND guest_digest IS NULL AND unverified_contact=:email
        """), {"id": c.cid, "email": email}) == 2


def test_manual_online_race(salon, admin):
    c = salon
    results = parallel(lambda: manual(c, in_person=True), lambda: book(c))
    assert sorted(r.status_code for r in results) == [201, 409]
    assert next(r for r in results if r.status_code == 409).json()["code"] == "slot_taken"
    assert counts(admin, c) == [1, 1, 1, 1]


def test_manual_validation_and_subscription(salon, admin):
    c = salon
    for fields in ({}, {"phone": "123"}, {"email": "invalid"}, {"in_person": True, "client_name": " "},
                   {"phone": "+15550100101", "email": "test@example.org"},
                   {"in_person": True, "client_id": str(uuid4())}, {"in_person": True, "source": "online"}):
        assert manual(c, **fields).status_code == 422
    with admin.begin() as db:
        db.execute(text("UPDATE trial SET ends_at=now() WHERE company_id=:id"), {"id": c.cid})
    response = manual(c, in_person=True)
    assert response.status_code == 403 and response.json()["code"] == "trial_expired"
    assert counts(admin, c) == [0, 0, 0, 0]
    route = c.http.app.openapi()["paths"][VISITS]["post"]
    assert route["security"] and "409" in route["responses"]


def test_private_visit_views(salon, admin, caplog):
    http = salon.http
    companies = [salon, Catalog(http).populate()]
    cases = []
    phone = "+15550100101"
    email = f"{uuid4().hex}@example.org"
    caplog.set_level("INFO")
    for company in companies:
        company.slug = company.public["Host"].split(".")[0]
        company.path = BUSINESS + f"staff/{company.staff}/"
        second = company.add("branches", BRANCH)["id"]
        company.patch("staff/" + company.staff, {"branch_ids": [company.branch, second]})
        company.add("offerings", dict(company.triple, branch_id=second))
        replace(company, shift(company.branch, end="12:00"), shift(second, "12:00", "15:00"))
        manager_path, manager = enroll(company, "branch_manager")
        staff_path, staff = enroll(company, "staff")
        token = verify(http, company.slug, issue(http, company.slug, email=email)).json()
        guest = headers(company.slug, token["access_token"])
        name = "Клиент-" + company.slug
        key = uuid4()
        online = book(company, guest, key=key, client_name=name)
        assert online.status_code == 201
        a = online.json()
        assert read(company, a, guest).json() == a
        assert book(company, guest, key=key, client_name=name).json() == a
        assert book(company, guest, key=key, client_name="Иное").status_code == 409
        assert not {"client_name", "contact", "contact_verified", "client_id"} & a.keys()
        assert email not in online.text and name not in online.text
        assert http.get(VISITS, headers=guest).status_code == 401
        b = manual(company, branch_id=second, phone=phone, starts_at="2030-01-07T12:00:00+01:00").json()
        manual_key = uuid4()
        fields = dict(email=email, client_name="Вручную", starts_at="2030-01-07T10:00:00+01:00")
        unlinked = manual(company, manager, manual_key, **fields).json()
        assert read(company, unlinked, guest).status_code == 404
        full = [dict(a, client_name=name, contact=email, contact_verified=True),
                dict(unlinked, client_name="Вручную", contact=email, contact_verified=False),
                dict(b, client_name="Тест", contact=phone, contact_verified=False)]
        cases.append((company, manager_path, manager, staff_path, staff, full, manual_key, fields))
        with admin.connect() as db:
            for table, column in (("appointment_history", "snapshot"), ("appointment_result", "response")):
                snapshots = db.scalars(text(f"SELECT {column} FROM {table} WHERE company_id=:id"),
                                       {"id": company.cid}).all()
                assert len(snapshots) == 3
                assert all(set(item) == set(a) for item in snapshots)

    for i, (company, mp, manager, sp, staff, full, key, fields) in enumerate(cases):
        other, _, _, _, _, foreign, _, _ = cases[1 - i]
        names = [{k: v for k, v in item.items() if k not in ("contact", "contact_verified")}
                 for item in full]
        for auth, expected in ((company.auth, full), (manager, full[:2]), (staff, names)):
            response = http.get(VISITS, headers=auth)
            assert response.json() == {"items": expected, "next_offset": None}
            for offset, item in enumerate(expected):
                page = http.get(VISITS, headers=auth, params={"limit": 1, "offset": offset})
                assert page.json() == {"items": [item],
                                       "next_offset": offset + 1 if offset + 1 < len(expected) else None}
            assert response.headers["cache-control"] == "no-store"
            for item in expected:
                assert http.get(VISITS + "/" + item["id"], headers=auth).json() == item
            assert http.get(VISITS + "/" + foreign[0]["id"], headers=auth).status_code == 404
            assert http.get(VISITS, headers=auth, params={"branch_id": other.branch}).json() == {
                "items": [], "next_offset": None}
            assert http.get(VISITS, headers={**auth, **other.public}).status_code == 401
        assert http.get(VISITS + "/" + full[2]["id"], headers=manager).status_code == 404
        for path, auth, expected in ((mp, manager, full), (sp, staff, names)):
            assert http.put(path + "/branches", headers=company.auth,
                            json={"branch_ids": [full[2]["branch_id"]]}).status_code == 200
            assert http.get(VISITS, headers=auth).json() == {"items": expected[2:], "next_offset": None}
            assert http.get(VISITS + "/" + full[0]["id"], headers=auth).status_code == 404
            assert http.delete(path, headers=company.auth).status_code == 204
        assert manual(company, manager, key, **fields).status_code == 401
        assert http.delete(API + "/auth/sessions/current", headers=company.auth).status_code == 204
        for auth in (company.auth, manager, staff):
            assert http.get(VISITS, headers=auth).status_code == 401
            assert http.get(VISITS + "/" + full[2]["id"], headers=auth).status_code == 401
    for value in (email, phone, "Клиент-", "Вручную"):
        assert value not in caplog.text


def test_online_optional_name(salon):
    key = uuid4()
    original = book(salon, key=key)
    assert original.status_code == 201
    assert book(salon, key=key, client_name=None).json() == original.json()
    assert book(salon, key=key, client_name="Новое").status_code == 409
    for invalid in (" ", "x" * 151, "secret\x00name"):
        response = book(salon, client_name=invalid)
        assert response.status_code == 422 and "secret" not in response.text
    for field in ("phone", "email", "contact_verified", "client_id"):
        assert book(salon, **{field: "secret"}).status_code == 422


def test_calendar_page(salon):
    c = salon
    replace(c, shift(c.branch, "23:00", "02:00"))
    first = book(c, start="23:30").json()
    second = book(c, starts_at="2030-01-08T00:15:00+01:00").json()

    def ids(**params):
        response = c.http.get(VISITS, headers=c.auth, params=params)
        assert response.status_code == 200
        assert response.json()["next_offset"] is None
        return [v["id"] for v in response.json()["items"]]

    window = {"from": "2030-01-08T00:00:00+01:00", "to": "2030-01-07T23:15:00Z"}
    assert ids(**window, limit=1, branch_id=c.branch, staff_id=c.staff, status="confirmed") == [first["id"]]
    assert ids(**{"from": first["ends_at"]}, limit=100) == [second["id"]]
    assert ids(to=first["starts_at"]) == []
    assert ids(offset=2) == []
    assert ids(status="cancelled") == []
    assert ids(**{"from": "2030-01-07T17:00:00-06:00", "to": "2030-01-08T02:10:00+03:00"}) == [first["id"]]


def test_invalid_calendar_filters(salon):
    secret = "invalid-" + uuid4().hex
    for field, value in (("from", "2030-01-07T00:00:00"), ("to", "1000000000"),
                         ("status", secret), ("limit", 0), ("limit", 101), ("offset", -1),
                         ("offset", 2**31), ("branch_id", secret), ("staff_id", secret)):
        result = salon.http.get(VISITS, headers=salon.auth, params={field: value})
        assert result.status_code == 422 and secret not in result.text
        assert result.json()["code"] == "invalid_input"
        assert result.json()["details"][0]["field"] == "query." + field
    for end in ("2030-01-07T00:00:00Z", "2030-01-07T00:00:00+01:00"):
        result = salon.http.get(VISITS, headers=salon.auth,
                                params={"from": "2030-01-07T01:00:00+01:00", "to": end})
        assert result.status_code == 422
        assert result.json()["details"] == [{"field": "query.to", "reason": "invalid_range"}]
