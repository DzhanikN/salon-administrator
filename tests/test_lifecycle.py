from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.modules.bookings import service
from tests.owner_support import API, admin, client, headers
from tests.test_bookings import age, book, confirm, counts, parse, pytestmark, read, salon
from tests.test_calendar import c, query, starts
from tests.test_catalog import Catalog
from tests.test_guest import issue, parallel, verify


def change(c, v, action="cancel", start="11:00", *, owner=False, who=None, key=None):
    path = API + ("/business" if owner else "") + f"/appointments/{v['id']}/{action}"
    auth = who or (c.auth if owner else c.first)
    h = {**auth, "If-Match": f'"{v["version"]}"', "Idempotency-Key": str(key or uuid4())}
    body = {"starts_at": f"2030-01-07T{start}:00+01:00"} if action == "reschedule" else None
    return c.http.post(path, headers=h, json=body)


def reminders(admin, c):
    with admin.connect() as db:
        return db.execute(text("""
            SELECT version, starts_at FROM appointment_reminder WHERE company_id=:id
        """), {"id": c.cid}).all()


def test_reverify_one_visit_and_permissions(salon, admin):
    c = salon
    email = f"{uuid4().hex}@example.org"

    def login():
        result = verify(c.http, c.slug, issue(c.http, c.slug, email=email))
        return headers(c.slug, result.json()["access_token"])

    old = login()
    v = book(c, old).json()
    assert change(c, v, who=c.second).status_code == 404
    assert change(c, v, owner=True, who=old).status_code == 401
    assert change(c, v, owner=True, who=Catalog(c.http).auth).status_code == 404
    with admin.begin() as db:
        db.execute(text("UPDATE guest_session SET expires_at=now() WHERE company_id=:id"),
                   {"id": c.cid})
    assert read(c, v, old).status_code == 401
    fresh = login()
    assert read(c, v, fresh).json() == v
    assert c.http.get(API + "/appointments", headers=fresh).status_code == 405
    assert change(c, v, who=fresh).json()["status"] == "cancelled"


def set_time(c, admin, monkeypatch, now):
    with admin.begin() as db:
        for table, field in (("trial", "ends_at"), ("guest_session", "expires_at"),
                             ("login_session", "expires_at")):
            db.execute(text(f"UPDATE {table} SET {field}=:until WHERE company_id=:id"),
                       {"until": now + timedelta(days=1), "id": c.cid})
    monkeypatch.setattr(service, "clock", lambda db: now)


@pytest.mark.parametrize("minutes", [120, 0, 30])
@pytest.mark.parametrize("action", ["cancel", "reschedule"])
def test_cutoff(salon, admin, monkeypatch, minutes, action):
    c = salon
    v = book(c).json()
    assert c.http.get(API + "/business/profile", headers=c.auth).json()["client_cutoff_minutes"] == 120
    c.patch("profile", {"client_cutoff_minutes": minutes})
    limit = parse(v["starts_at"]) - timedelta(minutes=minutes)
    set_time(c, admin, monkeypatch, limit)
    assert change(c, v, action).json()["code"] == "change_deadline"
    if minutes:
        assert change(c, v, action, owner=True).status_code == 200
    else:
        assert change(c, v, action, owner=True).status_code == 409
        monkeypatch.setattr(service, "clock", lambda db: limit - timedelta(microseconds=1))
        assert change(c, v, action).status_code == 200


def test_move_snapshot_replay_cancel(salon, admin):
    c = salon
    v = book(c).json()
    c.patch("services/" + c.service, {"duration_minutes": 120, "base_price_kopecks": 1})
    key = uuid4()
    moved = change(c, v, "reschedule", "09:15", key=key).json()
    assert moved == dict(v, starts_at="2030-01-07T08:15:00Z", ends_at="2030-01-07T09:00:00Z",
                         version=2)
    assert change(c, v, "reschedule", "09:15", key=key).json() == moved
    assert change(c, v, "reschedule", key=key).json()["code"] == "idempotency_mismatch"
    assert change(c, v).status_code == 412
    assert reminders(admin, c) == [(2, parse(moved["starts_at"]))]
    cancelled = change(c, moved, key=key).json()
    assert cancelled["status"] == "cancelled"
    assert change(c, moved, key=key).json() == change(c, cancelled).json() == cancelled
    assert not reminders(admin, c)
    assert counts(admin, c) == [1, 3, 3, 4]
    assert book(c, c.second).status_code == 201


