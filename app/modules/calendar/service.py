from collections import defaultdict
from datetime import datetime, timedelta
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, func, or_, select

from app.modules.access.permissions import Principal
from app.modules.access.security import Failure, clock
from app.modules.bookings.models import Appointment
from app.modules.bookings.state import expire_due, occupied
from app.modules.calendar.models import CalendarRule as Rule
from app.modules.calendar.schemas import ExceptionInput, ExceptionView, Schedule, Shift, Slot
from app.modules.calendar.windows import DAY, UTC, slots, subtract, windows
from app.modules.catalog.models import Branch, Staff, StaffBranch
from app.modules.catalog.queries import offerings
from app.modules.companies.api import Tenant
from app.modules.companies.models import CompanyProfile

MAX_RANGE = timedelta(days=31)


def lock_calendar(tenant: Tenant, staff_id: UUID) -> Staff:
    """Shared write protocol for schedules and bookings, until transaction end."""
    staff = tenant.session.scalar(select(Staff).where(
        Staff.company_id == tenant.company_id, Staff.id == staff_id,
    ).with_for_update().execution_options(populate_existing=True))
    if not staff:
        raise Failure(404, "not_found")
    return staff


def lock_settings(tenant: Tenant, *, exclusive: bool = False) -> None:
    tenant.session.execute(select(CompanyProfile.company_id).where(
        CompanyProfile.company_id == tenant.company_id,
    ).with_for_update(read=not exclusive))


def staff_rules(tenant: Tenant, staff_id: UUID):
    return select(Rule).where(Rule.company_id == tenant.company_id, Rule.staff_id == staff_id)


def get_schedule(tenant: Tenant, staff_id: UUID, scope: list[UUID] | None = None) -> Schedule:
    if not tenant.session.get(Staff, (tenant.company_id, staff_id)):
        raise Failure(404, "not_found")
    query = staff_rules(tenant, staff_id)
    if scope is not None:
        query = query.where(or_(Rule.branch_id.is_(None), Rule.branch_id.in_(scope)))
    rules = tenant.session.scalars(query.order_by(
        Rule.valid_from, Rule.branch_id, Rule.weekday, Rule.local_start, Rule.id,
    )).all()
    exceptions = [ExceptionView.model_validate(r) for r in rules if r.kind != "regular"]
    if scope is not None:
        for item in exceptions:
            if item.kind in ("vacation", "sick_leave"):
                item.kind = "day_off"
    return Schedule(
        shifts=[Shift.model_validate(r) for r in rules if r.kind == "regular"],
        exceptions=exceptions,
    )


def check_links(tenant: Tenant, staff_id: UUID, branch_ids: set[UUID]) -> None:
    if not branch_ids:
        return
    valid = tenant.session.scalars(select(StaffBranch.branch_id).join(Branch, and_(
        Branch.company_id == StaffBranch.company_id, Branch.id == StaffBranch.branch_id,
    )).where(StaffBranch.company_id == tenant.company_id, StaffBranch.staff_id == staff_id,
             StaffBranch.active, Branch.active, StaffBranch.branch_id.in_(branch_ids)))
    if set(valid) != branch_ids:
        raise Failure(404, "not_found")


