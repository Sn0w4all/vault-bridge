import datetime as dt
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message, User
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bridge import db, handlers, stt
from config import settings
from stt.server import build_app

CHAT = -100777


@pytest.fixture
async def fresh_db(tmp_path):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()
    stt._fails.clear()


def voice(name="5_voice_x.ogg", **extra):
    return {"name": name, "file_id": "f", "size": 10, "status": "ok", **extra}


async def put(msg_id, files, md="", block="work"):
    await db.upsert(chat_id=CHAT, msg_id=msg_id, group_key=str(msg_id), block=block, md=md,
                    files=files, created_at=db.now(), edited_at=None)


def fake_bot():
    bot = AsyncMock()
    bot.send_message = AsyncMock()
    return bot


def test_needs_transcript_rules():
    assert stt.needs_transcript(voice())
    assert stt.needs_transcript(voice("7_song.mp3"))
    assert stt.needs_transcript(voice("8_circle_a.mp4"))
    assert not stt.needs_transcript(voice(transcript="done"))
    assert not stt.needs_transcript(voice(transcript=""))  # no speech found: final
    assert not stt.needs_transcript(voice(stt_state="too_long"))
    assert not stt.needs_transcript(voice(status="pending"))
    assert not stt.needs_transcript(voice("9_photo_a.jpg"))


async def test_untranscribed_then_transcript_reaches_the_mac_text(fresh_db):
    await put(5, [voice()], md="caption")
    await put(6, [{"name": "6_photo_a.jpg", "file_id": "f", "size": 1, "status": "ok"}])
    assert [r["msg_id"] for r in await db.with_untranscribed()] == [5]

    (row,) = await db.with_untranscribed()
    row["files"][0]["transcript"] = "купить молоко"
    await db.set_files(CHAT, 5, row["files"])

    assert await db.with_untranscribed() == []
    by_id = {r["msg_id"]: r for r in await db.pending()}
    assert by_id[5]["md"] == "caption\n\n🎙 купить молоко"
    assert by_id[5]["version"] == 2  # bumped, so an already-pulled note is rewritten
    assert by_id[6]["md"] == ""


async def test_process_row_stores_text_and_replies_in_the_topic(fresh_db, monkeypatch):
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="привет мир"))
    bot = fake_bot()
    await put(5, [voice()])
    (row,) = await db.with_untranscribed()

    await stt.process_row(bot, row)

    (after,) = await db.pending()
    assert after["files"][0]["transcript"] == "привет мир"
    bot.send_message.assert_awaited_once()
    args, kwargs = bot.send_message.await_args
    assert args == (CHAT, "🎙 привет мир")
    assert kwargs["message_thread_id"] == settings.topics["work"]
    assert kwargs["reply_parameters"].message_id == 5


async def test_reply_can_be_switched_off(fresh_db, monkeypatch):
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="текст"))
    monkeypatch.setattr(settings, "show_transcript", False)
    bot = fake_bot()
    await put(5, [voice()])
    await stt.process_row(bot, (await db.with_untranscribed())[0])
    bot.send_message.assert_not_awaited()
    assert (await db.pending())[0]["files"][0]["transcript"] == "текст"


async def test_too_long_is_final_and_silent(fresh_db, monkeypatch):
    monkeypatch.setattr(stt, "transcribe", AsyncMock(side_effect=stt.TooLong("x")))
    bot = fake_bot()
    await put(5, [voice()])
    await stt.process_row(bot, (await db.with_untranscribed())[0])
    assert (await db.pending())[0]["files"][0]["stt_state"] == "too_long"
    assert await db.with_untranscribed() == []
    bot.send_message.assert_not_awaited()


async def test_failures_are_retried_then_given_up(fresh_db, monkeypatch):
    monkeypatch.setattr(stt, "transcribe", AsyncMock(side_effect=stt.SttError("down")))
    bot = fake_bot()
    await put(5, [voice()])
    for _ in range(stt.MAX_TRIES - 1):
        await stt.process_row(bot, (await db.with_untranscribed())[0])
        assert (await db.pending())[0]["version"] == 1  # no churn while stt is down
    await stt.process_row(bot, (await db.with_untranscribed())[0])
    assert (await db.pending())[0]["files"][0]["stt_state"] == "failed"
    assert await db.with_untranscribed() == []


async def test_transcribe_client_maps_statuses(monkeypatch):
    replies = {"ok.ogg": (200, {"text": " привет "}), "long.ogg": (413, {"error": "too_long"}),
               "mute.ogg": (422, {"error": "no_audio"}), "boom.ogg": (500, {"error": "child_failed"})}

    async def handle(request):
        status, body = replies[(await request.json())["name"]]
        return web.json_response(body, status=status)

    app = web.Application()
    app.add_routes([web.post("/transcribe", handle)])
    async with TestServer(app) as server:
        monkeypatch.setattr(settings, "stt_url", str(server.make_url("")).rstrip("/"))
        assert await stt.transcribe("ok.ogg") == "привет"
        with pytest.raises(stt.TooLong):
            await stt.transcribe("long.ogg")
        with pytest.raises(stt.NoAudio):
            await stt.transcribe("mute.ogg")
        with pytest.raises(stt.SttError):
            await stt.transcribe("boom.ogg")


FAKE_CHILD = """
import json, sys
p = sys.argv[1]
if p.endswith("long.ogg"): sys.exit(3)
if p.endswith("mute.ogg"): sys.exit(4)
if p.endswith("boom.ogg"):
    sys.stderr.write("kaboom"); sys.exit(1)
print(json.dumps({"text": "привет", "duration_s": 1.0}, ensure_ascii=False))
"""


async def test_stt_server_contract(tmp_path):
    files = tmp_path / "files"
    files.mkdir()
    for n in ("ok.ogg", "long.ogg", "mute.ogg", "boom.ogg"):
        (files / n).write_bytes(b"x")
    script = tmp_path / "child.py"
    script.write_text(FAKE_CHILD)

    async with TestClient(TestServer(build_app(files, script=script))) as c:
        async def post(name):
            r = await c.post("/transcribe", json={"name": name})
            return r.status, await r.json()

        assert await post("ok.ogg") == (200, {"text": "привет", "duration_s": 1.0})
        assert (await post("long.ogg"))[0] == 413
        assert (await post("mute.ogg"))[0] == 422
        status, body = await post("boom.ogg")
        assert status == 500 and "kaboom" in body["detail"]
        assert (await post("missing.ogg"))[0] == 404
        assert (await post("../child.py"))[0] == 404  # never leaves FILES_DIR


def msg(thread, user=42, chat=CHAT):
    return Message(message_id=1, date=dt.datetime.now(dt.timezone.utc),
                   chat=Chat(id=chat, type="supergroup"),
                   from_user=User(id=user, is_bot=False, first_name="a"), message_thread_id=thread)


def test_reminders_topic_detection(monkeypatch):
    assert handlers._in_reminders_topic(msg(settings.topic_reminders))
    assert not handlers._in_reminders_topic(msg(settings.topics["work"]))
    assert not handlers._in_reminders_topic(msg(settings.topic_reminders, user=7))
    assert not handlers._in_reminders_topic(msg(settings.topic_reminders, chat=-1))
    monkeypatch.setattr(settings, "topic_reminders", 0)
    assert not handlers._in_reminders_topic(msg(0))  # unset topic must not match "no thread"
