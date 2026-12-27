import secrets
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from pydantic import BaseModel, Field, SecretStr, model_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.modules.access.api import event, host, owner_only, private, revoke_sessions, tenant_db
from app.modules.access.models import Member, MemberBranch
from app.modules.access.permissions import Principal, available_branches
from app.modules.access.schemas import Address, Body, SetPassword
from app.modules.access.security import Failure, clock, digest, hasher, throttle
from app.modules.catalog.models import Branch
from app.modules.companies.api import Error, Tenant
from app.modules.delivery.email import Email
from app.modules.delivery.limits import authorize
from app.modules.delivery.queue import enqueue

router = APIRouter(
    prefix="/api/v1", tags=["team"], dependencies=[Depends(private)],
    responses={code: {"model": Error} for code in (400, 401, 403, 404, 409, 422, 429, 503)},
)


class Branches(Body):
    branch_ids: set[UUID] = Field(min_length=1)


class Invitation(Address):
    role: Literal["staff", "branch_manager"]
    staff_id: UUID | None = None
    branch_ids: set[UUID] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def check_role(self):
        if (self.role == "staff") != (self.staff_id is not None):
            raise ValueError("Only staff requires staff_id")
        if self.role == "branch_manager" and not self.branch_ids:
            raise ValueError("Manager requires branches")
        return self


class MemberView(BaseModel):
    id: UUID
    email: str
    role: str
    staff_id: UUID | None
    branch_ids: list[UUID]
    active: bool
    invite_until: datetime | None


def assignments(tenant: Tenant, member: Member):
    return (MemberBranch.company_id == tenant.company_id, MemberBranch.member_id == member.id)


def view(tenant: Tenant, member: Member):
    ids = tenant.session.scalars(select(MemberBranch.branch_id).where(
        *assignments(tenant, member)).order_by(MemberBranch.branch_id))
    return MemberView(id=member.id, email=member.email, role=member.role,
                      staff_id=member.staff_id, active=member.active,
                      branch_ids=list(ids), invite_until=member.invite_until)


def validate_scope(tenant, staff_id, ids):
    query = available_branches(tenant, staff_id)
    if ids is not None:
        query = query.where(Branch.id.in_(ids))
    valid = set(tenant.session.scalars(query.with_for_update(read=True)))
    if not valid or (ids is not None and ids != valid):
        raise Failure(404, "not_found")
    return valid


def assign(tenant, member, ids):
    db = tenant.session
    db.execute(delete(MemberBranch).where(*assignments(tenant, member)))
    db.add_all(MemberBranch(company_id=tenant.company_id, member_id=member.id, branch_id=i)
               for i in ids)


def target(owner: Principal, member_id: UUID):
    tenant = owner.tenant
    member = tenant.session.get(Member, (tenant.company_id, member_id), with_for_update=True)
    if not member or member.role == "owner":
        raise Failure(404, "not_found")
    return member


@router.get("/business/members")
def members(owner: Principal = Depends(owner_only)) -> list[MemberView]:
    """Владелец видит сотрудников, включая ожидающие приглашения и отозванные доступы."""
    tenant = owner.tenant
    rows = tenant.session.scalars(select(Member).where(
        Member.company_id == tenant.company_id, Member.role != "owner").order_by(Member.email))
    return [view(tenant, member) for member in rows]


@router.post("/business/invitations", status_code=201)
def invite(body: Invitation, request: Request, tasks: BackgroundTasks,
           owner: Principal = Depends(owner_only)) -> MemberView:
    """Только владелец. Повтор для неактивного email заменяет токен и назначения."""
    tenant = owner.tenant
    db = tenant.session
    member = db.scalar(select(Member).where(
        Member.company_id == tenant.company_id, Member.email == body.email).with_for_update())
    if member and (member.active or member.role == "owner"):
        raise Failure(409, "member_exists")
    if member is None:
        member = Member(company_id=tenant.company_id, id=uuid4(), email=body.email, active=False)
        db.add(member)
    token = secrets.token_urlsafe(32)
    member.role, member.staff_id = body.role, body.staff_id
    member.invite_digest = digest(token)
    member.invite_until = clock(db) + timedelta(hours=24)
    try:
        with db.no_autoflush:
            ids = validate_scope(tenant, member.staff_id, body.branch_ids)
        db.flush()
    except IntegrityError as exc:
        if exc.orig.sqlstate == "23505":
            raise Failure(409, "member_exists") from None
        raise
    assign(tenant, member, ids)
    event(tenant, owner.member, f"invited.{member.id}")
    authorize(request, db, body.email)
    enqueue(request, tasks, db, tenant.company_id,
            Email(body.email, "invite", host(request), SecretStr(token)), member.invite_until)
    return view(tenant, member)


def accept_input(request: Request, body: SetPassword) -> SetPassword:
    throttle(request, "invite_accept")
    return body


@router.post("/auth/invitations/accept", status_code=204)
def accept(body: SetPassword = Depends(accept_input), tenant: Tenant = tenant_db) -> None:
    """Однократная установка пароля на хосте компании. Повтор даёт 400."""
    db = tenant.session
    member = db.scalar(select(Member).where(
        Member.company_id == tenant.company_id, Member.role != "owner", ~Member.active,
        Member.invite_digest == digest(body.token.get_secret_value())).with_for_update())
    if not member or not member.invite_until or member.invite_until <= clock(db):
        raise Failure(400, "invalid_token")
    validate_scope(tenant, member.staff_id, set(view(tenant, member).branch_ids))
    member.password_hash = hasher.hash(body.password.get_secret_value())
    member.verified_at = clock(db)
    member.invite_until = member.invite_digest = None
    member.active = True
    event(tenant, member, "invitation_accepted")


@router.put("/business/members/{member_id}/branches")
def replace_branches(member_id: UUID, body: Branches,
                     owner: Principal = Depends(owner_only)) -> MemberView:
    """Владелец заменяет весь набор филиалов. Изменения действуют с ближайшего запроса."""
    member = target(owner, member_id)
    if not member.active and not member.invite_digest:
        raise Failure(409, "access_revoked")
    ids = validate_scope(owner.tenant, member.staff_id, body.branch_ids)
    if ids == set(view(owner.tenant, member).branch_ids):
        return view(owner.tenant, member)
    assign(owner.tenant, member, ids)
    event(owner.tenant, owner.member, f"branches_changed.{member.id}")
    return view(owner.tenant, member)


@router.delete("/business/members/{member_id}", status_code=204)
def revoke(member_id: UUID, owner: Principal = Depends(owner_only)) -> None:
    """Владелец отзывает приглашение, сброс и все сессии. Повтор даёт 204."""
    member = target(owner, member_id)
    if not member.active and not member.invite_digest:
        return
    member.active = False
    member.invite_digest = member.invite_until = None
    member.reset_digest = member.reset_until = None
    member.password_hash = member.verified_at = None
    revoke_sessions(owner.tenant, member)
    owner.tenant.session.execute(delete(MemberBranch).where(*assignments(owner.tenant, member)))
    event(owner.tenant, owner.member, f"revoked.{member.id}")
