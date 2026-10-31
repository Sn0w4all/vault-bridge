import datetime as dt
import json
from dataclasses import replace

import sync
from vault_bridge import compile as comp
from vault_bridge.compile import compile_all, uncompiled
from vault_bridge.config import Block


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

    def fake_claude(cfg_, block, prompt):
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

    def boom(cfg_, block, prompt):
        raise RuntimeError("limit reached")

    monkeypatch.setattr(comp, "run_claude", boom)
    r = compile_all(cfg, tmp_path / "bk").blocks["work"]
    assert r.error and r.remaining == 1


def test_run_claude_passes_oauth_token(cfg, monkeypatch):
    seen = {}

    (cfg.vault / "Inbox/Work").mkdir(parents=True)
    (cfg.vault / "Wiki/Work").mkdir(parents=True)

    def fake_run(cmd, **kw):
        seen["env"] = kw["env"]

        class P:
            returncode, stdout, stderr = 0, "ok", ""

        return P()

    monkeypatch.setattr(comp.subprocess, "run", fake_run)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)

    comp.run_claude(cfg, cfg.blocks["work"], "p")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["env"]

    comp.run_claude(replace(cfg, claude_oauth_token="tok"), cfg.blocks["work"], "p")
    assert seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"


def test_is_due(state):
    morning = dt.datetime(2026, 10, 26, 8, 0)
    assert sync.is_due(state, 7, morning)
    assert not sync.is_due(state, 7, morning.replace(hour=6))
    state.set("last_success", "2026-10-26")
    assert not sync.is_due(state, 7, morning)
    assert sync.is_due(state, 7, morning + dt.timedelta(days=1))


def vault_tree(cfg):
    for d in ("TWH/Inbox/Work/_files", "TWH/Inbox/Pers", "TWH/Wiki/Work", "TWH/Wiki/Pers", "TWH/Work", "1. Pers"):
        (cfg.vault / d).mkdir(parents=True)
    (cfg.vault / "TWH/note.md").write_text("x")
    block = Block(key="work", title="Работа", folder="TWH/Work", inbox="TWH/Inbox/Work", wiki="TWH/Wiki/Work")
    return replace(cfg, blocks={"work": block}), block


def test_agent_runs_inside_the_narrowest_folder(cfg):
    cfg, block = vault_tree(cfg)
    assert comp.workdir(cfg, block) == cfg.vault / "TWH"
    prompt = comp.build_prompt(cfg, block, ["TWH/Inbox/Work/a.md"])
    assert "`Inbox/Work/a.md`" in prompt and "TWH/" not in prompt


def test_permissions_cover_everything_but_the_block(cfg):
    cfg, block = vault_tree(cfg)
    rules = json.loads(comp.permissions(cfg, block))["permissions"]
    root = cfg.vault.resolve() / "TWH"
    assert rules["allow"] == [
        f"Read(/{root}/Inbox/Work/**)", f"Read(/{root}/Wiki/Work/**)",
        f"Edit(/{root}/Inbox/Work/**)", f"Edit(/{root}/Wiki/Work/**)",
    ]
    assert set(rules["deny"]) == {
        f"Read(/{root}/Inbox/Pers/**)", f"Read(/{root}/Wiki/Pers/**)",
        f"Read(/{root}/Work/**)", f"Read(/{root}/note.md)",
    }


def test_nested_folder_with_the_same_name_is_not_denied(cfg):
    """`TWH/Work` is denied, `TWH/Inbox/Work` must stay readable."""
    cfg, block = vault_tree(cfg)
    deny = json.loads(comp.permissions(cfg, block))["permissions"]["deny"]
    assert not any("/Inbox/Work" in r or "/Wiki/Work" in r for r in deny)


def test_agent_flags_grant_only_the_block(cfg, monkeypatch):
    cfg, block = vault_tree(cfg)
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, cwd=kw["cwd"])
        return type("P", (), {"returncode": 0, "stdout": "ok", "stderr": ""})

    monkeypatch.setattr(comp.subprocess, "run", fake_run)
    comp.run_claude(cfg, block, "p")
    cmd = seen["cmd"]
    assert seen["cwd"] == cfg.vault / "TWH"
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--tools") + 1] == "Read,Write,Edit,Glob,Grep"
    assert "--strict-mcp-config" in cmd and cmd[cmd.index("--setting-sources") + 1] == "project"
    assert "--allowedTools" not in cmd
    denied = cmd[cmd.index("--disallowedTools") + 1:cmd.index("--permission-mode")]
    assert denied == ["Bash", "WebFetch", "WebSearch"]
    json.loads(cmd[cmd.index("--settings") + 1])
