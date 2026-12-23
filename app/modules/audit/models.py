from uuid import UUID, uuid4
from datetime import datetime

from sqlalchemy import DateTime, ForeignKeyConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class OwnerEvent(Base):
    __tablename__ = "owner_event"
    __mapper_args__ = {"eager_defaults": False}
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "member_id"], ["member.company_id", "member.id"]),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    company_id: Mapped[UUID]
    member_id: Mapped[UUID]
    action: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
