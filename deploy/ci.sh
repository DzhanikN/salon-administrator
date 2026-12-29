#!/usr/bin/env bash
set -euo pipefail
export STATE="$RUNNER_TEMP/salon" BASE_DOMAIN=salon.test RELEASE="$GITHUB_SHA"
export BIND_IP=127.0.0.1 ISOLATED=true COMPOSE_PROJECT_NAME=salon-ci
dc() { docker compose -f compose.production.yaml "$@"; }
trap 'dc ps -a; dc logs --tail 8 scheduler monitor api migrate nginx' ERR
sudo python3 deploy/prepare.py "$STATE"
sudo chmod 711 "$STATE"
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 3 -subj '/CN=salon.test' \
    -addext 'subjectAltName=DNS:salon.test,DNS:*.salon.test' \
    -keyout "$STATE/tls/key.pem" -out "$STATE/tls/cert.pem" 2>/dev/null
sudo chown 10002:10002 "$STATE"/tls/{key,cert}.pem
export TEST_CA="$RUNNER_TEMP/ca.pem" CA_BUNDLE=/tmp/ca.pem
sudo cp "$STATE/tls/cert.pem" "$TEST_CA"
export PIN
PIN=$(openssl x509 -in "$TEST_CA" -pubkey -noout | openssl pkey -pubin -outform DER |
    openssl dgst -sha256 -binary | openssl base64)
echo '127.0.0.1 salon.test register.salon.test mint.salon.test iris.salon.test' | sudo tee -a /etc/hosts >/dev/null
python - <<'PY' | sudo tee "$STATE/channels" >/dev/null
import json
import secrets
print(json.dumps(dict(SMTP_USER="test", SMTP_FROM="test@example.org", SMTP_HOST="smtp.salon.test",
                      SMTP_PORT="2465", SMTP_PASSWORD=secrets.token_urlsafe())))
PY
dc config -q
dc build migrate
bash deploy/start.sh
dc ps
dc exec -T api id
dc exec -T nginx id
test "$(dc exec -T api id -u)" = 10001
test "$(dc exec -T nginx id -u)" = 10002
test "$(dc exec -T nginx id -g)" = 10002
test "$(dc exec -T api stat -c '%u %g %a' /run/salon)" = '10001 10002 750'
test "$(dc exec -T api stat -c '%u %g %a' /run/salon/api.sock)" = '10001 10002 660'
for service in scheduler monitor db; do
    mounts=$(docker inspect -f '{{range .Mounts}}{{println .Destination}}{{end}}' "$(dc ps -q "$service")")
    [[ "$mounts" != *"/run/salon"* ]]
done
dc exec -T --user 12000:12000 api python - <<'PY'
import socket
try:
    socket.socket(socket.AF_UNIX).connect("/run/salon/api.sock")
except PermissionError:
    print("OK outsider denied")
else:
    raise SystemExit(1)
PY

curl -fsS --noproxy '*' --cacert "$RUNNER_TEMP/ca.pem" --resolve register.salon.test:443:127.0.0.1 \
    https://register.salon.test/health/ready
dc run --rm --no-deps inspect-vault
sudo ln -s cert.pem "$STATE/tls/fullchain.pem"
sudo ln -s key.pem "$STATE/tls/privkey.pem"
sudo --preserve-env=STATE,RELEASE,BASE_DOMAIN,COMPOSE_PROJECT_NAME,ISOLATED,BIND_IP \
    env RENEWED_LINEAGE="$STATE/tls" bash deploy/tls.sh
dc exec -T scheduler sh -c 'cat > /tmp/ca.pem' < "$TEST_CA"
docker run -d --name smtp --network salon-ci_data --network-alias smtp.salon.test \
    --user 10002:10002 --cap-drop ALL --read-only --tmpfs /tmp \
    -v "$STATE/tls:/tls:ro" -v "$PWD/deploy/ci_smtp.py:/fake.py:ro" \
    --entrypoint python "salon-backend:$RELEASE" /fake.py
