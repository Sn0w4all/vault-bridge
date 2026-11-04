"""SQLite-backed durable inbox.

A row is the latest state of one Telegram message. ``version`` grows on every
change (edit, late file download, /del); the Mac acknowledges a specific
version, so an edit arriving mid-sync keeps the row pending.

Table ``inbox``:
  chat_id, msg_id (PK), group_key (album id or msg id), block, version,
  delivered_version, md, files_json, created_at / edited_at (UTC ISO-8601),
  deleted (0/1).
files_json: [{"name", "file_id", "size", "status": ok|pending|too_big|failed,
              optional "transcript" (voice text) / "stt_state": too_long|failed}]
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import aiosqlite

_DB_PATH = "data/bridge.db"


def configure(db_path: str) -> None:
    """Set the database file location (call once at startup)."""
    global _DB_PATH
    _DB_PATH = db_path


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


async def init_db() -> None:
    Path(_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(_DB_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS inbox (
                chat_id           INTEGER NOT NULL,
                msg_id            INTEGER NOT NULL,
                group_key         TEXT    NOT NULL,
                block             TEXT    NOT NULL,
                version           INTEGER NOT NULL DEFAULT 1,
                delivered_version INTEGER NOT NULL DEFAULT 0,
                md                TEXT    NOT NULL,
                files_json        TEXT    NOT NULL DEFAULT '[]',
                created_at        TEXT    NOT NULL,
                edited_at         TEXT,
                deleted           INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (chat_id, msg_id)
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS inbox_group ON inbox (chat_id, group_key)"
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS reminders (
                chat_id      INTEGER NOT NULL,
                msg_id       INTEGER NOT NULL,
                text         TEXT    NOT NULL,
                voice        INTEGER NOT NULL DEFAULT 0,
                status       TEXT    NOT NULL,
                event_id     TEXT,
                title        TEXT,
                summary      TEXT,
                reply_msg_id INTEGER,
                attempts     INTEGER NOT NULL DEFAULT 0,
                last_error   TEXT,
                created_at   TEXT    NOT NULL,
                updated_at   TEXT    NOT NULL,
                PRIMARY KEY (chat_id, msg_id)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id           INTEGER PRIMARY KEY,
                area         TEXT    NOT NULL,
                chat_id      INTEGER,
                msg_id       INTEGER,
                text         TEXT    NOT NULL,
                voice        INTEGER NOT NULL DEFAULT 0,
                title        TEXT    NOT NULL,
                status       TEXT    NOT NULL DEFAULT 'open',
                due          TEXT,
                person       TEXT,
                parse_state  TEXT    NOT NULL DEFAULT 'new',
                reply_msg_id INTEGER,
                attempts     INTEGER NOT NULL DEFAULT 0,
                last_error   TEXT,
                created_at   TEXT    NOT NULL,
                updated_at   TEXT    NOT NULL,
                closed_at    TEXT,
                UNIQUE (chat_id, msg_id)
            )
            """
        )
        # What changed in a task and when: the daily journal for the wiki is built from it.
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS task_events (
                id      INTEGER PRIMARY KEY,
                task_id INTEGER NOT NULL,
                at      TEXT    NOT NULL,
                field   TEXT    NOT NULL,
                old     TEXT,
                new     TEXT
            )
            """
        )
        await db.execute("CREATE INDEX IF NOT EXISTS task_events_at ON task_events (at)")
        # work | personal, chosen by the model for the journal; added after the table existed.
        cols = {r[1] async for r in await db.execute("PRAGMA table_info(reminders)")}
        if "area" not in cols:
            await db.execute("ALTER TABLE reminders ADD COLUMN area TEXT")
        # A copy of the Google calendar: Google stays the truth, the web reads this copy.
        # start/ends: local "YYYY-MM-DD" for all-day events, local ISO date-time otherwise.
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS gcal_events (
                id         TEXT PRIMARY KEY,
                title      TEXT    NOT NULL,
                start      TEXT    NOT NULL,
                ends       TEXT    NOT NULL,
                all_day    INTEGER NOT NULL DEFAULT 0,
                area       TEXT,
                created_at TEXT,
                link       TEXT,
                seen_at    TEXT    NOT NULL
            )
            """
        )
        await db.execute("CREATE INDEX IF NOT EXISTS gcal_events_start ON gcal_events (start)")
        await db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS published (
                path    TEXT PRIMARY KEY,
                block   TEXT NOT NULL,
                hash    TEXT,
                msg_ids TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        await db.commit()


async def upsert(
    *,
    chat_id: int,
    msg_id: int,
    group_key: str,
    block: str,
    md: str,
    files: list[dict[str, Any]],
    created_at: str,
    edited_at: str | None,
) -> None:
    async with aiosqlite.connect(_DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO inbox (chat_id, msg_id, group_key, block, md, files_json,
                               created_at, edited_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (chat_id, msg_id) DO UPDATE SET
                md = excluded.md,
                files_json = excluded.files_json,
                edited_at = excluded.edited_at,
                deleted = 0,
                version = inbox.version + 1
            """,
            (chat_id, msg_id, group_key, block, md, json.dumps(files, ensure_ascii=False),
             created_at, edited_at),
        )
        await db.commit()


async def mark_deleted(chat_id: int, msg_id: int) -> bool:
    async with aiosqlite.connect(_DB_PATH) as db:
        cur = await db.execute(
            """
            UPDATE inbox SET deleted = 1, md = '', version = version + 1, edited_at = ?
            WHERE chat_id = ? AND msg_id = ? AND deleted = 0
            """,
            (now(), chat_id, msg_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def set_files(chat_id: int, msg_id: int, files: list[dict[str, Any]]) -> None:
    """Store new file statuses and bump the version so the Mac re-fetches the row."""
    async with aiosqlite.connect(_DB_PATH) as db:
        await db.execute(
            """
            UPDATE inbox SET files_json = ?, version = version + 1
            WHERE chat_id = ? AND msg_id = ?
            """,
            (json.dumps(files, ensure_ascii=False), chat_id, msg_id),
        )
        await db.commit()


def _row(r: aiosqlite.Row) -> dict[str, Any]:
    d = dict(r)
    d["files"] = json.loads(d.pop("files_json"))
    d["deleted"] = bool(d["deleted"])
    return d


async def pending(limit: int = 500) -> list[dict[str, Any]]:
    """Rows not yet delivered, plus every sibling of their album.

    The Mac writes one note per album, so it always needs the whole group to
    rebuild that note idempotently.
    """
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM inbox
            WHERE (chat_id, group_key) IN (
                SELECT chat_id, group_key FROM inbox
                WHERE version > delivered_version
                ORDER BY created_at LIMIT ?
            )
            ORDER BY created_at, msg_id
            """,
            (limit,),
        ) as cur:
            return [_with_transcripts(_row(r)) for r in await cur.fetchall()]


def _with_transcripts(row: dict[str, Any]) -> dict[str, Any]:
    """Voice transcripts live in files_json; the Mac gets them appended to the note text."""
    if row["deleted"]:
        return row
    for f in row["files"]:
        if f.get("transcript"):
            row["md"] = f"{row['md']}\n\n🎙 {f['transcript']}".strip()
    return row


_SPEECH_LIKE = (
    "%_voice_%", "%_circle_%", "%_audio_%",
    '%.ogg"%', '%.oga"%', '%.opus"%', '%.mp3"%', '%.m4a"%', '%.wav"%', '%.flac"%',
)


async def with_untranscribed(limit: int = 50) -> list[dict[str, Any]]:
    """Rows with a downloaded speech file and no transcript (or terminal stt_state) yet.

    Known gap: an album where one audio file already has a transcript is skipped.
    """
    like = " OR ".join("files_json LIKE ?" for _ in _SPEECH_LIKE)
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""
            SELECT * FROM inbox
            WHERE deleted = 0
              AND files_json LIKE '%"status": "ok"%'
              AND files_json NOT LIKE '%"transcript"%'
              AND files_json NOT LIKE '%"stt_state"%'
              AND ({like})
            ORDER BY created_at DESC LIMIT ?
            """,
            (*_SPEECH_LIKE, limit),
        ) as cur:
            return [_row(r) for r in await cur.fetchall()]


async def ack(items: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    """Mark (chat_id, msg_id, version) delivered. Returns (chat_id, msg_id) that matched.

    A row edited after the Mac fetched it has a higher version and stays pending.
    """
    done: list[tuple[int, int]] = []
    async with aiosqlite.connect(_DB_PATH) as db:
        for chat_id, msg_id, version in items:
            cur = await db.execute(
                """
                UPDATE inbox SET delivered_version = version
                WHERE chat_id = ? AND msg_id = ? AND version = ?
                """,
                (chat_id, msg_id, version),
            )
            if cur.rowcount:
                done.append((chat_id, msg_id))
        await db.commit()
    return done


async def with_unfinished_files() -> list[dict[str, Any]]:
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM inbox WHERE deleted = 0 AND files_json LIKE '%\"pending\"%'"
        ) as cur:
            return [_row(r) for r in await cur.fetchall()]


async def stats() -> dict[str, int]:
    async with aiosqlite.connect(_DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(*), SUM(version > delivered_version) FROM inbox"
        ) as cur:
            row = await cur.fetchone()
    total, waiting = row if row else (0, 0)
    return {"total": total or 0, "pending": waiting or 0}


async def oldest_undelivered() -> str | None:
    """When the oldest change that has not reached the vault was made."""
    async with aiosqlite.connect(_DB_PATH) as db:
        async with db.execute(
            "SELECT MIN(COALESCE(edited_at, created_at)) FROM inbox WHERE version > delivered_version"
        ) as cur:
            row = await cur.fetchone()
    return row[0] if row else None


# --- reminders (topic → Google Calendar) ------------------------------------------------
# status: new | retry (transient failure) | done | needs_info (asked the user) | failed | deleted
_REMINDER_COLS = {"text", "voice", "status", "event_id", "title", "summary",
                  "reply_msg_id", "attempts", "last_error", "area"}


def _reminder(r: aiosqlite.Row | None) -> dict[str, Any] | None:
    if r is None:
        return None
    d = dict(r)
    d["voice"] = bool(d["voice"])
    return d


async def reminder_upsert(chat_id: int, msg_id: int, text: str, voice: bool) -> dict[str, Any]:
    """Create or reset a reminder; an edit keeps event_id/reply_msg_id so both get updated."""
    ts = now()
    async with aiosqlite.connect(_DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO reminders (chat_id, msg_id, text, voice, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'new', ?, ?)
            ON CONFLICT (chat_id, msg_id) DO UPDATE SET
                text = excluded.text, voice = excluded.voice, status = 'new',
                attempts = 0, last_error = NULL, updated_at = excluded.updated_at
            """,
            (chat_id, msg_id, text, int(voice), ts, ts),
        )
        await db.commit()
    row = await reminder_get(chat_id, msg_id)
    assert row is not None
    return row


async def reminder_by_event(event_id: str) -> dict[str, Any] | None:
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM reminders WHERE event_id = ?", (event_id,)) as cur:
            return _reminder(await cur.fetchone())


# --- the copy of Google Calendar ---------------------------------------------------------
_EVENT_COLS = ("id", "title", "start", "ends", "all_day", "area", "created_at", "link")


async def event_save(event: dict[str, Any]) -> None:
    """Insert or refresh one event; a known area is kept when the new copy has none."""
    row = {k: event.get(k) for k in _EVENT_COLS} | {"all_day": int(bool(event.get("all_day")))}
    async with aiosqlite.connect(_DB_PATH) as db:
        await db.execute(
            f"""
            INSERT INTO gcal_events ({", ".join(_EVENT_COLS)}, seen_at)
            VALUES ({", ".join("?" for _ in _EVENT_COLS)}, ?)
            ON CONFLICT (id) DO UPDATE SET
                title = excluded.title, start = excluded.start, ends = excluded.ends,
                all_day = excluded.all_day, link = excluded.link,
                created_at = COALESCE(excluded.created_at, gcal_events.created_at),
                area = COALESCE(excluded.area, gcal_events.area), seen_at = excluded.seen_at
            """,
            (*row.values(), now()),
        )
        await db.commit()


async def event_set_area(event_id: str, area: str) -> None:
    async with aiosqlite.connect(_DB_PATH) as db:
        await db.execute("UPDATE gcal_events SET area = ? WHERE id = ?", (area, event_id))
        await db.commit()


async def event_delete(event_id: str) -> None:
    async with aiosqlite.connect(_DB_PATH) as db:
        await db.execute("DELETE FROM gcal_events WHERE id = ?", (event_id,))
        await db.commit()


async def events_forget_unseen(first: str, last: str, keep: set[str]) -> int:
    """Drop copies of events that start in [first, last] but Google no longer returned."""
    async with aiosqlite.connect(_DB_PATH) as db:
        async with db.execute(
            "SELECT id FROM gcal_events WHERE substr(start, 1, 10) BETWEEN ? AND ?", (first, last)
        ) as cur:
            gone = [r[0] for r in await cur.fetchall() if r[0] not in keep]
        await db.executemany("DELETE FROM gcal_events WHERE id = ?", [(i,) for i in gone])
        await db.commit()
    return len(gone)


async def events_between(first: str, last: str) -> list[dict[str, Any]]:
    """Events starting on local days first..last, with the reminder behind each, if any."""
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT e.*, r.chat_id AS r_chat, r.msg_id AS r_msg FROM gcal_events e
            LEFT JOIN reminders r ON r.event_id = e.id AND r.status = 'done'
            WHERE substr(e.start, 1, 10) BETWEEN ? AND ? ORDER BY e.start, e.title
            """,
            (first, last),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def events_without_area() -> list[dict[str, Any]]:
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM gcal_events WHERE area IS NULL") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def events_added_between(start: str, end: str) -> list[dict[str, Any]]:
    """Events made in Google itself (not by the bot) whose creation falls in [start, end)."""
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM gcal_events WHERE created_at >= ? AND created_at < ?
              AND id NOT IN (SELECT event_id FROM reminders WHERE event_id IS NOT NULL)
            ORDER BY created_at, id
            """,
            (start, end),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def reminder_get(chat_id: int, msg_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM reminders WHERE chat_id = ? AND msg_id = ?", (chat_id, msg_id)
        ) as cur:
            return _reminder(await cur.fetchone())


async def reminder_by_reply(chat_id: int, reply_msg_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM reminders WHERE chat_id = ? AND reply_msg_id = ?",
            (chat_id, reply_msg_id),
        ) as cur:
            return _reminder(await cur.fetchone())


async def reminder_update(chat_id: int, msg_id: int, **fields: Any) -> None:
    bad = set(fields) - _REMINDER_COLS
    if bad:
        raise ValueError(f"unknown reminder columns: {sorted(bad)}")
    sets = ", ".join(f"{k} = ?" for k in fields) + ", updated_at = ?"
    async with aiosqlite.connect(_DB_PATH) as db:
        await db.execute(
            f"UPDATE reminders SET {sets} WHERE chat_id = ? AND msg_id = ?",
            (*fields.values(), now(), chat_id, msg_id),
        )
        await db.commit()


async def reminders_created_between(start: str, end: str) -> list[dict[str, Any]]:
    """Reminders put into the calendar in [start, end): the journal's calendar part."""
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM reminders WHERE status = 'done' AND created_at >= ? AND created_at < ?"
            " ORDER BY created_at, msg_id",
            (start, end),
        ) as cur:
            return [r for r in (_reminder(x) for x in await cur.fetchall()) if r]


