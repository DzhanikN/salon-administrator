"""Проверка контакта и гостевой доступ."""

from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.execute("""
        CREATE TABLE client (
            company_id uuid REFERENCES company(id), id uuid, contact varchar NOT NULL,
            verified_at timestamptz NOT NULL, PRIMARY KEY(company_id,id),
            UNIQUE(company_id,contact)
        )
    """)
    op.execute("""
        CREATE TABLE guest_challenge (
            company_id uuid REFERENCES company(id), id uuid, contact varchar NOT NULL,
            purpose varchar NOT NULL CHECK (purpose='booking'), proof varchar NOT NULL,
            attempts integer NOT NULL CHECK (attempts BETWEEN 0 AND 5),
            expires_at timestamptz NOT NULL, PRIMARY KEY(company_id,id),
            UNIQUE(company_id,contact,purpose)
        )
    """)
    op.execute("""
        CREATE TABLE guest_session (
            company_id uuid, digest varchar, client_id uuid NOT NULL,
            expires_at timestamptz NOT NULL, revoked boolean NOT NULL,
            PRIMARY KEY(company_id,digest),
            FOREIGN KEY(company_id,client_id) REFERENCES client(company_id,id)
        )
    """)
    for table in ("client", "guest_challenge", "guest_session"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_only ON {table}
            USING (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
            WITH CHECK (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
        """)
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON {table} TO salon_app")


def downgrade():
    for table in ("guest_session", "guest_challenge", "client"):
        op.drop_table(table)
