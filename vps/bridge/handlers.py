"""Telegram side: store owner's posts from vault topics into the durable inbox.

Polling runs with handle_as_tasks=False, so the update offset only advances
after a handler returns: a crash mid-handler means Telegram redelivers.
Order inside a handler: download files → write row → react ✍.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import re
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import structlog
from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from bridge import db, llm, publish, reminders, stt, tasks, tg, watch
from bridge.md_render import Entity, entities_to_md, forward_line
from config import VAULT_BLOCKS, settings

log = structlog.get_logger(__name__)
router = Router()

RECEIVED = "✍"
_UNSAFE = re.compile(r"[^\w.\- ]+")


def safe_name(msg_id: int, name: str) -> str:
    base = Path(name).name.strip() or "file"
    return f"{msg_id}_{_UNSAFE.sub('_', base)[:120]}"


def _entities(raw: list[Any] | None) -> list[Entity]:
    return [
        Entity(type=e.type, offset=e.offset, length=e.length, url=e.url, language=e.language)
        for e in raw or []
    ]


def _origin_name(message: Message) -> str | None:
    o = message.forward_origin
    if o is None:
        return None
    for attr in ("sender_user", "sender_chat", "chat"):
        obj = getattr(o, attr, None)
        if obj is not None:
            return getattr(obj, "full_name", None) or getattr(obj, "title", None)
    return getattr(o, "sender_user_name", None)


def render_md(message: Message) -> str:
    body = entities_to_md(message.text or "", _entities(message.entities)) or entities_to_md(
        message.caption or "", _entities(message.caption_entities)
    )
    if message.location:
        lat, lon = message.location.latitude, message.location.longitude
        body += f"\n📍 [{lat:.5f}, {lon:.5f}](https://maps.google.com/?q={lat},{lon})"
    if message.contact:
        c = message.contact
        body += f"\n👤 {c.first_name} {c.last_name or ''} {c.phone_number}".rstrip()
    return forward_line(_origin_name(message)) + body.strip()


def collect_files(message: Message) -> list[dict[str, Any]]:
    """Attachments as file records; status is resolved by the downloader."""
    mid = message.message_id
    found: list[tuple[str, str, int | None]] = []  # (file_id, name, size)
    if message.photo:
        p = message.photo[-1]
        found.append((p.file_id, f"photo_{p.file_unique_id}.jpg", p.file_size))
    if message.document:
        d = message.document
        found.append((d.file_id, d.file_name or f"doc_{d.file_unique_id}", d.file_size))
    if message.video:
        v = message.video
        found.append((v.file_id, v.file_name or f"video_{v.file_unique_id}.mp4", v.file_size))
    if message.audio:
        a = message.audio
        found.append((a.file_id, a.file_name or f"audio_{a.file_unique_id}.mp3", a.file_size))
    if message.voice:
        v = message.voice
        found.append((v.file_id, f"voice_{v.file_unique_id}.ogg", v.file_size))
    if message.video_note:
        v = message.video_note
        found.append((v.file_id, f"circle_{v.file_unique_id}.mp4", v.file_size))
    if message.animation and not message.document:
        a = message.animation
        found.append((a.file_id, a.file_name or f"gif_{a.file_unique_id}.mp4", a.file_size))

    files = []
    for file_id, name, size in found:
        too_big = size is not None and size > settings.max_file_bytes
        files.append(
            {
                "name": safe_name(mid, name),
                "file_id": file_id,
                "size": size,
                "status": "too_big" if too_big else "pending",
            }
        )
    return files


async def download_pending(bot: Bot, files: list[dict[str, Any]]) -> bool:
    """Download every 'pending' file in place. Returns True if any status changed."""
    changed = False
    root = Path(settings.files_dir)
    root.mkdir(parents=True, exist_ok=True)
    for f in files:
        if f["status"] != "pending":
            continue
        dest = root / f["name"]
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            await tg.retry_flood(lambda: bot.download(f["file_id"], destination=tmp))
            tmp.replace(dest)
            f["status"] = "ok"
            changed = True
        except Exception as exc:  # noqa: BLE001 — retried by the background loop
            tmp.unlink(missing_ok=True)
            log.warning("download_failed", name=f["name"], error=str(exc))
    return changed


def _vault_block(message: Message) -> str | None:
    if message.chat.id != settings.group_id:
        return None
    if not message.from_user or message.from_user.id != settings.owner_id:
        return None
    block = settings.block_for_thread(message.message_thread_id)
    return block if block in VAULT_BLOCKS else None


@router.message(Command("ids"))
async def cmd_ids(message: Message) -> None:
    if not message.from_user or message.from_user.id != settings.owner_id:
        return
    await message.reply(
        f"chat_id: <code>{message.chat.id}</code>\n"
        f"message_thread_id: <code>{message.message_thread_id}</code>",
        parse_mode="HTML",
    )


@router.message(Command("del"))
async def cmd_del(message: Message, bot: Bot) -> None:
    """Reply /del to a stored post: drop it from TG and mark deleted for the vault."""
    if _in_reminders_topic(message):
        await reminders.remove(bot, message)
        return
    if _vault_block(message) is None:
        return
    target = message.reply_to_message
    # In forum topics a plain message "replies" to the topic-creation service message.
    if target is None or target.message_id == message.message_thread_id:
        await message.reply("Ответь /del на сообщение, которое нужно удалить.")
        return
    marked = await db.mark_deleted(message.chat.id, target.message_id)
    await tg.delete(bot, message.chat.id, target.message_id)
    await tg.delete(bot, message.chat.id, message.message_id)
    log.info("deleted", msg_id=target.message_id, was_stored=marked)


@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    if not message.from_user or message.from_user.id != settings.owner_id:
        return
    s = await db.stats()
    lines = [f"В очереди: {s['pending']} · всего сообщений: {s['total']}"]
    found = await watch.problems(llm.now_local())
    lines += [f"⚠️ {p}" for p in found] or ["✅ проверки сервера в порядке"]
    await message.reply("\n".join(lines))


@router.message(Command("publish"))
async def cmd_publish(message: Message, bot: Bot) -> None:
    """Send changed notes now; `/publish force` passes the limit after a check of the vault."""
    if not message.from_user or message.from_user.id != settings.owner_id:
        return
    if not settings.publish_notes:
        await message.reply("Отправка заметок с сервера выключена.")
        return
    try:
        stats = await publish.publish_once(bot, force="force" in (message.text or ""))
    except publish.TooManyChanges as exc:
        await message.reply(str(exc))
        return
    await message.reply(f"Заметки: {stats.sent} новых, {stats.edited} правок.")


@router.message(Command("list"))
async def cmd_list(message: Message, bot: Bot) -> None:
    """The whole list, in its own topic."""
    area = _task_area(message)
    if area and not await tasks.send_digest(bot, area, full=True):
        await message.reply("Открытых задач нет.")


@router.callback_query(F.data.startswith(tasks.CALLBACK))
async def on_task_button(query: CallbackQuery, bot: Bot) -> None:
    chat = query.message.chat.id if query.message else None
    if query.from_user.id != settings.owner_id or chat != settings.group_id:
        await query.answer()
        return
    await query.answer(await tasks.press(bot, query.data or ""))


async def _store(message: Message, bot: Bot) -> None:
    block = _vault_block(message)
    if block is None:
        return
    if (message.text or "").startswith("/"):
        return
    md = render_md(message)
    files = collect_files(message)
    if not md and not files:
        return  # service messages, stickers, polls
    await download_pending(bot, files)
    created = message.date.isoformat(timespec="seconds")
    edited = None
    if message.edit_date:  # Bot API: Unix time, unlike message.date
        when = dt.datetime.fromtimestamp(message.edit_date, dt.timezone.utc)
        edited = when.isoformat(timespec="seconds")
    await db.upsert(
        chat_id=message.chat.id,
        msg_id=message.message_id,
        group_key=message.media_group_id or str(message.message_id),
        block=block,
        md=md,
        files=files,
        created_at=created,
        edited_at=edited,
    )
    log.info("stored", block=block, msg_id=message.message_id, files=len(files))
    if message.edit_date is None:
        await tg.react(bot, message.chat.id, message.message_id, RECEIVED)
    # A caption edit re-downloads the file and rebuilds files_json, so the voice is
    # transcribed again: simpler than carrying the old text over, and it is rare.
    if any(stt.is_speech(f) for f in files):
        stt.wake()


_TASKS: set[asyncio.Task[None]] = set()


def _spawn(coro: Coroutine[Any, Any, None]) -> None:
    """Run off the polling loop (handle_as_tasks=False would block updates for ~15 s)."""
    task = asyncio.create_task(coro)
    _TASKS.add(task)

    def _done(t: asyncio.Task[None]) -> None:
        _TASKS.discard(t)
        if not t.cancelled() and t.exception():
            log.warning("background_task_failed", error=repr(t.exception()))

    task.add_done_callback(_done)


def _in_reminders_topic(message: Message) -> bool:
    return bool(
        settings.topic_reminders
        and message.chat.id == settings.group_id
        and message.from_user
        and message.from_user.id == settings.owner_id
        and message.message_thread_id == settings.topic_reminders
    )


def _reply_target(message: Message) -> int | None:
    """The message this one answers, ignoring the forum's implicit topic-start reply."""
    target = message.reply_to_message
    if target is None or target.message_id == message.message_thread_id:
        return None
    return target.message_id


