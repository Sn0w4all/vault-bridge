"""Daily vault ↔ Telegram sync. Run hourly by launchd with --if-due.

Steps: PULL (TG → Inbox) → PUSH (notes → TG) → COMPILE (Inbox → Wiki) → TAGS → REPORT.
Every step is idempotent, so a failed or interrupted run is simply retried.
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
from vault_bridge.pull import PullStats, pull
from vault_bridge.push import PushStats, TooManyChanges, push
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


def report(
    cfg: config_mod.Config, p: PullStats, s: PushStats, c: CompileStats, t: TagStats | None = None
) -> str:
    titles = {k: b.title for k, b in cfg.blocks.items()}
    lines = [f"🔄 Синк волта {dt.datetime.now():%d.%m %H:%M}"]
    by_block = ", ".join(f"{titles.get(k, k)} {n}" for k, n in p.per_block.items())
    lines.append(f"📥 из TG в волт: {p.notes}" + (f" ({by_block})" if by_block else ""))
    if cfg.push_enabled:
        lines.append(f"📤 из волта в TG: {s.sent} новых, {s.edited} правок")
    for key, r in c.blocks.items():
        mark = "✅" if not r.error else "⚠️"
        tail = f", осталось {r.remaining}: {r.error}" if r.error else ""
        own = f", {r.notes} заметок" if r.notes else ""
        lines.append(f"📚 вики «{titles[key]}» {mark} {r.processed} записок{own}{tail}")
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

    if args.baseline:
        push(None, state, cfg, baseline=True)
        log.info("baseline recorded; nothing sent")
        return 0

    client: BridgeClient | None = None
    try:
        with _api(cfg) as url:
            client = BridgeClient(url, cfg.api_token)
            client.health()
            p = pull(client, cfg)
            pushing = cfg.push_enabled and not args.no_push
            s = push(client, state, cfg, force=args.force_push) if pushing else PushStats()
            c = compile_all(cfg, HOME / "backups", state) if not args.no_compile else CompileStats()
            t = _tags(cfg, state) if not args.no_compile else TagStats()
            text = report(cfg, p, s, c, t)
            log.info(text)
            client.notify(text)
        state.set("last_success", now.date().isoformat())
        return 0
    except Exception as exc:
        log.exception("sync failed")
        # One error report per day: launchd retries hourly, no need to spam the topic.
        if client is not None and state.get("last_error_day") != now.date().isoformat():
            msg = f"❌ Синк волта упал: {type(exc).__name__}: {exc}"
            if isinstance(exc, TooManyChanges):
                msg = f"⏸ Синк волта остановлен: {exc}"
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
    ap.add_argument("--baseline", action="store_true", help="mark all current notes as already sent")
    ap.add_argument("--force-push", action="store_true", help="ignore max_push_per_run")
    ap.add_argument("--no-push", action="store_true")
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
