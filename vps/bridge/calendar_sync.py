"""Google Calendar → a local copy the web shows, and reminders created on the web.

Google stays the truth: every ten minutes the bot reads the events of a window around today
into `gcal_events` and forgets what Google no longer has. A reminder made in Telegram or on
the web is copied at once, so the web need not wait for the next read. Events made in Google
itself get their list (work or personal) from Haiku once, by the same rule as reminders.

A reminder from the web is common, as in Telegram: Haiku picks its list (it only decides the
wiki and the calendar filter). It takes the Telegram path's place in every chain: a message in the
reminders topic (so `/del` works and the journal links to it), the event in Google, a row in
`reminders` (the journal for the wiki reads it) and the copy here.
"""
from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from aiogram import Bot

from bridge import db, gcal, llm, reminders, tg
from bridge.reminders import Parsed, build_event, format_when
from config import settings

log = structlog.get_logger(__name__)

SYNC_EVERY_SEC = 600
DAYS_BACK = 62
DAYS_AHEAD = 400
TITLE_LIMIT = 80
KV_SYNCED = "calendar_synced_at"
AREAS = ("work", "personal")


def _tz() -> ZoneInfo:
    return ZoneInfo(settings.tz)


def _local(stamp: str) -> str:
    return dt.datetime.fromisoformat(stamp).astimezone(_tz()).isoformat(timespec="minutes")


def from_google(event: dict[str, Any]) -> dict[str, Any]:
    """A Google event as a row of the copy, with local times."""
    start, end = event.get("start") or {}, event.get("end") or {}
    all_day = "date" in start
    if all_day:
        first, last = start["date"], end.get("date", start["date"])
    else:
        first, last = _local(start["dateTime"]), _local(end.get("dateTime", start["dateTime"]))
    return {"id": event["id"], "title": (event.get("summary") or "Без названия")[:200],
            "start": first, "ends": last, "all_day": all_day,
            "created_at": event.get("created"), "link": event.get("htmlLink")}


