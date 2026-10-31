#!/usr/bin/env bash
# One key=value per line for the Mac's hourly check (mac/vps_guard.py). Read-only.
set -uo pipefail
cd "$(dirname "$0")/.."

val() { grep -E "^$1=" .env | cut -d= -f2- || true; }
running() { docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null || echo false; }

echo "bridge=$(running vault-bridge-bridge-1)"
echo "stt=$(running vault-bridge-stt-1)"
echo "api=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
  -H "Authorization: Bearer $(val API_TOKEN)" http://127.0.0.1:8088/health)"
echo "disk_free_mb=$(df -m --output=avail / | tail -1 | tr -d ' ')"
# Only while the vault-sync container exists.
if docker inspect vault-bridge-vault-sync-1 >/dev/null 2>&1; then
  echo "vault_sync=$(running vault-bridge-vault-sync-1)"
  echo "vault_sync_mb=$(docker stats --no-stream --format '{{.MemUsage}}' vault-bridge-vault-sync-1 | sed 's/MiB.*//' | cut -d. -f1)"
  echo "vault_sync_restarts=$(docker inspect -f '{{.RestartCount}}' vault-bridge-vault-sync-1)"
fi
