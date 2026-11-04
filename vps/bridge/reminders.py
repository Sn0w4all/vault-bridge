"""Reminders topic → Google Calendar.

Every message in the reminders topic (typed or dictated) is a reminder. Flow:
  store row → Haiku reads the text → code validates it → calendar upsert → reply in the topic.
Edits update the same event and the same bot reply; `/del` removes the event. A failure that
may pass (network, 5xx, rate limit) leaves the row in 'retry' for the background loop; an
unclear date is asked back ('needs_info') and the user's reply is merged into the original.
"""
from __future__ import annotations

import asyncio
import datetime as dt
from dataclasses import dataclass
from typing import Any

import structlog
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, ReplyParameters

from bridge import db, gcal, llm, tg
from config import settings

log = structlog.get_logger(__name__)

DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря")
MAX_ATTEMPTS = 8
# An all-day event "starts" at 00:00, so 900 min before = 09:00 the previous day.
ALL_DAY_POPUP_MIN = 900
MAX_DAYS_AHEAD = 730
GENERIC_TITLES = {"напоминание", "напомнить", "напомни", "reminder"}

_lock = asyncio.Lock()


class Clarify(Exception):
    """The text does not pin down a usable date; `question` goes back to the user."""

    def __init__(self, question: str) -> None:
        super().__init__(question)
        self.question = question


@dataclass(frozen=True)
class Parsed:
    title: str
    day: dt.date
    start: dt.datetime | None  # tz-aware; None = all-day
    duration_min: int
    assumption: str | None

    @property
    def all_day(self) -> bool:
        return self.start is None


def parse_result(raw: dict[str, Any], now: dt.datetime) -> Parsed:
    """Validate the model's output; anything doubtful becomes a question, never a guess."""
    ask = (raw.get("clarification") or "").strip()
    if ask:
        raise Clarify(ask)
    title = (raw.get("title") or "").strip()[:80]
    try:
        day = dt.date.fromisoformat(str(raw.get("date")))
    except ValueError:
        raise Clarify("На какую дату поставить напоминание?") from None
    if not title or title.lower() in GENERIC_TITLES:
        raise Clarify("О чём напомнить?")

    start = None
    if raw.get("time"):
        try:
            t = dt.datetime.strptime(str(raw["time"]), "%H:%M").time()
        except ValueError:
            raise Clarify("Не понял время. Во сколько напомнить?") from None
        start = dt.datetime.combine(day, t, tzinfo=now.tzinfo)

    if start and start < now - dt.timedelta(minutes=1):
        raise Clarify(f"Это время уже прошло ({day:%d.%m} {start:%H:%M}). На когда поставить?")
    if not start and day < now.date():
        raise Clarify(f"Дата {day:%d.%m.%Y} уже прошла. На когда поставить?")
    if day > now.date() + dt.timedelta(days=MAX_DAYS_AHEAD):
        raise Clarify(f"{day:%d.%m.%Y} слишком далеко. Проверь дату.")

    try:
        duration = int(raw.get("duration_min") or settings.default_duration_min)
    except (TypeError, ValueError):
        duration = settings.default_duration_min
    duration = max(5, min(duration, 24 * 60))
    assumption = (raw.get("assumption") or "").strip()[:90] or None
    return Parsed(title, day, start, duration, assumption)


def format_when(p: Parsed, now: dt.datetime) -> str:
    year = f" {p.day.year}" if p.day.year != now.year else ""
    head = f"{DAYS[p.day.weekday()]} {p.day.day} {MONTHS[p.day.month - 1]}{year}"
    if p.start is None:
        return f"{head}, на весь день"
    end = p.start + dt.timedelta(minutes=p.duration_min)
    return f"{head}, {p.start:%H:%M}–{end:%H:%M}"


