"""The web service on its own: login, sessions, CSRF, pages. The bot's API is a fake here;
test_e2e.py runs the same pages against the real one."""
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from web import views
from web.app import COOKIE, build_app
from web.auth import Sessions, Throttle, check_password, hash_password
from web.config import WebSettings

PASSWORD = "correct horse battery"
HASH = hash_password(PASSWORD, iterations=1000)
SECRET = "s" * 40


def task(**kw: Any) -> dict[str, Any]:
    base = {"id": 1, "area": "work", "title": "Отчёт", "status": "open", "due": None,
            "person": None, "created_at": "2026-11-02T06:00:00+00:00", "closed_at": None,
            "link": "https://t.me/c/777/1001"}
    return base | kw


class FakeBotApi:
    """The bot's task routes, with the key check the real API does."""

    def __init__(self) -> None:
        self.tasks: dict[int, dict[str, Any]] = {1: task()}
        self.calls: list[tuple[str, str, Any]] = []
        self.refuse: str | None = None
        self.key = "webkey"
        self.today = "2026-11-03"
        self.app = web.Application()
        self.app.add_routes([
            web.get("/tasks", self.list), web.post("/tasks", self.add),
            web.get("/tasks/{id}", self.one), web.post("/tasks/{id}", self.change),
            web.get("/calendar", self.calendar), web.post("/reminders", self.reminder),
            web.post("/calendar/events/{id}/delete", self.delete),
        ])
        self.events: list[dict[str, Any]] = []
        self.google_down = False

    def _key(self, request: web.Request) -> None:
        if request.headers.get("Authorization") != f"Bearer {self.key}":
            raise web.HTTPUnauthorized()

    async def list(self, request: web.Request) -> web.Response:
        self._key(request)
        closed = request.query.get("closed") == "1"
        area = request.query["area"]
        rows = [t for t in self.tasks.values() if area in ("all", t["area"])
                and (t["status"] in ("done", "dropped")) == closed]
        return web.json_response({"today": self.today, "tasks": rows})

    async def one(self, request: web.Request) -> web.Response:
        self._key(request)
        row = self.tasks.get(int(request.match_info["id"]))
        if row is None:
            raise web.HTTPNotFound()
        return web.json_response({"today": self.today, "task": row})

    async def add(self, request: web.Request) -> web.Response:
        self._key(request)
        body = await request.json()
        self.calls.append(("add", "", body))
        if self.refuse:
            raise web.HTTPBadRequest(text=self.refuse)
        new = task(id=len(self.tasks) + 1, area=body["area"], title=body["title"],
                   status=body["status"], due=body["due"] or None, person=body["person"] or None)
        self.tasks[new["id"]] = new
        return web.json_response({"task": new})

    async def calendar(self, request: web.Request) -> web.Response:
        self._key(request)
        first, last = request.query["first"], request.query["last"]
        self.calls.append(("calendar", f"{first}..{last}", None))
        tasks = [t for t in self.tasks.values() if t["due"] and first <= t["due"] <= last]
        events = [e for e in self.events if first <= e["start"][:10] <= last]
        return web.json_response({"today": self.today, "tasks": tasks, "events": events})

    async def reminder(self, request: web.Request) -> web.Response:
        self._key(request)
        body = await request.json()
        self.calls.append(("reminder", "", body))
        if self.google_down:
            raise web.HTTPBadGateway(text="calendar")
        if self.refuse:
            raise web.HTTPBadRequest(text=self.refuse)
        return web.json_response({"event": {}})

    async def delete(self, request: web.Request) -> web.Response:
        self._key(request)
        self.calls.append(("delete", request.match_info["id"], None))
        return web.json_response({"ok": True})

    async def change(self, request: web.Request) -> web.Response:
        self._key(request)
        tid = int(request.match_info["id"])
        body = await request.json()
        self.calls.append(("change", str(tid), body))
        if self.refuse:
            raise web.HTTPBadRequest(text=self.refuse)
        if tid not in self.tasks:
            raise web.HTTPNotFound()
        self.tasks[tid] |= body
        return web.json_response({"task": self.tasks[tid]})


@pytest.fixture
async def site():
    api = FakeBotApi()
    api_server = TestServer(api.app)
    await api_server.start_server()
    cfg = WebSettings(password_hash=HASH, secret=SECRET, api_token="webkey",
                      bot_url=str(api_server.make_url("")).rstrip("/"))
    async with TestClient(TestServer(build_app(cfg, secure=False))) as client:
        client.api = api
        client.api_server = api_server
        yield client
    await api_server.close()


# --- password, session, throttle ---------------------------------------------------------
def test_password_hash_round_trip_and_fits_compose():
    stored = hash_password("пароль-123", iterations=1000)
    assert check_password("пароль-123", stored)
    assert not check_password("пароль-124", stored)
    assert "$" not in stored                      # compose would read it as a variable
    assert stored != hash_password("пароль-123", iterations=1000)   # salted
    for broken in ("", "x", "md5:1:a:b", "pbkdf2_sha256:1000:!!:??", "pbkdf2_sha256:a:b:c"):
        assert not check_password("x", broken)


