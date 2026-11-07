"""HTML of the pages: dark «neon glass» look, three sections — Сегодня, Задачи, Календарь.
Every value from a task or an event is escaped: titles come from Telegram, files and Google.

Every button is a form, so the pages work without JavaScript; app.js only makes them nicer
(a date picker, actions without a page reload). Icons are inline SVG whose accent parts take
their colour from style.css, because the CSP allows no style attributes.
"""
from __future__ import annotations

import calendar as cal
import datetime as dt
import re
from html import escape
from typing import Any

AREAS = {"work": "Работа", "personal": "Личное"}
FILTERS = {"all": "Все", **AREAS, "archive": "Архив"}
STATUS = {"open": "Открыта", "waiting": "Жду", "done": "Сделана", "dropped": "Убрана"}
DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
DAYS_FULL = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря")
MONTHS_NOM = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
              "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
TITLE_LIMIT = 100
PERSON_LIMIT = 40
VERSION = "2.0.4"
# T // W // H, each letter in its own colour of the palette.
LOGO = '<b class="lt">T</b><i>//</i><b class="lw">W</b><i>//</i><b class="lh">H</b>'
REMINDER_LIMIT = 80
DURATIONS = (15, 30, 60, 90, 120, 180)
OWNER = {"я", "мне", "сам"}
AHEAD_DAYS = 7
CELL_ITEMS = 2
ERRORS = {"title": "Название не может быть пустым.",
          "due": "Срок не похож на дату. Пишите «дд.мм», например 05.11.",
          "date": "У напоминания нужна дата: «дд.мм».", "time": "Время не похоже на время.",
          "duration": "Длительность от 5 минут до суток.",
          "status": "Неизвестный статус.", "area": "Неизвестный список.",
          "calendar": "Календарь Google не принял событие. Попробуйте позже.",
          "bad": "Бот не принял изменение."}

# --- icons (24×24 line icons; `ac` parts take the accent colour) -----------------------------
ICONS = {
    "today": '<circle cx="12" cy="12" r="4.5" class="ac"/><circle cx="12" cy="12" r="4.5"/><path d="M12 2.5v2.5M12 19v2.5M2.5 12H5M19 12h2.5M5.3 5.3l1.8 1.8M16.9 16.9l1.8 1.8M5.3 18.7l1.8-1.8M16.9 7.1l1.8-1.8"/>',
    "tasks": '<rect x="3.5" y="3.5" width="17" height="17" rx="2"/><path d="M7 8.5l1.5 1.5L11 7.5M7 15l1.5 1.5L11 14M13.5 9h4M13.5 15.5h4"/><rect x="6.5" y="6.5" width="5" height="5" rx="1" class="ac" opacity=".35"/>',
    "cal": '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18M8 3v4M16 3v4M7 14h2M7 17.5h2"/><rect x="13.5" y="13.5" width="4" height="4" rx=".8" class="ac"/>',
    "bell": '<path d="M6 16V11a6 6 0 0 1 12 0v5l1.5 2h-15zM10 20.5a2 2 0 0 0 4 0M12 3v2"/><circle cx="17.5" cy="6.5" r="2.5" class="ac"/>',
    "gem": '<path d="M7 4h10l4 5-9 11L3 9zM3 9h18M9.5 4L8 9l4 11 4-11-1.5-5"/><path d="M8 9l4 11 4-11z" class="ac" opacity=".35"/>',
    "user": '<circle cx="12" cy="8" r="3.5"/><path d="M5 20c.8-3.6 3.6-5.5 7-5.5s6.2 1.9 7 5.5"/><circle cx="12" cy="8" r="3.5" class="ac" opacity=".35"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "more": '<circle cx="5.5" cy="12" r="1.4" class="ac"/><circle cx="12" cy="12" r="1.4" class="ac"/><circle cx="18.5" cy="12" r="1.4" class="ac"/>',
    "check": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "undo": '<path d="M9 14L4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 0 12h-3"/>',
    "glass": '<path d="M6.5 3h11M6.5 21h11M7.5 3c0 4.5 4.5 5.5 4.5 9s-4.5 4.5-4.5 9M16.5 3c0 4.5-4.5 5.5-4.5 9s4.5 4.5 4.5 9"/><path d="M9.5 19c.8-1.6 1.6-2.4 2.5-2.4s1.7.8 2.5 2.4z" class="ac"/>',
    "clock": '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
    "exit": '<path d="M14 4h5a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1h-5M10 16l4-4-4-4M14 12H4"/>',
    "left": '<path d="M15 5l-7 7 7 7"/>',
    "right": '<path d="M9 5l7 7-7 7"/>',
}


