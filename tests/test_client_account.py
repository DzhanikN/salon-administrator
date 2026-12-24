from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.modules.bookings import service
from tests.owner_support import API, admin, client, headers
from tests.test_bookings import book, counts, pytestmark, read, salon
from tests.test_calendar import c
from tests.test_catalog import Catalog
from tests.test_guest import issue, parallel, verify
from tests.test_lifecycle import change
from tests.test_manual_booking import manual

BASE = API + "/client"
VISITS = BASE + "/appointments"
ME = BASE + "/me"
SESSION = BASE + "/sessions"


def origin(c):
    return {**c.public, "Origin": "http://" + c.public["Host"]}


def answer(c, contact, path=BASE + "/challenges", auth=None):
    response = c.http.post(path, headers=auth or origin(c), json=contact)
    assert response.status_code == 202, response.text
    message = c.http.app.state.guest_channels["sms" if "phone" in contact else "email"].messages[-1]
    assert response.json() == {"challenge_id": str(message.challenge_id)}
    return dict(response.json(), code=message.code.get_secret_value())


def login(c, contact):
    body = answer(c, contact)
    result = c.http.post(SESSION, headers=origin(c), json=body)
    assert result.status_code == 200, result.text
    cookie = result.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Max-Age=2592000" in cookie
    assert "domain=" not in cookie.lower() and "Path=/" in cookie
    c.http.cookies.clear()
    return {**origin(c), "Cookie": cookie.split(";")[0], "X-CSRF-Token": result.json()["csrf_token"]}


def command(auth, key=None, version=1):
    return {**auth, "Idempotency-Key": str(key or uuid4()), "If-Match": f'"{version}"'}


def create(c, auth, hour=9, key=None):
    return c.http.post(VISITS, headers=command(auth, key),
                       json=dict(c.triple, starts_at=f"2030-01-07T{hour:02}:00:00+01:00"))


@pytest.mark.parametrize("contact", [{"phone": "+15550100202"}, {"email": "account@example.org"}])
def test_registration_session_and_isolation(salon, admin, contact, caplog):
    c = salon
    http = c.http
    other = Catalog(http).populate()
    caplog.set_level("INFO")
    assert http.post(BASE + "/challenges", headers=c.public, json=contact).status_code == 403
    code = answer(c, contact)
    assert http.post(SESSION, headers=origin(other), json=code).status_code == 400
    assert http.post(SESSION, headers={**c.public, "Origin": origin(other)["Origin"]},
                     json=code).status_code == 403
    assert verify(http, c.slug, dict(code, purpose="booking")).status_code == 400
    results = parallel(*[lambda: http.post(SESSION, headers=origin(c), json=code)] * 2)
    assert sorted(r.status_code for r in results) == [200, 400]
    first = next(r for r in results if r.status_code == 200)
    assert set(first.json()) == {"expires_at", "csrf_token"}
    http.cookies.clear()
    for credentials in (c.auth, c.first):
        assert http.get(ME, headers=credentials).status_code == 401
    auth = login(c, contact)
    profile = http.get(ME, headers=auth)
    assert profile.headers["cache-control"] == "no-store"
    assert profile.json()["contact"] == next(iter(contact.values()))
    assert profile.json()["csrf_token"] == auth["X-CSRF-Token"]
    expires = datetime.fromisoformat(profile.json()["expires_at"].replace("Z", "+00:00"))
    assert abs(expires - datetime.now(timezone.utc) - timedelta(days=30)) < timedelta(minutes=1)
    assert http.get(ME, headers={**auth, **other.public}).status_code == 401
    assert http.get(API + "/me", headers=auth).status_code == 401
    assert book(c, who=auth).status_code == 401
    foreign = login(other, contact)
    assert http.get(ME, headers=foreign).status_code == 200
    assert http.get(ME, headers={**foreign, **c.public}).status_code == 401
    with admin.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM client_account WHERE company_id=:id"),
                         {"id": c.cid}) == 1
        db.execute(text("UPDATE account_session SET expires_at=now() WHERE company_id=:id"),
                   {"id": c.cid})
    assert http.get(ME, headers=auth).status_code == 401
    assert create(c, auth).status_code == 401
    for secret in (auth["Cookie"].split("=")[1], auth["X-CSRF-Token"], next(iter(contact.values()))):
        assert secret not in caplog.text


