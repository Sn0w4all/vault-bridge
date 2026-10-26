#!/usr/bin/env bash
# Run on the VPS: rebuild + restart, keep the previous image for rollback.
set -euo pipefail
cd "$(dirname "$0")/.."

ts() { date -u +%FT%TZ; }

docker image tag vault-bridge-bridge:latest vault-bridge-bridge:prev 2>/dev/null || true

echo "$(ts) building + starting…"
docker compose -p vault-bridge up -d --build

sleep 5
echo "--- recent logs ---"
docker compose -p vault-bridge logs --tail 20 bridge

bash ops/notify.sh "✅ vault-bridge: new version deployed." || true
echo "$(ts) done. Rollback if needed: ops/rollback.sh"
