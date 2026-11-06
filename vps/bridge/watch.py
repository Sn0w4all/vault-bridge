"""The server watches itself: the main work moved here, and the Mac's guard sleeps with the Mac.

Every ten minutes the bot checks what it should have done. A problem counts after two checks
in a row and is reported once, recovery once. While everything passes it pings HEARTBEAT_URL,
so an outside monitor notices even a dead server. Docker and disk stay with the Mac's guard:
a process cannot report that it is gone.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import Path
from typing import Any

import aiohttp
import structlog
from aiogram import Bot

from bridge import db, llm, tg
from config import settings

log = structlog.get_logger(__name__)

MAX_VAULT_LAG_MIN = 15
# `ob` marks «Fully synced» every 30 seconds while connected. Short drops happen and heal by
# themselves; 20 minutes plus two checks in a row means a report 30-40 minutes into an outage.
MAX_SYNC_SILENCE_MIN = 20
FAILS_BEFORE_ALERT = 2


async def vault_lag_min() -> int:
    oldest = await db.oldest_undelivered()
    if oldest is None:
        return 0
    age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(oldest)
    return int(age.total_seconds() // 60)


def sync_silence_min() -> int | None:
    """Minutes since `ob` was last fully synced; None when it never was."""
    try:
        mtime = Path(settings.vault_sync_state).stat().st_mtime
    except FileNotFoundError:
        return None
    return max(0, int((dt.datetime.now(dt.timezone.utc).timestamp() - mtime) // 60))


async def problems(now: dt.datetime) -> list[str]:
    found = []
    today = now.date().isoformat()
    if settings.vault_dir:
        lag = await vault_lag_min()
        if lag > MAX_VAULT_LAG_MIN:
            found.append(f"заметки не пишутся в волт уже {lag} мин")
    # The container keeps running when `ob` loses its connection or its login.
    if settings.vault_dir and settings.vault_sync_state:
        silent = sync_silence_min()
        if silent is None:
            found.append("Obsidian Sync на сервере ещё ни разу не синхронизировался")
        elif silent > MAX_SYNC_SILENCE_MIN:
            found.append(f"Obsidian Sync на сервере не синхронизирует уже {silent} мин")
    # An hour of grace: both jobs run within minutes of their hour.
    if settings.publish_notes and now.hour > settings.publish_hour:
        if await db.kv_get("publish_day") != today:
            found.append("заметки сегодня не отправлены в Telegram")
    # Yesterday's journal is due after midnight; an hour covers a slow model.
    if settings.task_journal and settings.vault_dir and now.hour >= 1:
        yesterday = (now.date() - dt.timedelta(days=1)).isoformat()
        last = await db.kv_get("journal_day")
        if (last or "") < yesterday and await db.first_tracked_at():
            found.append(f"журнал дел для вики не записан, последний день: {last or 'нет'}")
    # The web's calendar is a copy read every ten minutes: an hour without a read is a fault.
    if settings.reminders_ready:
        synced = await db.kv_get("calendar_synced_at")
        age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(synced)) if synced else None
        if age is None or age > dt.timedelta(hours=1):
            found.append("календарь Google не читается больше часа")
    if now.hour > settings.digest_hour:
        for area, topic in settings.task_topics.items():
            weekend = area == "work" and now.weekday() >= 5
            if topic and not weekend and await db.kv_get(f"digest:{area}") != today:
                found.append(f"дайджест «{area}» сегодня не отправлен")
    return found


async def _ping() -> None:
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(settings.heartbeat_url) as resp:
                await resp.read()
    except (aiohttp.ClientError, TimeoutError) as exc:
        log.warning("heartbeat_failed", error=repr(exc))


async def check_once(bot: Bot) -> list[str]:
    found = await problems(llm.now_local())
    saved: dict[str, Any] = json.loads(await db.kv_get("watch") or "{}")
    fails, alerted = saved.get("fails", 0), saved.get("alerted", False)
    if found:
        fails += 1
        if fails >= FAILS_BEFORE_ALERT and not alerted:
            await tg.notify(bot, "⚠️ Сервер: " + "; ".join(found))
            alerted = True
    else:
        if alerted:
            await tg.notify(bot, "✅ Сервер снова в порядке")
        fails, alerted = 0, False
        if settings.heartbeat_url:
            await _ping()
    await db.kv_set("watch", json.dumps({"fails": fails, "alerted": alerted}))
    return found


async def watch_loop(bot: Bot) -> None:
    while True:
        await asyncio.sleep(settings.watch_interval_sec)
        try:
            await check_once(bot)
        except Exception as exc:  # noqa: BLE001
            log.warning("watch_failed", error=repr(exc))