def test_account_visits_and_csrf(salon, admin, monkeypatch):
    c = salon
    http = c.http
    auth = login(c, {"email": "first@example.org"})
    other = login(c, {"email": "second@example.org"})
    key = uuid4()
    bad = {**auth, "X-CSRF-Token": other["X-CSRF-Token"]}
    missing = {k: v for k, v in auth.items() if k != "X-CSRF-Token"}
    for invalid in (bad, missing, {**auth, "Origin": "http://other.example.test"}):
        assert create(c, invalid, key=key).status_code == 403
        assert http.delete(SESSION + "/current", headers=invalid).status_code == 403
    result = create(c, auth, key=key)
    assert result.status_code == 201
    a = result.json()
    path = result.headers["location"]
    assert http.get(path, headers=auth).json() == create(c, auth, key=key).json() == a
    assert create(c, auth, hour=10, key=key).status_code == 409
    assert counts(admin, c) == [1, 1, 1, 1]
    assert http.get(path, headers=other).status_code == 404
    assert http.get(VISITS, headers=other).json()["items"] == []
    for action, body in (("cancel", None), ("reschedule", {"starts_at": "2030-01-07T11:00:00+01:00"})):
        assert http.post(path + "/" + action, headers=command(other), json=body).status_code == 404
        assert http.post(path + "/" + action, headers=command(bad), json=body).status_code == 403
    b = create(c, auth, hour=10).json()
    assert http.get(VISITS, headers=auth, params={"limit": 1}).json() == {"items": [a], "next_offset": 1}
    assert http.get(VISITS, headers=auth, params={"limit": 1, "offset": 1}).json() == {
        "items": [b], "next_offset": None}
    assert http.get(VISITS, headers=auth, params={"limit": 101}).status_code == 422
    move = command(auth)
    body = {"starts_at": "2030-01-07T11:00:00+01:00"}
    moved = http.post(path + "/reschedule", headers=move, json=body)
    assert moved.status_code == 200 and moved.json()["version"] == 2
    assert http.post(path + "/reschedule", headers=move, json=body).json() == moved.json()
    assert http.post(path + "/cancel", headers=command(auth)).status_code == 412
    cancel = command(auth, version=2)
    cancelled = http.post(path + "/cancel", headers=cancel)
    assert cancelled.json()["status"] == "cancelled"
    assert http.post(path + "/cancel", headers=cancel).json() == cancelled.json()
    with monkeypatch.context() as patch:
        patch.setattr(service, "clock", lambda db: datetime(2030, 1, 7, 9, 30, tzinfo=timezone.utc))
        assert http.get(VISITS, headers=auth, params={"period": "past"}).json()["items"] == [b]
        assert http.get(VISITS, headers=auth).json()["items"] == [cancelled.json()]
    logout = http.delete(SESSION + "/current", headers=auth)
    assert logout.status_code == 204 and "Max-Age=0" in logout.headers["set-cookie"]
    assert http.get(path, headers=auth).status_code == 401
    assert create(c, auth, key=key).status_code == 401
    assert http.post(path + "/cancel", headers=cancel).status_code == 401
    assert http.get(ME, headers=other).status_code == 200


