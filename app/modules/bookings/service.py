from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, case, func, select, text
from sqlalchemy.exc import IntegrityError

from app.modules.access.permissions import Principal
from app.modules.access.security import Failure, clock, digest
from app.modules.bookings.models import Appointment, Result
from app.modules.bookings.state import (
    Create, ManagerView, ManualCreate, Reservation, Reschedule, StaffView, View,
    expire, expire_due, overdue, record,
)
from app.modules.calendar.service import MAX_RANGE, available_slots, lock_calendar, lock_settings
from app.modules.catalog.queries import offerings
from app.modules.clients.api import Code, consume_code
from app.modules.clients.models import AccountSession, Client, Guest
from app.modules.companies.api import Tenant
from app.modules.companies.models import CompanyProfile
from app.modules.subscriptions.service import require_access as require_subscription


def command(tenant, subject, operation, key, payload, expires_at):
    db = tenant.session
    identity = dict(company_id=tenant.company_id, subject=subject, operation=operation, key=key)
    # Коллизия хеша только сериализует независимые команды. Результат ищем по полному ключу.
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


def create(tenant: Tenant, actor: Guest | AccountSession, body: Create, key: UUID, *,
           bot_reply: bool = False, quote: tuple[int, int] | None = None) -> View:
    if actor.company_id != tenant.company_id:
        raise Failure(404, "not_found")
    visit = Appointment(
        source="online", client_id=actor.client_id,
        guest_digest=actor.digest if isinstance(actor, Guest) else None,
        account_id=actor.client_id if isinstance(actor, AccountSession) else None,
        client_name=body.client_name.strip() if body.client_name else None,
    )
    return _reserve(tenant, body, key, actor.client_id, actor.expires_at, visit, quote, bot_reply)


def create_manual(user: Principal, body: ManualCreate, key: UUID) -> View:
    user.require("create_visit")
    if user.branches is not None and body.branch_id not in user.branches:
        raise Failure(404, "not_found")
    visit = Appointment(source="manual", client_name=body.client_name.strip(),
                        unverified_contact=body.phone or body.email)
    return _reserve(user.tenant, body, key, user.member.id, user.login.expires_at, visit)


def _reserve(tenant: Tenant, body: Reservation, key: UUID, subject: UUID, expires_at: datetime,
             visit: Appointment, quote=None, bot_reply=False) -> View:
    db = tenant.session
    operation = "create_manual" if visit.source == "manual" else "create"
    if visit.account_id:
        operation = "account_create"
    # Старые онлайн-команды не содержали client_name. Ручные сохраняют null-поля.
    payload = body.model_dump_json(exclude_none=visit.source == "online")
    result = command(tenant, subject, operation, key, payload, expires_at)
    if result.response:
        if visit.source == "online":
            require_access(tenant, subject, visit.account_id, result.appointment_id)
        return View.model_validate(result.response)
    lock_settings(tenant)
    lock_calendar(tenant, body.staff_id)
    offer = db.execute(offerings(
        tenant, True, body.branch_id, body.service_id, body.staff_id
    ).with_for_update(read=True)).one_or_none()
    if not offer:
        raise Failure(404, "not_found")
    if quote is not None and quote != (offer.price_kopecks, offer.duration_minutes):
        raise Failure(409, "quote_changed")
    duration = timedelta(minutes=offer.duration_minutes)
    if duration > MAX_RANGE:
        raise Failure(409, "slot_taken")
    end = body.starts_at + duration
    profile = db.get(CompanyProfile, tenant.company_id)
    pending = visit.source == "online" and profile.manual_confirmation
    expire_due(tenant, body.staff_id, clock(db))
    if not available_slots(tenant, body.branch_id, body.staff_id, body.service_id, body.starts_at, end):
        raise Failure(409, "slot_taken")
    now = clock(db)
    if now >= expires_at:
        raise Failure(401, "invalid_session")
    require_subscription(tenant, now)
    if body.starts_at <= now:
        raise Failure(409, "slot_taken")
    visit.company_id, visit.id = tenant.company_id, uuid4()
    visit.branch_id, visit.staff_id, visit.service_id = body.branch_id, body.staff_id, body.service_id
    visit.created_at, visit.starts_at, visit.ends_at = now, body.starts_at, end
    visit.price_kopecks, visit.currency = offer.price_kopecks, "RUB"
    visit.duration_minutes, visit.version = offer.duration_minutes, 1
    visit.status = "pending" if pending else "confirmed"
    visit.confirmation_deadline = min(body.starts_at, now + timedelta(hours=2)) if pending else None
    db.add(visit)
    return persist(tenant, result, visit, "created", now, subject, bot_reply)


