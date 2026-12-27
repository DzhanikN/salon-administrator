"""Добровольный кабинет и явная принадлежность визита."""

from alembic import op

revision = "0012"
down_revision = "0011"


def identity(online, manual):
    op.execute(f"""
        ALTER TABLE appointment DROP CONSTRAINT appointment_identity,
        ADD CONSTRAINT appointment_identity CHECK (
            (source='online' AND client_id IS NOT NULL AND ({online})
             AND (client_name IS NULL OR length(btrim(client_name)) BETWEEN 1 AND 150)
             AND unverified_contact IS NULL)
            OR
            (source='manual' AND client_id IS NULL AND guest_digest IS NULL {manual}
             AND client_name IS NOT NULL AND length(btrim(client_name)) BETWEEN 1 AND 150
             AND (version > 1 OR status='confirmed'))
        )
    """)


def upgrade():
    op.execute("""
        ALTER TABLE guest_challenge DROP CONSTRAINT guest_challenge_purpose_check,
        ADD CONSTRAINT guest_challenge_purpose_check CHECK (
            purpose IN ('booking','account') OR purpose ~ '^claim:[0-9a-f-]{36}$')
    """)
    op.execute("""
        CREATE TABLE client_account (
            company_id uuid, client_id uuid, created_at timestamptz NOT NULL,
            PRIMARY KEY(company_id,client_id),
            FOREIGN KEY(company_id,client_id) REFERENCES client(company_id,id)
        )
    """)
    op.execute("""
        CREATE TABLE account_session (
            company_id uuid, digest varchar, client_id uuid NOT NULL,
            expires_at timestamptz NOT NULL, revoked boolean NOT NULL DEFAULT false,
            PRIMARY KEY(company_id,digest),
            FOREIGN KEY(company_id,client_id) REFERENCES client_account(company_id,client_id)
        )
    """)
    for table in ("client_account", "account_session"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_only ON {table}
            USING (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
            WITH CHECK (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
        """)
        op.execute(f"GRANT SELECT, INSERT ON {table} TO salon_app")
    op.execute("GRANT UPDATE(revoked) ON account_session TO salon_app")
    op.execute("""
        ALTER TABLE appointment ADD COLUMN account_id uuid,
        ADD FOREIGN KEY(company_id,account_id) REFERENCES client_account(company_id,client_id),
        ADD CHECK (account_id IS NULL OR (client_id IS NOT NULL AND account_id=client_id))
    """)
    identity("guest_digest IS NOT NULL OR account_id IS NOT NULL", "AND account_id IS NULL")
    op.execute("GRANT UPDATE(account_id) ON appointment TO salon_app")
    op.execute("""CREATE INDEX account_visits ON appointment(company_id,account_id,starts_at,id)
                  WHERE account_id IS NOT NULL""")


def downgrade():
    # Владелец без BYPASSRLS должен видеть все компании до DROP. DDL транзакционный.
    op.execute("ALTER TABLE client_account NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM client_account) THEN
                RAISE EXCEPTION 'Cannot remove existing client accounts';
            END IF;
        END $$
    """)
    identity("guest_digest IS NOT NULL", "")
    op.execute("ALTER TABLE appointment DROP COLUMN account_id")
    op.drop_table("account_session")
    op.drop_table("client_account")
    op.execute("ALTER TABLE guest_challenge NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM guest_challenge WHERE purpose <> 'booking'")
    op.execute("ALTER TABLE guest_challenge FORCE ROW LEVEL SECURITY")
    op.execute("""
        ALTER TABLE guest_challenge DROP CONSTRAINT guest_challenge_purpose_check,
        ADD CONSTRAINT guest_challenge_purpose_check CHECK (purpose='booking')
    """)
