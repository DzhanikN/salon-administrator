from collections import defaultdict
from uuid import UUID

from sqlalchemy import and_, func, select

from app.modules.access.security import Failure
from app.modules.catalog.models import Branch, Offering, Service, Staff, StaffBranch
from app.modules.companies.api import Tenant
from app.modules.companies.models import CompanyProfile


def offerings(tenant: Tenant, public: bool, branch_id=None, service_id=None, staff_id=None, *, scope=None):
    query = (
        select(
            Offering.id, Offering.active, Offering.branch_id, Offering.staff_id, Offering.service_id,
            Offering.price_override_kopecks, Service.duration_minutes,
            func.coalesce(Offering.price_override_kopecks, Service.base_price_kopecks).label("price_kopecks"),
        )
        .select_from(Offering)
        .join(Service, and_(Service.company_id == Offering.company_id, Service.id == Offering.service_id))
        .join(StaffBranch, and_(
            StaffBranch.company_id == Offering.company_id, StaffBranch.staff_id == Offering.staff_id,
            StaffBranch.branch_id == Offering.branch_id,
        ))
        .join(Branch, and_(Branch.company_id == Offering.company_id, Branch.id == Offering.branch_id))
        .join(Staff, and_(Staff.company_id == Offering.company_id, Staff.id == Offering.staff_id))
        .where(Offering.company_id == tenant.company_id)
    )
    if public:
        query = query.where(Offering.active, Service.active, StaffBranch.active, Staff.active, Branch.active)
    if scope is not None:
        query = query.where(Offering.branch_id.in_(scope), StaffBranch.active)
    for column, value in ((Offering.branch_id, branch_id), (Offering.service_id, service_id),
                          (Offering.staff_id, staff_id)):
        if value is not None:
            query = query.where(column == value)
    return query


def staff_links(tenant: Tenant, public: bool):
    query = select(StaffBranch.staff_id, StaffBranch.branch_id).where(
        StaffBranch.company_id == tenant.company_id, StaffBranch.active,
    )
    if public:
        query = query.join(Branch, and_(
            Branch.company_id == StaffBranch.company_id, Branch.id == StaffBranch.branch_id,
        )).where(Branch.active)
    return query


def catalog_rows(tenant: Tenant, model, *, public=False, item_id: UUID | None = None,
                 branch_id=None, service_id=None, staff_id=None, scope=None):
    if scope is not None and branch_id is not None and branch_id not in scope:
        return []
    if model is Offering:
        query = offerings(tenant, public, branch_id, service_id, staff_id, scope=scope)
    elif model is Branch:
        query = select(
            Branch.id, Branch.active, Branch.name, Branch.address, Branch.phone, Branch.email,
            Branch.timezone.is_(None).label("inherits_timezone"),
            func.coalesce(Branch.timezone, CompanyProfile.timezone).label("timezone"),
        ).join(CompanyProfile, CompanyProfile.company_id == Branch.company_id)
        if service_id:
            matches = offerings(tenant, public, service_id=service_id, scope=scope).subquery()
            query = query.where(Branch.id.in_(select(matches.c.branch_id)))
    elif model is Staff:
        query = select(Staff.id, Staff.active, Staff.name, Staff.description)
        if service_id:
            matches = offerings(tenant, public, branch_id, service_id, scope=scope).subquery()
            query = query.where(Staff.id.in_(select(matches.c.staff_id)))
        elif branch_id:
            links = staff_links(tenant, public).where(StaffBranch.branch_id == branch_id).subquery()
            query = query.where(Staff.id.in_(select(links.c.staff_id)))
    elif model is Service:
        query = select(Service.id, Service.active, Service.name, Service.description,
                       Service.duration_minutes, Service.base_price_kopecks)
        if branch_id or staff_id or scope is not None:
            matches = offerings(tenant, public, branch_id, staff_id=staff_id, scope=scope).subquery()
            query = query.where(Service.id.in_(select(matches.c.service_id)))
    else:
        raise TypeError("Unknown catalog model")

    query = query.where(model.company_id == tenant.company_id)
    if scope is not None:
        if model is Branch:
            query = query.where(Branch.id.in_(scope))
        elif model is Staff:
            query = query.where(Staff.id.in_(select(StaffBranch.staff_id).where(
                StaffBranch.company_id == tenant.company_id, StaffBranch.active,
                StaffBranch.branch_id.in_(scope))))
    if public:
        query = query.where(model.active)
    if item_id is not None:
        query = query.where(model.id == item_id)

    rows = [dict(row) for row in tenant.session.execute(query.order_by(model.id)).mappings()]
    if model is Staff and rows:
        branches = defaultdict(list)
        links = staff_links(tenant, public).where(StaffBranch.staff_id.in_([r["id"] for r in rows]))
        if scope is not None:
            links = links.where(StaffBranch.branch_id.in_(scope))
        for person, branch in tenant.session.execute(links.order_by(StaffBranch.branch_id)):
            branches[person].append(branch)
        for row in rows:
            row["branch_ids"] = branches[row["id"]]
    return rows


def detail(tenant: Tenant, model, item_id: UUID, public=False, scope=None):
    rows = catalog_rows(tenant, model, public=public, item_id=item_id, scope=scope)
    if not rows:
        raise Failure(404, "not_found")
    return rows[0]
