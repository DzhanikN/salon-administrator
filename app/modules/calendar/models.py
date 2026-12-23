from datetime import date, time
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class CalendarRule(Base):
    __tablename__ = "calendar_rule"
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "staff_id"], ["staff.company_id", "staff.id"]),
        ForeignKeyConstraint(
            ["company_id", "staff_id", "branch_id"],
            ["staff_branch.company_id", "staff_branch.staff_id", "staff_branch.branch_id"],
        ),
        CheckConstraint("valid_from <= valid_until"),
        CheckConstraint("""
            (kind = 'regular' AND weekday IS NOT NULL AND weekday BETWEEN 1 AND 7)
            OR (kind <> 'regular' AND weekday IS NULL)
        """),
        CheckConstraint("""
            (kind IN ('regular','extra','break') AND branch_id IS NOT NULL
             AND local_start IS NOT NULL AND local_end IS NOT NULL AND local_start <> local_end)
            OR (kind IN ('day_off','vacation','sick_leave')
                AND local_start IS NULL AND local_end IS NULL)
        """),
        CheckConstraint("kind NOT IN ('vacation','sick_leave') OR branch_id IS NULL"),
        CheckConstraint("kind NOT IN ('extra','break') OR valid_from = valid_until"),
        Index("calendar_by_staff", "company_id", "staff_id", "valid_from", "valid_until"),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    staff_id: Mapped[UUID]
    branch_id: Mapped[UUID | None]
    kind: Mapped[str]
    weekday: Mapped[int | None]
    valid_from: Mapped[date]
    valid_until: Mapped[date]
    local_start: Mapped[time | None]
    local_end: Mapped[time | None]
