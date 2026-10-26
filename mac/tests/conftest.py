from __future__ import annotations

from pathlib import Path

import pytest

from vault_bridge.config import Block, Config
from vault_bridge.state import State


class FakeClient:
    """In-memory stand-in for BridgeClient that records every call."""

    def __init__(self, records=None, files=None):
        self.records = records or []
        self.files = files or {}
        self.acked: list[dict] = []
        self.sent: list[tuple[str, str]] = []
        self.edits: list[tuple[int, str]] = []
        self.deleted: list[int] = []
        self.gone: set[int] = set()
        self.next_id = 1000
        self.fail_after_sends: int | None = None

    def pending(self):
        return self.records

    def file(self, name):
        return self.files.get(name)

    def ack(self, items):
        self.acked += items
        return len(items)

    def send(self, block, html):
        if self.fail_after_sends is not None and len(self.sent) >= self.fail_after_sends:
            raise ConnectionError("network down")
        self.next_id += 1
        self.sent.append((block, html))
        return self.next_id

    def edit(self, msg_id, html):
        from vault_bridge.client import Gone

        if msg_id in self.gone:
            raise Gone(msg_id)
        self.edits.append((msg_id, html))

    def delete(self, msg_id):
        self.deleted.append(msg_id)


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    v = tmp_path / "vault"
    (v / ".obsidian").mkdir(parents=True)
    return v


@pytest.fixture
def cfg(vault: Path) -> Config:
    return Config(
        vault=vault,
        api_token="t",
        blocks={
            "work": Block("work", "Работа", "Work", "Inbox/Work", "Wiki/Work"),
            "personal": Block("personal", "Личное", "Personal", "Inbox/Personal", "Wiki/Personal"),
        },
        max_push_per_run=5,
    )


@pytest.fixture
def state(tmp_path: Path) -> State:
    return State(tmp_path / "state.db")
