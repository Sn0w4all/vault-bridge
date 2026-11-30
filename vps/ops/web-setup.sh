#!/usr/bin/env bash
# Run on the VPS, in a terminal (ssh -t): set or change the web password, then start the web.
# Asks for the password twice and keeps the rest of .env. The first run also creates the
# session secret and the bot's key for the web, and keeps a copy of .env as .env.pre-web.
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f .env.pre-web ] || cp -p .env .env.pre-web

line=$(python3 -m web passwd)
random() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }

set_var() {  # name value: replace the line or append it
  if grep -q "^$1=" .env; then
    python3 - "$1" "$2" <<'PY'
import sys
from pathlib import Path
name, value = sys.argv[1], sys.argv[2]
env = Path(".env")
lines = [f"{name}={value}" if l.startswith(f"{name}=") else l for l in env.read_text().splitlines()]
env.write_text("\n".join(lines) + "\n")
PY
  else
    printf '%s=%s\n' "$1" "$2" >> .env
  fi
}

set_var WEB_PASSWORD_HASH "${line#WEB_PASSWORD_HASH=}"
grep -q '^WEB_SECRET=.' .env || set_var WEB_SECRET "$(random)"
grep -q '^WEB_API_TOKEN=.' .env || set_var WEB_API_TOKEN "$(random)"
chmod 600 .env

# The bot needs the key too, so both containers are recreated with the new .env.
docker compose -p vault-bridge --profile web up -d
echo "Готово: https://${WEB_HOST:-antonkg.duckdns.org}:${WEB_PORT:-9444}"
