"""End to end: real dispatcher, routing and SQLite; only the network is fake.

Other test files call handlers directly. These cases feed Telegram updates, in the JSON shape
Telegram sends, through the path production uses, and press the buttons the bot really sent.
That covers what unit tests skip: update types, handler order, redelivery, a restart in the
middle of a job, an upgrade of an existing database, the life of a task over several days.
"""
import asyncio
import datetime as dt
import sqlite3
from collections.abc import AsyncGenerator
from html.parser import HTMLParser
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage, SetMessageReaction
from aiogram.types import Chat, Message, Update

import main
from bridge import db, gcal, handlers, llm, stt, tasks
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
    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}

    async def upsert(self, eid: str, body: dict[str, Any]) -> None:
        self.events[eid] = body

    async def delete(self, eid: str) -> None:
        self.events.pop(eid, None)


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
    monkeypatch.setattr(tasks, "_lock", asyncio.Lock())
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
