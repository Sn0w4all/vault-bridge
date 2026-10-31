"""Telegram posts → raw notes in the vault folder that `ob sync` keeps in Obsidian Sync.

Replaces the Mac's pull (docs/migration-plan.md, stage 2). Off until VAULT_DIR is set.
One note per album: it is rebuilt from scratch each time, so a rewrite is idempotent and a
crash between writing and marking delivered just writes the same file again. Order per
note: files → note → mark delivered → 👌. Same file names and frontmatter as the Mac wrote.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from aiogram import Bot

from bridge import db, tg
from config import settings

log = structlog.get_logger(__name__)

IN_VAULT = "👌"
FILES_DIR = "_files"
INBOX = {"work": "Work", "personal": "Pers", "resources": "Files"}


def inbox_dir(block: str) -> Path | None:
    folder = INBOX.get(block)
    return Path(settings.vault_dir) / settings.vault_inbox / folder if folder else None


def _local(iso: str) -> dt.datetime:
    return dt.datetime.fromisoformat(iso).astimezone(ZoneInfo(settings.tz))


def note_filename(records: list[dict[str, Any]]) -> str:
    first = min(records, key=lambda r: r["msg_id"])
    return f"{_local(first['created_at']):%Y-%m-%d}_{first['msg_id']}.md"


def _fits_sync(f: dict[str, Any]) -> bool:
    return (f.get("size") or 0) <= settings.vault_max_file_mb * 1024 * 1024


def _file_line(f: dict[str, Any], link: str) -> str:
    name = f["name"]
    mb = (f.get("size") or 0) / 1024 / 1024
    if f["status"] == "ok" and not _fits_sync(f):
        return f"> ⚠️ Файл `{name}` ({mb:.0f} МБ) больше лимита Obsidian Sync, лежит только в TG: [открыть]({link})"
    match f["status"]:
        case "ok":
            return f"![[{name}]]"
        case "too_big":
            return f"> ⚠️ Файл `{name}` ({mb:.0f} МБ) больше лимита бота, лежит только в TG: [открыть]({link})"
        case "missing":
            return f"> ⚠️ Файл `{name}` потерян на сервере, оригинал в TG: [открыть]({link})"
        case _:
            return f"> ⏳ Файл `{name}` ещё не скачан, появится после следующего синка."


def build_note(block: str, records: list[dict[str, Any]]) -> str:
    records = sorted(records, key=lambda r: r["msg_id"])
    alive = [r for r in records if not r["deleted"]]
    first = records[0]
    edited = max((r["edited_at"] for r in records if r.get("edited_at")), default=None)
    ids = ", ".join(str(r["msg_id"]) for r in records)

    meta = [
        "---",
        "source: tg",
        f"block: {block}",
        f"tg_msg_ids: [{ids}]",
        f"tg_link: {first['link']}",
        f"created: {_local(first['created_at']).isoformat(timespec='seconds')}",
    ]
    if edited:
        meta.append(f"edited: {_local(edited).isoformat(timespec='seconds')}")
    meta += [f"deleted: {'false' if alive else 'true'}", "compiled: false", "---", ""]

    if not alive:
        return "\n".join(meta) + "Удалено в Telegram.\n"

    parts: list[str] = []
    for r in alive:
        chunk = [r["md"]] if r["md"] else []
        chunk += [_file_line(f, r["link"]) for f in r["files"]]
        parts.append("\n\n".join(chunk))
    return "\n".join(meta) + "\n\n".join(p for p in parts if p) + "\n"


def _own(path: Path) -> None:
    """The bot runs as root, `ob` as node: it must be able to rewrite what the bot wrote."""
    if settings.vault_uid >= 0:
        os.chown(path, settings.vault_uid, settings.vault_uid)


def _makedirs(path: Path) -> None:
    missing = []
    while not path.exists():
        missing.append(path)
        path = path.parent
    for p in reversed(missing):
        p.mkdir()
        _own(p)


def _atomic(dest: Path, write: Any) -> None:
    """A dotfile until complete, so `ob` never uploads half a note."""
    _makedirs(dest.parent)
    tmp = dest.with_name(f".{dest.name}.tmp")
    try:
        write(tmp)
        _own(tmp)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _copy_files(folder: Path, records: list[dict[str, Any]]) -> None:
    source = Path(settings.files_dir)
    for r in records:
        if r["deleted"]:
            continue
        for f in r["files"]:
            if f["status"] != "ok" or not _fits_sync(f):
                continue
            src, dest = source / f["name"], folder / FILES_DIR / f["name"]
            if not src.is_file():
                if not dest.exists():
                    f["status"] = "missing"
                continue
            if not dest.exists() or dest.stat().st_size != src.stat().st_size:
                _atomic(dest, lambda tmp, s=src: shutil.copyfile(s, tmp))


def write_group(block: str, records: list[dict[str, Any]]) -> Path:
    """Blocking disk work for one album; returns the note's path."""
    folder = inbox_dir(block)
    assert folder is not None
    _copy_files(folder, records)
    note = folder / note_filename(records)
    text = build_note(block, records)
    _atomic(note, lambda tmp: tmp.write_text(text, encoding="utf-8"))
    return note


async def write_pending(bot: Bot) -> int:
    """Write every undelivered album. One bad album must not block the rest."""
    groups: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for r in await db.pending():
        r["link"] = tg.message_link(r["chat_id"], r["msg_id"])
        groups[(r["chat_id"], r["group_key"])].append(r)

    written = 0
    for records in groups.values():
        block = records[0]["block"]
        if block not in INBOX:
            log.warning("vault_unknown_block", block=block)
            continue
        try:
            note = await asyncio.to_thread(write_group, block, records)
        except OSError as exc:
            log.warning("vault_write_failed", msg_id=records[0]["msg_id"], error=repr(exc))
            continue
        done = await db.ack([(r["chat_id"], r["msg_id"], r["version"]) for r in records])
        written += 1
        log.info("vault_written", note=note.name, block=block)
        for chat_id, msg_id in done:
            await tg.react(bot, chat_id, msg_id, IN_VAULT)
    return written


async def vault_loop(bot: Bot) -> None:
    if not settings.vault_dir:
        log.info("vault_disabled")
        return
    while True:
        try:
            await write_pending(bot)
        except Exception as exc:  # noqa: BLE001
            log.warning("vault_loop_failed", error=repr(exc))
        await asyncio.sleep(settings.vault_scan_interval_sec)