def _row_of(eid: str, p: Parsed) -> dict[str, Any]:
    if p.start is None:
        first, last = p.day.isoformat(), (p.day + dt.timedelta(days=1)).isoformat()
    else:
        first = p.start.isoformat(timespec="minutes")
        last = (p.start + dt.timedelta(minutes=p.duration_min)).isoformat(timespec="minutes")
    return {"id": eid, "title": p.title, "start": first, "ends": last, "all_day": p.start is None,
            "created_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}


async def remember_reminder(eid: str, p: Parsed, area: str | None = None) -> None:
    """Copy a reminder the bot has just put into Google."""
    await db.event_save(_row_of(eid, p) | {"area": area})


async def _classify() -> None:
    """Area for copies without one: the reminder's own if it has one, else Haiku's."""
    for e in await db.events_without_area():
        reminder = await db.reminder_by_event(e["id"])
        area = reminder.get("area") if reminder else None
        if not area:
            area = await llm.reminder_area(e["title"])
            if reminder:
                await db.reminder_update(reminder["chat_id"], reminder["msg_id"], area=area)
        await db.event_set_area(e["id"], area)


async def sync_once() -> int:
    """Read the window from Google into the copy; returns the number of events seen."""
    today = llm.now_local().date()
    first, last = today - dt.timedelta(days=DAYS_BACK), today + dt.timedelta(days=DAYS_AHEAD)
    lo = dt.datetime.combine(first, dt.time(), tzinfo=_tz()).isoformat()
    hi = dt.datetime.combine(last + dt.timedelta(days=1), dt.time(), tzinfo=_tz()).isoformat()
    seen = [from_google(e) for e in await gcal.get_calendar().list_events(lo, hi)]
    for row in seen:
        await db.event_save(row)
    gone = await db.events_forget_unseen(first.isoformat(), last.isoformat(), {r["id"] for r in seen})
    await db.kv_set(KV_SYNCED, dt.datetime.now(dt.UTC).isoformat(timespec="seconds"))
    try:
        await _classify()
    except llm.LlmError as exc:  # the copy is fine; the areas are asked again next time
        log.warning("calendar_area_failed", error=str(exc)[:200])
    if gone:
        log.info("calendar_forgot", events=gone)
    return len(seen)


def checked(form: dict[str, Any]) -> Parsed:
    """A reminder typed into the web form; raises ValueError with the bad field's name."""
    title = " ".join(str(form.get("title") or "").split())[:TITLE_LIMIT]
    if not title:
        raise ValueError("title")
    try:
        day = dt.date.fromisoformat(str(form.get("date") or ""))
    except ValueError:
        raise ValueError("date") from None
    if not 2000 <= day.year <= 2100:
        raise ValueError("date")
    start = None
    if form.get("time"):
        try:
            t = dt.datetime.strptime(str(form["time"]), "%H:%M").time()
        except ValueError:
            raise ValueError("time") from None
        start = dt.datetime.combine(day, t, tzinfo=_tz())
    try:
        minutes = int(form.get("duration_min") or settings.default_duration_min)
    except (TypeError, ValueError):
        raise ValueError("duration") from None
    if not 5 <= minutes <= 24 * 60:
        raise ValueError("duration")
    return Parsed(title, day, start, minutes, None)


async def add_reminder(bot: Bot, form: dict[str, Any]) -> dict[str, Any]:
    """Message in the topic, event in Google, row in `reminders`, copy here. A Google failure
    takes the message back, so nothing half-made stays behind."""
    if not settings.reminders_ready:
        raise ValueError("calendar")
    area: str | None = str(form.get("area") or "")
    if area and area not in AREAS:
        raise ValueError("area")
    p = checked(form)
    if not area:  # a reminder is common, as in Telegram: the list is only for the wiki and filters
        try:
            area = await llm.reminder_area(p.title)
        except llm.LlmError as exc:  # the next read of Google asks again
            log.warning("reminder_area_failed", error=str(exc)[:200])
            area = None
    when = format_when(p, llm.now_local())
    chat = settings.group_id
    async with reminders._lock:
        sent = await tg.retry_flood(lambda: bot.send_message(
            chat, f"📅 {when}\n{p.title}\n(из веба)", message_thread_id=settings.topic_reminders))
        msg_id = int(sent.message_id)
        eid = gcal.event_id(chat, msg_id)
        try:
            await gcal.get_calendar().upsert(
                eid, build_event(p, p.title, tg.message_link(chat, msg_id)))
        except gcal.CalendarError:
            await tg.delete(bot, chat, msg_id)
            raise
        await db.reminder_upsert(chat, msg_id, p.title, False)
        await db.reminder_update(chat, msg_id, status="done", event_id=eid, title=p.title,
                                 summary=when, area=area, reply_msg_id=msg_id)
        await remember_reminder(eid, p, area)
    log.info("reminder_web_added", msg_id=msg_id, when=when, area=area)
    return {"id": eid, "title": p.title, "when": when, "area": area,
            "link": tg.message_link(chat, msg_id)}


async def delete_event(bot: Bot, eid: str) -> None:
    """Remove an event from Google and the copy; a bot reminder also loses its messages."""
    async with reminders._lock:
        reminder = await db.reminder_by_event(eid)
        await gcal.get_calendar().delete(eid)
        await db.event_delete(eid)
        if reminder is not None:
            await db.reminder_update(reminder["chat_id"], reminder["msg_id"], status="deleted")
            for mid in {reminder["msg_id"], reminder["reply_msg_id"]} - {None}:
                await tg.delete(bot, reminder["chat_id"], mid)
    log.info("calendar_event_deleted", event_id=eid, reminder=reminder is not None)


async def calendar_loop() -> None:
    if not settings.reminders_ready:
        log.info("calendar_sync_disabled")
        return
    while True:
        try:
            await sync_once()
        except Exception as exc:  # noqa: BLE001
            log.warning("calendar_sync_failed", error=repr(exc)[:300])
        await asyncio.sleep(SYNC_EVERY_SEC)