def icon(name: str, cls: str = "ic") -> str:
    return (f'<svg class="{cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"'
            f' stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{ICONS[name]}</svg>')


# --- dates ---------------------------------------------------------------------------------
def format_day(iso: str, today: dt.date) -> str:
    day = dt.date.fromisoformat(iso[:10])
    year = f" {day.year}" if day.year != today.year else ""
    return f"{DAYS[day.weekday()]} {day.day} {MONTHS[day.month - 1]}{year}"


def short_day(iso: str, today: dt.date) -> str:
    day = dt.date.fromisoformat(iso[:10])
    if day == today:
        return "сегодня"
    if day == today + dt.timedelta(days=1):
        return "завтра"
    if day == today - dt.timedelta(days=1):
        return "вчера"
    return format_day(iso, today).lower()


def guess_year(month: int, today: dt.date) -> int:
    """This year for the current month and the ones after it, next year for earlier ones."""
    return today.year if month >= today.month else today.year + 1


def parse_due(raw: str, today: dt.date) -> str:
    """«5.11», «05.11», «05.11.2027» or ISO → ISO date; empty stays empty. ValueError if not a date."""
    text = raw.strip()
    if not text:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return dt.date.fromisoformat(text).isoformat()
        except ValueError:
            raise ValueError("due") from None
    m = re.fullmatch(r"(\d{1,2})[./\-\s](\d{1,2})(?:[./\-\s](\d{2}|\d{4}))?", text)
    if not m:
        raise ValueError("due")
    day, month = int(m.group(1)), int(m.group(2))
    if not 1 <= month <= 12:
        raise ValueError("due")
    if m.group(3):
        year = int(m.group(3)) + (2000 if len(m.group(3)) == 2 else 0)
    else:
        year = guess_year(month, today)
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError:
        raise ValueError("due") from None


def due_text(iso: str | None, today: dt.date) -> str:
    """What a form shows: «05.11», with the year only where guessing would get it wrong."""
    if not iso:
        return ""
    day = dt.date.fromisoformat(iso)
    if day.year == guess_year(day.month, today):
        return f"{day:%d.%m}"
    return f"{day:%d.%m.%Y}"


def month_of(raw: str | None, today: dt.date) -> dt.date:
    if raw and re.fullmatch(r"\d{4}-\d{2}", raw):
        year, month = map(int, raw.split("-"))
        if 2000 <= year <= 2100 and 1 <= month <= 12:
            return dt.date(year, month, 1)
    return today.replace(day=1)


def grid_bounds(month: dt.date) -> tuple[dt.date, dt.date]:
    """Monday before the 1st to Sunday after the last day: whole weeks on screen."""
    first = month - dt.timedelta(days=month.weekday())
    last_day = month.replace(day=cal.monthrange(month.year, month.month)[1])
    return first, last_day + dt.timedelta(days=6 - last_day.weekday())


def _shift(month: dt.date, by: int) -> str:
    index = month.year * 12 + month.month - 1 + by
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def calendar_url(month: dt.date, day: dt.date | None, f: str) -> str:
    """The one spelling of a calendar address: forms send it back and app.py checks it."""
    url = f"/calendar?m={month:%Y-%m}"
    if day:
        url += f"&day={day.isoformat()}"
    return url + f"&f={f}"


# --- page frame -------------------------------------------------------------------------------
NAV = (("/", "Сегодня", "today"), ("/tasks", "Задачи", "tasks"), ("/calendar", "Календарь", "cal"))