def test_session_expires_and_rejects_tampering():
    s = Sessions(SECRET, HASH, days=30)
    now = 1_800_000_000.0
    cookie = s.issue(now)
    assert s.valid(cookie, now + 29 * 86400)
    assert not s.valid(cookie, now + 31 * 86400)
    expiry, nonce, sig = cookie.split(".")
    assert not s.valid(f"{int(expiry) + 10**6}.{nonce}.{sig}", now)   # longer life, same sig
    assert not s.valid(cookie + "x", now)
    assert not s.valid("", now) and not s.valid("a.b", now) and not s.valid("x.y.z", now)


def test_new_password_or_secret_ends_every_session():
    cookie = Sessions(SECRET, HASH, 30).issue()
    assert not Sessions(SECRET, hash_password("другой", iterations=1000), 30).valid(cookie)
    assert not Sessions("t" * 40, HASH, 30).valid(cookie)


def test_throttle_blocks_after_five_failures_for_the_window():
    t, now = Throttle(), 1000.0
    for i in range(4):
        t.failed(now + i)
    assert t.wait(now + 5) == 0
    t.failed(now + 5)
    assert 0 < t.wait(now + 6) <= Throttle.WINDOW
    assert t.wait(now + Throttle.WINDOW + 6) == 0           # the oldest failures aged out
    t.failed(now)
    t.passed()
    assert t.wait(now) == 0


def test_settings_name_what_is_missing():
    assert set(WebSettings().missing()) == {
        "WEB_PASSWORD_HASH", "WEB_API_TOKEN", "WEB_SECRET (32+ characters)"}
    assert WebSettings(password_hash=HASH, secret=SECRET, api_token="k").missing() == []


async def log_in(client: TestClient) -> str:
    resp = await client.post("/login", data={"password": PASSWORD}, allow_redirects=False)
    assert resp.status == 303 and resp.headers["Location"] == "/"
    page = await (await client.get("/")).text()
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


# The web counts days by its own zone (WebSettings.tz), not by the machine clock: GitHub runs
# on UTC, and from 21:00 to 24:00 UTC the two dates differ.
TODAY = dt.datetime.now(ZoneInfo(WebSettings.model_fields["tz"].default)).date()


def iso(days: int) -> str:
    return (TODAY + dt.timedelta(days=days)).isoformat()


def event(**kw: Any) -> dict[str, Any]:
    base = {"id": "e1", "title": "Созвон", "start": "2026-11-05T11:00+03:00",
            "ends": "2026-11-05T11:30+03:00", "all_day": False, "area": "work",
            "kind": "reminder", "link": "https://t.me/c/777/50"}
    return base | kw


# --- pages without a session ---------------------------------------------------------------
async def test_every_page_needs_a_login(site):
    for path in ("/", "/tasks", "/calendar", "/task/1", "/work"):
        resp = await site.get(path, allow_redirects=False)
        assert resp.status == 303 and resp.headers["Location"] == "/login", path
    for path in ("/task/1", "/add", "/calendar/event/delete", "/logout"):
        assert (await site.post(path, data={"status": "done"})).status == 403, path
    assert site.api.calls == []
    for path in ("/style.css", "/app.js", "/login", "/fonts/onest-cyrillic.woff2"):
        assert (await site.get(path)).status == 200, path


async def test_fonts_are_ours_and_cached_and_nothing_else_is_served(site):
    resp = await site.get("/fonts/unbounded-latin.woff2")
    assert resp.headers["Content-Type"] == "font/woff2" and (await resp.read())[:4] == b"wOF2"
    assert "immutable" in resp.headers["Cache-Control"]
    for bad in ("/fonts/OFL-Onest.txt", "/fonts/..%2Fapp.py", "/fonts/x.woff2"):
        assert (await site.get(bad)).status == 404, bad
    css = await (await site.get("/style.css")).text()
    for name in ("unbounded", "onest", "jetbrainsmono"):
        assert f"/fonts/{name}-cyrillic.woff2" in css and f"/fonts/{name}-latin.woff2" in css


async def test_tab_icon_is_public_and_linked_from_pages(site):
    resp = await site.get("/favicon.svg", allow_redirects=False)
    assert resp.status == 200 and resp.headers["Content-Type"].startswith("image/svg+xml")
    assert "<svg" in await resp.text()
    assert 'rel="icon" type="image/svg+xml" href="/favicon.svg"' in await (await site.get("/login")).text()


async def test_wrong_password_then_lockout_even_for_the_right_one(site, monkeypatch):
    for _ in range(Throttle.LIMIT):
        resp = await site.post("/login", data={"password": "nope"}, allow_redirects=False)
        assert resp.status == 401 and COOKIE not in resp.cookies
    resp = await site.post("/login", data={"password": PASSWORD}, allow_redirects=False)
    assert resp.status == 429 and "Слишком много попыток" in await resp.text()
    later = time.time() + Throttle.WINDOW + 1
    monkeypatch.setattr(time, "time", lambda: later)
    resp = await site.post("/login", data={"password": PASSWORD}, allow_redirects=False)
    assert resp.status == 303


