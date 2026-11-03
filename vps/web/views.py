"""HTML of the pages. Every value from a task is escaped: titles come from Telegram and files.

No JavaScript: buttons are forms, so the pages work under a strict CSP and in any browser.
"""
from __future__ import annotations

import datetime as dt
from html import escape
from typing import Any

AREAS = {"work": "Работа", "personal": "Личное"}
STATUS = {"open": "Открыта", "waiting": "Жду", "done": "Сделана", "dropped": "Убрана"}
ICONS = {"open": "☐", "waiting": "⏳", "done": "✅", "dropped": "🗑"}
DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря")
TITLE_LIMIT = 100
PERSON_LIMIT = 40
ERRORS = {"title": "Название не может быть пустым.", "due": "Срок не похож на дату.",
          "status": "Неизвестный статус.", "area": "Неизвестный список.",
          "bad": "Бот не принял изменение."}


def format_day(iso: str, today: dt.date) -> str:
    day = dt.date.fromisoformat(iso)
    year = f" {day.year}" if day.year != today.year else ""
    return f"{DAYS[day.weekday()]} {day.day} {MONTHS[day.month - 1]}{year}"


def page(title: str, body: str, nav: str = "", csrf: str = "") -> str:
    tabs = ""
    if csrf:
        links = [(f"/{a}", name) for a, name in AREAS.items()] + [("/archive/work", "Архив")]
        tabs = "".join(
            f'<a href="{href}"{" aria-current=page" if nav == href else ""}>{name}</a>'
            for href, name in links
        )
        tabs += (f'<form method="post" action="/logout" class="logout">{_csrf(csrf)}'
                 '<button>Выйти</button></form>')
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · Задачи</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="stylesheet" href="/style.css"></head>
<body><header><b>Задачи</b><nav>{tabs}</nav></header>
<main>{body}</main></body></html>"""


def _csrf(token: str) -> str:
    return f'<input type="hidden" name="csrf" value="{escape(token)}">'


def _error(code: str | None) -> str:
    return f'<p class="error">{ERRORS[code]}</p>' if code in ERRORS else ""


def login(error: str = "", wait: int = 0) -> str:
    note = ""
    if wait:
        note = f'<p class="error">Слишком много попыток. Повторите через {wait // 60 + 1} мин.</p>'
    elif error:
        note = '<p class="error">Неверный пароль.</p>'
    body = f"""<form method="post" action="/login" class="card login">
<h1>Вход</h1>{note}
<label>Пароль <input type="password" name="password" autocomplete="current-password"
 required autofocus></label>
<button>Войти</button></form>"""
    return page("Вход", body)


def _meta(task: dict[str, Any], today: dt.date) -> str:
    parts = []
    if task["due"]:
        late = task["status"] in ("open", "waiting") and task["due"] < today.isoformat()
        cls = ' class="late"' if late else ""
        parts.append(f"<span{cls}>📅 {escape(format_day(task['due'], today))}</span>")
    if task["person"]:
        parts.append(f"<span>👤 {escape(task['person'])}</span>")
    if task["link"]:
        parts.append(f'<a href="{escape(task["link"])}" rel="noreferrer">в Telegram</a>')
    return f'<div class="meta">{" · ".join(parts)}</div>' if parts else ""


def _button(task_id: int, status: str, label: str, hint: str, back: str, csrf: str) -> str:
    return (f'<form method="post" action="/task/{task_id}">{_csrf(csrf)}'
            f'<input type="hidden" name="back" value="{escape(back)}">'
            f'<button name="status" value="{status}" title="{hint}">{label}</button></form>')


def _row(task: dict[str, Any], today: dt.date, back: str, csrf: str, extra: str = "") -> str:
    tid = task["id"]
    if task["status"] in ("done", "dropped"):
        acts = _button(tid, "open", "↩", "Вернуть", back, csrf)
    else:
        wait = (("open", "☐", "Не жду") if task["status"] == "waiting"
                else ("waiting", "⏳", "Жду"))
        acts = (_button(tid, "done", "✅", "Готово", back, csrf)
                + _button(tid, *wait, back, csrf)
                + _button(tid, "dropped", "🗑", "Убрать", back, csrf))
    return (f'<li><div class="acts">{acts}</div><div class="body">'
            f'<a class="title" href="/task/{tid}">{ICONS[task["status"]]} '
            f'{escape(task["title"])}</a>{_meta(task, today)}{extra}</div></li>')


def sections(tasks: list[dict[str, Any]], today: dt.date) -> list[tuple[str, list[dict[str, Any]]]]:
    """Same order as the Telegram digest, with every task shown."""
    iso = today.isoformat()
    opened = [t for t in tasks if t["status"] == "open"]
    return [
        ("🔥 Просрочено", [t for t in opened if t["due"] and t["due"] < iso]),
        ("📅 Сегодня", [t for t in opened if t["due"] == iso]),
        ("⏳ Жду", [t for t in tasks if t["status"] == "waiting"]),
        ("🗂 Без срока", [t for t in opened if not t["due"]]),
        ("🗓 Впереди", [t for t in opened if t["due"] and t["due"] > iso]),
    ]


def task_list(area: str, data: dict[str, Any], csrf: str, error: str | None = None) -> str:
    today = dt.date.fromisoformat(data["today"])
    back = f"/{area}"
    form = f"""<form method="post" action="/{area}/new" class="card add">{_csrf(csrf)}
