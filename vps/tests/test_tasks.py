import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, User, Voice

from bridge import db, handlers, llm, reminders, stt, tasks
from bridge.tasks import card, changes, digest, format_day, keyboard, parse_result
from bridge.tg import html_to_plain
from config import settings

TZ = ZoneInfo("Europe/Moscow")
NOW = dt.datetime(2026, 10, 31, 12, 5, tzinfo=TZ)  # a Saturday
MONDAY = dt.datetime(2026, 11, 2, 9, 0, tzinfo=TZ)
TODAY = NOW.date()
CHAT = -100777
WORK = settings.topic_tasks_work
PERSONAL = settings.topic_tasks_personal
STAMP = dt.datetime(2026, 10, 31, 9, 0, tzinfo=dt.timezone.utc)


def raw(title="Отправить план", due=None, person=None, waiting=False):
    return {"title": title, "due": due, "person": person, "waiting": waiting}


def row(**kw):
    base = {"id": 1, "area": "work", "chat_id": CHAT, "msg_id": 5, "reply_msg_id": 900,
            "text": "t", "voice": False, "title": "Задача", "status": "open", "due": None,
            "person": None}
    return base | kw


def actions(markup):
    return [b.callback_data.split(":")[2] for line in markup.inline_keyboard for b in line]


# --- parse_result -------------------------------------------------------------------------
def test_parse_keeps_valid_fields():
    p = parse_result(raw(due="2026-11-06", person="Женя", waiting=True), "x", TODAY)
    assert p == tasks.Parsed("Отправить план", "2026-11-06", "Женя", True)


def test_parse_task_without_a_date_is_fine():
    p = parse_result(raw(), "x", TODAY)
    assert p.due is None and p.person is None and p.waiting is False


@pytest.mark.parametrize("due", ["2026-10-30", "06.11.2026", "2031-01-01", "", None])
def test_parse_drops_a_doubtful_date(due):
    assert parse_result(raw(due=due), "x", TODAY).due is None


def test_parse_today_is_a_valid_date():
    assert parse_result(raw(due="2026-10-31"), "x", TODAY).due == "2026-10-31"


def test_parse_empty_title_falls_back_to_the_text():
    assert parse_result(raw(title="  "), "купить   молоко\nи хлеб", TODAY).title == "купить молоко и хлеб"
    assert len(parse_result(raw(title="x" * 300), "t", TODAY).title) == tasks.TITLE_LIMIT


def test_parse_waiting_must_be_a_real_true():
    assert parse_result(raw(waiting="да"), "x", TODAY).waiting is False


# --- card and buttons ---------------------------------------------------------------------
def test_card_shows_status_due_and_person():
    assert card(row(), TODAY) == "☐ Задача"
    assert card(row(due="2026-11-06", person="Женя"), TODAY) == "☐ Задача\n📅 Пт 6 ноября · 👤 Женя"
    assert card(row(status="waiting"), TODAY).startswith("⏳")
    assert card(row(status="done"), TODAY).startswith("✅")
    assert card(row(voice=True, text="слова"), TODAY) == "🎙 слова\n\n☐ Задача"


def test_format_day_adds_a_foreign_year():
    assert format_day("2027-01-04", TODAY) == "Пн 4 января 2027"


def test_keyboard_follows_the_status():
    assert actions(keyboard(row())) == ["done", "menu", "wait", "drop"]
    assert actions(keyboard(row(status="waiting"))) == ["done", "menu", "open", "drop"]
    assert actions(keyboard(row(status="done"))) == ["open"]
    assert actions(keyboard(row(status="dropped"))) == ["open"]
    assert actions(keyboard(row(), menu=True)) == ["tomorrow", "monday", "week", "nodate", "back"]


def test_callback_data_fits_telegram_limit():
    long_id = row(id=10**12)
    for menu in (False, True):
        for line in keyboard(long_id, menu).inline_keyboard:
            assert all(len(b.callback_data.encode()) <= 64 for b in line)


@pytest.mark.parametrize("action,today,due", [
    ("tomorrow", TODAY, "2026-11-01"),
    ("week", TODAY, "2026-11-07"),
    ("monday", TODAY, "2026-11-02"),         # from Saturday
    ("monday", MONDAY.date(), "2026-11-09"), # from Monday: the next one
    ("nodate", TODAY, None),
])
def test_due_buttons(action, today, due):
    assert changes(action, today) == {"due": due}


