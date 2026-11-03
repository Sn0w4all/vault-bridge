import datetime as dt

import pytest

from bridge import taskfile
from bridge.taskfile import Line, parse, parse_line, render, resolve, task_line

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 11, 3, 9, 0, tzinfo=UTC)


def row(**kw):
    base = {"id": 3, "status": "open", "title": "Позвонить", "due": None, "person": None,
            "updated_at": T0.isoformat()}
    return base | kw


def test_render_and_parse_agree():
    rows = [row(), row(id=4, status="waiting", due="2026-12-01", person="Миша")]
    text = render("personal", rows)
    assert text.startswith("---\ntype: tasks\narea: personal\n---\n# Задачи · Личное\n")
    assert "## Открытые\n- [ ] Позвонить 🆔 3\n\n## Жду\n- [/] Позвонить 📅 2026-12-01 👤 Миша 🆔 4" in text
    assert [(x.id, x.status, x.due, x.person) for x in parse(text)] == [
        (3, "open", None, None), (4, "waiting", "2026-12-01", "Миша")]


def test_signs_in_a_title_cannot_fake_a_field():
    line = task_line(row(title="Купить 📅 календарь 🆔 9"))
    assert parse_line(line) == Line(3, "open", "Купить календарь 9", None, None)


@pytest.mark.parametrize("raw,status", [
    ("- [x] Позвонить ✅ 2026-11-03 🆔 3", "done"),       # the plugin adds the done date
    ("- [X] Позвонить 🆔 3", "done"),
    ("- [-] Позвонить ❌ 2026-11-03 🆔 3", "dropped"),
    ("- [/] Позвонить 🆔 3", "waiting"),
    ("- [?] Позвонить 🆔 3", "open"),                      # an unknown box is still a task
    ("  * [ ] Позвонить ⏫ ➕ 2026-11-01 🆔 3", "open"),
])
def test_parse_reads_the_plugin_forms(raw, status):
    line = parse_line(raw)
    assert line and (line.id, line.status, line.title) == (3, status, "Позвонить")


def test_parse_keeps_a_bad_date_apart_from_no_date():
    assert parse_line("- [ ] Позвонить 📅 завтра 🆔 3").bad_due
    assert not parse_line("- [ ] Позвонить 🆔 3").bad_due
    assert parse_line("- [ ] Позвонить 📅️ 2026-11-05").due == "2026-11-05"


def test_parse_skips_what_is_not_a_task():
    assert parse("# Задачи\n\nтекст\n- пункт\n---\ntype: tasks") == []


def test_only_the_file_changed():
    base = {"status": "open", "title": "Позвонить", "due": None, "person": None}
    assert resolve({"due": "2026-11-05"}, base, row(), T0) == {"due": "2026-11-05"}


def test_closing_wins_both_ways():
    base = {"status": "open", "title": "Позвонить", "due": None, "person": None}
    early = T0 - dt.timedelta(hours=1)
    assert resolve({"status": "done"}, base, row(status="waiting"), early)["status"] == "done"
    assert resolve({"status": "waiting"}, base, row(status="done"), T0 + dt.timedelta(hours=1)) == {}


def test_otherwise_the_later_change_wins():
    base = {"status": "open", "title": "Позвонить", "due": None, "person": None}
    telegram = row(due="2026-11-04")
    assert resolve({"due": "2026-11-05"}, base, telegram, T0 - dt.timedelta(minutes=1)) == {}
    assert resolve({"due": "2026-11-05"}, base, telegram, T0 + dt.timedelta(minutes=1)) == {
        "due": "2026-11-05"}


def test_reopening_clears_the_closing_time():
    base = {"status": "done", "title": "Позвонить", "due": None, "person": None}
    assert resolve({"status": "open"}, base, row(status="done"), T0) == {
        "status": "open", "closed_at": None}


def test_file_is_named_after_its_list(monkeypatch):
    monkeypatch.setattr(taskfile.settings, "vault_dir", "/vault")
    assert str(taskfile.path_for("work")) == "/vault/TWH/Tasks/Работа.md"
