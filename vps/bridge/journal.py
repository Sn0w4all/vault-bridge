"""The day's tasks and reminders → one journal note per list in the vault's Inbox.

The wiki on the Mac reads Inbox, so this is how the tracker and the calendar reach it. A
journal holds what happened, not the lists: those live in TWH/Tasks and change all day.
One note per finished day and list, written once the day is over; it is rebuilt from the
database every time, so a crash before the day is marked written just writes it again.
Events added in Google Calendar itself come from its copy (bridge/calendar_sync.py).
The Mac compiles it like a Telegram record (`compiled: false`) and tags nothing in it.
"""
from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import structlog

from bridge import db, llm, tg, vault
from bridge.tasks import AREAS
from config import settings

log = structlog.get_logger(__name__)

KV_DAY = "journal_day"
CHECK_EVERY_SEC = 300
STATUS = {"open": "в работе", "waiting": "жду", "done": "сделано", "dropped": "снято"}
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря")
# The owner's own tasks: naming the owner in every line would only add noise.
OWNER = {"я", "мне", "сам"}
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def _tz() -> ZoneInfo:
    return ZoneInfo(settings.tz)


def day_bounds(day: dt.date) -> tuple[str, str]:
    """[start, end) of a local day as UTC ISO strings, the format the database keeps."""
    start = dt.datetime.combine(day, dt.time(), tzinfo=_tz())
    end = start + dt.timedelta(days=1)
    return (start.astimezone(dt.UTC).isoformat(timespec="seconds"),
            end.astimezone(dt.UTC).isoformat(timespec="seconds"))


def _day_of(iso: str | None) -> dt.date | None:
    return dt.datetime.fromisoformat(iso).astimezone(_tz()).date() if iso else None


def _date(iso: str | None) -> str:
    return dt.date.fromisoformat(iso).strftime("%d.%m.%Y") if iso else "без срока"


def _who(person: str | None) -> str | None:
    return None if not person or person.strip().lower() in OWNER else person.strip()


def _line(task: dict[str, Any], extra: str = "") -> str:
    parts = [task["title"]]
    if task.get("due"):
        parts.append(f"срок {_date(task['due'])}")
    if who := _who(task.get("person")):
        parts.append(f"👤 {who}")
    if extra:
        parts.append(extra)
    line = " · ".join(parts)
    if task.get("chat_id") and task.get("msg_id"):
        line += f" · [сообщение]({tg.message_link(task['chat_id'], task['msg_id'])})"
    return f"- {line}"


def _changes(task: dict[str, Any], events: list[dict[str, Any]]) -> list[str]:
    """Net change of the day per field: the first old value against the last new one."""
    first: dict[str, Any] = {}
    last: dict[str, Any] = {}
    for e in events:
        # The raw message turned into a title is parsing, not a rename.
        if e["field"] == "title" and e["old"] == task.get("text"):
            continue
        first.setdefault(e["field"], e["old"])
        last[e["field"]] = e["new"]
    out = []
    for field in ("title", "due", "person", "status"):
        if field not in last or first[field] == last[field]:
            continue
        old, new = first[field], last[field]
        if field == "title":
            out.append(f"было «{old}»")
        elif field == "due":
            out.append(f"срок {_date(old)} → {_date(new)}")
        elif field == "person":
            out.append(f"исполнитель {_who(old) or 'я'} → {_who(new) or 'я'}")
        elif new not in ("done", "dropped"):  # closing has its own section
            out.append(f"{STATUS.get(old, old)} → {STATUS.get(new, new)}")
    return out


async def _areas_of(reminders: list[dict[str, Any]]) -> None:
    """Ask the model once per reminder; the answer is kept, a failure is retried next time."""
    for r in reminders:
        if r.get("area"):
            continue
        area = await llm.reminder_area(r["title"] or r["text"])
        await db.reminder_update(r["chat_id"], r["msg_id"], area=area)
        r["area"] = area


async def _areas_of_events(added: list[dict[str, Any]]) -> None:
    for e in added:
        if not e.get("area"):
            e["area"] = await llm.reminder_area(e["title"])
            await db.event_set_area(e["id"], e["area"])


def _event_when(e: dict[str, Any]) -> str:
    """Local start of a Google event: «Пт 6 ноября» or «Пт 6 ноября, 11:00»."""
    start = dt.datetime.fromisoformat(e["start"])
    head = f"{WEEKDAYS[start.weekday()]} {start.day} {MONTHS[start.month - 1]}"
    return head if e["all_day"] else f"{head}, {start:%H:%M}"


