#!/usr/bin/env bash
# Только новый изолированный проект. Ключи должны быть получены из независимого хранилища.
set -euo pipefail
umask 077
: "${STATE:?}" "${IDENTITY:?}" "${RELEASE:?}" "${BASE_DOMAIN:?}" "${COMPOSE_PROJECT_NAME:?}"
[[ $COMPOSE_PROJECT_NAME =~ ^drill-[a-z0-9-]+$ && $ISOLATED == true && $BIND_IP == 127.0.0.1 ]]
dc() { docker compose -f compose.production.yaml "$@"; }
archive=$(realpath "$1")
manifest=$(age -d -i "$IDENTITY" "$archive/manifest.age")
read -r stamp version release domain <<< "$manifest"
[[ "$version" == 0021 && "$release" == "$RELEASE" && "$domain" == "$BASE_DOMAIN" ]]
expected=$(printf '%s\n' "$manifest" | tail -n +2)
actual=$(
    (cd "$archive" && sha256sum db.age vault.age)
    (cd "$STATE" && sha256sum vault delivery otp totp)
)
[[ "$expected" == "$actual" ]]
# Не переиспользуем даже остановленный стенд.
existing=$(dc ps -aq)
volumes=$(docker volume ls -q --filter "name=^${COMPOSE_PROJECT_NAME}_")
[[ -z $existing && -z $volumes ]]
dc up --wait -d db
empty=$(dc exec -T db psql -XAtq -U postgres -d salon -c "SELECT count(*) FROM pg_tables WHERE schemaname='public'")
[[ "$empty" == 0 ]]
age -d -i "$IDENTITY" "$archive/db.age" |
    dc exec -T db pg_restore --no-owner --single-transaction -U salon_migrator -d salon 2>/dev/null
dc exec -T db psql -Xq -v ON_ERROR_STOP=1 -U salon_migrator -d salon < scripts/recovery.sql
age -d -i "$IDENTITY" "$archive/vault.age" | dc run -T --rm --no-deps restore-vault
dc run -T --rm --no-deps migrate check
dc run -T --rm --no-deps inspect-vault
dc exec -T db psql -Xq -v ON_ERROR_STOP=1 -U postgres -d salon < deploy/metrics.sql
echo "Снимок $stamp восстановлен. Вход и отправка выключены."
