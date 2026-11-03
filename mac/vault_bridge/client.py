"""HTTP client for the VPS bridge API: the Mac only checks it and sends the wiki report."""
from __future__ import annotations

from typing import Any

import httpx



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

    def notify(self, text: str) -> None:
        self._post("/notify", {"text": text})

    def close(self) -> None:
        self.http.close()
