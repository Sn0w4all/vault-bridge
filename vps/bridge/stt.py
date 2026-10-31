"""Voice → text: client for the `stt` container plus the background worker.

The worker transcribes every stored voice/audio/circle file that has no transcript yet.
`wake()` runs it right after a message is stored; a periodic rescan covers a crash or an
unreachable stt container, so a transcript is never lost, only late. The text goes into
the file record (`transcript`), which bumps the row version, so the Mac rewrites the note.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

import aiohttp
import structlog
from aiogram import Bot
from aiogram.types import ReplyParameters

from bridge import db, tg
from config import settings

log = structlog.get_logger(__name__)

SPEECH_NAME = re.compile(r"^\d+_(voice|circle|audio)_|\.(ogg|oga|opus|mp3|m4a|wav|flac)$", re.I)
MAX_TRIES = 3
REPLY_LIMIT = 3900  # Telegram caps a message at 4096 chars

_wake = asyncio.Event()
_fails: dict[tuple[int, int, str], int] = {}


class SttError(Exception):
    pass


class TooLong(SttError):
    pass


class NoAudio(SttError):
    pass


def is_speech(f: dict[str, Any]) -> bool:
    return f.get("status") == "ok" and bool(SPEECH_NAME.search(f["name"]))


def needs_transcript(f: dict[str, Any]) -> bool:
    return is_speech(f) and "transcript" not in f and "stt_state" not in f


def wake() -> None:
    _wake.set()


async def transcribe(name: str) -> str:
    timeout = aiohttp.ClientTimeout(total=settings.stt_timeout_sec)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(f"{settings.stt_url}/transcribe", json={"name": name}) as resp:
            data = await resp.json(content_type=None)
            if resp.status == 413:
                raise TooLong(name)
            if resp.status == 422:
                raise NoAudio(name)
            if resp.status != 200:
                raise SttError(f"{resp.status}: {data.get('error')}")
            return str(data["text"]).strip()


async def send_reply(bot: Bot, chat_id: int, thread_id: int, msg_id: int, text: str) -> None:
    """Best-effort 🎙 reply under the voice message; never fails the caller."""
    try:
        await tg.retry_flood(
            lambda: bot.send_message(
                chat_id,
                "🎙 " + text[:REPLY_LIMIT],
                message_thread_id=thread_id,
                reply_parameters=ReplyParameters(message_id=msg_id),
            )
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("transcript_reply_failed", msg_id=msg_id, error=str(exc))


async def process_row(bot: Bot, row: dict[str, Any]) -> None:
    files = row["files"]
    replies: list[str] = []
    changed = False
    for f in files:
        if not needs_transcript(f):
            continue
        key = (row["chat_id"], row["msg_id"], f["name"])
        try:
            text = await transcribe(f["name"])
        except TooLong:
            f["stt_state"] = "too_long"
            changed = True
            continue
        except NoAudio:
            f["transcript"] = ""
            changed = True
            continue
        except Exception as exc:  # noqa: BLE001 — retried on the next scan
            _fails[key] = _fails.get(key, 0) + 1
            log.warning("stt_failed", msg_id=row["msg_id"], tries=_fails[key], error=repr(exc))
            if _fails[key] >= MAX_TRIES:
                _fails.pop(key)
                f["stt_state"] = "failed"
                changed = True
            continue
        _fails.pop(key, None)
        f["transcript"] = text
        changed = True
        log.info("transcribed", msg_id=row["msg_id"], chars=len(text))
        if text and settings.show_transcript:
            replies.append(text)
    if not changed:
        return
    # Store first: a crash before the reply costs a missing chat reply, never the text.
    await db.set_files(row["chat_id"], row["msg_id"], files)
    thread = settings.topics.get(row["block"], 0)
    for text in replies:
        await send_reply(bot, row["chat_id"], thread, row["msg_id"], text)


async def stt_loop(bot: Bot) -> None:
    if not settings.stt_url:
        log.info("stt_disabled")
        return
    while True:
        _wake.clear()  # before the scan: a wake() during the scan is not lost
        try:
            for row in await db.with_untranscribed():
                await process_row(bot, row)
        except Exception as exc:  # noqa: BLE001
            log.warning("stt_scan_failed", error=repr(exc))
        try:
            await asyncio.wait_for(_wake.wait(), timeout=settings.stt_scan_interval_sec)
        except asyncio.TimeoutError:
            pass
