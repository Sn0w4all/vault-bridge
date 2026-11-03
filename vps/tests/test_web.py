"""The web service on its own: login, sessions, CSRF, pages. The bot's API is a fake here;
test_e2e.py runs the same pages against the real one."""
import re
import time
from typing import Any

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
        self.app = web.Application()
        self.app.add_routes([
            web.get("/tasks", self.list), web.post("/tasks", self.add),
            web.get("/tasks/{id}", self.one), web.post("/tasks/{id}", self.change),
        ])

    def _key(self, request: web.Request) -> None:
        if request.headers.get("Authorization") != f"Bearer {self.key}":
            raise web.HTTPUnauthorized()

    async def list(self, request: web.Request) -> web.Response:
        self._key(request)
        closed = request.query.get("closed") == "1"
        rows = [t for t in self.tasks.values() if t["area"] == request.query["area"]
                and (t["status"] in ("done", "dropped")) == closed]
        return web.json_response({"today": "2026-11-03", "tasks": rows})

    async def one(self, request: web.Request) -> web.Response:
        self._key(request)
        row = self.tasks.get(int(request.match_info["id"]))
        if row is None:
            raise web.HTTPNotFound()
        return web.json_response({"today": "2026-11-03", "task": row})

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


async def log_in(client: TestClient) -> str:
    resp = await client.post("/login", data={"password": PASSWORD}, allow_redirects=False)
    assert resp.status == 303 and resp.headers["Location"] == "/work"
    page = await (await client.get("/work")).text()
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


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


# --- pages without a session ---------------------------------------------------------------
async def test_every_page_needs_a_login(site):
    for path in ("/", "/work", "/personal", "/archive/work", "/task/1"):
        resp = await site.get(path, allow_redirects=False)
        assert resp.status == 303 and resp.headers["Location"] == "/login", path
    for path in ("/task/1", "/work/new", "/logout"):
        assert (await site.post(path, data={"status": "done"})).status == 403, path
    assert site.api.calls == []
    assert (await site.get("/style.css")).status == 200
    assert (await site.get("/login")).status == 200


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
    page = await site.get("/work")
    assert page.headers["Content-Security-Policy"].startswith("default-src 'none'")
    assert "script-src" not in page.headers["Content-Security-Policy"]
    assert page.headers["X-Frame-Options"] == "DENY"
    assert page.headers["Cache-Control"] == "no-store"
    assert "<script" not in await page.text()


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
    assert (await site.get("/work", allow_redirects=False)).status == 303


# --- CSRF ---------------------------------------------------------------------------------
async def test_post_without_the_token_or_from_another_site_changes_nothing(site):
    csrf = await log_in(site)
    assert (await site.post("/task/1", data={"status": "done"})).status == 403
    assert (await site.post("/task/1", data={"status": "done", "csrf": "forged"})).status == 403
    other = {"Origin": "https://evil.example"}
    resp = await site.post("/task/1", data={"status": "done", "csrf": csrf}, headers=other)
    assert resp.status == 403
    assert (await site.post("/login", data={"password": PASSWORD}, headers=other)).status == 403
    assert site.api.calls == []


async def test_form_from_our_own_page_passes_the_origin_check(site):
    csrf = await log_in(site)
    own = {"Origin": str(site.make_url("")).rstrip("/")}
    resp = await site.post("/task/1", data={"status": "done", "csrf": csrf}, headers=own,
                           allow_redirects=False)
    assert resp.status == 303
    # Under no-referrer a browser sends `Origin: null`, and every form would fail.
    assert (await site.get("/work")).headers["Referrer-Policy"] == "same-origin"


async def test_token_of_one_session_does_not_fit_another(site):
    csrf = await log_in(site)
    site.session.cookie_jar.clear()
    await log_in(site)
    assert (await site.post("/task/1", data={"status": "done", "csrf": csrf})).status == 403


# --- pages --------------------------------------------------------------------------------
async def test_list_shows_sections_and_escapes_titles(site):
    site.api.tasks = {
        1: task(id=1, title="<b>жирный</b> & <script>x</script>", due="2026-11-01"),
        2: task(id=2, title="Сегодня", due="2026-11-03"),
        3: task(id=3, title="Жду ответа", status="waiting", person="Ира <i>"),
        4: task(id=4, title="Когда-нибудь"),
        5: task(id=5, title="Потом", due="2026-11-20"),
        6: task(id=6, title="Личное дело", area="personal"),
        7: task(id=7, title="Закрыто", status="done"),
    }
    await log_in(site)
    page = await (await site.get("/work")).text()
    heads = re.findall(r"<h2>(\S+ [^<]+) <small>(\d+)</small>", page)
    assert heads == [("🔥 Просрочено", "1"), ("📅 Сегодня", "1"), ("⏳ Жду", "1"),
                     ("🗂 Без срока", "1"), ("🗓 Впереди", "1")]
    assert "<script>" not in page and "&lt;script&gt;" in page and "&amp;" in page
    assert "Ира &lt;i&gt;" in page
    assert "Личное дело" not in page and "Закрыто" not in page
    assert 'class="late"' in page and "Вс 1 ноября" in page
    assert 'href="https://t.me/c/777/1001"' in page


