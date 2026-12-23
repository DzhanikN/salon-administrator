import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.owner_support import API, admin, client, create, headers

pytestmark = pytest.mark.skipif(os.getenv("RUN_POSTGRES_TESTS") != "1", reason="requires PostgreSQL")
ISSUE = API + "/auth/challenges"
CHECK = API + "/auth/verifications"


def issue(http, slug, **contact):
    contact = contact or {"email": f"{uuid4().hex}@example.org"}
    response = http.post(ISSUE, headers=headers(slug), json=dict(purpose="booking", **contact))
    assert response.status_code == 202
    channel = "sms" if "phone" in contact else "email"
    message = http.app.state.guest_channels[channel].messages[-1]
    code = message.code.get_secret_value()
    assert set(response.json()) == {"challenge_id"}
    assert response.json()["challenge_id"] == str(message.challenge_id)
    return dict(response.json(), purpose="booking", code=code)


def verify(http, slug, answer):
    return http.post(CHECK, headers=headers(slug), json=answer)


def guest(http, slug):
    return headers(slug, verify(http, slug, issue(http, slug)).json()["access_token"])


def parallel(*calls):
    barrier = Barrier(len(calls))

    def run(call):
        barrier.wait(timeout=10)
        return call()

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(run, calls))


def test_once_and_isolation(client, admin, caplog):
    a, b = create(client)[0], create(client)[0]
    email = f"{uuid4().hex}@example.org"
    old = issue(client, a, email=email)
    answer = issue(client, a, email=email.upper())
    assert verify(client, a, old).status_code == 400
    assert verify(client, b, answer).status_code == 400
    assert verify(client, a, dict(answer, purpose="register")).status_code == 422
    results = parallel(*[lambda: verify(client, a, answer)] * 2)
    assert sorted(r.status_code for r in results) == [200, 400]
    assert verify(client, a, answer).status_code == 400
    assert verify(client, a, issue(client, a, email=email)).status_code == 200
    assert verify(client, b, issue(client, b, email=email)).status_code == 200
    assert answer["code"] not in caplog.text
    with admin.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM client WHERE contact=:c"), {"c": email}) == 2
    with client.app.state.engine.connect() as db:
        for table in ("client", "guest_challenge", "guest_session"):
            assert not db.scalar(text(f"SELECT count(*) FROM {table}"))


def test_sms_limits_and_expiry(client, admin):
    slug = create(client)[0]
    contact = {"phone": "+999" + str(secrets.randbelow(10**9)).zfill(9)}
    answer = issue(client, slug, **contact)
    wrong = dict(answer, code=answer["code"].translate(str.maketrans("0123456789", "1234567890")))
    for status in (400, 400, 400, 400, 429):
        assert verify(client, slug, wrong).status_code == status
    assert verify(client, slug, answer).status_code == 429
    answer = issue(client, slug, **contact)
    with admin.begin() as db:
        db.execute(text("UPDATE guest_challenge SET expires_at=now() WHERE id=:id"),
                   {"id": answer["challenge_id"]})
    assert verify(client, slug, answer).status_code == 400
    for _ in range(3):
        assert verify(client, slug, issue(client, slug, **contact)).status_code == 200
    assert client.post(ISSUE, headers=headers(slug),
                       json=dict(contact, purpose="booking")).status_code == 429
