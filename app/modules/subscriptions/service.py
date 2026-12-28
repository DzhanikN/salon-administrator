from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import func, select, text

from app.modules.access.schemas import Body
from app.modules.access.security import Failure, clock
from app.modules.catalog.models import Branch, Staff
from app.modules.companies.api import Tenant
from app.modules.subscriptions.models import Trial, outbox, period, tariff, warnings


class PlanInput(Body):
    code: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    price_kopecks: int = Field(strict=True, ge=0, le=2**63 - 1)
    days: int = Field(strict=True, ge=1, le=3650)
    branch_limit: int = Field(strict=True, ge=0, le=2**31 - 1)
    staff_limit: int = Field(strict=True, ge=0, le=2**31 - 1)


class PlanView(PlanInput):
    version: int


class Assignment(Body):
    code: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    version: int = Field(strict=True, ge=1, le=2**31 - 1)
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")


class Period(Body):
    company_id: UUID
    starts_at: datetime
    ends_at: datetime
    code: str
    version: int | None


class Status(Period):
    status: Literal["trial", "active", "expired"]
    branch_limit: int | None
    staff_limit: int | None
    access_until: datetime


class Usage(Status):
    branches: int
    staff: int


def lock(db, scope):
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"), {"scope": scope})


def lock_subscription(tenant: Tenant):
    lock(tenant.session, f"subscription:{tenant.company_id}")


def status(tenant: Tenant, now: datetime) -> Status:
    db, cid = tenant.session, tenant.company_id
    row = db.execute(select(period, tariff.c.branch_limit, tariff.c.staff_limit)
                     .join(tariff).where(period.c.company_id == cid, period.c.starts_at <= now)
                     .order_by(period.c.starts_at.desc()).limit(1)).mappings().first()
    last = db.scalar(select(func.max(period.c.ends_at)).where(period.c.company_id == cid))
    return _status(row, last, None if row else db.get(Trial, cid), now)


def page_statuses(db, ids: list[UUID], now: datetime) -> dict[UUID, Status]:
    """Только для страницы компаний платформы. Будущие продления влияют на access_until."""
    trials = db.scalars(select(Trial).where(Trial.company_id.in_(ids))).all()
    cid = period.c.company_id
    current = (select(period, tariff.c.branch_limit, tariff.c.staff_limit)
               .join(tariff).where(cid.in_(ids), period.c.starts_at <= now)
               .distinct(cid).order_by(cid, period.c.starts_at.desc()))
    rows = {r.company_id: r for r in db.execute(current).mappings()}
    ends = dict(db.execute(select(cid, func.max(period.c.ends_at))
                           .where(cid.in_(ids)).group_by(cid)).all())
    return {t.company_id: _status(rows.get(t.company_id), ends.get(t.company_id), t, now)
            for t in trials}


def _status(row, last, trial: Trial | None, now: datetime) -> Status:
    if row:
        return Status(**row, status="active" if now < row.ends_at else "expired",
                      access_until=last)
    if not trial:
        raise Failure(404, "subscription_not_found")
    return Status(company_id=trial.company_id, starts_at=trial.starts_at, ends_at=trial.ends_at,
                  access_until=last or trial.ends_at, code=trial.plan, version=None,
                  status="trial" if trial.starts_at <= now < trial.ends_at else "expired",
                  branch_limit=None, staff_limit=None)


def require_access(tenant, now):
    current = status(tenant, now)
    if current.status == "expired":
        raise Failure(403, "trial_expired" if current.version is None else "subscription_expired")
    return current


def count(tenant, model):
    return tenant.session.scalar(select(func.count()).select_from(model).where(
        model.company_id == tenant.company_id, model.active))


def check_capacity(tenant, model):
    # Вызывается после общей с назначением периода блокировки до конца транзакции.
    current = require_access(tenant, clock(tenant.session))
    limit = current.branch_limit if model is Branch else current.staff_limit
    if limit is not None and count(tenant, model) >= limit:
        raise Failure(409, "limit_reached")


def usage(tenant):
    current = status(tenant, clock(tenant.session))
    return Usage(**current.model_dump(), branches=count(tenant, Branch), staff=count(tenant, Staff))


def publish(db, body: PlanInput):
    lock(db, f"tariff:{body.code}")
    last = db.scalar(select(func.max(tariff.c.version)).where(tariff.c.code == body.code))
    result = PlanView(**body.model_dump(), version=(last or 0) + 1)
    db.execute(tariff.insert().values(**result.model_dump()))
    return result


def assign(tenant: Tenant, body: Assignment):
    db, cid = tenant.session, tenant.company_id
    lock_subscription(tenant)
    days = db.scalar(select(tariff.c.days).where(tariff.c.code == body.code,
                                                 tariff.c.version == body.version))
    if not days:
        raise Failure(404, "plan_not_found")
    now = clock(db)
    previous = status(tenant, now).access_until
    start = max(previous, now)
    try:
        end = start + timedelta(days=days)
    except OverflowError:
        raise Failure(409, "period_overflow") from None
    result = Period(company_id=cid, starts_at=start, ends_at=end, code=body.code, version=body.version)
    db.execute(period.insert().values(**result.model_dump()))
    db.execute(outbox.update().where(outbox.c.company_id == cid, outbox.c.ends_at == previous)
               .values(cancelled=True))
    warnings(db, cid, start, end)
    return result
