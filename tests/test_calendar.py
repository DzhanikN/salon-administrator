import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.modules.calendar import service
from app.modules.companies.api import bind_company
from tests.owner_support import admin, client
from tests.test_catalog import BRANCH, BUSINESS, PUBLIC, Catalog

pytestmark = pytest.mark.skipif(os.getenv("RUN_POSTGRES_TESTS") != "1", reason="requires PostgreSQL")
MONDAY = "2030-01-07"
TUESDAY = "2030-01-08"
UTC = timezone.utc


@pytest.fixture
def c(client, monkeypatch):
    monkeypatch.setattr(service, "clock", lambda db: datetime(2029, 1, 1, tzinfo=UTC))
    catalog = Catalog(client).populate()
    catalog.path = BUSINESS + f"staff/{catalog.staff}/"
    return catalog


def shift(branch, start="09:00", end="10:00", day=MONDAY, until=None):
    return dict(branch_id=branch, weekday=date.fromisoformat(day).isoweekday(),
                valid_from=day, valid_until=until or day, local_start=start, local_end=end)


def exception(kind, day=MONDAY, until=None, **extra):
    return dict(kind=kind, valid_from=day, valid_until=until or day, **extra)


def timed(kind, branch, start, end, day=MONDAY):
    return exception(kind, day, branch_id=branch, local_start=start, local_end=end)


def replace(c, *shifts, status=200):
    response = c.http.put(c.path + "schedule", headers=c.auth, json={"shifts": list(shifts)})
    assert response.status_code == status, response.text
    return response.json()


def add(c, body, status=201, key=None):
    headers = {**c.auth, "Idempotency-Key": str(key or uuid4())}
    response = c.http.post(c.path + "exceptions", headers=headers, json=body)
    assert response.status_code == status, response.text
    return response.json()


def query(c, start="2030-01-07T00:00:00+01:00", end="2030-01-08T00:00:00+01:00",
          status=200, **ids):
    params = {**c.triple, **ids, "starts_at": start, "ends_at": end}
    response = c.http.get(PUBLIC + "slots", params=params, headers=c.public)
    assert response.status_code == status, response.text
    return response.json()


def starts(rows):
    return [s["starts_at"][11:16] for s in rows]


def test_calendar_step_and_period(c):
    assert query(c) == []
    weekly = shift(c.branch, until="2030-01-14")
    assert replace(c, weekly) == replace(c, weekly)
    assert c.http.get(BUSINESS + "profile", headers=c.auth).json()["slot_step_minutes"] == 15
    initial = query(c)
    assert initial == query(c)
    assert starts(initial) == ["09:00", "09:15"]
    assert starts(query(c, end="2030-01-22T23:59:00+01:00")) == ["09:00", "09:15"] * 2
    c.patch("profile", {"slot_step_minutes": 10})
    assert starts(query(c)) == ["09:00", "09:10"]
    assert query(c)[1]["ends_at"] == "2030-01-07T09:55:00+01:00"
    assert c.get("services/" + c.service)["duration_minutes"] == 45
    for bad in [None, 0, -1, 1.5, True, 1441]:
        assert c.http.patch(BUSINESS + "profile", headers=c.auth,
                            json={"slot_step_minutes": bad}).status_code == 422
    replace(c)
    assert not query(c)


def test_past_partial_windows_and_request_limit(c, monkeypatch):
    replace(c, shift(c.branch))
    monkeypatch.setattr(service, "clock", lambda db: datetime(2030, 1, 7, 8, 0, 1, tzinfo=UTC))
    assert starts(query(c)) == ["09:15"]
    assert not query(c, end="2030-01-07T09:59:59+01:00")
    assert not query(c, "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z")
    query(c, end="2030-02-07T00:00:00+01:00")
    query(c, end="2030-02-07T00:00:01+01:00", status=422)
    query(c, end="2030-01-07T00:00:00+01:00", status=422)
    query(c, start="2030-01-07T00:00:00", status=422)
    query(c, start="1893970800", status=422)
    replace(c, shift(c.branch, day="2090-01-01"))
    assert starts(query(c, "2090-01-01T00:00:00Z", "2090-01-02T00:00:00Z")) == ["09:00", "09:15"]


