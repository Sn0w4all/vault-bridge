import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bridge import db, gcal, llm, reminders
from bridge.reminders import Clarify, build_event, format_when, parse_result
from config import settings

TZ = ZoneInfo("Europe/Moscow")
NOW = dt.datetime(2026, 10, 31, 12, 5, tzinfo=TZ)  # a Saturday
CHAT = -100777


def raw(date="2026-11-06", time="09:40", title="Шиномонтаж", duration=None, assume=None, ask=None):
    return {"title": title, "date": date, "time": time, "duration_min": duration,
            "assumption": assume, "clarification": ask}


# --- parse_result -------------------------------------------------------------------------
def test_parse_timed_and_defaults():
    p = parse_result(raw(), NOW)
    assert p.start == dt.datetime(2026, 11, 6, 9, 40, tzinfo=TZ)
    assert p.duration_min == settings.default_duration_min and not p.all_day
    assert p.title == "Шиномонтаж" and p.assumption is None


def test_parse_all_day_duration_and_assumption():
    p = parse_result(raw(time=None, date="2026-11-15"), NOW)
    assert p.all_day and p.start is None
    assert parse_result(raw(duration=90), NOW).duration_min == 90
    assert parse_result(raw(duration=1), NOW).duration_min == 5
    assert parse_result(raw(duration=99999), NOW).duration_min == 1440
    assert parse_result(raw(duration="oops"), NOW).duration_min == settings.default_duration_min
    assert len(parse_result(raw(assume="x" * 200), NOW).assumption) == 90


@pytest.mark.parametrize("bad", [
    raw(ask="Когда?"),
    raw(date=None, time=None),
    raw(date="06.11.2026"),
    raw(time="25:99"),
    raw(date="2026-10-30", time="17:00"),   # yesterday
    raw(date="2026-10-31", time="11:00"),   # earlier today
    raw(date="2026-10-30", time=None),      # all-day in the past
    raw(date="2031-01-01"),                 # too far ahead
    raw(title="  "),
    raw(title="Напоминание"),
])
def test_parse_asks_instead_of_guessing(bad):
    with pytest.raises(Clarify):
        parse_result(bad, NOW)


def test_clarification_text_is_passed_through():
    with pytest.raises(Clarify) as e:
        parse_result(raw(ask="Когда напомнить?"), NOW)
    assert e.value.question == "Когда напомнить?"


def test_parse_accepts_a_minute_of_slack():
    just_passed = NOW - dt.timedelta(seconds=30)
    assert parse_result(raw(date="2026-10-31", time=f"{just_passed:%H:%M}"), NOW)


# --- event body / formatting --------------------------------------------------------------
def test_build_event_timed_and_all_day():
    ev = build_event(parse_result(raw(duration=90), NOW), "text", "https://t.me/c/1/2")
    assert ev["start"] == {"dateTime": "2026-11-06T09:40:00+03:00", "timeZone": "Europe/Moscow"}
    assert ev["end"]["dateTime"] == "2026-11-06T11:10:00+03:00"
    assert ev["reminders"] == {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]}
    assert "https://t.me/c/1/2" in ev["description"] and ev["summary"] == "Шиномонтаж"

    day = build_event(parse_result(raw(time=None, date="2026-11-15"), NOW), "t", "l")
    assert day["start"] == {"date": "2026-11-15"} and day["end"] == {"date": "2026-11-16"}
    assert day["reminders"]["overrides"][0]["minutes"] == reminders.ALL_DAY_POPUP_MIN


def test_format_when():
    assert format_when(parse_result(raw(), NOW), NOW) == "Пт 6 ноября, 09:40–10:10"
    assert format_when(parse_result(raw(time=None, date="2026-11-15"), NOW), NOW) == "Вс 15 ноября, на весь день"
    assert format_when(parse_result(raw(date="2027-01-04"), NOW), NOW) == "Пн 4 января 2027, 09:40–10:10"


def test_event_id_is_valid_and_stable():
    a = gcal.event_id(CHAT, 5)
    assert a == gcal.event_id(CHAT, 5) and a != gcal.event_id(CHAT, 6)
    assert len(a) == 32 and set(a) <= set("0123456789abcdefghijklmnopqrstuv")


