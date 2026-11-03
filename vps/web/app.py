"""Routes of the web service. It keeps no data: every page asks the bot's API."""
from __future__ import annotations

import asyncio
import datetime as dt
import hmac
import re
import ssl
import time
from pathlib import Path
from typing import Any

import aiohttp
import structlog
from aiohttp import web

from web import views
from web.auth import Sessions, Throttle, check_password
from web.config import WebSettings

log = structlog.get_logger(__name__)

COOKIE = "vb_session"
PUBLIC = {"/login", "/style.css", "/favicon.ico", "/favicon.svg"}
# Where a form may send the browser back to: our own pages only, never a full address.
_BACK = re.compile(r"^/(work|personal|archive/(work|personal)|task/\d+)$")
CSP = ("default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
       "frame-ancestors 'none'; base-uri 'none'")
CERT_CHECK_SEC = 3600

_CFG = web.AppKey("cfg", WebSettings)
_SESSIONS = web.AppKey("sessions", Sessions)
_THROTTLE = web.AppKey("throttle", Throttle)
_CLIENT = web.AppKey("client", aiohttp.ClientSession)
_SECURE = web.AppKey("secure", bool)
_SESSION = web.RequestKey("session", str)


class BotDown(Exception):
    pass


class BotRefused(Exception):
    """The bot answered 400: the text names the bad field."""


