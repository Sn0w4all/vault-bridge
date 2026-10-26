from vault_bridge.pull import pull


def rec(msg_id, md="hi", version=1, group=None, files=None, deleted=False):
    return {
        "chat_id": -100123, "msg_id": msg_id, "group_key": group or str(msg_id),
        "block": "work", "version": version, "md": md, "files": files or [],
        "created_at": "2026-10-26T05:00:00+00:00", "edited_at": None,
        "deleted": deleted, "link": f"https://t.me/c/123/{msg_id}",
    }


def test_pull_writes_note_files_and_acks(cfg):
    from tests.conftest import FakeClient

    f = {"name": "11_photo.jpg", "size": 3, "status": "ok"}
    big = {"name": "12_movie.mp4", "size": 50 * 1024 * 1024, "status": "too_big"}
    client = FakeClient(
        records=[rec(11, "caption", group="alb", files=[f]), rec(12, "", group="alb", files=[big])],
        files={"11_photo.jpg": b"jpg"},
    )
    stats = pull(client, cfg)

    inbox = cfg.vault / "Inbox/Work"
    notes = list(inbox.glob("*.md"))
    assert stats.notes == 1 and len(notes) == 1
    text = notes[0].read_text()
    assert notes[0].name.endswith("_11.md")
    assert "source: tg" in text and "compiled: false" in text and "tg_msg_ids: [11, 12]" in text
    assert "![[11_photo.jpg]]" in text and "больше лимита" in text
    assert (inbox / "_files/11_photo.jpg").read_bytes() == b"jpg"
    assert {(a["msg_id"], a["version"]) for a in client.acked} == {(11, 1), (12, 1)}


def test_pull_is_idempotent_after_crash_before_ack(cfg):
    from tests.conftest import FakeClient

    class CrashOnAck(FakeClient):
        def ack(self, items):
            raise ConnectionError("tunnel dropped")

    try:
        pull(CrashOnAck(records=[rec(5, "first")]), cfg)
    except ConnectionError:
        pass
    pull(FakeClient(records=[rec(5, "first")]), cfg)
    notes = list((cfg.vault / "Inbox/Work").glob("*.md"))
    assert len(notes) == 1 and "first" in notes[0].read_text()


def test_edit_rewrites_same_note_and_resets_compiled(cfg):
    from tests.conftest import FakeClient

    pull(FakeClient(records=[rec(7, "v1")]), cfg)
    note = next((cfg.vault / "Inbox/Work").glob("*.md"))
    note.write_text(note.read_text().replace("compiled: false", "compiled: true"))
    pull(FakeClient(records=[rec(7, "v2", version=2)]), cfg)
    text = note.read_text()
    assert "v2" in text and "v1" not in text and "compiled: false" in text


def test_deleted_message_marks_note(cfg):
    from tests.conftest import FakeClient

    pull(FakeClient(records=[rec(9, "", version=2, deleted=True)]), cfg)
    text = next((cfg.vault / "Inbox/Work").glob("*.md")).read_text()
    assert "deleted: true" in text
