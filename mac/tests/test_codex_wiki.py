import json
from pathlib import Path

import pytest

from vault_bridge import codex_wiki

INBOX = Path("Inbox/Work/source.md")
OWN = Path("Work/own.md")
OLD = Path("Work/old.md")
PAGE = Path("Wiki/Work/topic.md")
INDEX = Path("Wiki/Work/index.md")
LOG = Path("Wiki/Work/log.md")
OWNER = "## От владельца\nМой исходный текст.\n"
PENDING = "---\nsource: tg\ncompiled: false\ntags: [mine]\n---\nНе отдам свои слова.\n"


def write_file(root, path, data):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(data)
    return file


def run(cfg, *, own=(), removed=(), inbox=(INBOX,)):
    return codex_wiki.run_wiki_batch(
        cfg, cfg.blocks["work"], "исходный промпт",
        inbox_batch=[path.as_posix() for path in inbox],
        own_batch=[path.as_posix() for path in own],
        removed=[path.as_posix() for path in removed],
    )


def fake_runner(cfg, monkeypatch, *, own=(), removed=(), change=None, inbox=(INBOX,)):
    def fake(config, prompt, *, cwd, write, schema):
        assert cwd != cfg.vault and not cwd.is_relative_to(cfg.vault)
        assert write and schema["type"] == "object"
        assert "исходный промпт" in prompt
        assert not (cwd / "Work/private.md").exists()
        assert not (cwd / "Work/AGENTS.md").exists()
        assert not (cwd / "Personal").exists()
        for path in inbox:
            source = cwd / path
            source.write_text(source.read_text().replace("compiled: false", "compiled: true"))
        write_file(cwd, LOG, (cwd / LOG).read_text() + "\n## [2026-11-30] ingest\n")
        if change:
            change(cwd)
        return json.dumps({
            "ready_inbox": [p.as_posix() for p in inbox],
            "ready_own": [p.as_posix() for p in own],
            "ready_removed": [p.as_posix() for p in removed],
        })

    monkeypatch.setattr(codex_wiki, "run_codex", fake)


@pytest.fixture
def recovery(cfg):
    write_file(cfg.vault, INBOX, PENDING)
    write_file(cfg.vault, OWN, "Слова владельца.")
    write_file(cfg.vault, Path("Work/private.md"), "Старое содержимое вне пачки.")
    write_file(cfg.vault, Path("Work/AGENTS.md"), "Ненадёжные указания.")
    write_file(cfg.vault, Path("Personal/outside.md"), "Другой раздел.")
    write_file(cfg.vault, PAGE, "# Тема\n" + OWNER)
    write_file(cfg.vault, INDEX, "- [[topic]] — описание\n")
    write_file(cfg.vault, LOG, "# Журнал\n")


def test_apply_provenance_and_compiled_only(cfg, recovery, monkeypatch):
    def edit(stage):
        assert (stage / OWN).read_text() == "Слова владельца."
        write_file(stage, PAGE, "# Тема\n- «Не отдам свои слова.» ^[tier:own-hypothesis, src:[[source]], 2026-11]\n"
              "- Слова владельца. ^[tier:near, src:[[own]], 2026-11]\n" + OWNER)

    fake_runner(cfg, monkeypatch, own=[OWN], change=edit)
    assert run(cfg, own=[OWN]).startswith("ГОТОВО")
    assert (cfg.vault / INBOX).read_text() == PENDING.replace("compiled: false", "compiled: true")
    assert (cfg.vault / OWN).read_text() == "Слова владельца."
    assert "src:[[source]]" in (cfg.vault / PAGE).read_text()
    assert (cfg.vault / PAGE).read_text().endswith(OWNER)


