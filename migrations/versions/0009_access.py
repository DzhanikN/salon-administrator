"""Членство персонала, приглашения и область доступа."""

from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade():
    op.execute("""
        ALTER TABLE member
            ALTER verified_at DROP NOT NULL, ALTER password_hash DROP NOT NULL,
            ADD staff_id uuid, ADD invite_digest varchar UNIQUE, ADD invite_until timestamptz,
            ADD FOREIGN KEY (company_id, staff_id) REFERENCES staff(company_id, id),
            ADD CONSTRAINT member_role CHECK (role IN ('owner','branch_manager','staff')
                AND (role = 'staff') = (staff_id IS NOT NULL)),
            ADD CONSTRAINT member_verified CHECK (NOT active OR (verified_at IS NOT NULL
                AND password_hash IS NOT NULL AND invite_digest IS NULL))
    """)
    op.execute("""CREATE UNIQUE INDEX one_staff_account ON member(company_id, staff_id)
                  WHERE active OR invite_digest IS NOT NULL""")
    op.execute("""
        CREATE TABLE member_branch (
            company_id uuid, member_id uuid, branch_id uuid,
            PRIMARY KEY (company_id, member_id, branch_id),
            FOREIGN KEY (company_id, member_id) REFERENCES member(company_id, id),
            FOREIGN KEY (company_id, branch_id) REFERENCES branch(company_id, id)
        )
    """)
    op.execute("ALTER TABLE member_branch ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE member_branch FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY tenant_only ON member_branch
        USING (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
        WITH CHECK (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
    """)
    op.execute("GRANT SELECT, INSERT, DELETE ON member_branch TO salon_app")


def downgrade():
    # Нельзя потерять привязку мастера или оставить действующие сессии без области.
    op.execute("ALTER TABLE member ADD CONSTRAINT owners_only CHECK (role = 'owner')")
    op.execute("DROP TABLE member_branch")
    op.execute("""
        ALTER TABLE member DROP CONSTRAINT owners_only, DROP CONSTRAINT member_role,
            DROP CONSTRAINT member_verified, DROP staff_id, DROP invite_digest, DROP invite_until,
            ALTER verified_at SET NOT NULL, ALTER password_hash SET NOT NULL
    """)
