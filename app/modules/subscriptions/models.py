from datetime import datetime, timedelta
from uuid import UUID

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
    return trial
