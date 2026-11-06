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
# Only while the bot writes the vault itself.
lag=$(curl -s --max-time 10 -H "Authorization: Bearer $(val API_TOKEN)" http://127.0.0.1:8088/health \
  | grep -o '"vault_lag_min": *[0-9]*' | grep -o '[0-9]*$')
[ -n "$lag" ] && echo "vault_lag_min=$lag"
# Only while the web container exists: it starts once its password is set.
if docker inspect vault-bridge-web-1 >/dev/null 2>&1; then
  echo "web=$(running vault-bridge-web-1)"
  echo "web_https=$(curl -sk --max-time 10 -o /dev/null -w '%{http_code}' https://127.0.0.1:9444/login)"
fi
# Only while the vault-sync container exists.
if docker inspect vault-bridge-vault-sync-1 >/dev/null 2>&1; then
  echo "vault_sync=$(running vault-bridge-vault-sync-1)"
  echo "vault_sync_mb=$(docker stats --no-stream --format '{{.MemUsage}}' vault-bridge-vault-sync-1 | sed 's/MiB.*//' | cut -d. -f1)"
  echo "vault_sync_restarts=$(docker inspect -f '{{.RestartCount}}' vault-bridge-vault-sync-1)"
  # A client that lost its login keeps running, so the container state does not show it.
  echo "vault_sync_errors=$(docker logs --since 1h vault-bridge-vault-sync-1 2>&1 | grep -ciE 'error|fail')"
  # Minutes since `ob` last printed «Fully synced» (vault-sync/run.mjs); the bot alerts after 20.
  echo "vault_sync_ok_min=$(docker exec vault-bridge-vault-sync-1 sh -c 'echo $(( ($(date +%s) - $(date -r /state/ok +%s)) / 60 ))' 2>/dev/null || echo none)"
fi
