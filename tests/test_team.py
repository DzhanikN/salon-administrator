import secrets
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.owner_support import API, admin, authenticated, client, login
from tests.test_bookings import book, confirm, parse, pytestmark, salon
from tests.test_calendar import TUESDAY, add, c, exception, replace, shift, timed
from tests.test_catalog import BRANCH, BUSINESS, SERVICE, Catalog
from tests.test_guest import parallel
from tests.test_lifecycle import change, set_time

INVITE = BUSINESS + "invitations"
ACCEPT = API + "/auth/invitations/accept"
MEMBERS = BUSINESS + "members"
VISITS = BUSINESS + "appointments"
RESET = API + "/auth/password-resets"


def invitation(c, role="staff"):
    data = {"role": role, "email": f"{uuid4().hex}@example.org"}
    if role == "staff":
        data["staff_id"] = c.staff
    else:
        data["branch_ids"] = [c.branch]
    return data


def issue(c, data):
    response = c.http.post(INVITE, headers=c.auth, json=data)
    assert response.status_code == 201
    mail = c.http.app.state.mail.messages[-1]
    assert mail.purpose == "invite" and mail.recipient == data["email"]
    assert mail.host == c.public["Host"]
    token = mail.token.get_secret_value()
    assert token not in response.text
    return MEMBERS + "/" + response.json()["id"], dict(
        token=token, password=secrets.token_urlsafe(24))


def enroll(c, role):
    data = invitation(c, role)
    path, body = issue(c, data)
    assert c.http.post(ACCEPT, headers=c.public, json=body).status_code == 204
    auth = authenticated(c.http, c.slug, dict(email=data["email"], password=body["password"]))
    profile = c.http.get(API + "/me", headers=auth).json()
    assert profile["role"] == role
    assert not any(key.startswith("trial_") for key in profile)
    return path, auth


def test_invitation_and_reset(salon, admin):
    c = salon
    http = c.http
    other = Catalog(http).populate()
    data = invitation(c)
    for fields, code in [({"role": "owner"}, 422), ({"active": True}, 422),
                         ({"staff_id": other.staff}, 404), ({"branch_ids": [other.branch]}, 404)]:
        assert http.post(INVITE, json={**data, **fields}, headers=c.auth).status_code == code
    path, expired = issue(c, data)
    with admin.begin() as db:
        db.execute(text("UPDATE member SET invite_until=now() WHERE email=:email"),
                   {"email": data["email"]})
    assert http.post(ACCEPT, headers=c.public, json=expired).status_code == 400
    _, old = issue(c, data)
    _, body = issue(c, data)
    creds = dict(email=data["email"], password=body["password"])
    assert login(http, c.slug, creds).status_code == 401
    assert http.post(ACCEPT, headers=c.public, json=old).status_code == 400
    assert http.post(ACCEPT, headers=other.public, json=body).status_code == 400
    assert http.post(ACCEPT, headers=c.public, json=dict(body, role="owner")).status_code == 422
    assert http.post(RESET + "/confirm", headers=c.public, json=body).status_code == 400
    answers = parallel(*[lambda: http.post(ACCEPT, headers=c.public, json=body)] * 2)
    assert sorted(r.status_code for r in answers) == [204, 400]
    assert http.post(INVITE, headers=c.auth, json=invitation(c)).status_code == 409
    session = authenticated(http, c.slug, creds)

    def reset():
        assert http.post(RESET, headers=c.public, json={"email": data["email"]}).status_code == 202
        mail = http.app.state.mail.messages[-1]
        assert mail.purpose == "reset"
        return dict(token=mail.token.get_secret_value(), password=secrets.token_urlsafe(24))

    new = reset()
    assert http.post(RESET + "/confirm", headers=c.public, json=new).status_code == 204
    assert http.get(API + "/me", headers=session).status_code == 401
    creds["password"] = new["password"]
    sessions = [authenticated(http, c.slug, creds) for _ in range(2)]
    pending = reset()
    assert http.delete(path, headers=other.auth).status_code == 404
    for _ in range(2):
        assert http.delete(path, headers=c.auth).status_code == 204
    assert http.post(RESET + "/confirm", headers=c.public, json=pending).status_code == 400
    assert login(http, c.slug, creds).status_code == 401
    # Три приглашения и два сброса исчерпали общий лимит контакта.
    assert http.post(INVITE, headers=c.auth, json=data).status_code == 429
    with admin.begin() as db:
        db.execute(text("UPDATE delivery_bucket SET until=now() WHERE bucket LIKE 'contact:%'"))
    _, revoked = issue(c, data)
    assert http.delete(path, headers=c.auth).status_code == 204
    assert http.post(ACCEPT, headers=c.public, json=revoked).status_code == 400
    _, fresh = issue(c, data)
    assert http.post(ACCEPT, headers=c.public, json=fresh).status_code == 204
    for auth in sessions:
        assert http.get(API + "/me", headers=auth).status_code == 401