def test_claim_only_one_visit(salon, admin):
    c = salon
    http = c.http
    contact = {"email": "claim@example.org"}
    verified = verify(http, c.slug, issue(http, c.slug, **contact))
    guest = headers(c.slug, verified.json()["access_token"])
    key = uuid4()
    a = book(c, guest, key=key).json()
    b = book(c, guest, start="10:00").json()
    m = manual(c, **contact, starts_at="2030-01-07T12:00:00+01:00").json()
    auth = login(c, contact)
    other = login(c, {"email": "other@example.org"})
    foreign = login(Catalog(http).populate(), contact)
    path = VISITS + "/" + a["id"]
    link = path + "/claim"
    send = link + "/challenges"
    assert http.get(VISITS, headers=auth).json()["items"] == []
    assert http.get(path, headers=auth).status_code == 404
    assert http.post(path + "/cancel", headers=command(auth)).status_code == 404
    for wrong in (other, foreign):
        assert http.post(send, headers=wrong).status_code == 404
    assert http.post(VISITS + "/" + m["id"] + "/claim/challenges", headers=auth).status_code == 404
    bad = {**auth, "X-CSRF-Token": other["X-CSRF-Token"]}
    assert http.post(send, headers=bad).status_code == 403
    code = answer(c, contact, send, auth)
    assert http.post(SESSION, headers=origin(c), json=code).status_code == 400
    assert http.post(link, headers=bad, json=code).status_code == 403
    assert http.post(link, headers=other, json=code).status_code == 400
    assert http.post(VISITS + "/" + b["id"] + "/claim", headers=auth, json=code).status_code == 400
    assert http.post(link, headers=auth, json=answer(c, contact)).status_code == 400
    results = parallel(*[lambda: http.post(link, headers=auth, json=code)] * 2)
    assert sorted(r.status_code for r in results) == [204, 400]
    assert http.get(VISITS, headers=auth).json()["items"] == [a]
    assert http.get(path, headers=auth).json() == a
    assert read(c, a, guest).status_code == 404
    assert book(c, guest, key=key).status_code == 404
    assert change(c, a, who=guest).status_code == 404
    assert read(c, b, guest).json() == b
    direct = create(c, auth, hour=11, key=key).json()
    assert read(c, direct, guest).status_code == 404
    assert change(c, direct, who=guest).status_code == 404
    assert http.post(path + "/cancel", headers=command(auth)).status_code == 200
    with http.app.state.engine.begin() as db:
        for table in ("account_session", "client_account"):
            assert db.scalar(text(f"SELECT count(*) FROM {table}")) == 0
            db.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": c.cid})
            assert db.scalar(text(f"SELECT count(*) FROM {table}")) == 2
            db.execute(text("SELECT set_config('app.company_id', '', true)"))


def test_secure_cookie_and_contract(salon, monkeypatch):
    c = salon
    http = c.http
    monkeypatch.setattr(http.app.state, "production", True)
    auth = {**c.public, "Origin": "https://" + c.public["Host"]}
    code = answer(c, {"email": "secure@example.org"}, auth=auth)
    result = http.post(SESSION, headers=auth, json=code)
    cookie = result.headers["set-cookie"]
    assert cookie.startswith("__Host-client=") and "Secure" in cookie and "Domain" not in cookie
    assert http.get(ME, headers={**auth, "Cookie": cookie.split(";")[0]}).status_code == 200
    spec = http.app.openapi()
    assert spec["components"]["securitySchemes"]["ClientCookie"]["in"] == "cookie"
    for path, operations in spec["paths"].items():
        if not path.startswith(BASE + "/") or path in (SESSION, BASE + "/challenges"):
            continue
        for method, route in operations.items():
            assert route["security"] == [{"ClientCookie": []}]
            if method != "get":
                required = {p["name"].lower() for p in route["parameters"] if p["required"]}
                assert {"origin", "x-csrf-token"} <= required


def test_account_otp_limits(salon, admin):
    c = salon
    contact = {"email": "limits@example.org"}

    def submit(code):
        return c.http.post(SESSION, headers=origin(c), json=code).status_code

    replaced = answer(c, contact)
    new = answer(c, contact)
    assert submit(replaced) == 400
    wrong = dict(new, code=new["code"].translate(str.maketrans("0123456789", "1234567890")))
    for status in (400, 400, 400, 400, 429):
        assert submit(wrong) == status
    assert submit(new) == 429
    expired = answer(c, contact)
    with admin.begin() as db:
        db.execute(text("UPDATE guest_challenge SET expires_at=now() WHERE id=:id"),
                   {"id": expired["challenge_id"]})
    assert submit(expired) == 400
    with admin.connect() as db:
        assert not db.scalar(text("SELECT count(*) FROM client_account WHERE company_id=:id"),
                             {"id": c.cid})


def test_account_relogin_and_cutoff(salon):
    c = salon
    contact = {"email": "again@example.org"}
    auth = login(c, contact)
    result = create(c, auth)
    path = result.headers["location"]
    assert c.http.delete(SESSION + "/current", headers=auth).status_code == 204
    fresh = login(c, contact)
    assert c.http.get(path, headers=fresh).json() == result.json()
    assert c.http.get(path, headers=auth).status_code == 401
    c.patch("profile", {"client_cutoff_minutes": 2147483647})
    for action, body in (("cancel", None), ("reschedule", {"starts_at": "2030-01-07T11:00:00+01:00"})):
        response = c.http.post(path + "/" + action, headers=command(fresh), json=body)
        assert response.status_code == 409 and response.json()["code"] == "change_deadline"
