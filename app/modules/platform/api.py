import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID, uuid4

import pyotp
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.security import HTTPBearer
from pydantic import Field, SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.domains import label_from_host
from app.modules.access.api import Principal, owner_only, private
from app.modules.access.schemas import Body, Credentials, SessionResult
from app.modules.access.security import Failure, clock, digest, dummy_hash, matches, throttle
from app.modules.companies.api import Error, Tenant
from app.modules.delivery import limits
from app.modules.platform.models import admin, audit, session
from app.modules.subscriptions import service
from app.modules.subscriptions.models import period, tariff


def platform_host(request: Request):
    hosts = request.headers.getlist("host")
    try:
        if len(hosts) != 1 or label_from_host(hosts[0], request.app.state.base_domain) != "platform":
            raise ValueError
    except ValueError:
        raise Failure(404, "not_found") from None
    if request.app.state.platform is None:
        raise Failure(503, "platform_unavailable")


errors = {i: {"model": Error} for i in (401, 403, 404, 409, 422, 429, 503)}
router = APIRouter(prefix="/api/v1/platform", tags=["platform"], responses=errors,
                   dependencies=[Depends(platform_host), Depends(private)])
business = APIRouter(prefix="/api/v1/business", tags=["subscription"], responses=errors,
                     dependencies=[Depends(private)])
bearer = HTTPBearer(scheme_name="PlatformBearer", auto_error=False)
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
Key = Annotated[UUID, Header(alias="Idempotency-Key")]


class Login(Credentials):
    code: SecretStr = Field(min_length=6, max_length=6)


class Company(Body):
    id: UUID
    slug: str
    state: str
    subscription: service.Status | None


class Event(Body):
    actor: UUID
    key: UUID
    occurred_at: datetime
    action: str
    company_id: UUID | None
    reason: str | None
    result: dict


@dataclass
class Context:
    db: Session
    actor: UUID
    token_hash: str


def record(ctx, action, key=None, fingerprint="", company_id=None, reason=None, result=None):
    ctx.db.execute(audit.insert().values(
        actor=ctx.actor, key=key or uuid4(), occurred_at=clock(ctx.db), action=action,
        company_id=company_id, reason=reason, fingerprint=fingerprint,
        result=result.model_dump(mode="json") if result else {},
    ))


@router.post("/sessions")
def login(request: Request, body: Login) -> SessionResult:
    throttle(request, "platform", body.email, platform=True)
    with Session(request.app.state.platform) as db, db.begin():
        row = db.execute(select(admin).where(admin.c.email == body.email,
                                             admin.c.active).with_for_update()).first()
        if not matches(row.password_hash if row else dummy_hash, body.password.get_secret_value()) or not row:
            raise Failure(401, "invalid_credentials")
        now = clock(db)
        step = int(now.timestamp()) // 30
        try:
            seed = request.app.state.cipher.decrypt(row.seed.encode()).decode()
        except InvalidToken:
            raise Failure(503, "platform_unavailable") from None
        code = body.code.get_secret_value()
        if step <= row.last_step or not code.isascii() or not pyotp.TOTP(seed).verify(code, for_time=now):
            raise Failure(401, "invalid_credentials")
        db.execute(admin.update().where(admin.c.id == row.id).values(last_step=step))
        token = secrets.token_urlsafe(32)
        expires = now + timedelta(hours=1)
        db.execute(session.insert().values(actor=row.id, digest=digest(token), expires_at=expires))
        record(Context(db, row.id, digest(token)), "login")
        return SessionResult(access_token=token, expires_at=expires)


def authenticated(request: Request, credentials=Depends(bearer)):
    if not credentials:
        raise Failure(401, "invalid_session")
    key = digest(credentials.credentials)
    with Session(request.app.state.platform) as db, db.begin():
        # Команды сериализуются по администратору, затем по сессии.
        shared = request.method == "GET"
        actor = db.scalar(select(admin.c.id).where(
            admin.c.active, admin.c.id == select(session.c.actor).where(
                session.c.digest == key).scalar_subquery(),
        ).with_for_update(read=shared))
        if not actor:
            raise Failure(401, "invalid_session")
        row = db.execute(select(session).where(
            session.c.digest == key, session.c.actor == actor, session.c.revoked_at.is_(None),
        ).with_for_update(read=shared)).first()
        if not row or row.expires_at <= clock(db):
            raise Failure(401, "invalid_session")
        yield Context(db, row.actor, key)


Auth = Annotated[Context, Depends(authenticated, scope="function")]