async def test_cookie_flags_and_security_headers(site):
    resp = await site.post("/login", data={"password": PASSWORD}, allow_redirects=False)
    cookie = resp.cookies[COOKIE]
    assert cookie["httponly"] and cookie["samesite"] == "Lax" and cookie["path"] == "/"
    assert int(cookie["max-age"]) == 30 * 86400
    page = await site.get("/")
    csp = page.headers["Content-Security-Policy"]
    assert csp.startswith("default-src 'none'")
    assert "script-src 'self';" in csp and "'unsafe-inline'" not in csp and "font-src 'self'" in csp
    assert page.headers["X-Frame-Options"] == "DENY"
    assert page.headers["Cache-Control"] == "no-store"
    assert '<script src="/app.js" defer></script>' in await page.text()


async def test_production_cookie_is_secure_and_sends_hsts():
    cfg = WebSettings(password_hash=HASH, secret=SECRET, api_token="k", bot_url="http://x")
    async with TestClient(TestServer(build_app(cfg))) as client:
        resp = await client.post("/login", data={"password": PASSWORD}, allow_redirects=False)
        assert resp.cookies[COOKIE]["secure"]
        assert resp.headers["Strict-Transport-Security"].startswith("max-age=")


async def test_logout_removes_the_cookie(site):
    csrf = await log_in(site)
    resp = await site.post("/logout", data={"csrf": csrf}, allow_redirects=False)
    assert resp.headers["Location"] == "/login"
    assert (await site.get("/", allow_redirects=False)).status == 303


# --- CSRF ---------------------------------------------------------------------------------
async def test_post_without_the_token_or_from_another_site_changes_nothing(site):
    csrf = await log_in(site)
    site.api.calls.clear()
    assert (await site.post("/task/1", data={"status": "done"})).status == 403
    assert (await site.post("/task/1", data={"status": "done", "csrf": "forged"})).status == 403
    other = {"Origin": "https://evil.example"}
    resp = await site.post("/task/1", data={"status": "done", "csrf": csrf}, headers=other)
    assert resp.status == 403
    assert (await site.post("/add", data={"title": "x", "csrf": csrf}, headers=other)).status == 403
    assert (await site.post("/login", data={"password": PASSWORD}, headers=other)).status == 403
    assert site.api.calls == []


async def test_form_from_our_own_page_passes_the_origin_check(site):
    csrf = await log_in(site)
    own = {"Origin": str(site.make_url("")).rstrip("/")}
    resp = await site.post("/task/1", data={"status": "done", "csrf": csrf}, headers=own,
                           allow_redirects=False)
    assert resp.status == 303
    # Under no-referrer a browser sends `Origin: null`, and every form would fail.
    assert (await site.get("/")).headers["Referrer-Policy"] == "same-origin"


async def test_token_of_one_session_does_not_fit_another(site):
    csrf = await log_in(site)
    site.session.cookie_jar.clear()
    await log_in(site)
    assert (await site.post("/task/1", data={"status": "done", "csrf": csrf})).status == 403


# --- «Сегодня» ----------------------------------------------------------------------------------
async def test_today_shows_what_matters_now_with_list_colours(site):
    site.api.today = TODAY.isoformat()
    site.api.tasks = {
        1: task(id=1, title="<b>жирный</b> & <script>x</script>", due=iso(-2)),
        2: task(id=2, title="Сегодняшнее", due=iso(0), area="personal"),
        3: task(id=3, title="Жду ответа", status="waiting", person="Ира <i>"),
        4: task(id=4, title="Через три дня", due=iso(3)),
        5: task(id=5, title="Через месяц", due=iso(30)),
        6: task(id=6, title="Без срока 1"), 7: task(id=7, title="Без срока 2", area="personal"),
        8: task(id=8, title="Моя", due=iso(1), person="Я"),
        9: task(id=9, title="За краем полосы", due=iso(7)),
    }
    site.api.events = [event(start=f"{iso(0)}T11:00+03:00"),
                       event(id="g", title="Обед", kind="google", start=f"{iso(0)}T13:00+03:00",
                             area="personal", link=None),
                       event(id="x", title="Через неделю", start=f"{iso(8)}T10:00+03:00")]
    await log_in(site)
    page = await (await site.get("/")).text()
    heads = re.findall(r"<h3>([^<]+)<em>(\d+)</em>", page)
    # One column by time: what is fixed today, what to do today, the week, waiting with no date.
    assert heads == [("события сегодня", "2"), ("Просрочено", "1"), ("Сегодня", "1"), ("Неделя", "2"),
                     ("Без срока", "1")]
    assert "Через месяц" not in page and "Без срока: 2 →" in page
    # The week strip shows today and six days after it, and «Неделя» lists exactly those days.
    assert "За краем полосы" not in page and page.count('class="wd') == 7
    assert "<script>x" not in page and "&lt;script&gt;" in page and "@Ира &lt;i&gt;" in page
    assert "@Я" not in page                                   # the owner is not named
    assert '<li class="row personal open">' in page and '<span class="tag personal">личное</span>' in page
    assert 'class="due late"' in page
    events = page.split("события сегодня")[1].split("Просрочено")[0]
    assert "Созвон" in events and "Обед" in events and "Через неделю" not in page
    # The strip opens «Неделя»: after today's tasks, before the first task of the week.
    week = page.split("<h3>Неделя")[1]
    assert "Сегодняшнее" not in week and week.index('class="week"') < week.index("Моя")
    assert site.api.calls[-1] == ("calendar", f"{iso(0)}..{iso(6)}", None)
    assert f'href="/calendar?m={iso(0)[:7]}&amp;day={iso(0)}&amp;f=all"' in page


