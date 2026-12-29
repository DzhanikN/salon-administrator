#!/usr/bin/env bash
# Только синтетическая CA в одноразовом runner. Проверяем сертификат на проводе.
set -euo pipefail
umask 077
dc() { docker compose -f compose.production.yaml "$@"; }
work="$RUNNER_TEMP/test-tls"
issue() {
    local dir="$work/$1"
    mkdir "$dir"
    openssl req -new -newkey rsa:2048 -nodes -subj '/CN=salon.test' \
        -keyout "$dir/privkey.pem" -out "$dir/req" 2>/dev/null
    cat > "$dir/extensions" <<EOF
subjectAltName=$2
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid
EOF
    openssl x509 -req -in "$dir/req" -days 3 -CA "$TEST_CA" -CAkey "$work/ca.key" \
        -extfile "$dir/extensions" -out "$dir/fullchain.pem" 2>/dev/null
}
rotate() {
    sudo --preserve-env=STATE,RELEASE,BASE_DOMAIN,COMPOSE_PROJECT_NAME,ISOLATED,BIND_IP \
        env RENEWED_LINEAGE="$work/$1" SSL_CERT_FILE="$TEST_CA" bash deploy/tls.sh
}
fingerprint() { openssl x509 -in "$1" -noout -fingerprint -sha256; }
check_https() {
    local expected host served
    expected=$(fingerprint "$work/$1/fullchain.pem")
    for host in salon.test register.salon.test; do
        served=$(openssl s_client -connect 127.0.0.1:443 -servername "$host" -verify_hostname "$host" \
            -verify_return_error -CAfile "$TEST_CA" </dev/null 2>/dev/null) ||
            { echo "TLS handshake failed ($1)"; exit 1; }
        test "$(fingerprint /dev/stdin <<< "$served")" = "$expected" ||
            { echo "TLS fingerprint mismatch ($1)"; exit 1; }
    done
    sudo env SSL_CERT_FILE="$TEST_CA" BASE_DOMAIN="$BASE_DOMAIN" python3 deploy/watch.py --external
}
restart_check() {
    dc restart nginx
    dc up -d --wait --no-deps nginx
    check_https "$1"
}
reject() {
    if rotate "$1"; then echo "Unexpected TLS success: $1"; exit 1; fi
    test "$(sudo readlink "$STATE/tls/current")" = "$good"
    check_https renewed
    restart_check renewed
    echo "OK TLS rejected $1, previous certificate live before and after restart"
}
both='DNS:salon.test,DNS:*.salon.test'
if [[ $1 == init ]]; then
    mkdir "$work"
    openssl req -x509 -newkey rsa:2048 -nodes -days 5 -subj '/CN=CI CA' \
        -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
        -addext 'subjectKeyIdentifier=hash' -keyout "$work/ca.key" -out "$TEST_CA" 2>/dev/null
    issue initial "$both"
    rotate initial
    exit 0
fi
check_https initial
issue renewed "$both"
test "$(fingerprint "$work/initial/fullchain.pem")" != "$(fingerprint "$work/renewed/fullchain.pem")"
rotate renewed
check_https renewed
restart_check renewed
echo 'OK new certificate served and retained after restart'
good=$(sudo readlink "$STATE/tls/current")
issue mismatch "$both"
cp "$work/initial/privkey.pem" "$work/mismatch/privkey.pem"
reject mismatch
issue no-wildcard 'DNS:salon.test,DNS:register.salon.test,DNS:platform.salon.test'
reject no-wildcard
issue no-apex 'DNS:*.salon.test'
reject no-apex
# При занятой блокировке даже допустимая предыдущая пара не должна примениться.
sudo --preserve-env=STATE,RELEASE,BASE_DOMAIN,COMPOSE_PROJECT_NAME,ISOLATED,BIND_IP flock "$STATE/tls.lock" \
    env RENEWED_LINEAGE="$work/initial" SSL_CERT_FILE="$TEST_CA" bash deploy/tls.sh && exit 1 || rc=$?
test "$rc" = 75
check_https renewed
echo 'OK parallel TLS import refused'
issue nginx-test "$both"
dc exec -T nginx sh -c 'echo "invalid_test_directive;" >> /tmp/nginx.conf'
if dc exec -T nginx nginx -t -e /dev/null -c /tmp/nginx.conf; then exit 1; fi
reject nginx-test

# Доводим смену до реального HUP и успешной HTTPS-пробы. Имитируем отказ
# атомарного rename на хосте, не добавляя переключателей отказа в production.
sudo --preserve-env=STATE,BASE_DOMAIN,RELEASE,COMPOSE_PROJECT_NAME,ISOLATED,BIND_IP \
    env SSL_CERT_FILE="$TEST_CA" flock "$STATE/tls.lock" python3 - "$work/initial" <<'PY'
import os
import sys
from pathlib import Path
from unittest.mock import patch
from deploy import tls

root = Path(os.environ["STATE"]) / "tls"
with patch.object(Path, "replace", side_effect=PermissionError) as commit:
    try:
        tls.apply(root, Path(sys.argv[1]), os.environ["BASE_DOMAIN"])
    except PermissionError:
        commit.assert_called_once_with(root / "current")
    else:
        raise AssertionError("Expected commit failure")
PY
test "$(sudo readlink "$STATE/tls/current")" = "$good"
check_https renewed
restart_check renewed
echo 'OK TLS rollback after live reload and restart'
