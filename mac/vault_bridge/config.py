"""Typed view of config.toml."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Block:
    key: str
    title: str
    folder: str
    inbox: str
    wiki: str


@dataclass(frozen=True)
class Config:
    vault: Path
    api_token: str
    blocks: dict[str, Block]
    ssh_host: str = ""
    remote_port: int = 8088
    api_url: str | None = None
    run_after_hour: int = 7
    max_push_per_run: int = 30
    # False once the bot sends the notes itself (PUBLISH_NOTES on the server).
    push_enabled: bool = True
    claude_bin: str = "claude"
    claude_model: str | None = None
    claude_oauth_token: str | None = None
    # The agent runs without user settings, so it cannot inherit a proxy from them.
    claude_https_proxy: str | None = None
    # The tagging step runs only while this dictionary exists in the vault.
    tags_file: str = "TWH/Теги.md"
    tag_model: str | None = "haiku"
    compile_timeout_sec: int = 900
    compile_batch: int = 40
    exclude: tuple[str, ...] = field(default=("Inbox", "Wiki", ".obsidian", ".trash", "Templates"))


def load(path: Path) -> Config:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    blocks = {
        key: Block(key=key, **{k: b[k] for k in ("title", "folder", "inbox", "wiki")})
        for key, b in raw.pop("blocks").items()
    }
    vault = Path(raw.pop("vault")).expanduser()
    if not (vault / ".obsidian").is_dir():
        raise SystemExit(f"{vault} does not look like an Obsidian vault (no .obsidian/)")
    if "exclude" in raw:
        raw["exclude"] = tuple(raw["exclude"])
    return Config(vault=vault, blocks=blocks, **raw)
