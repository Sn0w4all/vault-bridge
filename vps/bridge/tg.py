"""Thin wrappers over Bot API calls: flood-wait retry and HTML fallback."""
from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Awaitable, Callable
from typing import TypeVar

import structlog
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import LinkPreviewOptions, ReactionTypeEmoji

from config import settings

log = structlog.get_logger(__name__)

T = TypeVar("T")

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
_TAG = re.compile(r"<[^>]+>")


class NotFound(Exception):
    """The target message no longer exists in Telegram."""


async def retry_flood(fn: Callable[[], Awaitable[T]], attempts: int = 4) -> T:
    """Call ``fn``, sleeping through Telegram flood-wait responses."""
    for i in range(attempts):
        try:
            return await fn()
        except TelegramRetryAfter as exc:
            if i == attempts - 1:
                raise
            log.warning("flood_wait", seconds=exc.retry_after)
            await asyncio.sleep(exc.retry_after + 1)
    raise AssertionError("unreachable")


def html_to_plain(text: str) -> str:
    return html.unescape(_TAG.sub("", text))


def _is_parse_error(exc: TelegramBadRequest) -> bool:
    return "can't parse entities" in exc.message.lower()


async def send_html(bot: Bot, chat_id: int, thread_id: int, text: str) -> int:
    async def _send(body: str, mode: str | None) -> int:
        msg = await retry_flood(
            lambda: bot.send_message(
                chat_id=chat_id,
                message_thread_id=thread_id,
                text=body,
                parse_mode=mode,
                link_preview_options=_NO_PREVIEW,
            )
        )
        return msg.message_id

    try:
        return await _send(text, "HTML")
    except TelegramBadRequest as exc:
        if not _is_parse_error(exc):
            raise
        log.warning("html_rejected_sending_plain", error=exc.message)
        return await _send(html_to_plain(text), None)


async def edit_html(bot: Bot, chat_id: int, msg_id: int, text: str) -> None:
    async def _edit(body: str, mode: str | None) -> None:
        await retry_flood(
            lambda: bot.edit_message_text(
                chat_id=chat_id,
                message_id=msg_id,
                text=body,
                parse_mode=mode,
                link_preview_options=_NO_PREVIEW,
            )
        )

    try:
        await _edit(text, "HTML")
    except TelegramBadRequest as exc:
        m = exc.message.lower()
        if "message is not modified" in m:
            return
        if "message to edit not found" in m or "message can't be edited" in m:
            raise NotFound from exc
        if not _is_parse_error(exc):
            raise
        try:
            await _edit(html_to_plain(text), None)
        except TelegramBadRequest as exc2:
            if "message is not modified" not in exc2.message.lower():
                raise


def message_link(chat_id: int, msg_id: int) -> str:
    internal = str(chat_id).removeprefix("-100")
    return f"https://t.me/c/{internal}/{msg_id}"


async def notify(bot: Bot, text: str) -> int:
    """A plain message to the tech topic: reports and alerts."""
    msg = await retry_flood(lambda: bot.send_message(
        chat_id=settings.group_id, message_thread_id=settings.topic_tech, text=text[:4000]
    ))
    return msg.message_id


async def delete(bot: Bot, chat_id: int, msg_id: int) -> None:
    try:
        await retry_flood(lambda: bot.delete_message(chat_id=chat_id, message_id=msg_id))
    except TelegramBadRequest as exc:
        log.info("delete_skipped", msg_id=msg_id, error=exc.message)


async def react(bot: Bot, chat_id: int, msg_id: int, emoji: str) -> None:
    """Best-effort receipt reaction; never fails the caller."""
    try:
        await retry_flood(
            lambda: bot.set_message_reaction(
                chat_id=chat_id, message_id=msg_id, reaction=[ReactionTypeEmoji(emoji=emoji)]
            )
        )
    except Exception as exc:  # noqa: BLE001
        log.info("reaction_failed", msg_id=msg_id, error=str(exc))
