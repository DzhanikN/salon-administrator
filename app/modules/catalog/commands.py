import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.modules.access.api import Principal, event
from app.modules.access.security import Failure, digest
from app.modules.calendar.service import check_detach, lock_settings, recheck_zones
from app.modules.catalog.models import Branch, Offering, Service, Staff, StaffBranch
from app.modules.catalog.queries import detail
from app.modules.companies.api import Tenant
from app.modules.subscriptions.service import check_capacity, lock, lock_subscription


def find(tenant: Tenant, model, item_id: UUID):
    item = tenant.session.get(model, (tenant.company_id, item_id), with_for_update=True)
    if item is None:
        raise Failure(404, "not_found")
    return item


def check_parents(tenant: Tenant, item: Offering) -> None:
    branch = find(tenant, Branch, item.branch_id)
    staff = find(tenant, Staff, item.staff_id)
    service = find(tenant, Service, item.service_id)
    link = tenant.session.get(StaffBranch, (tenant.company_id, item.staff_id, item.branch_id),
                              with_for_update=True)
    if not (branch.active and staff.active and service.active):
        raise Failure(409, "inactive_parent")
    if not link or not link.active:
        raise Failure(409, "staff_not_in_branch")


def set_branches(tenant: Tenant, staff: Staff, branch_ids: list[UUID]) -> bool:
    db = tenant.session
    links = {link.branch_id: link for link in db.scalars(select(StaffBranch).where(
        StaffBranch.company_id == tenant.company_id, StaffBranch.staff_id == staff.id,
    ).with_for_update())}
    current = {key for key, link in links.items() if link.active}
    requested = set(branch_ids)
    for key in sorted(requested - current):
        if not find(tenant, Branch, key).active:
            raise Failure(409, "inactive_parent")
        if key in links:
            links[key].active = True
        else:
            db.add(StaffBranch(company_id=tenant.company_id, staff_id=staff.id, branch_id=key))
    removed = current - requested
    check_detach(tenant, staff.id, removed)
    if removed and db.scalar(select(Offering.id).where(
        Offering.company_id == tenant.company_id, Offering.staff_id == staff.id,
        Offering.branch_id.in_(removed), Offering.active,
    ).limit(1)):
        raise Failure(409, "branch_in_use")
    for key in removed:
        links[key].active = False
    return current != requested


def save(owner: Principal, item, action: str) -> None:
    try:
        owner.tenant.session.flush()
    except IntegrityError as exc:
        if exc.orig.diag.constraint_name == "offering_tuple":
            raise Failure(409, "offering_exists") from None
        raise
    event(owner.tenant, owner.member, f"catalog.{item.__tablename__}.{action}.{item.id}")


def create(owner: Principal, model, body, key: UUID | None):
    owner.require("admin")
    tenant = owner.tenant
    db = tenant.session
    if model in (Branch, Staff) and body.active:
        lock_subscription(tenant)
    signature = None
    if key is not None:
        # После ожидания следующий SELECT в READ COMMITTED видит результат победителя.
        lock(db, f"catalog:{tenant.company_id}:{model.__tablename__}:{key}")
        signature = digest(json.dumps(body.model_dump(mode="json"), sort_keys=True))
        existing = db.scalar(select(model).where(
            model.company_id == tenant.company_id, model.creation_key == key,
        ))
        if existing:
            if signature != existing.fingerprint:
                raise Failure(409, "idempotency_mismatch")
            return detail(tenant, model, existing.id)
    if model in (Branch, Staff) and body.active:
        check_capacity(tenant, model)
    values = body.model_dump()
    branches = values.pop("branch_ids", [])
    item = model(company_id=tenant.company_id, creation_key=key, fingerprint=signature, **values)
    if model is Offering:
        check_parents(tenant, item)
    db.add(item)
    save(owner, item, "created")
    if model is Staff:
        set_branches(tenant, item, branches)
    return detail(tenant, model, item.id)


def change(owner: Principal, model, item_id: UUID, changes: dict):
    owner.require("admin")
    tenant = owner.tenant
    if model in (Branch, Staff) and changes.get("active"):
        lock_subscription(tenant)
    zone_change = model is Branch and "timezone" in changes
    if zone_change:
        lock_settings(tenant, exclusive=True)
    item = find(tenant, model, item_id)
    required = {"active", "name", "address", "branch_ids", "base_price_kopecks", "duration_minutes"}
    if not changes or any(changes[k] is None for k in required & changes.keys()):
        raise Failure(422, "invalid_input")
    if changes.get("active") and not item.active:
        if model in (Branch, Staff):
            check_capacity(tenant, model)
        if model is Offering:
            check_parents(tenant, item)
    links_changed = False
    if "branch_ids" in changes:
        links_changed = set_branches(tenant, item, changes.pop("branch_ids"))
    for name, value in changes.items():
        setattr(item, name, value)
    if links_changed or tenant.session.is_modified(item):
        save(owner, item, "updated")
        if zone_change:
            recheck_zones(tenant, item_id)
    return detail(tenant, model, item.id)