def page(title: str, body: str, nav: str = "", csrf: str = "", today: dt.date | None = None) -> str:
    tabs = clock = ""
    if csrf:
        tabs = "".join(f'<a href="{href}"{" aria-current=page" if nav == href else ""}>'
                       f'{icon(name, "ic sm")}<span>{label}</span></a>' for href, label, name in NAV)
        if today:
            clock = f'<span class="date">{DAYS[today.weekday()]} {today:%d.%m}</span>'
        clock += (f'<form method="post" action="/logout" class="logout">{_csrf(csrf)}'
                  f'<button class="icon-btn" title="Выйти" aria-label="Выйти">{icon("exit", "ic sm")}</button></form>')
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>{escape(title)} · T//W//H</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="stylesheet" href="/style.css">
<script src="/app.js" defer></script></head>
<body><div class="glow" aria-hidden="true"></div>
<header class="top"><a class="logo" href="/" title="TWH · версия {VERSION}">{LOGO}</a><nav>{tabs}</nav>{clock}</header>
<main>{body}</main></body></html>"""


def _csrf(token: str) -> str:
    return f'<input type="hidden" name="csrf" value="{escape(token)}">'


def _back(url: str) -> str:
    return f'<input type="hidden" name="back" value="{escape(url)}">'


def _error(code: str | None) -> str:
    return f'<p class="error glass" role="alert">{ERRORS[code]}</p>' if code in ERRORS else ""


def login(error: str = "", wait: int = 0) -> str:
    note = ""
    if wait:
        note = f'<p class="error">Слишком много попыток. Повторите через {wait // 60 + 1} мин.</p>'
    elif error:
        note = '<p class="error">Неверный пароль.</p>'
    body = f"""<form method="post" action="/login" class="glass login">
<h1 class="logo">{LOGO}</h1><p class="sub">задачи · календарь · напоминания · v{VERSION}</p>{note}
<input type="password" name="password" autocomplete="current-password" placeholder="пароль"
 aria-label="Пароль" required autofocus>
<button class="primary">Войти</button></form>"""
    return page("Вход", body)


# --- quick add ----------------------------------------------------------------------------------
def quick_add(csrf: str, back: str, area: str = "work", due: str = "") -> str:
    """One line for both a task and a reminder; CSS shows the fields of the chosen kind."""
    areas = "".join(
        f'<label class="tok area {a}"><input type="radio" name="area" value="{a}"'
        f'{" checked" if a == area else ""}><b>{name.lower()}</b></label>' for a, name in AREAS.items())
    durations = "".join(f'<option value="{m}"{" selected" if m == 30 else ""}>{m} мин</option>'
                        for m in DURATIONS)
    return f"""<form method="post" action="/add" class="add glass js">{_csrf(csrf)}{_back(back)}
<span class="kind"><label title="Задача"><input type="radio" name="kind" value="task" checked>{icon("tasks")}<i>задача</i></label>
<label title="Напоминание в календарь"><input type="radio" name="kind" value="reminder">{icon("bell")}<i>напоминание</i></label></span>
<input class="title" name="title" maxlength="{TITLE_LIMIT}" required autocomplete="off"
 placeholder="Новая задача — Enter, чтобы добавить" aria-label="Название">
<label class="tok">{icon("cal", "ic sm")}<input name="due" class="due" value="{escape(due)}" placeholder="дд.мм"
 inputmode="numeric" autocomplete="off" aria-label="Срок: день и месяц"></label>
