"""COMPILE: new Telegram records and own Obsidian notes → Wiki/<Block>/ via `claude -p`.

Sources are immutable, so the wiki can always be rebuilt from them. Telegram records
carry a `compiled` flag. Own notes must stay untouched, so they are tracked by hash in
the local state instead; a hash is saved only after the agent reports completion. A
failed run changes nothing and the next day picks it up.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

from vault_bridge.config import Block, Config
from vault_bridge.notes import atomic_write, content_hash, iter_notes, split_frontmatter
from vault_bridge.state import State

log = logging.getLogger(__name__)

PROMPT = Path(__file__).resolve().parent.parent / "prompts" / "compile_wiki.md"
KEEP_BACKUPS = 14
TOOLS = "Read,Write,Edit,Glob,Grep"
DONE_MARK = "ГОТОВО"
# Own notes are long, unlike Telegram records, so fewer fit into one run.
OWN_BATCH = 10
# What the bot writes into Inbox: Telegram records and the daily journal of tasks and reminders.
INBOX_SOURCES = ("tg", "journal")
# Notes hold forwarded text from anyone, so the agent gets least privilege: only these
# tools, no MCP, no user settings (they re-enable Bash), and only this block's folders.
# Claude Code may read its working directory by default, hence the explicit denials.


@dataclass
class BlockResult:
    processed: int = 0
    notes: int = 0  # own Obsidian notes taken in (changed or removed)
    remaining: int = 0
    error: str | None = None
    restored: int = 0  # pages whose owner's section the agent touched and the code put back


@dataclass
class CompileStats:
    blocks: dict[str, BlockResult] = field(default_factory=dict)


def uncompiled(cfg: Config, block: Block) -> list[str]:
    inbox = cfg.vault / block.inbox
    if not inbox.is_dir() or inbox.resolve() != cfg.vault.resolve() / block.inbox:
        return []
    out = []
    for p in sorted(inbox.glob("*.md")):
        if p.is_symlink() or not p.is_file():
            continue
        meta, _ = split_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
        if meta.get("source") in INBOX_SOURCES and meta.get("compiled") != "true":
            out.append(p.relative_to(cfg.vault).as_posix())
    return out


def own_changes(cfg: Config, state: State, block: Block) -> tuple[dict[str, str], list[str]]:
    """Own notes of a block: ({path: hash} new or changed since the wiki saw them, removed)."""
    known = state.wiki_sources(block.key)
    current: dict[str, str] = {}
    for key, path in iter_notes(cfg):
        if key != block.key:
            continue
        text = path.read_bytes().decode("utf-8", errors="replace")
        meta, _ = split_frontmatter(text)
        if meta.get("source") != "tg":
            current[path.relative_to(cfg.vault).as_posix()] = content_hash(text)
    changed = {p: h for p, h in current.items() if known.get(p) != h}
    return changed, sorted(set(known) - set(current))


def backup_wiki(cfg: Config, backups: Path) -> Path | None:
    roots = [cfg.vault / b.wiki for b in cfg.blocks.values() if (cfg.vault / b.wiki).is_dir()]
    if not roots:
        return None
    backups.mkdir(parents=True, exist_ok=True)
    dest = backups / f"wiki-{dt.datetime.now():%Y%m%d-%H%M%S}.tar.gz"
    with tarfile.open(dest, "w:gz") as tar:
        for r in roots:
            tar.add(r, arcname=r.relative_to(cfg.vault).as_posix())
    for old in sorted(backups.glob("wiki-*.tar.gz"))[:-KEEP_BACKUPS]:
        old.unlink()
    return dest


def workdir(cfg: Config, block: Block) -> Path:
    """The narrowest folder holding the block's sources and wiki."""
    return cfg.vault / os.path.commonpath([block.inbox, block.wiki, block.folder])


def _rel(cfg: Config, block: Block, path: str) -> str:
    return os.path.relpath(cfg.vault / path, workdir(cfg, block))


def _rule(tool: str, path: Path, folder: bool = True) -> str:
    """Absolute paths: a relative `./Work/**` also matches a nested `Inbox/Work`."""
    return f"{tool}(/{path.resolve().as_posix()}{'/**' if folder else ''})"


def denied_reads(root: Path, keep: list[Path]) -> list[str]:
    """Read rules for everything under root except `keep` and the way down to it."""
    rules: list[str] = []
    for entry in sorted(root.iterdir()):
        if entry.name == ".DS_Store" or entry in keep:
            continue
        if any(k.is_relative_to(entry) for k in keep):
            rules += denied_reads(entry, keep)
        else:
            rules.append(_rule("Read", entry, entry.is_dir()))
    return rules


def permissions(cfg: Config, block: Block) -> str:
    """Settings JSON rather than flags: the vault path has a space, and flags split on it."""
    writable = [cfg.vault / block.inbox, cfg.vault / block.wiki]
    readable = [*writable, cfg.vault / block.folder]
    allow = [_rule("Read", f) for f in readable] + [_rule("Edit", f) for f in writable]
    deny = denied_reads(workdir(cfg, block), readable)
    return json.dumps({"permissions": {"allow": allow, "deny": deny}}, ensure_ascii=False)


def _listing(cfg: Config, block: Block, paths: list[str]) -> str:
    return "\n".join(f"- `{_rel(cfg, block, p)}`" for p in paths) or "нет"