async def test_today_with_nothing_keeps_events_and_the_week_strip(site):
    site.api.today = TODAY.isoformat()
    site.api.tasks = {}
    await log_in(site)
    page = await (await site.get("/")).text()
    heads = re.findall(r"<h3>([^<]+)<em>(\d+)</em>", page)
    assert heads == [("события сегодня", "0"), ("Неделя", "0")]
    assert "Событий нет" in page and "На сегодня задач нет." in page
    assert page.index("Событий нет") < page.index("На сегодня задач нет.") < page.index('class="week"')
    assert page.count('class="wd') == 7


async def test_quick_add_makes_a_task_with_me_by_default(site):
    csrf = await log_in(site)
    page = await (await site.get("/")).text()
    assert 'name="person" value="Я"' in page and 'name="kind" value="task" checked' in page
    assert 'type="date"' not in page and 'class="due"' in page
    resp = await site.post("/add", data={"csrf": csrf, "back": "/", "kind": "task", "title": "Отчёт",
                                         "due": "28.12", "person": "Я", "area": "personal"},
                           allow_redirects=False)
    assert resp.headers["Location"] == "/"
    assert site.api.calls[-1] == ("add", "", {"area": "personal", "title": "Отчёт",
                                              "due": f"{views.guess_year(12, TODAY)}-12-28",
                                              "person": "Я", "status": "open"})
    sent = len(site.api.calls)
    resp = await site.post("/add", data={"csrf": csrf, "back": "/tasks?f=work", "title": "x", "due": "31.02"},
                           allow_redirects=False)
    assert resp.headers["Location"] == "/tasks?f=work&error=due" and len(site.api.calls) == sent
    site.api.refuse = "title"
    resp = await site.post("/add", data={"csrf": csrf, "back": "/", "title": " ", "area": "work"},
                           allow_redirects=False)
    assert resp.headers["Location"] == "/?error=title"
    assert views.ERRORS["title"] in await (await site.get("/?error=title")).text()


async def test_quick_add_makes_a_reminder_that_needs_a_date(site):
    csrf = await log_in(site)
    back = "/calendar?m=2026-11&day=2026-11-05&f=work"
    form = {"csrf": csrf, "back": back, "kind": "reminder", "title": "Созвон", "due": "05.11.2026",
            "time": "11:00", "duration_min": "60", "area": "work", "person": "Я"}
    resp = await site.post("/add", data=form, allow_redirects=False)
    assert resp.headers["Location"] == back
    # common, as in Telegram: no list goes to the bot even if the hidden choice is filled
    assert site.api.calls[-1] == ("reminder", "", {"title": "Созвон", "time": "11:00",
                                                   "duration_min": "60", "date": "2026-11-05"})
    sent = len(site.api.calls)
    resp = await site.post("/add", data=form | {"due": ""}, allow_redirects=False)
    assert resp.headers["Location"] == back + "&error=date" and len(site.api.calls) == sent
    site.api.google_down = True
    resp = await site.post("/add", data=form, allow_redirects=False)
    assert resp.headers["Location"] == back + "&error=calendar"
    assert views.ERRORS["calendar"] in await (await site.get(resp.headers["Location"])).text()


# --- rows ------------------------------------------------------------------------------------
async def test_one_click_done_tomorrow_and_the_menu(site):
    csrf = await log_in(site)
    page = await (await site.get("/tasks")).text()
    assert 'name="status" value="done"' in page and 'aria-label="Готово"' in page
    assert '<details class="more">' in page and 'value="waiting"' in page and 'value="dropped"' in page
    resp = await site.post("/task/1", data={"status": "done", "csrf": csrf, "back": "/tasks?f=all"},
                           allow_redirects=False)
    assert resp.headers["Location"] == "/tasks?f=all"
    assert site.api.calls[-1] == ("change", "1", {"status": "done"})
    resp = await site.post("/task/1", data={"form": "move", "due": iso(1), "csrf": csrf, "back": "/"},
                           allow_redirects=False)
    assert resp.headers["Location"] == "/"
    assert site.api.calls[-1] == ("change", "1", {"due": iso(1)})


