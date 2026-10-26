"""PULL: pending Telegram posts → raw notes in Inbox/<Block>/, then ack.

One note per album (group_key). The VPS always returns a whole album, so the
note is rebuilt from scratch every time: rewriting it is idempotent, and a crash
between write and ack just means the same file is written again next run.
Order per note: files → note → ack.
"""
from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vault_bridge.client import BridgeClient
from vault_bridge.config import Config
from vault_bridge.notes import atomic_write

log = logging.getLogger(__name__)

FILES_DIR = "_files"


@dataclass
class PullStats:
    notes: int = 0
    per_block: dict[str, int] = field(default_factory=lambda: defaultdict(int))


def _local(iso: str) -> dt.datetime:
    return dt.datetime.fromisoformat(iso).astimezone()


def note_filename(records: list[dict[str, Any]]) -> str:
    first = min(records, key=lambda r: r["msg_id"])
    return f"{_local(first['created_at']):%Y-%m-%d}_{first['msg_id']}.md"


def _file_line(f: dict[str, Any], link: str) -> str:
    name = f["name"]
    match f["status"]:
        case "ok":
            return f"![[{name}]]"
        case "too_big":
            mb = (f.get("size") or 0) / 1024 / 1024
            return f"> ⚠️ Файл `{name}` ({mb:.0f} МБ) больше лимита бота, лежит только в TG: [открыть]({link})"
        case "missing":
            return f"> ⚠️ Файл `{name}` потерян на сервере, оригинал в TG: [открыть]({link})"
        case _:
            return f"> ⏳ Файл `{name}` ещё не скачан, появится после следующего синка."


def build_note(block: str, records: list[dict[str, Any]]) -> str:
    records = sorted(records, key=lambda r: r["msg_id"])
    alive = [r for r in records if not r["deleted"]]
    first = records[0]
    edited = max((r["edited_at"] for r in records if r.get("edited_at")), default=None)
    ids = ", ".join(str(r["msg_id"]) for r in records)

    meta = [
        "---",
        "source: tg",
        f"block: {block}",
        f"tg_msg_ids: [{ids}]",
        f"tg_link: {first['link']}",
        f"created: {_local(first['created_at']).isoformat(timespec='seconds')}",
    ]
    if edited:
        meta.append(f"edited: {_local(edited).isoformat(timespec='seconds')}")
    meta += [f"deleted: {'false' if alive else 'true'}", "compiled: false", "---", ""]

    if not alive:
        return "\n".join(meta) + "Удалено в Telegram.\n"

    parts: list[str] = []
    for r in alive:
        chunk = [r["md"]] if r["md"] else []
        chunk += [_file_line(f, r["link"]) for f in r["files"]]
        parts.append("\n\n".join(chunk))
    return "\n".join(meta) + "\n\n".join(p for p in parts if p) + "\n"


def _fetch_files(client: BridgeClient, files_dir: Path, records: list[dict[str, Any]]) -> None:
    for r in records:
        if r["deleted"]:
            continue
        for f in r["files"]:
            if f["status"] != "ok":
                continue
            dest = files_dir / f["name"]
            if dest.exists() and (f.get("size") is None or dest.stat().st_size == f["size"]):
                continue
            data = client.file(f["name"])
            if data is None:
                f["status"] = "missing"
                continue
            atomic_write(dest, data)


def pull(client: BridgeClient, cfg: Config) -> PullStats:
    stats = PullStats()
    groups: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for r in client.pending():
        groups[(r["chat_id"], r["group_key"])].append(r)

    for records in groups.values():
        block = records[0]["block"]
        if block not in cfg.blocks:
            log.warning("unknown block %r, leaving in queue", block)
            continue
        inbox = cfg.vault / cfg.blocks[block].inbox
        _fetch_files(client, inbox / FILES_DIR, records)
        atomic_write(inbox / note_filename(records), build_note(block, records))
        client.ack(
            [{"chat_id": r["chat_id"], "msg_id": r["msg_id"], "version": r["version"]} for r in records]
        )
        stats.notes += 1
        stats.per_block[block] += 1
    log.info("pull done: %d notes", stats.notes)
    return stats
