#!/usr/bin/env bash
# Run on the VPS: rebuild + restart, keep the previous image for rollback.
set -euo pipefail
cd "$(dirname "$0")/.."

ts() { date -u +%FT%TZ; }

docker image tag vault-bridge-bridge:latest vault-bridge-bridge:prev 2>/dev/null || true

# The web starts once ops/web-setup.sh has put its password into .env.
profiles=()
grep -q '^WEB_PASSWORD_HASH=.' .env && profiles=(--profile web)

echo "$(ts) building + starting…"
docker compose -p vault-bridge ${profiles[@]+"${profiles[@]}"} up -d --build
# The web runs the image just built, but compose recreates only what it built itself.
if [ ${#profiles[@]} -gt 0 ]; then
  docker compose -p vault-bridge ${profiles[@]+"${profiles[@]}"} up -d --no-deps --force-recreate web
fi

sleep 5
echo "--- recent logs ---"
docker compose -p vault-bridge logs --tail 20 bridge

bash ops/notify.sh "✅ vault-bridge: new version deployed." || true
echo "$(ts) done. Rollback if needed: ops/rollback.sh"
