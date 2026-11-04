"""Reminder and task text → structured fields, via one forced tool call to Claude Haiku.

`dateparser` failed 3 of 5 real dictated phrases (lost the time, took "полтора часа" for a
duration from now, ignored "вечером"), so the model does the reading and plain code
validates the result (see reminders.parse_result).
"""
from __future__ import annotations

import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from config import settings

API_URL = "https://api.anthropic.com/v1/messages"
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")

SYSTEM = """Ты разбираешь короткие заметки-напоминания на русском и вызываешь save_reminder.
Текст может быть расшифровкой голоса: в нём бывают ошибки распознавания, числа словами
(«девять сорок» = 09:40, «в половине одиннадцатого» = 10:30) и слова-паразиты. Исправляй
очевидные ошибки по смыслу.

Правила:
- title: короткая суть без даты и времени («Шиномонтаж», «Созвон с Ивановым»), с заглавной
  буквы, до 80 символов. Слова «напомни», «добавь напоминание» в title не включай.
  Если темы нет («поставь напоминание на завтра в 12»), оставь title пустым.
- date и time местные (часовой пояс указан в сообщении). «В понедельник» — ближайший будущий
  понедельник (если сегодня понедельник и время ещё впереди — сегодня). Дата без года —
  ближайшая будущая. «Через 2 часа» считай от текущего времени.
- Время суток без часов: утро и «с утра» 09:00, «в обед» и «днём» 13:00, вечер 19:00, ночь 23:00.
- Часы без уточнения: 1–7 считай дневными (в три = 15:00), 8–11 утренними (в девять = 09:00),
  12 = 12:00.
- Если времени нет совсем, time = null (событие на весь день).
- duration_min только если названа («на полтора часа» = 90), иначе null.
- assumption: только если домыслил существенное (время суток, час, год), не больше 6 слов
  («принял 15:00»). Не пересказывай текст и очевидное («ближайший понедельник» не нужно).
  Иначе null.
- clarification: если дату определить нельзя (нет ни даты, ни дня недели, ни «завтра»,
  «через…») или текст противоречив, задай пользователю один короткий вопрос, а date и time
  оставь null. Никогда не выдумывай дату."""

TOOL: dict[str, Any] = {
    "name": "save_reminder",
    "description": "Сохранить разобранное напоминание.",
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "date": {"type": ["string", "null"], "description": "YYYY-MM-DD, местная дата"},
            "time": {"type": ["string", "null"], "description": "HH:MM, 24 ч, местное время"},
            "duration_min": {"type": ["integer", "null"]},
            "assumption": {"type": ["string", "null"]},
            "clarification": {"type": ["string", "null"]},
        },
        "required": ["title", "date", "time", "duration_min", "assumption", "clarification"],
    },
}

TASK_SYSTEM = """Ты разбираешь короткие задачи на русском и вызываешь save_task.
Текст может быть расшифровкой голоса: в нём бывают ошибки распознавания, числа словами и
слова-паразиты. Исправляй очевидные ошибки по смыслу, но смысл задачи не меняй и ничего не
добавляй от себя.

Правила:
- title: что нужно сделать, с глагола, если это возможно («Отправить план по бюджету»), с
  заглавной буквы, до 100 символов. Срок и слова «задача», «надо», «нужно», «добавь» в title
  не включай. Если waiting = true, title — то, чего ждём («Презентация от Жени»).
- due: срок, местная дата YYYY-MM-DD, только если он назван. «До пятницы» и «в пятницу» —
  ближайшая будущая пятница (если сегодня пятница, то сегодня). «Срочно» и «сегодня» — сегодня.
  «На следующей неделе» без дня — понедельник следующей недели. Дата без года — ближайшая
  будущая. Срока нет — null. Никогда не выдумывай срок.
- person: человек, с которым связана задача, в именительном падеже («Женя», «Ашарен»). Если
  его нет — null.
- waiting: true, только если владелец ждёт чего-то от другого человека («жду от Жени
  презентацию», «Миша должен прислать договор»). «Спросить у Ашарена» и «написать Мише» —
  задачи самого владельца, там false."""

