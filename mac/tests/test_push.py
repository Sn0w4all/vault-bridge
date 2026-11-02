import pytest

from tests.conftest import FakeClient
from vault_bridge.push import TooManyChanges, push


def write(cfg, rel, text):
    p = cfg.vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def test_new_then_changed_note_edits_in_place(cfg, state):
    write(cfg, "Work/Plan.md", "first")
    c = FakeClient()
    s = push(c, state, cfg)
    assert s.sent == 1 and c.sent[0][0] == "work" and "Plan" in c.sent[0][1]

    s = push(c, state, cfg)
    assert s.sent == 0 and s.edited == 0  # unchanged → nothing

    write(cfg, "Work/Plan.md", "second")
    s = push(c, state, cfg)
    assert s.edited == 1 and c.edits[0][0] == 1001 and "second" in c.edits[0][1]
    assert len(c.sent) == 1


def test_skips_tg_sourced_inbox_wiki_and_other_folders(cfg, state):
    write(cfg, "Work/raw.md", "---\nsource: tg\n---\nx")
    write(cfg, "Inbox/Work/a.md", "x")
    write(cfg, "Wiki/Work/b.md", "x")
    write(cfg, "Random/c.md", "x")
    write(cfg, "Work/.hidden/d.md", "x")
    c = FakeClient()
    push(c, state, cfg)
    assert c.sent == []


def test_baseline_sends_nothing_then_only_changes(cfg, state):
    write(cfg, "Work/old.md", "old")
    push(None, state, cfg, baseline=True)
    c = FakeClient()
    push(c, state, cfg)
    assert c.sent == []
    write(cfg, "Personal/new.md", "new")
    push(c, state, cfg)
    assert [b for b, _ in c.sent] == ["personal"]


def test_gone_message_is_resent(cfg, state):
    write(cfg, "Work/n.md", "a")
    c = FakeClient()
    push(c, state, cfg)
    c.gone.add(1001)
    write(cfg, "Work/n.md", "b")
    push(c, state, cfg)
    assert len(c.sent) == 2 and state.note("Work/n.md").msg_ids == [1002]


def test_crash_mid_multipart_resumes_without_duplicates(cfg, state):
    long = "\n\n".join("абзац " * 120 for _ in range(30))
    write(cfg, "Work/long.md", long)
    c = FakeClient()
    c.fail_after_sends = 1
    with pytest.raises(ConnectionError):
        push(c, state, cfg)
    first = state.note("Work/long.md")
    assert first.hash is None and first.msg_ids == [1001]

    c.fail_after_sends = None
    push(c, state, cfg)
    done = state.note("Work/long.md")
    assert done.hash is not None
    assert c.edits[0][0] == 1001  # part 1 re-used, not re-sent
    assert len(c.sent) == len(done.msg_ids)


def test_canvas_is_pushed_as_text(cfg, state):
    write(cfg, "Work/board.canvas", '{"nodes":[{"id":"a","type":"text","text":"идея","x":0,"y":0,"width":1,"height":1}],"edges":[]}')
    c = FakeClient()
    push(c, state, cfg)
    assert "🗺" in c.sent[0][1] and "идея" in c.sent[0][1]


def test_safety_valve(cfg, state):
    for i in range(6):
        write(cfg, f"Work/n{i}.md", "x")
    with pytest.raises(TooManyChanges):
        push(FakeClient(), state, cfg)
    s = push(FakeClient(), state, cfg, force=True)
    assert s.sent == 6


def test_push_can_be_handed_over_to_the_bot(cfg, state, monkeypatch):
    from dataclasses import replace

    import sync

    called = []
    monkeypatch.setattr(sync, "push", lambda *a, **k: called.append(1))
    off = replace(cfg, push_enabled=False)
    from vault_bridge.compile import CompileStats
    from vault_bridge.pull import PullStats
    from vault_bridge.push import PushStats
    text = sync.report(off, PullStats(), PushStats(), CompileStats())
    assert "из волта" not in text
