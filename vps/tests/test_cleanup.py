import asyncio
import os
import time
from unittest.mock import AsyncMock

import pytest

from bridge import cleanup, db
from config import settings

CHAT = -100777
DAY = 86400


@pytest.fixture
async def root(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()
    files = tmp_path / "files"
    files.mkdir()
    monkeypatch.setattr(settings, "files_dir", str(files))
    monkeypatch.setattr(settings, "files_keep_days", 7)
    return files


def attachment(root, name, age_days=30):
    path = root / name
    path.write_bytes(b"x" * 10)
    old = time.time() - age_days * DAY
    os.utime(path, (old, old))
    return {"name": name, "file_id": "f", "size": 10, "status": "ok"}


async def put(msg_id, files, group=None):
    await db.upsert(chat_id=CHAT, msg_id=msg_id, group_key=group or str(msg_id), block="work",
                    md="", files=files, created_at=db.now(), edited_at=None)


async def deliver(msg_id):
    await db.ack([(CHAT, msg_id, r["version"]) for r in await db.pending() if r["msg_id"] == msg_id])


async def test_delivered_old_file_is_removed(root):
    await put(5, [attachment(root, "5_photo_a.jpg")])
    await deliver(5)
    assert await cleanup.cleanup_once() == 1
    assert list(root.iterdir()) == []


async def test_recent_file_stays_as_a_safety_margin(root):
    await put(5, [attachment(root, "5_photo_a.jpg", age_days=2)])
    await deliver(5)
    assert await cleanup.cleanup_once() == 0


async def test_undelivered_file_stays_however_old(root):
    await put(5, [attachment(root, "5_photo_a.jpg", age_days=300)])
    assert await cleanup.cleanup_once() == 0


async def test_album_sibling_of_an_undelivered_message_stays(root):
    await put(11, [attachment(root, "11_a.jpg")], group="alb")
    await put(12, [attachment(root, "12_b.jpg")], group="alb")
    await deliver(11)
    await deliver(12)
    await put(12, [{"name": "12_b.jpg", "file_id": "f", "size": 10, "status": "ok"}], group="alb")
    assert await cleanup.cleanup_once() == 0       # the Mac rebuilds the whole album


async def test_voice_waiting_for_text_stays_even_if_delivered(root):
    await put(5, [attachment(root, "5_voice_a.ogg")])
    await deliver(5)
    assert await cleanup.cleanup_once() == 0


async def test_voice_with_text_can_go(root):
    f = attachment(root, "5_voice_a.ogg")
    await put(5, [{**f, "transcript": "текст"}])
    await deliver(5)
    assert await cleanup.cleanup_once() == 1


async def test_voice_that_gave_up_can_go(root):
    f = attachment(root, "5_voice_a.ogg")
    await put(5, [{**f, "stt_state": "failed"}])
    await deliver(5)
    assert await cleanup.cleanup_once() == 1


async def test_orphans_go_but_subfolders_are_left_alone(root):
    attachment(root, "7_doc.pdf.part")
    (root / "folder").mkdir()
    assert await cleanup.cleanup_once() == 1
    assert [p.name for p in root.iterdir()] == ["folder"]


async def test_missing_folder_is_not_an_error(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "b.db"))
    monkeypatch.setattr(settings, "files_dir", str(tmp_path / "nothing"))
    assert await cleanup.cleanup_once() == 0


async def test_zero_days_turns_it_off(root, monkeypatch):
    monkeypatch.setattr(settings, "files_keep_days", 0)
    attachment(root, "7_doc.pdf")
    await cleanup.cleanup_loop()              # returns at once
    assert len(list(root.iterdir())) == 1


async def test_loop_survives_errors(root, monkeypatch):
    calls = AsyncMock(side_effect=RuntimeError("disk"))
    monkeypatch.setattr(cleanup, "cleanup_once", calls)
    monkeypatch.setattr(settings, "files_cleanup_interval_sec", 0.001)
    task = asyncio.create_task(cleanup.cleanup_loop())
    while calls.await_count < 3:
        await asyncio.sleep(0.001)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
