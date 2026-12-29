#!/usr/bin/env bash
# Первый импорт и deploy-hook для Certbot. Вызывать из корня проекта.
set -euo pipefail
umask 077
: "${STATE:?}" "${BASE_DOMAIN:?}" "${RENEWED_LINEAGE:?}"
dir="$STATE/tls"
cert="$RENEWED_LINEAGE/fullchain.pem"
key="$RENEWED_LINEAGE/privkey.pem"
openssl x509 -in "$cert" -checkend 86400 -noout
for host in "$BASE_DOMAIN" "register.$BASE_DOMAIN" "platform.$BASE_DOMAIN"; do
    openssl x509 -in "$cert" -noout -checkhost "$host" | grep -q 'does match'
done
cmp <(openssl x509 -in "$cert" -pubkey -noout) <(openssl pkey -in "$key" -pubout)
install -m 0400 -o 10002 -g 10002 "$key" "$dir/new.key"
install -m 0444 -o 10002 -g 10002 "$cert" "$dir/new.cert"
mv "$dir/new.key" "$dir/key.pem"
mv "$dir/new.cert" "$dir/cert.pem"
dc() { docker compose -f compose.production.yaml "$@"; }
running=$(dc ps -q --status running nginx)
if [[ -n "$running" ]]; then
    dc exec -T nginx nginx -t -e /dev/null -c /tmp/nginx.conf
    dc kill -s HUP nginx
fi
