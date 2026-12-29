#!/usr/bin/env bash
set -euo pipefail
dc() { docker compose -f compose.production.yaml "$@"; }
dc up -d --wait db
dc run --rm --no-deps migrate
dc run --rm --no-deps inspect-vault
dc exec -T db psql -X -q -v ON_ERROR_STOP=1 -U postgres -d salon < deploy/metrics.sql
dc up -d --wait --wait-timeout 120 --no-deps api scheduler
dc up -d --wait --wait-timeout 90 --no-deps nginx monitor
