import secrets
from datetime import timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import SecretStr
from sqlalchemy import select, update

from app.core.domains import slug_from_host
from app.modules.access.models import LoginSession, Member
from app.modules.access.permissions import ACTIONS, Principal, scope
from app.modules.access.schemas import (
    Address, Credentials, CurrentUser, OwnerUser, SessionResult, SetPassword, SettingsPatch, SettingsView,
)
from app.modules.access.security import (
    Failure, clock, digest, dummy_hash, hasher, matches, throttle,
)
from app.modules.audit.models import OwnerEvent
from app.modules.calendar.service import recheck_zones
from app.modules.companies.api import CompanyNotFound, Error, Tenant, tenant_context
from app.modules.companies.registration import settings
from app.modules.delivery.email import Email
from app.modules.delivery.limits import authorize
from app.modules.delivery.queue import enqueue
from app.modules.subscriptions.models import trial_status


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/v1", tags=["access"], dependencies=[Depends(private)],
    responses={code: {"model": Error} for code in (400, 401, 403, 404, 409, 422, 429, 503)},
)
tenant_db = Depends(tenant_context, scope="function")
bearer = HTTPBearer(auto_error=False)


def host(request: Request) -> str:
    hosts = request.headers.getlist("host")
    if len(hosts) == 1:
        try:
            base = request.app.state.base_domain
            return f"{slug_from_host(hosts[0], base)}.{base}"
        except ValueError:
            pass
    raise CompanyNotFound


def login_input(request: Request, body: Credentials) -> Credentials:
    throttle(request, "login", f"{host(request)}:{body.email}")
    return body


def reset_input(request: Request, body: Address) -> Address:
    throttle(request, "reset", f"{host(request)}:{body.email}")
    return body


def password_input(request: Request, body: SetPassword) -> SetPassword:
    throttle(request, "new_password")
    return body


def find_member(tenant: Tenant, email: str) -> Member | None:
    return tenant.session.scalar(select(Member).where(
        Member.company_id == tenant.company_id, Member.email == email,
        Member.active, Member.role.in_(ACTIONS),
    ).with_for_update())


def event(tenant: Tenant, member: Member, action: str) -> None:
    tenant.session.add(OwnerEvent(company_id=tenant.company_id, member_id=member.id, action=action))


@router.post("/auth/sessions")
def login(body: Credentials = Depends(login_input), tenant: Tenant = tenant_db) -> SessionResult:
    member = find_member(tenant, body.email)
    encoded = member.password_hash if member else dummy_hash
    if not matches(encoded, body.password.get_secret_value()) or not member:
        raise Failure(401, "invalid_credentials")
    token = secrets.token_urlsafe(32)
    expires = clock(tenant.session) + timedelta(hours=12)
    tenant.session.add(LoginSession(
        company_id=tenant.company_id, digest=digest(token), member_id=member.id, expires_at=expires
    ))
    event(tenant, member, "login")
    return SessionResult(access_token=token, expires_at=expires)


def current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    tenant: Tenant = tenant_db,
) -> Principal:
    if not credentials:
        raise Failure(401, "invalid_session")
    db = tenant.session
    key = digest(credentials.credentials)
    shared = request.method == "GET"
    # Блокируем сначала членство, затем сессию, как при смене пароля.
    member = db.scalar(select(Member).where(
        Member.company_id == tenant.company_id, Member.active, Member.role.in_(ACTIONS),
        Member.id == select(LoginSession.member_id).where(
            LoginSession.company_id == tenant.company_id, LoginSession.digest == key,
        ).scalar_subquery(),
    ).with_for_update(read=shared))
    if not member:
        raise Failure(401, "invalid_session")
    session = db.get(LoginSession, (tenant.company_id, key), with_for_update={"read": shared})
    if not session or session.revoked_at or session.expires_at <= clock(db):
        raise Failure(401, "invalid_session")
    return Principal(tenant, member, session, scope(tenant, member))


def owner_only(user: Principal = Depends(current_user)) -> Principal:
    user.require("admin")
    return user


def catalog_reader(user: Principal = Depends(current_user)) -> Principal:
    user.require("catalog")
    return user


@router.delete("/auth/sessions/current", status_code=204)
def logout(user: Principal = Depends(current_user)) -> None:
    user.login.revoked_at = clock(user.tenant.session)
    event(user.tenant, user.member, "logout")


@router.post("/auth/password-resets", status_code=202)
def request_reset(
    request: Request, tasks: BackgroundTasks,
    body: Address = Depends(reset_input), tenant: Tenant = tenant_db,
) -> dict:
    authorize(request, tenant.session, body.email)
    member = find_member(tenant, body.email)
    if member:
        token = secrets.token_urlsafe(32)
        member.reset_digest = digest(token)
        member.reset_until = clock(tenant.session) + timedelta(minutes=15)
        enqueue(request, tasks, tenant.session, tenant.company_id,
                Email(body.email, "reset", host(request), SecretStr(token)), member.reset_until)
    return {"status": "accepted"}


@router.post("/auth/password-resets/confirm", status_code=204)
def change_password(body: SetPassword = Depends(password_input), tenant: Tenant = tenant_db) -> None:
    db = tenant.session
    member = db.scalar(select(Member).where(
        Member.company_id == tenant.company_id, Member.active, Member.role.in_(ACTIONS),
        Member.reset_digest == digest(body.token.get_secret_value()),
    ).with_for_update())
    if not member or not member.reset_until or member.reset_until <= clock(db):
        raise Failure(400, "invalid_token")
    member.password_hash = hasher.hash(body.password.get_secret_value())
    member.reset_digest = member.reset_until = None
    revoke_sessions(tenant, member)
    event(tenant, member, "password_changed")


def revoke_sessions(tenant: Tenant, member: Member) -> None:
    db = tenant.session
    db.execute(update(LoginSession).where(
        LoginSession.company_id == tenant.company_id, LoginSession.member_id == member.id,
        LoginSession.revoked_at.is_(None),
    ).values(revoked_at=clock(db)))


@router.get("/me")
def me(user: Principal = Depends(current_user)) -> OwnerUser | CurrentUser:
    member = user.member
    profile = CurrentUser(
        id=member.id, email=member.email, role=member.role, company_id=member.company_id,
        staff_id=member.staff_id, branch_ids=user.branches,
    )
    if member.role != "owner":
        return profile
    db = user.tenant.session
    trial, active = trial_status(db, member.company_id, clock(db))
    return OwnerUser(**profile.model_dump(), trial_start=trial.starts_at,
                     trial_end=trial.ends_at, trial_active=active)


@router.get("/business/profile")
def get_settings(owner: Principal = Depends(owner_only)) -> SettingsView:
    tenant = owner.tenant
    profile = settings(tenant.session, tenant.company_id)
    return SettingsView.model_validate(profile, from_attributes=True)


@router.patch("/business/profile")
def edit_settings(body: SettingsPatch, owner: Principal = Depends(owner_only)) -> SettingsView:
    changes = body.model_dump(exclude_unset=True)
    if not changes or any(changes.get(key, True) is None
                          for key in ("timezone", "name", "manual_confirmation", "slot_step_minutes",
                                      "client_cutoff_minutes")):
        raise Failure(422, "invalid_input")
    tenant = owner.tenant
    profile = settings(tenant.session, tenant.company_id, changes)
    if "timezone" in changes:
        recheck_zones(tenant)
    event(tenant, owner.member, "settings_changed")
    return SettingsView.model_validate(profile, from_attributes=True)
