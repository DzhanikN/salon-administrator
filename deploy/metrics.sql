-- Администратор выделенного кластера, после миграций либо восстановления.
BEGIN;
CREATE SCHEMA IF NOT EXISTS telemetry;
REVOKE ALL ON SCHEMA telemetry FROM PUBLIC;
GRANT USAGE ON SCHEMA telemetry TO salon_monitor, salon_counts;
GRANT SELECT (state,due_at) ON public.contact_delivery TO salon_counts;
GRANT SELECT (phase,due_at) ON public.bot_reply TO salon_counts;
GRANT SELECT (starts,ticket,until,resume_after) ON public.bot_rate TO salon_counts;

CREATE OR REPLACE FUNCTION telemetry.snapshot() RETURNS jsonb
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
SET row_security = off AS $$
WITH jobs AS (
    SELECT 'contact' AS queue,state,due_at FROM public.contact_delivery
    UNION ALL SELECT 'bot',phase,due_at FROM public.bot_reply
), totals AS (
    SELECT queue,
           count(*) FILTER (WHERE state IN ('ready','sending','leased')) AS pending,
           greatest(0,extract(epoch FROM statement_timestamp() -
               min(due_at) FILTER (WHERE state IN ('ready','sending','leased'))))::bigint AS age,
           count(*) FILTER (WHERE state='uncertain') AS uncertain,
           count(*) FILTER (WHERE state='failed') AS failed,
           count(*) FILTER (WHERE state='limited') AS limited
    FROM jobs GROUP BY queue
), guards AS (
    SELECT resume_after,starts[array_upper(starts,1)] AS started
      FROM public.bot_rate WHERE ticket IS NOT NULL AND until='infinity'
), ages AS (
    SELECT resume_after, CASE WHEN isfinite(started) AND started<=statement_timestamp()
        THEN floor(extract(epoch FROM statement_timestamp()-started))::bigint END AS age
    FROM guards
)
SELECT jsonb_build_object(
    'queues', (SELECT jsonb_object_agg(q,jsonb_build_object(
        'pending',coalesce(pending,0),'age',coalesce(age,0),'uncertain',coalesce(uncertain,0),
        'failed',coalesce(failed,0),'limited',coalesce(limited,0)))
        FROM (VALUES ('contact'),('bot')) AS names(q) LEFT JOIN totals ON q=queue),
    'paused',count(*) FILTER (WHERE resume_after IS NOT NULL),
    'unknown',count(*) FILTER (WHERE resume_after IS NULL AND age IS NULL),
    'stale',count(*) FILTER (WHERE resume_after IS NULL AND age>=300),
    'oldest',coalesce(max(age) FILTER (WHERE resume_after IS NULL),0)
) FROM ages
$$;
ALTER FUNCTION telemetry.snapshot() OWNER TO salon_counts;
REVOKE ALL ON FUNCTION telemetry.snapshot() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION telemetry.snapshot() TO salon_monitor;
COMMIT;
