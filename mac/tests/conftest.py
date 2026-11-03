from __future__ import annotations

from pathlib import Path

import pytest

from vault_bridge.config import Block, Config
from vault_bridge.state import State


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
    )


@pytest.fixture
def state(tmp_path: Path) -> State:
    return State(tmp_path / "state.db")
