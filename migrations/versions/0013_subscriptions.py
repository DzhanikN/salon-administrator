"""Роль платформы, тарифы, периоды и предупреждения."""

from alembic import op
from sqlalchemy import text

revision = "0013"
down_revision = "0012"


def upgrade():
    op.execute("""
        CREATE TABLE platform_admin (
            id uuid PRIMARY KEY, email varchar UNIQUE NOT NULL, password_hash varchar NOT NULL,
            seed varchar NOT NULL, last_step integer NOT NULL, active boolean NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE platform_session (
            digest varchar PRIMARY KEY, actor uuid NOT NULL REFERENCES platform_admin(id),
            expires_at timestamptz NOT NULL, revoked_at timestamptz
        )
    """)
    op.execute("""
        CREATE TABLE platform_attempt (
            bucket varchar PRIMARY KEY, until timestamptz NOT NULL, count integer NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE platform_audit (
            actor uuid REFERENCES platform_admin(id), key uuid, occurred_at timestamptz NOT NULL,
            action varchar NOT NULL, company_id uuid REFERENCES company(id), reason varchar,
            fingerprint varchar NOT NULL, result jsonb NOT NULL, PRIMARY KEY(actor,key),
            CHECK (company_id IS NULL OR (reason IS NOT NULL AND btrim(reason) <> ''))
        )
    """)
    op.execute("""
        CREATE TABLE tariff (
            code varchar, version integer CHECK (version > 0),
            price_kopecks bigint NOT NULL CHECK (price_kopecks >= 0),
            days integer NOT NULL CHECK (days BETWEEN 1 AND 3650),
            branch_limit integer NOT NULL CHECK (branch_limit >= 0),
            staff_limit integer NOT NULL CHECK (staff_limit >= 0),
            PRIMARY KEY(code,version)
        )
    """)
    identity = "company_id WITH ="
    if not op.get_bind().scalar(text("SELECT EXISTS(SELECT FROM pg_extension WHERE extname='btree_gist')")):
        identity = "appointment_uuid_range(company_id,company_id,'[]') WITH &&"
    op.execute(f"""
        CREATE TABLE subscription_period (
            company_id uuid REFERENCES trial(company_id), starts_at timestamptz,
            ends_at timestamptz NOT NULL, code varchar NOT NULL, version integer NOT NULL,
            PRIMARY KEY(company_id,starts_at), CHECK (ends_at > starts_at),
            FOREIGN KEY(code,version) REFERENCES tariff(code,version),
            EXCLUDE USING gist ({identity}, tstzrange(starts_at,ends_at,'[)') WITH &&)
        )
    """)
    op.execute("""
        CREATE TABLE subscription_outbox (
            company_id uuid REFERENCES trial(company_id), ends_at timestamptz,
            days integer CHECK (days IN (1,7)), due_at timestamptz NOT NULL,
            cancelled boolean NOT NULL DEFAULT false, PRIMARY KEY(company_id,ends_at,days),
            CHECK (due_at = ends_at - days * interval '24 hours')
        )
    """)
    # Существующие пробы сохраняют исходные границы. Не ставим просроченные сигналы.
    op.execute("ALTER TABLE trial NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        INSERT INTO subscription_outbox(company_id,ends_at,days,due_at)
        SELECT company_id,ends_at,d,ends_at - d * interval '24 hours'
        FROM trial CROSS JOIN (VALUES (7),(1)) thresholds(d)
        WHERE ends_at - d * interval '24 hours' >= greatest(starts_at,now())
    """)
    op.execute("ALTER TABLE trial FORCE ROW LEVEL SECURITY")
    for table in ("subscription_period", "subscription_outbox"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_only ON {table} TO salon_app
            USING (company_id = NULLIF(current_setting('app.company_id', true),'')::uuid)
        """)
        op.execute(f"CREATE POLICY platform_access ON {table} TO salon_platform USING (true)")
    op.execute("CREATE POLICY platform_read ON trial FOR SELECT TO salon_platform USING (true)")
    op.execute("GRANT SELECT ON tariff, subscription_period TO salon_app")
    op.execute("GRANT INSERT ON subscription_outbox TO salon_app")
    op.execute("GRANT USAGE ON SCHEMA public TO salon_platform")
    op.execute("GRANT SELECT(id,slug,state) ON company TO salon_platform")
    op.execute("GRANT SELECT ON trial TO salon_platform")
    op.execute("GRANT SELECT, UPDATE(last_step) ON platform_admin TO salon_platform")
    op.execute("GRANT SELECT, INSERT, UPDATE(revoked_at) ON platform_session TO salon_platform")
    op.execute("GRANT SELECT, INSERT, UPDATE ON platform_attempt TO salon_platform")
    op.execute("GRANT SELECT, INSERT ON platform_audit, tariff, subscription_period TO salon_platform")
    op.execute("GRANT SELECT, INSERT, UPDATE(cancelled) ON subscription_outbox TO salon_platform")


def downgrade():
    op.execute("REVOKE SELECT(id,slug,state) ON company FROM salon_platform")
    op.execute("REVOKE SELECT ON trial FROM salon_platform")
    op.execute("REVOKE USAGE ON SCHEMA public FROM salon_platform")
    op.execute("DROP POLICY platform_read ON trial")
    for table in ("subscription_outbox", "subscription_period", "tariff", "platform_audit",
                  "platform_attempt", "platform_session", "platform_admin"):
        op.drop_table(table)
