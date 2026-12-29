import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.modules.bookings import service, worker
from tests.owner_support import API, admin, client
from tests.test_calendar import c, shift, replace, query, starts, add, exception
from tests.test_catalog import Catalog, BRANCH
from tests.test_guest import guest, parallel

pytestmark = pytest.mark.skipif(os.getenv("RUN_POSTGRES_TESTS") != "1", reason="requires PostgreSQL")
PATH = API + "/appointments"


@pytest.fixture
def salon(c):
    c.slug = c.public["Host"].split(".")[0]
    c.first = guest(c.http, c.slug)
    c.second = guest(c.http, c.slug)
    replace(c, shift(c.branch, end="15:00"))
    return c


def book(c, who=None, start="09:00", key=None, **extra):
    headers = {**(who or c.first), "Idempotency-Key": str(key or uuid4())}
    body = dict(c.triple, starts_at=f"2030-01-07T{start}:00+01:00")
    return c.http.post(PATH, headers=headers, json={**body, **extra})


def confirm(c, visit, version='"1"', key=None, auth=None):
    headers = {**(auth or c.auth), "Idempotency-Key": str(key or uuid4())}
    if version:
        headers["If-Match"] = version
    return c.http.post(API + "/business/appointments/" + visit["id"] + "/confirm", headers=headers)


def read(c, visit, who=None):
    return c.http.get(PATH + "/" + visit["id"], headers=who or c.first)


def counts(admin, c):
    with admin.connect() as db:
        return [db.scalar(text(f"SELECT count(*) FROM appointment{suffix} WHERE company_id=:id"),
                          {"id": c.cid}) for suffix in ("", "_history", "_outbox", "_result")]


def test_atomic_replay_and_snapshot(salon, admin):
    c = salon
    c.patch("offerings/" + c.offering, {"price_override_kopecks": 0})
    key = uuid4()
    a, b = parallel(*[lambda: book(c, key=key)] * 2)
    assert a.status_code == b.status_code == 201
    assert a.json() == b.json()
    visit = a.json()
    assert visit["price_kopecks"] == 0 and visit["duration_minutes"] == 45
    assert visit["status"] == "confirmed" and visit["confirmation_deadline"] is None
    assert visit["ends_at"] == "2030-01-07T08:45:00Z"
    assert starts(query(c))[0] == "09:45"
    assert book(c, key=key, start="10:00").json()["code"] == "idempotency_mismatch"
    assert book(c, ends_at=visit["ends_at"], price_kopecks=1).status_code == 422
    c.patch("services/" + c.service, {"duration_minutes": 60})
    c.patch("offerings/" + c.offering, {"price_override_kopecks": 123})
    assert read(c, visit).json() == book(c, key=key).json() == visit
    assert counts(admin, c) == [1, 1, 1, 1]
    replace(c, status=409)
    add(c, exception("vacation"), status=409)
    assert starts(query(c))[0] == "09:45"


@pytest.mark.parametrize("manual", [False, True])
def test_race_and_gist(salon, admin, manual):
    c = salon
    c.patch("profile", {"manual_confirmation": manual})
    second = c.add("branches", BRANCH)["id"]
    c.patch("staff/" + c.staff, {"branch_ids": [c.branch, second]})
    c.add("offerings", dict(c.triple, branch_id=second))
    # API запрещает пересечение смен. Имитируем импорт некорректного графика.
    with admin.begin() as db:
        db.execute(text("""
            INSERT INTO calendar_rule(company_id,id,staff_id,branch_id,kind,weekday,
                                      valid_from,valid_until,local_start,local_end)
            SELECT company_id,:new,staff_id,:other,kind,weekday,
                   valid_from,valid_until,local_start,local_end
            FROM calendar_rule WHERE company_id=:cid
        """), {"new": uuid4(), "other": second, "cid": c.cid})
    results = parallel(lambda: book(c), lambda: book(c, c.second, "09:15", branch_id=second))
    assert sorted(r.status_code for r in results) == [201, 409]
    assert next(r for r in results if r.status_code == 409).json()["code"] == "slot_taken"
    assert counts(admin, c) == [1, 1, 1, 1]
    winner = next(r.json() for r in results if r.status_code == 201)
    opposite = c.branch if winner["branch_id"] == second else second
    assert "09:15" not in starts(query(c, branch_id=opposite))
    with pytest.raises(IntegrityError) as error, admin.begin() as db:
        db.execute(text("""
            INSERT INTO appointment
            SELECT company_id, :new, client_id, guest_digest, :other, staff_id, service_id,
                   starts_at, ends_at, created_at, confirmation_deadline, price_kopecks,
                   currency, duration_minutes, status, version
            FROM appointment WHERE company_id=:cid
        """), {"new": uuid4(), "other": opposite, "cid": c.cid})
    assert error.value.orig.diag.constraint_name == "appointment_overlap"
    same = parallel(lambda: book(c, start="13:00"),
                    lambda: book(c, c.second, "13:00", branch_id=second))
    assert sorted(r.status_code for r in same) == [201, 409]
    a, b = parallel(lambda: book(c, start="11:00"), lambda: book(c, c.second, "11:45"))
    assert a.status_code == b.status_code == 201