async def build_day(day: dt.date) -> dict[str, str]:
    """{area: note text} for the lists that had anything that day."""
    start, end = day_bounds(day)
    events: dict[int, list[dict[str, Any]]] = {}
    for e in await db.task_events_between(start, end):
        events.setdefault(e["task_id"], []).append(e)
    reminders = await db.reminders_created_between(start, end)
    await _areas_of(reminders)
    added = await db.events_added_between(start, end)  # made in Google itself, not by the bot
    await _areas_of_events(added)
    touched = await db.tasks_touched_between(start, end)

    notes = {}
    for area, title in AREAS.items():
        new, done, dropped, changed = [], [], [], []
        for t in touched:
            if t["area"] != area:
                continue
            created = _day_of(t["created_at"]) == day
            closed = _day_of(t.get("closed_at")) == day and t["status"] in ("done", "dropped")
            if closed:
                (done if t["status"] == "done" else dropped).append(
                    _line(t, "поставлена в тот же день" if created else ""))
            elif created:
                # Only "waiting" says something about the day; a later close has its own day.
                new.append(_line(t, STATUS["waiting"] if t["status"] == "waiting" else ""))
            elif diff := _changes(t, events.get(t["id"], [])):
                changed.append(_line(t, "; ".join(diff)))
        calendar = [
            f"- {r['title'] or r['text']} · {r['summary'] or 'дата в календаре'}"
            f" · [сообщение]({tg.message_link(r['chat_id'], r['msg_id'])})"
            for r in reminders if r["area"] == area
        ] + [f"- {e['title']} · {_event_when(e)} · из Google Calendar"
             for e in added if e["area"] == area]
        sections = [("Новые задачи", new), ("Сделано", done), ("Снято", dropped),
                    ("Изменения", changed), ("Напоминания в календаре", calendar)]
        body = [f"## {name}\n" + "\n".join(lines) for name, lines in sections if lines]
        if not body:
            continue
        written = llm.now_local().isoformat(timespec="seconds")
        notes[area] = "\n".join([
            "---", "source: journal", f"block: {area}", f"day: {day.isoformat()}",
            f"created: {written}", "compiled: false", "---", "",
            f"# Дела за {day.day} {MONTHS[day.month - 1]} {day.year} · {title}", "",
            "\n\n".join(body), "",
        ])
    return notes


def note_path(area: str, day: dt.date) -> Path:
    folder = vault.inbox_dir(area)
    assert folder is not None
    return folder / f"{day.isoformat()}_дела.md"


async def write_day(day: dt.date) -> int:
    """Write the day's notes; a list left with nothing (say, a reminder moved to the other
    list on a rebuild) loses its old note, or the wiki would keep a wrong line."""
    notes = await build_day(day)
    for area in AREAS:
        path = note_path(area, day)
        if area not in notes:
            if path.exists():
                await asyncio.to_thread(path.unlink)
                log.info("journal_removed", note=path.name, area=area)
            continue
        await asyncio.to_thread(
            vault.write_atomic, path, lambda tmp, t=notes[area]: tmp.write_text(t, encoding="utf-8"))
        log.info("journal_written", note=path.name, area=area)
    return len(notes)


async def write_due() -> int:
    """Every finished day not written yet, oldest first. The first run starts at the oldest
    task or reminder, so the wiki also gets what happened before the journal existed."""
    yesterday = llm.now_local().date() - dt.timedelta(days=1)
    last = await db.kv_get(KV_DAY)
    if last:
        day = dt.date.fromisoformat(last) + dt.timedelta(days=1)
    else:
        first = await db.first_tracked_at()
        if first is None:
            return 0
        day = _day_of(first)  # type: ignore[assignment]
    written = 0
    while day <= yesterday:
        written += await write_day(day)
        await db.kv_set(KV_DAY, day.isoformat())
        day += dt.timedelta(days=1)
    return written


async def journal_loop() -> None:
    if not (settings.task_journal and settings.vault_dir):
        log.info("journal_disabled")
        return
    while True:
        try:
            await write_due()
        except Exception as exc:  # noqa: BLE001
            log.warning("journal_failed", error=repr(exc))
        await asyncio.sleep(CHECK_EVERY_SEC)
