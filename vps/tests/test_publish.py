import asyncio
import datetime as dt
import importlib.util
import os
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiohttp.test_utils import TestClient, TestServer

from bridge import db, frontmatter, handlers, llm, publish
from bridge.api import build_app
from config import settings

TZ = ZoneInfo("Europe/Moscow")
MORNING = dt.datetime(2026, 11, 3, 9, 0, tzinfo=TZ)
OLD = time.time() - 3600


@pytest.fixture
async def env(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()
    root = tmp_path / "vault"
    monkeypatch.setattr(settings, "vault_dir", str(root))
    monkeypatch.setattr(settings, "publish_notes", True)
    monkeypatch.setattr(llm, "now_local", lambda: MORNING)
    bot = AsyncMock()
    ids = iter(range(1000, 2000))
    bot.send_message = AsyncMock(side_effect=lambda **kw: SimpleNamespace(message_id=next(ids)))
    return SimpleNamespace(root=root, bot=bot)


def note(env, rel, text, old=True):
    p = env.root / "TWH" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    if old:
        os.utime(p, (OLD, OLD))
    return p


def sent(env):
    return env.bot.send_message.await_count


def edits(env):
    return env.bot.edit_message_text.await_count


async def test_new_note_goes_to_its_topic_then_an_edit_changes_it_in_place(env):
    p = note(env, "Work/План.md", "первая версия")
    assert (await publish.publish_once(env.bot)).sent == 1
    kwargs = env.bot.send_message.await_args.kwargs
    assert kwargs["message_thread_id"] == settings.topic_work and "План" in kwargs["text"]
    assert (await publish.publish_once(env.bot)).sent == 0

    note(env, "Work/План.md", "вторая версия")
    stats = await publish.publish_once(env.bot)
    assert stats.edited == 1 and sent(env) == 1
    assert "вторая" in env.bot.edit_message_text.await_args.kwargs["text"]
    assert p.exists()


@pytest.mark.parametrize("folder,topic", [("Work", "work"), ("Pers", "personal"), ("Files", "resources")])
async def test_folders_map_to_topics(env, folder, topic):
    note(env, f"{folder}/n.md", "текст")
    await publish.publish_once(env.bot)
    assert env.bot.send_message.await_args.kwargs["message_thread_id"] == settings.topics[topic]


async def test_only_own_notes_go_out(env):
    note(env, "Inbox/Work/z.md", "запись")
    note(env, "Wiki/Work/z.md", "страница")
    note(env, "Теги.md", "словарь")
    note(env, "Work/.hidden/z.md", "скрытое")
    note(env, "Work/Templates/z.md", "шаблон")
    note(env, "Work/из_тг.md", "---\nsource: tg\n---\nтекст")
    assert (await publish.publish_once(env.bot)).sent == 0


async def test_tags_are_not_a_change(env):
    note(env, "Work/a.md", "без заголовка")
    note(env, "Work/b.md", "---\ntitle: т\n---\nс заголовком")
    await publish.publish_once(env.bot)
    note(env, "Work/a.md", "---\ntags: [work]\n---\nбез заголовка")
    note(env, "Work/b.md", "---\ntitle: т\ntags: [work, бюджет]\n---\nс заголовком")
    stats = await publish.publish_once(env.bot)
    assert stats.sent == 0 and stats.edited == 0 and edits(env) == 0


async def test_tags_do_not_reach_telegram(env):
    note(env, "Work/a.md", "---\ntags: [секретный_тег]\n---\nтекст")
    await publish.publish_once(env.bot)
    assert "секретный_тег" not in env.bot.send_message.await_args.kwargs["text"]


async def test_file_still_arriving_waits_for_the_next_run(env):
    note(env, "Work/a.md", "текст", old=False)
    assert (await publish.publish_once(env.bot)).sent == 0
    note(env, "Work/a.md", "текст")
    assert (await publish.publish_once(env.bot)).sent == 1


async def test_message_deleted_in_telegram_is_sent_again(env):
    note(env, "Work/a.md", "v1")
    await publish.publish_once(env.bot)
    env.bot.edit_message_text.side_effect = TelegramBadRequest(EditMessageText(text="x"), "message to edit not found")
    note(env, "Work/a.md", "v2")
    await publish.publish_once(env.bot)
    assert sent(env) == 2


async def test_crash_mid_note_resumes_without_duplicates(env):
    note(env, "Work/a.md", "слово " * 1000)
    ok = env.bot.send_message.side_effect
    calls = {"n": 0}

    def flaky(**kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("network")
        return ok(**kw)

    env.bot.send_message.side_effect = flaky
    with pytest.raises(RuntimeError):
        await publish.publish_once(env.bot)
    row = (await db.published_all())["TWH/Work/a.md"]
    assert row["hash"] is None and len(row["msg_ids"]) == 1

    env.bot.send_message.side_effect = ok
    await publish.publish_once(env.bot)
    row = (await db.published_all())["TWH/Work/a.md"]
    assert row["hash"] and len(row["msg_ids"]) == 2 and edits(env) == 1


async def test_canvas_goes_as_text(env):
    note(env, "Files/карта.canvas", '{"nodes": [{"id": "1", "type": "text", "text": "узел", "x": 0, "y": 0}], "edges": []}')
    await publish.publish_once(env.bot)
    text = env.bot.send_message.await_args.kwargs["text"]
    assert "карта" in text and "узел" in text


async def test_empty_note_is_recorded_not_sent(env):
    note(env, "Work/a.md", "   \n")
    assert (await publish.publish_once(env.bot)).sent == 0
    assert "TWH/Work/a.md" in await db.published_all()


async def test_too_many_changes_stop_and_force_passes(env, monkeypatch):
    monkeypatch.setattr(settings, "max_publish_per_run", 2)
    for i in range(3):
        note(env, f"Work/{i}.md", "текст")
    with pytest.raises(publish.TooManyChanges):
        await publish.publish_once(env.bot)
    assert sent(env) == 0
    assert (await publish.publish_once(env.bot, force=True)).sent == 3


async def test_runs_once_a_day_after_its_hour(env, monkeypatch):
    note(env, "Work/a.md", "текст")
    monkeypatch.setattr(llm, "now_local", lambda: MORNING.replace(hour=6))
    await publish.publish_daily(env.bot)
    assert sent(env) == 0

    monkeypatch.setattr(llm, "now_local", lambda: MORNING)
    await publish.publish_daily(env.bot)
    assert sent(env) == 2          # the note and the report
    assert "1 новых" in env.bot.send_message.await_args.kwargs["text"]
    await publish.publish_daily(env.bot)
    assert sent(env) == 2


async def test_quiet_day_sends_no_report(env):
    await publish.publish_daily(env.bot)
    assert sent(env) == 0 and await db.kv_get("publish_day") == "2026-11-03"


async def test_failed_run_is_retried_and_limit_is_reported_once(env, monkeypatch):
    note(env, "Work/a.md", "текст")
    env.bot.send_message.side_effect = RuntimeError("network")
    with pytest.raises(RuntimeError):
        await publish.publish_daily(env.bot)
    assert await db.kv_get("publish_day") is None

    env.bot.send_message.side_effect = lambda **kw: SimpleNamespace(message_id=1)
    monkeypatch.setattr(settings, "max_publish_per_run", 0)
    await publish.publish_daily(env.bot)
    await publish.publish_daily(env.bot)
    assert sent(env) == 2          # one failed try, one report
    assert "не отправлены" in env.bot.send_message.await_args.kwargs["text"]


async def test_loop_is_off_by_default(env, monkeypatch):
    monkeypatch.setattr(settings, "publish_notes", False)
    note(env, "Work/a.md", "текст")
    await asyncio.wait_for(publish.publish_loop(env.bot), 1)
    assert sent(env) == 0


async def test_moved_state_means_nothing_is_sent_again(env):
    """The switch itself: the Mac's record arrives, the bot sends nothing."""
    text = "---\ntags: [work]\n---\nтекст"
    note(env, "Work/a.md", text)
    state = {"TWH/Work/a.md": {"block": "work", "hash": frontmatter.content_hash(text), "msg_ids": [77]}}
    headers = {"Authorization": f"Bearer {settings.api_token}"}
    async with TestClient(TestServer(build_app(env.bot))) as client:
        resp = await client.post("/published", json={"notes": state}, headers=headers)
        assert (await resp.json())["saved"] == 1
        back = await (await client.get("/published", headers=headers)).json()
    assert back["notes"] == state
    assert (await publish.publish_once(env.bot)).sent == 0
    assert edits(env) == 0


def message(text, user=None, thread=None):
    from aiogram.types import Chat, Message, User
    return Message(message_id=5, date=MORNING, chat=Chat(id=settings.group_id, type="supergroup"),
                   from_user=User(id=user or settings.owner_id, is_bot=False, first_name="a"),
                   message_thread_id=thread or settings.topic_tech, text=text)


async def test_publish_command_reports_and_forces(env, monkeypatch):
    run = AsyncMock(return_value=publish.Stats(sent=2, edited=1))
    monkeypatch.setattr(publish, "publish_once", run)
    replies = []

    async def reply(text, **kw):
        replies.append(text)

    msg = message("/publish force")
    object.__setattr__(msg, "reply", reply)
    await handlers.cmd_publish(msg, env.bot)
    assert run.await_args.kwargs["force"] is True and "2 новых, 1 правок" in replies[0]


async def test_publish_command_is_owners_only(env, monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr(publish, "publish_once", run)
    await handlers.cmd_publish(message("/publish", user=999), env.bot)
    run.assert_not_awaited()


def mac_module(name, stubs=()):
    path = Path(__file__).resolve().parents[2] / f"mac/vault_bridge/{name}.py"
    spec = importlib.util.spec_from_file_location(f"mac_{name}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"mac_{name}"] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("text", [
    "без заголовка\n", "---\ntitle: т\n---\nтекст\n", "---\ntags: [a]\n---\nтекст\n",
    "---\ntitle: т\ntags:\n  - a\n  - b\nx: 1\n---\nтекст\n", "---\nне закрыт\n", "",
])
def test_hash_is_the_same_on_the_mac_and_the_server(text):
    """Otherwise moving the record would send every note again."""
    assert frontmatter.content_hash(text) == mac_module("notes").content_hash(text)


def test_formatter_copies_stay_identical():
    root = Path(__file__).resolve().parents[2]
    for name in ("tg_format.py", "canvas_text.py"):
        assert (root / "mac/vault_bridge" / name).read_text() == (root / "vps/bridge" / name).read_text()


