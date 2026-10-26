"""Obsidian .canvas (JSON Canvas) → Markdown outline. Pure, no I/O.

Cards are grouped by the smallest group that geometrically contains them and
read top-to-bottom, left-to-right; edges become an "A → B" list.
"""
from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import Any


def _contains(g: dict[str, Any], n: dict[str, Any]) -> bool:
    return (
        g["x"] <= n["x"]
        and g["y"] <= n["y"]
        and n["x"] + n["width"] <= g["x"] + g["width"]
        and n["y"] + n["height"] <= g["y"] + g["height"]
    )


def _title(n: dict[str, Any]) -> str:
    match n.get("type"):
        case "text":
            first = next((ln for ln in n.get("text", "").splitlines() if ln.strip()), "")
            t = first.lstrip("#").strip() or "…"
            return t if len(t) <= 60 else t[:57] + "…"
        case "file":
            return PurePosixPath(n.get("file", "")).stem
        case "link":
            return n.get("url", "")
        case "group":
            return n.get("label") or "Группа"
    return n.get("id", "?")


def _card(n: dict[str, Any]) -> str:
    match n.get("type"):
        case "text":
            return n.get("text", "").strip()
        case "file":
            return f"📄 [[{n.get('file', '')}]]"
        case "link":
            return f"🔗 {n.get('url', '')}"
    return ""


def canvas_to_md(raw: str) -> str:
    data = json.loads(raw or "{}")
    nodes = data.get("nodes", [])
    edges = data.get("edges", [])
    by_id = {n["id"]: n for n in nodes if "id" in n}
    groups = sorted((n for n in nodes if n.get("type") == "group"), key=lambda n: (n["y"], n["x"]))
    cards = sorted((n for n in nodes if n.get("type") != "group"), key=lambda n: (n["y"], n["x"]))

    owner: dict[str, str | None] = {}
    for c in cards:
        holders = [g for g in groups if _contains(g, c)]
        best = min(holders, key=lambda g: g["width"] * g["height"], default=None)
        owner[c["id"]] = best["id"] if best else None

    sections: list[str] = []
    loose = [c for c in cards if owner[c["id"]] is None]
    if loose:
        sections.append("\n\n---\n\n".join(_card(c) for c in loose))
    for g in groups:
        members = [c for c in cards if owner[c["id"]] == g["id"]]
        if members:
            body = "\n\n---\n\n".join(_card(c) for c in members)
            sections.append(f"## {_title(g)}\n\n{body}")

    links = []
    for e in edges:
        a, b = by_id.get(e.get("fromNode")), by_id.get(e.get("toNode"))
        if a and b:
            arrow = "—" if e.get("toEnd") == "none" else "→"
            label = f" ({e['label']})" if e.get("label") else ""
            links.append(f"- {_title(a)} {arrow} {_title(b)}{label}")
    if links:
        sections.append("## Связи\n\n" + "\n".join(links))

    return "\n\n".join(sections) or "(пустой канвас)"
