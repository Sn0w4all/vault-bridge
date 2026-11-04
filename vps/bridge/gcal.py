"""Google Calendar over plain REST with a service account.

Events carry a deterministic id (hash of chat_id:msg_id), so a retry after a crash or a
timeout updates the same event instead of duplicating it. Only transient failures are
flagged retryable; permission and request errors are final.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import threading
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import aiohttp

from config import settings

SCOPE = "https://www.googleapis.com/auth/calendar.events"
API = "https://www.googleapis.com/calendar/v3/calendars"

TokenFn = Callable[[], Awaitable[str]]


class CalendarError(Exception):
    """`permanent` = retrying will not help (no access, bad request)."""

    def __init__(self, message: str, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


def event_id(chat_id: int, msg_id: int) -> str:
    """Calendar ids allow a-v and 0-9 (base32hex), 5-1024 chars: 32 chars from a SHA-1."""
    digest = hashlib.sha1(f"{chat_id}:{msg_id}".encode()).digest()
    return base64.b32hexencode(digest).decode().lower().rstrip("=")


def service_account_token_fn(path: str) -> TokenFn:
    """Blocking google-auth refresh, moved to a thread; the token is cached until expiry."""
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    lock = threading.Lock()
    creds: Any = None

    def refresh() -> str:
        nonlocal creds
        with lock:
            if creds is None:
                creds = service_account.Credentials.from_service_account_file(path, scopes=[SCOPE])
            if not creds.valid:
                creds.refresh(Request())
            return str(creds.token)

    async def token() -> str:
        try:
            return await asyncio.to_thread(refresh)
        except Exception as exc:  # noqa: BLE001 — network or auth hiccup: retried by the caller
            raise CalendarError(f"google auth failed: {exc!r}") from exc

    return token


class GoogleCalendar:
    def __init__(self, calendar_id: str, token_fn: TokenFn, base_url: str = API) -> None:
        self._cal = calendar_id
        self._token = token_fn
        self._base = base_url

    @classmethod
    def from_settings(cls) -> GoogleCalendar:
        return cls(settings.google_calendar_id, service_account_token_fn(settings.google_sa_file))

    async def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        token = await self._token()
        url = f"{self._base}/{quote(self._cal, safe='')}{path}"
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30), trust_env=True
            ) as session:
                async with session.request(
                    method, url, json=body, headers={"Authorization": f"Bearer {token}"}
                ) as resp:
                    raw = await resp.text()
                    status = resp.status
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise CalendarError(f"calendar unreachable: {exc!r}") from exc
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        return status, data if isinstance(data, dict) else {}

    @staticmethod
    def _fail(status: int, data: dict[str, Any]) -> CalendarError:
        err = data.get("error") or {}
        message = err.get("message", "") if isinstance(err, dict) else str(err)
        reasons = " ".join(e.get("reason", "") for e in (err.get("errors") or [])) if isinstance(err, dict) else ""
        transient = status in (408, 429) or status >= 500 or "ateLimit" in reasons
        return CalendarError(f"calendar {status}: {message}", permanent=not transient)

    async def upsert(self, eid: str, body: dict[str, Any]) -> None:
        """Create the event, or update it if it already exists (also revives a deleted one)."""
        body = {**body, "id": eid, "status": "confirmed"}
        status, data = await self._request("PUT", f"/events/{eid}", body)
        if status == 200:
            return
        if status != 404:
            raise self._fail(status, data)
        status, data = await self._request("POST", "/events", body)
        if status == 200:
            return
        if status == 409:  # created by a concurrent attempt between our PUT and POST
            status, data = await self._request("PUT", f"/events/{eid}", body)
            if status == 200:
                return
        raise self._fail(status, data)

    async def delete(self, eid: str) -> None:
        status, data = await self._request("DELETE", f"/events/{eid}")
        if status not in (200, 204, 404, 410):
            raise self._fail(status, data)

    async def list_events(self, time_min: str, time_max: str) -> list[dict[str, Any]]:
        """Every event between two RFC 3339 instants, recurring ones as single instances."""
        items: list[dict[str, Any]] = []
        token = ""
        while True:
            query = (f"/events?singleEvents=true&maxResults=2500&timeMin={quote(time_min)}"
                     f"&timeMax={quote(time_max)}")
            if token:
                query += f"&pageToken={quote(token)}"
            status, data = await self._request("GET", query)
            if status != 200:
                raise self._fail(status, data)
            items += [e for e in data.get("items", []) if e.get("status") != "cancelled"]
            token = str(data.get("nextPageToken") or "")
            if not token:
                return items

    async def check(self) -> None:
        """Cheap access probe: lists one event. Raises CalendarError if the calendar is unusable."""
        status, data = await self._request("GET", "/events?maxResults=1")
        if status != 200:
            raise self._fail(status, data)


_calendar: GoogleCalendar | None = None


def get_calendar() -> GoogleCalendar:
    global _calendar
    if _calendar is None:
        _calendar = GoogleCalendar.from_settings()
    return _calendar