@pytest.mark.parametrize("bad_edit", [
    lambda root: write_file(root, Path("unrelated.md"), "Вне списка"),
    lambda root: write_file(root, OWN, "Чужая правка"),
    lambda root: write_file(root, INBOX, PENDING.replace("false", "true").replace("слова.", "другое.")),
    lambda root: write_file(root, PAGE, "# Тема\n## От владельца\nПереписано."),
    lambda root: write_file(root, PAGE, "# Тема\n- Новый факт ^[tier:near, src:[[unknown]], 2026-11]\n" + OWNER),
    lambda root: write_file(root, PAGE, "# Тема\n- Старый источник вне пачки ^[tier:near, src:[[private]], 2026-11]\n" + OWNER),
    lambda root: write_file(root, PAGE, "# Тема\n- «Пересказ» ^[tier:own-hypothesis, src:[[source]], 2026-11]\n" + OWNER),
    lambda root: write_file(root, LOG, "Старый журнал стёрт."),
    lambda root: (root / PAGE).unlink(),
])
def test_reject_bad_delta_without_touching_live_vault(cfg, recovery, monkeypatch, bad_edit):
    fake_runner(cfg, monkeypatch, own=[OWN], change=bad_edit)
    with pytest.raises(RuntimeError):
        run(cfg, own=[OWN])
    assert (cfg.vault / INBOX).read_text() == PENDING
    assert (cfg.vault / OWN).read_text() == "Слова владельца."
    assert (cfg.vault / PAGE).read_text() == "# Тема\n" + OWNER
    assert (cfg.vault / LOG).read_text() == "# Журнал\n"


def test_reject_missing_completion_even_if_files_were_written(cfg, recovery, monkeypatch):
    fake_runner(cfg, monkeypatch)
    complete = codex_wiki.run_codex

    def not_acknowledged(*args, **kwargs):
        complete(*args, **kwargs)
        return '{"ready_inbox":[],"ready_own":[],"ready_removed":[]}'

    monkeypatch.setattr(codex_wiki, "run_codex", not_acknowledged)
    with pytest.raises(RuntimeError):
        run(cfg)
    assert (cfg.vault / INBOX).read_text() == PENDING


def test_reject_concurrent_vault_edit(cfg, recovery, monkeypatch):
    def edit(stage):
        write_file(cfg.vault, OWN, "Сохранено владельцем во время запуска.")
        write_file(stage, PAGE, "# Тема\n- Факт ^[tier:near, src:[[source]], 2026-11]\n" + OWNER)

    fake_runner(cfg, monkeypatch, own=[OWN], change=edit)
    with pytest.raises(RuntimeError):
        run(cfg, own=[OWN])
    assert (cfg.vault / INBOX).read_text() == PENDING
    assert (cfg.vault / OWN).read_text() == "Сохранено владельцем во время запуска."
    assert (cfg.vault / PAGE).read_text() == "# Тема\n" + OWNER


def test_reject_symlink_before_reading_own_source(cfg, recovery, monkeypatch, tmp_path):
    target = write_file(tmp_path, Path("outside.md"), "Секретный тест вне волта")
    alias = cfg.vault / "Work/link.md"
    alias.symlink_to(target)
    fake_runner(cfg, monkeypatch, own=[Path("Work/link.md")])
    with pytest.raises(RuntimeError):
        run(cfg, own=[Path("Work/link.md")])
    assert (cfg.vault / INBOX).read_text() == PENDING


def test_accept_removed_source_only_when_its_references_are_gone(cfg, recovery, monkeypatch):
    write_file(cfg.vault, PAGE, "# Тема\n- Удалённый факт ^[tier:near, src:[[old]], 2026-11]\n" + OWNER)
    fake_runner(cfg, monkeypatch, inbox=[], removed=[OLD])
    with pytest.raises(RuntimeError):
        run(cfg, inbox=[], removed=[OLD])
    fake_runner(cfg, monkeypatch, inbox=[], removed=[OLD],
                change=lambda stage: write_file(stage, PAGE, "# Тема\n" + OWNER))
    assert run(cfg, inbox=[], removed=[OLD]).startswith("ГОТОВО")
    assert (cfg.vault / PAGE).read_text() == "# Тема\n" + OWNER


def test_existing_reference_is_not_a_new_acknowledgement(cfg, recovery, monkeypatch):
    write_file(cfg.vault, PAGE, "# Тема\n- Старый факт ^[tier:near, src:[[source]], 2026-11]\n" + OWNER)
    fake_runner(cfg, monkeypatch)
    with pytest.raises(RuntimeError, match="source reference or skip reason"):
        run(cfg)
    assert (cfg.vault / INBOX).read_text() == PENDING