# --- flow with fakes ----------------------------------------------------------------------
class FakeCal:
    def __init__(self):
        self.upserts, self.deleted, self.fail = [], [], None

    async def upsert(self, eid, body):
        if self.fail:
            raise self.fail
        self.upserts.append((eid, body))

    async def delete(self, eid):
        if self.fail:
            raise self.fail
        self.deleted.append(eid)


@pytest.fixture
async def env(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()
    cal = FakeCal()
    monkeypatch.setattr(gcal, "get_calendar", lambda: cal)
    monkeypatch.setattr(llm, "now_local", lambda: NOW)
    parse = AsyncMock(return_value=raw())
    monkeypatch.setattr(llm, "parse_reminder", parse)
    bot = AsyncMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900))
    return SimpleNamespace(cal=cal, parse=parse, bot=bot)


def reactions(bot):
    return [c.kwargs["reaction"][0].emoji for c in bot.set_message_reaction.await_args_list]


async def test_new_reminder_creates_event_and_replies(env):
    await reminders.submit(env.bot, CHAT, 5, "напомни шестого ноября шиномонтаж", voice=False)

    (eid, body), = env.cal.upserts
    assert eid == gcal.event_id(CHAT, 5) and body["summary"] == "Шиномонтаж"
    env.bot.send_message.assert_awaited_once()
    args, kwargs = env.bot.send_message.await_args
    assert args[1] == "📅 Пт 6 ноября, 09:40–10:10\nШиномонтаж"
    assert kwargs["message_thread_id"] == settings.topic_reminders
    assert kwargs["reply_parameters"].message_id == 5
    row = await db.reminder_get(CHAT, 5)
    assert row["status"] == "done" and row["event_id"] == eid and row["reply_msg_id"] == 900
    assert reactions(env.bot) == ["👌"]


async def test_voice_reply_carries_the_transcript_and_assumption(env):
    env.parse.return_value = raw(assume="принял 09:40")
    await reminders.submit(env.bot, CHAT, 5, "напомни шиномонтаж", voice=True)
    text = env.bot.send_message.await_args.args[1]
    assert text.startswith("🎙 напомни шиномонтаж\n\n📅 ") and text.endswith("(принял 09:40)")


async def test_edit_updates_same_event_and_edits_the_reply(env):
    await reminders.submit(env.bot, CHAT, 5, "v1", voice=False)
    env.parse.return_value = raw(date="2026-11-07", title="Шиномонтаж 2")
    await reminders.submit(env.bot, CHAT, 5, "v2", voice=False)

    assert [e for e, _ in env.cal.upserts] == [gcal.event_id(CHAT, 5)] * 2
    env.bot.send_message.assert_awaited_once()          # no second reply
    env.bot.edit_message_text.assert_awaited_once()
    assert env.bot.edit_message_text.await_args.kwargs["message_id"] == 900
    assert "Сб 7 ноября" in env.bot.edit_message_text.await_args.args[0]


async def test_unclear_date_is_asked_and_the_answer_is_merged(env):
    env.parse.return_value = raw(date=None, time=None, title="Позвонить маме",
                                 ask="Когда напомнить позвонить маме?")
    await reminders.submit(env.bot, CHAT, 5, "позвонить маме", voice=False)
    assert env.cal.upserts == []
    assert env.bot.send_message.await_args.args[1] == "🤔 Когда напомнить позвонить маме?"
    assert (await db.reminder_get(CHAT, 5))["status"] == "needs_info"

    env.parse.return_value = raw(date="2026-11-01", time="15:00", title="Позвонить маме")
    await reminders.submit(env.bot, CHAT, 6, "завтра в 15", voice=False, reply_to=900)

    assert env.parse.await_args.args[0] == "позвонить маме. завтра в 15"
    assert await db.reminder_get(CHAT, 6) is None        # merged into the original
    assert (await db.reminder_get(CHAT, 5))["status"] == "done"
    assert [e for e, _ in env.cal.upserts] == [gcal.event_id(CHAT, 5)]
    assert reactions(env.bot) == ["🤔", "👌"]


async def test_transient_failure_is_retried_later(env, monkeypatch):
    env.cal.fail = gcal.CalendarError("calendar 503", permanent=False)
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    row = await db.reminder_get(CHAT, 5)
    assert row["status"] == "retry" and row["attempts"] == 1
    env.bot.send_message.assert_not_awaited()            # quiet while it may still succeed
    assert reactions(env.bot) == ["👀"]

    env.cal.fail = None
    monkeypatch.setattr(reminders, "_retry_wait", lambda row: 0.0)
    assert await reminders.retry_once(env.bot) == 1
    assert (await db.reminder_get(CHAT, 5))["status"] == "done"
    assert len(env.cal.upserts) == 1
    assert await reminders.retry_once(env.bot) == 0


