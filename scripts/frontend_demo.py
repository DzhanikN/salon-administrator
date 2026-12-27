"""Два синтетических салона на отдельной локальной PostgreSQL после alembic upgrade head."""

import secrets
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.modules.delivery.email import TestMailbox


@dataclass(frozen=True)
class Salon:
    slug: str
    name: str
    zone: str
    primary: str
    secondary: str
    branch: str
    master: str
    service: str
    minutes: int
    price: int
    start: str
    end: str
    manual: bool


SALONS = (
    Salon("mint", "Мята", "Europe/Moscow", "#116B58", "#DDF5EA",
          "Сад", "Мира", "Стрижка", 45, 125000, "09:00", "15:00", False),
    Salon("iris", "Ирис", "Asia/Yekaterinburg", "#592780", "#F1E5FF",
          "Парк", "Яна", "Укладка", 60, 210000, "12:00", "19:00", True),
)


@dataclass(repr=False)
class Team:
    monday: date
    owner: dict
    manager: dict
    staff: dict


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def check_settings(config: Settings):
    require(config.app_env == "test" and config.postgres_db == "salon_demo_test"
            and config.postgres_host == "127.0.0.1" and config.postgres_user == "salon_app"
            and config.base_domain == "salon.test",
            "Нужны APP_ENV=test, salon_app, 127.0.0.1, salon_demo_test и BASE_DOMAIN=salon.test")


def command(etag=None):
    headers = {"Idempotency-Key": str(uuid4())}
    if etag:
        headers["If-Match"] = etag
    return headers


class API:
    def __init__(self, http, slug):
        self.http = http
        self.origin = f"http://{slug}.salon.test:8000"

    def call(self, method, path, status=200, *, headers=None, error=None, **kwargs):
        response = self.http.request(method, self.origin + "/api/v1" + path,
                                     headers=headers, **kwargs)
        # Не включаем в диагностику тела запросов и ответов, cookie и заголовки.
        require(response.status_code == status,
                f"{method} {path}: HTTP {response.status_code}, ожидался {status}")
        if error:
            require(response.json()["code"] == error, f"{method} {path}: ожидался {error}")
        return response

    def login(self, email, password, role):
        result = self.call("POST", "/auth/sessions", json=dict(email=email, password=password))
        headers = {"Authorization": "Bearer " + result.json()["access_token"]}
        require(self.call("GET", "/me", headers=headers).json()["role"] == role, "Ошибка роли")
        return headers

    def otp(self, path, body, headers=None):
        ticket = self.call("POST", path, 202, headers=headers, json=body).json()
        message = self.http.app.state.guest_channels["email"].messages[-1]
        require(ticket == {"challenge_id": str(message.challenge_id)}, "Ошибка тестовой доставки")
        return dict(ticket, code=message.code.get_secret_value())


