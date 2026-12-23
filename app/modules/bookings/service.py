from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.modules.access.api import Owner
from app.modules.access.security import Failure, clock, digest
from app.modules.bookings.models import Appointment, Result
from app.modules.bookings.state import Create, View, expire, expire_due, overdue, record
from app.modules.calendar.service import MAX_RANGE, available_slots, lock_calendar, lock_settings
from app.modules.catalog.queries import offerings
from app.modules.clients.models import Guest
from app.modules.companies.api import Tenant
from app.modules.companies.models import CompanyProfile
from app.modules.subscriptions.models import trial_status


def command(tenant, subject, operation, key, payload, expires_at):
    db = tenant.session
    identity = dict(company_id=tenant.company_id, subject=subject, operation=operation, key=key)
    # Коллизия хеша только сериализует независимые команды. Результат ищем по полному ключу.
    db.execute(text("SET LOCAL lock_timeout = '5s'"))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
               {"scope": ":".join(map(str, identity.values()))})
    if clock(db) >= expires_at:
        raise Failure(401, "invalid_session")
    fingerprint = digest(payload)
    previous = db.get(Result, identity)
    if previous:
        if previous.fingerprint != fingerprint:
            raise Failure(409, "idempotency_mismatch")
        return previous
    return Result(**identity, fingerprint=fingerprint)


def save(tenant, result, view):
    result.appointment_id = view.id
    result.response = view.model_dump(mode="json")
    tenant.session.add(result)
    return view


def create(tenant: Tenant, guest: Guest, body: Create, key: UUID) -> View:
    db = tenant.session
    result = command(tenant, guest.client_id, "create", key, body.model_dump_json(), guest.expires_at)
    if result.response:
        return View.model_validate(result.response)
    lock_settings(tenant)
    lock_calendar(tenant, body.staff_id)
    offer = db.execute(offerings(
        tenant, True, body.branch_id, body.service_id, body.staff_id
    ).with_for_update(read=True)).one_or_none()
    if not offer:
        raise Failure(404, "not_found")
    duration = timedelta(minutes=offer.duration_minutes)
    if duration > MAX_RANGE:
        raise Failure(409, "slot_taken")
    end = body.starts_at + duration
    manual = db.get(CompanyProfile, tenant.company_id).manual_confirmation
    expire_due(tenant, body.staff_id, clock(db))
    if not available_slots(tenant, body.branch_id, body.staff_id, body.service_id, body.starts_at, end):
        raise Failure(409, "slot_taken")
    now = clock(db)
    if now >= guest.expires_at:
        raise Failure(401, "invalid_session")
    if not trial_status(db, tenant.company_id, now)[1]:
        raise Failure(403, "trial_expired")
    if body.starts_at <= now:
        raise Failure(409, "slot_taken")
    visit = Appointment(
        **body.model_dump(), company_id=tenant.company_id, id=uuid4(), client_id=guest.client_id,
        guest_digest=guest.digest, created_at=now, ends_at=end, price_kopecks=offer.price_kopecks,
        currency="RUB", duration_minutes=offer.duration_minutes, version=1,
        status="pending" if manual else "confirmed",
        confirmation_deadline=min(body.starts_at, now + timedelta(hours=2)) if manual else None,
    )
    db.add(visit)
    try:
        view = record(tenant, visit, "created", now, guest.client_id)
    except IntegrityError as exc:
        if exc.orig.diag.constraint_name == "appointment_overlap":
            raise Failure(409, "slot_taken") from None
        raise
    return save(tenant, result, view)


def get(tenant: Tenant, guest: Guest, visit_id: UUID) -> View:
    visit = tenant.session.scalar(select(Appointment).where(
        Appointment.company_id == tenant.company_id, Appointment.id == visit_id,
        Appointment.client_id == guest.client_id, Appointment.guest_digest == guest.digest,
    ))
    if not visit:
        raise Failure(404, "not_found")
    view = View.model_validate(visit, from_attributes=True)
    if overdue(visit, clock(tenant.session)):
        view.status = "expired"
    return view


def confirm(owner: Owner, visit_id: UUID, version: int, key: UUID) -> View | None:
    tenant = owner.tenant
    db = tenant.session
    result = command(tenant, owner.member.id, "confirm", key, f"{visit_id}:{version}",
                     owner.login.expires_at)
    if result.response:
        return View.model_validate(result.response)
    staff_id = db.scalar(select(Appointment.staff_id).where(
        Appointment.company_id == tenant.company_id, Appointment.id == visit_id))
    if not staff_id:
        raise Failure(404, "not_found")
    lock_calendar(tenant, staff_id)
    visit = db.get(Appointment, (tenant.company_id, visit_id), with_for_update=True)
    now = clock(db)
    if now >= owner.login.expires_at:
        raise Failure(401, "invalid_session")
    if expire(tenant, visit, now) or visit.status == "expired":
        return None  # Зафиксировать истечение даже при ответе 409.
    if visit.version != version:
        raise Failure(412, "version_mismatch")
    if visit.status != "pending":
        raise Failure(409, "invalid_transition")
    visit.status = "confirmed"
    visit.confirmation_deadline = None
    visit.version += 1
    return save(tenant, result, record(tenant, visit, "confirmed", now, owner.member.id))


def release(tenant: Tenant, visit_id: UUID, version: int) -> bool:
    db = tenant.session
    staff_id = db.scalar(select(Appointment.staff_id).where(
        Appointment.company_id == tenant.company_id, Appointment.id == visit_id))
    if not staff_id:
        return False
    lock_calendar(tenant, staff_id)
    visit = db.get(Appointment, (tenant.company_id, visit_id), with_for_update=True,
                   populate_existing=True)
    return visit.version == version and expire(tenant, visit, clock(db))
