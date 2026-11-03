"""Task topics: lists with a status, unlike reminders, which fire once in the calendar.

Every message in a task topic (typed or dictated) is a task. Flow:
  store row → card with buttons under the message → Haiku fills in title, due date and person.
The row is written first, so a task survives a failure of the model: it stays usable under
its raw text and the background loop parses it later. A task needs no date, so nothing is
asked back. Edits update the same task and the same card; closing is a button, not `/del`.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
from dataclasses import dataclass
from typing import Any

import structlog
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters

from bridge import db, llm, tg
from bridge.reminders import DAYS, MAX_DAYS_AHEAD, MONTHS
from config import settings

log = structlog.get_logger(__name__)

CALLBACK = "task:"
AREAS = {"work": "Работа", "personal": "Личное"}
ICONS = {"open": "☐", "waiting": "⏳", "done": "✅", "dropped": "🗑"}
CLOSED = ("done", "dropped")
TITLE_LIMIT = 100
PERSON_LIMIT = 40
MAX_ATTEMPTS = 8
# Lines per digest section: enough to act on. Long titles can still fill a message, so the
# lines also share a budget that leaves room for headings under Telegram's 4096 characters.
DIGEST_LINES = 10
UNDATED_LINES = 5
DIGEST_BUDGET = 3700
TOASTS = {"done": "Готово", "drop": "Убрано", "wait": "Ждём", "open": "Вернул",
          "tomorrow": "На завтра", "monday": "На понедельник", "week": "На неделю вперёд",
          "nodate": "Без срока"}
VIEWS = ("menu", "back")

lock = asyncio.Lock()


@dataclass(frozen=True)
class Parsed:
    title: str
    due: str | None
    person: str | None
    waiting: bool


def raw_title(text: str) -> str:
    return " ".join(text.split())[:TITLE_LIMIT]


def parse_result(raw: dict[str, Any], text: str, today: dt.date) -> Parsed:
    """Validate the model's output. A doubtful field is dropped: a task can live without it."""
    title = (raw.get("title") or "").strip()[:TITLE_LIMIT] or raw_title(text)
    try:
        day: dt.date | None = dt.date.fromisoformat(str(raw.get("due")))
    except ValueError:
        day = None
    if day and not today <= day <= today + dt.timedelta(days=MAX_DAYS_AHEAD):
        day = None
    person = (raw.get("person") or "").strip()[:PERSON_LIMIT] or None
    return Parsed(title, day.isoformat() if day else None, person, raw.get("waiting") is True)


def format_day(iso: str, today: dt.date) -> str:
    day = dt.date.fromisoformat(iso)
    year = f" {day.year}" if day.year != today.year else ""
    return f"{DAYS[day.weekday()]} {day.day} {MONTHS[day.month - 1]}{year}"


def card(row: dict[str, Any], today: dt.date) -> str:
    meta = []
    if row["due"]:
        meta.append(f"📅 {format_day(row['due'], today)}")
    if row["person"]:
        meta.append(f"👤 {row['person']}")
    body = f"{ICONS[row['status']]} {row['title']}"
    if meta:
        body += "\n" + " · ".join(meta)
    prefix = f"🎙 {row['text']}\n\n" if row["voice"] else ""
    return (prefix + body)[:3900]


def keyboard(row: dict[str, Any], menu: bool = False) -> InlineKeyboardMarkup:
    if row["status"] in CLOSED:
        rows = [[("↩ Вернуть", "open")]]
    elif menu:
        rows = [
            [("Завтра", "tomorrow"), ("Понедельник", "monday")],
            [("Через неделю", "week"), ("Без срока", "nodate")],
            [("← Назад", "back")],
        ]
    else:
        wait = ("☐ Не жду", "open") if row["status"] == "waiting" else ("⏳ Жду", "wait")
        rows = [[("✅ Готово", "done"), ("⏰ Перенести", "menu")], [wait, ("🗑 Убрать", "drop")]]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"{CALLBACK}{row['id']}:{action}")
         for label, action in line]
        for line in rows
    ])


def changes(action: str, today: dt.date) -> dict[str, Any]:
    """Columns a button changes."""
    if action == "done":
        return {"status": "done", "closed_at": db.now()}
    if action == "drop":
        return {"status": "dropped", "closed_at": db.now()}
    if action == "wait":
        return {"status": "waiting"}
    if action == "open":
        return {"status": "open", "closed_at": None}
    if action == "nodate":
        return {"due": None}
    days = {"tomorrow": 1, "week": 7, "monday": 7 - today.weekday()}[action]
    return {"due": (today + dt.timedelta(days=days)).isoformat()}


