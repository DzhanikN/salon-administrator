from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, ForeignKeyConstraint, UniqueConstraint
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