def test_manager_scope_and_replay(salon):
    c = salon
    http = c.http
    second = c.add("branches", BRANCH)["id"]
    c.patch("staff/" + c.staff, {"branch_ids": [c.branch, second]})
    service = c.add("services", SERVICE)["id"]
    offer = c.add("offerings", dict(c.triple, branch_id=second, service_id=service))["id"]
    replace(c, shift(c.branch, end="12:00"), shift(second, "12:00", "15:00"))
    add(c, exception("sick_leave", TUESDAY))
    c.patch("profile", {"manual_confirmation": True})
    a = book(c).json()
    b = book(c, start="12:00", branch_id=second, service_id=service).json()
    path, auth = enroll(c, "branch_manager")

    def get(resource, **params):
        return http.get(BUSINESS + resource, headers=auth, params=params)

    page = get("appointments", limit=1).json()
    [first] = page["items"]
    assert page["next_offset"] is None
    assert get("appointments/" + b["id"]).status_code == 404
    assert get("appointments", branch_id=second).json() == {"items": [], "next_offset": None}
    assert first["contact"].endswith("@example.org")
    assert first == dict(a, client_name=None, contact=first["contact"], contact_verified=True)
    assert get("staff").json()[0]["branch_ids"] == [c.branch]
    assert get("staff", service_id=service).json() == []
    assert get("services", branch_id=second).json() == []
    for resource, hidden in [("branches", second), ("services", service), ("offerings", offer)]:
        assert len(get(resource).json()) == 1
        assert get(resource + "/" + hidden).status_code == 404
    schedule = http.get(c.path + "schedule", headers=auth).json()
    assert len(schedule["shifts"]) == 1
    assert schedule["exceptions"][0]["kind"] == "day_off"
    own = http.get(c.path + "schedule", headers=c.auth).json()
    assert own["exceptions"][0]["kind"] == "sick_leave"
    assert http.put(c.path + "schedule", headers=auth, json={"shifts": []}).status_code == 403
    assert http.post(BUSINESS + "branches", headers=auth, json=BRANCH).status_code == 403
    assert http.put(path + "/branches", headers=auth, json={"branch_ids": [second]}).status_code == 403
    assert confirm(c, b, auth=auth).status_code == 404
    key = uuid4()
    confirmed = confirm(c, a, key=key, auth=auth)
    assert confirmed.status_code == 200
    assert confirm(c, a, key=key, auth=auth).json() == confirmed.json()
    assert http.put(path + "/branches", headers=c.auth, json={"branch_ids": [second]}).status_code == 200
    assert confirm(c, a, key=key, auth=auth).status_code == 404
    second_visit = dict(b, client_name=None, contact=first["contact"], contact_verified=True)
    assert get("appointments").json() == {"items": [second_visit], "next_offset": None}
    moved = change(c, b, "reschedule", "13:00", owner=True, who=auth).json()
    assert moved["status"] == "pending"
    assert change(c, moved, owner=True, who=auth).json()["status"] == "cancelled"
    assert http.delete(path, headers=c.auth).status_code == 204
    assert get("appointments").status_code == 401