# --- flow with fakes ----------------------------------------------------------------------
@pytest.fixture
async def env(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()
    monkeypatch.setattr(llm, "now_local", lambda: NOW)
    parse = AsyncMock(return_value=raw(due="2026-11-06"))
    monkeypatch.setattr(llm, "parse_task", parse)
    bot = AsyncMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900))
    return SimpleNamespace(parse=parse, bot=bot)


def reactions(bot):
    return [c.kwargs["reaction"][0].emoji for c in bot.set_message_reaction.await_args_list]


async def add(env, text="t", msg_id=5, area="work", voice=False):
    task_id = await tasks.accept(area, CHAT, msg_id, text, voice=voice)
    await tasks.process(env.bot, task_id)
    return task_id


async def test_new_task_gets_a_card_in_its_own_topic(env):
    task_id = await add(env, "до пятницы отправить план", area="personal")

    args, kwargs = env.bot.send_message.await_args
    assert args[1] == "☐ Отправить план\n📅 Пт 6 ноября"
    assert kwargs["message_thread_id"] == PERSONAL
    assert kwargs["reply_parameters"].message_id == 5
    assert actions(kwargs["reply_markup"]) == ["done", "menu", "wait", "drop"]
    t = await db.task_get(task_id)
    assert t["area"] == "personal" and t["due"] == "2026-11-06" and t["reply_msg_id"] == 900
    assert t["parse_state"] == "done" and reactions(env.bot) == ["👌"]


async def test_waiting_is_set_from_the_text(env):
    env.parse.return_value = raw(title="Презентация от Жени", person="Женя", waiting=True)
    t = await db.task_get(await add(env))
    assert t["status"] == "waiting" and t["person"] == "Женя"


async def test_edit_updates_the_same_task_and_card(env):
    first = await add(env, "v1")
    env.parse.return_value = raw(title="Новый текст", due="2026-11-07")
    second = await add(env, "v2")

    assert first == second
    env.bot.send_message.assert_awaited_once()
    assert env.bot.edit_message_text.await_args.kwargs["message_id"] == 900
    t = await db.task_get(first)
    assert t["title"] == "Новый текст" and t["due"] == "2026-11-07" and t["text"] == "v2"


async def test_edit_keeps_a_closed_status_and_a_date_set_by_hand(env):
    task_id = await add(env)
    await tasks.press(env.bot, f"task:{task_id}:week")
    await tasks.press(env.bot, f"task:{task_id}:done")
    env.parse.return_value = raw(title="Уточнил текст", waiting=True)
    await add(env, "v2")

    t = await db.task_get(task_id)
    assert t["status"] == "done" and t["due"] == "2026-11-07" and t["title"] == "Уточнил текст"


async def test_transient_failure_shows_the_raw_task_and_parses_later(env, monkeypatch):
    env.parse.side_effect = llm.LlmError("anthropic 529")
    task_id = await add(env, "отправить  план до пятницы")

    t = await db.task_get(task_id)
    assert t["parse_state"] == "retry" and t["title"] == "отправить план до пятницы"
    assert env.bot.send_message.await_args.args[1] == "☐ отправить план до пятницы"
    assert reactions(env.bot) == ["👀"]

    env.parse.side_effect = None
    monkeypatch.setattr(tasks, "_retry_wait", lambda row: 0.0)
    assert await tasks.retry_once(env.bot) == 1
    t = await db.task_get(task_id)
    assert t["parse_state"] == "done" and t["title"] == "Отправить план"
    env.bot.send_message.assert_awaited_once()
    assert "Отправить план" in env.bot.edit_message_text.await_args.args[0]
    assert await tasks.retry_once(env.bot) == 0


async def test_retry_waits_for_its_backoff(env):
    env.parse.side_effect = llm.LlmError("anthropic 529")
    await add(env)
    assert await tasks.retry_once(env.bot) == 0


async def test_permanent_failure_keeps_the_task_usable(env):
    env.parse.side_effect = llm.LlmError("anthropic 401", permanent=True)
    task_id = await add(env, "купить молоко")

    t = await db.task_get(task_id)
    assert t["parse_state"] == "failed" and t["status"] == "open" and t["title"] == "купить молоко"
    assert reactions(env.bot) == ["🤷"]
    assert await db.tasks_unparsed() == []
    assert [r["id"] for r in await db.tasks_active("work")] == [task_id]


