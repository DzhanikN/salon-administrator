from uuid import uuid4

from sqlalchemy import text

from tests.owner_support import admin, client, headers
from tests.test_bookings import book, counts, pytestmark, read, salon
from tests.test_calendar import c, replace, shift
from tests.test_catalog import BRANCH, Catalog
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
    assert c.http.get(a.headers["location"], headers=c.auth).json() == v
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