def build_event(p: Parsed, text: str, link: str) -> dict[str, Any]:
    if p.start is not None:
        end = p.start + dt.timedelta(minutes=p.duration_min)
        start_f = {"dateTime": p.start.isoformat(), "timeZone": settings.tz}
        end_f = {"dateTime": end.isoformat(), "timeZone": settings.tz}
        minutes = settings.popup_minutes
    else:
        start_f = {"date": p.day.isoformat()}
        end_f = {"date": (p.day + dt.timedelta(days=1)).isoformat()}
        minutes = ALL_DAY_POPUP_MIN
    return {
        "summary": p.title,
        "description": f"{text}\n\nTelegram: {link}",
        "start": start_f,
        "end": end_f,
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": minutes}]},
    }


async def _send_or_edit(bot: Bot, row: dict[str, Any], text: str) -> int | None:
    """Edit our earlier reply if there is one, else reply under the user's message."""
    chat_id, rid = row["chat_id"], row["reply_msg_id"]
    try:
        if rid:
            try:
                await tg.retry_flood(
                    lambda: bot.edit_message_text(text, chat_id=chat_id, message_id=rid)
                )
                return int(rid)
            except TelegramBadRequest as exc:
                if "not modified" in exc.message:
                    return int(rid)
                # our reply was deleted: fall through and send a fresh one
        sent = await tg.retry_flood(
            lambda: bot.send_message(
                chat_id, text, message_thread_id=settings.topic_reminders,
                reply_parameters=ReplyParameters(
                    message_id=row["msg_id"], allow_sending_without_reply=True
                ),
            )
        )
        return int(sent.message_id)
    except Exception as exc:  # noqa: BLE001 — Telegram trouble must not undo the calendar write
        log.warning("reminder_reply_failed", msg_id=row["msg_id"], error=repr(exc))
        return int(rid) if rid else None


def _compose(row: dict[str, Any], body: str) -> str:
    prefix = f"🎙 {row['text']}\n\n" if row["voice"] else ""
    return (prefix + body)[:3900]


async def _answer(bot: Bot, row: dict[str, Any], body: str, *, react: str, **fields: Any) -> None:
    # Record the state first: a crash before the reply loses only the chat message.
    await db.reminder_update(row["chat_id"], row["msg_id"], attempts=0, last_error=None, **fields)
    reply_id = await _send_or_edit(bot, row, _compose(row, body))
    if reply_id and reply_id != row["reply_msg_id"]:
        await db.reminder_update(row["chat_id"], row["msg_id"], reply_msg_id=reply_id)
    await tg.react(bot, row["chat_id"], row["msg_id"], react)


async def _failed(bot: Bot, row: dict[str, Any], exc: Exception, permanent: bool) -> None:
    attempts = row["attempts"] + 1
    log.warning("reminder_failed", msg_id=row["msg_id"], attempts=attempts,
                permanent=permanent, error=str(exc)[:200])
    if permanent or attempts >= MAX_ATTEMPTS:
        await db.reminder_update(row["chat_id"], row["msg_id"], status="failed",
                                 attempts=attempts, last_error=str(exc)[:300])
        reply_id = await _send_or_edit(
            bot, row, _compose(row, f"⚠️ Не удалось создать событие: {str(exc)[:160]}")
        )
        if reply_id and reply_id != row["reply_msg_id"]:
            await db.reminder_update(row["chat_id"], row["msg_id"], reply_msg_id=reply_id)
        await tg.react(bot, row["chat_id"], row["msg_id"], "🤷")
        return
    await db.reminder_update(row["chat_id"], row["msg_id"], status="retry",
                             attempts=attempts, last_error=str(exc)[:300])
    if attempts == 1:
        await tg.react(bot, row["chat_id"], row["msg_id"], "👀")  # "seen, will retry"


