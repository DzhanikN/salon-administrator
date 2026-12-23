import hmac
import secrets
from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import EmailStr, Field, SecretStr, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.modules.access.api import host, private, tenant_db
from app.modules.access.schemas import Body, SessionResult
from app.modules.access.security import Failure, clock, digest, failure_response, throttle
from app.modules.clients.models import Challenge, Client, Guest
from app.modules.companies.api import Error, Tenant
from app.modules.delivery.guest import Verification

router = APIRouter(
    prefix="/api/v1/auth", tags=["guest"], dependencies=[Depends(private)],
    responses={code: {"model": Error} for code in (400, 404, 422, 429, 503)},
)


class Contact(Body):
    purpose: Literal["booking"]
    phone: str | None = Field(default=None, pattern=r"^\+[1-9][0-9]{7,14}$")
    email: EmailStr | None = None

    @model_validator(mode="after")
    def one_channel(self):
        if bool(self.phone) == bool(self.email):
            raise ValueError("Choose one channel")
        return self

    @property
    def contact(self) -> str:
        return self.phone or self.email.casefold()


class Ticket(Body):
    challenge_id: UUID


class Answer(Ticket):
    purpose: Literal["booking"]
    code: SecretStr = Field(min_length=6, max_length=6)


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
    state = request.app.state
    if not state.guest_channels:
        raise Failure(503, "delivery_unavailable")
    code = f"{secrets.randbelow(10**6):06d}"
    challenge = Challenge(company_id=tenant.company_id, id=uuid4(), purpose=body.purpose,
                          contact=body.contact)
    values = dict(id=challenge.id, attempts=0, proof=proof(state.guest_key, challenge, code),
                  expires_at=clock(tenant.session) + timedelta(minutes=5))
    tenant.session.execute(insert(Challenge).values(
        company_id=tenant.company_id, contact=body.contact, purpose=body.purpose, **values
    ).on_conflict_do_update(index_elements=["company_id", "contact", "purpose"], set_=values))
    channel = state.guest_channels["sms" if body.phone else "email"]
    tasks.add_task(channel.send, Verification(challenge.id, SecretStr(body.contact), SecretStr(code)))
    return Ticket(challenge_id=challenge.id)


@router.post("/verifications", response_model=SessionResult)
def verify(request: Request, body: Answer = Depends(verification),
                 tenant: Tenant = tenant_db) -> SessionResult | JSONResponse:
    db = tenant.session
    cid = tenant.company_id
    challenge = db.scalar(select(Challenge).where(
        Challenge.company_id == cid, Challenge.id == body.challenge_id,
        Challenge.purpose == body.purpose,
    ).with_for_update())
    now = clock(db)
    if not challenge or now >= challenge.expires_at or not challenge.proof:
        raise Failure(400, "invalid_code")
    if challenge.attempts >= 5:
        raise Failure(429, "too_many_attempts")
    expected = proof(request.app.state.guest_key, challenge, body.code.get_secret_value())
    if not hmac.compare_digest(challenge.proof, expected):
        # Обычный ответ сохраняет счётчик при выходе из транзакции.
        challenge.attempts += 1
        error = Failure(429, "too_many_attempts") if challenge.attempts == 5 else Failure(400, "invalid_code")
        return failure_response(request, error)
    challenge.proof = ""
    client_id = db.scalar(insert(Client).values(
        company_id=cid, id=uuid4(), contact=challenge.contact, verified_at=now
    ).on_conflict_do_update(index_elements=["company_id", "contact"],
                            set_={"verified_at": now}).returning(Client.id))
    token = secrets.token_urlsafe(32)
    expires = now + timedelta(minutes=30)
    db.add(Guest(company_id=cid, client_id=client_id, digest=digest(token),
                 expires_at=expires, revoked=False))
    return SessionResult(access_token=token, expires_at=expires)


def authenticate(tenant: Tenant, token: str) -> Guest:
    guest = tenant.session.scalar(select(Guest).where(
        Guest.company_id == tenant.company_id, Guest.digest == digest(token), ~Guest.revoked
    ).with_for_update(read=True))
    if not guest or clock(tenant.session) >= guest.expires_at:
        raise Failure(401, "invalid_session")
    return guest
