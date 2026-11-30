"""Daily wiki build. Run hourly by launchd with --if-due.

Steps: COMPILE (Inbox → Wiki) → TAGS → REPORT to the «Тех» topic. The bot itself writes
Telegram posts into the vault and sends own notes to Telegram. Every step is idempotent,
so a failed or interrupted run is simply retried.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from vault_bridge import config as config_mod
from vault_bridge.client import BridgeClient
from vault_bridge.compile import CompileStats, compile_all
from vault_bridge.state import State
from vault_bridge.tags import TagStats, tag_all
from vault_bridge.tunnel import tunnel

HOME = Path.home() / ".vault-bridge"
log = logging.getLogger("sync")


def _setup_logging() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file = RotatingFileHandler(HOME / "sync.log", maxBytes=2_000_000, backupCount=3)
    file.setFormatter(fmt)
    err = logging.StreamHandler(sys.stderr)
    err.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=[file, err])
    logging.getLogger("httpx").setLevel(logging.WARNING)


def is_due(state: State, run_after_hour: int, now: dt.datetime) -> bool:
    last = state.get("last_success")
    return now.hour >= run_after_hour and (last is None or last < now.date().isoformat())


def report(cfg: config_mod.Config, c: CompileStats, t: TagStats | None = None) -> str:
    titles = {k: b.title for k, b in cfg.blocks.items()}
    lines = [f"🔄 Синк волта {dt.datetime.now():%d.%m %H:%M}"]
    for key, r in c.blocks.items():
        mark = "✅" if not r.error else "⚠️"
        tail = f", осталось {r.remaining}: {r.error}" if r.error else ""
        own = f", {r.notes} заметок" if r.notes else ""
        lines.append(f"📚 вики «{titles[key]}» {mark} {r.processed} записок{own}{tail}")
        if r.restored:
            lines.append(f"⚠️ вики «{titles[key]}»: агент тронул раздел «От владельца», "
                         f"код вернул его на {r.restored} стр.")
    if not c.blocks:
        lines.append("📚 вики: новых записок нет")
    if t and (t.tagged or t.written or t.added or t.review or t.error):
        added = f", новые теги: {', '.join(t.added)}" if t.added else ""
        lines.append(f"🏷 теги: разобрано {t.tagged}, записано {t.written}{added}")
        if t.review:
            lines.append(f"🏷 пересмотр: {t.review}")
        if t.error:
            lines.append(f"⚠️ теги: {t.error}")
    return "\n".join(lines)


def _tags(cfg: config_mod.Config, state: State) -> TagStats:
    """Tags are a convenience: a failure here must not repeat the whole sync every hour."""
    try:
        return tag_all(cfg, state)
    except Exception as exc:  # noqa: BLE001
        log.exception("tagging failed")
        return TagStats(error=str(exc)[:200])


@contextlib.contextmanager
def _api(cfg: config_mod.Config):
    if cfg.api_url:
        yield cfg.api_url
    else:
        with tunnel(cfg.ssh_host, cfg.remote_port) as url:
            yield url


def run(args: argparse.Namespace) -> int:
    cfg = config_mod.load(Path(args.config))
    state = State(HOME / "state.db")
    now = dt.datetime.now()

    if args.if_due and not is_due(state, cfg.run_after_hour, now):
        return 0

    log.info("vault sync started, llm_provider=%s", cfg.llm_provider)
    client: BridgeClient | None = None
    try:
        with _api(cfg) as url:
            client = BridgeClient(url, cfg.api_token)
            client.health()
            c = compile_all(cfg, HOME / "backups", state) if not args.no_compile else CompileStats()
            t = _tags(cfg, state) if not args.no_compile else TagStats()
            text = report(cfg, c, t)
            log.info(text)
            partial = cfg.llm_provider == "codex" and (
                any(r.error or r.remaining for r in c.blocks.values()) or bool(t.error)
            )
            if partial:
                if state.get("last_error_day") != now.date().isoformat():
                    client.notify(text)
                    state.set("last_error_day", now.date().isoformat())
                return 1
            client.notify(text)
        state.set("last_provider", cfg.llm_provider)
        state.set("last_success", now.date().isoformat())
        return 0
    except Exception as exc:
        log.exception("sync failed")
        # One error report per day: launchd retries hourly, no need to spam the topic.
        if client is not None and state.get("last_error_day") != now.date().isoformat():
            msg = f"❌ Синк волта упал: {type(exc).__name__}: {exc}"
            with contextlib.suppress(Exception):
                client.notify(msg[:3500])
                state.set("last_error_day", now.date().isoformat())
        return 1
    finally:
        if client is not None:
            client.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=str(Path(__file__).with_name("config.toml")))
    ap.add_argument("--if-due", action="store_true", help="run only if today's sync hasn't succeeded yet")
    ap.add_argument("--once", action="store_true", help="run now regardless of schedule (default)")
    ap.add_argument("--no-compile", action="store_true")
    args = ap.parse_args()

    _setup_logging()
    HOME.mkdir(parents=True, exist_ok=True)
    with open(HOME / "sync.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("another sync is running; exiting")
            return 0
        return run(args)


if __name__ == "__main__":
    sys.exit(main())