async def test_empty_list_says_so(site):
    site.api.tasks = {}
    await log_in(site)
    assert "Открытых задач нет." in await (await site.get("/personal")).text()


async def test_status_button_goes_to_the_bot_and_back_to_the_list(site):
    csrf = await log_in(site)
    resp = await site.post("/task/1", data={"status": "done", "csrf": csrf, "back": "/work"},
                           allow_redirects=False)
    assert resp.status == 303 and resp.headers["Location"] == "/work"
    assert site.api.calls == [("change", "1", {"status": "done"})]


async def test_back_can_only_lead_to_our_own_pages(site):
    csrf = await log_in(site)
    for back in ("https://evil.example", "//evil.example", "/work/../login", "/task/1x", ""):
        resp = await site.post("/task/1", data={"status": "open", "csrf": csrf, "back": back},
                               allow_redirects=False)
        assert resp.headers["Location"] == "/work", back


async def test_new_task_with_waiting_box_and_refused_title(site):
    csrf = await log_in(site)
    form = {"csrf": csrf, "title": "Позвонить", "due": "2026-11-05", "person": "Олег",
            "waiting": "1"}
    resp = await site.post("/personal/new", data=form, allow_redirects=False)
    assert resp.headers["Location"] == "/personal"
    assert site.api.calls[-1] == ("add", "", {"area": "personal", "title": "Позвонить",
                                              "due": "2026-11-05", "person": "Олег",
                                              "status": "waiting"})
    site.api.refuse = "title"
    resp = await site.post("/work/new", data={"csrf": csrf, "title": " "}, allow_redirects=False)
    assert resp.headers["Location"] == "/work?error=title"
    page = await (await site.get("/work?error=title")).text()
    assert views.ERRORS["title"] in page


async def test_unknown_error_code_from_the_bot_does_not_reach_the_page(site):
    csrf = await log_in(site)
    site.api.refuse = "<img src=x>"
    resp = await site.post("/work/new", data={"csrf": csrf, "title": "x"}, allow_redirects=False)
    assert resp.headers["Location"] == "/work?error=bad"
    page = await (await site.get("/work?error=<img src=x>")).text()
    assert "<img" not in page


async def test_edit_page_saves_all_fields(site):
    csrf = await log_in(site)
    page = await (await site.get("/task/1")).text()
    assert 'value="Отчёт"' in page and '<option value="open" selected>' in page
    form = {"csrf": csrf, "form": "edit", "back": "/work", "title": "Отчёт за год",
            "due": "", "person": "Аня", "status": "waiting"}
    resp = await site.post("/task/1", data=form, allow_redirects=False)
    assert resp.headers["Location"] == "/work"
    assert site.api.calls[-1] == ("change", "1", {"title": "Отчёт за год", "due": "",
                                                  "person": "Аня", "status": "waiting"})
    site.api.refuse = "due"
    resp = await site.post("/task/1", data=form, allow_redirects=False)
    assert resp.headers["Location"] == "/task/1?error=due"


async def test_missing_task_and_unknown_list(site):
    csrf = await log_in(site)
    assert (await site.get("/task/99")).status == 404
    assert (await site.post("/task/99", data={"status": "done", "csrf": csrf})).status == 404
    assert (await site.get("/task/abc")).status == 404
    assert (await site.get("/archive/other")).status == 404
    assert (await site.get("/other")).status == 404


async def test_archive_lists_closed_tasks_with_a_way_back(site):
    site.api.tasks = {1: task(status="done", closed_at="2026-11-02T10:00:00+00:00"),
                      2: task(id=2, title="Открытая")}
    await log_in(site)
    page = await (await site.get("/archive/work")).text()
    assert "Отчёт" in page and "Открытая" not in page and "закрыта Пн 2 ноября" in page
    assert 'name="status" value="open"' in page and 'value="/archive/work"' in page


async def test_bot_down_gives_a_page_not_a_crash(site):
    await log_in(site)
    await site.api_server.close()
    resp = await site.get("/work")
    assert resp.status == 502 and "Бот не отвечает" in await resp.text()
    assert resp.headers["Content-Security-Policy"]


async def test_key_the_bot_refuses_is_an_error_page(site):
    await log_in(site)
    site.api.key = "rotated"
    assert (await site.get("/work")).status == 502
