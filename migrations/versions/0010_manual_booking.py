"""Ручная запись без подтверждённого профиля клиента."""

from alembic import op

revision = "0010"
down_revision = "0009"


def reminders(filter_sql):
    op.execute(f"""
        CREATE OR REPLACE VIEW appointment_reminder WITH (security_invoker=true) AS
        SELECT a.company_id, a.id AS appointment_id, a.version, a.starts_at
        FROM appointment a
        WHERE a.status='confirmed' AND a.starts_at > statement_timestamp()
          {filter_sql}
          AND EXISTS (
              SELECT FROM appointment_outbox o
              WHERE (o.company_id,o.appointment_id,o.version)=(a.company_id,a.id,a.version)
                AND o.event IN ('appointment.created','appointment.confirmed','appointment.rescheduled')
          )
    """)


def upgrade():
    op.execute("""
        ALTER TABLE appointment
        ALTER COLUMN client_id DROP NOT NULL,
        ALTER COLUMN guest_digest DROP NOT NULL,
        ADD COLUMN source varchar NOT NULL DEFAULT 'online',
        ADD COLUMN client_name varchar,
        ADD COLUMN unverified_contact varchar,
        ADD CONSTRAINT appointment_identity CHECK (
            (source='online' AND client_id IS NOT NULL AND guest_digest IS NOT NULL
             AND client_name IS NULL AND unverified_contact IS NULL)
            OR
            (source='manual' AND client_id IS NULL AND guest_digest IS NULL
             AND client_name IS NOT NULL AND length(btrim(client_name)) BETWEEN 1 AND 150
             AND (version > 1 OR status='confirmed'))
        )
    """)
    reminders("AND a.source='online'")


def downgrade():
    reminders("")
    # SET NOT NULL прервёт откат при наличии ручных визитов, сохранив их данные.
    op.execute("""
        ALTER TABLE appointment
        ALTER COLUMN client_id SET NOT NULL,
        ALTER COLUMN guest_digest SET NOT NULL,
        DROP CONSTRAINT appointment_identity,
        DROP COLUMN source, DROP COLUMN client_name, DROP COLUMN unverified_contact
    """)
