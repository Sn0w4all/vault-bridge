#!/usr/bin/env bash
# Run on the VPS: rebuild + restart, keep the previous image for rollback.
set -euo pipefail
cd "$(dirname "$0")/.."

ts() { date -u +%FT%TZ; }

docker image tag vault-bridge-bridge:latest vault-bridge-bridge:prev 2>/dev/null || true

# The web starts once ops/web-setup.sh has put its password into .env.
profiles=()
web=0
if grep -q '^WEB_PASSWORD_HASH=.' .env; then profiles+=(--profile web); web=1; fi
# vault-sync starts only when asked to (docs/migration-plan.md). Once it runs, a deploy
# rebuilds it too, or a change to vault-sync/ would never reach the server.
if docker ps -a --format '{{.Names}}' | grep -qx vault-bridge-vault-sync-1; then
  profiles+=(--profile vault-sync)
fi

echo "$(ts) building + starting…"
docker compose -p vault-bridge ${profiles[@]+"${profiles[@]}"} up -d --build
# The web runs the image just built, but compose recreates only what it built itself.
if [ "$web" = 1 ]; then
  docker compose -p vault-bridge ${profiles[@]+"${profiles[@]}"} up -d --no-deps --force-recreate web
fi

sleep 5
echo "--- recent logs ---"
docker compose -p vault-bridge logs --tail 20 bridge

bash ops/notify.sh "✅ vault-bridge: new version deployed." || true
echo "$(ts) done. Rollback if needed: ops/rollback.sh"