def test_manager_branch_schedule(salon):
    c = salon
    http = c.http
    a, b = c.branch, c.add("branches", BRANCH)["id"]
    c.patch("staff/" + c.staff, {"branch_ids": [a, b]})
    replace(c, shift(a), shift(b, "12:00", "15:00"))
    hidden = add(c, timed("break", b, "14:00", "14:30"))
    absence = add(c, exception("vacation", TUESDAY))
    _, auth = enroll(c, "branch_manager")
    _, staff = enroll(c, "staff")
    other = Catalog(http).populate()
    full = c.path + "schedule"
    url = c.path + f"branches/{a}/schedule"
    empty = {"shifts": []}
    assert http.put(full, headers=auth, json=empty).status_code == 403
    assert http.put(url, headers=staff, json=empty).status_code == 403
    assert http.put(url, headers=c.public, json=empty).status_code == 401
    for target in (url.replace(a, b), url.replace(a, other.branch), url.replace(c.staff, other.staff)):
        assert http.put(target, headers=auth, json=empty).status_code == 404
    assert http.put(url, headers=auth, json={"shifts": [shift(b)]}).status_code == 422
    assert http.put(url, headers=auth, json=empty).json()["shifts"] == []
    data = {"shifts": [shift(a, end="12:00")]}
    for _ in range(2):
        result = http.put(url, headers=auth, json=data)
        assert result.status_code == 200
        assert result.json() == http.get(full, headers=auth).json()
        assert b not in result.text and hidden["id"] not in result.text
        assert result.json()["exceptions"] == [dict(absence, kind="day_off")]
        assert result.json()["shifts"][0]["local_end"] == "12:00:00"
    before = http.get(full, headers=c.auth).json()
    assert hidden in before["exceptions"]
    assert {s["branch_id"] for s in before["shifts"]} == {a, b}
    assert book(c).status_code == 201
    for body in (empty, {"shifts": [shift(a, end="13:00")]}):
        conflict = http.put(url, headers=auth, json=body)
        assert conflict.status_code == 409 and b not in conflict.text
    for rule in (timed("break", a, "09:00", "09:30"), timed("extra", a, "12:00", "13:00")):
        assert http.post(c.path + "exceptions", headers=auth, json=rule).status_code == 409
    assert http.get(full, headers=c.auth).json() == before


def test_concurrent_branch_schedules(salon):
    c = salon
    a, b = c.branch, c.add("branches", BRANCH)["id"]
    c.patch("staff/" + c.staff, {"branch_ids": [a, b]})
    _, auth = enroll(c, "branch_manager")

    def put(branch, headers, count=1):
        return c.http.put(c.path + f"branches/{branch}/schedule", headers=headers,
                          json={"shifts": [shift(branch, "16:00", "17:00")] * count})

    results = parallel(lambda: put(a, auth), lambda: put(b, c.auth))
    assert sorted(r.status_code for r in results) == [200, 409]
    current = c.http.get(c.path + "schedule", headers=c.auth).json()
    assert sum(s["local_start"] == "16:00:00" for s in current["shifts"]) == 1
    replace(c, shift(b))
    assert put(a, auth, 500).status_code == 422
    assert c.http.get(c.path + "schedule", headers=c.auth).json()["shifts"][0]["branch_id"] == b


def test_manager_local_exceptions(salon):
    c = salon
    http = c.http
    a, b = c.branch, c.add("branches", BRANCH)["id"]
    c.patch("staff/" + c.staff, {"branch_ids": [a, b]})
    member, auth = enroll(c, "branch_manager")
    url = c.path + "exceptions"
    other = Catalog(http).populate()
    other.path = BUSINESS + f"staff/{other.staff}/"
    foreign = add(other, exception("day_off", branch_id=other.branch))
    hidden = add(c, exception("day_off", branch_id=b))
    local = timed("break", a, "10:00", "11:00")
    headers = {**auth, "Idempotency-Key": str(uuid4())}
    created = http.post(url, headers=headers, json=local)
    assert created.status_code == 201
    assert http.post(url, headers=headers, json=local).json() == created.json()
    target = url + "/" + created.json()["id"]
    for kind in ("vacation", "sick_leave", "day_off"):
        body = exception(kind, TUESDAY)
        assert http.post(url, headers=auth, json=body).status_code == 403
        assert http.put(target, headers=auth, json=body).status_code == 403
        protected = add(c, body)
        for rule in (protected, hidden, foreign):
            path = url + "/" + rule["id"]
            assert http.put(path, headers=auth, json=local).status_code == 404
            assert http.delete(path, headers=auth).status_code == 404
    for branch in (b, other.branch):
        body = exception("day_off", branch_id=branch)
        assert http.put(target, headers=auth, json=body).status_code == 404
        assert http.post(url, headers=auth, json=body).status_code == 404
    assert http.put(member + "/branches", headers=c.auth, json={"branch_ids": [b]}).status_code == 200
    assert http.post(url, headers=headers, json=local).status_code == 404
    assert http.delete(target, headers=auth).status_code == 404
    allowed = url + "/" + hidden["id"]
    assert http.put(allowed, headers=auth, json=dict(local, branch_id=b)).status_code == 200
    assert http.delete(allowed, headers=auth).status_code == 204
    assert http.delete(allowed, headers=auth).status_code == 404


