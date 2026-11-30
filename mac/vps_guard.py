"""Hourly watch over the VPS, run from the Mac by launchd; independent of sync.py.

A dead server cannot report itself, so this check lives elsewhere. It alerts once when
something breaks and once when it recovers, through a macOS notification and the "Тех"
topic (the Mac talks to Telegram directly, so this works while the VPS is down). Once a
day it also pulls a copy of what a rebuild needs: inbox DB, .env, Google key.

Obsidian Sync carries a deletion to every device, so the guard also keeps daily snapshots of
TWH and warns when most of its files vanish. Good snapshots then stay in place.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tarfile
import time
import tomllib
from pathlib import Path
from typing import Any

HOST = "root@185.224.208.129"
REMOTE = "/opt/vault-bridge"
HOME = Path.home() / ".vault-bridge"
BACKUPS = HOME / "vps-backups"
SNAPSHOTS = HOME / "vault-backups"
STATE = HOME / "guard.json"
ENV_FILE = Path(__file__).resolve().parent.parent / "vps" / ".env"
CONFIG = Path(__file__).resolve().parent / "config.toml"

KEEP = 14
MIN_FREE_MB = 1024
# The nightly build runs daily; two days without one is a stuck wiki, not a late run.
MAX_SYNC_AGE_DAYS = 2
MAX_DROP = 0.5
# One failed hourly check may just be a Mac that woke up without network yet.
FAILS_BEFORE_ALERT = 2
REQUIRED = {"bridge.db", "env", "google-sa.json"}
# A backup that failed after this long most likely lost its connection while the Mac slept.
SLOW_BACKUP_MIN = 5
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", HOST]
OBSIDIAN_BIN = "/Applications/Obsidian.app/Contents/MacOS/Obsidian"
PROXY_HOST, PROXY_PORT = "127.0.0.1", 7890
QUIT_WAIT_SEC = 20


def log(text: str) -> None:
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {text}", flush=True)


def fetch_status() -> dict[str, str] | None:
    """key=value lines from ops/status.sh, or None if the server cannot be reached."""
    try:
        proc = subprocess.run(
            [*SSH, f"bash {REMOTE}/ops/status.sh"], capture_output=True, text=True, timeout=60
        )
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    return dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)


def obsidian_problem() -> str | None:
    """Without the proxy the app shows no error, it just stops syncing (29-31.10.2026)."""
    ps = subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True, timeout=10)
    app = [line for line in ps.stdout.splitlines() if line.startswith(OBSIDIAN_BIN)]
    if app and not any("--proxy-server" in line for line in app):
        return "Obsidian запущен без прокси, синхронизация не работает"
    return None


def sync_problem(today: dt.date) -> str | None:
    """The sync reports through the server, so a Mac-side failure can stay silent."""
    if not (HOME / "state.db").is_file():
        return None
    try:
        db = sqlite3.connect(f"file:{HOME / 'state.db'}?mode=ro", uri=True)
        row = db.execute("SELECT v FROM kv WHERE k = 'last_success'").fetchone()
        db.close()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    age = (today - dt.date.fromisoformat(row[0])).days
    return f"вики не собиралась уже {age} дн." if age >= MAX_SYNC_AGE_DAYS else None


def obsidian_running() -> bool:
    return subprocess.run(["pgrep", "-x", "Obsidian"], capture_output=True, timeout=10).returncode == 0


def restart_obsidian() -> bool:
    """macOS brings the app back after an update, without the proxy. True if it is fixed."""
    try:
        socket.create_connection((PROXY_HOST, PROXY_PORT), timeout=3).close()
        subprocess.run(["pkill", "-TERM", "-x", "Obsidian"], capture_output=True, timeout=10)
        for _ in range(QUIT_WAIT_SEC):
            if not obsidian_running():
                break
            time.sleep(1)
        else:
            return False
        subprocess.run(
            ["open", "-g", "-a", "Obsidian", "--args", f"--proxy-server=http://{PROXY_HOST}:{PROXY_PORT}"],
            capture_output=True, timeout=30,
        )
        time.sleep(5)
        return obsidian_running() and obsidian_problem() is None
    except (OSError, subprocess.SubprocessError):
        return False


def problems(status: dict[str, str] | None) -> list[str]:
    if status is None:
        return ["сервер недоступен по SSH"]
    found = []
    if status.get("bridge") != "true":
        found.append("контейнер бота остановлен")
    if status.get("stt") != "true":
        found.append("контейнер stt остановлен")
    if status.get("vault_sync", "true") != "true":
        found.append("контейнер vault-sync остановлен")
    if status.get("web", "true") != "true":
        found.append("контейнер web остановлен")
    elif status.get("web_https", "200") != "200":
        found.append(f"веб задач не отвечает (код {status['web_https']})")
    if status.get("api") != "200":
        found.append(f"API бота не отвечает (код {status.get('api', 'нет')})")
    free = status.get("disk_free_mb", "")
    if free.isdigit() and int(free) < MIN_FREE_MB:
        found.append(f"на диске VPS осталось {free} МБ")
    errors = status.get("vault_sync_errors", "")
    if errors.isdigit() and int(errors) > 0:
        found.append(f"ошибок Obsidian Sync на сервере за час: {errors}")
    return found


def backup(today: dt.date) -> Path:
    """Pull today's archive; only a complete, readable one replaces anything."""
    BACKUPS.mkdir(parents=True, exist_ok=True)
    BACKUPS.chmod(0o700)
    tmp = BACKUPS / ".incoming"
    try:
        with tmp.open("wb") as out:
            subprocess.run(
                [*SSH, f"bash {REMOTE}/ops/backup.sh"], stdout=out, stderr=subprocess.PIPE,
                timeout=300, check=True,
            )
        tmp.chmod(0o600)
        with tarfile.open(tmp, "r:gz") as tar:
            names = {Path(n).name for n in tar.getnames()}
        missing = REQUIRED - names
        if missing:
            raise RuntimeError(f"в архиве нет: {', '.join(sorted(missing))}")
        dest = BACKUPS / f"vps-{today:%Y-%m-%d}.tar.gz"
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    for old in sorted(BACKUPS.glob("vps-*.tar.gz"))[:-KEEP]:
        old.unlink()
    return dest


