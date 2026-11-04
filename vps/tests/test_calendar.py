"""The copy of Google Calendar and reminders from the web (bridge/calendar_sync.py)."""
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from bridge import calendar_sync, db, gcal, llm
from config import settings

TZ = ZoneInfo("Europe/Moscow")
TODAY = dt.datetime(2026, 11, 4, 10, 0, tzinfo=TZ)


def google(eid, title, start, end=None, all_day=False, created="2026-11-03T08:00:00Z"):
    key = "date" if all_day else "dateTime"
    return {"id": eid, "summary": title, "start": {key: start}, "end": {key: end or start},
            "created": created, "htmlLink": f"https://calendar.google.com/{eid}"}


class Calendar:
    def __init__(self) -> None:
        self.items: list[dict] = []
        self.upserts: dict[str, dict] = {}
        self.deleted: list[str] = []
        self.refuse: gcal.CalendarError | None = None

    async def list_events(self, lo, hi):
        self.window = (lo, hi)
        return self.items

    async def upsert(self, eid, body):
        if self.refuse:
            raise self.refuse
        self.upserts[eid] = body

    async def delete(self, eid):
        self.deleted.append(eid)


@pytest.fixture
async def env(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()
    monkeypatch.setattr(settings, "tz", "Europe/Moscow")
    monkeypatch.setattr(llm, "now_local", lambda: TODAY)
    cal = Calendar()
    monkeypatch.setattr(gcal, "get_calendar", lambda: cal)
    area = AsyncMock(return_value="personal")
    monkeypatch.setattr(llm, "reminder_area", area)
    bot = AsyncMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=500))
    return SimpleNamespace(cal=cal, area=area, bot=bot)


def test_google_event_becomes_local_times():
    timed = calendar_sync.from_google(google("a", "Созвон", "2026-11-06T08:00:00Z", "2026-11-06T08:30:00Z"))
    assert (timed["start"], timed["ends"], timed["all_day"]) == (
        "2026-11-06T11:00+03:00", "2026-11-06T11:30+03:00", False)
    whole = calendar_sync.from_google(google("b", "", "2026-11-12", "2026-11-13", all_day=True))
    assert (whole["start"], whole["all_day"], whole["title"]) == ("2026-11-12", True, "Без названия")


async def test_sync_copies_the_window_forgets_what_google_dropped_and_asks_areas_once(env):
    env.cal.items = [google("a", "Обед", "2026-11-06T10:00:00Z"), google("b", "ДР", "2026-11-12", "2026-11-13", True)]
    assert await calendar_sync.sync_once() == 2
    assert env.cal.window[0].startswith("2026-09-03T00:00:00+03:00")      # 62 days back
    rows = await db.events_between("2026-11-01", "2026-11-30")
    assert [(r["id"], r["area"]) for r in rows] == [("a", "personal"), ("b", "personal")]
    assert env.area.await_count == 2

    await db.event_save({"id": "old", "title": "Давнее", "start": "2026-01-01", "ends": "2026-01-02",
                         "all_day": True, "area": "work"})
    env.cal.items = env.cal.items[:1]
    env.area.reset_mock()
    await calendar_sync.sync_once()
    assert [r["id"] for r in await db.events_between("2026-01-01", "2026-12-31")] == ["old", "a"]
    env.area.assert_not_awaited()                                          # area kept
    assert await db.kv_get(calendar_sync.KV_SYNCED)


async def test_bot_reminder_takes_its_own_area_and_a_model_failure_keeps_the_copy(env):
    await db.reminder_upsert(-100777, 7, "напомни", False)
    eid = gcal.event_id(-100777, 7)
    await db.reminder_update(-100777, 7, status="done", event_id=eid, area="work")
    env.cal.items = [google(eid, "Созвон", "2026-11-06T08:00:00Z"), google("x", "Чужое", "2026-11-07T08:00:00Z")]
    env.area.side_effect = llm.LlmError("down")
    assert await calendar_sync.sync_once() == 2
    rows = {r["id"]: r for r in await db.events_between("2026-11-01", "2026-11-30")}
    assert rows[eid]["area"] == "work" and rows["x"]["area"] is None
    assert rows[eid]["r_msg"] == 7                                        # linked to the reminder


@pytest.mark.parametrize("form,field", [
    ({"title": " ", "date": "2026-11-06"}, "title"),
    ({"title": "x", "date": "06.11"}, "date"),
    ({"title": "x", "date": "1999-11-06"}, "date"),
    ({"title": "x", "date": "2026-11-06", "time": "25:00"}, "time"),
    ({"title": "x", "date": "2026-11-06", "duration_min": "2"}, "duration"),
    ({"title": "x", "date": "2026-11-06", "duration_min": "много"}, "duration"),
])
def test_bad_reminder_field_is_named(form, field):
    with pytest.raises(ValueError, match=field):
        calendar_sync.checked(form)


