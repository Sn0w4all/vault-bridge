"""End to end: real dispatcher, routing and SQLite; only the network is fake.

Other test files call handlers directly. These cases feed Telegram updates, in the JSON shape
Telegram sends, through the path production uses, and press the buttons the bot really sent.
That covers what unit tests skip: update types, handler order, redelivery, a restart in the
middle of a job, an upgrade of an existing database, the life of a task over several days.
"""
import asyncio
import datetime as dt
import importlib.util
import os
import shutil
import sqlite3
import sys
import time
from collections.abc import AsyncGenerator
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery, DeleteMessage, EditMessageText, SendMessage, SetMessageReaction,
)
from aiogram.types import Chat, Message, Update

import main
from bridge import db, gcal, handlers, llm, publish, stt, tasks, vault
from bridge.api import build_app
from config import settings

TZ = ZoneInfo("Europe/Moscow")
MONDAY = dt.datetime(2026, 11, 2, 9, 0, tzinfo=TZ)
GROUP = settings.group_id
OWNER = settings.owner_id
WORK = settings.topic_tasks_work
PERSONAL = settings.topic_tasks_personal

DP = Dispatcher()
DP.include_router(handlers.router)


class FakeTelegram(BaseSession):
    """Answers Bot API calls and remembers them."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[Any] = []
        self.next_id = 1000
        self.errors: dict[type, Exception] = {}

    async def close(self) -> None:
        pass

    async def stream_content(self, *args: Any, **kwargs: Any) -> AsyncGenerator[bytes, None]:
        yield b""

    async def make_request(self, bot: Bot, method: Any, timeout: int | None = None) -> Any:
        self.calls.append(method)
        if type(method) in self.errors:
            raise self.errors[type(method)]
        if isinstance(method, SendMessage):
            self.next_id += 1
            return Message(
                message_id=self.next_id, date=MONDAY, text=method.text,
                chat=Chat(id=method.chat_id, type="supergroup"),
            )
        return True

    def sent(self, kind: type = SendMessage) -> list[Any]:
        return [c for c in self.calls if isinstance(c, kind)]

    def cards(self) -> list[Any]:
        return [c for c in self.sent() if c.reply_markup]

    def latest_buttons(self) -> dict[str, str]:
        with_buttons = [c for c in self.calls
                        if isinstance(c, SendMessage | EditMessageText) and c.reply_markup]
        return {b.text: b.callback_data
                for line in with_buttons[-1].reply_markup.inline_keyboard for b in line}

    def reactions(self, msg_id: int) -> list[str]:
        return [c.reaction[0].emoji for c in self.sent(SetMessageReaction)
                if c.message_id == msg_id]


class FakeCalendar:
    """Google Calendar: what the bot put in (`events`) and what was added in Google itself."""

    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self.refuse: gcal.CalendarError | None = None

    async def upsert(self, eid: str, body: dict[str, Any]) -> None:
        if self.refuse:
            raise self.refuse
        self.events[eid] = body

    async def delete(self, eid: str) -> None:
        self.events.pop(eid, None)

    def add_in_google(self, eid: str, title: str, start: str, end: str, created: str) -> None:
        self.events[eid] = {"summary": title, "start": {"dateTime": start}, "end": {"dateTime": end},
                            "created": created, "htmlLink": f"https://calendar.google.com/{eid}"}

    async def list_events(self, time_min: str, time_max: str) -> list[dict[str, Any]]:
        return [{"id": eid, "created": "2026-11-02T06:00:00Z", **body}
                for eid, body in self.events.items()]


class Env:
    """A running bot, its clock, its model and the updates a user would produce."""

    def __init__(self, session: FakeTelegram, bot: Bot) -> None:
        self.tg, self.bot = session, bot
        self.now = MONDAY
        self.model_down: llm.LlmError | None = None
        self.answers: dict[str, dict[str, Any]] = {}
        self.calendar = FakeCalendar()
        self.update_id = 0

    async def model(self, system: str, tool: dict[str, Any], text: str, now: dt.datetime) -> dict[str, Any]:
        if self.model_down:
            raise self.model_down
        if text in self.answers:
            return self.answers[text]
        if tool["name"] == "save_task":
            return {"title": text.capitalize(), "due": None, "person": None, "waiting": False}
        return {"title": text, "date": "2026-11-06", "time": "09:40", "duration_min": None,
                "assumption": None, "clarification": None}

    def message(self, msg_id: int, thread: int, text: str | None = None, user: int = OWNER,
                chat: int = GROUP, **extra: Any) -> dict[str, Any]:
        payload = {
            "message_id": msg_id, "date": int(self.now.timestamp()),
            "chat": {"id": chat, "type": "supergroup", "is_forum": True, "title": "t"},
            "from": {"id": user, "is_bot": False, "first_name": "a"},
            "message_thread_id": thread, "is_topic_message": True, **extra,
        }
        return payload | ({"text": text} if text else {})

    async def feed(self, **fields: Any) -> None:
        self.update_id += 1
        update = Update.model_validate(
            {"update_id": self.update_id, **fields}, context={"bot": self.bot}
        )
        await DP.feed_update(self.bot, update)
        await settle()

    async def write(self, msg_id: int, thread: int, text: str, **kw: Any) -> None:
        await self.feed(message=self.message(msg_id, thread, text, **kw))

    async def edit(self, msg_id: int, thread: int, text: str) -> None:
        edited = self.message(msg_id, thread, text, edit_date=int(self.now.timestamp()))
        await self.feed(edited_message=edited)

    async def speak(self, msg_id: int, thread: int) -> None:
        voice = {"file_id": "f", "file_unique_id": f"u{msg_id}", "duration": 3, "file_size": 10}
        await self.feed(message=self.message(msg_id, thread, voice=voice))

    async def tap(self, label: str, user: int = OWNER, stale: bool = False) -> None:
        card = self.message(9000, WORK, "card")
        if stale:  # Telegram's form for a message older than 48 hours
            card = {"message_id": 9000, "date": 0, "chat": card["chat"]}
        await self.feed(callback_query={
            "id": "1", "chat_instance": "c", "data": self.tg.latest_buttons()[label],
            "from": {"id": user, "is_bot": False, "first_name": "a"}, "message": card,
        })


async def settle() -> None:
    while handlers._TASKS:
        await asyncio.gather(*handlers._TASKS, return_exceptions=True)
        await asyncio.sleep(0)


@pytest.fixture
async def env(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "bridge.db"))
    await db.init_db()
    session = FakeTelegram()
    bot = Bot("123:test", session=session)
    e = Env(session, bot)
    monkeypatch.setattr(llm, "now_local", lambda: e.now)
    monkeypatch.setattr(llm, "_forced_tool", e.model)
    monkeypatch.setattr(gcal, "get_calendar", lambda: e.calendar)
    monkeypatch.setattr(settings, "files_dir", str(tmp_path))
    monkeypatch.setattr(settings, "stt_url", "http://stt")
    monkeypatch.setattr(stt, "_wake", asyncio.Event())
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="сказанный текст"))

    async def downloaded(bot, files):
        for f in files:
            (tmp_path / f["name"]).write_bytes(b"x")
            f["status"] = "ok"

    monkeypatch.setattr(handlers, "download_pending", downloaded)
    return e


async def statuses(area: str) -> list[str]:
    return [t["status"] for t in await db.tasks_active(area)]


def toasts(tg: FakeTelegram) -> list[str | None]:
    return [c.text for c in tg.sent(AnswerCallbackQuery)]


# --- wiring -------------------------------------------------------------------------------
def test_bot_subscribes_to_every_update_type_it_handles():
    assert set(DP.resolve_used_update_types()) <= set(main.ALLOWED_UPDATES)


# --- the whole way of a task --------------------------------------------------------------
async def test_task_from_message_to_closed_and_back(env):
    env.answers["до пятницы отправить план"] = {
        "title": "Отправить план", "due": "2026-11-06", "person": None, "waiting": False,
    }
    await env.write(5, WORK, "до пятницы отправить план")

    (card,) = env.tg.cards()
    assert card.text == "☐ Отправить план\n📅 Пт 6 ноября"
    assert card.message_thread_id == WORK and card.reply_parameters.message_id == 5
    assert env.tg.reactions(5) == ["✍", "👌"]
    assert await db.pending() == []                     # never reaches the vault queue

    await env.tap("⏰ Перенести")
    assert set(env.tg.latest_buttons()) >= {"Завтра", "Понедельник", "← Назад"}
    await env.tap("Завтра")
    assert "Вт 3 ноября" in env.tg.sent(EditMessageText)[-1].text
    assert "✅ Готово" in env.tg.latest_buttons()

    await env.tap("✅ Готово")
    assert await db.tasks_active("work") == []
    assert env.tg.sent(EditMessageText)[-1].text.startswith("✅ Отправить план")
    assert list(env.tg.latest_buttons()) == ["↩ Вернуть"]

    await env.tap("↩ Вернуть")
    assert await statuses("work") == ["open"]
    assert toasts(env.tg)[1:] == ["На завтра", "Готово", "Вернул"]
    assert len(env.tg.cards()) == 1                     # one card through all of it


async def test_voice_task_with_waiting_status(env):
    env.answers["сказанный текст"] = {
        "title": "План от Миши", "due": None, "person": "Миша", "waiting": True,
    }
    await env.speak(5, PERSONAL)

    (card,) = env.tg.cards()
    assert card.text == "🎙 сказанный текст\n\n⏳ План от Миши\n👤 Миша"
    assert card.message_thread_id == PERSONAL
    assert await statuses("personal") == ["waiting"]

    await env.tap("☐ Не жду")
    assert await statuses("personal") == ["open"]


async def test_edit_changes_the_task_not_the_count(env):
    await env.write(5, WORK, "было")
    await env.edit(5, WORK, "стало")
    (t,) = await db.tasks_active("work")
    assert t["title"] == "Стало" and len(env.tg.cards()) == 1
    assert env.tg.reactions(5) == ["✍", "👌", "👌"]


async def test_lists_stay_apart_through_list_command(env):
    await env.write(5, WORK, "рабочая")
    await env.write(6, PERSONAL, "личная")
    await env.write(7, WORK, "/list")
    await env.write(8, PERSONAL, "/list")

    work, personal = env.tg.sent()[-2:]
    assert work.message_thread_id == WORK and "Рабочая" in work.text and "Личная" not in work.text
    assert personal.message_thread_id == PERSONAL and "Личная" in personal.text
    assert len(await db.tasks_active("work")) == 1      # /list did not become a task


async def test_list_of_an_empty_topic_says_so(env):
    await env.write(7, WORK, "/list")
    assert env.tg.sent()[-1].text == "Открытых задач нет."


async def test_several_messages_at_once_each_get_their_card(env):
    await asyncio.gather(*(env.write(10 + i, WORK, f"задача {i}") for i in range(5)))
    assert len(await db.tasks_active("work")) == 5
    assert sorted(c.reply_parameters.message_id for c in env.tg.cards()) == [10, 11, 12, 13, 14]


async def test_card_is_plain_text_so_markup_in_a_title_cannot_break_it(env):
    await env.write(5, WORK, "купить <b>молоко</b> & хлеб")
    (card,) = env.tg.cards()
    assert "<b>молоко</b> & хлеб" in card.text and card.parse_mode != "HTML"


# --- other topics keep working ------------------------------------------------------------
async def test_other_topics_are_untouched(env):
    await env.write(1, settings.topic_work, "заметка")
    await env.write(2, settings.topic_reminders, "завтра созвон")
    await env.speak(3, settings.topic_reminders)

    assert [r["md"] for r in await db.pending()] == ["заметка"]
    assert await db.reminder_get(GROUP, 2) and await db.reminder_get(GROUP, 3)
    assert len(env.calendar.events) == 2
    assert await db.tasks_active("work") == []


async def test_del_still_removes_a_reminder(env):
    await env.write(2, settings.topic_reminders, "завтра созвон")
    original = env.message(2, settings.topic_reminders, "завтра созвон")
    await env.write(3, settings.topic_reminders, "/del", reply_to_message=original)
    assert env.calendar.events == {}


# --- access -------------------------------------------------------------------------------
async def test_a_stranger_changes_nothing(env):
    await env.write(5, WORK, "моя задача")
    await env.write(6, WORK, "чужая", user=999)
    await env.tap("✅ Готово", user=999)
    assert await statuses("work") == ["open"]
    assert toasts(env.tg) == [None]


async def test_same_topic_id_in_another_chat_is_ignored(env):
    await env.write(5, WORK, "не наша группа", chat=-100555)
    assert await db.tasks_active("work") == []


# --- failures -----------------------------------------------------------------------------
async def test_redelivered_update_makes_no_duplicate(env):
    payload = env.message(5, WORK, "задача")
    await env.feed(message=payload)
    await env.feed(message=payload)
    assert len(await db.tasks_active("work")) == 1 and len(env.tg.cards()) == 1


async def test_model_down_then_restart_then_parsed_on_the_same_card(env, monkeypatch):
    env.model_down = llm.LlmError("anthropic 529")
    env.answers["отправить план"] = {
        "title": "Отправить план", "due": "2026-11-06", "person": None, "waiting": False,
    }
    await env.write(5, WORK, "отправить план")

    (card,) = env.tg.cards()
    assert card.text == "☐ отправить план"
    assert env.tg.reactions(5) == ["✍", "👀"]
    await env.tap("⏳ Жду")                             # usable while the model is away

    env.model_down = None                               # the process restarts here
    monkeypatch.setattr(tasks, "lock", asyncio.Lock())
    monkeypatch.setattr(tasks, "_retry_wait", lambda row: 0.0)
    assert await tasks.retry_once(env.bot) == 1

    (t,) = await db.tasks_active("work")
    assert t["title"] == "Отправить план" and t["due"] == "2026-11-06"
    assert t["status"] == "waiting"                     # the button survived the parse
    assert len(env.tg.cards()) == 1


async def test_crash_right_after_storing_is_picked_up(env, monkeypatch):
    monkeypatch.setattr(handlers, "_spawn", lambda coro: coro.close())  # dies before the parse
    await env.write(5, WORK, "задача")
    assert env.tg.cards() == []

    monkeypatch.setattr(tasks, "_retry_wait", lambda row: 0.0)
    assert await tasks.retry_once(env.bot) == 1
    assert len(env.tg.cards()) == 1


async def test_telegram_down_loses_nothing(env):
    env.tg.errors[SendMessage] = RuntimeError("telegram down")
    await env.write(5, WORK, "задача")
    (t,) = await db.tasks_active("work")
    assert t["parse_state"] == "done" and t["reply_msg_id"] is None

    del env.tg.errors[SendMessage]                      # still visible in the digest
    await tasks.digest_once(env.bot)
    assert "Задача" in env.tg.sent()[-1].text


async def test_deleted_card_comes_back_on_the_next_press(env):
    await env.write(5, WORK, "задача")
    env.tg.errors[EditMessageText] = TelegramBadRequest(
        EditMessageText(text="x"), "message to edit not found"
    )
    await env.tap("✅ Готово")
    assert await db.tasks_active("work") == []
    assert len(env.tg.cards()) == 2
    assert (await db.task_get(1))["reply_msg_id"] == env.tg.next_id


async def test_button_on_a_card_older_than_two_days(env):
    await env.write(5, WORK, "задача")
    await env.tap("✅ Готово", stale=True)
    assert await db.tasks_active("work") == []


async def test_voice_failure_leaves_no_task_and_tells_the_user(env, monkeypatch):
    monkeypatch.setattr(stt, "transcribe", AsyncMock(side_effect=stt.SttError("down")))
    await env.speak(5, WORK)
    assert await db.tasks_active("work") == []
    assert "не удалось расшифровать" in env.tg.sent()[-1].text


# --- days pass ----------------------------------------------------------------------------
class Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.open: list[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        self.open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        assert self.open.pop() == tag


async def test_a_week_of_digests(env):
    env.answers["на завтра"] = {"title": "На завтра", "due": "2026-11-03", "person": None, "waiting": False}
    env.answers["без срока"] = {"title": "Без <срока>", "due": None, "person": None, "waiting": False}
    await env.write(5, WORK, "на завтра")
    await env.write(6, WORK, "без срока")
    await env.write(7, PERSONAL, "личное")

    async def digests() -> list[Any]:
        before = len(env.tg.sent())
        await tasks.digest_once(env.bot)
        return env.tg.sent()[before:]

    env.now = MONDAY.replace(hour=7)                    # too early
    assert await digests() == []

    env.now = MONDAY
    work, personal = await digests()
    assert work.message_thread_id == WORK and personal.message_thread_id == PERSONAL
    assert "Впереди со сроком: 1" in work.text and "Без &lt;срока&gt;" in work.text
    assert work.parse_mode == "HTML"
    parser = Tags()
    parser.feed(work.text)
    assert parser.open == []
    assert await digests() == []                        # once a day

    env.now += dt.timedelta(days=1)                     # Tuesday: due today
    work, _ = await digests()
    assert "📅 Сегодня" in work.text and "🔥" not in work.text

    env.now += dt.timedelta(days=1)                     # Wednesday: overdue
    work, _ = await digests()
    assert "🔥 Просрочено" in work.text and "(Вт 3 ноября)" in work.text

    env.now = MONDAY + dt.timedelta(days=5)             # Saturday: work is quiet
    (only,) = await digests()
    assert only.message_thread_id == PERSONAL


async def test_closed_task_leaves_the_digest(env):
    await env.write(5, WORK, "задача")
    await env.tap("✅ Готово")
    await tasks.digest_once(env.bot)
    assert "📋" not in env.tg.sent()[-1].text


async def test_failed_digest_goes_out_on_the_next_tick(env):
    await env.write(5, WORK, "задача")
    env.tg.errors[SendMessage] = RuntimeError("telegram down")
    with pytest.raises(RuntimeError):
        await tasks.digest_once(env.bot)
    del env.tg.errors[SendMessage]
    await tasks.digest_once(env.bot)
    assert "📋" in env.tg.sent()[-1].text


# --- upgrade and backup -------------------------------------------------------------------
async def test_upgrade_of_a_database_from_the_previous_version(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        """
        CREATE TABLE inbox (chat_id INTEGER, msg_id INTEGER, group_key TEXT, block TEXT,
            version INTEGER DEFAULT 1, delivered_version INTEGER DEFAULT 0, md TEXT,
            files_json TEXT DEFAULT '[]', created_at TEXT, edited_at TEXT,
            deleted INTEGER DEFAULT 0, PRIMARY KEY (chat_id, msg_id));
        CREATE TABLE reminders (chat_id INTEGER, msg_id INTEGER, text TEXT, voice INTEGER DEFAULT 0,
            status TEXT, event_id TEXT, title TEXT, summary TEXT, reply_msg_id INTEGER,
            attempts INTEGER DEFAULT 0, last_error TEXT, created_at TEXT, updated_at TEXT,
            PRIMARY KEY (chat_id, msg_id));
        INSERT INTO inbox (chat_id, msg_id, group_key, block, md, created_at)
            VALUES (-1, 1, '1', 'work', 'старая запись', '2026-10-31T00:00:00+00:00');
        INSERT INTO reminders (chat_id, msg_id, text, status, created_at, updated_at)
            VALUES (-1, 2, 'старое', 'done', '2026-10-31', '2026-10-31');
        """
    )
    old.commit()
    old.close()

    db.configure(str(path))
    await db.init_db()
    await db.init_db()                                  # every start runs it again

    assert [r["md"] for r in await db.pending()] == ["старая запись"]
    assert (await db.reminder_get(-1, 2))["text"] == "старое"
    task_id = await tasks.accept("work", -1, 5, "новая", voice=False)
    assert (await db.task_get(task_id))["title"] == "новая"


async def test_tasks_survive_a_backup_and_restore(env, tmp_path):
    """ops/backup.sh copies the database with sqlite's backup API."""
    await env.write(5, WORK, "задача")
    await env.tap("⏳ Жду")
    src = sqlite3.connect(tmp_path / "bridge.db")
    dst = sqlite3.connect(tmp_path / "restored.db")
    src.backup(dst)
    src.close()
    dst.close()

    db.configure(str(tmp_path / "restored.db"))
    await db.init_db()
    (t,) = await db.tasks_active("work")
    assert t["status"] == "waiting" and t["reply_msg_id"]
    await env.tap("✅ Готово")                          # the old card still works
    assert await db.tasks_active("work") == []