async def test_retries_stop_after_the_limit(env, monkeypatch):
    env.parse.side_effect = llm.LlmError("anthropic 529")
    task_id = await add(env)
    monkeypatch.setattr(tasks, "_retry_wait", lambda row: 0.0)
    for _ in range(tasks.MAX_ATTEMPTS - 1):
        await tasks.retry_once(env.bot)
    assert (await db.task_get(task_id))["parse_state"] == "failed"
    assert await tasks.retry_once(env.bot) == 0


async def test_crash_before_parsing_is_picked_up(env, monkeypatch):
    task_id = await tasks.accept("work", CHAT, 5, "t", voice=False)
    monkeypatch.setattr(tasks, "_retry_wait", lambda row: 0.0)
    assert await tasks.retry_once(env.bot) == 1
    assert (await db.task_get(task_id))["parse_state"] == "done"


async def test_telegram_trouble_does_not_undo_the_task(env):
    env.bot.send_message.side_effect = RuntimeError("telegram down")
    task_id = await add(env)
    assert (await db.task_get(task_id))["parse_state"] == "done"


async def test_deleted_card_is_posted_again(env):
    task_id = await add(env)
    env.bot.edit_message_text.side_effect = TelegramBadRequest(
        EditMessageText(text="x"), "message to edit not found"
    )
    env.bot.send_message.return_value = SimpleNamespace(message_id=901)
    await tasks.press(env.bot, f"task:{task_id}:done")
    assert env.bot.send_message.await_count == 2
    assert (await db.task_get(task_id))["reply_msg_id"] == 901


async def test_pressing_the_same_button_twice_is_harmless(env):
    task_id = await add(env)
    env.bot.edit_message_text.side_effect = TelegramBadRequest(
        EditMessageText(text="x"), "message is not modified"
    )
    assert await tasks.press(env.bot, f"task:{task_id}:done") == "Готово"
    env.bot.send_message.assert_awaited_once()


# --- buttons ------------------------------------------------------------------------------
async def test_done_closes_and_return_reopens(env):
    task_id = await add(env)
    assert await tasks.press(env.bot, f"task:{task_id}:done") == "Готово"
    t = await db.task_get(task_id)
    assert t["status"] == "done" and t["closed_at"]
    assert await db.tasks_active("work") == []
    assert actions(env.bot.edit_message_text.await_args.kwargs["reply_markup"]) == ["open"]

    await tasks.press(env.bot, f"task:{task_id}:open")
    t = await db.task_get(task_id)
    assert t["status"] == "open" and t["closed_at"] is None


async def test_drop_and_wait(env):
    task_id = await add(env)
    await tasks.press(env.bot, f"task:{task_id}:wait")
    assert (await db.task_get(task_id))["status"] == "waiting"
    await tasks.press(env.bot, f"task:{task_id}:drop")
    assert (await db.task_get(task_id))["status"] == "dropped"


async def test_menu_changes_only_the_buttons(env):
    task_id = await add(env)
    assert await tasks.press(env.bot, f"task:{task_id}:menu") == ""
    kwargs = env.bot.edit_message_text.await_args.kwargs
    assert "tomorrow" in actions(kwargs["reply_markup"])

    await tasks.press(env.bot, f"task:{task_id}:tomorrow")
    t = await db.task_get(task_id)
    assert t["due"] == "2026-11-01" and t["status"] == "open"
    assert "done" in actions(env.bot.edit_message_text.await_args.kwargs["reply_markup"])


@pytest.mark.parametrize("data", ["task:", "task:x:done", "task:1", "task:1:hack", "task:1:2:3"])
async def test_bad_button_data_changes_nothing(env, data):
    task_id = await add(env)
    env.bot.edit_message_text.reset_mock()
    assert await tasks.press(env.bot, data) == ""
    env.bot.edit_message_text.assert_not_awaited()
    assert (await db.task_get(task_id))["status"] == "open"


async def test_button_of_a_missing_task(env):
    assert await tasks.press(env.bot, "task:99:done") == "Задача не найдена"