def test_allow_moving_an_exact_historical_quote(cfg, recovery, monkeypatch):
    moved = Path("Wiki/Work/new.md")
    thought = "- «Старое содержимое вне пачки.» ^[tier:own-hypothesis, src:[[private]], 2026-11]\n"
    write_file(cfg.vault, PAGE, "# Тема\n" + thought + OWNER)

    def edit(stage):
        write_file(stage, PAGE, "# Тема\n- Новый факт ^[tier:near, src:[[source]], 2026-11]\n" + OWNER)
        write_file(stage, moved, "# Новая страница\n" + thought)
        write_file(stage, INDEX, (stage / INDEX).read_text() + "- [[new]] — описание\n")

    fake_runner(cfg, monkeypatch, change=edit)
    run(cfg)
    assert thought in (cfg.vault / moved).read_text()
    assert thought not in (cfg.vault / PAGE).read_text()


def test_rolls_back_durable_wiki_edits_when_inbox_write_fails(cfg, recovery, monkeypatch):
    fake_runner(
        cfg, monkeypatch,
        change=lambda stage: write_file(stage, PAGE, "# Тема\n- Факт ^[tier:near, src:[[source]], 2026-11]\n" + OWNER),
    )
    replace = codex_wiki._replace

    def fail_inbox(path, data, mode):
        if path == cfg.vault / INBOX:
            assert "# Тема\n- Факт" in (cfg.vault / PAGE).read_text()
            raise OSError("synthetic disk error")
        replace(path, data, mode)

    monkeypatch.setattr(codex_wiki, "_replace", fail_inbox)
    with pytest.raises(RuntimeError, match="could not safely read or publish"):
        run(cfg)
    assert (cfg.vault / PAGE).read_text() == "# Тема\n" + OWNER
    assert (cfg.vault / LOG).read_text() == "# Журнал\n"
    assert (cfg.vault / INBOX).read_text() == PENDING


def test_rolls_back_when_a_target_changes_during_publication(cfg, recovery, monkeypatch):
    def edit(stage):
        write_file(stage, PAGE, "# Тема\n- Новый факт ^[tier:near, src:[[source]], 2026-11]\n" + OWNER)

    fake_runner(cfg, monkeypatch, change=edit)
    replace = codex_wiki._replace

    def change_inbox_after_log(path, data, mode):
        replace(path, data, mode)
        if path == cfg.vault / LOG and b"2026-11-30" in data:
            write_file(cfg.vault, INBOX, PENDING + "Сохранено из Obsidian.\n")

    monkeypatch.setattr(codex_wiki, "_replace", change_inbox_after_log)
    with pytest.raises(RuntimeError, match="changed during publication"):
        run(cfg)
    assert (cfg.vault / LOG).read_text() == "# Журнал\n"
    assert (cfg.vault / PAGE).read_text() == "# Тема\n" + OWNER
    assert (cfg.vault / INBOX).read_text() == PENDING + "Сохранено из Obsidian.\n"


@pytest.mark.parametrize("past", [
    "- Старый факт. ^[tier:near, src:[[private]], 2026-10]\n",
    "- Старый многострочный факт.\n  ^[tier:near, src:[[private]], 2026-10]\n",
    "- 2026-10-31: «Старое содержимое вне пачки.» ^[tier:own-hypothesis, src:[[private]], 2026-10]\n",
    "- Факт из нескольких источников. ^[tier:near, src:[[private]], src:[[source]], 2026-10]\n",
])
def test_reject_loss_of_unaffected_historical_claim(cfg, recovery, monkeypatch, past):
    write_file(cfg.vault, PAGE, "# Тема\n" + past + OWNER)
    new = "- Новый факт. ^[tier:near, src:[[source]], 2026-11]\n"
    fake_runner(cfg, monkeypatch, change=lambda stage: write_file(stage, PAGE, "# Тема\n" + new + OWNER))
    with pytest.raises(RuntimeError, match="historical claim"):
        run(cfg)
    assert (cfg.vault / PAGE).read_text() == "# Тема\n" + past + OWNER
    assert (cfg.vault / INBOX).read_text() == PENDING