async def show(bot: Bot, row: dict[str, Any], menu: bool = False) -> None:
    """Edit the card if there is one, else post it under the task's message."""
    text = card(row, llm.now_local().date())
    markup = keyboard(row, menu)
    chat_id, rid = row["chat_id"], row["reply_msg_id"]
    try:
        if rid:
            try:
                await tg.retry_flood(lambda: bot.edit_message_text(
                    text, chat_id=chat_id, message_id=rid, reply_markup=markup
                ))
                return
            except TelegramBadRequest as exc:
                if "not modified" in exc.message:
                    return
                # our card was deleted: fall through and send a fresh one
        # A task typed into Obsidian has no message to answer: its card stands alone.
        reply = ReplyParameters(
            message_id=row["msg_id"], allow_sending_without_reply=True
        ) if row["msg_id"] else None
        sent = await tg.retry_flood(lambda: bot.send_message(
            chat_id, text, message_thread_id=settings.task_topics[row["area"]],
            reply_parameters=reply, reply_markup=markup,
        ))
        await db.task_update(row["id"], reply_msg_id=sent.message_id)
    except Exception as exc:  # noqa: BLE001 — the digest still shows a task without a card
        log.warning("task_card_failed", task=row["id"], error=repr(exc))


async def _failed(bot: Bot, row: dict[str, Any], exc: llm.LlmError) -> None:
    attempts = row["attempts"] + 1
    final = exc.permanent or attempts >= MAX_ATTEMPTS
    log.warning("task_parse_failed", task=row["id"], attempts=attempts, final=final,
                error=str(exc)[:200])
    await db.task_update(row["id"], parse_state="failed" if final else "retry",
                         attempts=attempts, last_error=str(exc)[:300])
    if attempts == 1 or final:
        await show(bot, row)
        await tg.react(bot, row["chat_id"], row["msg_id"], "🤷" if final else "👀")


async def accept(area: str, chat_id: int, msg_id: int, text: str, *, voice: bool) -> int:
    """Store first: whatever happens to the model afterwards, the task exists."""
    return await db.task_upsert(area, chat_id, msg_id, text, raw_title(text), voice)


async def process(bot: Bot, task_id: int) -> None:
    async with lock:
        row = await db.task_get(task_id)
        if row is None or row["parse_state"] not in ("new", "retry"):
            return
        now = llm.now_local()
        try:
            parsed = parse_result(await llm.parse_task(row["text"], now), row["text"], now.date())
        except llm.LlmError as exc:
            await _failed(bot, row, exc)
            return
        fields: dict[str, Any] = {
            "title": parsed.title, "parse_state": "done", "attempts": 0, "last_error": None,
            # An edit that names no date must not wipe one set with the buttons.
            "due": parsed.due or row["due"], "person": parsed.person or row["person"],
        }
        if parsed.waiting and row["status"] == "open":
            fields["status"] = "waiting"
        await db.task_update(task_id, **fields)
        row = await db.task_get(task_id)
        assert row is not None
        await show(bot, row)
        await tg.react(bot, row["chat_id"], row["msg_id"], "👌")
        log.info("task_saved", task=task_id, area=row["area"], due=row["due"])


async def press(bot: Bot, data: str) -> str:
    """A button under a card. Returns the text of the toast."""
    try:
        raw_id, action = data.removeprefix(CALLBACK).split(":")
        task_id = int(raw_id)
    except ValueError:
        return ""
    if action not in TOASTS and action not in VIEWS:
        return ""
    row = await db.task_get(task_id)
    if row is None:
        return "Задача не найдена"
    if action in TOASTS:
        await db.task_update(task_id, **changes(action, llm.now_local().date()))
        row = await db.task_get(task_id)
        assert row is not None
    await show(bot, row, menu=action == "menu")
    log.info("task_button", task=task_id, action=action)
    return TOASTS.get(action, "")


def checked(form: dict[str, Any]) -> dict[str, Any]:
    """Fields sent by the web, as columns. Raises ValueError naming the bad field.

    Unlike the model's guess, a date typed by the owner is kept even if it has passed.
    """
    out: dict[str, Any] = {}
    if "title" in form:
        out["title"] = raw_title(str(form["title"] or ""))
        if not out["title"]:
            raise ValueError("title")
    if "due" in form:
        try:
            day = dt.date.fromisoformat(str(form["due"])) if form["due"] else None
        except ValueError:
            raise ValueError("due") from None
        if day and not 2000 <= day.year <= 2100:
            raise ValueError("due")
        out["due"] = day.isoformat() if day else None
    if "person" in form:
        out["person"] = " ".join(str(form["person"] or "").split())[:PERSON_LIMIT] or None
    if "status" in form:
        if form["status"] not in ICONS:
            raise ValueError("status")
        out["status"] = form["status"]
    return out


async def add(bot: Bot, area: str, form: dict[str, Any]) -> dict[str, Any]:
    """A task from the web form. Its card stands alone in the topic, like one from Obsidian."""
    if area not in AREAS:
        raise ValueError("area")
    fields = checked({"status": "open", **form})
    if "title" not in fields:
        raise ValueError("title")
    async with lock:
        task_id = await db.task_create(
            area, settings.group_id, fields["title"], fields["status"],
            fields.get("due"), fields.get("person"),
        )
    row = await db.task_get(task_id)
    assert row is not None
    await show(bot, row)
    log.info("task_web_added", task=task_id, area=area)
    return row