async def test_back_can_only_lead_to_our_own_pages(site):
    csrf = await log_in(site)
    for back in ("https://evil.example", "//evil.example", "/tasks/../login", "/task/1x", "",
                 "/calendar?m=2026-11&day=2026-11-05&f=work&x=https://evil.example",
                 "/calendar?m=2026-11&day=2026-11-05&f=evil", "/tasks?f=evil"):
        resp = await site.post("/task/1", data={"status": "open", "csrf": csrf, "back": back},
                               allow_redirects=False)
        assert resp.headers["Location"] == "/", back
    for back in ("/", "/tasks?f=archive", "/task/1", "/calendar?m=2026-11&day=2026-11-05&f=personal"):
        resp = await site.post("/task/1", data={"status": "open", "csrf": csrf, "back": back},
                               allow_redirects=False)
        assert resp.headers["Location"] == back


async def test_unknown_error_code_from_the_bot_does_not_reach_the_page(site):
    csrf = await log_in(site)
    site.api.refuse = "<img src=x>"
    resp = await site.post("/add", data={"csrf": csrf, "title": "x", "back": "/"}, allow_redirects=False)
    assert resp.headers["Location"] == "/?error=bad"
    page = await (await site.get("/?error=<img src=x>")).text()
    assert "<img" not in page


# --- «Задачи» ----------------------------------------------------------------------------------
async def test_tasks_page_filters_lists_and_shows_the_archive(site):
    site.api.tasks = {1: task(id=1, title="Рабочая"), 2: task(id=2, title="Личная", area="personal"),
                      3: task(id=3, title="Закрытая", status="done", closed_at="2026-11-01T10:00:00+00:00"),
                      4: task(id=4, title="Убранная", status="dropped", area="personal",
                           closed_at="2026-11-02T10:00:00+00:00")}
    csrf = await log_in(site)
    page = await (await site.get("/tasks")).text()
    assert "Рабочая" in page and "Личная" in page and "Закрытая" not in page
    assert '<span class="tag work">работа</span>' in page
    work = await (await site.get("/tasks?f=work")).text()
    assert "Личная" not in work and '<span class="tag' not in work
    assert 'value="work" checked' in work                  # quick add defaults to the shown list
    archive = await (await site.get("/tasks?f=archive")).text()
    assert archive.index("Убранная") < archive.index("Закрытая")   # last closed first
    assert 'aria-label="Вернуть"' in archive and "закрыта" in archive
    resp = await site.post("/task/3", data={"status": "open", "csrf": csrf, "back": "/tasks?f=archive"},
                           allow_redirects=False)
    assert resp.headers["Location"] == "/tasks?f=archive"
    assert (await site.get("/tasks?f=evil")).status == 404


async def test_old_addresses_lead_to_the_new_ones(site):
    await log_in(site)
    for old, new in (("/work", "/tasks?f=work"), ("/all", "/tasks?f=all"),
                     ("/archive/personal", "/tasks?f=archive"),
                     ("/calendar/day/2026-11-05", "/calendar?m=2026-11&day=2026-11-05&f=all")):
        resp = await site.get(old, allow_redirects=False)
        assert resp.status == 301 and resp.headers["Location"] == new, old
    assert (await site.get("/nowhere", allow_redirects=False)).status == 404


async def test_edit_page_saves_all_fields(site):
    site.api.tasks = {1: task(due="2026-11-05")}
    csrf = await log_in(site)
    page = await (await site.get("/task/1")).text()
    assert 'value="Отчёт"' in page and '<option value="open" selected>' in page
    assert f'value="{views.due_text("2026-11-05", TODAY)}"' in page and 'class="due"' in page
    form = {"csrf": csrf, "form": "edit", "back": "/tasks?f=work", "title": "Отчёт за год",
            "due": "", "person": "Аня", "status": "waiting"}
    resp = await site.post("/task/1", data=form, allow_redirects=False)
    assert resp.headers["Location"] == "/tasks?f=work"
    assert site.api.calls[-1] == ("change", "1", {"title": "Отчёт за год", "person": "Аня",
                                                  "status": "waiting", "due": ""})
    resp = await site.post("/task/1", data=form | {"due": "99.99"}, allow_redirects=False)
    assert resp.headers["Location"] == "/task/1?error=due"
    site.api.refuse = "title"
    resp = await site.post("/task/1", data=form, allow_redirects=False)
    assert resp.headers["Location"] == "/task/1?error=title"


async def test_missing_task(site):
    csrf = await log_in(site)
    assert (await site.get("/task/99")).status == 404
    assert (await site.post("/task/99", data={"status": "done", "csrf": csrf})).status == 404
    assert (await site.get("/task/abc")).status == 404


async def test_bot_down_gives_a_page_not_a_crash(site):
    await log_in(site)
    await site.api_server.close()
    resp = await site.get("/")
    assert resp.status == 502 and "Бот не отвечает" in await resp.text()


async def test_key_the_bot_refuses_is_an_error_page(site):
    await log_in(site)
    site.api.key = "rotated"
    resp = await site.get("/tasks")
    assert resp.status == 502


