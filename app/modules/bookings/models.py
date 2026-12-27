from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, ForeignKeyConstraint, Index, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

timestamp = DateTime(timezone=True)


class Appointment(Base):
    __tablename__ = "appointment"
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "client_id"], ["client.company_id", "client.id"]),
        ForeignKeyConstraint(
            ["company_id", "branch_id", "staff_id", "service_id"],
            ["offering.company_id", "offering.branch_id", "offering.staff_id", "offering.service_id"],
        ),
        ForeignKeyConstraint(["company_id", "account_id"],
                             ["client_account.company_id", "client_account.client_id"]),
        Index("account_visits", "company_id", "account_id", "starts_at", "id",
              postgresql_where=text("account_id IS NOT NULL")),
        Index("pending_due", "company_id", "confirmation_deadline",
              postgresql_where=text("status='pending'")),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    client_id: Mapped[UUID | None]
    linked_at: Mapped[datetime | None] = mapped_column(timestamp)
    account_id: Mapped[UUID | None]
    guest_digest: Mapped[str | None]
    source: Mapped[str] = mapped_column(server_default="online")
    client_name: Mapped[str | None]
    unverified_contact: Mapped[str | None]
    branch_id: Mapped[UUID]
    staff_id: Mapped[UUID]
    service_id: Mapped[UUID]
    starts_at: Mapped[datetime] = mapped_column(timestamp)
    ends_at: Mapped[datetime] = mapped_column(timestamp)
    created_at: Mapped[datetime] = mapped_column(timestamp)
    waiting_since: Mapped[datetime | None] = mapped_column(timestamp)
    confirmation_deadline: Mapped[datetime | None] = mapped_column(timestamp)
    price_kopecks: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str]
    duration_minutes: Mapped[int]
    status: Mapped[str]
    version: Mapped[int]


def appointment_fk():
    return ForeignKeyConstraint(["company_id", "appointment_id"],
                                ["appointment.company_id", "appointment.id"])


class Transition(Base):
    __tablename__ = "appointment_history"
    __table_args__ = (appointment_fk(),)

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    appointment_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    action: Mapped[str]
    actor: Mapped[UUID | None]
    occurred_at: Mapped[datetime] = mapped_column(timestamp)
    snapshot: Mapped[dict] = mapped_column(JSONB)


class Outbox(Base):
    __tablename__ = "appointment_outbox"
    __table_args__ = (ForeignKeyConstraint(
        ["company_id", "appointment_id", "version"],
        ["appointment_history.company_id", "appointment_history.appointment_id",
         "appointment_history.version"],
    ),)

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    appointment_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    event: Mapped[str] = mapped_column(primary_key=True)


class Result(Base):
    __tablename__ = "appointment_result"
    __table_args__ = (appointment_fk(),)

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    subject: Mapped[UUID] = mapped_column(primary_key=True)
    operation: Mapped[str] = mapped_column(primary_key=True)
    key: Mapped[UUID] = mapped_column(primary_key=True)
    appointment_id: Mapped[UUID]
    fingerprint: Mapped[str]
    response: Mapped[dict] = mapped_column(JSONB)
