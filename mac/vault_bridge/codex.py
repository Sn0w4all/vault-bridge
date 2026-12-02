"""Restricted non-interactive Codex CLI for the Mac pipeline."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TypeVar

from vault_bridge.config import Config

log = logging.getLogger(__name__)
T = TypeVar("T")
_CAPACITY = re.compile(r"^ERROR:[ \t]+Selected model is at capacity\b", re.IGNORECASE | re.MULTILINE)


class CodexCapacityError(RuntimeError):
    """The selected model is temporarily at capacity."""


def with_model_fallback(cfg: Config, attempt: Callable[[Config], T]) -> T:
    try:
        return attempt(cfg)
    except CodexCapacityError:
        fallback = cfg.codex_fallback_model
        if fallback is None or fallback == cfg.codex_model:
            raise
        log.warning("Codex model at capacity, retrying once with the configured fallback model")
    return attempt(replace(cfg, codex_model=fallback))


DISABLED = ("apps", "browser_use", "browser_use_external", "hooks",
            "in_app_browser", "multi_agent", "plugins")
ENV_KEYS = ("HOME", "LOGNAME", "USER", "PATH", "TMPDIR", "LANG", "LC_ALL",
            "SSL_CERT_FILE", "SSL_CERT_DIR")
WRITE_PROFILE = (
    'permissions.vault-bridge.filesystem={":root"="deny",":minimal"="read",":tmpdir"="deny",":slash_tmp"="deny",'
    '":workspace_roots"={"."="write"}}'
)


def codex_env(cfg: Config) -> dict[str, str]:
    env = {key: os.environ[key] for key in ENV_KEYS if key in os.environ}
    env["CODEX_HOME"] = str(Path(cfg.codex_home).expanduser().resolve())
    if cfg.codex_https_proxy:
        env["HTTPS_PROXY"] = env["HTTP_PROXY"] = cfg.codex_https_proxy
    return env


def _failure_reason(stderr: str) -> str:
    detail = stderr.casefold()
    if "429" in detail or "rate limit" in detail or "usage limit" in detail or "quota" in detail:
        return "исчерпан лимит"
    if "403" in detail:
        return "HTTP 403 при обращении к модели"
    if "401" in detail or "not logged in" in detail or "unauthorized" in detail:
        return "не пройдена авторизация"
    if "sandbox_apply" in detail or "sandbox-exec" in detail:
        return "не запустилась изоляция macOS"
    return "команда завершилась с ошибкой"


def run_codex(
    cfg: Config, prompt: str, *, cwd: Path, write: bool = False, schema: dict | None = None,
) -> str:
    """Give the model either a private writable workspace or no shell tools."""
    flags = [
        "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
        "-c", 'web_search="disabled"', "-c", "project_doc_max_bytes=0",
        "-c", 'cli_auth_credentials_store="file"', "-c", "mcp_servers={}",
    ]
    disabled = DISABLED
    if write:
        flags += ["-c", 'default_permissions="vault-bridge"', "-c", WRITE_PROFILE,
                  "-c", "permissions.vault-bridge.network.enabled=false"]
    else:
        flags += ["--sandbox", "read-only"]
        disabled += ("shell_tool", "unified_exec")
    for name in disabled:
        flags += ["--disable", name]
    if cfg.codex_model:
        flags += ["--model", cfg.codex_model]

    with tempfile.TemporaryDirectory(prefix="vault-bridge-codex-result-") as scratch:
        result = Path(scratch) / "last-message"
        if schema is not None:
            schema_path = result.with_name("schema.json")
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            flags += ["--output-schema", str(schema_path)]
        command = [cfg.codex_bin, "-a", "never", "exec", *flags,
                   "--output-last-message", str(result), "-"]
        try:
            proc = subprocess.run(
                command, input=prompt, cwd=cwd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", env=codex_env(cfg),
                timeout=cfg.compile_timeout_sec,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Codex: тайм-аут через {cfg.compile_timeout_sec} с") from None
        except OSError as exc:
            raise RuntimeError(f"Codex: запуск недоступен ({type(exc).__name__})") from None

        if proc.returncode:
            if _CAPACITY.search(proc.stderr):
                raise CodexCapacityError(f"Codex: выбранная модель перегружена (код {proc.returncode})")
            raise RuntimeError(f"Codex: {_failure_reason(proc.stderr)} (код {proc.returncode})")
        if result.is_file():
            reply = result.read_text(encoding="utf-8").strip()
            if reply:
                return reply
        raise RuntimeError("Codex: пустой итоговый ответ")