# --- dates without a year ----------------------------------------------------------------------
@pytest.mark.parametrize("raw,today,expected", [
    ("05.11", "2026-11-03", "2026-11-05"),          # this month: this year
    ("5.12", "2026-11-03", "2026-12-05"),           # later month: this year
    ("15.01", "2026-11-03", "2027-01-15"),          # earlier month: next year
    ("01.11", "2026-11-03", "2026-11-01"),          # this month, day already gone: this year
    ("05.11.2028", "2026-11-03", "2028-11-05"), ("05.11.28", "2026-11-03", "2028-11-05"),
    ("2026-11-05", "2026-11-03", "2026-11-05"), ("5/11", "2026-11-03", "2026-11-05"),
    ("", "2026-11-03", ""),
])
def test_due_without_a_year_gets_the_coming_one(raw, today, expected):
    assert views.parse_due(raw, dt.date.fromisoformat(today)) == expected


@pytest.mark.parametrize("raw", ["31.02", "5.13", "завтра", "1.1.1.1", "2026-02-30"])
def test_due_that_is_not_a_date_is_refused(raw):
    with pytest.raises(ValueError):
        views.parse_due(raw, dt.date(2026, 11, 3))


@pytest.mark.parametrize("iso_day,shown", [("2026-11-05", "05.11"), ("2027-01-15", "15.01"),
                                           ("2027-11-05", "05.11.2027"), ("2026-01-15", "15.01.2026")])
def test_form_shows_the_year_only_where_guessing_would_miss(iso_day, shown):
    today = dt.date(2026, 11, 3)
    assert views.due_text(iso_day, today) == shown
    assert views.parse_due(shown, today) == iso_day


def test_picker_script_guesses_the_year_by_the_same_rule():
    """app.js fills the field itself: its rule must match views.guess_year."""
    js = (Path(views.__file__).parent / "app.js").read_text()
    assert "return month >= t.getMonth() ? t.getFullYear() : t.getFullYear() + 1;" in js
    assert "innerHTML" not in js and "eval(" not in js


# --- «Календарь» -------------------------------------------------------------------------------
async def test_month_and_day_on_one_page_filtered_by_list(site):
    site.api.tasks = {1: task(id=1, title="Отчёт <b>", due="2026-11-05"),
                      2: task(id=2, title="Подарок", area="personal", due="2026-11-05")}
    site.api.events = [event(id="g1", title="Обед", start="2026-11-05T13:00+03:00", kind="google",
                             area="personal", link=None),
                       event(),
                       event(id="g2", title="Праздник", start="2026-11-05", all_day=True, kind="google", link=None),
                       event(id="g3", title="ДР Ани", start="2026-11-12", all_day=True, area="personal",
                             kind="google", link=None)]
    await log_in(site)
    page = await (await site.get("/calendar?m=2026-11&day=2026-11-05")).text()
    assert site.api.calls[-1] == ("calendar", "2026-10-26..2026-12-06", None)
    assert "Ноябрь 2026" in page and "Отчёт &lt;b&gt;" in page and "ДР Ани" in page
    panel = page.split('class="glass dayp"')[1]
    assert panel.index("Праздник") < panel.index("Созвон") < panel.index("Обед") < panel.index("Отчёт")
    assert "11:00 Созвон" in page                           # the cell shows the time
    assert 'href="/calendar?m=2026-11&amp;day=2026-11-12&amp;f=all"' in page
    assert 'href="/calendar?m=2026-12&amp;f=all"' in page    # next month keeps the list
    assert f'name="due" class="due" value="{views.due_text("2026-11-05", TODAY)}"' in page
    work = await (await site.get("/calendar?m=2026-11&day=2026-11-05&f=work")).text()
    assert "Созвон" in work and "Подарок" not in work and "ДР Ани" not in work
    assert 'value="work" checked' in work
    assert (await site.get("/calendar?f=evil")).status == 404
    assert (await site.get("/calendar?day=2026-13-01")).status == 404
    assert "Ноябрь 2026" in await (await site.get("/calendar?m=9999-99&day=2026-11-05")).text()


async def test_events_carry_their_end_so_the_device_can_grey_them_out(site):
    """Past is the device's call (app.js): the server only says when each event ends."""
    site.api.today = TODAY.isoformat()
    site.api.tasks = {1: task(id=1, title="Задача дня", due=iso(0))}
    site.api.events = [event(start=f"{iso(0)}T11:00+03:00", ends=f"{iso(0)}T11:30+03:00"),
                       event(id="d", title="Весь день", start=iso(0), ends=iso(1), all_day=True),
                       event(id="q", title='"><script>', start=f"{iso(0)}T12:00+03:00",
                             ends='"><script>')]
    await log_in(site)
    today = await (await site.get("/")).text()
    events = today.split("события сегодня")[1].split("</ul>")[0]
    assert f'<li class="work" data-end="{iso(0)}T11:30+03:00">' in events
    assert f'data-end="{iso(1)}">' in events
    assert "<script>" not in today and 'data-end="&quot;&gt;&lt;script&gt;"' in today
    assert "past" not in events                              # the server never decides it
    cal = await (await site.get(f"/calendar?m={iso(0)[:7]}&day={iso(0)}")).text()
    panel = cal.split('class="glass dayp"')[1]
    assert f'<li class="row ev work" data-end="{iso(0)}T11:30+03:00">' in panel
    assert panel.count("data-end=") == 3                     # events only, not the task
    month = cal.split('class="glass month"')[1].split('class="glass dayp"')[0]
    assert f'class="lbl work" data-end="{iso(0)}T11:30+03:00">' in month


