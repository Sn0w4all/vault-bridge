import datetime as dt
import json
import os
import re
import subprocess
from dataclasses import replace

import pytest

import sync
from vault_bridge import compile as comp, tags
from vault_bridge.notes import content_hash, get_tags, set_tags, strip_tags
from vault_bridge.tags import MAX_TAGS, Book, tag_all


DAY = dt.date(2026, 11, 2)
PLAIN = "Встреча по бюджету.\n"
WITH_FM = "---\ntitle: x\ncreated: 2026-10-01\n---\nТекст\n"
BLOCK_LIST = "---\ntags:\n  - a\n  - b\ntitle: x\n---\nТекст\n"


# --- notes.py -----------------------------------------------------------------------------
@pytest.mark.parametrize("text", [PLAIN, WITH_FM, "", "---\nнезакрытый блок\n", "\n---\nтекст\n"])
def test_tagging_is_reversible_for_any_note(text):
    assert strip_tags(set_tags(text, ["a", "b"])) == text


@pytest.mark.parametrize("text", [PLAIN, WITH_FM])
def test_hash_of_an_untagged_note_stays_the_stored_one(text):
    import hashlib
    assert content_hash(text) == hashlib.sha256(text.encode()).hexdigest()


def test_hash_ignores_tags_and_sees_real_changes():
    assert content_hash(set_tags(WITH_FM, ["a"])) == content_hash(WITH_FM)
    assert content_hash(set_tags(WITH_FM, ["a"])) != content_hash(WITH_FM + "ещё\n")
    assert content_hash(set_tags(WITH_FM, ["a", "b"])) == content_hash(set_tags(WITH_FM, ["c"]))


@pytest.mark.parametrize("text,expected", [
    (PLAIN, []),
    ("---\ntags: [a, b]\n---\nт", ["a", "b"]),
    ("---\ntags: a, b\n---\nт", ["a", "b"]),
    ("---\ntags: []\n---\nт", []),
    (BLOCK_LIST, ["a", "b"]),
    ("---\ntags: ['a', \"b\"]\n---\nт", ["a", "b"]),
])
def test_get_tags(text, expected):
    assert get_tags(text) == expected


def test_set_tags_replaces_the_field_and_keeps_the_rest():
    text = set_tags(BLOCK_LIST, ["c"])
    assert get_tags(text) == ["c"] and "title: x" in text and text.endswith("---\nТекст\n")
    assert get_tags(set_tags(text, [])) == []


# --- setup --------------------------------------------------------------------------------
BOOK = """---
type: meta
---
# Словарь тегов

Предисловие владельца.

## Домены
- `work` — рабочее
- `pers` — личное

## Темы
- `контакт_центр` — контакт-центр (синонимы: кц, КЦ)
- `бюджет` — деньги
- `RAG`

Заметка в конце файла.
"""


class Model:
    """Answers by note text: `rules` maps a word in the note to tags and new topics."""

    def __init__(self, rules=None):
        self.rules, self.calls, self.fail = rules or {}, [], None
        self.review = {}

    def __call__(self, cfg, prompt):
        self.calls.append(prompt)
        if self.fail:
            raise self.fail
        if "пересматриваешь словарь" in prompt:
            return json.dumps(self.review, ensure_ascii=False)
        notes = json.loads(re.search(r"JSON:\n(\[.*\])\n", prompt, re.S).group(1))
        out = {}
        for n in notes:
            tags_, new = [], []
            for word, (t, nw) in self.rules.items():
                if word in n["text"]:
                    tags_ += t
                    new += nw
            out[str(n["id"])] = {"tags": tags_, "new": new}
        return "Вот ответ:\n```json\n" + json.dumps(out, ensure_ascii=False) + "\n```"


@pytest.fixture
def env(cfg, state):
    c = replace(cfg, tags_file="Теги.md")
    (c.vault / "Теги.md").write_text(BOOK, encoding="utf-8")
    state.set("tag_review", "2026-11")
    return c, state


def write(cfg, rel, text, old=True):
    p = cfg.vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    if old:
        stamp = 1_700_000_000
        os.utime(p, (stamp, stamp))
    return p


def inbox(cfg, name="2026-11-01_5.md", body="Встреча про кц", compiled="true", deleted="false"):
    return write(cfg, f"Inbox/Work/{name}",
                 f"---\nsource: tg\ndeleted: {deleted}\ncompiled: {compiled}\n---\n{body}\n")


KC = {"кц": (["кц"], [])}


