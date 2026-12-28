import re
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, BeforeValidator, Field, model_validator
from sqlalchemy import or_, select

from app.modules.access.schemas import Body
from app.modules.access.security import clock
from app.modules.bookings.models import Appointment, Outbox, Transition
from app.modules.bots.notifications import enqueue_status
from app.modules.calendar.windows import UTC
from app.modules.clients.schemas import ContactFields
from app.modules.companies.api import Tenant


def require_string(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value
    ):
        raise ValueError("RFC 3339 required")
    return value


def normalize(value):
    if not 1 < value.year < 9999:
        raise ValueError("Invalid date")
    return value.astimezone(UTC)


Start = Annotated[AwareDatetime, BeforeValidator(require_string), AfterValidator(normalize)]


class Reschedule(Body):
    starts_at: Start


class Reservation(Body):
    branch_id: UUID
    staff_id: UUID
    service_id: UUID
    starts_at: Start


def valid_name(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Invalid name")
    return value


ClientName = Annotated[str, Field(min_length=1, max_length=150, pattern=r"\S"),
                       AfterValidator(valid_name)]


class Create(Reservation):
    client_name: ClientName | None = None


class ManualCreate(Reservation, ContactFields):
    client_name: ClientName
    in_person: bool = False

    @model_validator(mode="after")
    def check_customer(self):
        if self.phone and self.email:
            raise ValueError("Choose one channel")
        if not (self.phone or self.email or self.in_person):
            raise ValueError("Contact required unless in person")
        return self


VisitStatus = Literal["pending", "confirmed", "expired", "completed", "cancelled", "no_show"]


class View(BaseModel):
    source: Literal["online", "manual"] = "online"  # Снимки до миграции 0010.
    id: UUID
    branch_id: UUID
    staff_id: UUID
    service_id: UUID
    starts_at: datetime
    ends_at: datetime
    created_at: datetime
    confirmation_deadline: datetime | None
    status: VisitStatus
    version: int
    duration_minutes: int
    price_kopecks: int
    currency: str


class StaffView(View):
    client_name: str | None


class ManagerView(StaffView):
    contact: str | None
    contact_verified: bool


def record(tenant: Tenant, visit: Appointment, action: str, now: datetime,
           actor: UUID | None = None, bot_reply=False) -> View:
    db = tenant.session
    db.flush()
    view = View.model_validate(visit, from_attributes=True)
    identity = dict(company_id=tenant.company_id, appointment_id=visit.id, version=visit.version)
    db.add(Transition(**identity, action=action, actor=actor, occurred_at=now,
                      snapshot=view.model_dump(mode="json")))
    db.flush()
    db.add(Outbox(**identity, event="appointment." + action))
    if not bot_reply:
        enqueue_status(tenant, visit, action)
    return view


def overdue(visit: Appointment, now: datetime) -> bool:
    return visit.status == "pending" and visit.confirmation_deadline <= now


def expire(tenant: Tenant, visit: Appointment, now: datetime, bot_reply=False) -> bool:
    """Вызывается под блокировками календаря и визита."""
    if not overdue(visit, now):
        return False
    visit.status = "expired"
    visit.version += 1
    record(tenant, visit, "expired", now, bot_reply=bot_reply)
    return True


def staff_visits(tenant: Tenant, staff_id: UUID):
    return select(Appointment).where(Appointment.company_id == tenant.company_id,
                                     Appointment.staff_id == staff_id)


def expire_due(tenant: Tenant, staff_id: UUID, now: datetime) -> int:
    query = staff_visits(tenant, staff_id).where(
        Appointment.status == "pending", Appointment.confirmation_deadline <= now
    ).order_by(Appointment.id).with_for_update()
    return sum(expire(tenant, visit, now) for visit in tenant.session.scalars(query))


def occupied(tenant: Tenant, staff_id: UUID, start: datetime, end: datetime):
    now = clock(tenant.session)
    query = staff_visits(tenant, staff_id).where(
        Appointment.starts_at < end, Appointment.ends_at > start,
        or_(Appointment.status == "confirmed",
            (Appointment.status == "pending") & (Appointment.confirmation_deadline > now)),
    ).order_by(Appointment.starts_at)
    return tenant.session.scalars(query).all()