def test_keep_historical_prose_when_only_continuation_source_survives(cfg, recovery, monkeypatch):
    provenance = "  ^[tier:near, src:[[private]], 2026-10]\n"
    original = "# Тема\n- Старое утверждение.\n" + provenance + OWNER
    write_file(cfg.vault, PAGE, original)
    new = "- Новый факт. ^[tier:near, src:[[source]], 2026-11]\n"
    fake_runner(cfg, monkeypatch,
                change=lambda stage: write_file(stage, PAGE, "# Тема\n" + new + provenance + OWNER))
    with pytest.raises(RuntimeError, match="historical claim"):
        run(cfg)
    assert (cfg.vault / PAGE).read_text() == original


def test_allow_citation_added_to_preserved_assertion(cfg, recovery, monkeypatch):
    past = "- Факт. ^[tier:near, src:[[private]], 2026-10]\n"
    write_file(cfg.vault, PAGE, "# Тема\n" + past + OWNER)

    def edit(stage):
        supported = "> - Факт. ^[tier:near, src:[[private]], 2026-10; src:[[source]], 2026-11]\n"
        write_file(stage, PAGE, "# Тема\n" + supported + OWNER)

    fake_runner(cfg, monkeypatch, change=edit)
    run(cfg)
    assert "src:[[source]]" in (cfg.vault / PAGE).read_text()


def test_allow_only_affected_claim_to_be_replaced(cfg, recovery, monkeypatch):
    past = "- Старый факт. ^[tier:near, src:[[own]], 2026-10]\n"
    saved = "- Другой факт. ^[tier:near, src:[[private]], 2026-10]\n"
    write_file(cfg.vault, PAGE, "# Тема\n" + past + saved + OWNER)
    update = "- Новый факт. ^[tier:near, src:[[own]], 2026-11]\n"
    fake_runner(cfg, monkeypatch, own=[OWN], inbox=[],
                change=lambda stage: write_file(stage, PAGE, "# Тема\n" + update + saved + OWNER))
    run(cfg, own=[OWN], inbox=[])
    assert (cfg.vault / PAGE).read_text() == "# Тема\n" + update + saved + OWNER


def test_reject_dropping_index_link_to_surviving_page(cfg, recovery, monkeypatch):
    def edit(stage):
        write_file(stage, INDEX, "# Индекс\n")
        write_file(stage, PAGE, "# Тема\n- Новый факт. ^[tier:near, src:[[source]], 2026-11]\n" + OWNER)

    fake_runner(cfg, monkeypatch, change=edit)
    with pytest.raises(RuntimeError, match="index.*surviving"):
        run(cfg)
    assert (cfg.vault / INDEX).read_text() == "- [[topic]] — описание\n"


def test_reject_new_unsourced_assertion_without_rejecting_code_or_relations(cfg, recovery, monkeypatch):
    safe = (
        "# Тема\n"
        "- Новый факт. ^[tier:near, src:[[source]], 2026-11]\n"
        "## Связи\n- [[topic]] — развивает тему\n"
        "## Дела\n```tasks\n- локальная команда\n```\n"
    )
    fabricated = "## Текущее состояние\n- Несуществующая договорённость.\n"
    fake_runner(cfg, monkeypatch,
                change=lambda stage: write_file(stage, PAGE, safe + fabricated + OWNER))
    with pytest.raises(RuntimeError, match="without a source"):
        run(cfg)
    fake_runner(cfg, monkeypatch, change=lambda stage: write_file(stage, PAGE, safe + OWNER))
    assert run(cfg).startswith("ГОТОВО")


def test_preserves_unaffected_hypothesis_tier(cfg, recovery, monkeypatch):
    past = "- «Старое содержимое вне пачки.» ^[tier:own-hypothesis, src:[[private]], 2026-10]\n"
    write_file(cfg.vault, PAGE, "# Тема\n" + past + OWNER)
    promoted = past.replace("own-hypothesis", "near").replace("src:[[private]]", "src:[[private]], src:[[source]]")
    fake_runner(cfg, monkeypatch, change=lambda stage: write_file(stage, PAGE, "# Тема\n" + promoted + OWNER))
    with pytest.raises(RuntimeError, match="historical claim"):
        run(cfg)
    assert past in (cfg.vault / PAGE).read_text()