SSL_CERT_FILE="$TEST_CA" python deploy/watch.py --external
python -m deploy.ci_https
state() { dc exec -T api python - "$1" < deploy/ci_state.py; }
before=$(state seed)
test "${#before}" = 64
dc exec -T api python - <<'PY'
import socket
sock = socket.socket(socket.AF_UNIX)
sock.connect("/run/salon/api.sock")
sock.sendall(b"GET /health/live HTTP/1.1\r\nHost: mint.salon.test\r\nConnection: close\r\n\r\n")
assert sock.recv(256).startswith(b"HTTP/1.1 400")
PY
if dc run -T --rm --no-deps -e APP_ENV=test scheduler; then exit 1; fi
dc exec -T db psql -X -U postgres -d salon -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
INSERT INTO bot_rate(bucket,starts,until,ticket,resume_after) VALUES
    ('stale',ARRAY[now()-interval '6 minutes'],'infinity',gen_random_uuid(),NULL),
    ('unknown','{}','infinity',gen_random_uuid(),NULL),
    ('paused','{}','infinity',gen_random_uuid(),'infinity');
SET ROLE salon_monitor;
DO $$
DECLARE metrics jsonb := telemetry.snapshot();
BEGIN
 IF has_any_column_privilege('public.bot_reply','SELECT')
    OR has_any_column_privilege('public.contact_delivery','SELECT')
    OR has_any_column_privilege('public.bot_rate','SELECT')
    OR has_database_privilege(current_database(),'TEMP')
    OR NOT metrics @> '{"stale":1,"unknown":1,"paused":1,"queues":{"bot":{"uncertain":2,"pending":2}}}'
 THEN RAISE EXCEPTION 'monitor privilege or counts'; END IF;
END $$;
ROLLBACK;
SQL
dc stop monitor
sudo touch -d '5 minutes ago' "$STATE/metrics/current"
if sudo env STATE="$STATE" python3 deploy/watch.py --local > "$RUNNER_TEMP/alert"; then exit 1; fi
grep -F 'ALERT нет свежих данных' "$RUNNER_TEMP/alert"
dc stop db
test "$(curl --noproxy '*' -sS --cacert "$TEST_CA" -o /dev/null -w '%{http_code}' https://register.salon.test/health/ready)" = 503
dc up -d --wait db
curl --noproxy '*' -fsS --cacert "$TEST_CA" https://register.salon.test/health/ready
echo "OK database failure 503 and recovery"
dc stop nginx api scheduler
dc stop db
dc up --force-recreate -d --wait db
dc up --force-recreate -d --wait --no-deps api scheduler
dc up --force-recreate -d --wait --no-deps monitor nginx
sudo env STATE="$STATE" python3 deploy/watch.py --local > "$RUNNER_TEMP/recovered" || test "$?" = 1
grep -F 'ALERT bot.uncertain' "$RUNNER_TEMP/recovered"
test "$(state restart)" = "$before"
echo "OK persistent volumes, RLS, appointments, Vault and queues"
docker rm -f smtp
export IDENTITY="$RUNNER_TEMP/identity" RECIPIENTS="$RUNNER_TEMP/recipient"
age-keygen -o "$IDENTITY" 2>/dev/null
age-keygen -y "$IDENTITY" > "$RECIPIENTS"
admin() {
    sudo --preserve-env=STATE,RELEASE,BASE_DOMAIN,COMPOSE_PROJECT_NAME,ISOLATED,BIND_IP,RECIPIENTS,IDENTITY bash "$@"
}
admin deploy/backup.sh
source_dir="$STATE"
archive=$(sudo find "$STATE/backups" -name manifest.age -printf '%h')
export STATE="$RUNNER_TEMP/restore" COMPOSE_PROJECT_NAME=drill-ci
sudo python3 deploy/prepare.py "$STATE"
sudo chmod 711 "$STATE"
if admin deploy/restore.sh "$archive"; then exit 1; fi
test -z "$(dc ps -aq)"
echo "OK wrong key set rejected before creating containers"
for key in vault otp delivery totp; do sudo cp -p "$source_dir/$key" "$STATE/$key"; done
admin deploy/restore.sh "$archive"
dc up -d --wait --no-deps api scheduler
sleep 5
test "$(state restore)" = "$before"
echo "OK encrypted restore, RLS, appointments, Vault, uncertain not retried"
