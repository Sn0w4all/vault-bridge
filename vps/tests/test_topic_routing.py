"""handlers.py wiring of the reminders topic: which path each kind of message takes."""
import asyncio
import datetime as dt
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message, PhotoSize, User, Voice

from bridge import db, handlers, reminders, stt, vault
from config import settings

CHAT = -100777
NOW = dt.datetime(2026, 10, 31, 12, 0, tzinfo=dt.timezone.utc)
TOPIC = int(settings.topic_reminders)


def msg(msg_id=5, thread=TOPIC, edited=False, **kw):
    return Message(
        message_id=msg_id, date=NOW, chat=Chat(id=CHAT, type="supergroup"),
        from_user=User(id=settings.owner_id, is_bot=False, first_name="a"),
        message_thread_id=thread, edit_date=int(NOW.timestamp()) if edited else None, **kw,
    )


def voice_msg(**kw):
    return msg(voice=Voice(file_id="f", file_unique_id="u", duration=3, file_size=10), **kw)


@pytest.fixture
async def env(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()
    monkeypatch.setattr(settings, "files_dir", str(tmp_path))
    monkeypatch.setattr(settings, "stt_url", "http://stt")
    monkeypatch.setattr(stt, "_wake", asyncio.Event())  # module-level: binds to one test's loop
    submit = AsyncMock()
    monkeypatch.setattr(reminders, "submit", submit)

    async def fake_download(bot, files):
        for f in files:
            (tmp_path / f["name"]).write_bytes(b"x")
            f["status"] = "ok"

    monkeypatch.setattr(handlers, "download_pending", fake_download)
    return tmp_path, submit


async def drain():
    while handlers._TASKS:
        await asyncio.gather(*handlers._TASKS, return_exceptions=True)
        await asyncio.sleep(0)


async def test_text_becomes_a_reminder_and_never_reaches_the_inbox(env):
    _, submit = env
    bot = AsyncMock()
    await handlers.on_message(msg(text="завтра в 15 созвон"), bot)
    await drain()
    submit.assert_awaited_once_with(bot, CHAT, 5, "завтра в 15 созвон", voice=False, reply_to=None)
    assert await db.pending() == []


async def test_photo_caption_counts_as_text(env):
    _, submit = env
    photo = [PhotoSize(file_id="p", file_unique_id="u", width=1, height=1)]
    await handlers.on_message(msg(photo=photo, caption="завтра сдать"), AsyncMock())
    await drain()
    assert submit.await_args.args[3] == "завтра сдать"


@pytest.mark.parametrize("text", ["/status", "   "])
async def test_commands_and_blank_text_are_ignored(env, text):
    _, submit = env
    await handlers.on_message(msg(text=text), AsyncMock())
    await drain()
    submit.assert_not_awaited()


async def test_reply_to_the_bot_passes_the_target(env):
    _, submit = env
    await handlers.on_message(msg(text="в 15", reply_to_message=msg(msg_id=900, text="?")), AsyncMock())
    await drain()
    assert submit.await_args.kwargs["reply_to"] == 900


async def test_forum_topic_start_is_not_a_reply(env):
    _, submit = env
    root = msg(msg_id=TOPIC, text="topic")
    await handlers.on_message(msg(text="в 15", reply_to_message=root), AsyncMock())
    await drain()
    assert submit.await_args.kwargs["reply_to"] is None


async def test_edit_goes_to_the_same_reminder_without_a_new_receipt(env):
    _, submit = env
    bot = AsyncMock()
    await handlers.on_edited(msg(text="новый текст", edited=True), bot)
    await drain()
    submit.assert_awaited_once()
    bot.set_message_reaction.assert_not_awaited()


async def test_voice_is_transcribed_submitted_and_the_file_removed(env, monkeypatch):
    tmp, submit = env
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value=" завтра в 12 шиномонтаж "))
    bot = AsyncMock()
    await handlers.on_message(voice_msg(), bot)
    await drain()
    assert submit.await_args.args[3] == "завтра в 12 шиномонтаж"
    assert submit.await_args.kwargs["voice"] is True
    assert list(tmp.glob("5_voice_*")) == []
    bot.set_message_reaction.assert_awaited_once()


