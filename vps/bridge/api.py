"""Localhost HTTP API used by the Mac sync (reached through an SSH tunnel).

All routes require ``Authorization: Bearer <API_TOKEN>``.
  GET  /health
  GET  /pending                 → {"records": [...]}
  GET  /files/{name}            → raw file
  POST /ack    {"items": [{"chat_id", "msg_id", "version"}]} → {"acked": n}
  POST /send   {"block", "html"} → {"msg_id"}
  POST /edit   {"msg_id", "html"} → {"ok": true} | 404 if gone from Telegram
  POST /delete {"msg_id"}       → {"ok": true}
  POST /notify {"text"}         → {"msg_id"}   (tech topic, plain text)
  GET  /published               → {"notes": {path: {block, hash, msg_ids}}}
  POST /published {"notes": …}  → {"saved": n} (moves the record of sent notes)
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hmac
from pathlib import Path

import structlog
from aiogram import Bot
from aiohttp import web

from bridge import db, tg
from config import settings

log = structlog.get_logger(__name__)

IN_VAULT = "👌"
_BOT = web.AppKey("bot", Bot)
_BG: set[asyncio.Task[None]] = set()


@web.middleware
async def _auth(request: web.Request, handler):  # type: ignore[no-untyped-def]
    given = request.headers.get("Authorization", "").removeprefix("Bearer ")
    if not hmac.compare_digest(given.encode(), settings.api_token.encode()):
        raise web.HTTPUnauthorized()
    return await handler(request)


async def _vault_lag_min() -> int:
    oldest = await db.oldest_undelivered()
    if oldest is None:
        return 0
    age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(oldest)
    return int(age.total_seconds() // 60)


async def health(_: web.Request) -> web.Response:
    body = {"ok": True, **(await db.stats())}
    if settings.vault_dir:  # /pending is empty now, so this is the only sign of a stuck write
        body["vault_lag_min"] = await _vault_lag_min()
    return web.json_response(body)


async def pending(_: web.Request) -> web.Response:
    # The bot writes the vault itself: a Mac left running must not become a second writer.
    records = [] if settings.vault_dir else await db.pending()
    for r in records:
        r["link"] = tg.message_link(r["chat_id"], r["msg_id"])
        for f in r["files"]:
            f.pop("file_id", None)
    return web.json_response({"records": records})


async def files(request: web.Request) -> web.StreamResponse:
    name = Path(request.match_info["name"]).name
    path = Path(settings.files_dir) / name
    if not path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(path)


async def _react_all(bot: Bot, done: list[tuple[int, int]]) -> None:
    for chat_id, msg_id in done:
        await tg.react(bot, chat_id, msg_id, IN_VAULT)
        await asyncio.sleep(0.3)


async def ack(request: web.Request) -> web.Response:
    body = await request.json()
    items = [(int(i["chat_id"]), int(i["msg_id"]), int(i["version"])) for i in body["items"]]
    done = await db.ack(items)
    # Receipts are cosmetic: answer the Mac now, react in the background.
    task = asyncio.create_task(_react_all(request.app[_BOT], done))
    _BG.add(task)
    task.add_done_callback(_BG.discard)
    return web.json_response({"acked": len(done)})


async def send(request: web.Request) -> web.Response:
    body = await request.json()
    thread = settings.topics.get(body["block"])
    if not thread:
        raise web.HTTPBadRequest(text=f"unknown block {body['block']!r}")
    msg_id = await tg.send_html(request.app[_BOT], settings.group_id, thread, body["html"])
    return web.json_response({"msg_id": msg_id})


async def edit(request: web.Request) -> web.Response:
    body = await request.json()
    try:
        await tg.edit_html(request.app[_BOT], settings.group_id, int(body["msg_id"]), body["html"])
    except tg.NotFound:
        raise web.HTTPNotFound() from None
    return web.json_response({"ok": True})


async def delete(request: web.Request) -> web.Response:
    body = await request.json()
    await tg.delete(request.app[_BOT], settings.group_id, int(body["msg_id"]))
    return web.json_response({"ok": True})


async def notify(request: web.Request) -> web.Response:
    body = await request.json()
    bot = request.app[_BOT]
    text = str(body["text"])[:4000]
    msg = await tg.retry_flood(
        lambda: bot.send_message(
            chat_id=settings.group_id, message_thread_id=settings.topic_tech, text=text
        )
    )
    return web.json_response({"msg_id": msg.message_id})


async def published_get(_: web.Request) -> web.Response:
    return web.json_response({"notes": await db.published_all()})


async def published_post(request: web.Request) -> web.Response:
    notes = (await request.json())["notes"]
    for path, n in notes.items():
        await db.published_save(path, n["block"], n["hash"], [int(i) for i in n["msg_ids"]])
    return web.json_response({"saved": len(notes)})


def build_app(bot: Bot) -> web.Application:
    app = web.Application(middlewares=[_auth], client_max_size=4 * 1024 * 1024)
    app[_BOT] = bot
    app.add_routes(
        [
            web.get("/health", health),
            web.get("/pending", pending),
            web.get("/files/{name}", files),
            web.post("/ack", ack),
            web.post("/send", send),
            web.post("/edit", edit),
            web.post("/delete", delete),
            web.post("/notify", notify),
            web.get("/published", published_get),
            web.post("/published", published_post),
        ]
    )
    return app
