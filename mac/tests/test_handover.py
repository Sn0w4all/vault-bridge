"""Stage 3: the Mac hands sending over to the bot, and can take it back."""
import argparse
import contextlib
import json
from dataclasses import replace

import httpx
import pytest

import publish_state
import sync
from tests.conftest import FakeClient
from vault_bridge.compile import CompileStats
from vault_bridge.notes import set_tags
from vault_bridge.pull import PullStats
from vault_bridge.push import PushStats, push
from vault_bridge.state import State
from vault_bridge.tags import TagStats


class Api(FakeClient):
    notes: list[str] = []

    def __init__(self, url, token):
        super().__init__()

    def health(self):
        pass

    def notify(self, text):
        Api.notes.append(text)

    def close(self):
        pass


def args(**kw):
    base = dict(config="x", if_due=False, once=True, baseline=False, force_push=False,
                no_push=False, no_compile=False)
    return argparse.Namespace(**(base | kw))


@pytest.fixture
def run(cfg, tmp_path, monkeypatch):
    Api.notes = []
    calls = []

    @contextlib.contextmanager
    def api(_):
        yield "http://x"

    monkeypatch.setattr(sync, "HOME", tmp_path)
    monkeypatch.setattr(sync, "_api", api)
    monkeypatch.setattr(sync, "BridgeClient", Api)
    monkeypatch.setattr(sync, "pull", lambda c, cf: calls.append("pull") or PullStats())
    monkeypatch.setattr(sync, "push", lambda *a, **k: calls.append("push") or PushStats())
    monkeypatch.setattr(sync, "compile_all", lambda *a: calls.append("compile") or CompileStats())
    monkeypatch.setattr(sync, "tag_all", lambda *a: calls.append("tags") or TagStats())

    def go(**config):
        monkeypatch.setattr(sync.config_mod, "load", lambda path: replace(cfg, **config))
        assert sync.run(args()) == 0
        return calls

    return go


def test_mac_sends_nothing_once_the_bot_took_over(run, tmp_path):
    assert run(push_enabled=False) == ["pull", "compile", "tags"]
    assert State(tmp_path / "state.db").get("last_success")
    assert "из волта" not in Api.notes[-1]


def test_mac_still_sends_by_default_so_rollback_works(run):
    assert run() == ["pull", "push", "compile", "tags"]
    assert "из волта" in Api.notes[-1]


def bot_api():
    store = {}

    def handle(request):
        if request.method == "POST":
            store.update(json.loads(request.content)["notes"])
            return httpx.Response(200, json={"saved": len(store)})
        return httpx.Response(200, json={"notes": store})

    return store, httpx.Client(base_url="http://bot", transport=httpx.MockTransport(handle))


def note(cfg, rel, text):
    p = cfg.vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_state_goes_to_the_bot_and_back_without_resending(cfg, state, tmp_path):
    note(cfg, "Work/a.md", "текст\n")
    long = note(cfg, "Work/b.md", "слово " * 1000)
    client = FakeClient()
    push(client, state, cfg)
    store, api = bot_api()
    assert publish_state.to_bot(api, state) == 2
    assert store["Work/b.md"]["block"] == "work" and len(store["Work/b.md"]["msg_ids"]) == 2

    fresh = State(tmp_path / "rolled-back.db")
    assert publish_state.from_bot(api, fresh) == 2
    again = FakeClient()
    push(again, fresh, cfg)
    assert again.sent == [] and again.edits == []              # rollback sends nothing again

    long.write_text("новый текст\n", encoding="utf-8")
    push(again, fresh, cfg)
    assert len(again.edits) == 1 and len(again.deleted) == 1   # and it edits the old posts


def test_note_the_bot_sent_while_the_mac_was_off_comes_back(cfg, state):
    note(cfg, "Work/a.md", "текст\n")
    from vault_bridge.notes import content_hash
    _, api = bot_api()
    api.post("/published", content=json.dumps({"notes": {"Work/a.md": {
        "block": "work", "hash": content_hash("текст\n"), "msg_ids": [7]}}}))
    publish_state.from_bot(api, state)
    client = FakeClient()
    push(client, state, cfg)
    assert client.sent == [] and state.note("Work/a.md").msg_ids == [7]


def test_tagged_note_stays_unchanged_after_rollback(cfg, state):
    p = note(cfg, "Work/a.md", "текст\n")
    push(FakeClient(), state, cfg)
    p.write_text(set_tags("текст\n", ["work"]), encoding="utf-8")
    client = FakeClient()
    push(client, state, cfg)
    assert client.edits == [] and client.sent == []