# --- the bot writes the vault (docs/migration-plan.md, stage 2) ---------------------------
WORK_NOTES = settings.topic_work
HEADERS = {"Authorization": f"Bearer {settings.api_token}"}


@pytest.fixture
async def writing(env, tmp_path, monkeypatch):
    root = tmp_path / "vault"
    monkeypatch.setattr(settings, "vault_dir", str(root))
    monkeypatch.setattr(settings, "vault_uid", -1)
    env.root = root
    env.inbox = root / settings.vault_inbox
    return env


def note(env, msg_id: int, folder: str = "Work") -> Path:
    return env.inbox / folder / f"2026-11-02_{msg_id}.md"


async def queue(env) -> list[dict[str, Any]]:
    async with TestClient(TestServer(build_app(env.bot))) as client:
        return (await (await client.get("/pending", headers=HEADERS)).json())["records"]


@pytest.mark.parametrize("topic,folder", [
    (settings.topic_work, "Work"),
    (settings.topic_personal, "Pers"),
    (settings.topic_resources, "Files"),
])
async def test_message_reaches_the_vault_of_its_topic(writing, topic, folder):
    await writing.write(5, topic, "мысль")
    assert writing.tg.reactions(5) == ["✍"]             # stored, not in the vault yet

    assert await vault.write_pending(writing.bot) == 1
    text = note(writing, 5, folder).read_text()
    assert "source: tg" in text and "compiled: false" in text and text.endswith("мысль\n")
    assert writing.tg.reactions(5) == ["✍", "👌"]
    assert await vault.write_pending(writing.bot) == 0


