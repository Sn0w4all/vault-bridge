"""TAGS: one dictionary for all of TWH, tags in the frontmatter of Inbox, notes and Wiki.

The model only answers with JSON and has no tools, so a note cannot make it do anything; code
validates the answer and writes the `tags:` field alone. Hashes in push and compile ignore that
field, so tagging never re-sends a note. Tagging itself keys on the body: a `compiled` flip or
a tag change does not call the model, and a note the bot rebuilt gets its tags back from the
cache. A topic outside the dictionary waits as a candidate until two notes ask for it.

Off until the dictionary file exists. Failures leave the notes as they are for the next run.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from vault_bridge.codex import run_codex, with_model_fallback
from vault_bridge.compile import claude_env
from vault_bridge.config import Config
from vault_bridge.notes import atomic_write, get_tags, iter_notes, set_tags, split_frontmatter
from vault_bridge.state import State, TagEntry

log = logging.getLogger(__name__)

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
MAX_TAGS = 50
MAX_PER_NOTE = 4
MIN_USES = 2
CANDIDATES_SHOWN = 30
BATCH = 15
TEXT_LIMIT = 3000
# Own notes only: the owner may still be typing. The bot and the agent write whole files.
MIN_AGE_SEC = 600
DOMAINS = {"work": "work", "personal": "pers"}
SKIP = {"index.md", "log.md"}

_ENTRY = re.compile(r"^- `([^`]+)`(.*)$")
_ALIASES = re.compile(r"\s*\(синонимы: ([^)]*)\)\s*$")
_VALID = re.compile(r"^[^\W\d_]\w{1,39}$")

Ask = Callable[[Config, str], str]


class TagError(Exception):
    pass


@dataclass
class TagStats:
    tagged: int = 0
    written: int = 0
    added: list[str] = field(default_factory=list)
    review: str | None = None
    error: str | None = None


@dataclass
class Note:
    block: str
    path: Path
    rel: str
    own: bool
    text: str
    body_hash: str


def _key(tag: str) -> str:
    return tag.casefold().replace("ё", "е").replace("-", "_").replace(" ", "_")


def clean(raw: Any) -> str | None:
    tag = str(raw).strip().strip("#").replace("-", "_").replace(" ", "_")
    return tag if _VALID.match(tag) else None


class Book:
    """The dictionary file. Line edits keep whatever the owner wrote around the entries."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lines = path.read_text(encoding="utf-8").splitlines()
        self.dirty = False

    @property
    def tags(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for line in self.lines:
            if m := _ENTRY.match(line):
                aliases = _ALIASES.search(m.group(2))
                found[m.group(1)] = [a.strip() for a in aliases.group(1).split(",")] if aliases else []
        return found

    def resolve(self, raw: Any) -> str | None:
        wanted = _key(str(raw).strip().strip("#"))
        for tag, aliases in self.tags.items():
            if wanted in {_key(tag), *map(_key, aliases)}:
                return tag
        return None

    def _index(self, tag: str) -> int:
        return next(i for i, line in enumerate(self.lines) if line.startswith(f"- `{tag}`"))

    def add(self, tag: str) -> None:
        last = max((i for i, line in enumerate(self.lines) if _ENTRY.match(line)), default=len(self.lines) - 1)
        self.lines.insert(last + 1, f"- `{tag}`")
        self.dirty = True

    def remove(self, tag: str) -> None:
        del self.lines[self._index(tag)]
        self.dirty = True

    def merge(self, old: str, new: str) -> None:
        aliases = [*self.tags[new], old, *self.tags[old]]
        self.remove(old)
        i = self._index(new)
        self.lines[i] = _ALIASES.sub("", self.lines[i]) + f" (синонимы: {', '.join(aliases)})"

    def save(self) -> None:
        if self.dirty:
            atomic_write(self.path, "\n".join(self.lines) + "\n")


def ask_claude(cfg: Config, prompt: str) -> str:
    """No tools at all: the text of a note can only ever produce an answer."""
    cmd = [cfg.claude_bin, "-p", prompt, "--tools", "", "--strict-mcp-config",
           "--setting-sources", "project", "--output-format", "text"]
    if cfg.tag_model:
        cmd += ["--model", cfg.tag_model]
    proc = subprocess.run(cmd, cwd=tempfile.gettempdir(), capture_output=True, text=True,
                          timeout=cfg.compile_timeout_sec, env=claude_env(cfg))
    if proc.returncode != 0:
        raise TagError((proc.stderr or proc.stdout).strip()[-300:] or f"exit {proc.returncode}")
    return proc.stdout


def ask_codex(cfg: Config, prompt: str) -> str:
    cfg = replace(cfg, codex_model=cfg.codex_tag_model or cfg.codex_model)

    def attempt(attempt_cfg: Config) -> str:
        with tempfile.TemporaryDirectory(prefix="vault-bridge-tags-") as directory:
            return run_codex(attempt_cfg, prompt, cwd=Path(directory))

    try:
        return with_model_fallback(cfg, attempt)
    except RuntimeError as exc:
        raise TagError(str(exc)) from None


def parse_json(reply: str) -> dict[str, Any]:
    start, end = reply.find("{"), reply.rfind("}")
    try:
        data = json.loads(reply[start : end + 1])
    except ValueError:
        raise TagError("ответ модели не JSON") from None
    if not isinstance(data, dict):
        raise TagError("ответ модели не объект")
    return data


def collect(cfg: Config) -> list[Note]:
    found: list[tuple[str, Path, bool]] = []
    for key, block in cfg.blocks.items():
        for folder in (block.inbox, block.wiki):
            root = cfg.vault / folder
            if root.is_dir() and root.resolve() == cfg.vault.resolve() / folder:
                found += [(key, p, False) for p in sorted(root.glob("*.md"))
                          if p.name not in SKIP and not p.is_symlink() and p.is_file()]
    found += [(key, p, True) for key, p in iter_notes(cfg) if p.suffix == ".md"]

    notes = []
    for key, path, own in found:
        text = path.read_bytes().decode("utf-8", errors="replace")
        meta, body = split_frontmatter(text)
        # A journal mixes the day's tasks of every kind: one set of tags would not fit it.
        if "\r\n" in text or not body.strip() or meta.get("deleted") == "true" \
                or meta.get("source") == "journal":
            continue
        if own and (meta.get("source") == "tg" or time.time() - path.stat().st_mtime < MIN_AGE_SEC):
            continue
        digest = hashlib.sha256(body.encode()).hexdigest()
        notes.append(Note(key, path, path.relative_to(cfg.vault).as_posix(), own, text, digest))
    return notes


def _listing(book: Book) -> str:
    return "\n".join(f"- {t}" for t in book.tags if t not in DOMAINS.values()) or "пусто"


def _candidates(cache: dict[str, TagEntry], live: set[str]) -> Counter[str]:
    return Counter(t for path, e in cache.items() if path in live for t in e.proposed)


def _shown(counts: Counter[str]) -> str:
    return "\n".join(f"- {t}: {n}" for t, n in counts.most_common(CANDIDATES_SHOWN)) or "нет"


def _validate_tag_batch(reply: dict[str, Any], size: int) -> None:
    if set(reply) != {str(i) for i in range(size)}:
        raise TagError("Codex: ответ не покрывает всю пачку тегов")
    for item in reply.values():
        if not isinstance(item, dict) or set(item) != {"tags", "new"}:
            raise TagError("Codex: неверная структура тегов")
        if any(not isinstance(values, list) or not all(isinstance(v, str) for v in values)
               for values in item.values()):
            raise TagError("Codex: неверные значения тегов")


def tag_block(cfg: Config, state: State, book: Book, key: str, todo: list[Note], ask: Ask,
              candidates: str) -> int:
    done = 0
    template = (PROMPTS / "tag_notes.md").read_text(encoding="utf-8")
    cache = state.tag_cache()
    for start in range(0, len(todo), BATCH):
        batch = todo[start : start + BATCH]
        payload = [{"id": i, "text": split_frontmatter(n.text)[1][:TEXT_LIMIT]} for i, n in enumerate(batch)]
        prompt = (template.replace("{{BLOCK_TITLE}}", cfg.blocks[key].title)
                  .replace("{{TAGS}}", _listing(book)).replace("{{CANDIDATES}}", candidates)
                  .replace("{{NOTES}}", json.dumps(payload, ensure_ascii=False)))
        reply = parse_json(ask(cfg, prompt))
        if cfg.llm_provider == "codex":
            _validate_tag_batch(reply, len(batch))
        for i, note in enumerate(batch):
            item = reply.get(str(i))
            if not isinstance(item, dict):
                continue
            themes: list[str] = []
            for raw in item.get("tags") or []:
                tag = book.resolve(raw)
                if tag and tag not in DOMAINS.values() and tag not in themes:
                    themes.append(tag)
            proposed = []
            for raw in item.get("new") or []:
                tag = clean(raw)
                if tag and not book.resolve(tag):
                    proposed.append(tag)
            old = cache.get(note.rel)
            state.save_tag_entry(TagEntry(note.rel, note.body_hash, themes[:MAX_PER_NOTE],
                                          proposed[:1], old.written if old else []))
            done += 1
    return done


def promote(state: State, book: Book, live: set[str]) -> list[str]:
    cache = state.tag_cache()
    added = []
    for tag, uses in _candidates(cache, live).most_common():
        if uses >= MIN_USES and len(book.tags) < MAX_TAGS:
            book.add(tag)
            added.append(tag)
    for entry in cache.values():
        moved = [t for t in entry.proposed if t in added]
        if moved:
            entry.themes = (entry.themes + moved)[:MAX_PER_NOTE]
            entry.proposed = [t for t in entry.proposed if t not in added]
            state.save_tag_entry(entry)
    return added


def review(cfg: Config, state: State, book: Book, ask: Ask, live: set[str]) -> str:
    """Once a month. Code applies only what stays valid and keeps the limit."""
    cache = state.tag_cache()
    usage = Counter(t for path, e in cache.items() if path in live for t in e.themes)
    prompt = ((PROMPTS / "tag_review.md").read_text(encoding="utf-8")
              .replace("{{LIMIT}}", str(MAX_TAGS)).replace("{{COUNT}}", str(len(book.tags)))
              .replace("{{USAGE}}", "\n".join(f"- {t}: {usage[t]}" for t in book.tags) or "нет")
              .replace("{{CANDIDATES}}", _shown(_candidates(cache, live))))
    reply = parse_json(ask(cfg, prompt))
    if cfg.llm_provider == "codex":
        merge, remove, add = reply.get("merge"), reply.get("remove"), reply.get("add")
        if (not isinstance(merge, dict) or not all(isinstance(v, str) for v in merge.values())
                or any(not isinstance(values, list) or not all(isinstance(v, str) for v in values)
                       for values in (remove, add))):
            raise TagError("Codex: неверная структура пересмотра тегов")
    protected = set(DOMAINS.values())
    merged, removed, added = {}, [], []
    for old, new in (reply.get("merge") or {}).items():
        target = book.resolve(new)
        if old in book.tags and old not in protected and target and target != old:
            book.merge(old, target)
            merged[old] = target
    for tag in reply.get("remove") or []:
        if tag in book.tags and tag not in protected:
            book.remove(tag)
            removed.append(tag)
    for raw in reply.get("add") or []:
        tag = clean(raw)
        if tag and not book.resolve(tag) and len(book.tags) < MAX_TAGS:
            book.add(tag)
            added.append(tag)
    while len(book.tags) > MAX_TAGS:
        spare = [t for t in book.tags if t not in protected]
        tag = min(spare, key=lambda t: usage[t])
        book.remove(tag)
        removed.append(tag)

    known = set(book.tags)
    for entry in cache.values():
        themes = [merged.get(t, t) for t in entry.themes]
        themes += [t for t in entry.proposed if t in added]
        entry.themes = list(dict.fromkeys(t for t in themes if t in known))[:MAX_PER_NOTE]
        entry.proposed = [t for t in entry.proposed if t not in added]
        state.save_tag_entry(entry)
    parts = [f"объединено {len(merged)}", f"убрано {len(removed)}", f"добавлено {len(added)}"]
    return f"{', '.join(parts)}, всего тегов {len(book.tags)}"


def write_tags(cfg: Config, state: State, book: Book, notes: list[Note]) -> int:
    cache = state.tag_cache()
    known = set(book.tags)
    written = 0
    for note in notes:
        entry = cache.get(note.rel)
        if entry is None:
            continue
        auto = {t for t in entry.themes if t in known}
        if note.block in DOMAINS:
            auto.add(DOMAINS[note.block])
        try:
            if note.path.resolve() != cfg.vault.resolve() / note.rel or note.path.is_symlink():
                continue
            current_text = note.path.read_bytes().decode("utf-8", errors="replace")
        except FileNotFoundError:
            continue
        current_body = split_frontmatter(current_text)[1]
        if hashlib.sha256(current_body.encode()).hexdigest() != note.body_hash:
            continue
        current = get_tags(current_text)
        # In their own notes the owner's tags stay; Inbox and Wiki belong to this step.
        manual = {t for t in current if t not in entry.written} if note.own else set()
        want = sorted(auto | manual)
        if want != sorted(current):
            times = note.path.stat()
            atomic_write(note.path, set_tags(current_text, want))
            if note.own:  # tags must not lift an old note to "recently changed"
                os.utime(note.path, (times.st_atime, times.st_mtime))
            written += 1
        if entry.written != sorted(auto):
            entry.written = sorted(auto)
            state.save_tag_entry(entry)
    return written


def tag_all(cfg: Config, state: State, ask: Ask | None = None, today: dt.date | None = None) -> TagStats:
    ask = ask if ask is not None else (ask_codex if cfg.llm_provider == "codex" else ask_claude)
    stats = TagStats()
    relative = Path(cfg.tags_file)
    path = cfg.vault / relative
    if relative.is_absolute() or ".." in relative.parts or path.resolve() != cfg.vault.resolve() / relative:
        return TagStats(error="Словарь тегов находится вне разрешённого пути")
    if not path.is_file():
        return stats
    book = Book(path)
    notes = collect(cfg)
    live = {n.rel for n in notes}
    cache = state.tag_cache()
    shown = _shown(_candidates(cache, live))
    for key in cfg.blocks:
        todo = [n for n in notes if n.block == key
                and (n.rel not in cache or cache[n.rel].body_hash != n.body_hash)]
        if not todo:
            continue
        try:
            stats.tagged += tag_block(cfg, state, book, key, todo, ask, shown)
        except (TagError, OSError, subprocess.SubprocessError) as exc:
            stats.error = str(exc)[:200]
            log.warning("tagging %s failed: %s", key, stats.error)
    stats.added = promote(state, book, live)

    month = f"{today or dt.date.today():%Y-%m}"
    done = state.get("tag_review")
    if done is None:
        state.set("tag_review", month)
    elif done != month:
        try:
            stats.review = review(cfg, state, book, ask, live)
            state.set("tag_review", month)
        except (TagError, OSError, subprocess.SubprocessError) as exc:
            stats.error = f"пересмотр: {exc}"[:200]
    book.save()
    stats.written = write_tags(cfg, state, book, notes)
    log.info("tags: %d parsed, %d written, added %s", stats.tagged, stats.written, stats.added)
    return stats
