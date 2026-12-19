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


def test_daily_journal_is_compiled_like_a_telegram_record(cfg):
    journal = cfg.vault / "Inbox/Work/2026-11-02_дела.md"
    journal.parent.mkdir(parents=True)
    journal.write_text("---\nsource: journal\nblock: work\ncompiled: false\n---\n## Сделано\n- Отчёт\n")
    raw(cfg, "a.md")
    other = cfg.vault / "Inbox/Work/b.md"
    other.write_text("---\nsource: chat\ncompiled: false\n---\nbody")
    assert uncompiled(cfg, cfg.blocks["work"]) == ["Inbox/Work/2026-11-02_дела.md", "Inbox/Work/a.md"]


def test_prompt_keeps_lists_out_and_points_people_to_a_live_query():
    text = comp.PROMPT.read_text(encoding="utf-8")
    assert "## Журнал дел" in text and "в вики их не копируй" in text
    assert "```tasks\n  not done\n  path includes Tasks/\n  description includes 👤 Имя\n  ```" in text
    assert "Новую страницу ради одного запроса не заводи" in text
    assert "Итог важнее начала" in text
    assert "Итог добавь отдельным пунктом" in text
    assert "допиши итог в ту же строку" not in text


def test_prompt_never_touches_the_owners_section():
    text = comp.PROMPT.read_text(encoding="utf-8")
    assert "Раздел `## От владельца` пишет только владелец." in text
    assert "Не меняй, не переноси, не сокращай и не удаляй его" in text


def test_compile_marks_progress_and_backs_up(cfg, state, tmp_path, monkeypatch):
    raw(cfg, "a.md")
    (cfg.vault / "Wiki/Work").mkdir(parents=True)
    (cfg.vault / "Wiki/Work/index.md").write_text("old")

    def fake_claude(cfg_, block, prompt):
        assert "Inbox/Work/a.md" in prompt and "Wiki/Work" in prompt
        p = cfg.vault / "Inbox/Work/a.md"
        p.write_text(p.read_text().replace("compiled: false", "compiled: true"))

    monkeypatch.setattr(comp, "run_claude", fake_claude)
    stats = compile_all(cfg, tmp_path / "bk", state)
    r = stats.blocks["work"]
    assert r.processed == 1 and r.remaining == 0 and r.error is None
    assert len(list((tmp_path / "bk").glob("wiki-*.tar.gz"))) == 1


def test_compile_failure_keeps_notes_pending(cfg, state, tmp_path, monkeypatch):
    raw(cfg, "a.md")

    def boom(cfg_, block, prompt):
        raise RuntimeError("limit reached")

    monkeypatch.setattr(comp, "run_claude", boom)
    r = compile_all(cfg, tmp_path / "bk", state).blocks["work"]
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


def test_run_claude_passes_the_proxy_explicitly(cfg, monkeypatch):
    """launchd has no proxy and the agent skips user settings: a real outage on 01.11.2026."""
    (cfg.vault / "Inbox/Work").mkdir(parents=True)
    (cfg.vault / "Wiki/Work").mkdir(parents=True)
    seen = {}

    def fake_run(cmd, **kw):
        seen["env"] = kw["env"]
        return type("P", (), {"returncode": 0, "stdout": "ok", "stderr": ""})

    monkeypatch.setattr(comp.subprocess, "run", fake_run)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    comp.run_claude(cfg, cfg.blocks["work"], "p")
    assert "HTTPS_PROXY" not in seen["env"]

    comp.run_claude(replace(cfg, claude_https_proxy="http://p:1"), cfg.blocks["work"], "p")
    assert seen["env"]["HTTPS_PROXY"] == seen["env"]["HTTP_PROXY"] == "http://p:1"


def test_is_due(state):
    morning = dt.datetime(2026, 10, 26, 8, 0)
    assert sync.is_due(state, 7, morning)
    assert not sync.is_due(state, 7, morning.replace(hour=6))
    state.set("last_success", "2026-10-26")
    assert not sync.is_due(state, 7, morning)
    assert sync.is_due(state, 7, morning + dt.timedelta(days=1))