# --- switch and targets -------------------------------------------------------------------
def test_step_is_off_without_a_dictionary(cfg, state):
    note = write(cfg, "Work/n.md", "кц")
    model = Model(KC)
    stats = tag_all(replace(cfg, tags_file="Нет.md"), state, model)
    assert model.calls == [] and stats.written == 0 and note.read_text() == "кц"


def test_inbox_notes_and_wiki_get_tags_and_keep_their_text(env):
    cfg, state = env
    files = [write(cfg, "Work/n.md", "Заметка про кц\n"), inbox(cfg),
             write(cfg, "Wiki/Work/Страница.md", "---\ntype: concept\n---\nСтраница про кц\n"),
             write(cfg, "Personal/м.md", "Личная мысль про кц\n")]
    before = [strip_tags(f.read_text()) for f in files]
    stats = tag_all(cfg, state, Model(KC), DAY)

    assert stats.written == 4
    assert [get_tags(f.read_text()) for f in files] == [
        ["work", "контакт_центр"], ["work", "контакт_центр"],
        ["work", "контакт_центр"], ["pers", "контакт_центр"]]
    assert [strip_tags(f.read_text()) for f in files] == before


def test_service_pages_canvas_deleted_and_empty_are_left_alone(env):
    cfg, state = env
    skip = [write(cfg, "Wiki/Work/index.md", "кц"), write(cfg, "Wiki/Work/log.md", "кц"),
            write(cfg, "Work/карта.canvas", '{"nodes": ["кц"]}'),
            inbox(cfg, deleted="true"), write(cfg, "Work/пусто.md", "\n"),
            write(cfg, "Inbox/Work/2026-11-02_дела.md",
                  "---\nsource: journal\ncompiled: true\n---\n## Сделано\n- Отчёт про кц\n")]
    before = [f.read_text() for f in skip]
    model = Model(KC)
    tag_all(cfg, state, model, DAY)
    assert [f.read_text() for f in skip] == before and model.calls == []


def test_owner_still_typing_is_not_disturbed(env):
    cfg, state = env
    note = write(cfg, "Work/n.md", "кц", old=False)
    tag_all(cfg, state, Model(KC), DAY)
    assert note.read_text() == "кц"


def test_old_note_keeps_its_modified_date(env):
    cfg, state = env
    note = write(cfg, "Work/n.md", "кц\n")
    tag_all(cfg, state, Model(KC), DAY)
    assert get_tags(note.read_text()) and note.stat().st_mtime == 1_700_000_000


def test_owners_tag_stays_and_wiki_agents_tag_goes(env):
    cfg, state = env
    own = write(cfg, "Work/n.md", "---\ntags: [мой_тег]\n---\nкц\n")
    page = write(cfg, "Wiki/Work/С.md", "---\ntags: [кц, ии-инициативы]\n---\nкц\n")
    model = Model(KC)
    tag_all(cfg, state, model, DAY)
    assert get_tags(own.read_text()) == ["work", "контакт_центр", "мой_тег"]
    assert get_tags(page.read_text()) == ["work", "контакт_центр"]


# --- no useless work ----------------------------------------------------------------------
def test_second_run_does_nothing_at_all(env):
    cfg, state = env
    note = write(cfg, "Work/n.md", "кц\n")
    model = Model(KC)
    tag_all(cfg, state, model, DAY)
    calls, stamp, data = len(model.calls), note.stat().st_mtime_ns, note.read_bytes()
    stats = tag_all(cfg, state, model, DAY)
    assert len(model.calls) == calls and stats.written == 0
    assert note.stat().st_mtime_ns == stamp and note.read_bytes() == data


def test_compiled_flag_changing_calls_no_model(env):
    cfg, state = env
    rec = inbox(cfg, compiled="false")
    model = Model(KC)
    tag_all(cfg, state, model, DAY)
    calls = len(model.calls)
    rec.write_text(rec.read_text().replace("compiled: false", "compiled: true"))
    assert tag_all(cfg, state, model, DAY).written == 0 and len(model.calls) == calls


def test_note_rebuilt_by_the_bot_gets_tags_back_without_the_model(env):
    cfg, state = env
    rec = inbox(cfg)
    model = Model(KC)
    tag_all(cfg, state, model, DAY)
    calls = len(model.calls)
    rec.write_text("---\nsource: tg\ndeleted: false\ncompiled: true\n---\nВстреча про кц\n")
    assert tag_all(cfg, state, model, DAY).written == 1
    assert get_tags(rec.read_text()) == ["work", "контакт_центр"] and len(model.calls) == calls