async def test_stt_failure_says_so_and_still_cleans_up(env, monkeypatch):
    tmp, submit = env
    monkeypatch.setattr(stt, "transcribe", AsyncMock(side_effect=stt.SttError("down")))
    bot = AsyncMock()
    await handlers.on_message(voice_msg(), bot)
    await drain()
    submit.assert_not_awaited()
    assert "не удалось расшифровать" in bot.send_message.await_args.args[1]
    assert list(tmp.glob("5_voice_*")) == []


async def test_silence_is_reported(env, monkeypatch):
    _, submit = env
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="  "))
    bot = AsyncMock()
    await handlers.on_message(voice_msg(), bot)
    await drain()
    submit.assert_not_awaited()
    assert "речь не распознана" in bot.send_message.await_args.args[1]


async def test_without_calendar_setup_voice_still_gets_its_text(env, monkeypatch):
    _, submit = env
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="текст"))
    bot = AsyncMock()
    await handlers.on_message(voice_msg(), bot)
    await drain()
    submit.assert_not_awaited()
    assert "текст" in bot.send_message.await_args.args[1]


async def test_del_in_the_reminders_topic_goes_to_reminders(env, monkeypatch):
    remove = AsyncMock()
    monkeypatch.setattr(reminders, "remove", remove)
    await handlers.cmd_del(msg(text="/del"), AsyncMock())
    remove.assert_awaited_once()


async def test_message_in_a_vault_topic_is_stored_not_a_reminder(env):
    _, submit = env
    await handlers.on_message(msg(thread=settings.topics["work"], text="заметка"), AsyncMock())
    await drain()
    submit.assert_not_awaited()
    assert [r["md"] for r in await db.pending()] == ["заметка"]


async def test_edit_in_a_vault_topic_updates_the_stored_message(env):
    work = settings.topics["work"]
    await handlers.on_message(msg(thread=work, text="было"), AsyncMock())
    await handlers.on_edited(msg(thread=work, text="стало", edited=True), AsyncMock())
    (row,) = await db.pending()
    assert row["md"] == "стало" and row["version"] == 2
    assert row["edited_at"] == "2026-10-31T12:00:00+00:00"


async def test_failed_background_task_does_not_kill_the_bot(env):
    _, submit = env
    submit.side_effect = RuntimeError("boom")
    await handlers.on_message(msg(text="x"), AsyncMock())
    await drain()
    assert handlers._TASKS == set()


async def _ticks(fn, calls, monkeypatch, attr):
    monkeypatch.setattr(settings, attr, 0.001)
    task = asyncio.create_task(fn(AsyncMock()))
    while calls.await_count < 3:
        await asyncio.sleep(0.001)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_vault_loop_survives_errors(env, monkeypatch):
    calls = AsyncMock(side_effect=RuntimeError("disk"))
    monkeypatch.setattr(settings, "vault_dir", "/vault")
    monkeypatch.setattr(vault, "write_pending", calls)
    await asyncio.wait_for(_ticks(vault.vault_loop, calls, monkeypatch, "vault_scan_interval_sec"), 3)


async def test_stt_loop_survives_errors(env, monkeypatch):
    calls = AsyncMock(side_effect=RuntimeError("db"))
    monkeypatch.setattr(db, "with_untranscribed", calls)
    await asyncio.wait_for(_ticks(stt.stt_loop, calls, monkeypatch, "stt_scan_interval_sec"), 3)


async def test_stt_wake_runs_a_scan_at_once(env, monkeypatch):
    calls = AsyncMock(return_value=[])
    monkeypatch.setattr(db, "with_untranscribed", calls)
    monkeypatch.setattr(settings, "stt_scan_interval_sec", 3600)
    task = asyncio.create_task(stt.stt_loop(AsyncMock()))
    while calls.await_count < 1:
        await asyncio.sleep(0.001)
    stt.wake()
    await asyncio.wait_for(_until(lambda: calls.await_count >= 2), 2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _until(cond):
    while not cond():
        await asyncio.sleep(0.001)
