import hmac
import secrets
from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import Field, SecretStr, model_validator
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.modules.access.api import host, private, tenant_db
from app.modules.access.schemas import Body, SessionResult
from app.modules.access.security import Failure, clock, digest, failure_response, throttle
from app.modules.clients.models import Challenge, Client, Guest
from app.modules.clients.schemas import ContactFields
from app.modules.companies.api import Error, Tenant
from app.modules.delivery.guest import Verification
from app.modules.delivery.limits import allow_verification, authorize
from app.modules.delivery.queue import enqueue

router = APIRouter(
    prefix="/api/v1/auth", tags=["guest"], dependencies=[Depends(private)],
    responses={code: {"model": Error} for code in (400, 404, 422, 429, 503)},
)


class Destination(ContactFields):
    @model_validator(mode="after")
    def one_channel(self):
        if bool(self.phone) == bool(self.email):
            raise ValueError("Choose one channel")
        return self

    @property
    def contact(self) -> str:
        return self.phone or self.email.casefold()


class Contact(Destination):
    purpose: Literal["booking"]


class Ticket(Body):
    challenge_id: UUID


class Code(Ticket):
    code: SecretStr = Field(min_length=6, max_length=6)


class Answer(Code):
    purpose: Literal["booking"]


def issuance(request: Request, body: Contact):
    throttle(request, "guest-send", f"{host(request)}:{body.contact}")
    return body


def verification(request: Request, body: Answer):
    throttle(request, "guest-verify")
    return body


def proof(key: bytes, challenge: Challenge, code: str) -> str:
    data = f"{challenge.company_id}:{challenge.id}:{challenge.purpose}:{challenge.contact}:{code}"
    return hmac.digest(key, data.encode(), "sha256").hex()


@router.post("/challenges", status_code=202)
def issue(request: Request, tasks: BackgroundTasks, body: Contact = Depends(issuance),
          tenant: Tenant = tenant_db) -> Ticket:
    return send_code(request, tasks, tenant, body.contact, body.purpose)


def send_code(request: Request, tasks: BackgroundTasks, tenant: Tenant,
              contact: str, purpose: str) -> Ticket:
    state = request.app.state
    source = purpose if purpose.startswith("link:") else None
    reserved = authorize(request, tenant.session, contact, bot_source=source)
    code = f"{secrets.randbelow(10**6):06d}"
    challenge = Challenge(company_id=tenant.company_id, id=uuid4(), purpose=purpose,
                          contact=contact)
    values = dict(id=challenge.id, attempts=0, proof=proof(state.guest_key, challenge, code),
                  expires_at=clock(tenant.session) + timedelta(minutes=5))
    tenant.session.execute(insert(Challenge).values(
        company_id=tenant.company_id, contact=contact, purpose=purpose, **values
    ).on_conflict_do_update(index_elements=["company_id", "contact", "purpose"], set_=values))
    enqueue(request, tasks, tenant.session, tenant.company_id,
            Verification(challenge.id, SecretStr(contact), SecretStr(code)), values["expires_at"], reserved)
    return Ticket(challenge_id=challenge.id)


@router.post("/verifications", response_model=SessionResult)
def verify(request: Request, body: Answer = Depends(verification),
           tenant: Tenant = tenant_db) -> SessionResult | JSONResponse:
    result = consume_code(request.app.state.guest_key, tenant, body, body.purpose)
    if isinstance(result, Failure):
        return failure_response(request, result)
    client_id = verified_client(tenant, result)
    token = secrets.token_urlsafe(32)
    expires = clock(tenant.session) + timedelta(minutes=30)
    tenant.session.add(Guest(company_id=tenant.company_id, client_id=client_id, digest=digest(token),
                             expires_at=expires, revoked=False))
    return SessionResult(access_token=token, expires_at=expires)


def consume_code(key: bytes, tenant: Tenant, body: Code, purpose: str,
                 contact: str | None = None) -> str | Failure:
    db = tenant.session
    cid = tenant.company_id
    challenge = db.scalar(select(Challenge).where(
        Challenge.company_id == cid, Challenge.id == body.challenge_id,
        Challenge.purpose == purpose,
    ).with_for_update())
    now = clock(db)
    if (not challenge or now >= challenge.expires_at or not challenge.proof
            or (contact is not None and challenge.contact != contact)):
        raise Failure(400, "invalid_code")
    if challenge.attempts >= 5:
        raise Failure(429, "too_many_attempts")
    if not key:
        raise Failure(503, "delivery_unavailable")
    if not allow_verification(db, key, challenge.contact):
        return Failure(429, "too_many_attempts")
    expected = proof(key, challenge, body.code.get_secret_value())
    if not hmac.compare_digest(challenge.proof, expected):
        # Обычный ответ сохраняет счётчик при выходе из транзакции.
        challenge.attempts += 1
        return Failure(429, "too_many_attempts") if challenge.attempts == 5 else Failure(400, "invalid_code")
    challenge.proof = ""
    return challenge.contact


def verified_client(tenant: Tenant, contact: str) -> UUID:
    now = clock(tenant.session)
    return tenant.session.scalar(insert(Client).values(
        company_id=tenant.company_id, id=uuid4(), contact=contact, verified_at=now
    ).on_conflict_do_update(index_elements=["company_id", "contact"],
                            set_={"verified_at": now}).returning(Client.id))


def authenticate(tenant: Tenant, token: str) -> Guest:
    guest = tenant.session.scalar(select(Guest).from_statement(
        text("SELECT * FROM public.lock_guest(:key) WHERE company_id=:cid")
    ), {"key": digest(token), "cid": tenant.company_id})
    if not guest or clock(tenant.session) >= guest.expires_at:
        raise Failure(401, "invalid_session")
    return guest