def test_changed_text_goes_back_to_the_model(env):
    cfg, state = env
    note = write(cfg, "Work/n.md", "кц\n")
    model = Model({**KC, "бюджет": (["бюджет"], [])})
    tag_all(cfg, state, model, DAY)
    write(cfg, "Work/n.md", set_tags(note.read_text(), get_tags(note.read_text())) + "теперь бюджет\n")
    tag_all(cfg, state, model, DAY)
    assert "бюджет" in get_tags(note.read_text()) and len(model.calls) == 2


def test_tagging_changes_no_hash_and_causes_no_wiki_rebuild(env):
    """The bot sends a note again when its hash changes, the wiki rebuilds on the same hash."""
    cfg, state = env
    a = write(cfg, "Work/a.md", "Без заголовка про кц\n")
    b = write(cfg, "Work/b.md", "---\ntitle: т\n---\nС заголовком про кц\n")
    before = {p: content_hash(p.read_text()) for p in (a, b)}
    block = cfg.blocks["work"]
    for path, digest in comp.own_changes(cfg, state, block)[0].items():
        state.save_wiki_source(path, "work", digest)

    assert tag_all(cfg, state, Model(KC), DAY).written == 2
    assert {p: content_hash(p.read_text()) for p in (a, b)} == before
    assert comp.own_changes(cfg, state, block) == ({}, [])

    write(cfg, "Work/a.md", a.read_text() + "новая строка\n")
    assert content_hash(a.read_text()) != before[a]
    assert len(comp.own_changes(cfg, state, block)[0]) == 1

def test_wiki_prompt_no_longer_asks_for_tags():
    template = comp.PROMPT.read_text(encoding="utf-8")
    assert "tags: []" not in template and "Поле `tags` не заполняй" in template


def test_model_gets_no_tools_and_blocks_stay_apart(env, monkeypatch):
    cfg, state = env
    write(cfg, "Work/n.md", "рабочее про кц\n")
    write(cfg, "Personal/м.md", "личное про кц\n")
    model = Model(KC)
    tag_all(cfg, state, model, DAY)
    assert len(model.calls) == 2
    assert not any("рабочее" in p and "личное про" in p for p in model.calls)

    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "{}", "")

    monkeypatch.setattr(tags.subprocess, "run", run)
    tags.ask_claude(cfg, "вопрос")
    cmd = seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == "" and "--strict-mcp-config" in cmd
    assert cmd[cmd.index("--model") + 1] == "haiku"


# --- what the model may do ----------------------------------------------------------------
def test_aliases_map_to_the_dictionary_and_junk_is_dropped(env):
    cfg, state = env
    note = write(cfg, "Work/n.md", "текст\n")
    tag_all(cfg, state, Model({"текст": (["КЦ", "#бюджет", "выдумка", "work", "бюджет"], [])}), DAY)
    assert get_tags(note.read_text()) == ["work", "бюджет", "контакт_центр"]


def test_no_more_than_four_themes(env):
    cfg, state = env
    extra = "".join(f"- `т{i}а`\n" for i in range(6))
    (cfg.vault / "Теги.md").write_text(BOOK + extra, encoding="utf-8")
    note = write(cfg, "Work/n.md", "текст\n")
    tag_all(cfg, state, Model({"текст": ([f"т{i}а" for i in range(6)], [])}), DAY)
    assert len(get_tags(note.read_text())) == 5        # four themes and the domain


@pytest.mark.parametrize("reply", ["не json", "[1, 2]", ""])
def test_bad_reply_changes_nothing_and_is_retried(env, reply):
    cfg, state = env
    note = write(cfg, "Work/n.md", "кц\n")
    stats = tag_all(cfg, state, lambda c, p: reply, DAY)
    assert stats.error and note.read_text() == "кц\n"
    tag_all(cfg, state, Model(KC), DAY)
    assert get_tags(note.read_text())


def test_failure_in_one_block_keeps_the_other(env):
    cfg, state = env
    write(cfg, "Work/n.md", "кц\n")
    other = write(cfg, "Personal/м.md", "кц\n")
    good = Model(KC)

    def flaky(c, prompt):
        if "«Работа»" in prompt:
            raise tags.TagError("сбой")
        return good(c, prompt)

    stats = tag_all(cfg, state, flaky, DAY)
    assert stats.error and get_tags(other.read_text())


def test_personal_prompt_forbids_interpretation():
    assert "Никаких диагнозов" in (tags.PROMPTS / "tag_notes.md").read_text(encoding="utf-8")


