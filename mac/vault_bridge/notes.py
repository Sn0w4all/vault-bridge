"""Frontmatter, note listing and atomic-write helpers shared by compile and tags."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the server's tests load this file on its own
    from vault_bridge.config import Config


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Return (flat key→raw value map, body). Only top-level `key: value` lines are read."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    if end == -1:
        return {}, text
    meta: dict[str, str] = {}
    for line in text[4:end].splitlines():
        if ":" in line and not line.startswith((" ", "\t", "-")):
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip().strip("'\"")
    body = text[end + 4 :]
    return meta, body.removeprefix("\n")


def strip_tags(text: str) -> str:
    """The note as it was before tagging: no `tags:` field, no block that held only tags."""
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---", 4)
    if end == -1:
        return text
    kept: list[str] = []
    in_tags = False
    for line in text[4:end].split("\n"):
        if line.startswith("tags:"):
            in_tags = True
        elif not (in_tags and line.startswith((" ", "\t", "- "))):
            in_tags = False
            kept.append(line)
    if not any(line.strip() for line in kept):
        return text[end + 4 :].removeprefix("\n")
    return "---\n" + "\n".join(kept) + text[end:]


def content_hash(text: str) -> str:
    """Tags reach neither Telegram nor the wiki, so a tag change is not a change of the note."""
    return hashlib.sha256(strip_tags(text).encode()).hexdigest()


def get_tags(text: str) -> list[str]:
    if not text.startswith("---\n") or (end := text.find("\n---", 4)) == -1:
        return []
    lines = text[4:end].split("\n")
    for i, line in enumerate(lines):
        if not line.startswith("tags:"):
            continue
        value = line[5:].strip()
        if value:
            return [t.strip(" '\"") for t in value.strip("[]").split(",") if t.strip(" '\"")]
        items = []
        for item in lines[i + 1 :]:
            if not re.match(r"\s*- ", item):
                break
            items.append(item.split("-", 1)[1].strip(" '\""))
        return items
    return []


def set_tags(text: str, tags: list[str]) -> str:
    bare = strip_tags(text)
    if not tags:
        return bare
    line = "tags: [" + ", ".join(tags) + "]"
    if bare.startswith("---\n") and (end := bare.find("\n---", 4)) != -1:
        return f"{bare[:end]}\n{line}{bare[end:]}"
    return f"---\n{line}\n---\n{bare}"


def _excluded(rel: Path, cfg: Config) -> bool:
    parts = rel.parts
    return any(p.startswith(".") for p in parts) or any(
        rel.as_posix() == ex or rel.as_posix().startswith(ex.rstrip("/") + "/") for ex in cfg.exclude
    )


def iter_notes(cfg: Config) -> Iterator[tuple[str, Path]]:
    """(block, absolute path) for every own note and canvas, oldest first."""
    found: list[tuple[float, str, Path]] = []
    for key, block in cfg.blocks.items():
        root = cfg.vault / block.folder
        if not root.is_dir() or root.resolve() != cfg.vault.resolve() / block.folder:
            continue
        for p in root.rglob("*"):
            if p.suffix not in (".md", ".canvas") or p.is_symlink() or not p.is_file():
                continue
            if _excluded(p.relative_to(cfg.vault), cfg):
                continue
            found.append((p.stat().st_mtime, key, p))
    for _, key, p in sorted(found):
        yield key, p


def atomic_write(path: Path, data: bytes | str) -> None:
    """Write to a temp file in the same dir, then rename — never a half-written note."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".vb-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
