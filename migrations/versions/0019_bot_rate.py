"""Скользящее окно запросов к API ботов."""

from alembic import op

revision = "0019"
down_revision = "0018"


def upgrade():
    op.execute("""
        CREATE TABLE public.bot_rate (
            bucket varchar PRIMARY KEY,
            starts timestamptz[] NOT NULL,
            until timestamptz NOT NULL
        );
        CREATE INDEX ix_bot_rate_until ON public.bot_rate(until);
        REVOKE ALL ON public.bot_rate FROM PUBLIC, salon_app, salon_platform;
    """)
    op.execute("""
        CREATE FUNCTION public.bot_slot(k text, capacity integer, pause integer)
        RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            t timestamptz;
            blocked timestamptz;
            recent timestamptz[];
        BEGIN
            IF k !~ '^[0-9a-f]{64}$' OR capacity NOT IN (1,25,30) OR pause < 0 THEN
                RAISE EXCEPTION 'invalid rate parameters';
            END IF;
            INSERT INTO public.bot_rate VALUES(k, '{}', '-infinity')
                ON CONFLICT DO NOTHING;
            SELECT starts, until INTO STRICT recent, blocked
                FROM public.bot_rate WHERE bucket=k FOR UPDATE;
            t := clock_timestamp();
            IF pause > 0 THEN
                UPDATE public.bot_rate SET until=greatest(blocked,t+make_interval(secs=>pause))
                    WHERE bucket=k;
                RETURN 0;
            END IF;
            IF blocked > t THEN
                RETURN ceil(extract(epoch FROM blocked-t))::integer;
            END IF;
            recent := ARRAY(SELECT s FROM unnest(recent) s WHERE s > t-interval '1 second');
            IF cardinality(recent) >= capacity THEN
                RETURN 1;
            END IF;
            UPDATE public.bot_rate SET starts=array_append(recent,t), until=t WHERE bucket=k;
            RETURN 0;
        END $$;
        REVOKE ALL ON FUNCTION public.bot_slot(text,integer,integer) FROM PUBLIC, salon_platform;
        GRANT EXECUTE ON FUNCTION public.bot_slot(text,integer,integer) TO salon_app;
    """)


def downgrade():
    op.execute("DROP FUNCTION public.bot_slot(text,integer,integer)")
    op.execute("DROP TABLE public.bot_rate")
