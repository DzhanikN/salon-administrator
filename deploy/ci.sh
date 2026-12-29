#!/usr/bin/env bash
set -euo pipefail
export STATE="$RUNNER_TEMP/salon" BASE_DOMAIN=salon.test RELEASE="$GITHUB_SHA"
export BIND_IP=127.0.0.1 ISOLATED=true COMPOSE_PROJECT_NAME=salon-ci
dc() { docker compose -f compose.production.yaml "$@"; }
trap 'dc ps -a; dc logs --tail 8 scheduler monitor api migrate nginx' ERR
sudo python3 deploy/prepare.py "$STATE"
sudo chmod 711 "$STATE"
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=salon.test' \
    -addext 'subjectAltName=DNS:salon.test,DNS:*.salon.test' \
    -keyout "$STATE/tls/key.pem" -out "$STATE/tls/cert.pem" 2>/dev/null
sudo chown 10002:10002 "$STATE"/tls/{key,cert}.pem
dc config -q
dc build migrate
bash deploy/start.sh
dc ps
dc exec -T api id
dc exec -T nginx id
dc exec -T api stat -c '%u %g %a' /run/salon /run/salon/api.sock
dc exec -T --user 12000:12000 api python - <<'PY'
import socket
try:
    socket.socket(socket.AF_UNIX).connect("/run/salon/api.sock")
except PermissionError:
    print("OK outsider denied")
else:
    raise SystemExit(1)
PY
sudo cp "$STATE/tls/cert.pem" "$RUNNER_TEMP/ca.pem"
curl -fsS --noproxy '*' --cacert "$RUNNER_TEMP/ca.pem" --resolve register.salon.test:443:127.0.0.1 \
    https://register.salon.test/health/ready
dc run --rm --no-deps inspect-vault