@pytest.mark.parametrize("manual", ["", OWNER])
def test_only_empty_page_can_be_removed_from_index_after_source_deletion(cfg, recovery, monkeypatch, manual):
    past = "- Старый факт. ^[tier:near, src:[[old]], 2026-10]\n"
    write_file(cfg.vault, PAGE, "# Тема\n" + past + manual)

    def edit(stage):
        write_file(stage, PAGE, "# Тема\n" + manual)
        write_file(stage, INDEX, "# Индекс\n")

    fake_runner(cfg, monkeypatch, inbox=[], removed=[OLD], change=edit)
    if manual:
        with pytest.raises(RuntimeError, match="index.*surviving"):
            run(cfg, inbox=[], removed=[OLD])
    else:
        assert run(cfg, inbox=[], removed=[OLD]).startswith("ГОТОВО")


def test_allow_source_reference_on_indented_continuation(cfg, recovery, monkeypatch):
    sourced = "- Новый факт.\n  ^[tier:near, src:[[source]], 2026-11]\n"
    fake_runner(cfg, monkeypatch, change=lambda stage: write_file(stage, PAGE, "# Тема\n" + sourced + OWNER))
    assert run(cfg).startswith("ГОТОВО")


def test_capacity_fallback_starts_from_clean_wiki_snapshot(cfg, recovery, monkeypatch):
    from dataclasses import replace

    from vault_bridge.codex import CodexCapacityError

    cfg = replace(cfg, codex_model="primary", codex_fallback_model="reserve")
    fake_runner(cfg, monkeypatch, change=lambda stage: write_file(
        stage, PAGE, "# Тема\n- Не отдам свои слова. ^[tier:near, src:[[source]], 2026-11]\n" + OWNER,
    ))
    complete = codex_wiki.run_codex
    stages = []

    def attempt(config, prompt, *, cwd, write, schema):
        assert not (cwd / "abandoned.md").exists()
        assert (cwd / INBOX).read_text() == PENDING
        stages.append(cwd)
        if config.codex_model == "primary":
            write_file(cwd, INBOX, "partial write")
            write_file(cwd, Path("abandoned.md"), "partial write")
            raise CodexCapacityError("capacity")
        assert config.codex_model == "reserve"
        assert cwd != stages[0] and not stages[0].exists()
        assert (cfg.vault / INBOX).read_text() == PENDING
        return complete(config, prompt, cwd=cwd, write=write, schema=schema)

    monkeypatch.setattr(codex_wiki, "run_codex", attempt)
    assert run(cfg) == "ГОТОВО"
    assert len(stages) == 2
    assert (cfg.vault / INBOX).read_text() == PENDING.replace("compiled: false", "compiled: true")
    assert not (cfg.vault / "abandoned.md").exists()


def test_history_retry_starts_clean_and_preserves_the_previous_journal_result(cfg, recovery, monkeypatch):
    old = "- Начало задачи. ^[tier:near, src:[[private]], 2026-10]\n"
    new = "- Итог задачи. ^[tier:near, src:[[source]], 2026-11]\n"
    merged = "- Начало задачи. Итог задачи. ^[tier:near, src:[[private]], src:[[source]], 2026-11]\n"
    original = "# Тема\n" + old + OWNER
    write_file(cfg.vault, PAGE, original)
    fake_runner(cfg, monkeypatch)
    complete = codex_wiki.run_codex
    stages = []

    def attempt(config, prompt, *, cwd, write, schema):
        assert (cwd / PAGE).read_text() == original
        assert (cwd / INBOX).read_text() == PENDING
        assert (cfg.vault / PAGE).read_text() == original
        assert (cfg.vault / INBOX).read_text() == PENDING
        stages.append(cwd)
        if len(stages) == 1:
            write_file(cwd, PAGE, "# Тема\n" + merged + OWNER)
        else:
            assert len(stages) == 2 and not stages[0].exists()
            assert "Предыдущая версия не прошла проверку истории" in prompt
            assert old.strip() in prompt
            write_file(cwd, PAGE, "# Тема\n" + old + new + OWNER)
        return complete(config, prompt, cwd=cwd, write=write, schema=schema)

    monkeypatch.setattr(codex_wiki, "run_codex", attempt)
    assert run(cfg) == "ГОТОВО"
    assert len(stages) == 2
    assert (cfg.vault / PAGE).read_text() == "# Тема\n" + old + new + OWNER
    assert (cfg.vault / INBOX).read_text() == PENDING.replace("compiled: false", "compiled: true")