TASK_TOOL: dict[str, Any] = {
    "name": "save_task",
    "description": "Сохранить разобранную задачу.",
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "due": {"type": ["string", "null"], "description": "YYYY-MM-DD, местная дата"},
            "person": {"type": ["string", "null"]},
            "waiting": {"type": "boolean"},
        },
        "required": ["title", "due", "person", "waiting"],
    },
}


class LlmError(Exception):
    """`permanent` = retrying will not help (bad key, bad request)."""

    def __init__(self, message: str, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


AREA_SYSTEM = """Ты относишь напоминание к одному из двух списков и вызываешь save_area.
work — работа по найму: коллеги, руководители, команда, клиенты, рабочие встречи и отчёты.
personal — всё остальное: семья, здоровье, дом, покупки, машина, свои дела и свои проекты.
Свои проекты владельца — personal, даже если они про код и технику: бот, вики, Obsidian,
синхронизация, Claude и другие нейросети, сервер, VPS, пароли, учёба и курсы.
Если не ясно, выбирай personal."""

AREA_TOOL: dict[str, Any] = {
    "name": "save_area",
    "description": "Сохранить список, к которому относится напоминание.",
    "input_schema": {
        "type": "object",
        "properties": {"area": {"type": "string", "enum": ["work", "personal"]}},
        "required": ["area"],
    },
}


def now_local() -> dt.datetime:
    return dt.datetime.now(ZoneInfo(settings.tz))


async def parse_reminder(text: str, now: dt.datetime | None = None) -> dict[str, Any]:
    return await _forced_tool(SYSTEM, TOOL, text, now or now_local())


async def reminder_area(text: str) -> str:
    """work or personal; anything else the model returns counts as personal."""
    raw = await _forced_tool(AREA_SYSTEM, AREA_TOOL, text, now_local())
    return "work" if raw.get("area") == "work" else "personal"


async def parse_task(text: str, now: dt.datetime | None = None) -> dict[str, Any]:
    return await _forced_tool(TASK_SYSTEM, TASK_TOOL, text, now or now_local())


async def _forced_tool(
    system: str, tool: dict[str, Any], text: str, now: dt.datetime
) -> dict[str, Any]:
    context = (
        f"Сейчас: {now:%Y-%m-%d}, {WEEKDAYS[now.weekday()]}, {now:%H:%M} ({settings.tz}).\n"
        f"Текст: {text}"
    )
    body = {
        "model": settings.llm_model,
        # Haiku 5.5 thinks by default, and thinking counts towards this limit.
        "max_tokens": 1024,
        "system": system,
        "tools": [tool],
        "tool_choice": {"type": "tool", "name": tool["name"]},
        "messages": [{"role": "user", "content": context}],
    }
    headers = {
        "x-api-key": settings.anthropic_api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    try:
        # trust_env: honour HTTPS_PROXY where one is configured (the dev Mac needs it).
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30), trust_env=True
        ) as session:
            async with session.post(API_URL, json=body, headers=headers) as resp:
                data = await resp.json(content_type=None)
                if resp.status != 200:
                    detail = (data.get("error") or {}).get("message", "") if isinstance(data, dict) else ""
                    permanent = resp.status in (400, 401, 403, 404)
                    raise LlmError(f"anthropic {resp.status}: {detail}", permanent)
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise LlmError(f"anthropic unreachable: {exc!r}") from exc
    # A cut-off tool call has partial fields: it must be retried, not read as "no date".
    if data.get("stop_reason") == "max_tokens":
        raise LlmError("anthropic response cut off by max_tokens")
    for block in data.get("content", []):
        if block.get("type") == "tool_use" and block.get("name") == tool["name"]:
            return dict(block["input"])
    raise LlmError("anthropic returned no tool call")
