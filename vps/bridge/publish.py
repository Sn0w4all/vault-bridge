"""Own notes in the vault → their Telegram topics, once a day. Stage 3 of the migration.

The same job as `mac/vault_bridge/push.py`, on the server, so notes reach Telegram with the
Mac switched off. The record of what Telegram has is saved after every accepted message, so
a crash costs at most one duplicate part. A changed note edits its messages in place. Tags do
not count as a change. Off until PUBLISH_NOTES is set: the record must be moved here first,
or every note would be sent again.
"""
from __future__ import annotations

import asyncio
import html
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from aiogram import Bot

from bridge import db, llm, tg
from bridge.canvas_text import canvas_to_md
from bridge.frontmatter import content_hash, split_frontmatter
from bridge.tg_format import to_messages
from config import settings

log = structlog.get_logger(__name__)

FOLDERS = {"work": "Work", "personal": "Pers", "resources": "Files"}
SKIP_FOLDERS = {"Templates"}
# `ob` may still be writing a file that has just arrived; it goes out with the next run.
MIN_AGE_SEC = 120
CHECK_EVERY_SEC = 300


class TooManyChanges(Exception):
    pass


@dataclass
class Item:
    rel: str
    block: str
    digest: str
    raw: str
    old_ids: list[int]


@dataclass
class Stats:
    sent: int = 0
    edited: int = 0


def scan(root: Path, known: dict[str, dict[str, Any]], now: float) -> list[Item]:
    """Disk work: changed notes, oldest first."""
    found: list[tuple[float, str, Path]] = []
    for block, folder in FOLDERS.items():
        base = root / settings.vault_notes / folder
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            parts = p.relative_to(root).parts
            if p.suffix not in (".md", ".canvas") or not p.is_file():
                continue
            if any(x.startswith(".") or x in SKIP_FOLDERS for x in parts):
                continue
            found.append((p.stat().st_mtime, block, p))

    todo = []
    for mtime, block, path in sorted(found):
        rel = path.relative_to(root).as_posix()
        raw = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".md" and split_frontmatter(raw)[0].get("source") == "tg":
            continue
        digest = content_hash(raw)
        prev = known.get(rel)
        if prev and prev["hash"] == digest and prev["block"] == block:
            continue
        if now - mtime < MIN_AGE_SEC:
            continue
        todo.append(Item(rel, block, digest, raw, prev["msg_ids"] if prev else []))
    return todo


def render(rel: str, raw: str) -> list[str]:
    path = Path(rel)
    folder = html.escape(str(path.parent))
    if path.suffix == ".canvas":
        return to_messages(canvas_to_md(raw), f"<b>🗺 {html.escape(path.stem)}</b>\n<i>{folder}</i>")
    return to_messages(raw, f"<b>📝 {html.escape(path.stem)}</b>\n<i>{folder}</i>")


async def _sync_note(bot: Bot, item: Item, messages: list[str]) -> None:
    chat, thread = settings.group_id, settings.topics[item.block]
    ids = list(item.old_ids)
    for i, text in enumerate(messages):
        if i < len(ids):
            try:
                await tg.edit_html(bot, chat, ids[i], text)
                continue
            except tg.NotFound:
                # Deleted in TG: resend this part and everything after it, in order.
                for stale in ids[i + 1 :]:
                    await tg.delete(bot, chat, stale)
                ids = ids[:i]
        ids.append(await tg.send_html(bot, chat, thread, text))
        await db.published_save(item.rel, item.block, None, ids)
    for extra in ids[len(messages) :]:
        await tg.delete(bot, chat, extra)
    await db.published_save(item.rel, item.block, item.digest, ids[: len(messages)])


async def publish_once(bot: Bot, force: bool = False) -> Stats:
    stats = Stats()
    known = await db.published_all()
    todo = await asyncio.to_thread(scan, Path(settings.vault_dir), known, time.time())
    if len(todo) > settings.max_publish_per_run and not force:
        raise TooManyChanges(
            f"{len(todo)} изменённых заметок > лимита {settings.max_publish_per_run}; "
            "проверь волт и отправь /publish force"
        )
    for item in todo:
        if not item.raw.strip():
            await db.published_save(item.rel, item.block, item.digest, item.old_ids)
            continue
        await _sync_note(bot, item, render(item.rel, item.raw))
        if item.old_ids:
            stats.edited += 1
        else:
            stats.sent += 1
    log.info("published", sent=stats.sent, edited=stats.edited)
    return stats


async def _notify(bot: Bot, text: str) -> None:
    await tg.retry_flood(lambda: bot.send_message(
        chat_id=settings.group_id, message_thread_id=settings.topic_tech, text=text
    ))


async def publish_daily(bot: Bot) -> None:
    now = llm.now_local()
    today = now.date().isoformat()
    if now.hour < settings.publish_hour or await db.kv_get("publish_day") == today:
        return
    try:
        stats = await publish_once(bot)
    except TooManyChanges as exc:
        await db.kv_set("publish_day", today)  # asked once, not every five minutes
        await _notify(bot, f"⏸ Заметки не отправлены: {exc}")
        return
    await db.kv_set("publish_day", today)
    if stats.sent or stats.edited:
        await _notify(bot, f"📤 из волта в TG: {stats.sent} новых, {stats.edited} правок")


async def publish_loop(bot: Bot) -> None:
    if not (settings.publish_notes and settings.vault_dir):
        log.info("publish_disabled")
        return
    while True:
        try:
            await publish_daily(bot)
        except Exception as exc:  # noqa: BLE001
            log.warning("publish_failed", error=repr(exc))
        await asyncio.sleep(CHECK_EVERY_SEC)
