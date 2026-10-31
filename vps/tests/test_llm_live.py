"""Real calls to Claude Haiku: does it read tricky Russian dates correctly?

Off by default: costs money and needs the network. Run with
  LIVE_ANTHROPIC_API_KEY=... uv run --extra dev pytest -q tests/test_llm_live.py
"""
import datetime as dt
import os
from zoneinfo import ZoneInfo

import pytest

from bridge import llm, reminders
from config import settings

KEY = os.environ.get("LIVE_ANTHROPIC_API_KEY", "")
pytestmark = pytest.mark.skipif(not KEY, reason="needs LIVE_ANTHROPIC_API_KEY")

TZ = ZoneInfo("Europe/Moscow")
SAT = dt.datetime(2026, 10, 31, 12, 5, tzinfo=TZ)
MON = dt.datetime(2026, 11, 2, 8, 0, tzinfo=TZ)
NYE = dt.datetime(2026, 12, 31, 23, 30, tzinfo=TZ)


@pytest.fixture(autouse=True)
def real_key(monkeypatch):
    monkeypatch.setattr(settings, "anthropic_api_key", KEY)


@pytest.mark.parametrize("now,text,date,time,duration", [
    (SAT, "завтра в 15 созвон", "2026-11-01", "15:00", None),
    (SAT, "сегодня вечером позвонить врачу", "2026-10-31", "19:00", None),
    (SAT, "через 30 минут выключить духовку", "2026-10-31", "12:35", None),
    (SAT, "через неделю сдать отчёт", "2026-11-07", None, None),
    (SAT, "в пятницу в половине одиннадцатого отправить договор", "2026-11-06", "10:30", None),
    (SAT, "завтра без пятнадцати девять такси", "2026-11-01", "08:45", None),
    (SAT, "завтра в полдень обед с машей", "2026-11-01", "12:00", None),
    (SAT, "пятнадцатого ноября оплатить аренду", "2026-11-15", None, None),
    (SAT, "встреча с банком пятого ноября с четырнадцати до шестнадцати", "2026-11-05", "14:00", 120),
    (SAT, "в субботу в 18 кино", "2026-10-31", "18:00", None),            # today, still ahead
    (SAT, "в субботу в 10 теннис", "2026-11-07", "10:00", None),          # today, already past
    (MON, "в понедельник в 10 планёрка", "2026-11-02", "10:00", None),
    (MON, "на следующей неделе в среду в 11 стоматолог", "2026-11-11", "11:00", None),
    (NYE, "завтра в 9 поздравить маму", "2027-01-01", "09:00", None),     # year rollover
    (NYE, "третьего января оплатить интернет", "2027-01-03", None, None),
    (SAT, "напомни на двадцать восьмое февраля страховку", "2027-02-28", None, None),
])
async def test_dates(now, text, date, time, duration):
    p = reminders.parse_result(await llm.parse_reminder(text, now), now)
    assert p.day.isoformat() == date, (text, p)
    assert (p.start.strftime("%H:%M") if p.start else None) == time, (text, p)
    if duration:
        assert p.duration_min == duration, (text, p)


@pytest.mark.parametrize("text", [
    "купить молоко",                       # no date
    "поставь напоминание на завтра в 12",  # no subject
    "вчера в пять купить хлеб",            # in the past
])
async def test_asks_instead_of_guessing(text):
    with pytest.raises(reminders.Clarify):
        reminders.parse_result(await llm.parse_reminder(text, SAT), SAT)


async def test_fixes_a_speech_recognition_mistake():
    p = reminders.parse_result(await llm.parse_reminder("шестого ноября в девять сорок шенамонтаж", SAT), SAT)
    assert p.title == "Шиномонтаж"
