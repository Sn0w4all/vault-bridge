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

The web service (tracker step В) has its own key, WEB_API_TOKEN, which opens only these:
  GET  /tasks?area=work[&closed=1] → {"today", "tasks": [...]}  (closed = the archive)
  GET  /tasks/{id}                 → {"today", "task"} | 404
  POST /tasks       {"area", "title", "due"?, "person"?, "status"?} → {"task"}
  POST /tasks/{id}  {"title"?, "due"?, "person"?, "status"?}       → {"task"} | 404
  GET  /calendar?first=YYYY-MM-DD&last=YYYY-MM-DD → {"today", "tasks", "events"}
  POST /reminders   {"title", "date", "time"?, "duration_min"?, "area"?} → {"event"}
  POST /calendar/events/{id}/delete → {"ok": true}
`area=all` in GET /tasks gives both lists. A bad field gives 400 with its name, a calendar
that Google refused gives 502.
"""
from __future__ import annotations

import asyncio
import datetime
import hmac
from pathlib import Path
from typing import Any

import structlog
from aiogram import Bot
from aiohttp import web

from bridge import calendar_sync, db, gcal, llm, tasks, tg, watch
from config import settings

log = structlog.get_logger(__name__)

IN_VAULT = "👌"
_BOT = web.AppKey("bot", Bot)
_BG: set[asyncio.Task[None]] = set()


def _is_tasks(path: str) -> bool:
    """The routes the web's key opens: tasks, the calendar and reminders."""
    return any(path == p or path.startswith(p + "/") for p in ("/tasks", "/calendar", "/reminders"))


@web.middleware
async def _auth(request: web.Request, handler):  # type: ignore[no-untyped-def]
    given = request.headers.get("Authorization", "").removeprefix("Bearer ").encode()
    full = hmac.compare_digest(given, settings.api_token.encode())
    web_key = settings.web_api_token.encode()
    tasks_only = bool(web_key) and hmac.compare_digest(given, web_key)
    if not (full or (tasks_only and _is_tasks(request.path))):
        raise web.HTTPUnauthorized()
    return await handler(request)


async def health(_: web.Request) -> web.Response:
    body = {"ok": True, **(await db.stats())}
    if settings.vault_dir:  # /pending is empty now, so this is the only sign of a stuck write
        body["vault_lag_min"] = await watch.vault_lag_min()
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
    return web.json_response({"msg_id": await tg.notify(request.app[_BOT], str(body["text"]))})


async def published_get(_: web.Request) -> web.Response:
    return web.json_response({"notes": await db.published_all()})


async def published_post(request: web.Request) -> web.Response:
    notes = (await request.json())["notes"]
    for path, n in notes.items():
        await db.published_save(path, n["block"], n["hash"], [int(i) for i in n["msg_ids"]])
    return web.json_response({"saved": len(notes)})


def _task_json(row: dict[str, Any]) -> dict[str, Any]:
    target = row["reply_msg_id"] or row["msg_id"]
    link = tg.message_link(row["chat_id"], target) if target and row["chat_id"] else None
    keep = ("id", "area", "title", "status", "due", "person", "created_at", "closed_at")
    return {k: row[k] for k in keep} | {"link": link}


async def _form(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="json") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="json")
    return body


async def tasks_list(request: web.Request) -> web.Response:
    area = request.query.get("area", "")
    if area not in (*tasks.AREAS, "all"):
        raise web.HTTPBadRequest(text="area")
    closed = request.query.get("closed") == "1"
    rows = []
    for one in tasks.AREAS if area == "all" else (area,):
        rows += await (db.tasks_closed(one) if closed else db.tasks_active(one))
    return web.json_response({"today": llm.now_local().date().isoformat(),
                              "tasks": [_task_json(r) for r in rows]})


def _task_id(request: web.Request) -> int:
    try:
        return int(request.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound() from None


async def tasks_one(request: web.Request) -> web.Response:
    row = await db.task_get(_task_id(request))
    if row is None:
        raise web.HTTPNotFound()
    return web.json_response({"today": llm.now_local().date().isoformat(),
                              "task": _task_json(row)})


async def tasks_add(request: web.Request) -> web.Response:
    body = await _form(request)
    form = {k: body[k] for k in ("title", "due", "person", "status") if k in body}
    try:
        row = await tasks.add(request.app[_BOT], str(body.get("area", "")), form)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    return web.json_response({"task": _task_json(row)})


async def tasks_change(request: web.Request) -> web.Response:
    task_id = _task_id(request)
    body = await _form(request)
    form = {k: body[k] for k in ("title", "due", "person", "status") if k in body}
    try:
        row = await tasks.change(request.app[_BOT], task_id, form)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    if row is None:
        raise web.HTTPNotFound()
    return web.json_response({"task": _task_json(row)})


def _event_json(row: dict[str, Any]) -> dict[str, Any]:
    link = tg.message_link(row["r_chat"], row["r_msg"]) if row.get("r_chat") else row.get("link")
    return {"id": row["id"], "title": row["title"], "start": row["start"], "ends": row["ends"],
            "all_day": bool(row["all_day"]), "area": row["area"] or "personal",
            "kind": "reminder" if row.get("r_chat") else "google", "link": link}


def _day(raw: str) -> str:
    try:
        return datetime.date.fromisoformat(raw).isoformat()
    except ValueError:
        raise web.HTTPBadRequest(text="date") from None


async def calendar_get(request: web.Request) -> web.Response:
    first, last = _day(request.query.get("first", "")), _day(request.query.get("last", ""))
    if first > last:
        raise web.HTTPBadRequest(text="date")
    return web.json_response({
        "today": llm.now_local().date().isoformat(),
        "tasks": [_task_json(r) for r in await db.tasks_due_between(first, last)],
        "events": [_event_json(r) for r in await db.events_between(first, last)],
    })


async def reminder_add(request: web.Request) -> web.Response:
    body = await _form(request)
    try:
        event = await calendar_sync.add_reminder(request.app[_BOT], body)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    except gcal.CalendarError as exc:
        log.warning("reminder_web_failed", error=str(exc)[:200])
        raise web.HTTPBadGateway(text="calendar") from None
    return web.json_response({"event": event})


async def event_delete(request: web.Request) -> web.Response:
    try:
        await calendar_sync.delete_event(request.app[_BOT], request.match_info["id"])
    except gcal.CalendarError as exc:
        log.warning("calendar_delete_failed", error=str(exc)[:200])
        raise web.HTTPBadGateway(text="calendar") from None
    return web.json_response({"ok": True})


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
            web.get("/tasks", tasks_list),
            web.post("/tasks", tasks_add),
            web.get("/tasks/{id}", tasks_one),
            web.post("/tasks/{id}", tasks_change),
            web.get("/calendar", calendar_get),
            web.post("/reminders", reminder_add),
            web.post("/calendar/events/{id}/delete", event_delete),
        ]
    )
    return app
