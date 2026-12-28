from datetime import datetime
from uuid import UUID

from sqlalchemy import ARRAY, Integer, Index, BigInteger, CheckConstraint, ForeignKey, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy import DateTime, Identity
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class BotRate(Base):
    __tablename__ = "bot_rate"

    bucket: Mapped[str] = mapped_column(primary_key=True)
    ticket: Mapped[UUID | None]
    resume_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    starts: Mapped[list[datetime]] = mapped_column(ARRAY(DateTime(timezone=True)))
    until: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Connection(Base):
    __tablename__ = "bot_connection"
    __table_args__ = (
        UniqueConstraint("company_id", "channel"),
        UniqueConstraint("channel", "bot_id"),
        UniqueConstraint("company_id", "id"),
        CheckConstraint("channel IN ('telegram','max') AND version > 0 AND bot_id > 0"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    company_id: Mapped[UUID] = mapped_column(ForeignKey("company.id"))
    channel: Mapped[str]
    bot_id: Mapped[int] = mapped_column(BigInteger)
    secret_ref: Mapped[UUID]
    version: Mapped[int]


class Receipt(Base):
    __tablename__ = "bot_receipt"
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "connection_id"],
                             ["bot_connection.company_id", "bot_connection.id"], ondelete="CASCADE"),
    )
    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    connection_id: Mapped[UUID] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(primary_key=True)


class Dialog(Base):
    __tablename__ = "bot_dialog"
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "connection_id"],
                             ["bot_connection.company_id", "bot_connection.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["company_id", "client_id"],
                             ["client_account.company_id", "client_account.client_id"]),
    )
    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    connection_id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    client_id: Mapped[UUID | None]
    state: Mapped[dict] = mapped_column(JSONB)
    generation: Mapped[UUID]
    next_code: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Policy(Base):
    __tablename__ = "reminder_policy"
    company_id: Mapped[UUID] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"), primary_key=True)
    hours: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Choice(Base):
    __tablename__ = "notification_choice"
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "client_id"],
                             ["client_account.company_id", "client_account.client_id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["company_id", "connection_id", "user_id"],
                             ["bot_dialog.company_id", "bot_dialog.connection_id", "bot_dialog.user_id"],
                             ondelete="CASCADE"),
    )
    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    client_id: Mapped[UUID] = mapped_column(primary_key=True)
    connection_id: Mapped[UUID]
    user_id: Mapped[int] = mapped_column(BigInteger)
    generation: Mapped[UUID]
    consent: Mapped[UUID]
    chosen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Reply(Base):
    __tablename__ = "bot_reply"
    __table_args__ = (
        Index("reply_due", "company_id", "phase", "due_at", "id"),
        UniqueConstraint("company_id", "appointment_id", "version", "hours", name="reply_once"),
        ForeignKeyConstraint(["company_id", "appointment_id", "version"],
                             ["appointment_history.company_id", "appointment_history.appointment_id",
                              "appointment_history.version"], ondelete="CASCADE", name="reply_visit"),
        ForeignKeyConstraint(["company_id", "connection_id", "user_id"],
                             ["bot_dialog.company_id", "bot_dialog.connection_id", "bot_dialog.user_id"],
                             ondelete="CASCADE"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    company_id: Mapped[UUID]
    connection_id: Mapped[UUID]
    user_id: Mapped[int] = mapped_column(BigInteger)
    generation: Mapped[UUID]
    chat_id: Mapped[int] = mapped_column(BigInteger)
    payload: Mapped[dict] = mapped_column(JSONB)
    appointment_id: Mapped[UUID | None]
    version: Mapped[int | None]
    hours: Mapped[int | None]
    consent: Mapped[UUID | None]
    attempts: Mapped[int] = mapped_column(server_default="0")
    phase: Mapped[str] = mapped_column(server_default="ready")
    lease: Mapped[UUID | None]
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default="now()")
    error: Mapped[str | None]
    sent: Mapped[bool] = mapped_column(server_default="false")