def _task_area(message: Message) -> str | None:
    if message.chat.id != settings.group_id:
        return None
    if not message.from_user or message.from_user.id != settings.owner_id:
        return None
    return settings.area_for_thread(message.message_thread_id)


async def _transcribed(message: Message, bot: Bot) -> list[str]:
    """Voice in a Telegram-only topic: its text, file removed. Failures are answered here."""
    speech = [
        f for f in collect_files(message)
        if f["status"] == "pending" and stt.SPEECH_NAME.search(f["name"])
    ]
    if not speech or not settings.stt_url:
        return []
    chat_id, msg_id, thread = message.chat.id, message.message_id, message.message_thread_id or 0
    await download_pending(bot, speech)
    await tg.react(bot, chat_id, msg_id, RECEIVED)
    texts = []
    for f in speech:
        if f["status"] != "ok":
            continue
        try:
            text = (await stt.transcribe(f["name"])).strip()
        except Exception as exc:  # noqa: BLE001
            log.warning("reminder_stt_failed", msg_id=msg_id, error=repr(exc))
            await stt.send_reply(bot, chat_id, thread, msg_id, "не удалось расшифровать, попробуй ещё раз")
            continue
        finally:
            (Path(settings.files_dir) / f["name"]).unlink(missing_ok=True)
        if text:
            texts.append(text)
        else:
            await stt.send_reply(bot, chat_id, thread, msg_id, "(речь не распознана)")
    return texts


