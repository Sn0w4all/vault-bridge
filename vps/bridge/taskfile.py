"""Task lists as Obsidian Tasks files, `TWH/Tasks/Работа.md` and `Личное.md`. Tracker step Б.

The `tasks` table stays the truth; a file is its copy that the owner may edit. Every tick:
  the file changed since we wrote it → take the edits into the table → rewrite the file.
What we wrote last is kept in `kv`, so an edit is a difference from it, not from the table:
a button pressed in Telegram meanwhile is not mistaken for an edit in the file.

Rules of an edit:
- a line without 🆔 is a new task, with a card in Telegram;
- a changed checkbox, title, 📅 or 👤 changes the task;
- a removed line drops the task. Many removed lines at once look like a broken sync: then
  nothing is dropped, the file is rewritten whole and the tech topic hears about it;
- both sides changed one field: closing wins, otherwise the later change.
Closed tasks leave the file and stay in the table.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from aiogram import Bot

from bridge import db, tasks, tg, vault
from config import settings

log = structlog.get_logger(__name__)

FIELDS = ("status", "title", "due", "person")
STATUS_OF = {" ": "open", "/": "waiting", "x": "done", "X": "done", "-": "dropped"}
BOX = {"open": " ", "waiting": "/"}
# Obsidian Tasks puts its fields after the description. Ours: 📅 due, 👤 person, 🆔 id.
# The others are the plugin's: done and cancelled dates, created, scheduled, start,
# recurrence, priorities, dependencies. They are read past and not kept.
SIGNS = "🆔📅👤✅❌➕⏳🛫🔁⏫🔼🔽⏬🔺🏁⛔"
_SPLIT = re.compile(f"([{SIGNS}])")
_LINE = re.compile(r"^\s*[-*+] \[(.)\]\s?(.*)$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# `ob` may be writing a file that has just arrived: read it on the next tick.
MIN_AGE_SEC = 5
# Up to this many removed lines are always taken as meant; more than half the list is not.
SAFE_DROPS = 2
CHECK_EVERY_SEC = 30


@dataclass
class Line:
    id: int | None
    status: str
    title: str
    due: str | None
    person: str | None
    bad_due: bool = False


def path_for(area: str) -> Path:
    return Path(settings.vault_dir) / settings.vault_tasks / f"{tasks.AREAS[area]}.md"


def _clean(text: str) -> str:
    """A title or a name as one line without our signs, so it reads back the same."""
    return " ".join(_SPLIT.sub(" ", text.replace("️", "")).split())


def task_line(row: dict[str, Any]) -> str:
    parts = [f"- [{BOX[row['status']]}] {_clean(row['title'])}"]
    if row["due"]:
        parts.append(f"📅 {row['due']}")
    if row["person"]:
        parts.append(f"👤 {_clean(row['person'])}")
    parts.append(f"🆔 {row['id']}")
    return " ".join(parts)


def render(area: str, rows: list[dict[str, Any]]) -> str:
    out = ["---", "type: tasks", f"area: {area}", "---", f"# Задачи · {tasks.AREAS[area]}", ""]
    for head, status in (("## Открытые", "open"), ("## Жду", "waiting")):
        out += [head, *(task_line(r) for r in rows if r["status"] == status), ""]
    return "\n".join(out)


def parse_line(raw: str) -> Line | None:
    m = _LINE.match(raw.replace("️", ""))
    if not m:
        return None
    pieces = _SPLIT.split(m.group(2))
    values = {sign: " ".join(value.split()) for sign, value in zip(pieces[1::2], pieces[2::2])}
    raw_id, due = values.get("🆔", ""), values.get("📅")
    return Line(
        id=int(raw_id) if raw_id.isdigit() else None,
        status=STATUS_OF.get(m.group(1), "open"),
        title=" ".join(pieces[0].split())[: tasks.TITLE_LIMIT],
        due=due if due and _DATE.match(due) else None,
        person=(values.get("👤") or "")[:40] or None,
        bad_due=bool(due) and not _DATE.match(due or ""),
    )


def parse(text: str) -> list[Line]:
    return [line for raw in text.splitlines() if (line := parse_line(raw))]


def snapshot(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(r["id"]): {k: r[k] for k in FIELDS} for r in rows}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def resolve(
    edits: dict[str, Any], base: dict[str, Any], row: dict[str, Any], edited_at: dt.datetime
) -> dict[str, Any]:
    """Columns to change for edits made in the file, against what the table holds now."""
    out: dict[str, Any] = {}
    db_time = dt.datetime.fromisoformat(row["updated_at"])
    for key, value in edits.items():
        if row[key] == value:
            continue
        if row[key] == base[key]:  # only the file changed it
            out[key] = value
        elif key == "status" and (value in tasks.CLOSED) != (row[key] in tasks.CLOSED):
            if value in tasks.CLOSED:
                out[key] = value  # closing wins
        elif edited_at > db_time:
            out[key] = value
    if "status" in out:
        out["closed_at"] = db.now() if out["status"] in tasks.CLOSED else None
    return out


async def _take_edits(
    bot: Bot, area: str, text: str, base: dict[str, dict[str, Any]], edited_at: dt.datetime
) -> list[int]:
    """Edits of the file into the table. Returns the tasks whose cards must change."""
    touched: list[int] = []
    seen: set[str] = set()
    for line in parse(text):
        if line.id is None:
            if line.title:
                touched.append(await db.task_create(
                    area, settings.group_id, line.title, line.status, line.due, line.person
                ))
            continue
        key = str(line.id)
        if key in seen or key not in base:  # a copied line or a task of another list
            continue
        seen.add(key)
        row = await db.task_get(line.id)
        if row is None or row["area"] != area:
            continue
        found = {"status": line.status, "title": line.title or base[key]["title"],
                 "due": base[key]["due"] if line.bad_due else line.due, "person": line.person}
        edits = {k: v for k, v in found.items() if v != base[key][k]}
        if edits and (fields := resolve(edits, base[key], row, edited_at)):
            await db.task_update(line.id, **fields)
            touched.append(line.id)

    gone = [k for k in base if k not in seen]
    if len(gone) > max(SAFE_DROPS, len(base) // 2):
        log.warning("taskfile_mass_removal", area=area, removed=len(gone), of=len(base))
        await tg.notify(bot, f"⚠️ Из файла «{tasks.AREAS[area]}» пропало {len(gone)} задач "
                             f"из {len(base)}. Ничего не убрал, файл восстановлен из базы.")
        return touched
    for key in gone:
        row = await db.task_get(int(key))
        if row and row["status"] not in tasks.CLOSED:
            await db.task_update(row["id"], status="dropped", closed_at=db.now())
            touched.append(row["id"])
    return touched


def _read(path: Path) -> tuple[str, float] | None:
    try:
        return path.read_text(encoding="utf-8"), path.stat().st_mtime
    except FileNotFoundError:
        return None


async def sync_area(bot: Bot, area: str) -> None:
    path = path_for(area)
    key = f"taskfile:{area}"
    state = json.loads(await db.kv_get(key) or "null")
    found = await asyncio.to_thread(_read, path)
    touched: list[int] = []
    if found:
        text, mtime = found
        if state is None or digest(text) != state["hash"]:
            # A clock ahead on another device must not hold the file back for good.
            if 0 <= time.time() - mtime < MIN_AGE_SEC:
                return
            # No record of what we wrote (first run): only new lines count, the table wins.
            base = state["lines"] if state else {}
            edited_at = dt.datetime.fromtimestamp(mtime, dt.timezone.utc)
            touched = await _take_edits(bot, area, text, base, edited_at)
    elif state and state["lines"]:
        await tg.notify(bot, f"⚠️ Файл «{tasks.AREAS[area]}» пропал из волта, восстановил из базы.")

    rows = await db.tasks_active(area)
    fresh = render(area, rows)
    if not found or found[0] != fresh:
        await asyncio.to_thread(
            vault.write_atomic, path, lambda tmp: tmp.write_text(fresh, encoding="utf-8")
        )
    await db.kv_set(key, json.dumps({"hash": digest(fresh), "lines": snapshot(rows)}))

    for task_id in touched:
        row = await db.task_get(task_id)
        if row:
            await tasks.show(bot, row)
    if touched:
        log.info("taskfile_edits", area=area, tasks=touched)


async def sync_once(bot: Bot) -> None:
    async with tasks.lock:
        for area, topic in settings.task_topics.items():
            if topic:
                await sync_area(bot, area)


async def taskfile_loop(bot: Bot) -> None:
    if not (settings.task_files and settings.vault_dir and any(settings.task_topics.values())):
        log.info("taskfile_disabled")
        return
    while True:
        try:
            await sync_once(bot)
        except Exception as exc:  # noqa: BLE001
            log.warning("taskfile_failed", error=repr(exc))
        await asyncio.sleep(CHECK_EVERY_SEC)