<label class="tok rem">{icon("clock", "ic sm")}<input type="time" name="time" aria-label="Время, пусто — весь день"></label>
<label class="tok rem"><select name="duration_min" aria-label="Длительность">{durations}</select></label>
<label class="tok who">{icon("user", "ic sm")}<input name="person" value="Я" maxlength="{PERSON_LIMIT}"
 autocomplete="off" aria-label="Кто"></label>
{areas}<span class="tok rem common" title="Как в Telegram: список определит бот">● общее</span>
<button class="plus" title="Добавить" aria-label="Добавить">{icon("plus")}</button></form>"""


# --- tasks --------------------------------------------------------------------------------------
def _who(person: str | None) -> str:
    return "" if not person or person.strip().lower() in OWNER else person.strip()


def _status_form(task_id: int, status: str, label: str, back: str, csrf: str, cls: str = "") -> str:
    return (f'<form method="post" action="/task/{task_id}" class="js">{_csrf(csrf)}{_back(back)}'
            f'<button name="status" value="{status}" class="{cls}">{label}</button></form>')


def row(task: dict[str, Any], today: dt.date, back: str, csrf: str, show_area: bool = True,
        extra: str = "") -> str:
    tid, area, status = task["id"], task["area"], task["status"]
    closed = status in ("done", "dropped")
    toggle = (_status_form(tid, "open", icon("undo", "ic chk"), back, csrf, "tick on") if closed
              else _status_form(tid, "done", icon("check", "ic chk"), back, csrf, "tick"))
    toggle = toggle.replace("<button ", f'<button aria-label="{"Вернуть" if closed else "Готово"}" ', 1)
    meta = []
    if task["due"]:
        late = not closed and task["due"] < today.isoformat()
        meta.append(f'<span class="due{" late" if late else ""}">{escape(short_day(task["due"], today))}</span>')
    if who := _who(task.get("person")):
        meta.append(f"<span>@{escape(who)}</span>")
    if extra:
        meta.append(f"<span>{extra}</span>")
    tag = f'<span class="tag {area}">{AREAS[area].lower()}</span>' if show_area else ""
    tomorrow = (today + dt.timedelta(days=1)).isoformat()
    quick = ""
    wait = ("open", "не жду") if status == "waiting" else ("waiting", "жду")
    if not closed and task["due"] != tomorrow:
        quick = (f'<form method="post" action="/task/{tid}" class="js">{_csrf(csrf)}{_back(back)}'
                 f'<input type="hidden" name="form" value="move"><input type="hidden" name="due" value="{tomorrow}">'
                 f'<button class="ghost" title="Перенести на завтра">→ завтра</button></form>')
    if not closed:
        menu = (_status_form(tid, wait[0], wait[1], back, csrf)
                + _status_form(tid, "dropped", "убрать", back, csrf, "danger"))
    else:
        menu = ""
    link = (f'<a href="{escape(task["link"])}" rel="noreferrer">в Telegram</a>' if task.get("link") else "")
    more = (f'<details class="more"><summary aria-label="Ещё" title="Ещё">{icon("more")}</summary>'
            f'<div class="menu">{menu}<a href="/task/{tid}">изменить</a>{link}</div></details>')
    return (f'<li class="row {area} {status}">{toggle}<a class="t" href="/task/{tid}">{escape(task["title"])}</a>'
            f'{tag}<span class="m">{"".join(meta)}</span><span class="q">{quick}{more}</span></li>')


def _group(name: str, items: list[dict[str, Any]], today: dt.date, back: str, csrf: str,
           cls: str = "", show_area: bool = True, lead: str = "") -> str:
    """A time group: what to do first, then «жду» — what waits for an answer by the same time.

    `lead` goes under the heading, before the rows; a group with a lead shows even when empty."""
    if not items and not lead:
        return ""
    todo = [t for t in items if t["status"] != "waiting"]
    waiting = [t for t in items if t["status"] == "waiting"]
    html = f'<section class="grp {cls}"><h3>{name}<em>{len(items)}</em></h3>{lead}'
    if todo:
        html += f'<ul>{"".join(row(t, today, back, csrf, show_area) for t in todo)}</ul>'
    if waiting:
        html += (f'<h4 class="sub">{icon("glass", "ic sm")}жду<em>{len(waiting)}</em></h4>'
                 f'<ul class="waiting">{"".join(row(t, today, back, csrf, show_area) for t in waiting)}</ul>')
    return html + "</section>"


def sections(tasks: list[dict[str, Any]], today: dt.date) -> list[tuple[str, str, list[dict[str, Any]]]]:
    """Groups by time; inside each, the tasks waiting for an answer by then form «жду»."""
    iso = today.isoformat()
    active = [t for t in tasks if t["status"] in ("open", "waiting")]
    return [
        ("late", "Просрочено", [t for t in active if t["due"] and t["due"] < iso]),
        ("today", "Сегодня", [t for t in active if t["due"] == iso]),
        ("ahead", "Впереди", [t for t in active if t["due"] and t["due"] > iso]),
        ("nodue", "Без срока", [t for t in active if not t["due"]]),
    ]


def _events_today(events: list[dict[str, Any]], today: dt.date) -> list[dict[str, Any]]:
    return [e for e in events if e["start"][:10] == today.isoformat()]


def _ends(e: dict[str, Any]) -> str:
    """When the event is over, for app.js: it greys out past events by the device's clock, not ours.
    A whole-day event ends with the next date (as in Google): its midnight on the device."""
    return f' data-end="{escape(e.get("ends") or e["start"])}"'


def _event_line(e: dict[str, Any]) -> str:
    kind = "bell" if e["kind"] == "reminder" else "gem"
    when = "весь день" if e["all_day"] else e["start"][11:16]
    title = escape(e["title"])
    if e.get("link"):
        title = f'<a href="{escape(e["link"])}" rel="noreferrer">{title}</a>'
    return f'<li class="{e["area"]}"{_ends(e)}><time>{when}</time>{icon(kind, "ic sm")}<span>{title}</span></li>'


def _week(data: dict[str, Any], today: dt.date) -> str:
    days: dict[str, list[str]] = {}
    for t in data["tasks"]:
        if t.get("due") and t["status"] in ("open", "waiting"):
            days.setdefault(t["due"], []).append(t["area"])
    for e in data["events"]:
        days.setdefault(e["start"][:10], []).append(e["area"])
    cells = []
    for n in range(AHEAD_DAYS):
        day = today + dt.timedelta(days=n)
        dots = "".join(f'<i class="{a}"></i>' for a in days.get(day.isoformat(), [])[:4])
        cells.append(f'<a class="wd{" cur" if n == 0 else ""}" href="{escape(calendar_url(day.replace(day=1), day, "all"))}">'
                     f"<small>{DAYS[day.weekday()].lower()}</small><b>{day.day}</b>"
                     f'<span class="dots">{dots}</span></a>')
    return f'<div class="week">{"".join(cells)}</div>'


def today_page(tasks: dict[str, Any], week: dict[str, Any], csrf: str, error: str | None = None) -> str:
    """One column read top to bottom by time: what is fixed today (events), what to do today
    (overdue, today), the coming week under its strip of days, and waiting with no date."""
    today = dt.date.fromisoformat(tasks["today"])
    # The strip shows AHEAD_DAYS days from today, and «Неделя» lists exactly the rest of them.
    iso, end = today.isoformat(), (today + dt.timedelta(days=AHEAD_DAYS - 1)).isoformat()
    active = [t for t in tasks["tasks"] if t["status"] in ("open", "waiting")]
    now = (_group("Просрочено", [t for t in active if t["due"] and t["due"] < iso], today, "/", csrf, "late")
           + _group("Сегодня", [t for t in active if t["due"] == iso], today, "/", csrf, "today"))
    week_tasks = [t for t in active if t["due"] and iso < t["due"] <= end]
    listing = (now or '<p class="empty">На сегодня задач нет.</p>') + _group(
        "Неделя", week_tasks, today, "/", csrf, "soon", lead=_week(week, today))
    # Waiting with no date has no other place in time: it closes the page.
    listing += _group("Без срока", [t for t in active if not t["due"] and t["status"] == "waiting"],
                      today, "/", csrf)
    nodue = len([t for t in active if not t["due"] and t["status"] == "open"])
    if nodue:
        listing += f'<p class="more-link"><a href="/tasks">Без срока: {nodue} →</a></p>'
    events = _events_today(week["events"], today)
    ev = ("".join(_event_line(e) for e in events) if events
          else '<li class="empty">Событий нет</li>')
    body = f"""<div class="day">{_error(error)}{quick_add(csrf, "/")}
