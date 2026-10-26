"""HTTP client for the VPS bridge API (see vps/bridge/api.py for the contract)."""
from __future__ import annotations

from typing import Any

import httpx


class Gone(Exception):
    """The Telegram message to edit no longer exists."""


class BridgeClient:
    def __init__(self, base_url: str, token: str) -> None:
        self.http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(60.0, connect=15.0),
            transport=httpx.HTTPTransport(retries=3),
        )

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        r = self.http.post(path, json=body)
        r.raise_for_status()
        return r.json()

    def health(self) -> dict[str, Any]:
        r = self.http.get("/health")
        r.raise_for_status()
        return r.json()

    def pending(self) -> list[dict[str, Any]]:
        r = self.http.get("/pending")
        r.raise_for_status()
        return r.json()["records"]

    def file(self, name: str) -> bytes | None:
        r = self.http.get(f"/files/{name}")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.content

    def ack(self, items: list[dict[str, int]]) -> int:
        return self._post("/ack", {"items": items})["acked"]

    def send(self, block: str, html: str) -> int:
        return self._post("/send", {"block": block, "html": html})["msg_id"]

    def edit(self, msg_id: int, html: str) -> None:
        r = self.http.post("/edit", json={"msg_id": msg_id, "html": html})
        if r.status_code == 404:
            raise Gone(msg_id)
        r.raise_for_status()

    def delete(self, msg_id: int) -> None:
        self._post("/delete", {"msg_id": msg_id})

    def notify(self, text: str) -> None:
        self._post("/notify", {"text": text})

    def close(self) -> None:
        self.http.close()
