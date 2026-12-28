from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Client(Base):
    __tablename__ = "client"
    __table_args__ = (UniqueConstraint("company_id", "contact"),)

    company_id: Mapped[UUID] = mapped_column(ForeignKey("company.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    contact: Mapped[str]
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Challenge(Base):
    __tablename__ = "guest_challenge"
    __table_args__ = (UniqueConstraint("company_id", "contact", "purpose"),)

    company_id: Mapped[UUID] = mapped_column(ForeignKey("company.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    contact: Mapped[str]
    purpose: Mapped[str]
    proof: Mapped[str]
    attempts: Mapped[int]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Guest(Base):
    __tablename__ = "guest_session"
    __table_args__ = (ForeignKeyConstraint(
        ["company_id", "client_id"], ["client.company_id", "client.id"]
    ),)

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(primary_key=True)
    client_id: Mapped[UUID]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    revoked: Mapped[bool]


class Account(Base):
    __tablename__ = "client_account"
    __table_args__ = (ForeignKeyConstraint(
        ["company_id", "client_id"], ["client.company_id", "client.id"]
    ),)

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    client_id: Mapped[UUID] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AccountSession(Base):
    __tablename__ = "account_session"
    __table_args__ = (ForeignKeyConstraint(
        ["company_id", "client_id"], ["client_account.company_id", "client_account.client_id"]
    ),)

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(primary_key=True)
    client_id: Mapped[UUID]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    revoked: Mapped[bool] = mapped_column(server_default="false")