def prepare(api, salon):
    today = datetime.now(ZoneInfo(salon.zone)).date()
    date = today + timedelta(days=7 - today.weekday())
    register = API(api.http, "register")
    mail = api.http.app.state.mail
    email = f"owner-{salon.slug}@example.org"
    password = secrets.token_urlsafe(24)
    register.call("POST", "/registration/challenges", 202, json={"email": email})
    register.call("POST", "/companies", 201, headers=command(), json=dict(
        token=mail.messages[-1].token.get_secret_value(), password=password,
        slug=salon.slug, name=salon.name, timezone=salon.zone))
    owner = api.login(email, password, "owner")
    logo = f"https://assets.example.org/{salon.slug}.svg"
    api.call("PATCH", "/business/profile", headers=owner, json=dict(
        logo_url=logo, primary_color=salon.primary, secondary_color=salon.secondary,
        manual_confirmation=salon.manual))

    def add(resource, **fields):
        return api.call("POST", "/business/" + resource, 201, headers=owner, json=fields).json()["id"]

    branch = add("branches", name=salon.branch, address=f"Демо, {salon.branch}, 1")
    other = add("branches", name=salon.branch + " 2", address=f"Демо, {salon.branch}, 2")
    master = add("staff", name=salon.master, branch_ids=[branch, other])
    service = add("services", name=salon.service, duration_minutes=salon.minutes,
                  base_price_kopecks=salon.price + 25000)
    add("offerings", branch_id=branch, staff_id=master, service_id=service,
        price_override_kopecks=salon.price)
    add("offerings", branch_id=other, staff_id=master, service_id=service)
    shifts = [dict(branch_id=branch if day <= 5 else other, weekday=day,
                   valid_from=date.isoformat(), valid_until=(date + timedelta(days=35)).isoformat(),
                   local_start=salon.start, local_end=salon.end) for day in range(1, 8)]
    api.call("PUT", f"/business/staff/{master}/schedule", headers=owner, json=dict(shifts=shifts))

    def invite(role, **scope):
        address = f"{role.replace('_', '-')}-{salon.slug}@example.org"
        api.call("POST", "/business/invitations", 201, headers=owner,
                 json=dict(email=address, role=role, branch_ids=[branch], **scope))
        secret = secrets.token_urlsafe(24)
        api.call("POST", "/auth/invitations/accept", 204,
                 json=dict(token=mail.messages[-1].token.get_secret_value(), password=secret))
        return api.login(address, secret, role)

    manager = invite("branch_manager")
    staff = invite("staff", staff_id=master)
    api.call("GET", "/business/profile", 403, headers=manager)
    api.call("GET", f"/business/branches/{other}", 404, headers=manager)
    api.call("GET", f"/business/staff/{master}/schedule", headers=staff)
    api.call("GET", "/business/branches", 403, headers=staff)
    return Team(date, owner, manager, staff)


def storefront(api, salon, date):
    profile = api.call("GET", "/public/profile").json()
    require(profile == dict(name=salon.name, timezone=salon.zone, primary_color=salon.primary,
                            secondary_color=salon.secondary, public_phone=None, public_email=None,
                            logo_url=f"https://assets.example.org/{salon.slug}.svg"), "Ошибка профиля")
    branches = api.call("GET", "/public/branches").json()
    branch = next(b for b in branches if b["name"] == salon.branch)
    ids = dict(branch_id=branch["id"])
    service, = api.call("GET", "/public/services", params=ids).json()
    ids["service_id"] = service["id"]
    master, = api.call("GET", "/public/staff", params=ids).json()
    ids["staff_id"] = master["id"]
    offer, = api.call("GET", "/public/offerings", params=ids).json()
    require(len(branches) == 2 and service["name"] == salon.service and master["name"] == salon.master
            and offer["price_kopecks"] == salon.price and offer["duration_minutes"] == salon.minutes,
            "Ошибка каталога")
    start = datetime.combine(date, time.min, ZoneInfo(branch["timezone"]))
    query = dict(ids, starts_at=start.isoformat(), ends_at=(start + timedelta(days=1)).isoformat())
    slots = api.call("GET", "/public/slots", params=query).json()
    require(len(slots) >= 2 and slots[0]["timezone"] == salon.zone, "Ошибка расписания")
    return ids, query, slots


