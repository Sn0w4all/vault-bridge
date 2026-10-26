"""Obsidian Markdown → Telegram HTML, split into messages. Pure, no I/O.

Works line by line, so every line's inline tags are balanced on their own and
a note can be cut between any two lines without breaking HTML.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

# Telegram allows 4096 chars of *parsed* text; we measure the HTML (always
# longer) in UTF-16 units, so staying under this is always safe.
LIMIT = 3900

_FENCE = re.compile(r"^(```|~~~)\s*([\w+#-]*)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)")
_TASK = re.compile(r"^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)")
_NUMBERED = re.compile(r"^(\s*)(\d+[.)])\s+(.*)")
_HR = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_CALLOUT = re.compile(r"^\[!(\w+)\][+-]?\s*(.*)")

_CODE = re.compile(r"(`+)(.+?)\1")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)[^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)[^)]*\)")
_EMBED = re.compile(r"!\[\[([^\]|#]+)[^\]]*\]\]")
_WIKI_ALIAS = re.compile(r"\[\[([^\]|]+)\|([^\]]+)\]\]")
_WIKI = re.compile(r"\[\[([^\]]+)\]\]")
_URL = re.compile(r"https?://[^\s<>]+[^\s<>.,;:!?)\]'\"]")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|__(?=\S)(.+?)(?<=\S)__")
_ITALIC = re.compile(r"(?<![*\w])\*(?=\S)(.+?)(?<=\S)\*(?![*\w])|(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)")
_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_MARK = re.compile(r"==(?=\S)(.+?)(?<=\S)==")
_COMMENT = re.compile(r"%%.*?%%|<!--.*?-->", re.S)
_TOKEN = re.compile(r"\x00(\d+)\x00")


def _esc(s: str) -> str:
    return html.escape(s, quote=False)


def _href(url: str) -> str:
    return html.escape(url, quote=True)


def inline(text: str) -> str:
    """One line of Markdown → Telegram HTML with balanced tags."""
    saved: list[str] = []

    def keep(fragment: str) -> str:
        saved.append(fragment)
        return f"\x00{len(saved) - 1}\x00"

    # Protect things whose insides must not be touched by emphasis rules.
    text = _CODE.sub(lambda m: keep(f"<code>{_esc(m.group(2))}</code>"), text)
    text = _EMBED.sub(lambda m: keep(f"📎 {_esc(m.group(1).strip())}"), text)
    text = _MD_IMAGE.sub(
        lambda m: keep(f'<a href="{_href(m.group(2))}">🖼 {_esc(m.group(1)) or "image"}</a>'), text
    )
    text = _MD_LINK.sub(
        lambda m: keep(f'<a href="{_href(m.group(2))}">{_esc(m.group(1))}</a>')
        if m.group(2).startswith(("http://", "https://", "tg://", "mailto:"))
        else keep(_esc(m.group(1))),
        text,
    )
    text = _URL.sub(lambda m: keep(_esc(m.group(0))), text)
    text = _WIKI_ALIAS.sub(lambda m: keep(_esc(m.group(2))), text)
    text = _WIKI.sub(lambda m: keep(_esc(m.group(1).split("#")[0] or m.group(1))), text)

    text = _esc(text)
    text = _BOLD.sub(lambda m: f"<b>{m.group(1) or m.group(2)}</b>", text)
    text = _ITALIC.sub(lambda m: f"<i>{m.group(1) or m.group(2)}</i>", text)
    text = _STRIKE.sub(r"<s>\1</s>", text)
    text = _MARK.sub(r"<u>\1</u>", text)

    while _TOKEN.search(text):  # tokens can nest (a link label holding code)
        text = _TOKEN.sub(lambda m: saved[int(m.group(1))], text)
    return text


@dataclass
class Block:
    kind: str  # "p" (inline-HTML lines), "pre" (raw lines), "quote" (inline-HTML lines)
    lines: list[str] = field(default_factory=list)
    lang: str = ""

    def render(self) -> str:
        if self.kind == "pre":
            cls = f' class="language-{self.lang}"' if self.lang else ""
            return f"<pre><code{cls}>{_esc(chr(10).join(self.lines))}</code></pre>"
        body = "\n".join(self.lines)
        return f"<blockquote>{body}</blockquote>" if self.kind == "quote" else body


def strip_meta(md: str) -> str:
    if md.startswith("---\n"):
        end = md.find("\n---", 4)
        if end != -1:
            md = md[end + 4 :]
    return _COMMENT.sub("", md)


def _list_line(line: str) -> str | None:
    if m := _TASK.match(line):
        mark = "☑" if m.group(2) in "xX" else "☐"
        return f"{'  ' * (len(m.group(1)) // 2)}{mark} {inline(m.group(3))}"
    if m := _BULLET.match(line):
        return f"{'  ' * (len(m.group(1)) // 2)}• {inline(m.group(2))}"
    if m := _NUMBERED.match(line):
        return f"{'  ' * (len(m.group(1)) // 2)}{m.group(2)} {inline(m.group(3))}"
    return None


def to_blocks(md: str) -> list[Block]:
    blocks: list[Block] = []
    para: Block | None = None
    lines = strip_meta(md).splitlines()
    i = 0

    def flush() -> None:
        nonlocal para
        if para and para.lines:
            blocks.append(para)
        para = None

    while i < len(lines):
        line = lines[i]
        if m := _FENCE.match(line):
            flush()
            fence, code = m.group(1), Block("pre", lang=m.group(2))
            i += 1
            while i < len(lines) and not lines[i].startswith(fence):
                code.lines.append(lines[i])
                i += 1
            blocks.append(code)
            i += 1
            continue
        if line.lstrip().startswith(">"):
            flush()
            quote = Block("quote")
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                inner = re.sub(r"^\s*>\s?", "", lines[i])
                if not quote.lines and (c := _CALLOUT.match(inner)):
                    quote.lines.append(f"<b>{inline(c.group(2)) or c.group(1).capitalize()}</b>")
                else:
                    quote.lines.append(inline(inner))
                i += 1
            blocks.append(quote)
            continue
        if line.lstrip().startswith("|"):
            flush()
            table = Block("pre")
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                if not re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i]):  # skip |---|---|
                    table.lines.append(lines[i].strip())
                i += 1
            blocks.append(table)
            continue
        if not line.strip():
            flush()
            i += 1
            continue
        if para is None:
            para = Block("p")
        if m := _HEADING.match(line):
            flush()
            blocks.append(Block("p", [f"<b>{inline(m.group(2))}</b>"]))
        elif _HR.match(line):
            flush()
            blocks.append(Block("p", ["———"]))
        else:
            para.lines.append(_list_line(line) or inline(line))
        i += 1
    flush()
    return blocks


def _u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _hard_split(line: str, limit: int) -> list[str]:
    """Last resort for a single huge line: drop markup, cut plain text on spaces."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", line))
    out, cur = [], ""
    for word in re.split(r"(\s+)", plain):
        while _u16(word) > limit // 2:
            out.append(_esc(cur))
            cur, word = word[: limit // 2], word[limit // 2 :]
        if _u16(_esc(cur + word)) > limit:
            out.append(_esc(cur))
            cur = ""
        cur += word
    out.append(_esc(cur))
    return [s for s in out if s.strip()]


def _split_block(b: Block, limit: int) -> list[Block]:
    if _u16(b.render()) <= limit:
        return [b]
    pieces: list[Block] = []
    cur = Block(b.kind, lang=b.lang)
    for line in b.lines:
        trial = Block(b.kind, cur.lines + [line], b.lang)
        if _u16(trial.render()) <= limit:
            cur = trial
            continue
        if cur.lines:
            pieces.append(cur)
        if _u16(Block(b.kind, [line], b.lang).render()) <= limit:
            cur = Block(b.kind, [line], b.lang)
        else:
            text = html.escape(line, quote=False) if b.kind == "pre" else line
            pieces += [Block("p", [s]) for s in _hard_split(text, limit - 100)]
            cur = Block(b.kind, lang=b.lang)
    if cur.lines:
        pieces.append(cur)
    return pieces


def to_messages(md: str, header: str = "", limit: int = LIMIT) -> list[str]:
    """Render a note into ≥1 Telegram HTML messages, each within ``limit``."""
    rendered: list[str] = []
    for b in to_blocks(md):
        rendered += [p.render() for p in _split_block(b, limit)]

    messages: list[str] = []
    cur = header
    for part in rendered:
        candidate = f"{cur}\n\n{part}" if cur else part
        if _u16(candidate) <= limit:
            cur = candidate
        else:
            messages.append(cur)
            cur = part
    if cur:
        messages.append(cur)
    return messages or [header or "(пусто)"]
