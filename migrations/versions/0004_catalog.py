"""Каталог, привязки сотрудников к филиалам и индивидуальные цены."""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

ITEM = """
    company_id uuid REFERENCES company(id), id uuid, active boolean NOT NULL,
    creation_key uuid, fingerprint varchar,
    PRIMARY KEY (company_id, id), UNIQUE (company_id, creation_key)
"""


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE branch (
            {ITEM}, name varchar NOT NULL, address varchar NOT NULL,
            phone varchar, email varchar, timezone varchar
        )
    """)
    op.execute(f"CREATE TABLE staff ({ITEM}, name varchar NOT NULL, description varchar)")
    op.execute(f"""
        CREATE TABLE service (
            {ITEM}, name varchar NOT NULL, description varchar,
            base_price_kopecks bigint NOT NULL CHECK (base_price_kopecks >= 0),
            duration_minutes integer NOT NULL CHECK (duration_minutes > 0)
        )
    """)
    op.execute("""
        CREATE TABLE staff_branch (
            company_id uuid, staff_id uuid, branch_id uuid, active boolean NOT NULL,
            PRIMARY KEY (company_id, staff_id, branch_id),
            FOREIGN KEY (company_id, staff_id) REFERENCES staff(company_id, id),
            FOREIGN KEY (company_id, branch_id) REFERENCES branch(company_id, id)
        )
    """)
    op.execute(f"""
        CREATE TABLE offering (
            {ITEM}, branch_id uuid NOT NULL, staff_id uuid NOT NULL, service_id uuid NOT NULL,
            price_override_kopecks bigint CHECK (price_override_kopecks >= 0),
            CONSTRAINT offering_tuple UNIQUE (company_id, branch_id, staff_id, service_id),
            UNIQUE (company_id, id, staff_id),
            FOREIGN KEY (company_id, staff_id, branch_id)
                REFERENCES staff_branch(company_id, staff_id, branch_id),
            FOREIGN KEY (company_id, service_id) REFERENCES service(company_id, id)
        )
    """)
    for table in ("branch", "staff", "service", "staff_branch", "offering"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_only ON {table}
            USING (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
            WITH CHECK (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
        """)
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON {table} TO salon_app")


def downgrade() -> None:
    for table in ("offering", "staff_branch", "service", "staff", "branch"):
        op.drop_table(table)