def test_past_events_follow_the_device_clock_and_zone():
    """app.js: a timed event is past at its end; a whole-day one at the device's local midnight."""
    script = """
const e = window.vbEvents;
const at = (s) => Date.parse(s);
const els = ["2026-11-07T11:30+03:00", "2026-11-08", "garbage"].map((end) => ({
  end, cls: null, getAttribute: () => end, classList: {toggle(name, on) { this.owner.cls = on; }},
}));
els.forEach((x) => { x.classList.owner = x; });
document.querySelectorAll = (sel) => sel === "[data-end]" ? els : [];
e.markPast(at("2026-11-07T19:00Z"));
console.log(JSON.stringify({
  timed: [e.isPast("2026-11-07T11:30+03:00", at("2026-11-07T08:29Z")),
          e.isPast("2026-11-07T11:30+03:00", at("2026-11-07T08:30Z"))],
  day: [e.isPast("2026-11-08", at("2026-11-07T18:59Z")), e.isPast("2026-11-08", at("2026-11-07T19:00Z"))],
  never: [e.isPast("", at("2099-01-01T00:00Z")), e.isPast("завтра", at("2099-01-01T00:00Z"))],
  marked: els.map((x) => x.cls),
}));
"""
    got = json.loads(_node(script, tz="Asia/Almaty"))       # UTC+5: local midnight is 19:00 UTC
    assert got["timed"] == [False, True]
    assert got["day"] == [False, True]
    assert got["never"] == [False, False]
    assert got["marked"] == [True, True, False]


async def test_event_delete_goes_to_the_bot_and_odd_input_goes_nowhere(site):
    site.api.events = [event(start="2026-11-05T11:00+03:00")]
    csrf = await log_in(site)
    page = await (await site.get("/calendar?m=2026-11&day=2026-11-05")).text()
    assert 'action="/calendar/event/delete"' in page and "удалить из календаря" in page
    back = "/calendar?m=2026-11&day=2026-11-05&f=personal"
    form = {"csrf": csrf, "id": "abc_123", "back": back}
    resp = await site.post("/calendar/event/delete", data=form, allow_redirects=False)
    assert resp.headers["Location"] == back
    assert site.api.calls[-1] == ("delete", "abc_123", None)
    bad = await site.post("/calendar/event/delete", data=form | {"id": "../../tasks/1"}, allow_redirects=False)
    assert bad.status == 404
    odd = await site.post("/calendar/event/delete", data=form | {"back": "https://evil"}, allow_redirects=False)
    assert odd.headers["Location"] == "/calendar"


async def test_pages_keep_to_the_csp(site):
    """No inline style, script or handler anywhere: the CSP would block them silently."""
    site.api.events = [event(start=f"{iso(0)}T11:00+03:00")]
    site.api.tasks = {1: task(due=iso(0)), 2: task(id=2, status="done", closed_at="2026-11-01T00:00:00+00:00")}
    await log_in(site)
    for path in ("/", "/tasks", "/tasks?f=archive", "/calendar", "/task/1", "/login", "/?error=due"):
        page = await (await site.get(path)).text()
        assert "style=" not in page and "<style" not in page, path
        assert not re.search(r'<script(?! src="/app\.js" defer>)', page), path
        assert not re.search(r"\son[a-z]+=", page), path


async def test_reminder_mode_shows_a_common_reminder_and_the_name_is_ours(site):
    await log_in(site)
    page = await (await site.get("/")).text()
    assert '<span class="tok rem common"' in page and "● общее" in page
    assert '<b class="lt">T</b><i>//</i><b class="lw">W</b><i>//</i><b class="lh">H</b></a>' in page
    assert "<title>Сегодня · T//W//H</title>" in page and f'title="TWH · версия {views.VERSION}"' in page
    assert f"v{views.VERSION}" in views.login()                          # the login page names the version
    css = await (await site.get("/style.css")).text()
    assert ".add:has(input[value=reminder]:checked) .area" in css   # no list choice for a reminder


