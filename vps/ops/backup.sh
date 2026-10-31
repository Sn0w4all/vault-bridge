#!/usr/bin/env bash
# Write a tar.gz of what a rebuild needs to stdout: inbox DB, undelivered files, .env, Google key.
# The Mac pulls it daily (mac/vps_guard.py), because a backup on this disk dies with this disk.
set -euo pipefail
cd "$(dirname "$0")/.."

C=vault-bridge-bridge-1
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"; docker exec "$C" rm -f /app/data/backup.db >/dev/null 2>&1 || true' EXIT

# sqlite's backup API gives a consistent copy while the bot keeps writing.
docker exec "$C" python -c "
import sqlite3
src = sqlite3.connect('/app/data/bridge.db')
dst = sqlite3.connect('/app/data/backup.db')
src.backup(dst)
dst.close()
"
docker cp -q "$C":/app/data/backup.db "$tmp/bridge.db"
docker cp -q "$C":/app/data/files "$tmp/files"
cp .env "$tmp/env"
cp secrets/google-sa.json "$tmp/google-sa.json"
tar czf - -C "$tmp" .
