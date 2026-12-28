"""Ограничение паузы и защита вызова до фиксации результата."""
from alembic import op

revision = "0021"
down_revision = "0020"


def slot(up):
    changes = [
        ("OR pause < 0", "OR pause IS NULL OR pause NOT BETWEEN 0 AND 3600"),
        ("RETURN ceil(extract(epoch FROM blocked-t))::integer;",
         """IF NOT isfinite(blocked) THEN RETURN 2; END IF;
                RETURN least(3600,ceil(extract(epoch FROM blocked-t)))::integer;"""),
    ]
    for old, new in changes:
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
    slot(True)
    op.execute("""
        ALTER TABLE public.bot_rate ADD COLUMN ticket uuid, ADD COLUMN resume_after timestamptz;
        CREATE FUNCTION public.bot_begin(k text, claim uuid) RETURNS integer
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE delay integer;
        BEGIN
            IF claim IS NULL THEN RAISE EXCEPTION 'missing ticket'; END IF;
            delay := public.bot_slot(k,25,0);
            IF delay=0 THEN
                UPDATE public.bot_rate SET ticket=claim, until='infinity' WHERE bucket=k;
            END IF;
            RETURN delay;
        END $$;

        CREATE FUNCTION public.bot_finish(k text, claim uuid, pause integer, hold bigint)
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN
            IF pause IS NULL OR pause NOT BETWEEN 0 AND 3600
                OR (hold IS NOT NULL AND (hold<=3600 OR pause<>0)) THEN
                RAISE EXCEPTION 'invalid pause';
            END IF;
            UPDATE public.bot_rate SET
                ticket=CASE WHEN hold IS NOT NULL THEN claim END,
                until=CASE WHEN hold IS NULL THEN clock_timestamp()+make_interval(secs=>pause)
                           ELSE 'infinity'::timestamptz END,
                resume_after=CASE WHEN hold>=1000000000000 THEN 'infinity'::timestamptz
                                  ELSE clock_timestamp()+make_interval(secs=>hold) END
            WHERE bucket=k AND ticket=claim AND resume_after IS NULL;
        END $$;
        REVOKE ALL ON FUNCTION public.bot_begin(text,uuid), public.bot_finish(text,uuid,integer,bigint)
            FROM PUBLIC, salon_platform;
        GRANT EXECUTE ON FUNCTION public.bot_begin(text,uuid), public.bot_finish(text,uuid,integer,bigint)
            TO salon_app;
    """)


def downgrade():
    op.execute("""
        LOCK TABLE public.bot_rate IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM public.bot_rate WHERE ticket IS NOT NULL) THEN
                RAISE EXCEPTION 'Unresolved bot calls';
            END IF;
        END $$;
        DROP FUNCTION public.bot_begin(text,uuid), public.bot_finish(text,uuid,integer,bigint);
        ALTER TABLE public.bot_rate DROP COLUMN ticket, DROP COLUMN resume_after;
    """)
    slot(False)