async def test_tasks_and_reminders_stay_out_of_the_vault(writing):
    await writing.write(5, WORK, "задача")
    await writing.write(6, settings.topic_reminders, "завтра созвон")
    assert await vault.write_pending(writing.bot) == 0
    assert not writing.root.exists()


async def test_voice_note_gets_its_text_later(writing):
    await writing.speak(5, WORK_NOTES)
    await vault.write_pending(writing.bot)
    assert "🎙" not in note(writing, 5).read_text()
    assert (writing.inbox / "Work/_files/5_voice_u5.ogg").is_file()

    for row in await db.with_untranscribed():
        await stt.process_row(writing.bot, row)
    await vault.write_pending(writing.bot)
    assert "🎙 сказанный текст" in note(writing, 5).read_text()
    assert writing.tg.sent()[-1].text == "🎙 сказанный текст"


async def test_edit_and_delete_rewrite_the_same_note(writing):
    await writing.write(5, WORK_NOTES, "было")
    await vault.write_pending(writing.bot)
    path = note(writing, 5)
    path.write_text(path.read_text().replace("compiled: false", "compiled: true"))  # Claude

    await writing.edit(5, WORK_NOTES, "стало")
    await vault.write_pending(writing.bot)
    text = path.read_text()
    assert "стало" in text and "было" not in text and "compiled: false" in text

    original = writing.message(5, WORK_NOTES, "стало")
    await writing.write(6, WORK_NOTES, "/del", reply_to_message=original)
    await vault.write_pending(writing.bot)
    text = path.read_text()
    assert "deleted: true" in text and "стало" not in text
    assert len(list((writing.inbox / "Work").glob("*.md"))) == 1