# --- dictionary: growth and the limit -----------------------------------------------------
NEW = {"лодка": ([], ["лодка_проект"])}


def test_new_topic_waits_for_a_second_note(env):
    cfg, state = env
    first = write(cfg, "Work/a.md", "лодка\n")
    model = Model(NEW)
    stats = tag_all(cfg, state, model, DAY)
    assert stats.added == [] and "лодка_проект" not in get_tags(first.read_text())

    second = write(cfg, "Work/b.md", "опять лодка\n")
    stats = tag_all(cfg, state, model, DAY)
    assert stats.added == ["лодка_проект"]
    assert "лодка_проект" in get_tags(first.read_text()) and "лодка_проект" in get_tags(second.read_text())
    text = (cfg.vault / "Теги.md").read_text(encoding="utf-8")
    assert "- `лодка_проект`" in text and "Заметка в конце файла." in text and "Предисловие владельца." in text


def fill_book(cfg, count):
    body = "## Темы\n" + "".join(f"- `тема{i}а`\n" for i in range(count))
    (cfg.vault / "Теги.md").write_text("- `work`\n- `pers`\n" + body, encoding="utf-8")


def test_limit_of_fifty_holds(env):
    cfg, state = env
    fill_book(cfg, MAX_TAGS - 2)
    write(cfg, "Work/a.md", "лодка\n")
    write(cfg, "Work/b.md", "лодка\n")
    stats = tag_all(cfg, state, Model(NEW), DAY)
    assert stats.added == [] and len(Book(cfg.vault / "Теги.md").tags) == MAX_TAGS


def test_only_one_slot_goes_to_the_most_wanted_candidate(env):
    cfg, state = env
    fill_book(cfg, MAX_TAGS - 3)
    for i in range(3):
        write(cfg, f"Work/a{i}.md", "лодка\n")
    write(cfg, "Work/b1.md", "дача\n")
    write(cfg, "Work/b2.md", "дача\n")
    model = Model({**NEW, "дача": ([], ["дача_проект"])})
    assert tag_all(cfg, state, model, DAY).added == ["лодка_проект"]


# --- monthly review -----------------------------------------------------------------------
LATER = dt.date(2026, 12, 1)


def test_first_run_starts_the_clock_without_a_review(cfg, state):
    c = replace(cfg, tags_file="Теги.md")
    (c.vault / "Теги.md").write_text(BOOK, encoding="utf-8")
    model = Model()
    assert tag_all(c, state, model, DAY).review is None
    assert model.calls == [] and state.get("tag_review") == "2026-11"


def test_review_runs_once_a_month_and_rewrites_files(env):
    cfg, state = env
    note = write(cfg, "Work/n.md", "кц и бюджет\n")
    model = Model({"кц": (["кц", "бюджет"], [])})
    tag_all(cfg, state, model, DAY)

    model.review = {"merge": {"бюджет": "контакт_центр"}, "remove": ["RAG"], "add": ["новая_тема"]}
    stats = tag_all(cfg, state, model, LATER)
    assert stats.review.startswith("объединено 1, убрано 1, добавлено 1")
    book = Book(cfg.vault / "Теги.md")
    assert set(book.tags) == {"work", "pers", "контакт_центр", "новая_тема"}
    assert book.resolve("бюджет") == "контакт_центр"
    assert get_tags(note.read_text()) == ["work", "контакт_центр"]
    assert state.get("tag_review") == "2026-12"

    calls = len(model.calls)
    assert tag_all(cfg, state, model, LATER).review is None and len(model.calls) == calls


def test_review_cannot_touch_domains_or_break_the_limit(env):
    cfg, state = env
    fill_book(cfg, MAX_TAGS - 2)
    model = Model()
    model.review = {"remove": ["work", "нет_такого"], "merge": {"pers": "тема0а"}, "add": ["лишняя_тема"]}
    tag_all(cfg, state, model, LATER)
    book = Book(cfg.vault / "Теги.md")
    assert "work" in book.tags and "pers" in book.tags
    assert "лишняя_тема" not in book.tags and len(book.tags) == MAX_TAGS


def test_book_over_the_limit_is_trimmed_by_usage(env):
    cfg, state = env
    fill_book(cfg, MAX_TAGS + 3)
    note = write(cfg, "Work/n.md", "кц\n")
    model = Model({"кц": (["тема60а" if False else f"тема{MAX_TAGS}а"], [])})
    tag_all(cfg, state, model, DAY)
    tag_all(cfg, state, model, LATER)
    book = Book(cfg.vault / "Теги.md")
    assert len(book.tags) == MAX_TAGS and f"тема{MAX_TAGS}а" in book.tags
    assert get_tags(note.read_text())