<input name="title" maxlength="{TITLE_LIMIT}" placeholder="Новая задача" required
 aria-label="Название">
<input type="date" name="due" aria-label="Срок">
<input name="person" maxlength="{PERSON_LIMIT}" placeholder="Кто" aria-label="Человек">
<label class="check"><input type="checkbox" name="waiting" value="1"> жду</label>
<button>Добавить</button></form>"""
    parts = [f"<h1>{AREAS[area]}</h1>", _error(error), form]
    shown = 0
    for head, items in sections(data["tasks"], today):
        if items:
            shown += len(items)
            rows = "".join(_row(t, today, back, csrf) for t in items)
            parts.append(f"<section><h2>{head} <small>{len(items)}</small></h2>"
                         f"<ul>{rows}</ul></section>")
    if not shown:
        parts.append('<p class="empty">Открытых задач нет.</p>')
    return page(AREAS[area], "".join(parts), back, csrf)


def archive(area: str, data: dict[str, Any], csrf: str) -> str:
    today = dt.date.fromisoformat(data["today"])
    back = f"/archive/{area}"
    tabs = " ".join(
        f'<a href="/archive/{a}"{" aria-current=page" if a == area else ""}>{name}</a>'
        for a, name in AREAS.items()
    )
    rows = []
    for t in data["tasks"]:
        closed = (f'<div class="meta">закрыта {escape(format_day(t["closed_at"][:10], today))}'
                  "</div>") if t["closed_at"] else ""
        rows.append(_row(t, today, back, csrf, closed))
    listing = f"<ul>{''.join(rows)}</ul>" if rows else '<p class="empty">Закрытых задач нет.</p>'
    body = (f'<h1>Архив</h1><p class="subtabs">{tabs}</p>{listing}'
            '<p class="hint">Последние 100 закрытых задач.</p>')
    return page("Архив", body, "/archive/work", csrf)


def edit(task: dict[str, Any], today: dt.date, csrf: str, error: str | None = None) -> str:
    options = "".join(
        f'<option value="{s}"{" selected" if s == task["status"] else ""}>{name}</option>'
        for s, name in STATUS.items()
    )
    back = f"/{task['area']}" if task["status"] in ("open", "waiting") else f"/archive/{task['area']}"
    link = _meta({**task, "due": None, "person": None}, today)
    body = f"""<h1>Задача {task["id"]}</h1>{_error(error)}
<form method="post" action="/task/{task["id"]}" class="card edit">{_csrf(csrf)}
<input type="hidden" name="back" value="{back}">
<input type="hidden" name="form" value="edit">
<label>Название <input name="title" maxlength="{TITLE_LIMIT}" required
 value="{escape(task["title"])}"></label>
<label>Срок <input type="date" name="due" value="{escape(task["due"] or "")}"></label>
<label>Кто <input name="person" maxlength="{PERSON_LIMIT}"
 value="{escape(task["person"] or "")}"></label>
<label>Статус <select name="status">{options}</select></label>
<p class="buttons"><button>Сохранить</button> <a href="{back}">Отмена</a></p></form>
<p>Список: {AREAS[task["area"]]}</p>{link}"""
    return page(f"Задача {task['id']}", body, f"/{task['area']}", csrf)


def failure(text: str, csrf: str = "") -> str:
    return page("Ошибка", f'<p class="error">{escape(text)}</p><p><a href="/">К задачам</a></p>',
                csrf=csrf)