def persist(tenant, result, visit, action, now, subject, bot_reply=False):
    try:
        view = record(tenant, visit, action, now, subject, bot_reply)
    except IntegrityError as exc:
        if exc.orig.diag.constraint_name == "appointment_overlap":
            raise Failure(409, "slot_taken") from None
        raise
    return save(tenant, result, view)


def customer_query(tenant: Tenant, client_id: UUID, account_id: UUID | None):
    return select(Appointment).where(
        Appointment.company_id == tenant.company_id, Appointment.client_id == client_id,
        Appointment.account_id == account_id,
    )


def require_access(tenant, client_id, account_id, visit_id):
    query = customer_query(tenant, client_id, account_id).where(Appointment.id == visit_id)
    if not tenant.session.scalar(query.with_for_update(read=True)):
        raise Failure(404, "not_found")


def get(tenant: Tenant, guest: Guest | AccountSession, visit_id: UUID) -> View:
    if guest.company_id != tenant.company_id:
        raise Failure(404, "not_found")
    account_id = guest.client_id if isinstance(guest, AccountSession) else None
    visit = tenant.session.scalar(customer_query(tenant, guest.client_id, account_id).where(
        Appointment.id == visit_id))
    if not visit:
        raise Failure(404, "not_found")
    view = View.model_validate(visit, from_attributes=True)
    if overdue(visit, clock(tenant.session)):
        view.status = "expired"
    return view


def account_visits(tenant: Tenant, session: AccountSession, period: str, limit: int, offset: int):
    if session.company_id != tenant.company_id:
        raise Failure(404, "not_found")
    now = clock(tenant.session)
    query = customer_query(tenant, session.client_id, session.client_id)
    start = Appointment.starts_at
    if period == "past":
        query = query.where(start < now).order_by(start.desc(), Appointment.id.desc())
    else:
        query = query.where(start >= now).order_by(start, Appointment.id)
    items = []
    for visit in tenant.session.scalars(query.offset(offset).limit(limit)):
        view = View.model_validate(visit, from_attributes=True)
        if overdue(visit, now):
            view.status = "expired"
        items.append(view)
    return items


def claimable(tenant: Tenant, session: AccountSession, visit_id: UUID, *, lock=False):
    if session.company_id != tenant.company_id:
        raise Failure(404, "not_found")
    query = customer_query(tenant, session.client_id, None).where(
        Appointment.id == visit_id, Appointment.source == "online",
        Appointment.guest_digest.is_not(None),
    )
    visit = tenant.session.scalar(query.with_for_update() if lock else query)
    if not visit:
        raise Failure(404, "not_found")
    if clock(tenant.session) >= session.expires_at:
        raise Failure(401, "invalid_session")
    return visit


def link_guest_visit(tenant: Tenant, session: AccountSession, visit_id: UUID,
                     body: Code, key: bytes) -> Failure | None:
    if session.company_id != tenant.company_id:
        raise Failure(404, "not_found")
    client = tenant.session.get(Client, (tenant.company_id, session.client_id))
    result = consume_code(key, tenant, body, f"claim:{visit_id}", client.contact)
    if isinstance(result, Failure):
        return result
    visit = claimable(tenant, session, visit_id, lock=True)
    visit.account_id = session.client_id
    visit.linked_at = clock(tenant.session)
    return None


def business_query(user: Principal, action="visits"):
    user.require(action)
    query = select(Appointment).where(Appointment.company_id == user.tenant.company_id)
    if user.branches is not None:
        query = query.where(Appointment.branch_id.in_(user.branches))
    if user.member.staff_id is not None:
        query = query.where(Appointment.staff_id == user.member.staff_id)
    return query


def business_visits(user: Principal, *, visit_id=None, branch_id=None, staff_id=None,
                    status=None, start=None, end=None, limit=20, offset=0):
    query = business_query(user)
    for column, value in ((Appointment.id, visit_id), (Appointment.branch_id, branch_id),
                          (Appointment.staff_id, staff_id)):
        if value is not None:
            query = query.where(column == value)
    db = user.tenant.session
    now = clock(db)
    if start is not None:
        query = query.where(Appointment.ends_at > start)
    if end is not None:
        query = query.where(Appointment.starts_at < end)
    effective = case(
        (and_(Appointment.status == "pending", Appointment.confirmation_deadline <= now), "expired"),
        else_=Appointment.status,
    )
    if status is not None:
        query = query.where(effective == status)
    # Явная проекция исключает контакты из SQL для мастера.
    query = query.with_only_columns(*(
        effective.label("status") if name == "status" else getattr(Appointment, name)
        for name in StaffView.model_fields
    ))
    model = StaffView
    if user.member.role in {"owner", "branch_manager"}:
        model = ManagerView
        query = query.outerjoin(Client, and_(
            Client.company_id == Appointment.company_id, Client.id == Appointment.client_id,
        )).add_columns(
            func.coalesce(Client.contact, Appointment.unverified_contact).label("contact"),
            Client.verified_at.is_not(None).label("contact_verified"),
        )
    query = query.order_by(Appointment.starts_at, Appointment.id).limit(limit).offset(offset)
    views = [model.model_validate(row, from_attributes=True) for row in db.execute(query)]
    if visit_id and not views:
        raise Failure(404, "not_found")
    return views


