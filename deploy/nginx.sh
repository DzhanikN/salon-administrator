#!/bin/sh
set -eu
case "$BASE_DOMAIN" in
  ''|*[!a-z0-9.-]*) exit 1;;
esac
pattern=$(printf '%s' "$BASE_DOMAIN" | sed 's/\./[.]/g')
sed -e "s/salon\[\.\]test/$pattern/g" -e "s/salon\.test/$BASE_DOMAIN/g" \
    -e 's@/run/salon/@/tmp/@g' -e 's@/tmp/api.sock@/run/salon/api.sock@g' \
    -e 's@/tmp/cert.pem@/tls/cert.pem@g' -e 's@/tmp/key.pem@/tls/key.pem@g' \
    -e 's/listen 443/listen 8443/' /template.conf >/tmp/nginx.conf
nginx -t -e /dev/null -c /tmp/nginx.conf
exec nginx -e /dev/null -c /tmp/nginx.conf -g 'daemon off;'
