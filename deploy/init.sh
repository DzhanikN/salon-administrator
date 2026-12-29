#!/bin/bash
# Выполняется только при initdb. Не печатать значения даже при ошибке SQL.
(
    set -eu
    export APP_PASSWORD="$(cat /run/secrets/app)"
    export PLATFORM_PASSWORD="$(cat /run/secrets/platform)"
    export MIGRATION_PASSWORD="$(cat /run/secrets/migration)"
    export MONITOR_PASSWORD="$(cat /run/secrets/monitor)"
    psql -X -q -v ON_ERROR_STOP=1 -U postgres -d salon 2>/dev/null <<'SQL'
BEGIN;
\i /init-roles.sql
\getenv owner_password MIGRATION_PASSWORD
\getenv monitor_password MONITOR_PASSWORD
CREATE ROLE salon_migrator LOGIN NOINHERIT PASSWORD :'owner_password';
ALTER DATABASE salon OWNER TO salon_migrator;
REVOKE CREATE, TEMP ON DATABASE salon FROM PUBLIC;
CREATE ROLE salon_monitor LOGIN NOINHERIT CONNECTION LIMIT 2 PASSWORD :'monitor_password';
CREATE ROLE salon_counts NOLOGIN BYPASSRLS;
COMMIT;
SQL
) || { echo 'Database bootstrap failed' >&2; exit 1; }
