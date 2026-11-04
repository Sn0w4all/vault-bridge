"""Routes of the web service. It keeps no data: every page asks the bot's API.

Pages: «Сегодня» (/), «Задачи» (/tasks?f=all|work|personal|archive), «Календарь» (/calendar),
the task's page (/task/{id}). One form, /add, makes a task or a reminder. The addresses of the
first version (/work, /archive/work, /calendar/day/…) send the browser to the new ones.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hmac
import re
import ssl
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
import structlog
from aiohttp import web

from web import views
from web.auth import Sessions, Throttle, check_password
from web.config import WebSettings

log = structlog.get_logger(__name__)

HERE = Path(__file__).parent
COOKIE = "vb_session"
PUBLIC = {"/login", "/style.css", "/app.js", "/favicon.ico", "/favicon.svg"}
FONTS = {p.name for p in (HERE / "fonts").glob("*.woff2")}
# Where a form may send the browser back to: our own pages only, in the spelling views use.
_BACK = re.compile(r"^/(|tasks\?f=(all|work|personal|archive)|task/\d+"
                   r"|calendar\?m=\d{4}-\d{2}&day=\d{4}-\d{2}-\d{2}&f=(all|work|personal))$")
CSP = ("default-src 'none'; style-src 'self'; img-src 'self'; font-src 'self'; script-src 'self';"
       " connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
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
            if resp.status == 502 and await resp.text() == "calendar":
                raise BotRefused("calendar")  # Google refused, the bot itself is fine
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
    })
    if "Cache-Control" not in resp.headers:
        resp.headers["Cache-Control"] = "no-store"
    if request.app[_SECURE]:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    if isinstance(resp, web.HTTPException):
        raise resp
    return resp


def _public(path: str) -> bool:
    return path in PUBLIC or path.startswith("/fonts/")


@web.middleware
async def guard(request: web.Request, handler):  # type: ignore[no-untyped-def]
    """Session for every page but the login; for every POST also origin and CSRF token."""
    sessions = request.app[_SESSIONS]
    cookie = request.cookies.get(COOKIE, "")
    logged_in = sessions.valid(cookie)
    request[_SESSION] = cookie if logged_in else ""
    if not _public(request.path) and not logged_in:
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


def _static(name: str, cache: bool = False):  # type: ignore[no-untyped-def]
    async def handler(_: web.Request) -> web.StreamResponse:
        resp = web.FileResponse(HERE / name)
        if cache:
            resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp
    return handler


async def font(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    if name not in FONTS:
        raise web.HTTPNotFound()
    resp = web.FileResponse(HERE / "fonts" / name, headers={"Content-Type": "font/woff2"})
    resp.headers["Cache-Control"] = "public, max-age=2592000, immutable"
    return resp


async def favicon(_: web.Request) -> web.Response:
    return web.Response(status=204)


async def login_page(request: web.Request) -> web.Response:
    if request[_SESSION]:
        raise web.HTTPSeeOther("/")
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
    resp = web.HTTPSeeOther("/")
    resp.set_cookie(COOKIE, app[_SESSIONS].issue(), max_age=app[_SESSIONS].max_age,
                    secure=app[_SECURE], httponly=True, samesite="Lax", path="/")
    raise resp


async def logout(_: web.Request) -> web.Response:
    resp = web.HTTPSeeOther("/login")
    resp.del_cookie(COOKIE, path="/")
    raise resp


def _today(request: web.Request) -> dt.date:
    return dt.datetime.now(ZoneInfo(request.app[_CFG].tz)).date()


def _due(raw: Any, request: web.Request) -> str:
    """The form's «дд.мм» as an ISO date; the year is guessed, see views.parse_due."""
    return views.parse_due(str(raw or ""), _today(request))


def _back(form: Any, fallback: str = "/") -> str:
    back = str(form.get("back", ""))
    return back if _BACK.match(back) else fallback


def _with_error(back: str, code: str) -> str:
    return f"{back}{'&' if '?' in back else '?'}error={code}"


# --- pages ------------------------------------------------------------------------------------
async def today(request: web.Request) -> web.Response:
    day = _today(request)
    tasks = await bot_call(request.app, "GET", "/tasks", area="all")
    week = await bot_call(request.app, "GET", "/calendar", first=day.isoformat(),
                          last=(day + dt.timedelta(days=views.AHEAD_DAYS - 1)).isoformat())
    assert tasks is not None and week is not None
    return _html(views.today_page(tasks, week, _csrf(request), request.query.get("error")))


async def tasks_page(request: web.Request) -> web.Response:
    f = request.query.get("f", "all")
    if f not in views.FILTERS:
        raise web.HTTPNotFound()
    if f == "archive":
        data = await bot_call(request.app, "GET", "/tasks", area="all", closed="1")
        assert data is not None
        data["tasks"].sort(key=lambda t: t["closed_at"] or "", reverse=True)
        data["tasks"] = data["tasks"][:100]
    else:
        data = await bot_call(request.app, "GET", "/tasks", area=f)
        assert data is not None
    return _html(views.tasks_page(f, data, _csrf(request), request.query.get("error")))