def test_sync_starts_after_five_and_the_example_says_the_same(state):
    # 05:00: the bot writes yesterday's journal and the guard copies the VPS soon after midnight,
    # so the wiki is built from a full day well before the working day starts.
    import tomllib
    from pathlib import Path

    from vault_bridge.config import Config

    example = tomllib.loads((Path(__file__).parents[1] / "config.toml.example").read_text())
    hour = Config.__dataclass_fields__["run_after_hour"].default
    assert hour == example["run_after_hour"] == 5
    assert not sync.is_due(state, hour, dt.datetime(2026, 11, 5, 4, 59))
    assert sync.is_due(state, hour, dt.datetime(2026, 11, 5, 5, 0))

def vault_tree(cfg):
    for d in ("TWH/Inbox/Work/_files", "TWH/Inbox/Pers", "TWH/Wiki/Work", "TWH/Wiki/Pers", "TWH/Work", "TWH/Pers", "1. Pers"):
        (cfg.vault / d).mkdir(parents=True)
    (cfg.vault / "TWH/note.md").write_text("x")
    block = Block(key="work", title="Работа", folder="TWH/Work", inbox="TWH/Inbox/Work", wiki="TWH/Wiki/Work")
    return replace(cfg, blocks={"work": block}), block


def test_agent_runs_inside_the_narrowest_folder(cfg):
    cfg, block = vault_tree(cfg)
    assert comp.workdir(cfg, block) == cfg.vault / "TWH"
    prompt = comp.build_prompt(cfg, block, ["TWH/Inbox/Work/a.md"], ["TWH/Work/n.md"], ["TWH/Work/old.md"])
    assert "`Inbox/Work/a.md`" in prompt and "`Work/n.md`" in prompt and "`Work/old.md`" in prompt
    assert "TWH/" not in prompt and "{{" not in prompt


def test_prompt_says_none_for_empty_lists(cfg):
    cfg, block = vault_tree(cfg)
    assert comp.build_prompt(cfg, block, [], [], []).count("\nнет\n") == 3


def test_one_off_tasks_stay_out_of_the_wiki(cfg):
    # Tasks live in the bot's lists and TWH/Tasks; a page of them in the wiki would drift.
    cfg, block = vault_tree(cfg)
    prompt = comp.build_prompt(cfg, block, [], [], [])
    assert "Дела.md" not in prompt and "пропустил дело" in prompt


def test_permissions_cover_everything_but_the_block(cfg):
    cfg, block = vault_tree(cfg)
    rules = json.loads(comp.permissions(cfg, block))["permissions"]
    root = cfg.vault.resolve() / "TWH"
    assert rules["allow"] == [
        f"Read(/{root}/Inbox/Work/**)", f"Read(/{root}/Wiki/Work/**)", f"Read(/{root}/Work/**)",
        f"Edit(/{root}/Inbox/Work/**)", f"Edit(/{root}/Wiki/Work/**)",
    ]
    assert set(rules["deny"]) == {
        f"Read(/{root}/Inbox/Pers/**)", f"Read(/{root}/Wiki/Pers/**)",
        f"Read(/{root}/Pers/**)", f"Read(/{root}/note.md)",
    }


def test_agent_can_read_own_notes_but_never_write_them(cfg):
    cfg, block = vault_tree(cfg)
    allow = json.loads(comp.permissions(cfg, block))["permissions"]["allow"]
    assert not any(r.startswith("Edit") and r.endswith("/TWH/Work/**)") for r in allow)


def test_nested_folder_with_the_same_name_is_not_denied(cfg):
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
    assert comp.run_claude(cfg, block, "p") == "ok"
    cmd = seen["cmd"]
    assert seen["cwd"] == cfg.vault / "TWH"
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--tools") + 1] == "Read,Write,Edit,Glob,Grep"
    assert "--strict-mcp-config" in cmd and cmd[cmd.index("--setting-sources") + 1] == "project"
    assert "--allowedTools" not in cmd
    denied = cmd[cmd.index("--disallowedTools") + 1:cmd.index("--permission-mode")]
    assert denied == ["Bash", "WebFetch", "WebSearch"]
    json.loads(cmd[cmd.index("--settings") + 1])