def parse(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_boundary(salon, admin, monkeypatch, offset):
    c = salon
    c.patch("profile", {"manual_confirmation": True})
    key = uuid4()
    visit = book(c, key=key).json()
    deadline = parse(visit["confirmation_deadline"])
    assert deadline == parse(visit["created_at"]) + timedelta(hours=2)
    assert confirm(c, visit, None).status_code == 428
    assert confirm(c, visit, '"2"').status_code == 412
    monkeypatch.setattr(service, "clock", lambda db: deadline + timedelta(microseconds=offset))
    for status in ("expired", "pending"):
        page = c.http.get(API + "/business/appointments", headers=c.auth, params={"status": status}).json()
        if (offset >= 0) == (status == "expired"):
            assert [(v["id"], v["status"]) for v in page["items"]] == [(visit["id"], status)]
        else:
            assert page == {"items": [], "next_offset": None}
    assert counts(admin, c) == [1, 1, 1, 1]
    command = uuid4()
    result = confirm(c, visit, key=command)
    if offset < 0:
        assert result.status_code == 200 and result.json()["status"] == "confirmed"
        assert confirm(c, visit, key=command).json() == result.json()
        assert counts(admin, c) == [1, 2, 2, 2]
    else:
        assert result.status_code == 409 and result.json()["code"] == "appointment_expired"
        assert confirm(c, visit, '"3"').json()["code"] == "appointment_expired"
        assert counts(admin, c) == [1, 2, 2, 1]
    monkeypatch.undo()
    assert book(c, key=key).json() == visit


def age(db, c):
    db.execute(text("""
        UPDATE appointment SET created_at=now()-interval '3 hours',
            confirmation_deadline=now()-interval '1 hour' WHERE company_id=:cid
    """), {"cid": c.cid})


@pytest.mark.parametrize("background", [False, True])
def test_expiry_race(salon, admin, background):
    c = salon
    c.patch("profile", {"manual_confirmation": True})
    old = book(c).json()
    assert "09:00" not in starts(query(c))
    with admin.begin() as db:
        age(db, c)
    assert read(c, old).json()["status"] == "expired"
    assert "09:00" in starts(query(c))

    def run():
        return worker.run(c.http.app.state.engine, c.slug)

    if background:
        assert sorted(parallel(run, run)) == [0, 1]
    results = parallel(lambda: book(c), lambda: book(c, c.second))
    assert sorted(r.status_code for r in results) == [201, 409]
    assert run() == 0
    assert confirm(c, old).json()["code"] == "appointment_expired"
    assert counts(admin, c) == [2, 3, 3, 2]
    assert "09:00" not in starts(query(c))


def test_guest_scope_and_trial(salon, admin):
    c = salon
    other = Catalog(c.http).populate()
    visit = book(c).json()
    assert read(c, visit, c.second).status_code == 404
    assert read(c, visit, {**c.first, **other.public}).status_code == 401
    assert book(c, c.public).status_code == book(c, c.auth).status_code == 401
    assert book(c, **other.triple).status_code == 404
    assert confirm(c, visit, auth=c.first).status_code == 401
    assert confirm(c, visit, auth=other.auth).status_code == 404
    with c.http.app.state.engine.connect() as db:
        for table in ("appointment", "appointment_outbox", "appointment_result", "appointment_history"):
            assert not db.scalar(text(f"SELECT count(*) FROM {table}"))
    with admin.begin() as db:
        db.execute(text("UPDATE trial SET ends_at=now() WHERE company_id=:id"), {"id": c.cid})
    assert book(c, start="11:00").status_code == 403
    with admin.begin() as db:
        db.execute(text("UPDATE guest_session SET expires_at=now() WHERE company_id=:id"), {"id": c.cid})
    assert read(c, visit).status_code == 401
    assert counts(admin, c) == [1, 1, 1, 1]


def test_short_reserve(salon, admin, monkeypatch):
    c = salon
    c.patch("profile", {"manual_confirmation": True})
    start = datetime(2030, 1, 7, 8, tzinfo=timezone.utc)
    with admin.begin() as db:
        for table, field in (("trial", "ends_at"), ("guest_session", "expires_at"),
                             ("login_session", "expires_at")):
            db.execute(text(f"UPDATE {table} SET {field}=:until WHERE company_id=:id"),
                       {"until": start + timedelta(days=1), "id": c.cid})
    monkeypatch.setattr(service, "clock", lambda db: start - timedelta(minutes=30))
    visit = book(c).json()
    assert parse(visit["confirmation_deadline"]) == start
    monkeypatch.setattr(service, "clock", lambda db: start)
    assert read(c, visit).json()["status"] == "expired"
    assert confirm(c, visit).json()["code"] == "appointment_expired"


def test_vacation_race(salon):
    c = salon
    path = c.path + "exceptions"
    absence = exception("vacation")
    a, b = parallel(lambda: book(c), lambda: c.http.post(path, headers=c.auth, json=absence))
    assert sorted((a.status_code, b.status_code)) == [201, 409]
    assert book(c, c.second).status_code == 409


def test_rollback_and_late_confirmation(salon, admin, monkeypatch):
    c = salon
    c.patch("profile", {"manual_confirmation": True})
    visit = book(c).json()
    with admin.begin() as db:
        age(db, c)
    engine = c.http.app.state.engine
    with monkeypatch.context() as patch:
        def fail(*args):
            raise RuntimeError("rollback")

        patch.setattr(service, "save", fail)
        result = book(c, c.second)
        assert result.status_code == 500 and result.json()["code"] == "internal_error"
    assert counts(admin, c) == [1, 1, 1, 1]
    result, released = parallel(lambda: confirm(c, visit), lambda: worker.run(engine, c.slug))
    assert result.json()["code"] == "appointment_expired"
    assert released in (0, 1)
    assert counts(admin, c) == [1, 2, 2, 1]
    assert worker.run(engine, c.slug) == 0


def test_confirmation_rechecks_after_wait(salon, admin, monkeypatch):
    c = salon
    c.patch("profile", {"manual_confirmation": True})
    visit = book(c).json()
    entered = Event()
    lock = service.lock_calendar

    def signal_then_lock(tenant, staff_id):
        entered.set()
        return lock(tenant, staff_id)

    monkeypatch.setattr(service, "lock_calendar", signal_then_lock)
    with ThreadPoolExecutor(1) as pool:
        with admin.begin() as db:
            db.execute(text("SELECT id FROM staff WHERE company_id=:id FOR UPDATE"), {"id": c.cid})
            future = pool.submit(confirm, c, visit)
            assert entered.wait(5)
            # Пока команда ждёт, сдвинуть срок в прошлое в той же транзакции.
            age(db, c)
        assert future.result(timeout=5).json()["code"] == "appointment_expired"
    assert counts(admin, c) == [1, 2, 2, 1]


def test_company_and_staff_independence(salon, admin):
    c = salon
    other = Catalog(c.http).populate()
    other.path = API + f"/business/staff/{other.staff}/"
    other.first = guest(c.http, other.public["Host"].split(".")[0])
    replace(other, shift(other.branch))
    staff = c.add("staff", {"name": "Ира", "branch_ids": [c.branch]})["id"]
    c.add("offerings", dict(c.triple, staff_id=staff))
    path = API + f"/business/staff/{staff}/schedule"
    assert c.http.put(path, headers=c.auth, json={"shifts": [shift(c.branch)]}).status_code == 200
    key = uuid4()
    results = parallel(lambda: book(c, key=key), lambda: book(other, key=key),
                       lambda: book(c, c.second, key=key, staff_id=staff))
    assert all(r.status_code == 201 for r in results)
    assert counts(admin, c) == [2, 2, 2, 2]
    assert counts(admin, other) == [1, 1, 1, 1]
    with pytest.raises(IntegrityError) as error, admin.begin() as db:
        db.execute(text("""
            UPDATE appointment SET client_id=(SELECT id FROM client WHERE company_id=:other)
            WHERE company_id=:cid
        """), {"other": other.cid, "cid": c.cid})
    assert error.value.orig.sqlstate == "23503"