def test_failed_review_changes_nothing_and_is_retried_tomorrow(env):
    cfg, state = env
    model = Model()
    model.fail = tags.TagError("сбой")
    stats = tag_all(cfg, state, model, LATER)
    assert "пересмотр" in stats.error and state.get("tag_review") == "2026-11"
    model.fail = None
    assert tag_all(cfg, state, model, LATER).review


# --- sync ---------------------------------------------------------------------------------
def test_crash_in_tagging_does_not_fail_the_sync(env, monkeypatch):
    cfg, state = env

    def boom(*a, **kw):
        raise ValueError("bad")

    monkeypatch.setattr(sync, "tag_all", boom)
    assert "bad" in sync._tags(cfg, state).error


def test_report_mentions_tags_only_when_something_happened(cfg):
    from vault_bridge.compile import CompileStats

    quiet = sync.report(cfg, CompileStats(), tags.TagStats())
    busy = sync.report(cfg, CompileStats(),
                       tags.TagStats(tagged=3, written=2, added=["т"], review="ок", error="сбой"))
    assert "🏷" not in quiet
    assert "разобрано 3, записано 2, новые теги: т" in busy and "пересмотр: ок" in busy and "сбой" in busy


def test_codex_tagging_uses_the_new_runner_and_keeps_existing_writer(env, monkeypatch):
    cfg, state = env
    cfg = replace(cfg, llm_provider="codex", codex_model="wiki", codex_tag_model="tags")
    note = inbox(cfg)

    def complete(config, prompt, *, cwd):
        assert config.codex_model == "tags"
        assert cwd.is_dir() and not cwd.is_relative_to(cfg.vault)
        assert "Встреча" in prompt
        return '{"0":{"tags":["кц"],"new":[]}}'

    monkeypatch.setattr(tags, "run_codex", complete)
    result = tag_all(cfg, state, today=DAY)
    assert result.error is None and result.tagged == 1
    assert get_tags(note.read_text()) == ["work", "контакт_центр"]


def test_codex_partial_tag_response_keeps_batch_pending(env):
    cfg, state = env
    cfg = replace(cfg, llm_provider="codex")
    note = inbox(cfg)
    result = tag_all(cfg, state, lambda *_: "{}", today=DAY)
    assert result.error and result.tagged == 0
    assert not state.tag_cache() and not get_tags(note.read_text())


def test_tagging_preserves_an_edit_during_the_model_call(env):
    cfg, state = env
    cfg = replace(cfg, llm_provider="codex")
    note = inbox(cfg)

    def complete(*_):
        note.write_text(note.read_text() + "Несинхронная правка владельца.\n")
        return '{"0":{"tags":["кц"],"new":[]}}'

    result = tag_all(cfg, state, complete, today=DAY)
    assert result.written == 0
    assert "Несинхронная правка владельца." in note.read_text()
    assert not get_tags(note.read_text())


def test_codex_does_not_read_a_linked_tag_dictionary(env, tmp_path):
    cfg, state = env
    original = cfg.vault / cfg.tags_file
    outside = tmp_path / "outside.md"
    outside.write_text("Недоступный словарь")
    original.unlink()
    original.symlink_to(outside)

    def forbidden(*_):
        raise AssertionError("model should not be invoked")

    result = tag_all(replace(cfg, llm_provider="codex"), state, forbidden, today=DAY)
    assert result.error
    assert outside.read_text() == "Недоступный словарь"


def test_capacity_fallback_uses_tag_model_first_and_new_workspace(cfg, monkeypatch):
    from vault_bridge.codex import CodexCapacityError

    cfg = replace(cfg, codex_model="wiki", codex_tag_model="tags", codex_fallback_model="reserve")
    stages = []

    def attempt(attempt_cfg, prompt, *, cwd):
        assert prompt == PLAIN
        stages.append(cwd)
        if len(stages) == 1:
            assert attempt_cfg.codex_model == "tags"
            raise CodexCapacityError("capacity")
        assert attempt_cfg.codex_model == "reserve"
        assert not stages[0].exists()
        return "{}"

    monkeypatch.setattr(tags, "run_codex", attempt)
    assert tags.ask_codex(cfg, PLAIN) == "{}"
    assert len(set(stages)) == 2
