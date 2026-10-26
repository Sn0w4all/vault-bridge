#!/usr/bin/env bash
# Run on the VPS: restart the container from the image saved by deploy.sh.
set -euo pipefail
cd "$(dirname "$0")/.."

docker image inspect vault-bridge-bridge:prev >/dev/null
docker image tag vault-bridge-bridge:prev vault-bridge-bridge:latest
docker compose -p vault-bridge up -d --no-build
bash ops/notify.sh "↩️ vault-bridge: rolled back to previous image." || true