def check_conflicts(tenant: Tenant, staff_id: UUID) -> None:
    db = tenant.session
    by_branch = defaultdict(list)
    global_absences = []
    regular = occurrences = 0
    for rule in db.scalars(staff_rules(tenant, staff_id)):
        if rule.branch_id is None:
            global_absences.append(rule)
        else:
            by_branch[rule.branch_id].append(rule)
        if rule.kind == "regular":
            regular += 1
            occurrences += (rule.valid_until - rule.valid_from).days // 7 + 1
        elif rule.kind == "extra":
            occurrences += 1
    # Keep conflict validation bounded without imposing a latest bookable date.
    if regular > 500 or occurrences > 50000:
        raise Failure(422, "schedule_too_large")
    now = clock(db)
    expire_due(tenant, staff_id, now)
    visits = occupied(tenant, staff_id, now, datetime.max.replace(tzinfo=UTC))
    if len(by_branch) < 2 and not visits:
        return
    zones = db.execute(select(
        Branch.id, func.coalesce(Branch.timezone, CompanyProfile.timezone),
    ).join(CompanyProfile, CompanyProfile.company_id == Branch.company_id).where(
        Branch.company_id == tenant.company_id, Branch.id.in_(by_branch),
    ))
    intervals = []
    shifts = {}
    for branch_id, zone in zones:
        shifts[branch_id] = windows(by_branch[branch_id] + global_absences, branch_id, ZoneInfo(zone))
        intervals.extend(shifts[branch_id])
    for visit in visits:
        if not any(a <= visit.starts_at and visit.ends_at <= b
                   for a, b in shifts.get(visit.branch_id, ())):
            raise Failure(409, "calendar_conflict")
    # Windows from a single branch have already been merged.
    intervals.sort()
    for previous, following in zip(intervals, intervals[1:]):
        if following[0] < previous[1]:
            raise Failure(409, "calendar_conflict")


def recheck_zones(tenant: Tenant, branch_id: UUID | None = None) -> None:
    """The caller holds the exclusive company settings lock."""
    query = select(Rule.staff_id).where(Rule.company_id == tenant.company_id)
    if branch_id is not None:
        query = query.where(Rule.branch_id == branch_id)
    for staff_id in tenant.session.scalars(query.distinct().order_by(Rule.staff_id)).all():
        lock_calendar(tenant, staff_id)
        check_conflicts(tenant, staff_id)


def check_detach(tenant: Tenant, staff_id: UUID, branches: set[UUID]) -> None:
    if branches and tenant.session.scalar(staff_rules(tenant, staff_id).where(
        Rule.branch_id.in_(branches),
    ).limit(1)):
        raise Failure(409, "branch_in_use")


def lock_for_edit(user: Principal, staff_id: UUID) -> list[UUID] | None:
    user.require("edit_schedule")
    lock_settings(user.tenant)
    lock_calendar(user.tenant, staff_id)
    return user.schedule_scope(staff_id)


def check_target(scope: list[UUID] | None, branch_id: UUID | None) -> None:
    if scope is not None:
        if branch_id is None:
            raise Failure(403, "forbidden")
        if branch_id not in scope:
            raise Failure(404, "not_found")


def replace_shifts(user: Principal, staff_id: UUID, shifts: list[Shift], *,
                   branch_id: UUID | None = None) -> tuple[Schedule, bool]:
    tenant = user.tenant
    scope = lock_for_edit(user, staff_id)
    check_target(scope, branch_id)
    if branch_id is not None:
        if any(s.branch_id != branch_id for s in shifts):
            raise Failure(422, "branch_mismatch")
        check_links(tenant, staff_id, {branch_id})
        scope = [branch_id]
    else:
        check_links(tenant, staff_id, {s.branch_id for s in shifts})
    current = get_schedule(tenant, staff_id, scope)
    if sorted(s.model_dump_json() for s in current.shifts) == sorted(s.model_dump_json() for s in shifts):
        return current, False
    db = tenant.session
    removal = delete(Rule).where(Rule.company_id == tenant.company_id,
                                 Rule.staff_id == staff_id, Rule.kind == "regular")
    if branch_id is not None:
        removal = removal.where(Rule.branch_id == branch_id)
    db.execute(removal)
    for shift in shifts:
        db.add(Rule(company_id=tenant.company_id, staff_id=staff_id, kind="regular",
                    **shift.model_dump()))
    check_conflicts(tenant, staff_id)
    return get_schedule(tenant, staff_id, scope), True


