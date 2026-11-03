#!/usr/bin/env bash
# Run on the VPS: restart the container from the image saved by deploy.sh.
set -euo pipefail
cd "$(dirname "$0")/.."

docker image inspect vault-bridge-bridge:prev >/dev/null
docker image tag vault-bridge-bridge:prev vault-bridge-bridge:latest
# The web runs the same image, so it goes back with the bot. Compose does not notice that
# a tag now names another image, so both are recreated by hand.
profiles=()
services=(bridge)
if grep -q '^WEB_PASSWORD_HASH=.' .env; then
  profiles=(--profile web)
  services+=(web)
fi
docker compose -p vault-bridge ${profiles[@]+"${profiles[@]}"} up -d --no-build --no-deps --force-recreate "${services[@]}"
bash ops/notify.sh "↩️ vault-bridge: rolled back to previous image." || true