async def test_move_to_tomorrow_is_offered_only_when_it_changes_something(site):
    site.api.today = TODAY.isoformat()
    site.api.tasks = {1: task(id=1, title="Сегодня", due=iso(0)), 2: task(id=2, title="Завтрашняя", due=iso(1)),
                      3: task(id=3, title="Закрытая", status="done", due=iso(0),
                           closed_at="2026-11-01T00:00:00+00:00")}
    await log_in(site)
    page = await (await site.get("/tasks")).text()
    rows = {re.search(r'href="/task/(\d+)"', r).group(1): r for r in page.split('<li class="row')[1:]}
    assert "→ завтра" in rows["1"] and "→ завтра" not in rows["2"]
    assert "завтра" in rows["2"]                                  # the due date itself
    archive = await (await site.get("/tasks?f=archive")).text()
    assert "→ завтра" not in archive and 'value="waiting"' not in archive


def _node(script: str, tz: str | None = None) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    js = (Path(views.__file__).parent / "app.js").read_text()
    stub = ("const window = globalThis; const listeners = [];"
            "const document = {addEventListener: () => {}, querySelectorAll: () => []};"
            "globalThis.addEventListener = () => {}; globalThis.setInterval = () => 0;")
    env = {**os.environ, "TZ": tz} if tz else None
    out = subprocess.run([node, "-e", stub + js + script], capture_output=True, text=True, timeout=30, env=env)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def test_picker_dates_in_the_browser_follow_the_server_rules():
    """app.js fills the field itself: its reading, writing and year rule must match views."""
    today = dt.date.today()
    later = 12                                        # never before this month: this year
    earlier = today.month - 1 if today.month > 1 else None
    script = f"""
const d = window.vbDates;
const iso = (x) => x ? `${{x.getFullYear()}}-${{String(x.getMonth()+1).padStart(2,"0")}}-${{String(x.getDate()).padStart(2,"0")}}` : null;
console.log(JSON.stringify({{
  later: iso(d.read("05.{later:02d}")),
  earlier: {f'iso(d.read("05.{earlier:02d}"))' if earlier else 'null'},
  explicit: iso(d.read("05.11.2031")), short: iso(d.read("5/11/31")), isoIn: iso(d.read("2031-11-05")),
  bad: [d.read("31.02"), d.read("5.13"), d.read("завтра")],
  showSame: d.show(new Date({today.year}, {later - 1}, 5)), showOther: d.show(new Date(2031, 10, 5)),
  monday: [1,2,3,4,5,6,7].map((n) => d.nextMonday(new Date(2026, 10, n)).getDate()),
}}));
"""
    got = json.loads(_node(script))
    assert got["later"] == views.parse_due(f"05.{later:02d}", today)
    if earlier:
        assert got["earlier"] == views.parse_due(f"05.{earlier:02d}", today)
    assert got["explicit"] == got["short"] == got["isoIn"] == "2031-11-05"
    assert got["bad"] == [None, None, None]
    assert got["showSame"] == f"05.{later:02d}" and got["showOther"] == "05.11.2031"
    # 1–7 Nov 2026 are Sun…Sat: the coming Monday is the 2nd, then the 9th all week
    assert got["monday"] == [2, 9, 9, 9, 9, 9, 9]


def _group_of(page: str, title: str) -> str:
    """The HTML of one time group, up to the next one."""
    return page.split(f"<h3>{title}<em>")[1].split("<h3>")[0]


async def test_waiting_sits_inside_its_time_group_after_what_to_do(site):
    site.api.today = TODAY.isoformat()
    site.api.tasks = {
        1: task(id=1, title="Сделать сегодня", due=iso(0)),
        2: task(id=2, title="Жду ответа сегодня", status="waiting", due=iso(0), person="Олег"),
        3: task(id=3, title="Жду к пятнице", status="waiting", due=iso(3)),
        4: task(id=4, title="Жду просроченное", status="waiting", due=iso(-1)),
        5: task(id=5, title="Жду когда-нибудь", status="waiting"),
        6: task(id=6, title="Дело без срока"),
    }
    await log_in(site)
    page = await (await site.get("/")).text()
    today = _group_of(page, "Сегодня")
    assert today.index("Сделать сегодня") < today.index('<h4 class="sub">') < today.index("Жду ответа сегодня")
    assert "<em>2</em>" in page.split("<h3>Сегодня")[1][:12]          # both count in the group
    assert "Жду просроченное" in _group_of(page, "Просрочено")
    assert "Жду к пятнице" in _group_of(page, "Неделя")
    assert "Жду когда-нибудь" in _group_of(page, "Без срока")
    assert "Дело без срока" not in page and "Без срока: 1 →" in page    # open ones stay on «Задачи»
    assert "<h3>Жду" not in page                                       # no separate «Жду» any more

    tasks = await (await site.get("/tasks")).text()
    heads = [h for h, _ in re.findall(r"<h3>([^<]+)<em>(\d+)</em>", tasks)]
    assert heads == ["Просрочено", "Сегодня", "Впереди", "Без срока"]
    assert "Жду ответа сегодня" in _group_of(tasks, "Сегодня") and "Жду к пятнице" in _group_of(tasks, "Впереди")
    nodue = _group_of(tasks, "Без срока")
    assert nodue.index("Дело без срока") < nodue.index('<h4 class="sub">') < nodue.index("Жду когда-нибудь")
    assert '<ul class="waiting">' in nodue