# --- digest -------------------------------------------------------------------------------
def test_digest_sections_and_links():
    rows = [
        row(id=1, title="Просрочка", due="2026-10-30"),
        row(id=2, title="Сегодня", due="2026-10-31", msg_id=6, reply_msg_id=901),
        row(id=3, title="Жду", status="waiting", person="Женя"),
        row(id=4, title="Когда-нибудь"),
        row(id=5, title="Потом", due="2026-11-20"),
    ]
    text = digest("work", rows, TODAY)
    assert text.startswith("📋 <b>Работа</b> · Сб 31 октября\n")
    assert '<a href="https://t.me/c/777/900">Просрочка</a> (Пт 30 октября)' in text
    assert '<a href="https://t.me/c/777/901">Сегодня</a>\n' in text
    assert "Жду</a> (Женя)" in text
    assert text.index("🔥") < text.index("📅") < text.index("⏳") < text.index("🗂")
    assert "Потом" not in text and "Впереди со сроком: 1" in text


def test_full_digest_lists_later_tasks():
    text = digest("work", [row(title="Потом", due="2026-11-20")], TODAY, full=True)
    assert "🗓 Впереди" in text and "Потом" in text and "Впереди со сроком" not in text


def test_digest_is_silent_without_anything_to_do():
    assert digest("work", [], TODAY) is None
    assert digest("work", [row(due="2026-11-20")], TODAY) is None


def test_digest_escapes_titles_and_cuts_long_sections():
    assert "a &lt;b&gt;" in digest("personal", [row(title="a <b>")], TODAY)
    text = digest("work", [row(id=i) for i in range(8)], TODAY)
    assert text.count("•") == tasks.UNDATED_LINES and "…и ещё 3" in text


def test_digest_line_without_a_telegram_message_has_no_link():
    text = digest("work", [row(chat_id=None, msg_id=None, reply_msg_id=None)], TODAY)
    assert "• Задача" in text and "href" not in text


def test_longest_digest_fits_a_telegram_message():
    title = "я" * tasks.TITLE_LIMIT
    rows = [row(id=i, title=title, due="2026-10-30", person="Ж" * 40) for i in range(30)]
    rows += [row(id=40 + i, title=title, status="waiting", person="Ж" * 40) for i in range(30)]
    rows += [row(id=80 + i, title=title, due="2026-10-31") for i in range(30)]
    rows += [row(id=120 + i, title=title) for i in range(30)]
    rows += [row(id=160 + i, title=title, due="2026-11-20") for i in range(30)]
    text = digest("work", rows, TODAY, full=True)
    assert len(html_to_plain(text)) < 4096
    assert text.count("…и ещё") == 5           # every section says what it left out


async def test_active_tasks_are_sorted_by_due_date(env):
    for mid, due in ((1, None), (2, "2026-11-10"), (3, "2026-11-02")):
        env.parse.return_value = raw(due=due)
        await add(env, msg_id=mid)
    assert [t["due"] for t in await db.tasks_active("work")] == ["2026-11-02", "2026-11-10", None]


async def test_digest_runs_once_a_day_per_list(env, monkeypatch):
    monkeypatch.setattr(llm, "now_local", lambda: MONDAY)
    env.parse.return_value = raw(due="2026-11-02")
    await add(env, msg_id=1, area="work")
    await add(env, msg_id=2, area="personal")
    env.bot.send_message.reset_mock()

    await tasks.digest_once(env.bot)
    threads = [c.kwargs["message_thread_id"] for c in env.bot.send_message.await_args_list]
    assert threads == [WORK, PERSONAL]
    await tasks.digest_once(env.bot)
    assert env.bot.send_message.await_count == 2


async def test_digest_waits_for_its_hour(env, monkeypatch):
    monkeypatch.setattr(llm, "now_local", lambda: MONDAY.replace(hour=7))
    await add(env, msg_id=1)
    env.bot.send_message.reset_mock()
    await tasks.digest_once(env.bot)
    env.bot.send_message.assert_not_awaited()


async def test_work_list_skips_the_weekend(env):
    env.parse.return_value = raw()
    await add(env, msg_id=1, area="work")
    await add(env, msg_id=2, area="personal")
    env.bot.send_message.reset_mock()
    await tasks.digest_once(env.bot)
    threads = [c.kwargs["message_thread_id"] for c in env.bot.send_message.await_args_list]
    assert threads == [PERSONAL]


