"""Telegram text + entities → Obsidian-flavoured Markdown. Pure, no I/O.

Entity offsets/lengths are in UTF-16 code units, so slicing happens on the
UTF-16 encoding of the text, never on the Python str.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Entity:
    """Minimal view of aiogram's MessageEntity (keeps this module dependency-free)."""

    type: str
    offset: int
    length: int
    url: str | None = None
    language: str | None = None


def _markers(e: Entity) -> tuple[str, str]:
    match e.type:
        case "bold":
            return "**", "**"
        case "italic":
            return "*", "*"
        case "strikethrough":
            return "~~", "~~"
        case "spoiler":
            return "==", "=="
        case "code":
            return "`", "`"
        case "pre":
            return f"\n```{e.language or ''}\n", "\n```\n"
        case "text_link":
            return "[", f"]({e.url})"
        case _:
            # url / hashtag / mention / underline / blockquote: text stays as is.
            # Obsidian autolinks URLs and treats #hashtags as tags.
            return "", ""


def entities_to_md(text: str, entities: list[Entity] | None) -> str:
    if not text:
        return ""
    if not entities:
        return text

    u16 = text.encode("utf-16-le")
    # (pos, kind, tiebreak, marker): closes (0) sort before opens (1) at the same
    # position; inner entities close first and outer ones open first.
    events: list[tuple[int, int, int, str]] = []
    for e in entities:
        opening, closing = _markers(e)
        if not opening and not closing:
            continue
        events.append((e.offset, 1, -e.length, opening))
        events.append((e.offset + e.length, 0, e.length, closing))
    events.sort()

    out: list[str] = []
    cursor = 0
    for pos, _kind, _tie, marker in events:
        if pos > cursor:
            out.append(u16[cursor * 2 : pos * 2].decode("utf-16-le"))
            cursor = pos
        out.append(marker)
    out.append(u16[cursor * 2 :].decode("utf-16-le"))
    return "".join(out)


def forward_line(origin_name: str | None) -> str:
    return f"> Переслано из: {origin_name}\n\n" if origin_name else ""
