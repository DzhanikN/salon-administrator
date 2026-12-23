"""Владельцы, подтверждение email, сессии и пробный период."""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE registration (
            digest varchar PRIMARY KEY, email varchar NOT NULL, expires_at timestamptz NOT NULL,
            used_at timestamptz, company_id uuid REFERENCES company(id),
            key_hash varchar, fingerprint varchar
        )
    """)
    op.execute("CREATE UNIQUE INDEX pending_email ON registration(email) WHERE used_at IS NULL")
    op.execute("""
        CREATE TABLE auth_attempt (
            bucket varchar PRIMARY KEY, until timestamptz NOT NULL, count integer NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE member (
            company_id uuid REFERENCES company(id), id uuid, email varchar NOT NULL,
            verified_at timestamptz NOT NULL, password_hash varchar NOT NULL,
            role varchar NOT NULL, active boolean NOT NULL,
            reset_digest varchar UNIQUE, reset_until timestamptz,
            PRIMARY KEY (company_id, id), UNIQUE (company_id, email)
        )
    """)
    op.execute("""
        CREATE TABLE login_session (
            company_id uuid, digest varchar, member_id uuid NOT NULL,
            expires_at timestamptz NOT NULL, revoked_at timestamptz,
            PRIMARY KEY (company_id, digest),
            FOREIGN KEY (company_id, member_id) REFERENCES member(company_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE plan_version (
            code varchar PRIMARY KEY,
            trial_days integer DEFAULT 30 NOT NULL CHECK (trial_days BETWEEN 1 AND 3650)
        )
    """)
    op.execute("INSERT INTO plan_version(code) VALUES ('default')")
    op.execute("""
        CREATE TABLE trial (
            company_id uuid PRIMARY KEY REFERENCES company(id),
            plan varchar NOT NULL REFERENCES plan_version(code),
            starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL,
            CHECK (ends_at > starts_at)
        )
    """)
    op.execute("""
        CREATE TABLE owner_event (
            id uuid PRIMARY KEY, company_id uuid NOT NULL, member_id uuid NOT NULL,
            action varchar NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, member_id) REFERENCES member(company_id, id)
        )
    """)
    for table in ("member", "login_session", "trial", "owner_event"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_only ON {table}
            USING (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
            WITH CHECK (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
        """)
    op.execute("GRANT SELECT, INSERT, UPDATE ON registration, auth_attempt, member, login_session TO salon_app")
    op.execute("GRANT SELECT ON plan_version TO salon_app")
    op.execute("GRANT SELECT, INSERT ON trial TO salon_app")
    op.execute("GRANT INSERT ON owner_event TO salon_app")
    op.execute("GRANT INSERT (id, slug, state) ON company TO salon_app")
    op.execute("""
        CREATE FUNCTION public.slug_available(requested_slug text) RETURNS boolean
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $$
            SELECT NOT EXISTS (SELECT FROM public.company WHERE slug = requested_slug)
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.slug_available(text) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.slug_available(text) TO salon_app")


def downgrade() -> None:
    op.execute("DROP FUNCTION public.slug_available(text)")
    op.execute("REVOKE INSERT (id, slug, state) ON company FROM salon_app")
    for table in ("owner_event", "trial", "plan_version", "login_session", "member",
                  "auth_attempt", "registration"):
        op.drop_table(table)