async def test_attachments_small_big_and_album(writing):
    photo = [{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1, "file_size": 100}]
    big = {"file_id": "d", "file_unique_id": "v", "file_name": "film.mp4", "file_size": 6 << 20}
    await writing.feed(message=writing.message(5, WORK_NOTES, photo=photo, caption="фото"))
    await writing.feed(message=writing.message(6, WORK_NOTES, document=big))
    await writing.feed(message=writing.message(7, WORK_NOTES, photo=photo, caption="раз", media_group_id="a"))
    await writing.feed(message=writing.message(8, WORK_NOTES, photo=photo, media_group_id="a"))
    await vault.write_pending(writing.bot)

    assert "![[5_photo_u.jpg]]" in note(writing, 5).read_text()
    assert (writing.inbox / "Work/_files/5_photo_u.jpg").is_file()
    assert "больше лимита Obsidian Sync" in note(writing, 6).read_text()
    assert not (writing.inbox / "Work/_files/6_film.mp4").exists()
    album = note(writing, 7).read_text()
    assert "tg_msg_ids: [7, 8]" in album and "![[8_photo_u.jpg]]" in album
    assert not note(writing, 8).exists()


async def test_mac_gets_an_empty_queue_while_the_bot_writes(writing, monkeypatch):
    await writing.write(5, WORK_NOTES, "заметка")
    assert await queue(writing) == []

    monkeypatch.setattr(settings, "vault_dir", "")      # rollback: the Mac takes over
    assert [r["msg_id"] for r in await queue(writing)] == [5]


async def test_switching_on_writes_only_what_the_mac_has_not_taken(writing, monkeypatch):
    target = settings.vault_dir
    monkeypatch.setattr(settings, "vault_dir", "")
    await writing.write(5, WORK_NOTES, "забрал Mac")
    await writing.write(6, WORK_NOTES, "ждёт в очереди")
    await db.ack([(GROUP, 5, 1)])

    monkeypatch.setattr(settings, "vault_dir", target)
    assert await vault.write_pending(writing.bot) == 1
    assert not note(writing, 5).exists()
    assert "ждёт в очереди" in note(writing, 6).read_text()


async def test_unwritable_vault_keeps_the_note_and_shows_the_lag(writing):
    writing.root.parent.mkdir(exist_ok=True)
    writing.root.write_text("a file where the folder should be")
    await writing.write(5, WORK_NOTES, "заметка")
    assert await vault.write_pending(writing.bot) == 0
    assert writing.tg.reactions(5) == ["✍"]             # no false receipt

    async with TestClient(TestServer(build_app(writing.bot))) as client:
        body = await (await client.get("/health", headers=HEADERS)).json()
    assert body["pending"] == 1 and "vault_lag_min" in body

    writing.root.unlink()                               # the disk is fixed
    assert await vault.write_pending(writing.bot) == 1
    assert writing.tg.reactions(5) == ["✍", "👌"]


async def test_lag_counts_minutes_and_is_absent_without_the_vault(writing, monkeypatch):
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20)).isoformat(timespec="seconds")
    await db.upsert(chat_id=GROUP, msg_id=5, group_key="5", block="work", md="x", files=[],
                    created_at=old, edited_at=None)

    async def health() -> dict[str, Any]:
        async with TestClient(TestServer(build_app(writing.bot))) as client:
            return await (await client.get("/health", headers=HEADERS)).json()

    assert 19 <= (await health())["vault_lag_min"] <= 21
    monkeypatch.setattr(settings, "vault_dir", "")
    assert "vault_lag_min" not in await health()


