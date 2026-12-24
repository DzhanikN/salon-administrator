from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import BigInteger, Boolean, Column, ForeignKeyConstraint, Integer, String, Table, Uuid
from sqlalchemy import CheckConstraint, DateTime, ForeignKey, select, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.database import Base


class Plan(Base):
    __tablename__ = "plan_version"
    __table_args__ = (CheckConstraint("trial_days BETWEEN 1 AND 3650"),)

    code: Mapped[str] = mapped_column(primary_key=True)
    trial_days: Mapped[int] = mapped_column(server_default=text("30"))


class Trial(Base):
    __tablename__ = "trial"
    __table_args__ = (CheckConstraint("ends_at > starts_at"),)

    company_id: Mapped[UUID] = mapped_column(ForeignKey("company.id"), primary_key=True)
    plan: Mapped[str] = mapped_column(ForeignKey("plan_version.code"))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


def trial_status(db: Session, company_id: UUID, moment: datetime) -> tuple[Trial, bool]:
    active = (Trial.starts_at <= moment) & (Trial.ends_at > moment)
    trial, is_active = db.execute(
        select(Trial, active).where(Trial.company_id == company_id)
    ).one()
    return trial, is_active


def start_trial(db: Session, company_id: UUID, plan: Plan, now: datetime) -> Trial:
    trial = Trial(company_id=company_id, plan=plan.code, starts_at=now,
                  ends_at=now + timedelta(days=plan.trial_days))
    db.add(trial)
    db.flush()
    warnings(db, company_id, trial.starts_at, trial.ends_at)
    return trial


tariff = Table(
    "tariff", Base.metadata,
    Column("code", String, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("price_kopecks", BigInteger, nullable=False),
    Column("days", Integer, nullable=False),
    Column("branch_limit", Integer, nullable=False),
    Column("staff_limit", Integer, nullable=False),
)
period = Table(
    "subscription_period", Base.metadata,
    Column("company_id", Uuid, ForeignKey("trial.company_id"), primary_key=True),
    Column("starts_at", DateTime(timezone=True), primary_key=True),
    Column("ends_at", DateTime(timezone=True), nullable=False),
    Column("code", String, nullable=False),
    Column("version", Integer, nullable=False),
    ForeignKeyConstraint(["code", "version"], ["tariff.code", "tariff.version"]),
)
outbox = Table(
    "subscription_outbox", Base.metadata,
    Column("company_id", Uuid, ForeignKey("trial.company_id"), primary_key=True),
    Column("ends_at", DateTime(timezone=True), primary_key=True),
    Column("days", Integer, primary_key=True),
    Column("due_at", DateTime(timezone=True), nullable=False),
    Column("cancelled", Boolean, nullable=False, server_default=text("false")),
)


def warnings(db, company_id, start, end):
    for days in (7, 1):
        due = end - timedelta(days=days)
        if due >= start:
            db.execute(outbox.insert().values(company_id=company_id, ends_at=end,
                                              days=days, due_at=due))