async def bot_call(app: web.Application, method: str, path: str,
                   body: dict[str, Any] | None = None, **query: str) -> dict[str, Any] | None:
    """The bot's answer, None for 404."""
    cfg = app[_CFG]
    try:
        async with app[_CLIENT].request(
            method, cfg.bot_url + path, json=body, params=query or None,
            headers={"Authorization": f"Bearer {cfg.api_token}"},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status == 404:
                return None
            if resp.status == 400:
                raise BotRefused(await resp.text())
            if resp.status != 200:
                raise BotDown(f"HTTP {resp.status}")
            return await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise BotDown(repr(exc)) from exc


def _code(exc: BotRefused) -> str:
    """Only a known field name goes into the address."""
    return str(exc) if str(exc) in views.ERRORS else "bad"


def _html(text: str, status: int = 200) -> web.Response:
    return web.Response(text=text, status=status, content_type="text/html")


def _csrf(request: web.Request) -> str:
    return request.app[_SESSIONS].csrf(request.get(_SESSION, ""))


@web.middleware
async def headers(request: web.Request, handler):  # type: ignore[no-untyped-def]
    try:
        resp = await handler(request)
    except BotDown as exc:
        log.warning("web_bot_down", error=str(exc)[:200])
        resp = _html(views.failure("Бот не отвечает. Попробуйте через минуту."), 502)
    except web.HTTPException as exc:
        resp = exc
    resp.headers.update({
        "Content-Security-Policy": CSP,
        "X-Content-Type-Options": "nosniff",
        # Not no-referrer: under it browsers send `Origin: null` with forms, and the origin
        # check below refuses them. Links to Telegram carry rel=noreferrer instead.
        "Referrer-Policy": "same-origin",
        "X-Frame-Options": "DENY",
        "Cache-Control": "no-store",
    })
    if request.app[_SECURE]:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    if isinstance(resp, web.HTTPException):
        raise resp
    return resp


@web.middleware
async def guard(request: web.Request, handler):  # type: ignore[no-untyped-def]
    """Session for every page but the login; for every POST also origin and CSRF token."""
    sessions = request.app[_SESSIONS]
    cookie = request.cookies.get(COOKIE, "")
    logged_in = sessions.valid(cookie)
    request[_SESSION] = cookie if logged_in else ""
    if request.path not in PUBLIC and not logged_in:
        if request.method == "GET":
            raise web.HTTPSeeOther("/login")
        raise web.HTTPForbidden()
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and origin != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden()
        if request.path != "/login":
            form = await request.post()
            if not hmac.compare_digest(
                str(form.get("csrf", "")), sessions.csrf(cookie)
            ):
                raise web.HTTPForbidden()
    return await handler(request)


async def style(_: web.Request) -> web.Response:
    return web.FileResponse(Path(__file__).with_name("style.css"))


async def favicon(_: web.Request) -> web.Response:
    return web.Response(status=204)


async def favicon_svg(_: web.Request) -> web.Response:
    return web.FileResponse(Path(__file__).with_name("favicon.svg"))


async def login_page(request: web.Request) -> web.Response:
    if request[_SESSION]:
        raise web.HTTPSeeOther("/work")
    return _html(views.login())


async def login(request: web.Request) -> web.Response:
    app, now = request.app, time.time()
    wait = app[_THROTTLE].wait(now)
    if wait:
        return _html(views.login(wait=wait), 429)
    password = str((await request.post()).get("password", ""))
    if not await asyncio.to_thread(check_password, password, app[_CFG].password_hash):
        app[_THROTTLE].failed(now)
        log.warning("web_login_failed", ip=request.remote)
        return _html(views.login(error="password"), 401)
    app[_THROTTLE].passed()
    log.info("web_login", ip=request.remote)
    resp = web.HTTPSeeOther("/work")
    resp.set_cookie(COOKIE, app[_SESSIONS].issue(), max_age=app[_SESSIONS].max_age,
                    secure=app[_SECURE], httponly=True, samesite="Lax", path="/")
    raise resp


async def logout(_: web.Request) -> web.Response:
    resp = web.HTTPSeeOther("/login")
    resp.del_cookie(COOKIE, path="/")
    raise resp


async def home(_: web.Request) -> web.Response:
    raise web.HTTPSeeOther("/work")


def _area(request: web.Request) -> str:
    area = request.match_info["area"]
    if area not in views.AREAS:
        raise web.HTTPNotFound()
    return area


async def task_list(request: web.Request) -> web.Response:
    area = _area(request)
    data = await bot_call(request.app, "GET", "/tasks", area=area)
    assert data is not None
    return _html(views.task_list(area, data, _csrf(request), request.query.get("error")))


async def archive(request: web.Request) -> web.Response:
    area = _area(request)
    data = await bot_call(request.app, "GET", "/tasks", area=area, closed="1")
    assert data is not None
    return _html(views.archive(area, data, _csrf(request)))


async def add(request: web.Request) -> web.Response:
    area = _area(request)
    form = await request.post()
    body = {"area": area, "title": form.get("title", ""), "due": form.get("due", ""),
            "person": form.get("person", ""),
            "status": "waiting" if form.get("waiting") else "open"}
    try:
        await bot_call(request.app, "POST", "/tasks", body)
    except BotRefused as exc:
        raise web.HTTPSeeOther(f"/{area}?error={_code(exc)}") from None
    raise web.HTTPSeeOther(f"/{area}")


def _task_id(request: web.Request) -> int:
    try:
        return int(request.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound() from None


async def task_page(request: web.Request) -> web.Response:
    data = await bot_call(request.app, "GET", f"/tasks/{_task_id(request)}")
    if data is None:
        return _html(views.failure("Такой задачи нет.", _csrf(request)), 404)
    today = dt.date.fromisoformat(data["today"])
    return _html(views.edit(data["task"], today, _csrf(request), request.query.get("error")))


async def change(request: web.Request) -> web.Response:
    task_id = _task_id(request)
    form = await request.post()
    if form.get("form") == "edit":
        body = {k: str(form.get(k, "")) for k in ("title", "due", "person", "status")}
    else:
        body = {"status": str(form.get("status", ""))}
    try:
        found = await bot_call(request.app, "POST", f"/tasks/{task_id}", body)
    except BotRefused as exc:
        raise web.HTTPSeeOther(f"/task/{task_id}?error={_code(exc)}") from None
    if found is None:
        return _html(views.failure("Такой задачи нет.", _csrf(request)), 404)
    back = str(form.get("back", ""))
    raise web.HTTPSeeOther(back if _BACK.match(back) else "/work")


async def _client(app: web.Application):  # type: ignore[no-untyped-def]
    app[_CLIENT] = aiohttp.ClientSession()
    yield
    await app[_CLIENT].close()


def build_app(cfg: WebSettings, secure: bool = True) -> web.Application:
    app = web.Application(middlewares=[headers, guard], client_max_size=64 * 1024)
    app[_CFG] = cfg
    app[_SESSIONS] = Sessions(cfg.secret, cfg.password_hash, cfg.session_days)
    app[_THROTTLE] = Throttle()
    app[_SECURE] = secure
    app.cleanup_ctx.append(_client)
    app.add_routes([
        web.get("/style.css", style),
        web.get("/favicon.ico", favicon),
        web.get("/favicon.svg", favicon_svg),
        web.get("/login", login_page),
        web.post("/login", login),
        web.post("/logout", logout),
        web.get("/", home),
        web.get("/archive/{area}", archive),
        web.get("/task/{id}", task_page),
        web.post("/task/{id}", change),
        web.get("/{area}", task_list),
        web.post("/{area}/new", add),
    ])
    return app


def tls_context(cert_dir: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(f"{cert_dir}/fullchain.pem", f"{cert_dir}/privkey.pem")
    return ctx


async def _reload_cert(ctx: ssl.SSLContext, cert_dir: str) -> None:
    """A renewed certificate serves new connections; the old ones finish on the old one."""
    chain = Path(cert_dir) / "fullchain.pem"
    seen = chain.stat().st_mtime
    while True:
        await asyncio.sleep(CERT_CHECK_SEC)
        try:
            mtime = chain.stat().st_mtime
            if mtime != seen:
                ctx.load_cert_chain(chain, Path(cert_dir) / "privkey.pem")
                seen = mtime
                log.info("web_cert_reloaded")
        except (OSError, ssl.SSLError) as exc:
            log.warning("web_cert_reload_failed", error=repr(exc))


async def serve(cfg: WebSettings) -> None:
    ctx = tls_context(cfg.cert_dir)
    runner = web.AppRunner(build_app(cfg), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, cfg.host, cfg.port, ssl_context=ctx).start()
    log.info("web_started", port=cfg.port)
    try:
        await _reload_cert(ctx, cfg.cert_dir)
    finally:
        await runner.cleanup()