def test_manual_move(salon, admin, monkeypatch):
    c = salon
    v = book(c).json()
    c.patch("profile", {"manual_confirmation": True})
    now = parse(v["starts_at"]) - timedelta(minutes=10)
    set_time(c, admin, monkeypatch, now)
    moved = change(c, v, "reschedule", owner=True).json()
    assert moved["status"] == "pending" and not reminders(admin, c)
    assert parse(moved["confirmation_deadline"]) == now + timedelta(hours=2)
    moved = change(c, moved, "reschedule", "10:00", owner=True).json()
    assert moved["confirmation_deadline"] == moved["starts_at"]
    assert confirm(c, moved, '"3"').json()["status"] == "confirmed"
    assert reminders(admin, c) == [(4, parse(moved["starts_at"]))]


@pytest.mark.parametrize("action,field,status", [("no-show", "starts_at", "no_show"),
                                                  ("complete", "ends_at", "completed")])
def test_terminal(salon, admin, monkeypatch, action, field, status):
    c = salon
    v = book(c).json()
    assert change(c, v, action, owner=True).status_code == 409
    set_time(c, admin, monkeypatch, parse(v[field]))
    done = change(c, v, action, owner=True).json()
    assert done["status"] == status
    for op in ("cancel", "reschedule", "complete", "no-show", "confirm"):
        assert change(c, done, op, owner=True).status_code == 409
    assert counts(admin, c) == [1, 2, 2, 2]


def test_expired_and_trial(salon, admin):
    c = salon
    c.patch("profile", {"manual_confirmation": True})
    old = book(c).json()
    with admin.begin() as db:
        age(db, c)
    assert change(c, old, "reschedule").json()["code"] == "appointment_expired"
    assert change(c, old).json()["code"] == "appointment_expired"
    v = book(c).json()
    with admin.begin() as db:
        db.execute(text("UPDATE trial SET ends_at=now() WHERE company_id=:id"), {"id": c.cid})
    for owner in (True, False):
        assert change(c, v, "reschedule", owner=owner).json()["code"] == "trial_expired"
    assert change(c, v).json()["status"] == "cancelled"


def test_move_races_booking(salon):
    c = salon
    v = book(c).json()
    moved, new = parallel(lambda: change(c, v, "reschedule"),
                          lambda: book(c, c.second, "11:00"))
    assert (moved.status_code, new.status_code) in ((200, 409), (409, 201))
    assert ("09:00" in starts(query(c))) == (moved.status_code == 200)
    assert "11:00" not in starts(query(c))


def test_rollback(salon, admin, monkeypatch):
    c = salon
    v = book(c).json()
    book(c, c.second, "11:00")
    assert change(c, v, "reschedule").json()["code"] == "slot_taken"

    def fail(tenant, *args):
        tenant.session.flush()
        raise RuntimeError("rollback")

    monkeypatch.setattr(service, "save", fail)
    for op in ("reschedule", "cancel"):
        result = change(c, v, op, "12:00")
        assert result.status_code == 500 and result.json()["code"] == "internal_error"
        assert read(c, v).json() == v
        assert counts(admin, c) == [2, 2, 2, 2]
        assert len(reminders(admin, c)) == 2
        assert "09:00" not in starts(query(c))


@pytest.mark.parametrize("operation", ["confirm", "reschedule"])
def test_same_version_race(salon, admin, operation):
    c = salon
    c.patch("profile", {"manual_confirmation": True})
    v = book(c).json()
    results = parallel(lambda: change(c, v), lambda: change(c, v, operation, owner=True))
    assert sorted(r.status_code for r in results) == [200, 412]
    assert counts(admin, c) == [1, 2, 2, 2]


def test_reminder_scope(salon):
    c = salon
    visit = book(c).json()
    other = Catalog(c.http)
    with c.http.app.state.engine.begin() as db:
        query = text("SELECT appointment_id FROM appointment_reminder")
        assert not db.scalar(query)
        db.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": other.cid})
        assert not db.scalar(query)
    with c.http.app.state.engine.begin() as db:
        db.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": c.cid})
        assert str(db.scalar(query)) == visit["id"]