def failure_reason(exc: BaseException) -> str:
    """What went wrong, without the command line that used to fill the whole message."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"нет ответа за {exc.timeout:.0f} с"
    if isinstance(exc, subprocess.CalledProcessError):
        err = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr or ""
        last = next((line.strip() for line in reversed(err.splitlines()) if line.strip()), "")
        return f"код {exc.returncode}" + (f": {last}" if last else "")
    return str(exc) or type(exc).__name__


def vault_path(path: Path | None = None) -> Path | None:
    try:
        raw = tomllib.loads((path or CONFIG).read_text(encoding="utf-8"))
        return Path(raw["vault"]).expanduser()
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return None


def twh_files(vault: Path) -> int:
    return sum(p.is_file() and p.name != ".DS_Store" for p in (vault / "TWH").rglob("*"))


def snapshot(today: dt.date, vault: Path) -> Path:
    SNAPSHOTS.mkdir(parents=True, exist_ok=True)
    SNAPSHOTS.chmod(0o700)
    tmp = SNAPSHOTS / ".incoming"
    try:
        with tarfile.open(tmp, "w:gz") as tar:
            tar.add(vault / "TWH", arcname="TWH",
                    filter=lambda info: None if info.name.endswith(".DS_Store") else info)
        tmp.chmod(0o600)
        dest = SNAPSHOTS / f"twh-{today:%Y-%m-%d}.tar.gz"
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    for old in sorted(SNAPSHOTS.glob("twh-*.tar.gz"))[:-KEEP]:
        old.unlink()
    return dest


def check_twh(state: dict[str, Any], today: dt.date, force: bool) -> str | None:
    """Keep a daily snapshot, unless the vault looks damaged: it would push out good ones."""
    vault = vault_path()
    if vault is None:
        return None
    count, known = twh_files(vault), state.get("twh_files", 0)
    if count < known * (1 - MAX_DROP) and not force:
        return (f"в TWH осталось {count} файлов из {known}, снимки не обновляются. "
                "Если это вы, запустите vps_guard.py --force-backup")
    if count and (force or state.get("last_snapshot") != today.isoformat()):
        try:
            path = snapshot(today, vault)
        except (OSError, tarfile.TarError) as exc:
            return f"снимок TWH не получился: {str(exc)[:120]}"
        state["last_snapshot"], state["twh_files"] = today.isoformat(), count
        log(f"snapshot ok: {path.name}, {count} files, {path.stat().st_size} bytes")
    return None


def load_env(path: Path = ENV_FILE) -> dict[str, str]:
    if not path.is_file():
        return {}
    pairs = (line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)
    return {k.strip(): v.strip() for k, v in pairs if not k.startswith("#")}


def alert(text: str) -> None:
    log(f"ALERT {text}")
    script = f"display notification {json.dumps(text, ensure_ascii=False)} with title \"Vault Bridge\""
    subprocess.run(["osascript", "-e", script], capture_output=True, timeout=20)
    env = load_env()
    token, chat, thread = (env.get(k) for k in ("TELEGRAM_BOT_TOKEN", "GROUP_ID", "TOPIC_TECH"))
    if not (token and chat and thread):
        return
    # The token goes through stdin so it never shows up in the process list.
    sent = subprocess.run(
        ["curl", "-s", "--max-time", "20", "-K", "-",
         "--data-urlencode", f"chat_id={chat}",
         "--data-urlencode", f"message_thread_id={thread}",
         "--data-urlencode", f"text={text}"],
        input=f'url = "https://api.telegram.org/bot{token}/sendMessage"\n',
        capture_output=True, text=True, timeout=30,
    )
    if '"ok":true' not in sent.stdout:
        log(f"telegram alert failed: {sent.stdout[:120] or sent.returncode}")


def load_state() -> dict[str, Any]:
    try:
        return dict(json.loads(STATE.read_text()))
    except (OSError, ValueError):
        return {}


def save_state(state: dict[str, Any]) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    os.replace(tmp, STATE)


def run(today: dt.date, force_backup: bool = False) -> list[str]:
    state = load_state()
    status = fetch_status()
    found = problems(status)
    if status and "vault_sync_mb" in status:
        HOME.mkdir(parents=True, exist_ok=True)
        with (HOME / "vault-sync-memory.log").open("a") as out:
            out.write(f"{dt.datetime.now():%Y-%m-%d %H:%M} {status['vault_sync_mb']} MB "
                      f"restarts={status.get('vault_sync_restarts', '?')}\n")

    if not found and (force_backup or state.get("last_backup") != today.isoformat()):
        # Wall clock on purpose: it keeps running while the Mac sleeps in the middle of a copy.
        started = time.time()
        try:
            path = backup(today)
            state["last_backup"] = today.isoformat()
            log(f"backup ok: {path.name}, {path.stat().st_size} bytes")
        except (subprocess.SubprocessError, OSError, tarfile.TarError, RuntimeError) as exc:
            minutes = (time.time() - started) / 60
            took = f" (шёл {minutes:.0f} мин, Mac мог уснуть)" if minutes >= SLOW_BACKUP_MIN else ""
            found.append(f"бэкап не получился: {failure_reason(exc)[:200]}{took}")

    no_proxy = obsidian_problem()
    if no_proxy and restart_obsidian():
        alert("🔄 Vault Bridge: Obsidian был запущен без прокси, перезапущен с прокси")
        no_proxy = None
    for local in (check_twh(state, today, force_backup), no_proxy, sync_problem(today)):
        if local:
            found.append(local)

    if found:
        state["fails"] = state.get("fails", 0) + 1
        if state["fails"] >= FAILS_BEFORE_ALERT and not state.get("alerted"):
            alert("⚠️ Vault Bridge: " + "; ".join(found))
            state["alerted"] = True
    else:
        if state.get("alerted"):
            alert("✅ Vault Bridge снова в порядке")
        state["fails"] = 0
        state["alerted"] = False
    save_state(state)
    log("; ".join(found) or "ok")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force-backup", action="store_true",
                        help="pull a backup and snapshot TWH now, accepting a drop in its files")
    args = parser.parse_args()
    run(dt.date.today(), args.force_backup)
    return 0


if __name__ == "__main__":
    sys.exit(main())
