import asyncio
import os
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from aiogram.types import Chat, Message, User

from bridge import db, handlers, llm, publish, tasks, tg, watch
from config import settings

TZ = ZoneInfo("Europe/Moscow")
MONDAY = dt.datetime(2026, 11, 2, 12, 0, tzinfo=TZ)
SATURDAY = dt.datetime(2026, 11, 7, 12, 0, tzinfo=TZ)


@pytest.fixture
async def env(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()
    monkeypatch.setattr(settings, "vault_dir", "/vault")
    monkeypatch.setattr(settings, "publish_notes", True)
    monkeypatch.setattr(llm, "now_local", lambda: MONDAY)
    bot = AsyncMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=1))
    pings = AsyncMock()
    monkeypatch.setattr(watch, "_ping", pings)
    await db.kv_set("calendar_synced_at", dt.datetime.now(dt.timezone.utc).isoformat())
    return SimpleNamespace(bot=bot, pings=pings)


async def all_done(day="2026-11-02"):
    for key in ("publish_day", "digest:work", "digest:personal"):
        await db.kv_set(key, day)


def texts(env):
    return [c.kwargs["text"] for c in env.bot.send_message.await_args_list]


async def stuck_note(minutes=20):
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)
    await db.upsert(chat_id=-1, msg_id=1, group_key="1", block="work", md="x", files=[],
                    created_at=old.isoformat(timespec="seconds"), edited_at=None)


async def test_healthy_server_is_silent_and_pings(env, monkeypatch):
    monkeypatch.setattr(settings, "heartbeat_url", "https://hc/x")
    await all_done()
    assert await watch.check_once(env.bot) == []
    assert texts(env) == [] and env.pings.await_count == 1


async def test_no_url_means_no_ping(env):
    await all_done()
    await watch.check_once(env.bot)
    env.pings.assert_not_awaited()


async def test_stuck_vault_write_is_found_through_the_real_queue(env):
    await all_done()
    await stuck_note(20)
    assert "20 мин" in (await watch.problems(MONDAY))[0]


async def test_fresh_queue_is_fine(env):
    await all_done()
    await stuck_note(5)
    assert await watch.problems(MONDAY) == []


@pytest.mark.parametrize("key,word", [
    ("publish_day", "отправлены"), ("digest:work", "work"), ("digest:personal", "personal"),
])
async def test_missed_daily_job_is_found(env, key, word):
    await all_done()
    await db.kv_set(key, "2026-11-01")
    (problem,) = await watch.problems(MONDAY)
    assert word in problem


async def test_real_publish_run_satisfies_the_check(env, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "vault_dir", str(tmp_path))
    await all_done("2026-11-01")
    await db.kv_set("digest:work", "2026-11-02")
    await db.kv_set("digest:personal", "2026-11-02")
    await publish.publish_daily(env.bot)
    await tasks.digest_once(env.bot)
    assert await watch.problems(MONDAY) == []


async def test_nothing_is_due_before_the_grace_hour(env):
    early = MONDAY.replace(hour=settings.publish_hour)
    assert await watch.problems(early) == []
    just_after = MONDAY.replace(hour=settings.digest_hour)
    assert await watch.problems(just_after) == ["заметки сегодня не отправлены в Telegram"]


async def test_weekend_work_digest_is_not_expected(env):
    for key in ("publish_day", "digest:personal"):
        await db.kv_set(key, "2026-11-07")
    assert await watch.problems(SATURDAY) == []


async def test_switched_off_jobs_are_not_expected(env, monkeypatch):
    monkeypatch.setattr(settings, "publish_notes", False)
    monkeypatch.setattr(settings, "topic_tasks_work", 0)
    monkeypatch.setattr(settings, "topic_tasks_personal", 0)
    monkeypatch.setattr(settings, "vault_dir", "")
    await stuck_note(99)
    assert await watch.problems(MONDAY) == []


async def test_alert_after_two_checks_once_then_recovery_once(env):
    await watch.check_once(env.bot)
    assert texts(env) == []                             # one bad check may pass by itself
    await watch.check_once(env.bot)
    await watch.check_once(env.bot)
    assert len(texts(env)) == 1 and texts(env)[0].startswith("⚠️ Сервер:")

    await all_done()
    await watch.check_once(env.bot)
    await watch.check_once(env.bot)
    assert len(texts(env)) == 2 and "снова в порядке" in texts(env)[1]


async def test_one_bad_check_stays_quiet(env):
    await watch.check_once(env.bot)
    await all_done()
    await watch.check_once(env.bot)
    assert texts(env) == []


async def test_failing_server_sends_no_ping(env, monkeypatch):
    monkeypatch.setattr(settings, "heartbeat_url", "https://hc/x")
    await watch.check_once(env.bot)
    env.pings.assert_not_awaited()


async def test_state_survives_a_restart(env):
    await watch.check_once(env.bot)
    await watch.check_once(env.bot)
    await watch.check_once(env.bot)                     # same database after a restart
    assert len(texts(env)) == 1


async def test_failed_alert_is_tried_again(env):
    await watch.check_once(env.bot)
    env.bot.send_message.side_effect = RuntimeError("telegram down")
    with pytest.raises(RuntimeError):
        await watch.check_once(env.bot)
    env.bot.send_message.side_effect = None
    await watch.check_once(env.bot)
    assert texts(env)[-1].startswith("⚠️ Сервер:")