async def test_retry_waits_for_its_backoff(env):
    env.cal.fail = gcal.CalendarError("calendar 503")
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    assert await reminders.retry_once(env.bot) == 0      # updated just now


async def test_llm_outage_is_retried_and_bad_key_is_final(env):
    env.parse.side_effect = llm.LlmError("anthropic unreachable")
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    assert (await db.reminder_get(CHAT, 5))["status"] == "retry"

    env.parse.side_effect = llm.LlmError("anthropic 401: invalid x-api-key", permanent=True)
    await reminders.submit(env.bot, CHAT, 6, "y", voice=False)
    assert (await db.reminder_get(CHAT, 6))["status"] == "failed"
    assert "⚠️ Не удалось" in env.bot.send_message.await_args.args[1]


async def test_permanent_calendar_error_fails_at_once(env):
    env.cal.fail = gcal.CalendarError("calendar 403: no access", permanent=True)
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    assert (await db.reminder_get(CHAT, 5))["status"] == "failed"
    assert "403" in env.bot.send_message.await_args.args[1]
    assert await db.reminders_unfinished() == []
    assert reactions(env.bot) == ["🤷"]


async def test_gives_up_after_max_attempts(env, monkeypatch):
    env.cal.fail = gcal.CalendarError("calendar 503")
    monkeypatch.setattr(reminders, "_retry_wait", lambda row: 0.0)
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    for _ in range(reminders.MAX_ATTEMPTS):
        await reminders.retry_once(env.bot)
    row = await db.reminder_get(CHAT, 5)
    assert row["status"] == "failed" and row["attempts"] == reminders.MAX_ATTEMPTS


def command(reply_to, thread=settings.topic_reminders):
    c = MagicMock()
    c.chat.id, c.message_id, c.message_thread_id = CHAT, 77, thread
    c.reply_to_message = SimpleNamespace(message_id=reply_to) if reply_to else None
    c.reply = AsyncMock()
    return c


@pytest.mark.parametrize("target", [5, 900])  # the reminder itself or our answer
async def test_del_removes_event_and_messages(env, target):
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    await reminders.remove(env.bot, command(target))

    assert env.cal.deleted == [gcal.event_id(CHAT, 5)]
    assert (await db.reminder_get(CHAT, 5))["status"] == "deleted"
    deleted = sorted(c.kwargs["message_id"] for c in env.bot.delete_message.await_args_list)
    assert deleted == [5, 77, 900]


async def test_del_keeps_everything_if_the_calendar_refuses(env):
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    env.cal.fail = gcal.CalendarError("calendar 500")
    cmd = command(5)
    await reminders.remove(env.bot, cmd)
    assert (await db.reminder_get(CHAT, 5))["status"] == "done"
    env.bot.delete_message.assert_not_awaited()
    assert "Не удалось удалить" in cmd.reply.await_args.args[0]


async def test_del_without_a_reply_or_unknown_target_only_explains(env):
    c1, c2 = command(None), command(12345)
    await reminders.remove(env.bot, c1)
    await reminders.remove(env.bot, c2)
    c1.reply.assert_awaited_once()
    c2.reply.assert_awaited_once()
    env.bot.delete_message.assert_not_awaited()


# --- REST clients against a local fake server -----------------------------------------------
async def token():
    return "tok"


async def test_calendar_upsert_creates_when_missing_and_uses_auth():
    seen = []

    async def put(request):
        seen.append(("PUT", request.match_info["cal"], request.headers["Authorization"]))
        return web.json_response({"error": {"message": "Not Found"}}, status=404)

    async def post(request):
        body = await request.json()
        seen.append(("POST", body["id"], body["status"]))
        return web.json_response({"id": body["id"]})

    app = web.Application()
    app.add_routes([web.put("/calendars/{cal}/events/{eid}", put),
                    web.post("/calendars/{cal}/events", post)])
    async with TestServer(app) as server:
        cal = gcal.GoogleCalendar("a@b.calendar", token, base_url=f"http://{server.host}:{server.port}/calendars")
        await cal.upsert("abc123", {"summary": "x"})
    assert seen == [("PUT", "a@b.calendar", "Bearer tok"), ("POST", "abc123", "confirmed")]