# --- own Obsidian notes ------------------------------------------------------------------
def note(cfg, name, text="заметка"):
    p = cfg.vault / "Work" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def agent(calls, reply="ГОТОВО: источников 1"):
    def run(cfg_, block, prompt):
        calls.append(prompt)
        return reply

    return run


def test_own_note_goes_in_once_and_the_file_stays_untouched(cfg, state, tmp_path, monkeypatch):
    calls = []
    p = note(cfg, "a.md")
    monkeypatch.setattr(comp, "run_claude", agent(calls))

    r = compile_all(cfg, tmp_path / "bk", state).blocks["work"]
    assert r.notes == 1 and r.remaining == 0 and r.error is None
    assert "`Work/a.md`" in calls[0]
    assert p.read_text() == "заметка"
    assert compile_all(cfg, tmp_path / "bk", state).blocks == {}
    assert len(calls) == 1


def test_changed_note_goes_in_again(cfg, state, tmp_path, monkeypatch):
    calls = []
    p = note(cfg, "a.md")
    monkeypatch.setattr(comp, "run_claude", agent(calls))
    compile_all(cfg, tmp_path / "bk", state)
    p.write_text("новая версия")
    assert compile_all(cfg, tmp_path / "bk", state).blocks["work"].notes == 1
    assert len(calls) == 2


def test_removed_note_is_reported_to_the_agent_once(cfg, state, tmp_path, monkeypatch):
    calls = []
    p = note(cfg, "a.md")
    monkeypatch.setattr(comp, "run_claude", agent(calls))
    compile_all(cfg, tmp_path / "bk", state)
    p.unlink()
    assert compile_all(cfg, tmp_path / "bk", state).blocks["work"].notes == 1
    assert "`Work/a.md`" in calls[1].split("удалённые из волта:")[1]
    assert state.wiki_sources("work") == {}
    assert compile_all(cfg, tmp_path / "bk", state).blocks == {}


def test_note_is_retried_if_the_agent_did_not_confirm(cfg, state, tmp_path, monkeypatch):
    calls = []
    note(cfg, "a.md")
    monkeypatch.setattr(comp, "run_claude", agent(calls, reply="что-то пошло не так"))
    r = compile_all(cfg, tmp_path / "bk", state).blocks["work"]
    assert r.error and r.remaining == 1 and state.wiki_sources("work") == {}


def test_failed_run_keeps_the_note_for_tomorrow(cfg, state, tmp_path, monkeypatch):
    note(cfg, "a.md")

    def boom(cfg_, block, prompt):
        raise RuntimeError("ECONNRESET")

    monkeypatch.setattr(comp, "run_claude", boom)
    assert compile_all(cfg, tmp_path / "bk", state).blocks["work"].remaining == 1
    assert state.wiki_sources("work") == {}


def test_published_tg_copies_are_not_own_notes(cfg, state, tmp_path, monkeypatch):
    calls = []
    note(cfg, "a.md", "---\nsource: tg\n---\nx")
    monkeypatch.setattr(comp, "run_claude", agent(calls))
    assert compile_all(cfg, tmp_path / "bk", state).blocks == {}


def test_long_list_is_split_into_batches(cfg, state, tmp_path, monkeypatch):
    calls = []
    for i in range(comp.OWN_BATCH + 3):
        note(cfg, f"{i}.md", str(i))
    monkeypatch.setattr(comp, "run_claude", agent(calls))
    r = compile_all(cfg, tmp_path / "bk", state).blocks["work"]
    assert len(calls) == 2 and r.notes == comp.OWN_BATCH + 3 and r.remaining == 0