def test_staff_permissions(salon, admin, monkeypatch):
    c = salon
    http = c.http
    path, auth = enroll(c, "staff")
    other = c.add("staff", {"name": "Б", "branch_ids": [c.branch]})["id"]
    c.add("offerings", dict(c.triple, staff_id=other))
    schedule = BUSINESS + f"staff/{other}/schedule"
    assert http.put(schedule, headers=c.auth, json={"shifts": [shift(c.branch)]}).status_code == 200
    hidden = book(c, staff_id=other).json()
    a, b = book(c).json(), book(c, start="10:00").json()
    assert http.get(VISITS, headers=auth, params={"limit": 2}).json() == {
        "items": [dict(v, client_name=None) for v in (a, b)], "next_offset": None}
    assert http.get(VISITS, headers=auth, params={"staff_id": other}).json() == {
        "items": [], "next_offset": None}
    expected = sorted([a["id"], hidden["id"]]) + [b["id"]]
    for i, visit_id in enumerate(expected):
        page = http.get(VISITS, headers=c.auth, params={"limit": 1, "offset": i}).json()
        assert [v["id"] for v in page["items"]] == [visit_id]
        assert page["next_offset"] == (i + 1 if i < 2 else None)
    assert http.get(VISITS + "/" + a["id"], headers=auth).headers["etag"] == '"1"'
    assert http.get(VISITS + "/" + hidden["id"], headers=auth).status_code == 404
    assert http.get(VISITS, headers={**auth, **Catalog(http).public}).status_code == 401
    assert http.get(schedule, headers=auth).status_code == 404
    assert http.get(c.path + "schedule", headers=auth).status_code == 200
    for resource in ("profile", "members", "staff", "services", "offerings", "branches"):
        assert http.get(BUSINESS + resource, headers=auth).status_code == 403
    assert http.post(INVITE, headers=auth, json=invitation(c, "branch_manager")).status_code == 403
    assert http.delete(path, headers=auth).status_code == 403
    for op in ("confirm", "cancel", "reschedule"):
        assert change(c, a, op, owner=True, who=auth).status_code == 403
    assert change(c, hidden, "complete", owner=True, who=auth).status_code == 404
    assert change(c, a, "complete", owner=True, who=auth).status_code == 409
    set_time(c, admin, monkeypatch, parse(b["starts_at"]))
    assert change(c, a, "complete", owner=True, who=auth).json()["status"] == "completed"
    assert change(c, b, "no-show", owner=True, who=auth).json()["status"] == "no_show"


def test_staff_branch_scope_and_rls(salon):
    c = salon
    other = Catalog(c.http).populate()
    second = c.add("branches", BRANCH)["id"]
    path, auth = enroll(c, "staff")
    url = path + "/branches"
    assert c.http.put(url, headers=c.auth, json={"branch_ids": [second]}).status_code == 404
    c.patch("staff/" + c.staff, {"branch_ids": [c.branch, second]})
    assert c.http.put(url, headers=c.auth, json={"branch_ids": [second]}).status_code == 200
    assert c.http.get(c.path + "schedule", headers=auth).json()["shifts"] == []
    visit = book(c).json()
    assert c.http.get(VISITS, headers=auth).json() == {"items": [], "next_offset": None}
    assert change(c, visit, "no-show", owner=True, who=auth).status_code == 404
    assert c.http.put(url, headers=c.auth, json={"branch_ids": [other.branch]}).status_code == 404
    c.patch("staff/" + c.staff, {"branch_ids": [c.branch]})
    assert c.http.get(c.path + "schedule", headers=auth).status_code == 404
    assert c.http.get(API + "/me", headers=auth).json()["branch_ids"] == []
    engine = c.http.app.state.engine
    with engine.connect() as db:
        count = text("SELECT count(*) FROM member_branch")
        assert db.scalar(count) == 0
        for cid, expected in [(other.cid, 0), (c.cid, 1)]:
            db.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": cid})
            assert db.scalar(count) == expected
            db.commit()
            assert db.scalar(count) == 0
        db.execute(text("SELECT set_config('app.company_id', :id, true)"), {"id": c.cid})
        with pytest.raises(IntegrityError):
            db.execute(text("INSERT INTO member_branch VALUES (:cid, :member, :branch)"),
                       {"cid": c.cid, "member": path.split("/")[-1], "branch": other.branch})


def test_team_openapi():
    from app.main import create_app

    schema = create_app().openapi()
    for path, method in [(MEMBERS, "get"), (MEMBERS + "/{member_id}", "delete"),
                         (MEMBERS + "/{member_id}/branches", "put"), (INVITE, "post"),
                         (VISITS, "get"), (VISITS + "/{visit_id}", "get")]:
        operation = schema["paths"][path][method]
        assert operation["security"]
        assert {"401", "403", "404"} <= operation["responses"].keys()
    assert "204" in schema["paths"][ACCEPT]["post"]["responses"]
