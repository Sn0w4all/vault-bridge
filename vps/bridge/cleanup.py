"""Remove attachments from the server once they have reached the vault.

The vault holds the working copy and Telegram keeps the original, so the server only
needs a file until it is delivered. FILES_KEEP_DAYS is a safety margin on top of that.
A file is never removed while its message is undelivered or its voice has no transcript
yet; everything else past the margin goes, including leftovers of interrupted downloads.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import structlog

from bridge import db
from config import settings

log = structlog.get_logger(__name__)

NO_LIMIT = 1_000_000


async def _needed() -> set[str]:
    rows = await db.pending(limit=NO_LIMIT) + await db.with_untranscribed(limit=NO_LIMIT)
    return {f["name"] for r in rows for f in r["files"]}


def _sweep(root: Path, needed: set[str], cutoff: float) -> tuple[int, int]:
    removed = freed = 0
    for path in root.iterdir():
        if not path.is_file() or path.name in needed:
            continue
        stat = path.stat()
        if stat.st_mtime < cutoff:
            path.unlink(missing_ok=True)
            removed += 1
            freed += stat.st_size
    return removed, freed


async def cleanup_once() -> int:
    root = Path(settings.files_dir)
    if not root.is_dir():
        return 0
    needed = await _needed()
    cutoff = time.time() - settings.files_keep_days * 86400
    removed, freed = await asyncio.to_thread(_sweep, root, needed, cutoff)
    if removed:
        log.info("files_cleaned", removed=removed, freed_mb=round(freed / 1048576, 1))
    return removed


async def cleanup_loop() -> None:
    if settings.files_keep_days <= 0:
        log.info("files_cleanup_disabled")
        return
    while True:
        try:
            await cleanup_once()
        except Exception as exc:  # noqa: BLE001 — a full disk is the guard's alert, not a crash
            log.warning("files_cleanup_failed", error=repr(exc))
        await asyncio.sleep(settings.files_cleanup_interval_sec)
