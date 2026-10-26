"""PUSH: new/changed notes and canvases in block folders → Telegram topics.

State is written after every message Telegram accepts, so a crash costs at
most one duplicate part. A changed note edits its existing messages in place.
"""
from __future__ import annotations

import hashlib
import html
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from vault_bridge.canvas_text import canvas_to_md
from vault_bridge.client import BridgeClient, Gone
from vault_bridge.config import Config
from vault_bridge.notes import split_frontmatter
from vault_bridge.state import State
from vault_bridge.tg_format import to_messages

log = logging.getLogger(__name__)


@dataclass
class PushStats:
    sent: int = 0
    edited: int = 0
    pending: int = 0  # changed notes found (before the safety valve)


class TooManyChanges(Exception):
    pass


def _excluded(rel: Path, cfg: Config) -> bool:
    parts = rel.parts
    return any(p.startswith(".") for p in parts) or any(
        rel.as_posix() == ex or rel.as_posix().startswith(ex.rstrip("/") + "/") for ex in cfg.exclude
    )


def iter_notes(cfg: Config) -> Iterator[tuple[str, Path]]:
    """(block, absolute path) for every pushable file, oldest first."""
    found: list[tuple[float, str, Path]] = []
    for key, block in cfg.blocks.items():
        root = cfg.vault / block.folder
        if not root.is_dir():
            continue
        for p in root.rglob("*"):
            if p.suffix not in (".md", ".canvas") or not p.is_file():
                continue
            if _excluded(p.relative_to(cfg.vault), cfg):
                continue
            found.append((p.stat().st_mtime, key, p))
    for _, key, p in sorted(found):
        yield key, p


def render(path: Path, rel: str, raw: str) -> list[str]:
    folder = str(Path(rel).parent)
    if path.suffix == ".canvas":
        header = f"<b>🗺 {html.escape(path.stem)}</b>\n<i>{html.escape(folder)}</i>"
        return to_messages(canvas_to_md(raw), header)
    header = f"<b>📝 {html.escape(path.stem)}</b>\n<i>{html.escape(folder)}</i>"
    return to_messages(raw, header)


def _sync_note(
    client: BridgeClient, state: State, rel: str, block: str, digest: str,
    messages: list[str], old_ids: list[int],
) -> None:
    ids = list(old_ids)
    for i, text in enumerate(messages):
        if i < len(ids):
            try:
                client.edit(ids[i], text)
                continue
            except Gone:
                # Deleted in TG: resend this part and everything after it, in order.
                for stale in ids[i + 1 :]:
                    client.delete(stale)
                ids = ids[:i]
        ids.append(client.send(block, text))
        state.save_note(rel, block, None, ids)
    for extra in ids[len(messages) :]:
        client.delete(extra)
    state.save_note(rel, block, digest, ids[: len(messages)])


def push(
    client: BridgeClient | None, state: State, cfg: Config, *,
    baseline: bool = False, force: bool = False,
) -> PushStats:
    stats = PushStats()
    todo: list[tuple[str, str, str, str, list[int]]] = []
    for block, path in iter_notes(cfg):
        rel = path.relative_to(cfg.vault).as_posix()
        raw = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".md" and split_frontmatter(raw)[0].get("source") == "tg":
            continue
        digest = hashlib.sha256(raw.encode()).hexdigest()
        prev = state.note(rel)
        if prev and prev.hash == digest and prev.block == block:
            continue
        if baseline:
            state.save_note(rel, block, digest, prev.msg_ids if prev else [])
            continue
        todo.append((rel, block, digest, raw, prev.msg_ids if prev else []))

    stats.pending = len(todo)
    if len(todo) > cfg.max_push_per_run and not force:
        raise TooManyChanges(
            f"{len(todo)} изменённых заметок > лимита {cfg.max_push_per_run}; "
            "проверь волт и запусти sync.py --once --force-push"
        )
    assert client is not None or not todo
    for rel, block, digest, raw, old_ids in todo:
        if not raw.strip():
            state.save_note(rel, block, digest, old_ids)
            continue
        messages = render(cfg.vault / rel, rel, raw)
        _sync_note(client, state, rel, block, digest, messages, old_ids)  # type: ignore[arg-type]
        if old_ids:
            stats.edited += 1
        else:
            stats.sent += 1
    log.info("push done: %d sent, %d edited", stats.sent, stats.edited)
    return stats