async def _reminder_voice(message: Message, bot: Bot) -> None:
    """Voice in the reminders topic: transcribe, then treat the text like a typed reminder."""
    chat_id, msg_id, thread = message.chat.id, message.message_id, message.message_thread_id or 0
    for text in await _transcribed(message, bot):
        if settings.reminders_ready:
            await reminders.submit(
                bot, chat_id, msg_id, text, voice=True, reply_to=_reply_target(message)
            )
        else:
            await stt.send_reply(bot, chat_id, thread, msg_id, text)


async def _reminder_text(message: Message, bot: Bot) -> None:
    text = (message.text or message.caption or "").strip()
    if not text or text.startswith("/") or not settings.reminders_ready:
        return
    edited = message.edit_date is not None
    if not edited:
        await tg.react(bot, message.chat.id, message.message_id, RECEIVED)
    await reminders.submit(
        bot, message.chat.id, message.message_id, text, voice=False,
        reply_to=None if edited else _reply_target(message),
    )


async def _reminder_message(message: Message, bot: Bot) -> None:
    if message.voice or message.audio or message.video_note:
        await _reminder_voice(message, bot)
    else:
        await _reminder_text(message, bot)


async def _task_voice(message: Message, bot: Bot, area: str) -> None:
    for text in await _transcribed(message, bot):
        task_id = await tasks.accept(area, message.chat.id, message.message_id, text, voice=True)
        await tasks.process(bot, task_id)


async def _task_text(message: Message, bot: Bot, area: str) -> None:
    """Stored before the handler returns, so a crash makes Telegram redeliver, not lose it."""
    text = (message.text or message.caption or "").strip()
    if not text or text.startswith("/"):
        return
    if message.edit_date is None:
        await tg.react(bot, message.chat.id, message.message_id, RECEIVED)
    task_id = await tasks.accept(area, message.chat.id, message.message_id, text, voice=False)
    _spawn(tasks.process(bot, task_id))


@router.message()
async def on_message(message: Message, bot: Bot) -> None:
    if _in_reminders_topic(message):
        _spawn(_reminder_message(message, bot))
        return
    area = _task_area(message)
    if area is None:
        await _store(message, bot)
    elif message.voice or message.audio or message.video_note:
        _spawn(_task_voice(message, bot, area))
    else:
        await _task_text(message, bot, area)


@router.edited_message()
async def on_edited(message: Message, bot: Bot) -> None:
    if _in_reminders_topic(message):
        _spawn(_reminder_text(message, bot))
        return
    area = _task_area(message)
    if area is None:
        await _store(message, bot)
    else:
        await _task_text(message, bot, area)


async def retry_files_once(bot: Bot) -> int:
    """Re-download files that failed earlier. Returns number of rows fixed."""
    fixed = 0
    for row in await db.with_unfinished_files():
        files = row["files"]
        if await download_pending(bot, files):
            await db.set_files(row["chat_id"], row["msg_id"], files)
            fixed += 1
    return fixed
