"""Шаг старта, регулярные смены и исключения календаря."""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE company_profile ADD COLUMN slot_step_minutes integer NOT NULL
        DEFAULT 15 CHECK (slot_step_minutes BETWEEN 1 AND 1440)
    """)
    op.execute("""
        CREATE TABLE calendar_rule (
            company_id uuid, id uuid, staff_id uuid NOT NULL, branch_id uuid,
            kind varchar NOT NULL, weekday integer,
            valid_from date NOT NULL, valid_until date NOT NULL,
            local_start time, local_end time,
            PRIMARY KEY (company_id, id),
            FOREIGN KEY (company_id, staff_id) REFERENCES staff(company_id, id),
            FOREIGN KEY (company_id, staff_id, branch_id)
                REFERENCES staff_branch(company_id, staff_id, branch_id),
            CHECK (valid_from <= valid_until),
            CHECK ((kind = 'regular' AND weekday IS NOT NULL AND weekday BETWEEN 1 AND 7)
                   OR (kind <> 'regular' AND weekday IS NULL)),
            CHECK ((kind IN ('regular','extra','break') AND branch_id IS NOT NULL
                    AND local_start IS NOT NULL AND local_end IS NOT NULL AND local_start <> local_end)
                   OR (kind IN ('day_off','vacation','sick_leave')
                       AND local_start IS NULL AND local_end IS NULL)),
            CHECK (kind NOT IN ('vacation','sick_leave') OR branch_id IS NULL),
            CHECK (kind NOT IN ('extra','break') OR valid_from = valid_until)
        )
    """)
    op.execute("CREATE INDEX calendar_by_staff ON calendar_rule(company_id, staff_id, valid_from, valid_until)")
    op.execute("ALTER TABLE calendar_rule ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE calendar_rule FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY tenant_only ON calendar_rule
        USING (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
        WITH CHECK (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
    """)
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON calendar_rule TO salon_app")


def downgrade() -> None:
    op.drop_table("calendar_rule")
    op.drop_column("company_profile", "slot_step_minutes")