async def test_failed_digest_is_tried_again(env, monkeypatch):
    monkeypatch.setattr(llm, "now_local", lambda: MONDAY)
    env.parse.return_value = raw()
    await add(env, msg_id=1)
    env.bot.send_message.side_effect = RuntimeError("telegram down")
    with pytest.raises(RuntimeError):
        await tasks.digest_once(env.bot)
    assert await db.kv_get("digest:work") is None
    env.bot.send_message.side_effect = None
    await tasks.digest_once(env.bot)
    assert await db.kv_get("digest:work") == "2026-11-02"


async def test_loop_survives_errors(env, monkeypatch):
    sleep = AsyncMock(side_effect=[None, None, RuntimeError("stop")])
    monkeypatch.setattr(tasks.asyncio, "sleep", sleep)
    retry, day = AsyncMock(side_effect=RuntimeError("db")), AsyncMock()
    retry.__name__, day.__name__ = "retry_once", "digest_once"
    monkeypatch.setattr(tasks, "retry_once", retry)
    monkeypatch.setattr(tasks, "digest_once", day)
    with pytest.raises(RuntimeError, match="stop"):
        await tasks.tasks_loop(env.bot)
    assert retry.await_count == 2 and day.await_count == 2


async def test_loop_is_off_without_topics(env, monkeypatch):
    monkeypatch.setattr(settings, "topic_tasks_work", 0)
    monkeypatch.setattr(settings, "topic_tasks_personal", 0)
    await asyncio.wait_for(tasks.tasks_loop(env.bot), 1)


# --- handlers wiring ----------------------------------------------------------------------
def msg(msg_id=5, thread=WORK, edited=False, user=None, **kw):
    return Message(
        message_id=msg_id, date=STAMP, chat=Chat(id=CHAT, type="supergroup"),
        from_user=User(id=user or settings.owner_id, is_bot=False, first_name="a"),
        message_thread_id=thread, edit_date=int(STAMP.timestamp()) if edited else None, **kw,
    )


def voice_msg(**kw):
    return msg(voice=Voice(file_id="f", file_unique_id="u", duration=3, file_size=10), **kw)


def query(data, user=None, in_group=True):
    return CallbackQuery(
        id="1", chat_instance="c", data=data,
        from_user=User(id=user or settings.owner_id, is_bot=False, first_name="a"),
        message=msg(msg_id=900) if in_group else None,
    )


async def tap(q, bot):
    answers = []

    async def answer(text=None, **kw):
        answers.append(text)

    object.__setattr__(q, "answer", answer)
    await handlers.on_task_button(q, bot)
    return answers


async def drain():
    while handlers._TASKS:
        await asyncio.gather(*handlers._TASKS, return_exceptions=True)
        await asyncio.sleep(0)


@pytest.fixture
async def wired(env, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "files_dir", str(tmp_path))
    monkeypatch.setattr(settings, "stt_url", "http://stt")

    async def fake_download(bot, files):
        for f in files:
            (tmp_path / f["name"]).write_bytes(b"x")
            f["status"] = "ok"

    monkeypatch.setattr(handlers, "download_pending", fake_download)
    env.tmp = tmp_path
    return env


@pytest.mark.parametrize("thread,area", [(WORK, "work"), (PERSONAL, "personal")])
async def test_text_goes_to_its_list_and_never_to_the_inbox(wired, thread, area):
    await handlers.on_message(msg(thread=thread, text="отправить план"), wired.bot)
    await drain()
    assert [t["area"] for t in await db.tasks_active(area)] == [area]
    assert await db.pending() == []
    assert reactions(wired.bot) == ["✍", "👌"]


async def test_task_is_stored_before_the_handler_returns(wired):
    await handlers.on_message(msg(text="отправить план"), wired.bot)
    assert len(await db.tasks_active("work")) == 1      # before the background parse runs
    await drain()


async def test_lists_do_not_mix(wired):
    await handlers.on_message(msg(msg_id=1, text="рабочая"), wired.bot)
    await handlers.on_message(msg(msg_id=2, thread=PERSONAL, text="личная"), wired.bot)
    await drain()
    assert [t["text"] for t in await db.tasks_active("work")] == ["рабочая"]
    assert [t["text"] for t in await db.tasks_active("personal")] == ["личная"]