def test_break_extra_and_exception_crud(c):
    c.patch("services/" + c.service, {"duration_minutes": 60})
    replace(c, shift(c.branch, end="18:00"))
    key = uuid4()
    body = timed("break", c.branch, "12:00", "13:00")
    pause = add(c, body, key=key)
    assert add(c, body, key=key) == pause
    add(c, {**body, "local_end": "14:00"}, status=409, key=key)
    found = starts(query(c))
    assert {"11:00", "13:00", "17:00"} <= set(found)
    assert not {"11:15", "11:30", "12:00", "12:45", "17:15"} & set(found)
    url = c.path + "exceptions/" + pause["id"]
    assert c.http.put(url, headers=c.auth, json={**body, "local_end": "14:00"}).status_code == 200
    assert "13:00" not in starts(query(c))
    assert c.http.delete(url, headers=c.auth).status_code == 204
    assert "13:00" in starts(query(c))
    add(c, timed("extra", c.branch, "17:30", "19:00"))
    found = starts(query(c))
    assert found[-1] == "18:00" and len(set(found)) == len(found)
    assert len(c.http.get(c.path + "schedule", headers=c.auth).json()["exceptions"]) == 1


@pytest.mark.parametrize("kind", ["day_off", "vacation", "sick_leave"])
def test_closures_override_work(c, kind):
    replace(c, shift(c.branch, "23:00", "02:00"))
    add(c, timed("extra", c.branch, "18:00", "20:00", day=TUESDAY))
    found = query(c, "2030-01-08T00:00:00+01:00", "2030-01-09T00:00:00+01:00")
    assert starts(found)[0] == "00:00" and starts(found)[-1] == "19:15"
    add(c, exception(kind, TUESDAY, "2030-01-10"))
    assert not query(c, "2030-01-08T00:00:00+01:00", "2030-01-09T00:00:00+01:00")
    assert starts(query(c, end="2030-01-08T03:00:00+01:00")) == ["23:00", "23:15"]


def test_night_shift_crosses_midnight(c):
    replace(c, shift(c.branch, "23:00", "02:00"))
    rows = query(c, end="2030-01-08T04:00:00+01:00")
    assert len(rows) == 10 and starts(rows)[-1] == "01:15"
    assert rows[3]["ends_at"] == "2030-01-08T00:30:00+01:00"
    add(c, timed("break", c.branch, "23:50", "00:20"))
    assert starts(query(c, end="2030-01-08T04:00:00+01:00")) == [
        "23:00", "00:30", "00:45", "01:00", "01:15",
    ]


def test_dst_gap_fold_and_elapsed_duration(c):
    c.patch("services/" + c.service, {"duration_minutes": 30})
    c.patch("profile", {"slot_step_minutes": 30, "timezone": "UTC"})
    c.patch("branches/" + c.branch, {"timezone": "Europe/Berlin"})
    replace(c, shift(c.branch, "01:00", "04:00", "2030-03-31"),
            shift(c.branch, "01:00", "04:00", "2030-10-27"))
    spring = query(c, "2030-03-30T23:00:00Z", "2030-03-31T04:00:00Z")
    assert starts(spring) == ["01:00", "01:30", "03:00", "03:30"]
    assert spring[1]["ends_at"] == "2030-03-31T03:00:00+02:00"
    autumn = query(c, "2030-10-26T22:00:00Z", "2030-10-27T04:00:00Z")
    assert starts(autumn) == ["01:00", "01:30", "02:00", "02:30", "02:00", "02:30", "03:00", "03:30"]
    assert autumn[2]["starts_at"].endswith("+02:00")
    assert autumn[4]["starts_at"].endswith("+01:00")
    for slot in spring + autumn:
        assert slot["timezone"] == "Europe/Berlin"
        assert datetime.fromisoformat(slot["ends_at"]) - datetime.fromisoformat(slot["starts_at"]) == timedelta(minutes=30)
    add(c, timed("break", c.branch, "02:00", "02:30", day="2030-10-27"))
    assert "02:00" not in starts(query(c, "2030-10-26T22:00:00Z", "2030-10-27T04:00:00Z"))


def other_branch(c, zone="UTC"):
    other = c.add("branches", {**BRANCH, "timezone": zone})["id"]
    c.patch("staff/" + c.staff, {"branch_ids": [c.branch, other]})
    return other


def test_branch_conflict_and_zone_changes(c):
    other = other_branch(c)
    first = shift(c.branch)
    overlapping = shift(other, "08:30", "09:30")
    assert replace(c, first, overlapping, status=409)["code"] == "calendar_conflict"
    assert not c.http.get(c.path + "schedule", headers=c.auth).json()["shifts"]
    replace(c, first, shift(other))
    for path, zone in [("profile", "UTC"), ("branches/" + other, "Europe/Berlin")]:
        result = c.http.patch(BUSINESS + path, headers=c.auth, json={"timezone": zone})
        assert result.status_code == 409
    assert c.get("branches/" + other)["timezone"] == "UTC"
    assert c.get("branches/" + c.branch)["timezone"] == "Europe/Berlin"
    add(c, timed("extra", other, "08:00", "09:00"), status=409)
    closed = add(c, exception("day_off", branch_id=c.branch))
    add(c, timed("extra", other, "08:00", "09:00"))
    assert c.http.delete(c.path + "exceptions/" + closed["id"], headers=c.auth).status_code == 409
    assert not query(c)