async def test_web_reminder_walks_every_chain(env):
    form = {"area": "work", "title": "  Созвон   с Ивановым ", "date": "2026-11-06", "time": "11:00",
            "duration_min": "60"}
    event = await calendar_sync.add_reminder(env.bot, form)
    eid = gcal.event_id(settings.group_id, 500)
    assert event["id"] == eid and event["title"] == "Созвон с Ивановым"
    text = env.bot.send_message.await_args.args[1]
    assert "Пт 6 ноября, 11:00–12:00" in text and "(из веба)" in text
    assert env.bot.send_message.await_args.kwargs["message_thread_id"] == settings.topic_reminders
    body = env.cal.upserts[eid]
    assert body["start"]["dateTime"].startswith("2026-11-06T11:00") and "t.me" in body["description"]
    row = await db.reminder_get(settings.group_id, 500)
    assert (row["status"], row["area"], row["event_id"], row["reply_msg_id"]) == ("done", "work", eid, 500)
    (copy,) = await db.events_between("2026-11-06", "2026-11-06")
    assert (copy["title"], copy["area"], copy["r_msg"]) == ("Созвон с Ивановым", "work", 500)


async def test_web_reminder_refused_by_google_leaves_nothing(env):
    env.cal.refuse = gcal.CalendarError("calendar 403", permanent=True)
    with pytest.raises(gcal.CalendarError):
        await calendar_sync.add_reminder(env.bot, {"area": "personal", "title": "x", "date": "2026-11-06"})
    env.bot.delete_message.assert_awaited()
    assert await db.reminder_get(settings.group_id, 500) is None
    assert await db.events_between("2026-11-06", "2026-11-06") == []


async def test_web_reminder_needs_a_known_list_and_a_calendar(env, monkeypatch):
    with pytest.raises(ValueError, match="area"):
        await calendar_sync.add_reminder(env.bot, {"area": "evil", "title": "x", "date": "2026-11-06"})
    monkeypatch.setattr(settings, "google_calendar_id", "")
    with pytest.raises(ValueError, match="calendar"):
        await calendar_sync.add_reminder(env.bot, {"area": "work", "title": "x", "date": "2026-11-06"})
    env.bot.send_message.assert_not_awaited()


async def test_delete_removes_event_copy_and_the_reminders_messages(env):
    await calendar_sync.add_reminder(env.bot, {"area": "work", "title": "x", "date": "2026-11-06"})
    eid = gcal.event_id(settings.group_id, 500)
    await calendar_sync.delete_event(env.bot, eid)
    assert env.cal.deleted == [eid] and await db.events_between("2026-11-06", "2026-11-06") == []
    assert (await db.reminder_get(settings.group_id, 500))["status"] == "deleted"
    env.bot.delete_message.assert_awaited()

    await db.event_save({"id": "g", "title": "Чужое", "start": "2026-11-07", "ends": "2026-11-08", "all_day": True})
    env.bot.delete_message.reset_mock()
    await calendar_sync.delete_event(env.bot, "g")
    assert env.cal.deleted[-1] == "g" and await db.events_between("2026-11-07", "2026-11-07") == []
    env.bot.delete_message.assert_not_awaited()


async def test_loop_stays_off_without_a_calendar(env, monkeypatch):
    monkeypatch.setattr(settings, "google_calendar_id", "")
    sync = AsyncMock()
    monkeypatch.setattr(calendar_sync, "sync_once", sync)
    await calendar_sync.calendar_loop()
    sync.assert_not_awaited()


async def test_common_reminder_gets_its_list_from_the_model_like_in_telegram(env):
    env.area.return_value = "work"
    event = await calendar_sync.add_reminder(env.bot, {"title": "Созвон с командой", "date": "2026-11-06"})
    env.area.assert_awaited_once_with("Созвон с командой")
    assert event["area"] == "work"
    assert (await db.reminder_get(settings.group_id, 500))["area"] == "work"
    (copy,) = await db.events_between("2026-11-06", "2026-11-06")
    assert copy["area"] == "work"


async def test_model_down_still_makes_the_reminder_and_the_next_read_picks_the_list(env):
    env.area.side_effect = llm.LlmError("down")
    await calendar_sync.add_reminder(env.bot, {"title": "Гимнастика", "date": "2026-11-06", "time": "13:00"})
    eid = gcal.event_id(settings.group_id, 500)
    assert eid in env.cal.upserts and (await db.reminder_get(settings.group_id, 500))["area"] is None
    env.area.side_effect = None
    env.area.return_value = "personal"
    env.cal.items = [google(eid, "Гимнастика", "2026-11-06T10:00:00Z")]
    await calendar_sync.sync_once()
    (copy,) = await db.events_between("2026-11-06", "2026-11-06")
    assert copy["area"] == "personal" and (await db.reminder_get(settings.group_id, 500))["area"] == "personal"

