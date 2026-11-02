"""Local sync state in ~/.vault-bridge/state.db.

Table ``notes``: path (vault-relative, PK), block, hash (sha256 of the file;
NULL while a multi-part send is unfinished), msg_ids (JSON list, one per part).
Table ``wiki_sources``: path, block, hash of own notes the wiki has already taken in.
Table ``tag_cache``: path, hash of the body, themes the model chose, tags it proposed and
the tags this step last wrote (JSON lists). Table ``kv``: last_success, last_error_day
(local ISO dates), tag_review (YYYY-MM).
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass
class NoteState:
    path: str
    block: str
    hash: str | None
    msg_ids: list[int]


@dataclass
class TagEntry:
    path: str
    body_hash: str
    themes: list[str]
    proposed: list[str]
    written: list[str]


class State:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS notes (
                path    TEXT PRIMARY KEY,
                block   TEXT NOT NULL,
                hash    TEXT,
                msg_ids TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS wiki_sources (
                path  TEXT PRIMARY KEY,
                block TEXT NOT NULL,
                hash  TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tag_cache (
                path      TEXT PRIMARY KEY,
                body_hash TEXT NOT NULL,
                themes    TEXT NOT NULL DEFAULT '[]',
                proposed  TEXT NOT NULL DEFAULT '[]',
                written   TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
            """
        )

    def note(self, path: str) -> NoteState | None:
        row = self.db.execute(
            "SELECT path, block, hash, msg_ids FROM notes WHERE path = ?", (path,)
        ).fetchone()
        if row is None:
            return None
        return NoteState(row[0], row[1], row[2], json.loads(row[3]))

    def save_note(self, path: str, block: str, hash_: str | None, msg_ids: list[int]) -> None:
        # Committed immediately: this is the record of what Telegram already has.
        with self.db:
            self.db.execute(
                """
                INSERT INTO notes (path, block, hash, msg_ids) VALUES (?, ?, ?, ?)
                ON CONFLICT (path) DO UPDATE SET
                    block = excluded.block, hash = excluded.hash, msg_ids = excluded.msg_ids
                """,
                (path, block, hash_, json.dumps(msg_ids)),
            )

    def wiki_sources(self, block: str) -> dict[str, str]:
        rows = self.db.execute("SELECT path, hash FROM wiki_sources WHERE block = ?", (block,))
        return dict(rows.fetchall())

    def save_wiki_source(self, path: str, block: str, hash_: str) -> None:
        with self.db:
            self.db.execute(
                """
                INSERT INTO wiki_sources (path, block, hash) VALUES (?, ?, ?)
                ON CONFLICT (path) DO UPDATE SET block = excluded.block, hash = excluded.hash
                """,
                (path, block, hash_),
            )

    def drop_wiki_source(self, path: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM wiki_sources WHERE path = ?", (path,))

    def tag_cache(self) -> dict[str, TagEntry]:
        rows = self.db.execute(
            "SELECT path, body_hash, themes, proposed, written FROM tag_cache"
        ).fetchall()
        return {
            r[0]: TagEntry(r[0], r[1], json.loads(r[2]), json.loads(r[3]), json.loads(r[4]))
            for r in rows
        }

    def save_tag_entry(self, e: TagEntry) -> None:
        with self.db:
            self.db.execute(
                """
                INSERT INTO tag_cache (path, body_hash, themes, proposed, written)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (path) DO UPDATE SET
                    body_hash = excluded.body_hash, themes = excluded.themes,
                    proposed = excluded.proposed, written = excluded.written
                """,
                (e.path, e.body_hash, json.dumps(e.themes, ensure_ascii=False),
                 json.dumps(e.proposed, ensure_ascii=False),
                 json.dumps(e.written, ensure_ascii=False)),
            )

    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v",
                (key, value),
            )