def _day_of(raw: str) -> dt.date:
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        raise web.HTTPNotFound() from None


async def calendar_page(request: web.Request) -> web.Response:
    f = request.query.get("f", "all")
    if f not in ("all", *views.AREAS):
        raise web.HTTPNotFound()
    today = _today(request)
    day = _day_of(request.query["day"]) if request.query.get("day") else None
    month = views.month_of(request.query.get("m") or (day and f"{day:%Y-%m}"), today)
    if day is None or (day.year, day.month) != (month.year, month.month):
        day = today if (today.year, today.month) == (month.year, month.month) else month
    first, last = views.grid_bounds(month)
    data = await bot_call(request.app, "GET", "/calendar",
                          first=first.isoformat(), last=last.isoformat())
    assert data is not None
    return _html(views.calendar_page(f, month, day, data, _csrf(request), request.query.get("error")))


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


# --- actions -------------------------------------------------------------------------------------
async def add(request: web.Request) -> web.Response:
    """The quick-add line: a task, or a reminder for the calendar."""
    form = await request.post()
    back = _back(form)
    try:
        due = _due(form.get("due"), request)
    except ValueError:
        raise web.HTTPSeeOther(_with_error(back, "due")) from None
    if form.get("kind") == "reminder" and not due:
        raise web.HTTPSeeOther(_with_error(back, "date"))
    try:
        if form.get("kind") == "reminder":
            # Common, as in Telegram: the bot picks the list itself.
            body = {k: str(form.get(k, "")) for k in ("title", "time", "duration_min")}
            await bot_call(request.app, "POST", "/reminders", body | {"date": due})
        else:
            await bot_call(request.app, "POST", "/tasks", {
                "area": str(form.get("area", "")), "title": str(form.get("title", "")),
                "due": due, "person": str(form.get("person", "")),
                "status": "waiting" if form.get("waiting") else "open"})
    except BotRefused as exc:
        raise web.HTTPSeeOther(_with_error(back, _code(exc))) from None
    raise web.HTTPSeeOther(back)


async def change(request: web.Request) -> web.Response:
    task_id = _task_id(request)
    form = await request.post()
    kind = form.get("form")
    if kind == "edit":
        body = {k: str(form.get(k, "")) for k in ("title", "person", "status")}
        try:
            body["due"] = _due(form.get("due"), request)
        except ValueError:
            raise web.HTTPSeeOther(f"/task/{task_id}?error=due") from None
    elif kind == "move":
        try:
            body = {"due": _due(form.get("due"), request)}
        except ValueError:
            raise web.HTTPSeeOther(_with_error(_back(form), "due")) from None
    else:
        body = {"status": str(form.get("status", ""))}
    try:
        found = await bot_call(request.app, "POST", f"/tasks/{task_id}", body)
    except BotRefused as exc:
        raise web.HTTPSeeOther(f"/task/{task_id}?error={_code(exc)}") from None
    if found is None:
        return _html(views.failure("Такой задачи нет.", _csrf(request)), 404)
    raise web.HTTPSeeOther(_back(form))


async def event_delete(request: web.Request) -> web.Response:
    form = await request.post()
    back = _back(form, "/calendar")
    eid = str(form.get("id", ""))
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,1024}", eid):
        raise web.HTTPNotFound()
    try:
        await bot_call(request.app, "POST", f"/calendar/events/{eid}/delete", {})
    except BotRefused as exc:
        raise web.HTTPSeeOther(_with_error(back, _code(exc))) from None
    raise web.HTTPSeeOther(back)


# --- addresses of the first version ----------------------------------------------------------------
async def old_list(request: web.Request) -> web.Response:
    area = request.match_info["area"]
    if area not in ("all", *views.AREAS):
        raise web.HTTPNotFound()
    raise web.HTTPMovedPermanently(f"/tasks?f={area}")


async def old_archive(_: web.Request) -> web.Response:
    raise web.HTTPMovedPermanently("/tasks?f=archive")


async def old_day(request: web.Request) -> web.Response:
    day = _day_of(request.match_info["day"])
    raise web.HTTPMovedPermanently(views.calendar_url(day.replace(day=1), day, "all"))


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
        web.get("/style.css", _static("style.css")),
        web.get("/app.js", _static("app.js")),
        web.get("/favicon.svg", _static("favicon.svg", cache=True)),
        web.get("/favicon.ico", favicon),
        web.get("/fonts/{name}", font),
        web.get("/login", login_page),
        web.post("/login", login),
        web.post("/logout", logout),
        web.get("/", today),
        web.get("/tasks", tasks_page),
        web.get("/calendar", calendar_page),
        web.get("/task/{id}", task_page),
        web.post("/task/{id}", change),
        web.post("/add", add),
        web.post("/calendar/event/delete", event_delete),
        web.get("/archive/{area}", old_archive),
        web.get("/calendar/day/{day}", old_day),
        web.get("/{area}", old_list),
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
