"""Подключения и квитанции доставки."""

from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade():
    op.execute("""
        CREATE TABLE bot_connection (
            id uuid PRIMARY KEY, company_id uuid NOT NULL REFERENCES company(id),
            channel varchar NOT NULL, bot_id bigint NOT NULL, secret_ref uuid NOT NULL,
            version integer NOT NULL,
            CHECK(channel IN ('telegram','max') AND version > 0 AND bot_id > 0),
            UNIQUE(company_id, channel), UNIQUE(channel, bot_id), UNIQUE(company_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE bot_receipt (
            company_id uuid, connection_id uuid, event_id varchar,
            PRIMARY KEY(company_id, connection_id, event_id),
            FOREIGN KEY(company_id, connection_id)
                REFERENCES bot_connection(company_id, id) ON DELETE CASCADE
        )
    """)
    for table in ("bot_connection", "bot_receipt"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_only ON {table}
            USING (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
            WITH CHECK (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
        """)
        op.execute(f"GRANT SELECT, INSERT ON {table} TO salon_app")
    op.execute("GRANT UPDATE(secret_ref, version), DELETE ON bot_connection TO salon_app")
    op.execute("CREATE POLICY lookup ON bot_connection FOR SELECT TO CURRENT_USER USING (true)")
    op.execute("""
        CREATE FUNCTION public.resolve_bot(hook uuid) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $$
            SELECT b.company_id FROM public.bot_connection b
            JOIN public.company c ON b.company_id=c.id
            WHERE b.id=hook AND c.state='active'
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.resolve_bot(uuid) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.resolve_bot(uuid) TO salon_app")


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM bot_connection) THEN
                RAISE EXCEPTION 'Disconnect bots before downgrade';
            END IF;
        END $$
    """)
    op.execute("DROP FUNCTION public.resolve_bot(uuid)")
    op.drop_table("bot_receipt")
    op.drop_table("bot_connection")
