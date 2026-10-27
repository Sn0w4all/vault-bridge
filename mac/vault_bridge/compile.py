"""COMPILE: raw Inbox notes with `compiled: false` → Wiki/<Block>/ via `claude -p`.

Raw notes are never deleted, so the wiki can always be rebuilt from them. A
failed run leaves `compiled: false` in place and the next day picks it up.
"""
from __future__ import annotations

import datetime as dt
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


def build_prompt(block: Block, files: list[str]) -> str:
    return (
        PROMPT.read_text(encoding="utf-8")
        .replace("{{BLOCK_TITLE}}", block.title)
        .replace("{{INBOX_DIR}}", block.inbox)
        .replace("{{WIKI_DIR}}", block.wiki)
        .replace("{{FILES}}", "\n".join(f"- `{f}`" for f in files))
    )


def run_claude(cfg: Config, prompt: str) -> None:
    cmd = [
        cfg.claude_bin, "-p", prompt,
        "--allowedTools", TOOLS,
        "--permission-mode", "acceptEdits",
        "--output-format", "text",
    ]
    if cfg.claude_model:
        cmd += ["--model", cfg.claude_model]
    env = dict(os.environ)
    if cfg.claude_oauth_token:
        # Long-lived token from `claude setup-token`; survives where the browser login expires.
        env["CLAUDE_CODE_OAUTH_TOKEN"] = cfg.claude_oauth_token
    proc = subprocess.run(
        cmd, cwd=cfg.vault, capture_output=True, text=True,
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
                run_claude(cfg, build_prompt(block, batch))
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