def build_prompt(
    cfg: Config, block: Block, files: list[str],
    changed: list[str] | None = None, removed: list[str] | None = None,
) -> str:
    return (
        PROMPT.read_text(encoding="utf-8")
        .replace("{{BLOCK_TITLE}}", block.title)
        .replace("{{INBOX_DIR}}", _rel(cfg, block, block.inbox))
        .replace("{{WIKI_DIR}}", _rel(cfg, block, block.wiki))
        .replace("{{NOTES_DIR}}", _rel(cfg, block, block.folder))
        .replace("{{TODAY}}", dt.date.today().isoformat())
        .replace("{{TG_FILES}}", _listing(cfg, block, files))
        .replace("{{NOTES_CHANGED}}", _listing(cfg, block, changed or []))
        .replace("{{NOTES_REMOVED}}", _listing(cfg, block, removed or []))
    )


def claude_env(cfg: Config) -> dict[str, str]:
    env = dict(os.environ)
    if cfg.claude_oauth_token:
        # Long-lived token from `claude setup-token`; survives where the browser login expires.
        env["CLAUDE_CODE_OAUTH_TOKEN"] = cfg.claude_oauth_token
    if cfg.claude_https_proxy:
        env["HTTPS_PROXY"] = env["HTTP_PROXY"] = cfg.claude_https_proxy
    return env


def run_claude(cfg: Config, block: Block, prompt: str) -> str:
    cwd = workdir(cfg, block)
    cmd = [
        cfg.claude_bin, "-p", prompt,
        "--tools", TOOLS,
        "--settings", permissions(cfg, block),
        "--disallowedTools", "Bash", "WebFetch", "WebSearch",
        "--permission-mode", "dontAsk",
        "--strict-mcp-config",
        "--setting-sources", "project",
        "--output-format", "text",
    ]
    if cfg.claude_model:
        cmd += ["--model", cfg.claude_model]
    proc = subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True,
        timeout=cfg.compile_timeout_sec, env=claude_env(cfg),
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[-500:] or f"exit {proc.returncode}")
    log.info("claude: %s", proc.stdout.strip()[-300:])
    return proc.stdout


# The owner writes this section by hand; the prompt forbids touching it, the code makes sure.
OWNER_SECTION = re.compile(r"^## От владельца[ \t]*\n.*?(?=^## |\Z)", re.M | re.S)


def owner_sections(wiki: Path) -> dict[Path, tuple[str, str]]:
    """{page: (whole text, the owner's section)} for pages that have one."""
    found = {}
    for p in wiki.rglob("*.md"):
        text = p.read_text(encoding="utf-8", errors="replace")
        if m := OWNER_SECTION.search(text):
            found[p] = (text, m.group(0))
    return found


def restore_owner_sections(before: dict[Path, tuple[str, str]]) -> int:
    """Put back every owner's section the agent changed, moved out or deleted with its page."""
    restored = 0
    for path, (old_text, section) in before.items():
        text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else None
        m = OWNER_SECTION.search(text) if text is not None else None
        if m and m.group(0).strip() == section.strip():
            continue
        if text is None:
            new = old_text
        elif m:
            new = text[: m.start()] + section + text[m.end():]
        else:
            new = text.rstrip("\n") + "\n\n" + section.rstrip("\n") + "\n"
        atomic_write(path, new)
        log.warning("owner section restored: %s", path.name)
        restored += 1
    return restored


def compile_block(cfg: Config, state: State, block: Block, files: list[str]) -> BlockResult:
    res = BlockResult()
    changed, removed = own_changes(cfg, state, block)
    (cfg.vault / block.wiki).mkdir(parents=True, exist_ok=True)
    # Batches keep each Claude run's context small; stop if a batch makes no progress.
    while files or changed or removed:
        tg_batch, own_batch = files[: cfg.compile_batch], list(changed)[:OWN_BATCH]
        prompt = build_prompt(cfg, block, tg_batch, own_batch, removed)
        kept = owner_sections(cfg.vault / block.wiki) if cfg.llm_provider == "claude" else {}
        try:
            if cfg.llm_provider == "codex":
                from vault_bridge.codex_wiki import run_wiki_batch

                reply = run_wiki_batch(cfg, block, prompt, inbox_batch=tg_batch,
                                       own_batch=own_batch, removed=removed)
            else:
                reply = run_claude(cfg, block, prompt)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            res.error = str(exc)[:300]
            log.error("compile %s failed: %s", block.key, res.error)
            break
        finally:
            res.restored += restore_owner_sections(kept)
        if cfg.llm_provider == "codex":
            finished = set(tg_batch)  # the staged result already validated every one
            left = [path for path in files if path not in finished]
            res.processed += len(finished)
        else:
            left = uncompiled(cfg, block)
            res.processed += len(files) - len(left)
        if (own_batch or removed) and DONE_MARK not in (reply or ""):
            res.error = "Модель не подтвердила обработку заметок"
            break
        if tg_batch and len(left) >= len(files):
            res.error = "Модель не отметила записки как compiled"
            break
        for path in own_batch:
            state.save_wiki_source(path, block.key, changed.pop(path))
        for path in removed:
            state.drop_wiki_source(path)
        res.notes += len(own_batch) + len(removed)
        removed = []
        files = left
    res.remaining = len(uncompiled(cfg, block)) + len(changed) + len(removed)
    return res


def compile_all(cfg: Config, backups: Path, state: State) -> CompileStats:
    stats = CompileStats()
    tg = {k: uncompiled(cfg, b) for k, b in cfg.blocks.items()}
    own = {k: own_changes(cfg, state, b) for k, b in cfg.blocks.items()}
    todo = [k for k in cfg.blocks if tg[k] or own[k][0] or own[k][1]]
    if not todo:
        return stats
    backup_wiki(cfg, backups)
    for key in todo:
        stats.blocks[key] = compile_block(cfg, state, cfg.blocks[key], tg[key])
    return stats
