import json
import secrets
from datetime import timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.domains import label_from_host, normalize_slug
from app.modules.access.models import Member, Registration
from app.modules.access.schemas import Address, Register, RegistrationResult
from app.modules.access.security import Failure, clock, digest, hasher, matches, throttle
from app.modules.audit.models import OwnerEvent
from app.modules.companies.api import CompanyNotFound, Error, bind_company
from app.modules.companies.registration import SlugTaken, available, create_company
from app.modules.delivery.email import Email
from app.modules.delivery.limits import authorize
from app.modules.delivery.queue import enqueue
from app.modules.subscriptions.models import Plan, Trial, start_trial


def registration_host(request: Request) -> str:
    hosts = request.headers.getlist("host")
    base = request.app.state.base_domain
    try:
        if len(hosts) == 1 and label_from_host(hosts[0], base) == "register":
            return f"register.{base}"
    except ValueError:
        pass
    raise CompanyNotFound


router = APIRouter(
    prefix="/api/v1", tags=["registration"], dependencies=[Depends(registration_host)],
    responses={code: {"model": Error} for code in (400, 404, 409, 422, 429, 503)},
)


@router.get("/registration/subdomains/{slug}")
def check_slug(request: Request, slug: str) -> dict[str, bool]:
    try:
        slug = normalize_slug(slug)
    except ValueError:
        return {"available": False}
    with Session(request.app.state.engine) as db:
        return {"available": available(db, slug)}


@router.post("/registration/challenges", status_code=202)
def challenge(request: Request, tasks: BackgroundTasks, body: Address,
              host: str = Depends(registration_host)) -> dict:
    throttle(request, "registration", body.email)
    token = secrets.token_urlsafe(32)
    with Session(request.app.state.engine) as db, db.begin():
        authorize(request, db, body.email, registration=True)
        db.execute(text("SELECT set_config('app.registration_email', :hash, true)"),
                   {"hash": digest(body.email)})
        expires = clock(db) + timedelta(minutes=30)
        statement = insert(Registration).values(
            email=body.email, digest=digest(token), expires_at=expires
        )
        db.execute(statement.on_conflict_do_update(
            index_elements=[Registration.email], index_where=Registration.used_at.is_(None),
            set_={"digest": statement.excluded.digest, "expires_at": statement.excluded.expires_at},
        ))
        enqueue(request, tasks, db, None, Email(body.email, "register", host, SecretStr(token)), expires)
    return {"status": "accepted"}


def result(slug: str, trial: Trial) -> RegistrationResult:
    return RegistrationResult(company_id=trial.company_id, slug=slug,
                              trial_start=trial.starts_at, trial_end=trial.ends_at)


@router.post("/companies", status_code=201)
def register(request: Request, body: Register, idempotency_key: UUID = Header()) -> RegistrationResult:
    throttle(request, "confirm")
    token_hash = digest(body.token.get_secret_value())
    key_hash = digest(str(idempotency_key))
    fingerprint = digest(json.dumps(body.model_dump(exclude={"token", "password"}), sort_keys=True))
    password = body.password.get_secret_value()
    with Session(request.app.state.engine) as db, db.begin():
        db.execute(text("SET LOCAL app.delivery_registration = 'on'"))
        db.execute(text("SELECT set_config('app.registration_digest', :hash, true)"),
                   {"hash": token_hash})
        attempt = db.get(Registration, token_hash, with_for_update=True)
        now = clock(db)
        if not attempt:
            raise Failure(400, "invalid_token")
        if attempt.used_at is not None:
            if attempt.key_hash != key_hash or now >= attempt.used_at + timedelta(hours=24):
                raise Failure(400, "invalid_token")
            bind_company(db, attempt.company_id)
            owner = db.scalar(select(Member).where(
                Member.company_id == attempt.company_id, Member.email == attempt.email,
                Member.active, Member.role == "owner",
            ))
            if not owner or attempt.fingerprint != fingerprint or not matches(owner.password_hash, password):
                raise Failure(409, "idempotency_mismatch")
            return result(body.slug, db.get(Trial, attempt.company_id))

        if now >= attempt.expires_at:
            raise Failure(400, "invalid_token")
        plan = db.get(Plan, body.plan)
        if not plan:
            raise Failure(422, "unknown_plan")
        password_hash = hasher.hash(password)
        try:
            company_id = create_company(db, body.slug, body.name, body.timezone)
        except SlugTaken:
            raise Failure(409, "slug_taken") from None
        now = clock(db)
        if now >= attempt.expires_at:
            raise Failure(400, "invalid_token")
        member_id = uuid4()
        db.add(Member(company_id=company_id, id=member_id, email=attempt.email,
                      verified_at=now, password_hash=password_hash))
        db.flush()
        trial = start_trial(db, company_id, plan, now)
        db.add(OwnerEvent(company_id=company_id, member_id=member_id, action="registered"))
        # Завершаем запись данных компании до возврата в область одной заявки.
        db.flush()
        db.execute(text("SET LOCAL app.company_id = ''"))
        attempt.used_at = now
        attempt.company_id = company_id
        attempt.key_hash = key_hash
        attempt.fingerprint = fingerprint
        return result(body.slug, trial)
