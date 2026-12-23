"""Перенос, завершение и актуальные напоминания."""

from alembic import op
from sqlalchemy import text

revision = "0008"
down_revision = "0007"


def upgrade():
    op.execute("""ALTER TABLE company_profile ADD COLUMN client_cutoff_minutes
                  integer NOT NULL DEFAULT 120 CHECK (client_cutoff_minutes >= 0)""")
    # У проверок 0007 имена назначались сервером.
    checks = op.get_bind().execute(text("""
        SELECT conname FROM pg_constraint
        WHERE conrelid='appointment'::regclass AND contype='c'
          AND pg_get_constraintdef(oid) LIKE '%status%'
    """)).scalars().all()
    if len(checks) != 2:
        raise RuntimeError("Unexpected appointment checks")
    for name in checks:
        op.drop_constraint(name, "appointment", type_="check")
    op.execute("""
        ALTER TABLE appointment ADD COLUMN waiting_since timestamptz,
        ADD CONSTRAINT visit_status CHECK (
            status IN ('pending','confirmed','expired','completed','cancelled','no_show')),
        ADD CONSTRAINT visit_deadline CHECK (
            (status IN ('pending','expired') AND confirmation_deadline IS NOT NULL AND
             coalesce(waiting_since,created_at) >= created_at AND
             coalesce(waiting_since,created_at) < starts_at AND
             confirmation_deadline=least(starts_at,coalesce(waiting_since,created_at)
                                         + interval '2 hours'))
            OR (status NOT IN ('pending','expired') AND confirmation_deadline IS NULL
                AND waiting_since IS NULL))
    """)
    op.execute("GRANT UPDATE(starts_at,ends_at,waiting_since) ON appointment TO salon_app")
    op.execute("""
        CREATE VIEW appointment_reminder WITH (security_invoker=true) AS
        SELECT a.company_id, a.id AS appointment_id, a.version, a.starts_at
        FROM appointment a
        WHERE a.status='confirmed' AND a.starts_at > statement_timestamp()
          AND EXISTS (
              SELECT FROM appointment_outbox o
              WHERE (o.company_id,o.appointment_id,o.version)=(a.company_id,a.id,a.version)
                AND o.event IN ('appointment.created','appointment.confirmed','appointment.rescheduled')
          )
    """)
    op.execute("GRANT SELECT ON appointment_reminder TO salon_app")


def downgrade():
    op.execute("DROP VIEW appointment_reminder")
    op.execute("REVOKE UPDATE(starts_at,ends_at,waiting_since) ON appointment FROM salon_app")
    op.execute("""
        ALTER TABLE appointment DROP CONSTRAINT visit_status, DROP CONSTRAINT visit_deadline,
        DROP COLUMN waiting_since,
        ADD CHECK (status IN ('pending','confirmed','expired')),
        ADD CHECK ((status='confirmed' AND confirmation_deadline IS NULL) OR
                   (status IN ('pending','expired') AND confirmation_deadline IS NOT NULL AND
                    confirmation_deadline=least(starts_at, created_at + interval '2 hours')))
    """)
    op.execute("ALTER TABLE company_profile DROP COLUMN client_cutoff_minutes")
