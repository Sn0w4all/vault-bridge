"""Entrypoint: aiogram long-polling + localhost API + file-retry loop in one loop."""
from __future__ import annotations

import asyncio

import structlog
from aiogram import Bot, Dispatcher
from aiohttp import web

import logging_setup
from bridge import db
from bridge.api import build_app
from bridge.calendar_sync import calendar_loop
from bridge.cleanup import cleanup_loop
from bridge.handlers import retry_files_once, router
from bridge.journal import journal_loop
from bridge.publish import publish_loop
from bridge.reminders import reminders_loop
from bridge.stt import stt_loop
from bridge.taskfile import taskfile_loop
from bridge.tasks import tasks_loop
from bridge.vault import vault_loop
from bridge.watch import watch_loop
from config import settings

log = structlog.get_logger(__name__)

# Telegram sends only these, so a new handler type must be added here too.
ALLOWED_UPDATES = ["message", "edited_message", "callback_query"]


async def _file_retry_loop(bot: Bot) -> None:
    while True:
        await asyncio.sleep(settings.file_retry_interval_sec)
        try:
            fixed = await retry_files_once(bot)
            if fixed:
                log.info("files_recovered", rows=fixed)
        except Exception as exc:  # noqa: BLE001
            log.warning("file_retry_failed", error=str(exc))


async def main() -> None:
    logging_setup.configure()
    db.configure(settings.db_path)
    await db.init_db()

    bot = Bot(token=settings.telegram_bot_token)
    runner = web.AppRunner(build_app(bot))
    await runner.setup()
    await web.TCPSite(runner, settings.api_host, settings.api_port).start()
    retry_task = asyncio.create_task(_file_retry_loop(bot))
    stt_task = asyncio.create_task(stt_loop(bot))
    reminders_task = asyncio.create_task(reminders_loop(bot))
    tasks_task = asyncio.create_task(tasks_loop(bot))
    taskfile_task = asyncio.create_task(taskfile_loop(bot))
    publish_task = asyncio.create_task(publish_loop(bot))
    watch_task = asyncio.create_task(watch_loop(bot))
    vault_task = asyncio.create_task(vault_loop(bot))
    cleanup_task = asyncio.create_task(cleanup_loop())
    journal_task = asyncio.create_task(journal_loop())
    calendar_task = asyncio.create_task(calendar_loop())

    dp = Dispatcher()
    dp.include_router(router)

    log.info(
        "starting", group=settings.group_id, topics=settings.topics,
        reminders=settings.topic_reminders, tasks=settings.task_topics,
        stt=bool(settings.stt_url), calendar=settings.reminders_ready,
        vault=bool(settings.vault_dir), publish=settings.publish_notes,
        task_files=settings.task_files, journal=settings.task_journal,
    )
    try:
        # Never drop pending updates: messages sent while we were down must be stored.
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(
            bot,
            handle_as_tasks=False,
            allowed_updates=ALLOWED_UPDATES,
        )
    finally:
        retry_task.cancel()
        stt_task.cancel()
        reminders_task.cancel()
        tasks_task.cancel()
        taskfile_task.cancel()
        publish_task.cancel()
        watch_task.cancel()
        vault_task.cancel()
        cleanup_task.cancel()
        journal_task.cancel()
        calendar_task.cancel()
        await runner.cleanup()
        await bot.session.close()
        log.info("stopped")


if __name__ == "__main__":
    asyncio.run(main())