@router.delete("/sessions/current", status_code=204)
def logout(ctx: Auth) -> None:
    ctx.db.execute(session.update().where(session.c.digest == ctx.token_hash)
                   .values(revoked_at=clock(ctx.db)))
    record(ctx, "logout")


@router.get("/companies")
def companies(ctx: Auth, limit: Limit = 50, offset: Offset = 0) -> list[Company]:
    rows = ctx.db.execute(text("""
        SELECT c.id, c.slug, c.state, t.company_id FROM company c
        LEFT JOIN trial t ON t.company_id=c.id ORDER BY c.slug LIMIT :limit OFFSET :offset
    """), {"limit": limit, "offset": offset})
    now = clock(ctx.db)
    return [Company(id=r.id, slug=r.slug, state=r.state,
                    subscription=service.status(Tenant(r.id, ctx.db), now) if r.company_id else None)
            for r in rows]


@router.get("/plans")
def plans(ctx: Auth, limit: Limit = 50, offset: Offset = 0) -> list[service.PlanView]:
    return ctx.db.execute(select(tariff).order_by(tariff.c.code, tariff.c.version.desc())
                          .limit(limit).offset(offset)).mappings().all()


def command(ctx, key, body, company_id=None):
    # Строка администратора уже заблокирована, включая повторы с другой сессией.
    action = "subscription" if company_id else "plan"
    fingerprint = digest(f"{action}:{company_id}:{body.model_dump_json()}")
    existing = ctx.db.execute(select(audit).where(audit.c.actor == ctx.actor,
                                                  audit.c.key == key)).first()
    if existing:
        if existing.fingerprint != fingerprint:
            raise Failure(409, "idempotency_mismatch")
        return existing.result
    if company_id:
        result = service.assign(Tenant(company_id, ctx.db), body)
    else:
        result = service.publish(ctx.db, body)
    record(ctx, action, key, fingerprint, company_id, body.reason if company_id else None, result)
    return result


@router.post("/plans", status_code=201)
def publish(ctx: Auth, key: Key, body: service.PlanInput) -> service.PlanView:
    return command(ctx, key, body)


@router.post("/companies/{company_id}/subscriptions", status_code=201)
def assign(ctx: Auth, company_id: UUID, key: Key, body: service.Assignment) -> service.Period:
    return command(ctx, key, body, company_id)


@router.get("/companies/{company_id}/subscriptions")
def history(ctx: Auth, company_id: UUID, limit: Limit = 50, offset: Offset = 0) -> list[service.Period]:
    trial = ctx.db.execute(text("""
        SELECT company_id, starts_at, ends_at, plan AS code, NULL AS version
        FROM trial WHERE company_id=:cid
    """), {"cid": company_id}).mappings().first()
    if not trial:
        raise Failure(404, "subscription_not_found")
    rows = ctx.db.execute(select(period).where(period.c.company_id == company_id)
                          .order_by(period.c.starts_at).offset(max(0, offset - 1))
                          .limit(limit if offset else limit - 1)).mappings().all()
    return ([] if offset else [trial]) + list(rows)


@router.get("/audit")
def events(ctx: Auth, limit: Limit = 50, offset: Offset = 0,
           company_id: UUID | None = None) -> list[Event]:
    query = select(*(audit.c[name] for name in Event.model_fields))
    if company_id:
        query = query.where(audit.c.company_id == company_id)
    return ctx.db.execute(query.order_by(audit.c.occurred_at.desc(), audit.c.key, audit.c.actor)
                          .limit(limit).offset(offset)).mappings().all()


@business.get("/subscription")
def subscription(owner: Principal = Depends(owner_only)) -> service.Usage:
    return service.usage(owner.tenant)


@router.get("/delivery-limits")
def delivery_limits(ctx: Auth) -> limits.Policy:
    """Общие лимиты платформы. Требуется действующая сессия администратора с TOTP."""
    return limits.policy(ctx.db)


@router.put("/delivery-limits")
def update_limits(ctx: Auth, key: Key, body: limits.Policy) -> limits.Policy:
    """Заменить лимиты без сброса расхода. Повтор ключа с другим телом возвращает 409."""
    fingerprint = digest("delivery:" + body.model_dump_json())
    previous = ctx.db.execute(select(audit).where(audit.c.actor == ctx.actor, audit.c.key == key)).first()
    if previous:
        if previous.fingerprint != fingerprint:
            raise Failure(409, "idempotency_mismatch")
        return limits.Policy.model_validate(previous.result)
    result = limits.policy(ctx.db, body)
    record(ctx, "delivery_limits", key, fingerprint, result=result)
    return result