async def test_crash_between_writing_and_marking_writes_the_same_file_again(writing, monkeypatch):
    await writing.write(5, WORK_NOTES, "заметка")
    real = db.ack
    monkeypatch.setattr(db, "ack", AsyncMock(side_effect=RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        await vault.write_pending(writing.bot)
    first = note(writing, 5).read_text()

    monkeypatch.setattr(db, "ack", real)
    assert await vault.write_pending(writing.bot) == 1
    assert note(writing, 5).read_text() == first
    assert len(list((writing.inbox / "Work").glob("*.md"))) == 1
    assert writing.tg.reactions(5) == ["✍", "👌"]


def record(msg_id=5, md="текст", deleted=False, files=(), edited=None):
    return {"msg_id": msg_id, "md": md, "deleted": deleted, "files": list(files), "edited_at": edited,
            "created_at": "2026-10-31T22:30:00+00:00", "link": f"https://t.me/c/777/{msg_id}"}


def test_note_text_keeps_the_format_the_mac_wrote():
    """The bot rewrites notes the Mac wrote: another layout would make every note a change."""
    records = [
        record(8, "второй", edited="2026-11-01T06:00:00+00:00", files=[
            {"name": "8_c.jpg", "size": 10, "status": "missing"},
            {"name": "8_d.jpg", "size": 10, "status": "pending"}]),
        record(7, "первый", files=[
            {"name": "7_a.jpg", "size": 10, "status": "ok"},
            {"name": "7_b.pdf", "size": 30 << 20, "status": "too_big"}]),
    ]
    assert vault.note_filename(records) == "2026-11-01_7.md"
    assert vault.build_note("work", records) == (
        "---\nsource: tg\nblock: work\ntg_msg_ids: [7, 8]\ntg_link: https://t.me/c/777/7\n"
        "created: 2026-11-01T01:30:00+03:00\nedited: 2026-11-01T09:00:00+03:00\n"
        "deleted: false\ncompiled: false\n---\n"
        "первый\n\n![[7_a.jpg]]\n\n"
        "> ⚠️ Файл `7_b.pdf` (30 МБ) больше лимита бота, лежит только в TG: [открыть](https://t.me/c/777/7)\n\n"
        "второй\n\n"
        "> ⚠️ Файл `8_c.jpg` потерян на сервере, оригинал в TG: [открыть](https://t.me/c/777/8)\n\n"
        "> ⏳ Файл `8_d.jpg` ещё не скачан, появится после следующего синка.\n"
    )
    assert vault.build_note("work", [record(deleted=True)]) == (
        "---\nsource: tg\nblock: work\ntg_msg_ids: [5]\ntg_link: https://t.me/c/777/5\n"
        "created: 2026-11-01T01:30:00+03:00\ndeleted: true\ncompiled: false\n---\n"
        "Удалено в Telegram.\n"
    )


# --- the bot sends own notes (docs/migration-plan.md, stage 3) ----------------------------
OLD_FILE = 1_700_000_000


def mac_notes() -> Any:
    """The Mac's writer of tags: what it produces must look unchanged to the bot."""
    path = Path(__file__).resolve().parents[2] / "mac/vault_bridge/notes.py"
    spec = importlib.util.spec_from_file_location("mac_notes", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["mac_notes"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
async def sending(writing, monkeypatch):
    monkeypatch.setattr(settings, "publish_notes", True)
    return writing


def own(env, rel: str, text: str) -> Path:
    p = env.root / "TWH" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    os.utime(p, (OLD_FILE, OLD_FILE))
    return p


def posts(env, topic: int) -> list[Any]:
    return [c for c in env.tg.sent() if c.message_thread_id == topic]


async def test_publish_command_goes_through_the_real_dispatcher(sending):
    own(sending, "Work/план.md", "текст плана")
    await sending.write(50, settings.topic_tech, "/publish")

    (post,) = posts(sending, settings.topic_work)
    assert "план" in post.text and post.parse_mode == "HTML"
    assert sending.tg.sent()[-1].text == "Заметки: 1 новых, 0 правок."
    assert await db.pending() == []                     # the command is not a note


async def test_publish_command_from_a_stranger_is_stored_nowhere(sending):
    own(sending, "Work/план.md", "текст")
    await sending.write(50, settings.topic_tech, "/publish", user=999)
    assert posts(sending, settings.topic_work) == [] and await db.pending() == []


async def test_publish_without_the_switch_says_so(sending, monkeypatch):
    monkeypatch.setattr(settings, "publish_notes", False)
    own(sending, "Work/план.md", "текст")
    await sending.write(50, settings.topic_tech, "/publish")
    assert posts(sending, settings.topic_work) == []
    assert "выключена" in sending.tg.sent()[-1].text


async def test_the_whole_way_of_both_directions_at_once(sending):
    await sending.write(5, settings.topic_work, "запись из телеграма")
    await vault.write_pending(sending.bot)
    own(sending, "Work/заметка.md", "заметка из обсидиана")

    stats = await publish.publish_once(sending.bot)
    assert stats.sent == 1                              # the Inbox note does not come back
    assert (await publish.publish_once(sending.bot)).sent == 0
    assert note(sending, 5).exists()


async def test_note_tagged_by_the_mac_is_not_a_change_for_the_bot(sending):
    mac = mac_notes()
    plain = own(sending, "Work/без_заголовка.md", "текст\n")
    head = own(sending, "Work/с_заголовком.md", "---\ntitle: т\n---\nтекст\n")
    await publish.publish_once(sending.bot)
    edits = len(sending.tg.sent(EditMessageText))

    for path in (plain, head):
        path.write_text(mac.set_tags(path.read_text(encoding="utf-8"), ["work", "бюджет"]), encoding="utf-8")
        os.utime(path, (OLD_FILE, OLD_FILE))
    stats = await publish.publish_once(sending.bot)
    assert (stats.sent, stats.edited) == (0, 0) and len(sending.tg.sent(EditMessageText)) == edits

    plain.write_text(plain.read_text(encoding="utf-8") + "правка\n", encoding="utf-8")
    os.utime(plain, (OLD_FILE, OLD_FILE))
    assert (await publish.publish_once(sending.bot)).edited == 1


async def test_note_that_got_shorter_loses_its_extra_posts(sending):
    path = own(sending, "Work/длинная.md", "слово " * 1000)
    await publish.publish_once(sending.bot)
    assert len(posts(sending, settings.topic_work)) == 2

    path.write_text("коротко", encoding="utf-8")
    os.utime(path, (OLD_FILE, OLD_FILE))
    await publish.publish_once(sending.bot)
    assert len(sending.tg.sent(DeleteMessage)) == 1
    row = (await db.published_all())["TWH/Work/длинная.md"]
    assert len(row["msg_ids"]) == 1


async def test_renamed_note_is_new_and_deleted_note_leaves_its_post(sending):
    path = own(sending, "Work/старое.md", "текст")
    await publish.publish_once(sending.bot)
    path.rename(path.with_name("новое.md"))
    assert (await publish.publish_once(sending.bot)).sent == 1

    path.with_name("новое.md").unlink()
    stats = await publish.publish_once(sending.bot)
    assert (stats.sent, stats.edited) == (0, 0) and sending.tg.sent(DeleteMessage) == []


async def test_publish_loop_survives_a_failure(sending, monkeypatch):
    sleep = AsyncMock(side_effect=[None, None, RuntimeError("stop")])
    monkeypatch.setattr(publish.asyncio, "sleep", sleep)
    daily = AsyncMock(side_effect=OSError("disk"))
    monkeypatch.setattr(publish, "publish_daily", daily)
    with pytest.raises(RuntimeError, match="stop"):
        await publish.publish_loop(sending.bot)
    assert daily.await_count == 3


async def test_empty_vault_after_a_failure_sends_and_deletes_nothing(sending):
    own(sending, "Work/заметка.md", "текст")
    await publish.publish_once(sending.bot)
    shutil.rmtree(sending.root / "TWH")
    stats = await publish.publish_once(sending.bot)
    assert (stats.sent, stats.edited) == (0, 0) and sending.tg.sent(DeleteMessage) == []
    assert "TWH/Work/заметка.md" in await db.published_all()


# --- task lists as Obsidian files (tracker step Б) -----------------------------------------
from bridge import taskfile  # noqa: E402


@pytest.fixture
async def lists(writing, monkeypatch):
    monkeypatch.setattr(settings, "task_files", True)
    monkeypatch.setattr(taskfile, "MIN_AGE_SEC", 0)
    writing.work = writing.root / "TWH/Tasks/Работа.md"
    return writing


def obsidian(path: Path, old: str, new: str, later: bool = True) -> None:
    """The owner edits a line; `later` puts the edit after everything in the table."""
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    stamp = time.time() + (3600 if later else -3600)
    os.utime(path, (stamp, stamp))


async def test_task_goes_to_the_file_and_closes_from_it(lists):
    env = lists
    env.answers["до пятницы отчёт"] = {"title": "Отчёт", "due": "2026-11-06", "person": None,
                                      "waiting": False}
    await env.write(5, WORK, "до пятницы отчёт")
    await taskfile.sync_once(env.bot)
    assert "- [ ] Отчёт 📅 2026-11-06 🆔 1" in env.work.read_text()
    assert (env.root / "TWH/Tasks/Личное.md").read_text().count("- [") == 0

    obsidian(env.work, "- [ ] Отчёт", "- [x] Отчёт ✅ 2026-11-02")
    await taskfile.sync_once(env.bot)
    assert (await db.task_get(1))["status"] == "done"
    assert env.tg.sent(EditMessageText)[-1].text.startswith("✅ Отчёт")
    assert "Отчёт" not in env.work.read_text()          # closed tasks leave the file
    assert len(env.tg.cards()) == 1


async def test_button_in_telegram_rewrites_the_file_and_is_no_edit(lists):
    env = lists
    await env.write(5, WORK, "позвонить")
    await taskfile.sync_once(env.bot)
    await env.tap("⏳ Жду")
    await taskfile.sync_once(env.bot)
    assert "## Жду\n- [/] Позвонить 🆔 1" in env.work.read_text()
    await env.tap("✅ Готово")
    await taskfile.sync_once(env.bot)
    assert (await db.task_get(1))["status"] == "done"   # the stale file did not reopen it
    assert "Позвонить" not in env.work.read_text()


async def test_line_typed_in_obsidian_becomes_a_task_with_a_card(lists):
    env = lists
    await taskfile.sync_once(env.bot)
    obsidian(env.work, "## Открытые\n", "## Открытые\n- [ ] Купить бумагу 📅 2026-11-04 👤 Оля\n")
    await taskfile.sync_once(env.bot)
    (task,) = await db.tasks_active("work")
    assert (task["title"], task["due"], task["person"], task["msg_id"]) == (
        "Купить бумагу", "2026-11-04", "Оля", None)
    (card,) = env.tg.cards()
    assert card.message_thread_id == WORK and card.reply_parameters is None
    assert f"🆔 {task['id']}" in env.work.read_text()
    await taskfile.sync_once(env.bot)                    # read back as ours: no second task
    assert len(await db.tasks_active("work")) == 1


async def test_date_title_and_person_edits_reach_the_card(lists):
    env = lists
    await env.write(5, WORK, "отчёт")
    await taskfile.sync_once(env.bot)
    obsidian(env.work, "- [ ] Отчёт 🆔 1", "- [ ] Отчёт Мише 📅 2026-11-05 👤 Миша 🆔 1")
    await taskfile.sync_once(env.bot)
    assert env.tg.sent(EditMessageText)[-1].text == "☐ Отчёт Мише\n📅 Чт 5 ноября · 👤 Миша"
    obsidian(env.work, "📅 2026-11-05", "📅 потом")       # a typo keeps the date
    await taskfile.sync_once(env.bot)
    assert (await db.task_get(1))["due"] == "2026-11-05"


async def test_removed_line_drops_the_task_but_a_wiped_file_drops_nothing(lists):
    env = lists
    for i in range(5, 10):
        await env.write(i, WORK, f"дело {i}")
    await taskfile.sync_once(env.bot)
    obsidian(env.work, "- [ ] Дело 5 🆔 1\n", "")
    await taskfile.sync_once(env.bot)
    assert (await db.task_get(1))["status"] == "dropped"

    text = env.work.read_text()
    env.work.write_text(text.split("## Открытые")[0])    # a sync went wrong
    await taskfile.sync_once(env.bot)
    assert await statuses("work") == ["open"] * 4
    assert env.work.read_text() == text
    assert "пропало 4 задач из 4" in env.tg.sent()[-1].text

    env.work.unlink()
    await taskfile.sync_once(env.bot)
    assert env.work.read_text() == text and await statuses("work") == ["open"] * 4
    assert "пропал из волта" in env.tg.sent()[-1].text


async def test_both_sides_changed_closing_wins_then_the_later_edit(lists):
    env = lists
    await env.write(5, WORK, "отчёт")
    await taskfile.sync_once(env.bot)
    await env.tap("⏰ Перенести")
    await env.tap("Завтра")                              # Telegram: due tomorrow
    obsidian(env.work, "- [ ] Отчёт 🆔 1", "- [-] Отчёт 📅 2026-11-09 🆔 1", later=False)
    await taskfile.sync_once(env.bot)
    task = await db.task_get(1)
    assert task["status"] == "dropped" and task["due"] == "2026-11-03"


async def test_first_run_trusts_the_table_over_an_old_file(lists):
    env = lists
    await env.write(5, WORK, "отчёт")
    env.work.parent.mkdir(parents=True)
    env.work.write_text("- [x] Отчёт 🆔 1\n- [ ] Новое\n")  # no record of what we wrote
    await taskfile.sync_once(env.bot)
    assert [t["title"] for t in await db.tasks_active("work")] == ["Отчёт", "Новое"]


async def test_lists_off_leave_the_vault_alone(writing):
    await writing.write(5, WORK, "задача")
    await taskfile.taskfile_loop(writing.bot)            # returns at once when off
    assert not writing.root.exists()


# --- web view of the lists (tracker step В) ------------------------------------------------
import re  # noqa: E402

from web import app as web_app  # noqa: E402
from web.auth import hash_password  # noqa: E402
from web.config import WebSettings  # noqa: E402

WEB_PASSWORD = "веб-пароль-для-теста"


@pytest.fixture
async def site(lists, monkeypatch):
    """The web and the bot's real API, each on its own port, as in compose."""
    monkeypatch.setattr(settings, "web_api_token", "webkey")
    api = TestServer(build_app(lists.bot))
    await api.start_server()
    cfg = WebSettings(password_hash=hash_password(WEB_PASSWORD, iterations=1000),
                      secret="w" * 40, api_token="webkey",
                      bot_url=str(api.make_url("")).rstrip("/"))
    monkeypatch.setattr(web_app, "_today", lambda _: lists.now.astimezone(ZoneInfo(cfg.tz)).date())
    async with TestClient(TestServer(web_app.build_app(cfg, secure=False))) as client:
        await client.post("/login", data={"password": WEB_PASSWORD})
        page = await (await client.get("/")).text()
        lists.csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        lists.web = client
        lists.api = api
        yield lists
    await api.close()


async def press_web(env, task_id: int, **form: str) -> None:
    resp = await env.web.post(f"/task/{task_id}", data={"csrf": env.csrf, **form},
                              allow_redirects=False)
    assert resp.status == 303, await resp.text()


async def test_web_key_opens_the_task_routes_and_nothing_else(site, monkeypatch):
    client = site.web.session
    web_key = {"Authorization": "Bearer webkey"}
    assert (await client.get(site.api.make_url("/tasks?area=work"), headers=web_key)).status == 200
    calendar = "/calendar?first=2026-11-01&last=2026-11-30"
    assert (await client.get(site.api.make_url(calendar), headers=web_key)).status == 200
    for path in ("/pending", "/health", "/published", "/tasksX", "/calendarX", "/remindersX"):
        assert (await client.get(site.api.make_url(path), headers=web_key)).status == 401, path
    resp = await client.post(site.api.make_url("/notify"), headers=web_key, json={"text": "x"})
    assert resp.status == 401
    assert (await client.get(site.api.make_url("/tasks?area=work"), headers=HEADERS)).status == 200
    monkeypatch.setattr(settings, "web_api_token", "")   # web off: its old key opens nothing
    assert (await client.get(site.api.make_url("/tasks?area=work"), headers=web_key)).status == 401
    empty = {"Authorization": "Bearer "}
    assert (await client.get(site.api.make_url("/tasks?area=work"), headers=empty)).status == 401


async def test_task_added_in_the_web_gets_a_card_and_a_line_in_the_file(site):
    env = site
    form = {"csrf": env.csrf, "back": "/tasks?f=work", "kind": "task", "area": "work",
            "title": "  Купить   бумагу ", "due": "04.11.2026", "person": ""}
    await env.web.post("/add", data=form)
    (task,) = await db.tasks_active("work")
    assert (task["title"], task["due"], task["person"], task["msg_id"]) == (
        "Купить бумагу", "2026-11-04", None, None)
    card = env.tg.cards()[-1]
    assert card.message_thread_id == WORK and card.reply_parameters is None
    assert card.text == "☐ Купить бумагу\n📅 Ср 4 ноября"
    await taskfile.sync_once(env.bot)
    assert f"- [ ] Купить бумагу 📅 2026-11-04 🆔 {task['id']}" in env.work.read_text()
    page = await (await env.web.get("/tasks?f=work")).text()
    assert "Купить бумагу" in page and f"https://t.me/c/777/{env.tg.next_id}" in page


async def test_telegram_task_closed_in_the_web_and_brought_back_from_the_archive(site):
    env = site
    await env.write(5, WORK, "отчёт")
    await taskfile.sync_once(env.bot)
    assert "Отчёт 🆔 1" in env.work.read_text()

    await press_web(env, 1, status="done", back="/tasks?f=work")
    assert (await db.task_get(1))["closed_at"] is not None
    assert env.tg.sent(EditMessageText)[-1].text == "✅ Отчёт"
    assert env.tg.latest_buttons() == {"↩ Вернуть": "task:1:open"}
    await taskfile.sync_once(env.bot)
    assert "Отчёт" not in env.work.read_text()
    assert "Отчёт" not in await (await env.web.get("/tasks?f=work")).text()
    assert "Отчёт" in await (await env.web.get("/tasks?f=archive")).text()

    await press_web(env, 1, status="open", back="/tasks?f=archive")
    assert (await db.task_get(1))["closed_at"] is None
    await taskfile.sync_once(env.bot)
    assert "- [ ] Отчёт 🆔 1" in env.work.read_text()
    await env.tap("✅ Готово")                            # the card works as before
    assert (await db.task_get(1))["status"] == "done"


async def test_full_edit_in_the_web_reaches_the_card_and_the_file(site):
    env = site
    await env.write(5, PERSONAL, "позвонить")
    form = {"form": "edit", "back": "/personal", "title": "Позвонить маме",
            "due": "2026-10-30", "person": "Мама", "status": "waiting"}
    await press_web(env, 1, **form)
    task = await db.task_get(1)
    assert (task["title"], task["due"], task["person"], task["status"]) == (
        "Позвонить маме", "2026-10-30", "Мама", "waiting")   # a past date typed by hand stays
    assert env.tg.sent(EditMessageText)[-1].text == "⏳ Позвонить маме\n📅 Пт 30 октября · 👤 Мама"
    await taskfile.sync_once(env.bot)
    text = (env.root / "TWH/Tasks/Личное.md").read_text()
    assert "- [/] Позвонить маме 📅 2026-10-30 👤 Мама 🆔 1" in text

    form |= {"due": "", "person": ""}
    await press_web(env, 1, **form)
    task = await db.task_get(1)
    assert task["due"] is None and task["person"] is None


async def test_bad_fields_from_the_web_change_nothing(site):
    env = site
    await env.write(5, WORK, "отчёт")
    before = await db.task_get(1)
    sent = len(env.tg.calls)
    for field, value in (("title", "   "), ("due", "2026-13-40"), ("due", "1999-01-01"),
                         ("status", "deleted")):
        form = {"form": "edit", "title": "Отчёт", "due": "", "person": "", "status": "open",
                field: value}
        resp = await env.web.post("/task/1", data={"csrf": env.csrf, **form},
                                  allow_redirects=False)
        assert resp.headers["Location"] == f"/task/1?error={field}", field
    assert await db.task_get(1) == before and len(env.tg.calls) == sent
    assert (await env.web.post("/task/99", data={"csrf": env.csrf, "status": "done"})).status == 404


async def test_title_typed_in_the_web_is_not_overwritten_by_a_late_parse(site):
    env = site
    env.model_down = llm.LlmError("overloaded", permanent=False)
    await env.write(5, WORK, "сделать что-то")
    assert (await db.task_get(1))["parse_state"] == "retry"
    await press_web(env, 1, form="edit", title="Моё название", due="", person="",
                    status="open")
    env.model_down = None
    await tasks.process(env.bot, 1)                      # what the retry loop calls
    assert (await db.task_get(1))["title"] == "Моё название"


async def test_web_and_obsidian_edit_one_task_the_later_wins(site):
    env = site
    await env.write(5, WORK, "отчёт")
    await taskfile.sync_once(env.bot)
    obsidian(env.work, "- [ ] Отчёт 🆔 1", "- [ ] Отчёт для Пети 🆔 1", later=False)
    await press_web(env, 1, form="edit", title="Отчёт для Ани", due="", person="",
                    status="open")
    await taskfile.sync_once(env.bot)
    assert (await db.task_get(1))["title"] == "Отчёт для Ани"   # the web edit is newer
    assert "Отчёт для Ани 🆔 1" in env.work.read_text()


async def test_web_shows_the_bot_down_and_works_when_it_returns(site):
    env = site
    port = env.api.port
    await env.api.close()
    assert (await env.web.get("/tasks")).status == 502
    env.api = TestServer(build_app(env.bot), port=port)
    await env.api.start_server()
    assert (await env.web.get("/tasks")).status == 200


# --- the journal for the wiki (bridge/journal.py) -------------------------------------------
from bridge import journal  # noqa: E402


async def test_task_and_reminder_reach_the_wiki_journal_day_by_day(writing, monkeypatch):
    env = writing
    monkeypatch.setattr(db, "now", lambda: env.now.astimezone(dt.UTC).isoformat(timespec="seconds"))
    env.answers["до пятницы отчёт Руслану"] = {
        "title": "Отчёт Руслану", "due": "2026-11-06", "person": "Руслан", "waiting": False}
    env.answers["в пятницу созвон с Ивановым"] = {
        "title": "Созвон с Ивановым", "date": "2026-11-06", "time": "11:00", "duration_min": None,
        "assumption": None, "clarification": None}
    env.answers["Созвон с Ивановым"] = {"area": "work"}
    await env.write(5, WORK, "до пятницы отчёт Руслану")
    await env.write(6, settings.topic_reminders, "в пятницу созвон с Ивановым")
    assert await journal.write_due() == 0                      # Monday is not over yet

    env.now = MONDAY + dt.timedelta(days=1)
    await env.tap("✅ Готово")
    assert await journal.write_due() == 1
    monday = (env.inbox / "Work/2026-11-02_дела.md").read_text()
    assert "## Новые задачи\n- Отчёт Руслану · срок 06.11.2026 · 👤 Руслан · [сообщение]" in monday
    assert "## Напоминания в календаре\n- Созвон с Ивановым · Пт 6 ноября, 11:00–11:30" in monday
    assert not (env.inbox / "Pers").exists()

    env.now = MONDAY + dt.timedelta(days=2)
    assert await journal.write_due() == 1
    tuesday = (env.inbox / "Work/2026-11-03_дела.md").read_text()
    assert "## Сделано\n- Отчёт Руслану" in tuesday and "Новые задачи" not in tuesday
    assert await vault.write_pending(env.bot) == 0             # the Telegram queue is untouched
    assert monday == (env.inbox / "Work/2026-11-02_дела.md").read_text()   # written once


# --- one calendar for Telegram, the web and Google (bridge/calendar_sync.py) ---------------
from bridge import calendar_sync  # noqa: E402


async def test_reminders_from_telegram_web_and_google_meet_in_one_calendar(site, monkeypatch):
    env = site
    monkeypatch.setattr(db, "now", lambda: env.now.astimezone(dt.UTC).isoformat(timespec="seconds"))
    env.answers["в пятницу созвон с Ивановым"] = {
        "title": "Созвон с Ивановым", "date": "2026-11-06", "time": "11:00", "duration_min": None,
        "assumption": None, "clarification": None}
    env.answers["Созвон с Ивановым"] = {"area": "work"}
    await env.write(60, settings.topic_reminders, "в пятницу созвон с Ивановым")
    telegram_eid = gcal.event_id(GROUP, 60)
    assert [e["title"] for e in await db.events_between("2026-11-06", "2026-11-06")] == ["Созвон с Ивановым"]

    env.answers["Сдать отчёт"] = {"area": "personal"}            # common: the model picks the list
    form = {"csrf": env.csrf, "back": "/calendar?m=2026-11&day=2026-11-06&f=personal", "kind": "reminder", "title": "Сдать отчёт",
            "due": "06.11.2026", "time": "09:30", "duration_min": "60", "area": "work", "person": "Я"}
    resp = await env.web.post("/add", data=form, allow_redirects=False)
    assert resp.headers["Location"] == "/calendar?m=2026-11&day=2026-11-06&f=personal"
    note = env.tg.sent()[-1]
    assert note.message_thread_id == settings.topic_reminders and "(из веба)" in note.text
    note_id = env.tg.next_id                                  # the bot's message in the topic
    web_eid = gcal.event_id(GROUP, note_id)
    assert env.calendar.events[web_eid]["start"]["dateTime"].startswith("2026-11-06T09:30")
    row = await db.reminder_get(GROUP, note_id)
    assert (row["status"], row["area"], row["event_id"]) == ("done", "personal", web_eid)

    env.calendar.add_in_google("lunch1", "Обед с Аней", "2026-11-06T13:00:00+03:00",
                               "2026-11-06T14:00:00+03:00", "2026-11-02T08:00:00Z")
    assert await calendar_sync.sync_once() == 3
    page = (await (await env.web.get("/calendar?m=2026-11&day=2026-11-06&f=all")).text()).split('class="glass dayp"')[1]
    assert page.index("Сдать отчёт") < page.index("Созвон с Ивановым") < page.index("Обед с Аней")
    work = (await (await env.web.get("/calendar?m=2026-11&day=2026-11-06&f=work")).text()).split('class="glass dayp"')[1]
    assert "Созвон с Ивановым" in work and "Сдать отчёт" not in work and "Обед с Аней" not in work

    env.now = MONDAY + dt.timedelta(days=1)                       # the journal for the wiki
    await journal.write_due()
    personal = (env.inbox / "Pers/2026-11-02_дела.md").read_text()
    assert "Сдать отчёт" in personal and "Обед с Аней · Пт 6 ноября, 13:00 · из Google Calendar" in personal
    assert "Созвон с Ивановым" in (env.inbox / "Work/2026-11-02_дела.md").read_text()

    await env.write(61, settings.topic_reminders, "/del",
                    reply_to_message=env.message(note_id, settings.topic_reminders, "x"))
    assert web_eid not in env.calendar.events
    assert "Сдать отчёт" not in await (await env.web.get("/calendar?m=2026-11&day=2026-11-06&f=all")).text()

    resp = await env.web.post("/calendar/event/delete", data={
        "csrf": env.csrf, "id": "lunch1", "back": "/calendar?m=2026-11&day=2026-11-06&f=all"}, allow_redirects=False)
    assert resp.status == 303 and "lunch1" not in env.calendar.events
    assert [e["id"] for e in await db.events_between("2026-11-06", "2026-11-06")] == [telegram_eid]


async def test_google_refusal_takes_the_web_message_back(site):
    env = site
    env.calendar.refuse = gcal.CalendarError("calendar 403: forbidden", permanent=True)
    form = {"csrf": env.csrf, "back": "/calendar?m=2026-11&day=2026-11-06&f=all", "kind": "reminder", "title": "Созвон",
            "due": "06.11.2026", "time": "", "duration_min": "30", "area": "work"}
    resp = await env.web.post("/add", data=form, allow_redirects=False)
    assert resp.headers["Location"] == "/calendar?m=2026-11&day=2026-11-06&f=all&error=calendar"
    note_id = env.tg.next_id
    assert "(из веба)" in env.tg.sent()[-1].text
    assert [c.message_id for c in env.tg.sent(DeleteMessage)] == [note_id]   # taken back
    assert await db.events_between("2026-11-06", "2026-11-06") == []
    assert await db.reminders_unfinished() == []




async def test_today_page_one_click_done_and_move_go_through_the_real_bot(site):
    env = site
    env.answers["отчёт к пятнице"] = {"title": "Отчёт", "due": "2026-11-02", "person": None, "waiting": False}
    env.answers["купить билеты"] = {"title": "Купить билеты", "due": None, "person": "Я", "waiting": False}
    await env.write(5, WORK, "отчёт к пятнице")
    await env.write(6, PERSONAL, "купить билеты")
    page = await (await env.web.get("/")).text()
    assert "Отчёт" in page and "Без срока: 1 →" in page          # due today: in «Сегодня»
    assert "@Я" not in (await (await env.web.get("/tasks")).text())

    tomorrow = (MONDAY.date() + dt.timedelta(days=1)).isoformat()
    resp = await env.web.post("/task/1", data={"csrf": env.csrf, "form": "move", "due": tomorrow,
                                               "back": "/"}, allow_redirects=False)
    assert resp.headers["Location"] == "/"
    assert (await db.task_get(1))["due"] == tomorrow
    assert "Вт 3 ноября" in env.tg.sent(EditMessageText)[-1].text   # the card follows
    await taskfile.sync_once(env.bot)
    assert f"- [ ] Отчёт 📅 {tomorrow} 🆔 1" in env.work.read_text()
    page = await (await env.web.get("/tasks")).text()
    report = next(r for r in page.split('<li class="row')[1:] if 'href="/task/1"' in r)
    assert "→ завтра" not in report                                 # already tomorrow

    await press_web(env, 2, status="done", back="/")
    assert (await db.task_get(2))["status"] == "done"
    assert "Купить билеты" in await (await env.web.get("/tasks?f=archive")).text()
    assert "Купить билеты" not in await (await env.web.get("/")).text()


@pytest.mark.parametrize(("now", "due_field"), [
    (MONDAY, "06.11"),
    (dt.datetime(2026, 12, 19, 9, 0, tzinfo=TZ), "06.11.2026"),
    (dt.datetime(2027, 1, 1, 9, 0, tzinfo=TZ), "06.11.2026"),
])
async def test_quick_add_from_the_calendar_day_lands_on_that_day(site, now, due_field):
    env = site
    env.now = now
    back = "/calendar?m=2026-11&day=2026-11-06&f=all"
    page = await (await env.web.get(back)).text()
    assert f'name="due" class="due" value="{due_field}"' in page
    await env.web.post("/add", data={"csrf": env.csrf, "back": back, "kind": "task", "title": "Слайды",
                                     "due": due_field, "person": "Я", "area": "personal"})
    (task,) = await db.tasks_active("personal")
    assert (task["title"], task["due"], task["person"]) == ("Слайды", "2026-11-06", "Я")
    day = (await (await env.web.get(back)).text()).split('class="glass dayp"')[1]
    assert "Слайды" in day

