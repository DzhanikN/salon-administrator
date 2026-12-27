"""Согласие на доставку, интервалы компании и обработка bot_reply."""

from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade():
    op.execute("ALTER TABLE appointment ADD linked_at timestamptz")
    op.execute("GRANT UPDATE(linked_at) ON appointment TO salon_app")
    op.execute("""
        CREATE TABLE reminder_policy (
            company_id uuid PRIMARY KEY REFERENCES company(id) ON DELETE CASCADE,
            hours integer[] NOT NULL CHECK (cardinality(hours)<=8 AND 1<=ALL(hours)
                AND 720>=ALL(hours) AND array_position(hours,NULL) IS NULL),
            changed_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE notification_choice (
            company_id uuid, client_id uuid, connection_id uuid NOT NULL, user_id bigint NOT NULL,
            generation uuid NOT NULL, consent uuid NOT NULL, chosen_at timestamptz NOT NULL,
            PRIMARY KEY(company_id,client_id),
            FOREIGN KEY(company_id,client_id) REFERENCES client_account(company_id,client_id)
                ON DELETE CASCADE,
            FOREIGN KEY(company_id,connection_id,user_id)
                REFERENCES bot_dialog(company_id,connection_id,user_id) ON DELETE CASCADE
        )
    """)
    for table in ("reminder_policy", "notification_choice"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_only ON {table}
            USING (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
            WITH CHECK (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
        """)
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON {table} TO salon_app")
    op.execute("GRANT DELETE ON notification_choice TO salon_app")
    op.execute("""
        ALTER TABLE bot_reply
            ADD appointment_id uuid, ADD version integer, ADD hours integer,
            ADD consent uuid, ADD attempts integer NOT NULL DEFAULT 0,
            ADD phase varchar NOT NULL DEFAULT 'ready', ADD lease uuid,
            ADD due_at timestamptz NOT NULL DEFAULT clock_timestamp(), ADD error varchar,
            ADD CONSTRAINT reply_visit FOREIGN KEY(company_id,appointment_id,version)
                REFERENCES appointment_history(company_id,appointment_id,version) ON DELETE CASCADE,
            ADD CONSTRAINT reply_address CHECK (
                num_nonnulls(appointment_id,version,hours,consent) IN (0,4)
                AND (hours IS NULL OR hours BETWEEN 0 AND 720)),
            ADD CONSTRAINT reply_phase CHECK (phase IN
                ('ready','leased','sending','sent','failed','uncertain','cancelled')),
            ADD CONSTRAINT reply_once UNIQUE(company_id,appointment_id,version,hours)
    """)
    # Не рассылать старые тестовые диалоги после обновления.
    op.execute("ALTER TABLE bot_reply NO FORCE ROW LEVEL SECURITY")
    op.execute("UPDATE bot_reply SET phase=CASE WHEN sent THEN 'sent' ELSE 'cancelled' END")
    op.execute("ALTER TABLE bot_reply FORCE ROW LEVEL SECURITY")
    op.execute("CREATE INDEX reply_due ON bot_reply(company_id,phase,due_at,id)")
    op.execute("GRANT UPDATE(attempts,phase,lease,due_at,error) ON bot_reply TO salon_app")


def downgrade():
    op.drop_column("appointment", "linked_at")
    op.execute("ALTER TABLE bot_reply NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM bot_reply WHERE appointment_id IS NOT NULL OR payload ? 'callback_id'")
    op.execute("ALTER TABLE bot_reply FORCE ROW LEVEL SECURITY")
    op.execute("""
        ALTER TABLE bot_reply DROP COLUMN appointment_id, DROP COLUMN version, DROP COLUMN hours,
            DROP COLUMN consent, DROP COLUMN attempts, DROP COLUMN phase, DROP COLUMN lease,
            DROP COLUMN due_at, DROP COLUMN error
    """)
    op.drop_table("notification_choice")
    op.drop_table("reminder_policy")
