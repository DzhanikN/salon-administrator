from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class CatalogItem:
    company_id: Mapped[UUID] = mapped_column(ForeignKey("company.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    active: Mapped[bool] = mapped_column(default=True)
    creation_key: Mapped[UUID | None]
    fingerprint: Mapped[str | None]


class Branch(CatalogItem, Base):
    __tablename__ = "branch"
    __table_args__ = (UniqueConstraint("company_id", "creation_key"),)

    name: Mapped[str]
    address: Mapped[str]
    phone: Mapped[str | None]
    email: Mapped[str | None]
    timezone: Mapped[str | None]


class Staff(CatalogItem, Base):
    __tablename__ = "staff"
    __table_args__ = (UniqueConstraint("company_id", "creation_key"),)

    name: Mapped[str]
    description: Mapped[str | None]


class StaffBranch(Base):
    __tablename__ = "staff_branch"
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "staff_id"], ["staff.company_id", "staff.id"]),
        ForeignKeyConstraint(["company_id", "branch_id"], ["branch.company_id", "branch.id"]),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    staff_id: Mapped[UUID] = mapped_column(primary_key=True)
    branch_id: Mapped[UUID] = mapped_column(primary_key=True)
    active: Mapped[bool] = mapped_column(default=True)


class Service(CatalogItem, Base):
    __tablename__ = "service"
    __table_args__ = (
        UniqueConstraint("company_id", "creation_key"),
        CheckConstraint("base_price_kopecks >= 0"),
        CheckConstraint("duration_minutes > 0"),
    )

    name: Mapped[str]
    description: Mapped[str | None]
    base_price_kopecks: Mapped[int] = mapped_column(BigInteger)
    duration_minutes: Mapped[int]


class Offering(CatalogItem, Base):
    __tablename__ = "offering"
    __table_args__ = (
        UniqueConstraint("company_id", "creation_key"),
        UniqueConstraint("company_id", "branch_id", "staff_id", "service_id", name="offering_tuple"),
        UniqueConstraint("company_id", "id", "staff_id"),
        ForeignKeyConstraint(
            ["company_id", "staff_id", "branch_id"],
            ["staff_branch.company_id", "staff_branch.staff_id", "staff_branch.branch_id"],
        ),
        ForeignKeyConstraint(["company_id", "service_id"], ["service.company_id", "service.id"]),
        CheckConstraint("price_override_kopecks >= 0"),
    )

    branch_id: Mapped[UUID]
    staff_id: Mapped[UUID]
    service_id: Mapped[UUID]
    price_override_kopecks: Mapped[int | None] = mapped_column(BigInteger)