async def reminders_unfinished() -> list[dict[str, Any]]:
    """Rows a crash or a transient failure left in 'new' or 'retry'."""
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM reminders WHERE status IN ('new', 'retry') ORDER BY created_at"
        ) as cur:
            return [r for r in (_reminder(x) for x in await cur.fetchall()) if r]


# --- tasks (work and personal lists) ----------------------------------------------------
# status: open | waiting | done | dropped. due: local date, YYYY-MM-DD.
# parse_state: new | retry (transient failure) | done | failed (title stays the raw text).
# chat_id and msg_id stay empty for a task that did not come from Telegram.
_TASK_COLS = {"title", "status", "due", "person", "parse_state", "reply_msg_id",
              "attempts", "last_error", "closed_at"}
# Changes of these reach the journal; the rest is the bot's own bookkeeping.
_TRACKED = ("title", "status", "due", "person")


async def _log_changes(
    db: aiosqlite.Connection, task_id: int, fields: dict[str, Any], ts: str
) -> None:
    """Record tracked fields whose value differs from the stored one. Same transaction."""
    tracked = [f for f in _TRACKED if f in fields]
    if not tracked:
        return
    async with db.execute(
        f"SELECT {', '.join(tracked)} FROM tasks WHERE id = ?", (task_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return
    await db.executemany(
        "INSERT INTO task_events (task_id, at, field, old, new) VALUES (?, ?, ?, ?, ?)",
        [(task_id, ts, f, old, fields[f]) for f, old in zip(tracked, row) if old != fields[f]],
    )


def _task(r: aiosqlite.Row) -> dict[str, Any]:
    d = dict(r)
    d["voice"] = bool(d["voice"])
    return d


async def task_upsert(
    area: str, chat_id: int, msg_id: int, text: str, title: str, voice: bool
) -> int:
    """Create a task or take in an edit; an edit keeps its status, due date and card."""
    ts = now()
    async with aiosqlite.connect(_DB_PATH) as db:
        async with db.execute(
            "SELECT id FROM tasks WHERE chat_id = ? AND msg_id = ?", (chat_id, msg_id)
        ) as found:
            existing = await found.fetchone()
        if existing:
            await _log_changes(db, int(existing[0]), {"title": title}, ts)
        cur = await db.execute(
            """
            INSERT INTO tasks (area, chat_id, msg_id, text, title, voice, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (chat_id, msg_id) DO UPDATE SET
                text = excluded.text, title = excluded.title, parse_state = 'new',
                attempts = 0, last_error = NULL, updated_at = excluded.updated_at
            RETURNING id
            """,
            (area, chat_id, msg_id, text, title, int(voice), ts, ts),
        )
        row = await cur.fetchone()
        await db.commit()
    assert row is not None
    return int(row[0])


async def task_create(
    area: str, chat_id: int, title: str, status: str, due: str | None, person: str | None
) -> int:
    """A task typed into an Obsidian file or the web: no message behind it, nothing to parse."""
    ts = now()
    closed = ts if status in ("done", "dropped") else None
    async with aiosqlite.connect(_DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO tasks (area, chat_id, text, title, status, due, person, parse_state,
                               created_at, updated_at, closed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'done', ?, ?, ?)
            """,
            (area, chat_id, title, title, status, due, person, ts, ts, closed),
        )
        await db.commit()
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


async def task_get(task_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)) as cur:
            row = await cur.fetchone()
    return _task(row) if row else None


async def task_update(task_id: int, **fields: Any) -> None:
    bad = set(fields) - _TASK_COLS
    if bad:
        raise ValueError(f"unknown task columns: {sorted(bad)}")
    sets = ", ".join(f"{k} = ?" for k in fields) + ", updated_at = ?"
    ts = now()
    async with aiosqlite.connect(_DB_PATH) as db:
        await _log_changes(db, task_id, fields, ts)
        await db.execute(
            f"UPDATE tasks SET {sets} WHERE id = ?", (*fields.values(), ts, task_id)
        )
        await db.commit()


async def task_events_between(start: str, end: str) -> list[dict[str, Any]]:
    """Changes in [start, end), UTC ISO strings, oldest first."""
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_events WHERE at >= ? AND at < ? ORDER BY at, id", (start, end)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def tasks_touched_between(start: str, end: str) -> list[dict[str, Any]]:
    """Tasks created, closed or changed in [start, end)."""
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM tasks
            WHERE created_at >= ?1 AND created_at < ?2
               OR closed_at >= ?1 AND closed_at < ?2
               OR id IN (SELECT task_id FROM task_events WHERE at >= ?1 AND at < ?2)
            ORDER BY created_at, id
            """,
            (start, end),
        ) as cur:
            return [_task(r) for r in await cur.fetchall()]


async def first_tracked_at() -> str | None:
    """When the oldest task or reminder appeared: where the journal starts."""
    async with aiosqlite.connect(_DB_PATH) as db:
        async with db.execute(
            "SELECT min(at) FROM (SELECT min(created_at) AS at FROM tasks "
            "UNION ALL SELECT min(created_at) FROM reminders)"
        ) as cur:
            row = await cur.fetchone()
    return row[0] if row and row[0] else None


async def tasks_due_between(first: str, last: str) -> list[dict[str, Any]]:
    """Tasks of both lists due on days first..last, dropped ones left out."""
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM tasks WHERE due BETWEEN ? AND ? AND status != 'dropped'"
            " ORDER BY due, status IN ('done'), created_at, id",
            (first, last),
        ) as cur:
            return [_task(r) for r in await cur.fetchall()]


async def tasks_active(area: str) -> list[dict[str, Any]]:
    """Open and waiting tasks of one list: nearest due date first, undated last."""
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM tasks WHERE area = ? AND status IN ('open', 'waiting')
            ORDER BY due IS NULL, due, created_at, id
            """,
            (area,),
        ) as cur:
            return [_task(r) for r in await cur.fetchall()]


async def tasks_closed(area: str, limit: int = 100) -> list[dict[str, Any]]:
    """Done and dropped tasks of one list, last closed first: the archive."""
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM tasks WHERE area = ? AND status IN ('done', 'dropped')
            ORDER BY closed_at DESC, id DESC LIMIT ?
            """,
            (area, limit),
        ) as cur:
            return [_task(r) for r in await cur.fetchall()]


