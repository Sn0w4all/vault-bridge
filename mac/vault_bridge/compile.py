"""COMPILE: raw Inbox notes with `compiled: false` → Wiki/<Block>/ via `claude -p`.

Raw notes are never deleted, so the wiki can always be rebuilt from them. A
failed run leaves `compiled: false` in place and the next day picks it up.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

from vault_bridge.config import Block, Config
from vault_bridge.notes import split_frontmatter

log = logging.getLogger(__name__)

PROMPT = Path(__file__).resolve().parent.parent / "prompts" / "compile_wiki.md"
KEEP_BACKUPS = 14
TOOLS = "Read,Write,Edit,Glob,Grep"
# Notes hold forwarded text from anyone, so the agent gets least privilege: only these
# tools, no MCP, no user settings (they re-enable Bash), and only this block's folders.
# Claude Code may read its working directory by default, hence the explicit denials.


@dataclass
class BlockResult:
    processed: int = 0
    remaining: int = 0
    error: str | None = None


@dataclass
class CompileStats:
    blocks: dict[str, BlockResult] = field(default_factory=dict)


def uncompiled(cfg: Config, block: Block) -> list[str]:
    inbox = cfg.vault / block.inbox
    if not inbox.is_dir():
        return []
    out = []
    for p in sorted(inbox.glob("*.md")):
        meta, _ = split_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
        if meta.get("source") == "tg" and meta.get("compiled") != "true":
            out.append(p.relative_to(cfg.vault).as_posix())
    return out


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
    """The narrowest folder holding both the inbox and the wiki of a block."""
    return cfg.vault / os.path.commonpath([block.inbox, block.wiki])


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
    keep = [cfg.vault / block.inbox, cfg.vault / block.wiki]
    allow = [_rule(tool, folder) for tool in ("Read", "Edit") for folder in keep]
    deny = denied_reads(workdir(cfg, block), keep)
    return json.dumps({"permissions": {"allow": allow, "deny": deny}}, ensure_ascii=False)


def build_prompt(cfg: Config, block: Block, files: list[str]) -> str:
    return (
        PROMPT.read_text(encoding="utf-8")
        .replace("{{BLOCK_TITLE}}", block.title)
        .replace("{{INBOX_DIR}}", _rel(cfg, block, block.inbox))
        .replace("{{WIKI_DIR}}", _rel(cfg, block, block.wiki))
        .replace("{{FILES}}", "\n".join(f"- `{_rel(cfg, block, f)}`" for f in files))
    )


def run_claude(cfg: Config, block: Block, prompt: str) -> None:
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
    env = dict(os.environ)
    if cfg.claude_oauth_token:
        # Long-lived token from `claude setup-token`; survives where the browser login expires.
        env["CLAUDE_CODE_OAUTH_TOKEN"] = cfg.claude_oauth_token
    proc = subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True,
        timeout=cfg.compile_timeout_sec, env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[-500:] or f"exit {proc.returncode}")
    log.info("claude: %s", proc.stdout.strip()[-300:])


def compile_all(cfg: Config, backups: Path) -> CompileStats:
    stats = CompileStats()
    work = {k: uncompiled(cfg, b) for k, b in cfg.blocks.items()}
    if not any(work.values()):
        return stats
    backup_wiki(cfg, backups)

    for key, block in cfg.blocks.items():
        files = work[key]
        if not files:
            continue
        res = BlockResult()
        (cfg.vault / block.wiki).mkdir(parents=True, exist_ok=True)
        # Batches keep each Claude run's context small; stop if a batch makes no progress.
        while files:
            batch = files[: cfg.compile_batch]
            try:
                run_claude(cfg, block, build_prompt(cfg, block, batch))
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                res.error = str(exc)[:300]
                log.error("compile %s failed: %s", key, res.error)
                break
            left = uncompiled(cfg, block)
            res.processed += len(files) - len(left)
            if len(left) >= len(files):
                res.error = "Claude не отметил записки как compiled"
                break
            files = left
        res.remaining = len(uncompiled(cfg, block))
        stats.blocks[key] = res
    return stats