def test_conflicting_night_and_later_dst(c):
    other = other_branch(c)
    replace(c, shift(c.branch, "22:00", "03:00"),
            shift(other, "01:30", "02:30", TUESDAY), status=409)
    # В январе окна соприкасаются, после перевода часов пересекаются.
    replace(c, shift(c.branch, until="2030-05-01"),
            shift(other, "07:00", "08:00", until="2030-05-01"), status=409)


def test_concurrent_extras_and_lock(c):
    other = other_branch(c)
    start = Barrier(2)

    def send(branch):
        start.wait(timeout=10)
        return c.http.post(c.path + "exceptions", headers=c.auth,
                           json=timed("extra", branch, "09:00", "12:00")).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send, [other, c.branch])) == [201, 409]
    engine = c.http.app.state.engine
    with Session(engine) as first, first.begin():
        service.lock_calendar(bind_company(first, UUID(c.cid)), UUID(c.staff))
        with pytest.raises(DBAPIError) as err, Session(engine) as second, second.begin():
            second.execute(text("SET LOCAL lock_timeout='100ms'"))
            service.lock_calendar(bind_company(second, UUID(c.cid)), UUID(c.staff))
        assert err.value.orig.sqlstate == "55P03"


@pytest.mark.parametrize("resource", ["branches", "staff", "services", "offerings"])
def test_inactive_assignment(c, resource):
    replace(c, shift(c.branch))
    item = {"branches": c.branch, "staff": c.staff, "services": c.service, "offerings": c.offering}
    c.patch(resource + "/" + item[resource], {"active": False})
    query(c, status=404)


def test_calendar_rls_and_links(c, client):
    other = Catalog(client).populate()
    replace(c, shift(c.branch))
    foreign = client.get(BUSINESS + f"staff/{other.staff}/schedule", headers=c.auth)
    assert foreign.status_code == 404
    assert client.get(c.path + "schedule", headers=c.public).status_code == 401
    replace(c, shift(other.branch), status=404)
    unlinked = c.add("branches", BRANCH)["id"]
    replace(c, shift(unlinked), status=404)
    query(c, branch_id=other.branch, status=404)
    query(c, service_id=other.service, status=404)
    query(c, staff_id=other.staff, status=404)
    query(c, service_id=c.add("services", {"name": "X", "base_price_kopecks": 0, "duration_minutes": 1})["id"],
          status=404)
    engine = client.app.state.engine
    with engine.begin() as conn:
        assert not conn.scalar(text("SELECT count(*) FROM calendar_rule"))
        conn.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": other.cid})
        assert not conn.scalar(text("SELECT count(*) FROM calendar_rule"))
        assert conn.execute(text("DELETE FROM calendar_rule")).rowcount == 0
    for column, value, code in [("company_id", other.cid, "42501"), ("branch_id", unlinked, "23503")]:
        with pytest.raises(DBAPIError) as err, engine.begin() as conn:
            conn.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": c.cid})
            conn.execute(text(f"UPDATE calendar_rule SET {column}=:v"), {"v": value})
        assert err.value.orig.sqlstate == code
    assert query(c)


def test_invalid_rules(c):
    for changes in ({"weekday": 8}, {"valid_until": "2029-01-01"},
                    {"local_end": "09:00"}, {"local_start": "09:00:01"}, {"local_end": "10:00Z"}):
        replace(c, {**shift(c.branch), **changes}, status=422)
    add(c, exception("break"), status=422)
    add(c, exception("vacation", branch_id=c.branch), status=422)
    add(c, exception("other"), status=422)


def test_calendar_retries_do_not_duplicate_audit(c, admin):
    key = uuid4()
    pause = timed("break", c.branch, "09:15", "09:20")
    for _ in range(2):
        replace(c, shift(c.branch))
        add(c, pause, key=key)
    with admin.begin() as conn:
        conn.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": c.cid})
        assert conn.scalar(text("SELECT count(*) FROM owner_event WHERE company_id=:id "
                                "AND action LIKE 'calendar.%'"), {"id": c.cid}) == 2
        assert conn.scalar(text("SELECT count(*) FROM calendar_rule WHERE company_id=:id"),
                           {"id": c.cid}) == 2


def test_vacation_covers_all_branches(c):
    other = other_branch(c)
    second = {**c.triple, "branch_id": other}
    c.add("offerings", second)
    replace(c, shift(c.branch), shift(other, "11:00", "12:00"))
    assert query(c) and query(c, branch_id=other)
    add(c, exception("vacation"))
    assert not query(c) and not query(c, branch_id=other)