def reschedule_slot(tenant, visit, start):
    db = tenant.session
    offer = offerings(tenant, True, visit.branch_id, visit.service_id, visit.staff_id)
    if not db.execute(offer.with_for_update(read=True)).one_or_none():
        raise Failure(404, "not_found")
    end = start + timedelta(minutes=visit.duration_minutes)
    if not available_slots(tenant, visit.branch_id, visit.staff_id, visit.service_id,
                           start, end, moving=visit):
        raise Failure(409, "slot_taken")
    return end


def change(tenant: Tenant, actor: Guest | AccountSession | Principal, visit_id: UUID, version: int,
           key: UUID, operation: str, body: Reschedule | None = None, *, bot_reply=False) -> View | None:
    db = tenant.session
    customer = isinstance(actor, (Guest, AccountSession))
    company_id = actor.company_id if customer else actor.member.company_id
    if company_id != tenant.company_id:
        raise Failure(404, "not_found")
    if customer and operation not in ("cancel", "reschedule"):
        raise Failure(403, "forbidden")
    subject = actor.client_id if customer else actor.member.id
    expires = actor.expires_at if customer else actor.login.expires_at
    account = isinstance(actor, AccountSession)
    if customer:
        query = customer_query(tenant, subject, subject if account else None)
    else:
        query = business_query(actor, operation)
    query = query.where(Appointment.id == visit_id)
    staff_id = db.scalar(query.with_only_columns(Appointment.staff_id))
    if not staff_id:
        raise Failure(404, "not_found")
    payload = f"{visit_id}:{version}"
    if body:
        payload += ":" + body.model_dump_json()
    scope = "account_" + operation if account else operation
    result = command(tenant, subject, scope, key, payload, expires)
    if result.response:
        if customer:
            require_access(tenant, subject, subject if account else None, visit_id)
        return View.model_validate(result.response)

    lock_settings(tenant)
    lock_calendar(tenant, staff_id)
    visit = db.scalar(query.with_for_update().execution_options(populate_existing=True))
    if not visit:
        raise Failure(404, "not_found")
    profile = db.get(CompanyProfile, tenant.company_id)
    now = clock(db)
    if now >= expires:
        raise Failure(401, "invalid_session")
    if expire(tenant, visit, now, bot_reply) or visit.status == "expired":
        return None  # Зафиксировать истечение даже при ответе 409.
    if visit.version != version:
        raise Failure(412, "version_mismatch")
    if operation == "cancel" and visit.status == "cancelled":
        return save(tenant, result, View.model_validate(visit, from_attributes=True))
    if visit.status not in ("pending", "confirmed"):
        raise Failure(409, "invalid_transition")

    if operation in ("cancel", "reschedule"):
        cutoff = timedelta(minutes=profile.client_cutoff_minutes if customer else 0)
        if visit.starts_at - now <= cutoff:
            raise Failure(409, "change_deadline")
        if operation == "cancel":
            action = visit.status = "cancelled"
        else:
            start = body.starts_at
            if start == visit.starts_at:
                raise Failure(409, "unchanged_start")
            require_subscription(tenant, now)
            end = reschedule_slot(tenant, visit, start)
            now = clock(db)
            if now >= expires:
                raise Failure(401, "invalid_session")
            if expire(tenant, visit, now, bot_reply):
                return None
            if visit.starts_at - now <= cutoff:
                raise Failure(409, "change_deadline")
            require_subscription(tenant, now)
            if start <= now:
                raise Failure(409, "slot_taken")
            expire_due(tenant, staff_id, now)
            visit.starts_at, visit.ends_at = start, end
            visit.status = "pending" if profile.manual_confirmation else "confirmed"
            action = "rescheduled"
    elif operation == "confirm" and visit.status == "pending":
        action = visit.status = "confirmed"
    elif operation == "complete" and visit.status == "confirmed" and now >= visit.ends_at:
        action = visit.status = "completed"
    elif operation == "no_show" and visit.status == "confirmed" and now >= visit.starts_at:
        action = visit.status = "no_show"
    else:
        raise Failure(409, "invalid_transition")

    visit.waiting_since = now if visit.status == "pending" else None
    visit.confirmation_deadline = (min(visit.starts_at, now + timedelta(hours=2))
                                   if visit.waiting_since else None)
    visit.version += 1
    return persist(tenant, result, visit, action, now, subject, bot_reply)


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
