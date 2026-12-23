"""Визиты, аудит переходов, очередь и результаты команд."""

from alembic import op
from sqlalchemy import text

revision = "0007"
down_revision = "0006"

TABLES = ("appointment", "appointment_history", "appointment_outbox", "appointment_result")


def upgrade():
    op.execute("""
        CREATE TABLE appointment (
            company_id uuid, id uuid, client_id uuid NOT NULL, guest_digest varchar NOT NULL,
            branch_id uuid NOT NULL, staff_id uuid NOT NULL, service_id uuid NOT NULL,
            starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL,
            created_at timestamptz NOT NULL, confirmation_deadline timestamptz,
            price_kopecks bigint NOT NULL CHECK (price_kopecks >= 0),
            currency varchar NOT NULL CHECK (currency='RUB'),
            duration_minutes integer NOT NULL CHECK (duration_minutes > 0),
            status varchar NOT NULL CHECK (status IN ('pending','confirmed','expired')),
            version integer NOT NULL CHECK (version > 0),
            PRIMARY KEY(company_id,id),
            FOREIGN KEY(company_id,client_id) REFERENCES client(company_id,id),
            FOREIGN KEY(company_id,branch_id,staff_id,service_id)
                REFERENCES offering(company_id,branch_id,staff_id,service_id),
            CHECK (starts_at > created_at AND
                   ends_at = starts_at + duration_minutes * interval '1 minute'),
            CHECK ((status='confirmed' AND confirmation_deadline IS NULL) OR
                   (status IN ('pending','expired') AND confirmation_deadline IS NOT NULL AND
                    confirmation_deadline=least(starts_at, created_at + interval '2 hours')))
        )
    """)
    op.execute("""CREATE INDEX pending_due ON appointment(company_id,confirmation_deadline)
                  WHERE status='pending'""")
    if op.get_bind().scalar(text(
        "SELECT EXISTS(SELECT FROM pg_available_extensions WHERE name='btree_gist')"
    )):
        op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
        identity = "company_id WITH =, staff_id WITH ="
    else:
        # Минимальная сборка PostgreSQL. Замкнутые одноточечные диапазоны
        # пересекаются тогда и только тогда, когда UUID равны.
        op.execute("CREATE TYPE appointment_uuid_range AS RANGE (subtype=uuid)")
        identity = ", ".join(
            f"appointment_uuid_range({col},{col},'[]') WITH &&" for col in ("company_id", "staff_id")
        )
    op.execute(f"""
        ALTER TABLE appointment ADD CONSTRAINT appointment_overlap EXCLUDE USING gist
        ({identity}, tstzrange(starts_at,ends_at,'[)') WITH &&)
        WHERE (status IN ('pending','confirmed'))
    """)
    op.execute("""
        CREATE TABLE appointment_history (
            company_id uuid, appointment_id uuid, version integer,
            action varchar NOT NULL, actor uuid, occurred_at timestamptz NOT NULL,
            snapshot jsonb NOT NULL, PRIMARY KEY(company_id,appointment_id,version),
            FOREIGN KEY(company_id,appointment_id) REFERENCES appointment(company_id,id)
        )
    """)
    op.execute("""
        CREATE TABLE appointment_outbox (
            company_id uuid, appointment_id uuid, version integer, event varchar,
            PRIMARY KEY(company_id,appointment_id,version,event),
            FOREIGN KEY(company_id,appointment_id,version)
                REFERENCES appointment_history(company_id,appointment_id,version)
        )
    """)
    op.execute("""
        CREATE TABLE appointment_result (
            company_id uuid, subject uuid, operation varchar, key uuid,
            appointment_id uuid NOT NULL, fingerprint varchar NOT NULL, response jsonb NOT NULL,
            PRIMARY KEY(company_id,subject,operation,key),
            FOREIGN KEY(company_id,appointment_id) REFERENCES appointment(company_id,id)
        )
    """)
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_only ON {table}
            USING (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
            WITH CHECK (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
        """)
        op.execute(f"GRANT SELECT, INSERT ON {table} TO salon_app")
    op.execute("GRANT UPDATE(status,version,confirmation_deadline) ON appointment TO salon_app")


def downgrade():
    owns_range = op.get_bind().scalar(text("""
        SELECT pg_get_constraintdef(oid) LIKE '%appointment_uuid_range%'
        FROM pg_constraint WHERE conrelid='appointment'::regclass
        AND conname='appointment_overlap'
    """))
    for table in reversed(TABLES):
        op.drop_table(table)
    if owns_range:
        op.execute("DROP TYPE appointment_uuid_range")
