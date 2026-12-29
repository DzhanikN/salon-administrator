#!/usr/bin/env bash
# Первый импорт и deploy-hook для Certbot. Вызывать из корня проекта.
set -euo pipefail
umask 077
: "${STATE:?}" "${BASE_DOMAIN:?}" "${RENEWED_LINEAGE:?}"
exec 9>"$STATE/tls.lock"
flock -n -E 75 9 || { echo "Не удалось получить блокировку TLS" >&2; exit 75; }
exec python3 deploy/tls.py
