from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy import DateTime, Identity
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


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


class Reply(Base):
    __tablename__ = "bot_reply"
    __table_args__ = (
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
    sent: Mapped[bool] = mapped_column(server_default="false")
