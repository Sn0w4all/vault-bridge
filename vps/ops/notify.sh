#!/usr/bin/env bash
# Post a plain-text line into the "Тех" topic of the vault group.
# Usage: notify.sh "text" [path/to/.env]   — any service on this box can call it.
# No-op if the env file lacks the token or ids.
set -euo pipefail
ENV_FILE="${2:-$(dirname "$0")/../.env}"

val() { grep -E "^$1=" "$ENV_FILE" | cut -d= -f2- || true; }
TOKEN=$(val TELEGRAM_BOT_TOKEN)
CHAT=$(val GROUP_ID)
THREAD=$(val TOPIC_TECH)

[ -z "${TOKEN:-}" ] || [ -z "${CHAT:-}" ] || [ -z "${THREAD:-}" ] && exit 0

curl -s "https://api.telegram.org/bot${TOKEN}/sendMessage" \
  --data-urlencode "chat_id=${CHAT}" \
  --data-urlencode "message_thread_id=${THREAD}" \
  --data-urlencode "text=${1:-(no message)}" >/dev/null || true