def test_records_and_notes_are_compiled_together(cfg, state, tmp_path, monkeypatch):
    raw(cfg, "t.md")
    note(cfg, "a.md")

    def both(cfg_, block, prompt):
        p = cfg.vault / "Inbox/Work/t.md"
        p.write_text(p.read_text().replace("compiled: false", "compiled: true"))
        return "ГОТОВО"

    monkeypatch.setattr(comp, "run_claude", both)
    r = compile_all(cfg, tmp_path / "bk", state).blocks["work"]
    assert (r.processed, r.notes, r.remaining, r.error) == (1, 1, 0, None)


OWNER = "## От владельца\nЛидеры — это руководители направлений.\n### Состав\n- Иванов\n"


def page(cfg, name, text):
    p = cfg.vault / "Wiki/Work" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_owner_section_survives_whatever_the_agent_does(cfg, state, monkeypatch):
    raw(cfg, "a.md")
    edited = page(cfg, "лидеры.md", f"# лидеры\n\n{OWNER}\n## Дела\nзапрос\n")
    dropped = page(cfg, "Иванов.md", f"# Иванов\n## Текущее состояние\n- факт\n\n{OWNER}")
    deleted = page(cfg, "Петров.md", f"# Петров\n{OWNER}")
    untouched = page(cfg, "Мысли.md", "# Мысли\n")

    def agent(cfg_, block, prompt):
        edited.write_text(edited.read_text().replace("руководители направлений", "РУКОВОДИТЕЛИ"))
        dropped.write_text("# Иванов\n## Текущее состояние\n- факт\n- новый факт\n")
        deleted.unlink()
        untouched.write_text("# Мысли\n- новая\n")
        raw(cfg, "a.md", compiled="true")
        return "ГОТОВО"

    monkeypatch.setattr(comp, "run_claude", agent)
    res = comp.compile_block(cfg, state, cfg.blocks["work"], ["Inbox/Work/a.md"])
    assert res.restored == 3 and res.error is None
    assert OWNER in edited.read_text() and edited.read_text().endswith("## Дела\nзапрос\n")
    assert dropped.read_text() == f"# Иванов\n## Текущее состояние\n- факт\n- новый факт\n\n{OWNER}"
    assert deleted.read_text() == f"# Петров\n{OWNER}"
    assert untouched.read_text() == "# Мысли\n- новая\n"
    assert "код вернул его на 3 стр." in sync.report(cfg, comp.CompileStats(blocks={"work": res}))


def test_agent_may_edit_the_rest_of_the_page_and_a_failed_run_still_restores(cfg, state, monkeypatch):
    raw(cfg, "a.md")
    moved = page(cfg, "лидеры.md", f"# лидеры\n{OWNER}")
    broken = page(cfg, "Иванов.md", f"# Иванов\n{OWNER}")

    def agent(cfg_, block, prompt):
        moved.write_text(f"# лидеры\n## Текущее состояние\n- факт\n\n{OWNER}")
        broken.write_text("# Иванов\n## От владельца\nпереписано\n")
        raise RuntimeError("timeout")

    monkeypatch.setattr(comp, "run_claude", agent)
    res = comp.compile_block(cfg, state, cfg.blocks["work"], ["Inbox/Work/a.md"])
    assert res.error == "timeout" and res.restored == 1
    assert moved.read_text() == f"# лидеры\n## Текущее состояние\n- факт\n\n{OWNER}"
    assert broken.read_text() == f"# Иванов\n{OWNER}"


def test_codex_batch_counts_its_own_progress_when_another_input_arrives(cfg, state, tmp_path, monkeypatch):
    from vault_bridge import codex_wiki

    cfg = replace(cfg, llm_provider="codex")
    first = raw(cfg, "first.md")
    calls = []

    def run_batch(cfg_, block, prompt, *, inbox_batch, own_batch, removed):
        calls.append(inbox_batch)
        first.write_text(first.read_text().replace("compiled: false", "compiled: true"))
        raw(cfg, "new.md")
        return "ГОТОВО"

    monkeypatch.setattr(codex_wiki, "run_wiki_batch", run_batch)
    result = compile_all(cfg, tmp_path / "bk", state).blocks["work"]
    assert result.error is None and result.processed == 1 and result.remaining == 1
    assert calls == [["Inbox/Work/first.md"]]
