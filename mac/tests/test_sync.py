"""The daily run on the Mac: wiki and tags only, the bot does the Telegram ↔ vault work."""
import argparse
import contextlib

import pytest

import sync
from vault_bridge.compile import BlockResult, CompileStats
from vault_bridge.state import State
from vault_bridge.tags import TagStats


class Api:
    notes: list[str] = []

    def __init__(self, url, token):
        pass

    def health(self):
        pass

    def notify(self, text):
        Api.notes.append(text)

    def close(self):
        pass


def args(**kw):
    base = dict(config="x", if_due=False, once=True, no_compile=False)
    return argparse.Namespace(**(base | kw))


@pytest.fixture
def run(cfg, tmp_path, monkeypatch):
    Api.notes = []
    calls = []

    @contextlib.contextmanager
    def api(_):
        yield "http://x"

    monkeypatch.setattr(sync, "HOME", tmp_path)
    monkeypatch.setattr(sync, "_api", api)
    monkeypatch.setattr(sync, "BridgeClient", Api)
    monkeypatch.setattr(sync.config_mod, "load", lambda path: cfg)
    monkeypatch.setattr(sync, "compile_all", lambda *a: calls.append("compile") or CompileStats())
    monkeypatch.setattr(sync, "tag_all", lambda *a: calls.append("tags") or TagStats())
    return calls


def test_mac_builds_the_wiki_and_tags_and_reports(run, tmp_path):
    assert sync.run(args()) == 0
    assert run == ["compile", "tags"]
    state = State(tmp_path / "state.db")
    assert state.get("last_success")
    assert state.get("last_provider") == "claude"
    assert "вики" in Api.notes[-1]
    assert "из TG" not in Api.notes[-1] and "из волта" not in Api.notes[-1]


def test_no_compile_skips_both_model_steps(run):
    assert sync.run(args(no_compile=True)) == 0
    assert run == []


def test_failure_is_reported_once_a_day_and_retried(run, tmp_path, monkeypatch):
    def boom(*a):
        raise RuntimeError("модель недоступна")

    monkeypatch.setattr(sync, "compile_all", boom)
    assert sync.run(args()) == 1
    assert sync.run(args()) == 1
    assert [n for n in Api.notes if n.startswith("❌")] == ["❌ Синк волта упал: RuntimeError: модель недоступна"]
    assert State(tmp_path / "state.db").get("last_success") is None


def test_report_shows_each_block(cfg):
    stats = CompileStats(blocks={"work": BlockResult(processed=2, notes=1),
                                 "personal": BlockResult(processed=0, remaining=3, error="лимит")})
    text = sync.report(cfg, stats)
    assert "вики «Работа» ✅ 2 записок, 1 заметок" in text
    assert "вики «Личное» ⚠️ 0 записок, осталось 3: лимит" in text


def test_codex_partial_result_stays_due_and_reports_once(run, cfg, tmp_path, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(sync.config_mod, "load", lambda _: replace(cfg, llm_provider="codex"))
    monkeypatch.setattr(
        sync, "compile_all",
        lambda *_: CompileStats({"work": BlockResult(remaining=1, error="Codex: timeout")}),
    )

    assert sync.run(args()) == 1
    assert sync.run(args()) == 1
    assert len(Api.notes) == 1
    assert "Codex: timeout" in Api.notes[0]
    assert State(tmp_path / "state.db").get("last_success") is None


def test_codex_tag_error_stays_due(run, cfg, tmp_path, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(sync.config_mod, "load", lambda _: replace(cfg, llm_provider="codex"))
    monkeypatch.setattr(sync, "tag_all", lambda *_: TagStats(error="Codex: invalid result"))

    assert sync.run(args()) == 1
    assert "Codex: invalid result" in Api.notes[0]
    assert State(tmp_path / "state.db").get("last_success") is None



def test_successful_codex_run_records_provider(run, cfg, tmp_path, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(sync.config_mod, "load", lambda _: replace(cfg, llm_provider="codex"))
    assert sync.run(args()) == 0
    state = State(tmp_path / "state.db")
    assert state.get("last_provider") == "codex" and state.get("last_success")
