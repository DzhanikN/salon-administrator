from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, select

from app.modules.access.models import LoginSession, Member, MemberBranch
from app.modules.access.security import Failure
from app.modules.catalog.models import Branch, Staff, StaffBranch
from app.modules.companies.api import Tenant

READ = {"schedule", "visits", "complete", "no_show"}
MANAGE = READ | {"create_visit", "edit_schedule", "catalog", "confirm", "cancel", "reschedule"}
ACTIONS = {"owner": MANAGE | {"admin"}, "branch_manager": MANAGE, "staff": READ}


def available_branches(tenant: Tenant, staff_id: UUID | None):
    query = select(Branch.id).where(Branch.company_id == tenant.company_id, Branch.active)
    if staff_id is not None:
        query = query.join(StaffBranch, and_(
            StaffBranch.company_id == Branch.company_id, StaffBranch.branch_id == Branch.id,
        )).join(Staff, and_(
            Staff.company_id == StaffBranch.company_id, Staff.id == StaffBranch.staff_id,
        )).where(Staff.id == staff_id, Staff.active, StaffBranch.active)
    return query


def scope(tenant: Tenant, member: Member) -> list[UUID] | None:
    if member.role == "owner":
        return None
    assigned = select(MemberBranch.branch_id).where(
        MemberBranch.company_id == tenant.company_id, MemberBranch.member_id == member.id,
    )
    return list(tenant.session.scalars(available_branches(tenant, member.staff_id).where(
        Branch.id.in_(assigned)).order_by(Branch.id)))


@dataclass(frozen=True)
class Principal:
    tenant: Tenant
    member: Member
    login: LoginSession
    branches: list[UUID] | None

    def require(self, action: str) -> None:
        if action not in ACTIONS.get(self.member.role, ()):
            raise Failure(403, "forbidden")

    def schedule_scope(self, staff_id: UUID) -> list[UUID] | None:
        self.require("schedule")
        if self.branches is None:
            return None
        if self.member.staff_id and self.member.staff_id != staff_id:
            raise Failure(404, "not_found")
        ids = list(self.tenant.session.scalars(available_branches(self.tenant, staff_id).where(
            Branch.id.in_(self.branches))))
        if not ids:
            raise Failure(404, "not_found")
        return ids
