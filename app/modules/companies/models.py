from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, ForeignKey, String, text
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.core.database import Base
from app.core.domains import RESERVED, normalize_slug


class Company(Base):
    __tablename__ = "company"
    __table_args__ = (
        CheckConstraint(
            "slug COLLATE \"C\" ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'",
            name="company_slug_format",
        ),
        CheckConstraint(f"slug NOT IN {tuple(sorted(RESERVED))}", name="company_slug_allowed"),
        CheckConstraint("state IN ('active', 'disabled')", name="company_state"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    slug: Mapped[str] = mapped_column(String(63), unique=True)
    state: Mapped[str] = mapped_column(default="active")

    @validates("slug")
    def validate_slug(self, key: str, value: str) -> str:
        return normalize_slug(value)


class CompanyProfile(Base):
    __tablename__ = "company_profile"
    __table_args__ = (CheckConstraint("slot_step_minutes BETWEEN 1 AND 1440"),)

    company_id: Mapped[UUID] = mapped_column(ForeignKey("company.id"), primary_key=True)
    name: Mapped[str]
    logo_url: Mapped[str | None]
    primary_color: Mapped[str | None]
    secondary_color: Mapped[str | None]
    public_email: Mapped[str | None]
    public_phone: Mapped[str | None]
    timezone: Mapped[str]
    manual_confirmation: Mapped[bool] = mapped_column(default=False)
    client_cutoff_minutes: Mapped[int] = mapped_column(server_default=text("120"))
    slot_step_minutes: Mapped[int] = mapped_column(server_default=text("15"))