async def test_calendar_upsert_recovers_from_a_concurrent_create():
    calls = []

    async def put(request):
        calls.append("PUT")
        return web.json_response({}, status=404 if len(calls) == 1 else 200)

    async def post(request):
        calls.append("POST")
        return web.json_response({"error": {"message": "exists"}}, status=409)

    app = web.Application()
    app.add_routes([web.put("/calendars/{cal}/events/{eid}", put),
                    web.post("/calendars/{cal}/events", post)])
    async with TestServer(app) as server:
        cal = gcal.GoogleCalendar("c", token, base_url=f"http://{server.host}:{server.port}/calendars")
        await cal.upsert("abc123", {})
    assert calls == ["PUT", "POST", "PUT"]


@pytest.mark.parametrize("status,reason,permanent", [
    (500, "", False), (503, "", False), (429, "", False),
    (403, "rateLimitExceeded", False), (403, "forbidden", True), (401, "", True), (400, "", True),
])
async def test_calendar_error_classification(status, reason, permanent):
    async def put(request):
        return web.json_response({"error": {"message": "boom", "errors": [{"reason": reason}]}}, status=status)

    app = web.Application()
    app.add_routes([web.put("/calendars/{cal}/events/{eid}", put)])
    async with TestServer(app) as server:
        cal = gcal.GoogleCalendar("c", token, base_url=f"http://{server.host}:{server.port}/calendars")
        with pytest.raises(gcal.CalendarError) as e:
            await cal.upsert("abc123", {})
    assert e.value.permanent is permanent


async def test_calendar_delete_treats_gone_as_done_and_check_probes():
    async def delete(request):
        return web.Response(status=410)

    async def lst(request):
        return web.json_response({"items": []})

    app = web.Application()
    app.add_routes([web.delete("/calendars/{cal}/events/{eid}", delete),
                    web.get("/calendars/{cal}/events", lst)])
    async with TestServer(app) as server:
        cal = gcal.GoogleCalendar("c", token, base_url=f"http://{server.host}:{server.port}/calendars")
        await cal.delete("abc123")
        await cal.check()


async def test_calendar_network_failure_is_transient():
    cal = gcal.GoogleCalendar("c", token, base_url="http://127.0.0.1:9/calendars")
    with pytest.raises(gcal.CalendarError) as e:
        await cal.check()
    assert e.value.permanent is False


async def test_llm_request_shape_and_error_mapping(monkeypatch):
    sent = {}

    async def messages(request):
        sent["headers"], sent["body"] = request.headers, await request.json()
        mode = sent["body"]["messages"][0]["content"]
        if "ключ" in mode:
            return web.json_response({"error": {"message": "invalid x-api-key"}}, status=401)
        if "сбой" in mode:
            return web.json_response({"error": {"message": "overloaded"}}, status=529)
        if "пусто" in mode:
            return web.json_response({"content": [{"type": "text", "text": "hi"}]})
        return web.json_response({"content": [{"type": "tool_use", "name": "save_reminder", "input": raw()}]})

    app = web.Application()
    app.add_routes([web.post("/v1/messages", messages)])
    async with TestServer(app) as server:
        monkeypatch.setattr(llm, "API_URL", f"http://{server.host}:{server.port}/v1/messages")
        assert (await llm.parse_reminder("напомни", NOW))["title"] == "Шиномонтаж"
        assert sent["headers"]["x-api-key"] == settings.anthropic_api_key
        assert sent["body"]["model"] == settings.llm_model
        assert sent["body"]["tool_choice"] == {"type": "tool", "name": "save_reminder"}
        assert "Сейчас: 2026-10-31, суббота, 12:05" in sent["body"]["messages"][0]["content"]

        with pytest.raises(llm.LlmError) as bad_key:
            await llm.parse_reminder("ключ", NOW)
        with pytest.raises(llm.LlmError) as outage:
            await llm.parse_reminder("сбой", NOW)
        with pytest.raises(llm.LlmError):
            await llm.parse_reminder("пусто", NOW)
    assert bad_key.value.permanent is True and outage.value.permanent is False