def walkthrough(api, foreign, salon, team):
    ids, query, slots = storefront(api, salon, team.monday)
    foreign.call("GET", "/me", 401, headers=team.owner)
    foreign.call("GET", "/public/slots", 404, params=query)
    contact = {"email": f"client-{salon.slug}@example.org"}
    answer = api.otp("/auth/challenges", dict(contact, purpose="booking"))
    session = api.call("POST", "/auth/verifications", json=dict(answer, purpose="booking")).json()
    guest = {"Authorization": "Bearer " + session["access_token"]}
    body = dict(ids, starts_at=slots[0]["starts_at"], client_name="Демо")
    headers = guest | command()
    created = api.call("POST", "/appointments", 201, headers=headers, json=body)
    visit = created.json()
    require(visit["price_kopecks"] == salon.price and visit["version"] == 1
            and visit["status"] == ("pending" if salon.manual else "confirmed"), "Ошибка записи")
    replay = api.call("POST", "/appointments", 201, headers=headers, json=body)
    require(replay.json() == visit, "Ошибка повтора")
    api.call("POST", "/appointments", 409, headers=guest | command(), json=body, error="slot_taken")
    path = "/appointments/" + visit["id"]
    business = "/business" + path
    card = api.call("GET", business, headers=team.manager)
    limited = api.call("GET", business, headers=team.staff).json()
    require(card.json()["contact_verified"] and "contact" not in limited
            and "contact_verified" not in limited and limited["client_name"] == "Демо", "Ошибка прав")
    api.call("POST", business + "/cancel", 403, headers=team.staff | command(card.headers["etag"]))
    if salon.manual:
        confirmed = api.call("POST", business + "/confirm",
                             headers=team.manager | command(card.headers["etag"]))
        require(confirmed.json()["status"] == "confirmed", "Ошибка подтверждения")

    origin = {"Origin": api.origin}
    login = api.call("POST", "/client/sessions", headers=origin,
                     json=api.otp("/client/challenges", contact, origin))
    account = origin | {"X-CSRF-Token": login.json()["csrf_token"]}
    foreign.call("GET", "/client/me", 401, headers={"Cookie": login.headers["set-cookie"].split(";")[0]})
    client = "/client" + path
    api.call("GET", client, 404)
    api.call("POST", client + "/claim/challenges", 403, headers=origin, error="csrf_failed")
    proof = api.otp(client + "/claim/challenges", None, account)
    api.call("POST", client + "/claim", 204, headers=account, json=proof)
    api.call("GET", path, 404, headers=guest)
    page = api.call("GET", "/client/appointments", params={"period": "future"}).json()
    require([item["id"] for item in page["items"]] == [visit["id"]], "Ошибка привязки")
    old = api.call("GET", client).headers["etag"]
    free = api.call("GET", "/public/slots", params=query).json()
    moved = api.call("POST", client + "/reschedule", headers=account | command(old),
                     json={"starts_at": free[0]["starts_at"]})
    require(moved.json()["id"] == visit["id"] and moved.json()["status"] == visit["status"]
            and moved.json()["starts_at"] != visit["starts_at"], "Ошибка переноса")
    api.call("POST", client + "/cancel", 412, headers=account | command(old), error="version_mismatch")
    cancelled = api.call("POST", client + "/cancel", headers=account | command(moved.headers["etag"]))
    require(cancelled.json()["status"] == "cancelled"
            and api.call("GET", "/public/slots", params=query).json() == slots, "Ошибка отмены")
    print(f"{api.origin} | {team.monday} | {len(slots)} slots | price_kopecks={salon.price} | "
          f"{visit['status']} -> {'confirmed -> ' if salon.manual else ''}"
          f"{moved.json()['status']} -> cancelled v{cancelled.json()['version']}")
    return business


def main():
    config = Settings()
    check_settings(config)
    with TestClient(create_app(config, mail=TestMailbox())) as http:
        register = API(http, "register")
        for salon in SALONS:
            available = register.call("GET", "/registration/subdomains/" + salon.slug).json()
            require(available["available"], "Поддомен занят. Используйте чистую salon_demo_test.")
        a, b = [API(http, salon.slug) for salon in SALONS]
        # Оба хоста должны существовать до проверки чужих идентификаторов.
        mint, iris = SALONS
        first = prepare(a, mint)
        second = prepare(b, iris)
        first_visit = walkthrough(a, b, mint, first)
        second_visit = walkthrough(b, a, iris, second)
        a.call("GET", second_visit, 404, headers=first.owner)
        b.call("GET", first_visit, 404, headers=second.owner)
        print("OK: replay, conflict 409, stale ETag 412, CSRF/roles 403, isolation 401/404")


if __name__ == "__main__":
    main()
