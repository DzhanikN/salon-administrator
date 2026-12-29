#!/usr/bin/env bash
# Выполнять на хосте с root-доступом. После копии писатели остаются остановленными.
set -euo pipefail
umask 077
dc() { docker compose -f compose.production.yaml "$@"; }
: "${STATE:?}" "${RECIPIENTS:?}" "${RELEASE:?}"
test -s "$RECIPIENTS"
exec 9>"$STATE/backup.lock"
flock -n 9
stamp=$(date -u +%Y%m%dT%H%M%SZ)
dir="$STATE/backups/$stamp"
mkdir "$dir"
dc stop nginx api scheduler monitor
test "$(dc ps --status running --services)" = db
dc run -T --rm --no-deps inspect-vault
sql() { dc exec -T db psql -XAtq -v ON_ERROR_STOP=1 -U postgres -d salon -c "$1"; }
test "$(sql "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'")" = 0
version=$(sql 'SELECT version_num FROM alembic_version')
test "$version" = 0021
dc exec -T db pg_dump -U postgres -d salon -Fc --exclude-schema=telemetry 2>/dev/null |
    age -R "$RECIPIENTS" > "$dir/db.age"
dc run -T --rm --no-deps --entrypoint tar inspect-vault -C /vault -cf - . |
    age -R "$RECIPIENTS" > "$dir/vault.age"
{
    printf '%s %s %s %s\n' "$stamp" "$version" "$RELEASE" "$BASE_DOMAIN"
    (cd "$dir" && sha256sum db.age vault.age)
    (cd "$STATE" && sha256sum vault delivery otp totp)
} | age -R "$RECIPIENTS" > "$dir/pending"
mv "$dir/pending" "$dir/manifest.age"
echo "Комплект $stamp готов. Запись остановлена."