<h1>Сегодня<small>{DAYS_FULL[today.weekday()]}, {today.day} {MONTHS[today.month - 1]}</small></h1>
<section class="glass events"><h3>события сегодня<em>{len(events)}</em></h3><ul class="evs">{ev}</ul></section>
<div class="glass list">{listing}</div></div>"""
    return page("Сегодня", body, "/", csrf, today)


def _chips(base: str, current: str, options: dict[str, str], extra: str = "") -> str:
    return '<p class="chips">' + "".join(
        f'<a class="chip {k}" href="{base}?f={k}{extra}"{" aria-current=page" if k == current else ""}>{v}</a>'
        for k, v in options.items()) + "</p>"


def tasks_page(f: str, data: dict[str, Any], csrf: str, error: str | None = None) -> str:
    today = dt.date.fromisoformat(data["today"])
    back = f"/tasks?f={f}"
    chips = _chips("/tasks", f, FILTERS)
    if f == "archive":
        rows = []
        for t in data["tasks"]:
            closed = f'закрыта {short_day(t["closed_at"][:10], today)}' if t["closed_at"] else ""
            rows.append(row(t, today, back, csrf, extra=closed))
        listing = (f'<ul>{"".join(rows)}</ul><p class="hint">Последние 100 закрытых задач.</p>' if rows
                   else '<p class="empty">Закрытых задач нет.</p>')
        body = f'<h1>Архив</h1>{chips}<div class="glass list">{listing}</div>'
        return page("Архив", body, "/tasks", csrf, today)
    area = f if f in AREAS else "work"
    groups = "".join(_group(name, items, today, back, csrf, key, show_area=f == "all")
                     for key, name, items in sections(data["tasks"], today))
    listing = groups or '<p class="empty">Открытых задач нет.</p>'
    body = (f"{_error(error)}{quick_add(csrf, back, area)}<h1>Задачи</h1>{chips}"
            f'<div class="glass list">{listing}</div>')
    return page("Задачи", body, "/tasks", csrf, today)


def edit(task: dict[str, Any], today: dt.date, csrf: str, error: str | None = None) -> str:
    options = "".join(
        f'<option value="{s}"{" selected" if s == task["status"] else ""}>{name}</option>'
        for s, name in STATUS.items()
    )
    back = "/tasks?f=archive" if task["status"] in ("done", "dropped") else f"/tasks?f={task['area']}"
    link = (f'<p class="hint"><a href="{escape(task["link"])}" rel="noreferrer">Открыть в Telegram</a></p>'
            if task.get("link") else "")
    body = f"""<h1>Задача<small>{AREAS[task["area"]].lower()} · №{task["id"]}</small></h1>{_error(error)}
