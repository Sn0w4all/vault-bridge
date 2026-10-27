import datetime as dt
from dataclasses import replace

import sync
from vault_bridge import compile as comp
from vault_bridge.compile import compile_all, uncompiled


def raw(cfg, name, compiled="false"):
    p = cfg.vault / "Inbox/Work" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\nsource: tg\ncompiled: {compiled}\n---\nbody")
    return p


def test_uncompiled_lists_only_pending(cfg):
    raw(cfg, "a.md")
    raw(cfg, "b.md", compiled="true")
    assert uncompiled(cfg, cfg.blocks["work"]) == ["Inbox/Work/a.md"]


def test_compile_marks_progress_and_backs_up(cfg, tmp_path, monkeypatch):
    raw(cfg, "a.md")
    (cfg.vault / "Wiki/Work").mkdir(parents=True)
    (cfg.vault / "Wiki/Work/index.md").write_text("old")

    def fake_claude(cfg_, prompt):
        assert "Inbox/Work/a.md" in prompt and "Wiki/Work" in prompt
        p = cfg.vault / "Inbox/Work/a.md"
        p.write_text(p.read_text().replace("compiled: false", "compiled: true"))

    monkeypatch.setattr(comp, "run_claude", fake_claude)
    stats = compile_all(cfg, tmp_path / "bk")
    r = stats.blocks["work"]
    assert r.processed == 1 and r.remaining == 0 and r.error is None
    assert len(list((tmp_path / "bk").glob("wiki-*.tar.gz"))) == 1


def test_compile_failure_keeps_notes_pending(cfg, tmp_path, monkeypatch):
    raw(cfg, "a.md")

    def boom(cfg_, prompt):
        raise RuntimeError("limit reached")

    monkeypatch.setattr(comp, "run_claude", boom)
    r = compile_all(cfg, tmp_path / "bk").blocks["work"]
    assert r.error and r.remaining == 1


def test_run_claude_passes_oauth_token(cfg, monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["env"] = kw["env"]

        class P:
            returncode, stdout, stderr = 0, "ok", ""

        return P()

    monkeypatch.setattr(comp.subprocess, "run", fake_run)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)

    comp.run_claude(cfg, "p")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["env"]

    comp.run_claude(replace(cfg, claude_oauth_token="tok"), "p")
    assert seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"


def test_is_due(state):
    morning = dt.datetime(2026, 10, 26, 8, 0)
    assert sync.is_due(state, 7, morning)
    assert not sync.is_due(state, 7, morning.replace(hour=6))
    state.set("last_success", "2026-10-26")
    assert not sync.is_due(state, 7, morning)
    assert sync.is_due(state, 7, morning + dt.timedelta(days=1))