async def tasks_unparsed() -> list[dict[str, Any]]:
    """Rows a crash or a transient failure left without parsed fields."""
    async with aiosqlite.connect(_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM tasks WHERE parse_state IN ('new', 'retry') ORDER BY created_at, id"
        ) as cur:
            return [_task(r) for r in await cur.fetchall()]


# --- published notes: what Telegram already has. hash is NULL mid multi-part send. -------
async def published_all() -> dict[str, dict[str, Any]]:
    async with aiosqlite.connect(_DB_PATH) as db:
        async with db.execute("SELECT path, block, hash, msg_ids FROM published") as cur:
            rows = await cur.fetchall()
    return {r[0]: {"block": r[1], "hash": r[2], "msg_ids": json.loads(r[3])} for r in rows}


async def published_save(path: str, block: str, hash_: str | None, msg_ids: list[int]) -> None:
    async with aiosqlite.connect(_DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO published (path, block, hash, msg_ids) VALUES (?, ?, ?, ?)
            ON CONFLICT (path) DO UPDATE SET
                block = excluded.block, hash = excluded.hash, msg_ids = excluded.msg_ids
            """,
            (path, block, hash_, json.dumps(msg_ids)),
        )
        await db.commit()


async def kv_get(key: str) -> str | None:
    async with aiosqlite.connect(_DB_PATH) as db:
        async with db.execute("SELECT v FROM kv WHERE k = ?", (key,)) as cur:
            row = await cur.fetchone()
    return str(row[0]) if row else None


async def kv_set(key: str, value: str) -> None:
    async with aiosqlite.connect(_DB_PATH) as db:
        await db.execute(
            "INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v",
            (key, value),
        )
        await db.commit()