<form method="post" action="/task/{task["id"]}" class="glass edit">{_csrf(csrf)}{_back(back)}
<input type="hidden" name="form" value="edit">
<label>Название <input name="title" maxlength="{TITLE_LIMIT}" required value="{escape(task["title"])}"></label>
<div class="pair"><label>Срок <input name="due" class="due" inputmode="numeric" placeholder="дд.мм"
 autocomplete="off" value="{escape(due_text(task["due"], today))}"></label>
<label>Кто <input name="person" maxlength="{PERSON_LIMIT}" value="{escape(task["person"] or "")}"></label></div>
<label>Статус <select name="status">{options}</select></label>
<p class="buttons"><button class="primary">Сохранить</button> <a href="{back}">Отмена</a></p></form>{link}"""
    return page(f"Задача {task['id']}", body, "/tasks", csrf, today)


# --- calendar ---------------------------------------------------------------------------------
def _fits(item: dict[str, Any], f: str) -> bool:
    return f == "all" or item["area"] == f


def by_day(data: dict[str, Any], f: str) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    days: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for e in data["events"]:
        if _fits(e, f):
            days.setdefault(e["start"][:10], []).append(("event", e))
    for t in data["tasks"]:
        if _fits(t, f):
            days.setdefault(t["due"], []).append(("task", t))
    for items in days.values():  # all-day events first, then by time, tasks after events
        items.sort(key=lambda ki: (ki[0] == "task", ki[0] == "event" and not ki[1]["all_day"],
                                   ki[1].get("start", "")))
    return days


def _event_row(e: dict[str, Any], back: str, csrf: str) -> str:
    reminder = e["kind"] == "reminder"
    when = "весь день" if e["all_day"] else e["start"][11:16]
    link = (f'<a href="{escape(e["link"])}" rel="noreferrer">{"в Telegram" if reminder else "в Google"}</a>'
            if e.get("link") else "")
    delete = (f'<form method="post" action="/calendar/event/delete" class="js">{_csrf(csrf)}{_back(back)}'
              f'<input type="hidden" name="id" value="{escape(e["id"])}">'
              '<button class="danger">удалить из календаря</button></form>')
    return (f'<li class="row ev {e["area"]}"{_ends(e)}><time>{when}</time>{icon("bell" if reminder else "gem", "ic sm kind")}'
            f'<span class="t">{escape(e["title"])}</span>'
            f'<span class="m">{"напоминание" if reminder else "Google"}</span>'
            f'<span class="q"><details class="more"><summary aria-label="Ещё">{icon("more")}</summary>'
            f'<div class="menu">{link}{delete}</div></details></span></li>')


def calendar_page(f: str, month: dt.date, day: dt.date, data: dict[str, Any], csrf: str,
                  error: str | None = None) -> str:
    today = dt.date.fromisoformat(data["today"])
    first, last = grid_bounds(month)
    days = by_day(data, f)
    cells = [f'<span class="dow">{d.lower()}</span>' for d in DAYS]
    d = first
    while d <= last:
        items = days.get(d.isoformat(), [])
        cls = "cell" + (" other" if d.month != month.month else "") + (" cur" if d == today else "") \
            + (" sel" if d == day else "") + (" we" if d.weekday() >= 5 else "")
        labels = "".join(
            f'<span class="lbl {i["area"]}{" done" if k == "task" and i["status"] == "done" else ""}"'
            f'{_ends(i) if k == "event" else ""}>'
            f'{escape((i["start"][11:16] + " " if k == "event" and not i["all_day"] else "") + i["title"])}</span>'
            for k, i in items[:CELL_ITEMS])
        more = f'<span class="lbl extra">+{len(items) - CELL_ITEMS}</span>' if len(items) > CELL_ITEMS else ""
        dots = "".join(f'<i class="{i["area"]}"></i>' for _, i in items[:5])
        cells.append(f'<a class="{cls}" href="{escape(calendar_url(month, d, f))}"><b>{d.day}</b>'
                     f'<span class="dots">{dots}</span>{labels}{more}</a>')
        d += dt.timedelta(days=1)
    nav = (f'<div class="mnav"><a class="icon-btn" href="{escape(calendar_url(dt.date.fromisoformat(_shift(month, -1) + "-01"), None, f))}"'
           f' aria-label="Прошлый месяц">{icon("left", "ic sm")}</a><b>{MONTHS_NOM[month.month - 1]} {month.year}</b>'
           f'<a class="icon-btn" href="{escape(calendar_url(dt.date.fromisoformat(_shift(month, 1) + "-01"), None, f))}"'
           f' aria-label="Следующий месяц">{icon("right", "ic sm")}</a>'
           f'<a class="ghost" href="{escape(calendar_url(today.replace(day=1), today, f))}">сегодня</a></div>')
    chips = _chips("/calendar", f, {"all": "Все", **AREAS}, f"&amp;m={month:%Y-%m}&amp;day={day.isoformat()}")
    back = calendar_url(month, day, f)
    items = days.get(day.isoformat(), [])
    events = [i for k, i in items if k == "event"]
    tasks = [i for k, i in items if k == "task"]
    listing = "".join(_event_row(e, back, csrf) for e in events) + "".join(
        row(t, today, back, csrf, show_area=f == "all") for t in tasks)
    area = f if f in AREAS else "work"
    panel = (f'<div class="glass dayp"><h2>{escape(format_day(day.isoformat(), today))}</h2>'
             + (f"<ul>{listing}</ul>" if listing else '<p class="empty">В этот день пусто.</p>')
             + "</div>")
    body = f"""{_error(error)}<h1>Календарь</h1>{chips}
<div class="cols cal"><div class="glass month">{nav}<div class="grid">{"".join(cells)}</div>
<p class="legend"><span><i class="work"></i>работа</span><span><i class="personal"></i>личное</span>
<span>{icon("bell", "ic sm")}напоминание</span><span>{icon("gem", "ic sm")}событие Google</span></p></div>
<aside>{quick_add(csrf, back, area, due_text(day.isoformat(), today))}{panel}</aside></div>"""
    return page("Календарь", body, "/calendar", csrf, today)


def failure(text: str, csrf: str = "") -> str:
    return page("Ошибка", f'<p class="error glass">{escape(text)}</p><p><a href="/">На главную</a></p>',
                csrf=csrf)