def put_exception(user: Principal, staff_id: UUID, body: ExceptionInput,
                  exception_id: UUID | None = None, key: UUID | None = None) -> tuple[ExceptionView, bool]:
    tenant = user.tenant
    scope = lock_for_edit(user, staff_id)
    check_target(scope, body.branch_id)
    db = tenant.session
    if body.branch_id:
        check_links(tenant, staff_id, {body.branch_id})
    rule_id = exception_id or (uuid5(staff_id, str(key)) if key else uuid4())
    rule = db.scalar(staff_rules(tenant, staff_id).where(Rule.id == rule_id, Rule.kind != "regular"))
    if rule and scope is not None and rule.branch_id not in scope:
        raise Failure(404, "not_found")
    if exception_id is not None:
        if not rule:
            raise Failure(404, "not_found")
        if ExceptionInput.model_validate(rule) == body:
            return ExceptionView.model_validate(rule), False
        for field, value in body.model_dump().items():
            setattr(rule, field, value)
    elif rule:
        if ExceptionInput.model_validate(rule) != body:
            raise Failure(409, "idempotency_mismatch")
        return ExceptionView.model_validate(rule), False
    else:
        rule = Rule(company_id=tenant.company_id, staff_id=staff_id, id=rule_id, **body.model_dump())
        db.add(rule)
    check_conflicts(tenant, staff_id)
    return ExceptionView.model_validate(rule), True


def remove_exception(user: Principal, staff_id: UUID, exception_id: UUID) -> None:
    tenant = user.tenant
    scope = lock_for_edit(user, staff_id)
    removal = delete(Rule).where(
        Rule.company_id == tenant.company_id, Rule.staff_id == staff_id,
        Rule.id == exception_id, Rule.kind != "regular",
    )
    if scope is not None:
        removal = removal.where(Rule.branch_id.in_(scope))
    result = tenant.session.execute(removal)
    if not result.rowcount:
        raise Failure(404, "not_found")
    check_conflicts(tenant, staff_id)


def available_slots(tenant: Tenant, branch_id: UUID, staff_id: UUID, service_id: UUID,
                    starts_at: datetime, ends_at: datetime, *,
                    moving: Appointment | None = None) -> list[Slot]:
    if any(not (1 < t.year < 9999) or t.tzinfo is None for t in (starts_at, ends_at)):
        raise Failure(422, "invalid_range")
    start, end = starts_at.astimezone(UTC), ends_at.astimezone(UTC)
    if end <= start or end - start > MAX_RANGE:
        raise Failure(422, "invalid_range")

    # Read the active assignment and all relevant rules from one PostgreSQL snapshot.
    match = offerings(tenant, True, branch_id, service_id, staff_id).subquery()
    query = select(
        match.c.duration_minutes, CompanyProfile.slot_step_minutes,
        func.coalesce(Branch.timezone, CompanyProfile.timezone), Rule,
    ).select_from(match).join(Branch, and_(
        Branch.id == match.c.branch_id, Branch.company_id == tenant.company_id,
    )).join(CompanyProfile, CompanyProfile.company_id == Branch.company_id).outerjoin(Rule, and_(
        Rule.company_id == tenant.company_id, Rule.staff_id == match.c.staff_id,
        or_(Rule.branch_id == branch_id, Rule.branch_id.is_(None)),
        Rule.valid_from <= end.date() + DAY, Rule.valid_until >= start.date() - 2 * DAY,
    ))
    rows = tenant.session.execute(query).all()
    if not rows:
        raise Failure(404, "not_found")
    duration, step, name, _ = rows[0]
    zone = ZoneInfo(name)
    work = windows([row[3] for row in rows if row[3] is not None], branch_id, zone,
                   start.astimezone(zone).date() - DAY, end.astimezone(zone).date())
    busy = occupied(tenant, staff_id, start, end)
    if moving is not None:
        duration = moving.duration_minutes
        busy = [v for v in busy if v.id != moving.id]
    work = list(subtract(work, [(v.starts_at, v.ends_at) for v in busy]))
    earliest = max(start, clock(tenant.session))
    return [Slot(starts_at=a, ends_at=b, timezone=name)
            for a, b in slots(work, zone, step, duration, earliest, end)]