async def test_llm_cut_off_answer_is_an_error_not_a_missing_date(monkeypatch):
    async def messages(request):
        partial = {"type": "tool_use", "name": "save_reminder", "input": {"title": "Шино"}}
        return web.json_response({"stop_reason": "max_tokens", "content": [partial]})

    app = web.Application()
    app.add_routes([web.post("/v1/messages", messages)])
    async with TestServer(app) as server:
        monkeypatch.setattr(llm, "API_URL", f"http://{server.host}:{server.port}/v1/messages")
        with pytest.raises(llm.LlmError) as e:
            await llm.parse_reminder("x", NOW)
    assert e.value.permanent is False


# --- recovery and edge paths --------------------------------------------------------------
async def test_row_left_by_a_crash_is_picked_up(env, monkeypatch):
    await db.reminder_upsert(CHAT, 5, "x", False)         # crashed before process()
    assert await reminders.retry_once(env.bot) == 0       # may still be running
    monkeypatch.setattr(reminders, "_retry_wait", lambda row: 0.0)
    assert await reminders.retry_once(env.bot) == 1
    assert (await db.reminder_get(CHAT, 5))["status"] == "done"


def test_retry_backoff_grows_and_is_capped():
    wait = lambda n: reminders._retry_wait({"status": "retry", "attempts": n})
    assert wait(1) < wait(2) < wait(3)
    assert wait(50) == 900
    assert reminders._retry_wait({"status": "new", "attempts": 0}) == 30


async def test_edit_to_an_unclear_date_keeps_the_event_and_del_still_removes_it(env):
    await reminders.submit(env.bot, CHAT, 5, "v1", voice=False)
    eid = gcal.event_id(CHAT, 5)

    env.parse.return_value = raw(date=None, time=None, ask="Когда?")
    await reminders.submit(env.bot, CHAT, 5, "что-то неясное", voice=False)
    row = await db.reminder_get(CHAT, 5)
    assert row["status"] == "needs_info" and row["event_id"] == eid
    assert len(env.cal.upserts) == 1

    await reminders.remove(env.bot, command(5))
    assert env.cal.deleted == [eid]


async def test_reply_to_a_finished_reminder_is_a_new_reminder(env):
    await reminders.submit(env.bot, CHAT, 5, "первое", voice=False)
    env.bot.send_message.return_value = SimpleNamespace(message_id=901)
    await reminders.submit(env.bot, CHAT, 6, "второе", voice=False, reply_to=900)
    assert (await db.reminder_get(CHAT, 5))["text"] == "первое"
    assert (await db.reminder_get(CHAT, 6))["status"] == "done"
    assert len({e for e, _ in env.cal.upserts}) == 2


async def test_failed_reminder_can_be_fixed_by_editing(env):
    env.cal.fail = gcal.CalendarError("calendar 403", permanent=True)
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    env.cal.fail = None
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    row = await db.reminder_get(CHAT, 5)
    assert row["status"] == "done" and row["last_error"] is None and row["attempts"] == 0


async def test_long_transcript_stays_within_telegram_limit(env):
    await reminders.submit(env.bot, CHAT, 5, "слово " * 2000, voice=True)
    assert len(env.bot.send_message.await_args.args[1]) <= 4096


async def test_telegram_outage_does_not_undo_the_event(env):
    env.bot.send_message.side_effect = RuntimeError("telegram down")
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    row = await db.reminder_get(CHAT, 5)
    assert row["status"] == "done" and len(env.cal.upserts) == 1 and row["reply_msg_id"] is None


async def test_deleted_reply_is_sent_again_on_edit(env):
    from aiogram.exceptions import TelegramBadRequest
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    env.bot.edit_message_text.side_effect = TelegramBadRequest(MagicMock(), "message to edit not found")
    env.bot.send_message.return_value = SimpleNamespace(message_id=902)
    await reminders.submit(env.bot, CHAT, 5, "y", voice=False)
    assert (await db.reminder_get(CHAT, 5))["reply_msg_id"] == 902


async def test_unchanged_edit_is_not_an_error(env):
    from aiogram.exceptions import TelegramBadRequest
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    env.bot.edit_message_text.side_effect = TelegramBadRequest(MagicMock(), "message is not modified")
    await reminders.submit(env.bot, CHAT, 5, "x", voice=False)
    env.bot.send_message.assert_awaited_once()