async def test_a_stranger_cannot_add_a_task(wired):
    await handlers.on_message(msg(user=999, text="чужая"), wired.bot)
    await drain()
    assert await db.tasks_active("work") == []


async def test_vault_topic_and_reminders_are_unaffected(wired, monkeypatch):
    submit = AsyncMock()
    monkeypatch.setattr(reminders, "submit", submit)
    await handlers.on_message(msg(msg_id=1, thread=settings.topic_work, text="заметка"), wired.bot)
    await handlers.on_message(msg(msg_id=2, thread=settings.topic_reminders, text="завтра"), wired.bot)
    await drain()
    assert [r["md"] for r in await db.pending()] == ["заметка"]
    submit.assert_awaited_once()
    assert await db.tasks_active("work") == []


async def test_photo_caption_counts_as_text(wired):
    photo = [PhotoSize(file_id="p", file_unique_id="u", width=1, height=1)]
    await handlers.on_message(msg(photo=photo, caption="разобрать счёт"), wired.bot)
    await drain()
    assert (await db.tasks_active("work"))[0]["text"] == "разобрать счёт"


@pytest.mark.parametrize("text", ["/status", "   "])
async def test_commands_and_blank_text_are_ignored(wired, text):
    await handlers.on_message(msg(text=text), wired.bot)
    await drain()
    assert await db.tasks_active("work") == []


async def test_edit_updates_the_task_without_a_new_receipt(wired):
    await handlers.on_message(msg(text="было"), wired.bot)
    await drain()
    wired.bot.set_message_reaction.reset_mock()
    await handlers.on_edited(msg(text="стало", edited=True), wired.bot)
    await drain()
    (t,) = await db.tasks_active("work")
    assert t["text"] == "стало"
    assert reactions(wired.bot) == ["👌"]


async def test_voice_becomes_a_task_and_the_file_is_removed(wired, monkeypatch):
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value=" спросить у ашарена "))
    await handlers.on_message(voice_msg(), wired.bot)
    await drain()
    (t,) = await db.tasks_active("work")
    assert t["text"] == "спросить у ашарена" and t["voice"] is True
    assert list(wired.tmp.glob("5_voice_*")) == []
    assert wired.bot.send_message.await_args.args[1].startswith("🎙 спросить у ашарена\n\n☐ ")


async def test_voice_that_failed_says_so(wired, monkeypatch):
    monkeypatch.setattr(stt, "transcribe", AsyncMock(side_effect=stt.SttError("down")))
    await handlers.on_message(voice_msg(), wired.bot)
    await drain()
    assert await db.tasks_active("work") == []
    assert "не удалось расшифровать" in wired.bot.send_message.await_args.args[1]


async def test_list_command_posts_the_whole_list(wired):
    await handlers.on_message(msg(text="отправить план"), wired.bot)
    await drain()
    wired.bot.send_message.reset_mock()
    await handlers.cmd_list(msg(msg_id=6, text="/list"), wired.bot)
    sent = wired.bot.send_message.await_args.kwargs
    assert sent["message_thread_id"] == WORK and "Отправить план" in sent["text"]


async def test_list_command_outside_a_task_topic_is_ignored(wired):
    await handlers.cmd_list(msg(thread=settings.topic_work, text="/list"), wired.bot)
    wired.bot.send_message.assert_not_awaited()


async def test_owner_button_closes_the_task(wired):
    await handlers.on_message(msg(text="отправить план"), wired.bot)
    await drain()
    (t,) = await db.tasks_active("work")
    assert await tap(query(f"task:{t['id']}:done"), wired.bot) == ["Готово"]
    assert await db.tasks_active("work") == []


async def test_a_stranger_cannot_press_a_button(wired):
    await handlers.on_message(msg(text="отправить план"), wired.bot)
    await drain()
    (t,) = await db.tasks_active("work")
    assert await tap(query(f"task:{t['id']}:done", user=999), wired.bot) == [None]
    assert len(await db.tasks_active("work")) == 1


async def test_button_outside_the_group_is_ignored(wired):
    await handlers.on_message(msg(text="отправить план"), wired.bot)
    await drain()
    (t,) = await db.tasks_active("work")
    assert await tap(query(f"task:{t['id']}:done", in_group=False), wired.bot) == [None]
    assert len(await db.tasks_active("work")) == 1
