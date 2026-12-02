from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from vault_bridge.codex import run_codex


PROMPT = "Разбери синтетическую записку и верни ответ."
SCHEMA = {
    "type": "object",
    "properties": {"message": {"type": "string"}},
    "required": ["message"],
    "additionalProperties": False,
}


@pytest.fixture
def runner_config() -> SimpleNamespace:
    return SimpleNamespace(
        codex_bin="/opt/homebrew/bin/codex",
        codex_model="test-model",
        codex_home="/private/var/tmp/vault-bridge-codex-test-home",
        codex_https_proxy="http://127.0.0.1:7890",
        compile_timeout_sec=17,
    )


def _option(command: list[str], *names: str) -> str:
    return next(command[command.index(name) + 1] for name in names if name in command)


def test_codex_runs_read_only_and_returns_final_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner_config: SimpleNamespace
) -> None:
    private_env = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
    for key in private_env:
        monkeypatch.setenv(key, "foreign-provider-test-value")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")

    def run(command, **kwargs):
        assert str(command[0]) == runner_config.codex_bin
        assert "exec" in command
        assert _option(command, "--sandbox", "-s") == "read-only"
        assert "--ephemeral" in command
        assert "--ignore-user-config" in command
        assert "--dangerously-bypass-approvals-and-sandbox" not in command
        assert _option(command, "--model", "-m") == runner_config.codex_model
        if "--cd" in command or "-C" in command:
            assert Path(_option(command, "--cd", "-C")) == tmp_path
        else:
            assert Path(kwargs["cwd"]) == tmp_path
        assert PROMPT not in command
        assert kwargs["input"] in (PROMPT, PROMPT.encode())
        assert kwargs["timeout"] == runner_config.compile_timeout_sec
        assert all(key not in kwargs["env"] for key in private_env)
        for key in ("HTTPS_PROXY", "HTTP_PROXY"):
            assert kwargs["env"][key] == runner_config.codex_https_proxy
        schema_path = Path(_option(command, "--output-schema"))
        assert json.loads(schema_path.read_text()) == SCHEMA
        result_path = Path(_option(command, "--output-last-message", "-o"))
        result_path.write_text('{"message":"результат"}', encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout='{"type":"event"}', stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    result = run_codex(runner_config, PROMPT, cwd=tmp_path, schema=SCHEMA)

    assert json.loads(result) == {"message": "результат"}


def test_codex_without_schema_does_not_request_structured_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner_config: SimpleNamespace
) -> None:
    def run(command, **kwargs):
        assert "--output-schema" not in command
        result_path = Path(_option(command, "--output-last-message", "-o"))
        result_path.write_text("Проверка завершена.", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="irrelevant event log", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    assert run_codex(runner_config, PROMPT, cwd=tmp_path).strip() == "Проверка завершена."


def test_codex_failed_process_does_not_expose_model_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner_config: SimpleNamespace
) -> None:
    def run(command, **kwargs):
        result_path = Path(_option(command, "--output-last-message", "-o"))
        result_path.write_text("private partial response", encoding="utf-8")
        return subprocess.CompletedProcess(command, 7, stdout="private stdout", stderr="private stderr")

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(RuntimeError) as failure:
        run_codex(runner_config, PROMPT, cwd=tmp_path)

    message = str(failure.value)
    assert "codex" in message.lower()
    assert "private" not in message
    assert PROMPT not in message


def test_codex_missing_final_message_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner_config: SimpleNamespace
) -> None:
    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout="private stdout", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(RuntimeError) as failure:
        run_codex(runner_config, PROMPT, cwd=tmp_path)

    assert "private" not in str(failure.value)


def test_codex_times_out_without_exposing_partial_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner_config: SimpleNamespace
) -> None:
    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"], output="private text")

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises((RuntimeError, subprocess.TimeoutExpired)) as failure:
        run_codex(runner_config, PROMPT, cwd=tmp_path)

    assert "private text" not in str(failure.value)
    assert PROMPT not in str(failure.value)


@pytest.mark.parametrize(
    ("stderr", "model", "fallback", "expected"),
    [
        ("ERROR: Selected model is at capacity. Please try a different model.",
         "primary", "reserve", ["primary", "reserve"]),
        ("ERROR: Selected model is at capacity. Please try a different model.",
         None, "reserve", [None, "reserve"]),
        ("ERROR: Selected model is at capacity. Please try a different model.",
         "primary", "primary", ["primary"]),
        ("ERROR: Selected model is at capacity. Please try a different model.",
         "primary", None, ["primary"]),
        ("ERROR: HTTP 401 Unauthorized", "primary", "reserve", ["primary"]),
        ("ERROR: HTTP 429 rate limit", "primary", "reserve", ["primary"]),
    ],
)
def test_model_fallback_is_bounded_and_only_for_capacity(
    monkeypatch, tmp_path, cfg, stderr, model, fallback, expected,
):
    from dataclasses import replace

    from vault_bridge.codex import with_model_fallback

    cfg = replace(cfg, codex_model=model, codex_fallback_model=fallback)
    attempts = []

    def fail(command, **kwargs):
        attempts.append(_option(command, "--model") if "--model" in command else None)
        return subprocess.CompletedProcess(command, 1, stdout="private stdout", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(RuntimeError) as error:
        with_model_fallback(cfg, lambda attempt: run_codex(attempt, PROMPT, cwd=tmp_path))

    assert attempts == expected
    assert "private" not in str(error.value)
    assert ("перегружена" in str(error.value)) == ("at capacity" in stderr)
