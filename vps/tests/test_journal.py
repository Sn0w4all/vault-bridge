"""The daily journal of tasks and reminders that feeds the wiki (bridge/journal.py)."""
import datetime as dt
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from bridge import db, journal, llm
from config import settings

TZ = ZoneInfo("Europe/Moscow")
CHAT = -100777
MON, TUE, WED = dt.date(2026, 11, 2), dt.date(2026, 11, 3), dt.date(2026, 11, 4)


class Clock:
    def __init__(self) -> None:
        self.at = dt.datetime(2026, 11, 2, 10, 0, tzinfo=TZ)

    def set(self, day: dt.date, hour: int = 10, minute: int = 0) -> None:
        self.at = dt.datetime.combine(day, dt.time(hour, minute), tzinfo=TZ)

    def utc(self) -> str:
        return self.at.astimezone(dt.UTC).isoformat(timespec="seconds")


@pytest.fixture
async def env(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()
    clock = Clock()
    monkeypatch.setattr(db, "now", clock.utc)
    monkeypatch.setattr(llm, "now_local", lambda: clock.at)
    monkeypatch.setattr(settings, "tz", "Europe/Moscow")
    monkeypatch.setattr(settings, "vault_dir", str(tmp_path / "vault"))
    monkeypatch.setattr(settings, "vault_uid", -1)
    area = AsyncMock(return_value="work")
    monkeypatch.setattr(llm, "reminder_area", area)
    clock.area = area
    clock.inbox = tmp_path / "vault" / "TWH/Inbox"
    return clock


async def from_message(msg_id, raw, title, area="work", due=None, person=None):
    task_id = await db.task_upsert(area, CHAT, msg_id, raw, raw, False)
    await db.task_update(task_id, title=title, due=due, person=person, parse_state="done")
    return task_id


async def reminder(msg_id, title, summary="ср 5 ноября, 10:00–10:30", status="done"):
    await db.reminder_upsert(CHAT, msg_id, f"напомни {title}", False)
    await db.reminder_update(CHAT, msg_id, status=status, title=title, summary=summary)


# --- the history in the database --------------------------------------------------------
async def test_history_keeps_only_real_changes_of_tracked_fields(env):
    task_id = await from_message(5, "позвонить руслану", "Позвонить Руслану", due="2026-11-05")
    await db.task_update(task_id, due="2026-11-05", attempts=3, last_error="x")
    await db.task_update(task_id, status="waiting")
    rows = [(e["field"], e["old"], e["new"]) for e in await db.task_events_between("0", "9")]
    assert rows == [("title", "позвонить руслану", "Позвонить Руслану"),
                    ("due", None, "2026-11-05"), ("status", "open", "waiting")]


async def test_an_edited_message_records_the_title_it_replaced(env):
    await from_message(5, "позвонить руслану", "Позвонить Руслану")
    await db.task_upsert("work", CHAT, 5, "позвонить ивану", "позвонить ивану", False)
    last = (await db.task_events_between("0", "9"))[-1]
    assert (last["field"], last["old"], last["new"]) == ("title", "Позвонить Руслану", "позвонить ивану")


async def test_old_database_gets_the_new_column_and_table(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE reminders (chat_id INTEGER, msg_id INTEGER, text TEXT, voice INTEGER,"
                  " status TEXT, event_id TEXT, title TEXT, summary TEXT, reply_msg_id INTEGER,"
                  " attempts INTEGER, last_error TEXT, created_at TEXT, updated_at TEXT,"
                  " PRIMARY KEY (chat_id, msg_id))")
    db.configure(str(path))
    await db.init_db()
    await db.init_db()                                  # a restart changes nothing
    with sqlite3.connect(path) as c:
        assert "area" in {r[1] for r in c.execute("PRAGMA table_info(reminders)")}
        assert c.execute("SELECT count(*) FROM task_events").fetchone() == (0,)


# --- one day's note -----------------------------------------------------------------------
async def test_day_note_has_new_done_dropped_and_changed_tasks(env):
    env.set(MON)
    moved = await from_message(5, "позвонить руслану про бюджет", "Позвонить Руслану",
                               due="2026-11-05", person="Руслан")
    done = await db.task_create("work", CHAT, "Отправить отчёт", "open", "2026-11-03", "Я")
    env.set(TUE)
    await db.task_update(moved, due="2026-11-07", status="waiting")
    await db.task_update(done, status="done", closed_at=db.now())
    quick = await db.task_create("work", CHAT, "Лишняя встреча", "open", None, None)
    await db.task_update(quick, status="dropped", closed_at=db.now())

    mon = (await journal.build_day(MON))["work"]
    assert "source: journal" in mon and "compiled: false" in mon and "day: 2026-11-02" in mon
    assert "# Дела за 2 ноября 2026 · Работа" in mon
    assert "## Новые задачи\n- Позвонить Руслану · срок 07.11.2026 · 👤 Руслан" in mon
    assert "https://t.me/c/777/5" in mon

    tue = (await journal.build_day(TUE))["work"]
    assert "## Сделано\n- Отправить отчёт · срок 03.11.2026\n" in tue      # the owner is not named
    assert "## Снято\n- Лишняя встреча · поставлена в тот же день" in tue
    assert ("## Изменения\n- Позвонить Руслану · срок 07.11.2026 · 👤 Руслан · "
            "срок 05.11.2026 → 07.11.2026; в работе → жду") in tue
    assert "Новые задачи" not in tue and "personal" not in await journal.build_day(TUE)


async def test_change_that_was_undone_the_same_day_is_not_a_change(env):
    env.set(MON)
    task_id = await from_message(5, "отчёт", "Отчёт", due="2026-11-05")
    env.set(TUE)
    await db.task_update(task_id, due="2026-11-06")
    await db.task_update(task_id, due="2026-11-05", title="Отчёт за месяц")
    await db.task_update(task_id, title="Отчёт")
    assert await journal.build_day(TUE) == {}


async def test_title_parsed_after_midnight_is_not_a_rename(env):
    env.set(MON, 23, 59)
    task_id = await db.task_upsert("work", CHAT, 5, "отчёт к пятнице", "отчёт к пятнице", False)
    env.set(TUE, 0, 1)
    await db.task_update(task_id, title="Отчёт", due="2026-11-06")
    tue = (await journal.build_day(TUE))["work"]
    assert "было «" not in tue and "срок без срока → 06.11.2026" in tue


async def test_day_follows_local_time_not_utc(env):
    env.set(TUE, 1, 30)                                  # still Monday in UTC
    await db.task_create("personal", CHAT, "Купить подарок", "open", None, None)
    assert await journal.build_day(MON) == {}
    assert "Купить подарок" in (await journal.build_day(TUE))["personal"]


async def test_reminders_go_to_their_list_and_the_model_is_asked_once(env):
    env.set(MON)
    await reminder(10, "Созвон с Ивановым")
    await reminder(11, "Шиномонтаж")
    await reminder(12, "Непонятно когда", status="needs_info")
    env.area.side_effect = lambda text: "work" if "Иванов" in text else "personal"

    notes = await journal.build_day(MON)
    assert ("## Напоминания в календаре\n- Созвон с Ивановым · ср 5 ноября, 10:00–10:30 · "
            "[сообщение](https://t.me/c/777/10)") in notes["work"]
    assert "Шиномонтаж" in notes["personal"] and "Шиномонтаж" not in notes["work"]
    assert "Непонятно" not in notes["work"] + notes["personal"]
    assert (await db.reminder_get(CHAT, 10))["area"] == "work"

    env.area.reset_mock()
    await journal.build_day(MON)
    env.area.assert_not_awaited()


# --- writing the notes ----------------------------------------------------------------------
async def test_first_run_catches_up_from_the_oldest_record_then_waits_for_the_day_to_end(env):
    env.set(MON)
    await db.task_create("work", CHAT, "Старое", "open", None, None)
    await reminder(10, "Зубной")
    env.area.return_value = "personal"
    env.set(WED, 0, 5)
    task_id = await db.task_create("work", CHAT, "Сегодняшнее", "open", None, None)

    assert await journal.write_due() == 2
    work, pers = env.inbox / "Work/2026-11-02_дела.md", env.inbox / "Pers/2026-11-02_дела.md"
    assert "Старое" in work.read_text() and "Зубной" in pers.read_text()
    assert not (env.inbox / "Work/2026-11-03_дела.md").exists()    # nothing happened on Tuesday
    assert await db.kv_get(journal.KV_DAY) == "2026-11-03"
    assert not list(env.inbox.glob("*/.*"))                       # no temp file left

    await db.task_update(task_id, status="done", closed_at=db.now())
    assert await journal.write_due() == 0                          # today is not over
    env.set(dt.date(2026, 11, 5), 0, 5)
    assert await journal.write_due() == 1
    assert "## Сделано\n- Сегодняшнее · поставлена в тот же день" in (
        env.inbox / "Work/2026-11-04_дела.md").read_text()


async def test_empty_database_writes_nothing(env):
    assert await journal.write_due() == 0
    assert await db.kv_get(journal.KV_DAY) is None


async def test_model_failure_leaves_the_day_for_the_next_run(env):
    env.set(MON)
    await reminder(10, "Созвон")
    env.set(TUE)
    env.area.side_effect = llm.LlmError("anthropic unreachable")
    with pytest.raises(llm.LlmError):
        await journal.write_due()
    assert await db.kv_get(journal.KV_DAY) is None

    env.area.side_effect = None
    assert await journal.write_due() == 1
    assert await db.kv_get(journal.KV_DAY) == "2026-11-02"


async def test_loop_stays_off_without_the_switch(env, monkeypatch):
    monkeypatch.setattr(settings, "task_journal", False)
    write = AsyncMock()
    monkeypatch.setattr(journal, "write_due", write)
    await journal.journal_loop()
    write.assert_not_awaited()


async def test_rebuilt_day_drops_the_note_of_a_list_left_empty(env):
    env.set(MON)
    await reminder(10, "Проверить бота")
    env.set(TUE)
    assert await journal.write_day(MON) == 1
    work = env.inbox / "Work/2026-11-02_дела.md"
    assert "Проверить бота" in work.read_text()

    await db.reminder_update(CHAT, 10, area=None)            # the rule changed: ask again
    env.area.return_value = "personal"
    assert await journal.write_day(MON) == 1
    assert not work.exists() and "Проверить бота" in (env.inbox / "Pers/2026-11-02_дела.md").read_text()


def test_own_projects_are_personal_by_the_rule():
    assert "Свои проекты владельца — personal" in llm.AREA_SYSTEM

