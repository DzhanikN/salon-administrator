from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Table, Uuid
from sqlalchemy.dialects.postgresql import JSONB

from app.core.database import Base

admin = Table(
    "platform_admin", Base.metadata,
    Column("id", Uuid, primary_key=True),
    Column("email", String, unique=True, nullable=False),
    Column("password_hash", String, nullable=False),
    Column("seed", String, nullable=False),
    Column("last_step", Integer, nullable=False),
    Column("active", Boolean, nullable=False),
)
session = Table(
    "platform_session", Base.metadata,
    Column("digest", String, primary_key=True),
    Column("actor", Uuid, ForeignKey("platform_admin.id"), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False, index=True),
    Column("revoked_at", DateTime(timezone=True)),
)
attempt = Table(
    "platform_attempt", Base.metadata,
    Column("bucket", String, primary_key=True),
    Column("until", DateTime(timezone=True), nullable=False, index=True),
    Column("count", Integer, nullable=False),
)
audit = Table(
    "platform_audit", Base.metadata,
    Column("actor", Uuid, ForeignKey("platform_admin.id"), primary_key=True),
    Column("key", Uuid, primary_key=True),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("action", String, nullable=False),
    Column("company_id", Uuid, ForeignKey("company.id")),
    Column("reason", String),
    Column("fingerprint", String, nullable=False),
    Column("result", JSONB, nullable=False),
)
