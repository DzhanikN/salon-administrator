from datetime import date, datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

timestamp = DateTime(timezone=True)


class RecoveryBoundary(Base):
    __tablename__ = "recovery_boundary"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    restored_at: Mapped[datetime] = mapped_column(timestamp)


class Job(Base):
    __tablename__ = "contact_delivery"
    __table_args__ = (
        Index("contact_due", "company_id", "state", "due_at"),
        Index("contact_cleanup", "expires_at", postgresql_where=text("state IN ('ready','sending')")),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    company_id: Mapped[UUID | None] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"))
    channel: Mapped[str]
    kind: Mapped[str]
    payload: Mapped[bytes | None]
    expires_at: Mapped[datetime] = mapped_column(timestamp)
    due_at: Mapped[datetime] = mapped_column(timestamp)
    state: Mapped[str]
    attempts: Mapped[int]
    reserved_on: Mapped[date | None]


class Limits(Base):
    __tablename__ = "delivery_limits"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    sms_platform: Mapped[int]
    sms_company: Mapped[int]
    sms_number: Mapped[int]
    verification: Mapped[int]
    contact: Mapped[int]
    source: Mapped[int]
    registration_source: Mapped[int]
    registration_contact: Mapped[int]


class Bucket(Base):
    __tablename__ = "delivery_bucket"

    bucket: Mapped[str] = mapped_column(primary_key=True)
    until: Mapped[datetime] = mapped_column(timestamp, index=True)
    count: Mapped[int]
