"""Frontmatter helpers, the same as `mac/vault_bridge/notes.py`: both sides must hash alike."""
from __future__ import annotations

import hashlib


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
    return meta, text[end + 4 :].removeprefix("\n")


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