async def change(bot: Bot, task_id: int, form: dict[str, Any]) -> dict[str, Any] | None:
    """An edit from the web. None if there is no such task."""
    fields = checked(form)
    async with lock:
        row = await db.task_get(task_id)
        if row is None:
            return None
        fields = {k: v for k, v in fields.items() if row[k] != v}
        if "status" in fields:
            fields["closed_at"] = db.now() if fields["status"] in CLOSED else None
        if "title" in fields and row["parse_state"] != "done":
            fields["parse_state"] = "done"  # the model must not overwrite a typed title
        if fields:
            await db.task_update(task_id, **fields)
            row = await db.task_get(task_id)
            assert row is not None
    if fields:
        await show(bot, row)
        log.info("task_web_changed", task=task_id, fields=sorted(fields))
    return row


def _line(row: dict[str, Any], today: dt.date) -> str:
    title = html.escape(row["title"])
    target = row["reply_msg_id"] or row["msg_id"]
    text = f'<a href="{tg.message_link(row["chat_id"], target)}">{title}</a>' if target else title
    extra = []
    if row["due"] and row["due"] != today.isoformat():
        extra.append(format_day(row["due"], today))
    if row["person"]:
        extra.append(html.escape(row["person"]))
    return f"• {text}" + (f" ({', '.join(extra)})" if extra else "")


def digest(
    area: str, rows: list[dict[str, Any]], today: dt.date, full: bool = False
) -> str | None:
    """The day's view of a list; `full` also lists tasks with a later due date."""
    iso = today.isoformat()
    waiting = [r for r in rows if r["status"] == "waiting"]
    open_rows = [r for r in rows if r["status"] == "open"]
    ahead = [r for r in open_rows if r["due"] and r["due"] > iso]
    sections = [
        ("🔥 Просрочено", [r for r in open_rows if r["due"] and r["due"] < iso], DIGEST_LINES),
        ("📅 Сегодня", [r for r in open_rows if r["due"] == iso], DIGEST_LINES),
        ("⏳ Жду", waiting, DIGEST_LINES),
        ("🗂 Без срока", [r for r in open_rows if not r["due"]], UNDATED_LINES),
    ]
    if full:
        sections.append(("🗓 Впереди", ahead, DIGEST_LINES))
    lines: list[str] = []
    room = DIGEST_BUDGET
    for head, items, limit in sections:
        if not items:
            continue
        shown = []
        for r in items[:limit]:
            line = _line(r, today)
            room -= len(tg.html_to_plain(line)) + 1
            if room < 0:
                break
            shown.append(line)
        lines += ["", head, *shown]
        if len(items) > len(shown):
            lines.append(f"…и ещё {len(items) - len(shown)}")
    if not lines:
        return None
    if ahead and not full:
        lines += ["", f"Впереди со сроком: {len(ahead)}"]
    return f"📋 <b>{AREAS[area]}</b> · {format_day(iso, today)}\n" + "\n".join(lines)


async def send_digest(bot: Bot, area: str, full: bool = False) -> bool:
    """Post the list into its topic. False if there is nothing to show."""
    rows = await db.tasks_active(area)
    text = digest(area, rows, llm.now_local().date(), full)
    if text is None:
        return False
    await tg.send_html(bot, settings.group_id, settings.task_topics[area], text)
    return True


async def digest_once(bot: Bot) -> None:
    """The morning digest, at most once a day. A bot that was down sends it on return."""
    now = llm.now_local()
    if now.hour < settings.digest_hour:
        return
    today = now.date().isoformat()
    for area, topic in settings.task_topics.items():
        key = f"digest:{area}"
        if not topic or (area == "work" and now.weekday() >= 5):
            continue
        if await db.kv_get(key) != today:
            await send_digest(bot, area)
            await db.kv_set(key, today)


def _retry_wait(row: dict[str, Any]) -> float:
    if row["parse_state"] == "new":
        return 30.0  # a handler normally finishes within seconds; this covers a crash
    return float(min(60 * 2 ** min(row["attempts"], 4), 900))


async def retry_once(bot: Bot) -> int:
    """Parse rows that a crash or a transient failure left behind. Returns rows attempted."""
    done = 0
    now = dt.datetime.now(dt.timezone.utc)
    for row in await db.tasks_unparsed():
        age = (now - dt.datetime.fromisoformat(row["updated_at"])).total_seconds()
        if age >= _retry_wait(row):
            await process(bot, row["id"])
            done += 1
    return done


async def tasks_loop(bot: Bot) -> None:
    if not any(settings.task_topics.values()):
        log.info("tasks_disabled")
        return
    while True:
        await asyncio.sleep(30)
        for step in (retry_once, digest_once):
            try:
                await step(bot)
            except Exception as exc:  # noqa: BLE001
                log.warning("tasks_loop_failed", step=step.__name__, error=repr(exc))