async def test_loop_survives_errors(env, monkeypatch):
    monkeypatch.setattr(settings, "watch_interval_sec", 0)
    calls = AsyncMock(side_effect=RuntimeError("db"))
    monkeypatch.setattr(watch, "check_once", calls)

    async def stop():
        while calls.await_count < 3:
            await asyncio.sleep(0.001)

    task = asyncio.create_task(watch.watch_loop(env.bot))
    await asyncio.wait_for(stop(), 3)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_ping_failure_does_not_stop_the_check(env, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(settings, "heartbeat_url", "http://127.0.0.1:9/none")
    await watch._ping()


async def test_notify_goes_to_the_tech_topic(env):
    await tg.notify(env.bot, "x" * 5000)
    kwargs = env.bot.send_message.await_args.kwargs
    assert kwargs["message_thread_id"] == settings.topic_tech and len(kwargs["text"]) == 4000


async def test_status_command_shows_the_checks(env):
    replies = []

    async def reply(text, **kw):
        replies.append(text)

    msg = Message(message_id=5, date=MONDAY, chat=Chat(id=settings.group_id, type="supergroup"),
                  from_user=User(id=settings.owner_id, is_bot=False, first_name="a"), text="/status")
    object.__setattr__(msg, "reply", reply)
    await handlers.cmd_status(msg)
    assert "⚠️" in replies[0]
    await all_done()
    await handlers.cmd_status(msg)
    assert "проверки сервера в порядке" in replies[1]


async def test_journal_that_fell_behind_is_found_and_a_written_one_is_fine(env, monkeypatch):
    monkeypatch.setattr(settings, "task_journal", True)
    await all_done()
    assert await watch.problems(MONDAY) == []                  # nothing to write about yet
    await db.task_create("work", -1, "Отчёт", "open", None, None)
    await db.kv_set("journal_day", "2026-10-30")
    assert await watch.problems(MONDAY) == ["журнал дел для вики не записан, последний день: 2026-10-30"]
    await db.kv_set("journal_day", "2026-11-01")
    assert await watch.problems(MONDAY) == []
    assert await watch.problems(MONDAY.replace(hour=0)) == []  # before the grace hour
    monkeypatch.setattr(settings, "task_journal", False)
    await db.kv_set("journal_day", "2026-10-30")
    assert await watch.problems(MONDAY) == []


async def test_calendar_copy_that_stopped_reading_is_found(env, monkeypatch):
    await all_done()
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
    await db.kv_set("calendar_synced_at", old.isoformat())
    assert await watch.problems(MONDAY) == ["календарь Google не читается больше часа"]
    monkeypatch.setattr(settings, "google_calendar_id", "")       # calendar off: nothing to read
    assert await watch.problems(MONDAY) == []



# --- Obsidian Sync on the server: vault-sync/run.mjs rewrites a file on each «Fully synced» ----
def synced(path, minutes_ago):
    path.write_text("2026-11-06T08:00:00Z\n")
    at = dt.datetime.now(dt.timezone.utc).timestamp() - minutes_ago * 60
    os.utime(path, (at, at))


async def test_obsidian_sync_silent_too_long_is_found(env, monkeypatch, tmp_path):
    mark = tmp_path / "ok"
    monkeypatch.setattr(settings, "vault_sync_state", str(mark))
    await all_done()
    assert await watch.problems(MONDAY) == ["Obsidian Sync на сервере ещё ни разу не синхронизировался"]
    synced(mark, 1)
    assert await watch.problems(MONDAY) == []
    synced(mark, watch.MAX_SYNC_SILENCE_MIN)               # the limit itself still passes
    assert await watch.problems(MONDAY) == []
    synced(mark, 45)
    assert await watch.problems(MONDAY) == ["Obsidian Sync на сервере не синхронизирует уже 45 мин"]
    monkeypatch.setattr(settings, "vault_sync_state", "")  # not configured: not checked
    assert await watch.problems(MONDAY) == []
    monkeypatch.setattr(settings, "vault_sync_state", str(mark))
    monkeypatch.setattr(settings, "vault_dir", "")         # no vault on this server: nothing to sync
    assert await watch.problems(MONDAY) == []


async def test_obsidian_sync_outage_is_reported_once_and_its_end_too(env, monkeypatch, tmp_path):
    # Short drops heal by themselves (seen 06.11: 7 minutes); only a long outage is reported.
    mark = tmp_path / "ok"
    monkeypatch.setattr(settings, "vault_sync_state", str(mark))
    await all_done()
    synced(mark, 8)
    await watch.check_once(env.bot)
    await watch.check_once(env.bot)
    assert texts(env) == []

    synced(mark, 30)
    await watch.check_once(env.bot)
    assert texts(env) == []                                # one bad check may pass by itself
    synced(mark, 40)
    await watch.check_once(env.bot)
    await watch.check_once(env.bot)
    assert texts(env) == ["⚠️ Сервер: Obsidian Sync на сервере не синхронизирует уже 40 мин"]

    synced(mark, 0)                                        # `ob` reconnected
    await watch.check_once(env.bot)
    assert texts(env)[1:] == ["✅ Сервер снова в порядке"]