async def process(bot: Bot, chat_id: int, msg_id: int) -> None:
    async with _lock:
        row = await db.reminder_get(chat_id, msg_id)
        if row is None or row["status"] not in ("new", "retry"):
            return
        now = llm.now_local()
        try:
            parsed = parse_result(await llm.parse_reminder(row["text"], now), now)
        except Clarify as q:
            await _answer(bot, row, f"🤔 {q.question}", react="🤔", status="needs_info")
            return
        except llm.LlmError as exc:
            await _failed(bot, row, exc, exc.permanent)
            return

        eid = row["event_id"] or gcal.event_id(chat_id, msg_id)
        try:
            await gcal.get_calendar().upsert(
                eid, build_event(parsed, row["text"], tg.message_link(chat_id, msg_id))
            )
        except gcal.CalendarError as exc:
            await _failed(bot, row, exc, exc.permanent)
            return

        body = f"📅 {format_when(parsed, now)}\n{parsed.title}"
        if parsed.assumption:
            body += f"\n({parsed.assumption})"
        await _answer(bot, row, body, react="👌", status="done", event_id=eid,
                      title=parsed.title, summary=format_when(parsed, now))
        from bridge import calendar_sync  # imports this module
        try:  # the web's copy only: the next read of Google brings it anyway
            await calendar_sync.remember_reminder(eid, parsed, row.get("area"))
        except Exception as exc:  # noqa: BLE001
            log.warning("reminder_copy_failed", msg_id=msg_id, error=repr(exc))
        log.info("reminder_created", msg_id=msg_id, when=format_when(parsed, now))


async def submit(
    bot: Bot, chat_id: int, msg_id: int, text: str, *, voice: bool, reply_to: int | None = None
) -> None:
    """A new or edited reminder. A reply to our clarifying question extends the original."""
    if reply_to is not None:
        asked = await db.reminder_by_reply(chat_id, reply_to)
        if asked is not None and asked["status"] == "needs_info":
            text = f"{asked['text']}. {text}"
            msg_id, voice = asked["msg_id"], asked["voice"]
    await db.reminder_upsert(chat_id, msg_id, text, voice)
    await process(bot, chat_id, msg_id)


async def remove(bot: Bot, command: Message) -> None:
    """`/del` as a reply to a reminder (or to our answer): drop the event and the messages."""
    target = command.reply_to_message
    if target is None or target.message_id == command.message_thread_id:
        await command.reply("Ответь /del на напоминание, которое нужно удалить.")
        return
    chat_id = command.chat.id
    row = await db.reminder_get(chat_id, target.message_id) or await db.reminder_by_reply(
        chat_id, target.message_id
    )
    if row is None:
        await command.reply("Не нашёл такое напоминание.")
        return
    async with _lock:
        if row["event_id"]:
            try:
                await gcal.get_calendar().delete(row["event_id"])
            except gcal.CalendarError as exc:
                await command.reply(f"⚠️ Не удалось удалить событие из календаря: {str(exc)[:120]}")
                return
        await db.reminder_update(chat_id, row["msg_id"], status="deleted")
        if row["event_id"]:
            await db.event_delete(row["event_id"])
    for mid in (row["msg_id"], row["reply_msg_id"], command.message_id):
        if mid:
            await tg.delete(bot, chat_id, mid)
    log.info("reminder_deleted", msg_id=row["msg_id"])


def _retry_wait(row: dict[str, Any]) -> float:
    if row["status"] == "new":
        return 30.0  # a handler normally finishes within seconds; this covers a crash
    return float(min(60 * 2 ** min(row["attempts"], 4), 900))


async def retry_once(bot: Bot) -> int:
    """Process rows that a crash or a transient failure left behind. Returns rows attempted."""
    done = 0
    now = dt.datetime.now(dt.timezone.utc)
    for row in await db.reminders_unfinished():
        age = (now - dt.datetime.fromisoformat(row["updated_at"])).total_seconds()
        if age >= _retry_wait(row):
            await process(bot, row["chat_id"], row["msg_id"])
            done += 1
    return done


async def reminders_loop(bot: Bot) -> None:
    if not settings.reminders_ready:
        log.info("reminders_disabled", topic=settings.topic_reminders,
                 llm=bool(settings.anthropic_api_key), calendar=bool(settings.google_calendar_id))
        return
    while True:
        await asyncio.sleep(30)
        try:
            await retry_once(bot)
        except Exception as exc:  # noqa: BLE001
            log.warning("reminders_loop_failed", error=repr(exc))
