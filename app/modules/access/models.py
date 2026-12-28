from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

timestamp = DateTime(timezone=True)


class Registration(Base):
    __tablename__ = "registration"
    __table_args__ = (
        Index("pending_email", "email", unique=True, postgresql_where=text("used_at IS NULL")),
    )

    digest: Mapped[str] = mapped_column(primary_key=True)
    email: Mapped[str]
    expires_at: Mapped[datetime] = mapped_column(timestamp)
    used_at: Mapped[datetime | None] = mapped_column(timestamp)
    company_id: Mapped[UUID | None] = mapped_column(ForeignKey("company.id"))
    key_hash: Mapped[str | None]
    fingerprint: Mapped[str | None]


class Attempt(Base):
    __tablename__ = "auth_attempt"

    bucket: Mapped[str] = mapped_column(primary_key=True)
    until: Mapped[datetime] = mapped_column(timestamp, index=True)
    count: Mapped[int]


class Member(Base):
    __tablename__ = "member"
    __table_args__ = (
        UniqueConstraint("company_id", "email"),
        ForeignKeyConstraint(["company_id", "staff_id"], ["staff.company_id", "staff.id"]),
        CheckConstraint("role IN ('owner','branch_manager','staff') AND "
                        "(role = 'staff') = (staff_id IS NOT NULL)"),
        CheckConstraint("NOT active OR (verified_at IS NOT NULL AND password_hash IS NOT NULL "
                        "AND invite_digest IS NULL)"),
        Index("one_staff_account", "company_id", "staff_id", unique=True,
              postgresql_where=text("active OR invite_digest IS NOT NULL")),
    )

    company_id: Mapped[UUID] = mapped_column(ForeignKey("company.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str]
    verified_at: Mapped[datetime | None] = mapped_column(timestamp)
    password_hash: Mapped[str | None]
    staff_id: Mapped[UUID | None]
    invite_digest: Mapped[str | None] = mapped_column(unique=True)
    invite_until: Mapped[datetime | None] = mapped_column(timestamp)
    role: Mapped[str] = mapped_column(default="owner")
    active: Mapped[bool] = mapped_column(default=True)
    reset_digest: Mapped[str | None] = mapped_column(unique=True)
    reset_until: Mapped[datetime | None] = mapped_column(timestamp)


class MemberBranch(Base):
    __tablename__ = "member_branch"
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "member_id"], ["member.company_id", "member.id"]),
        ForeignKeyConstraint(["company_id", "branch_id"], ["branch.company_id", "branch.id"]),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    member_id: Mapped[UUID] = mapped_column(primary_key=True)
    branch_id: Mapped[UUID] = mapped_column(primary_key=True)


class LoginSession(Base):
    __tablename__ = "login_session"
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "member_id"], ["member.company_id", "member.id"]),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(primary_key=True)
    member_id: Mapped[UUID]
    expires_at: Mapped[datetime] = mapped_column(timestamp, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(timestamp)
