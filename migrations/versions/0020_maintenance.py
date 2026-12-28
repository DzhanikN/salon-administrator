"""Ограниченные проходы обслуживания и письма владельцу."""

from alembic import op

revision = "0020"
down_revision = "0019"

TENANT = ("login_session", "account_session", "guest_session")
EXPIRY = dict.fromkeys((*TENANT, "platform_session"), "expires_at")
EXPIRY.update(dict.fromkeys(("auth_attempt", "platform_attempt", "bot_rate"), "until"))
INDEXES = {**EXPIRY, "delivery_bucket": "until"}
del INDEXES["bot_rate"]  # уже в 0019


def kind(warning):
    extra = ",'subscription'" if warning else ""
    op.execute(f"""
        ALTER TABLE public.contact_delivery DROP CONSTRAINT contact_delivery_kind_check,
        ADD CONSTRAINT contact_delivery_kind_check
        CHECK (kind IN ('register','reset','invite','otp'{extra}))
    """)


def slot(up):
    # Берём блокировку даже при конфликте, иначе очистка может удалить
    # существующее окно до SELECT FOR UPDATE в bot_slot из 0019.
    old = "ON CONFLICT DO NOTHING"
    new = "ON CONFLICT (bucket) DO UPDATE SET bucket=excluded.bucket"
    if not up:
        old, new = new, old
    op.execute(f"""
        DO $patch$
        DECLARE definition text := pg_get_functiondef('public.bot_slot(text,integer,integer)'::regprocedure);
        BEGIN
            IF position('{old}' in definition)=0 THEN RAISE EXCEPTION 'Unexpected bot_slot'; END IF;
            EXECUTE replace(definition, '{old}', '{new}');
        END $patch$
    """)


def upgrade():
    kind(True)
    slot(True)
    for table, field in INDEXES.items():
        op.create_index(f"ix_{table}_{field}", table, [field])
    op.execute("""
        CREATE INDEX contact_cleanup ON public.contact_delivery(expires_at)
            WHERE state IN ('ready','sending');
        CREATE TABLE public.recovery_boundary (
            id integer PRIMARY KEY CHECK(id=1), restored_at timestamptz NOT NULL
        );
        GRANT SELECT ON public.recovery_boundary TO salon_app;
        GRANT SELECT ON public.subscription_outbox TO salon_app;
        CREATE FUNCTION public.active_slugs(after_slug text) RETURNS SETOF varchar
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
            SELECT slug FROM public.company WHERE state='active' AND slug>after_slug
            ORDER BY slug LIMIT 32
        $$;
        REVOKE ALL ON FUNCTION public.active_slugs(text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION public.active_slugs(text) TO salon_app;
    """)
    for table in TENANT:
        op.execute(f"""CREATE POLICY purge_expired ON public.{table} TO CURRENT_USER
            USING (expires_at <= statement_timestamp()) WITH CHECK (false)""")
    deletes = []
    for table, field in EXPIRY.items():
        guard = (" AND NOT EXISTS (SELECT FROM unnest(starts) s "
                 "WHERE s > statement_timestamp()-interval '1 second')"
                 if table == "bot_rate" else "")
        deletes.append(f"""
            DELETE FROM public.{table} WHERE ctid IN (
                SELECT ctid FROM public.{table}
                WHERE {field} <= statement_timestamp(){guard}
                ORDER BY {field} LIMIT 100 FOR UPDATE SKIP LOCKED);
        """)
    op.execute(f"""
        CREATE FUNCTION public.clean_service() RETURNS void LANGUAGE sql SECURITY DEFINER
        SET search_path=pg_catalog AS $$
            {''.join(deletes)}
        $$;
        REVOKE ALL ON FUNCTION public.clean_service() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION public.clean_service() TO salon_app;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.clean_delivery() RETURNS void LANGUAGE sql SECURITY DEFINER
        SET search_path=pg_catalog AS $$
            UPDATE public.contact_delivery SET payload=NULL,
                state=CASE WHEN state='sending' THEN 'uncertain' ELSE 'cancelled' END
            WHERE id IN (SELECT id FROM public.contact_delivery
                WHERE (state='ready' AND expires_at<=statement_timestamp())
                   OR (state='sending' AND least(due_at,expires_at)<=statement_timestamp())
                ORDER BY expires_at LIMIT 100 FOR UPDATE SKIP LOCKED);
            DELETE FROM public.delivery_bucket WHERE bucket IN (
                SELECT bucket FROM public.delivery_bucket
                WHERE until<=statement_timestamp()-interval '1 minute'
                ORDER BY until LIMIT 100 FOR UPDATE SKIP LOCKED);
        $$
    """)


def downgrade():
    kind(False)  # CHECK остановит откат при наличии истории предупреждений.
    slot(False)
    for table, field in INDEXES.items():
        op.drop_index(f"ix_{table}_{field}", table_name=table)
    op.drop_index("contact_cleanup", table_name="contact_delivery")
    op.drop_table("recovery_boundary")
    op.execute("DROP FUNCTION public.clean_service(), public.active_slugs(text)")
    op.execute("REVOKE SELECT ON public.subscription_outbox FROM salon_app")
    for table in TENANT:
        op.execute(f"DROP POLICY purge_expired ON public.{table}")
    op.execute("""
        CREATE OR REPLACE FUNCTION public.clean_delivery() RETURNS void LANGUAGE sql SECURITY DEFINER
        SET search_path = pg_catalog AS $$
            UPDATE public.contact_delivery SET payload=NULL,
                state=CASE WHEN state='sending' THEN 'uncertain' ELSE 'cancelled' END
            WHERE (state='ready' AND expires_at<=statement_timestamp())
               OR (state='sending' AND least(due_at,expires_at)<=statement_timestamp());
            DELETE FROM public.delivery_bucket WHERE until<=statement_timestamp();
        $$
    """)
