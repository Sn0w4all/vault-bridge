"""Frontmatter and atomic-write helpers shared by pull/push/compile."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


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
