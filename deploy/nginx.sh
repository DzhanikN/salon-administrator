#!/bin/sh
set -eu
case "$BASE_DOMAIN" in
  ''|*[!a-z0-9.-]*) exit 1;;
esac
# Один include фиксирует версию обоих файлов даже при смене current.
cp "/tls/${2:-current}/pair.conf" /tmp/tls.next
mv /tmp/tls.next /tmp/tls.conf
if [ "${1:-}" = select ]; then exit 0; fi
pattern=$(printf '%s' "$BASE_DOMAIN" | sed 's/\./[.]/g')
sed -e "s/salon\[\.\]test/$pattern/g" -e "s/salon\.test/$BASE_DOMAIN/g" \
    -e 's@/run/salon/@/tmp/@g' -e 's@/tmp/api.sock@/run/salon/api.sock@g' \
    -e 's@ssl_certificate /tmp/cert.pem;@include /tmp/tls.conf;@' \
    -e '/ssl_certificate_key /d' \
    -e 's/listen 443/listen 8443/' /template.conf >/tmp/nginx.conf
nginx -t -e /dev/null -c /tmp/nginx.conf
if [ "${1:-}" = check ]; then exit 0; fi
exec nginx -e /dev/null -c /tmp/nginx.conf -g 'daemon off;'
