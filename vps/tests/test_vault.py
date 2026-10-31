import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bridge import db, vault
from bridge.api import build_app
from config import settings

CHAT = -100777
CREATED = "2026-10-26T05:00:00+00:00"


@pytest.fixture
async def env(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()
    files = tmp_path / "files"
    files.mkdir()
    monkeypatch.setattr(settings, "vault_dir", str(tmp_path / "vault"))
    monkeypatch.setattr(settings, "files_dir", str(files))
    monkeypatch.setattr(settings, "vault_uid", -1)
    return SimpleNamespace(root=tmp_path / "vault" / "TWH/Inbox", files=files, bot=AsyncMock())


async def put(msg_id, md="hi", block="work", group=None, files=(), edited=None):
    await db.upsert(chat_id=CHAT, msg_id=msg_id, group_key=group or str(msg_id), block=block,
                    md=md, files=list(files), created_at=CREATED, edited_at=edited)


def attachment(env, name, data=b"x", size=None):
    (env.files / name).write_bytes(data)
    return {"name": name, "file_id": "f", "size": size or len(data), "status": "ok"}


def reactions(bot):
    return [c.kwargs["reaction"][0].emoji for c in bot.set_message_reaction.await_args_list]


async def test_note_is_written_marked_delivered_and_receipted(env):
    await put(5, "текст")
    assert await vault.write_pending(env.bot) == 1

    note = env.root / "Work/2026-10-26_5.md"
    text = note.read_text()
    assert "source: tg\nblock: work\ntg_msg_ids: [5]" in text
    assert "created: 2026-10-26T08:00:00+03:00" in text      # server tz does not matter
    assert "compiled: false" in text and text.endswith("---\nтекст\n")
    assert await db.pending() == []
    assert reactions(env.bot) == ["👌"]
    assert await vault.write_pending(env.bot) == 0           # nothing to redo


@pytest.mark.parametrize("block,folder", [("work", "Work"), ("personal", "Pers"), ("resources", "Files")])
async def test_blocks_map_to_inbox_folders(env, block, folder):
    await put(5, block=block)
    await vault.write_pending(env.bot)
    assert (env.root / folder / "2026-10-26_5.md").is_file()


async def test_album_becomes_one_note(env):
    await put(11, "первый", group="alb", files=[attachment(env, "11_a.jpg")])
    await put(12, "", group="alb", files=[attachment(env, "12_b.jpg")])
    assert await vault.write_pending(env.bot) == 1
    text = (env.root / "Work/2026-10-26_11.md").read_text()
    assert "tg_msg_ids: [11, 12]" in text and "![[11_a.jpg]]" in text and "![[12_b.jpg]]" in text
    assert (env.root / "Work/_files/12_b.jpg").read_bytes() == b"x"


async def test_edit_rewrites_the_same_note_and_reopens_compile(env):
    await put(5, "v1")
    await vault.write_pending(env.bot)
    note = env.root / "Work/2026-10-26_5.md"
    note.write_text(note.read_text().replace("compiled: false", "compiled: true"))

    await put(5, "v2", edited="2026-10-26T06:00:00+00:00")
    await vault.write_pending(env.bot)
    text = note.read_text()
    assert "v2" in text and "v1" not in text and "compiled: false" in text
    assert "edited: 2026-10-26T09:00:00+03:00" in text
    assert len(list((env.root / "Work").glob("*.md"))) == 1


async def test_transcript_arriving_later_rewrites_the_note(env):
    f = attachment(env, "5_voice_x.ogg")
    await put(5, "", files=[f])
    await vault.write_pending(env.bot)
    await db.set_files(CHAT, 5, [{**f, "transcript": "купить молоко"}])
    await vault.write_pending(env.bot)
    text = (env.root / "Work/2026-10-26_5.md").read_text()
    assert "🎙 купить молоко" in text and "![[5_voice_x.ogg]]" in text


async def test_file_over_the_sync_limit_stays_in_telegram(env):
    big = attachment(env, "5_big.mp4", size=6 * 1024 * 1024)
    await put(5, "", files=[big])
    await vault.write_pending(env.bot)
    text = (env.root / "Work/2026-10-26_5.md").read_text()
    assert "больше лимита Obsidian Sync" in text and "https://t.me/c/777/5" in text
    assert not (env.root / "Work/_files/5_big.mp4").exists()


async def test_vanished_file_is_reported_not_fatal(env):
    await put(5, "", files=[{"name": "5_gone.jpg", "file_id": "f", "size": 3, "status": "ok"}])
    assert await vault.write_pending(env.bot) == 1
    assert "потерян на сервере" in (env.root / "Work/2026-10-26_5.md").read_text()


async def test_existing_copy_survives_a_later_rewrite_without_source(env):
    f = attachment(env, "5_a.jpg")
    await put(5, "v1", files=[f])
    await vault.write_pending(env.bot)
    (env.files / "5_a.jpg").unlink()
    await put(5, "v2", files=[f])
    await vault.write_pending(env.bot)
    assert "![[5_a.jpg]]" in (env.root / "Work/2026-10-26_5.md").read_text()


async def test_delete_replaces_the_note_text(env):
    await put(5, "секрет")
    await vault.write_pending(env.bot)
    await db.mark_deleted(CHAT, 5)
    await vault.write_pending(env.bot)
    text = (env.root / "Work/2026-10-26_5.md").read_text()
    assert "deleted: true" in text and "Удалено в Telegram" in text and "секрет" not in text


async def test_disk_failure_keeps_the_row_for_retry_and_blocks_nothing_else(env, monkeypatch):
    await put(5, "плохая")
    await put(6, "хорошая")
    real = vault.write_group

    def flaky(block, records):
        if records[0]["msg_id"] == 5:
            raise OSError("no space")
        return real(block, records)

    monkeypatch.setattr(vault, "write_group", flaky)
    assert await vault.write_pending(env.bot) == 1
    assert [r["msg_id"] for r in await db.pending()] == [5]

    monkeypatch.setattr(vault, "write_group", real)
    assert await vault.write_pending(env.bot) == 1
    assert await db.pending() == []


async def test_edit_during_write_stays_pending(env, monkeypatch):
    await put(5, "v1")
    real = vault.write_group

    def slow(block, records):
        path = real(block, records)
        import sqlite3
        c = sqlite3.connect(db._DB_PATH)
        c.execute("update inbox set version = version + 1, md = 'v2' where msg_id = 5")
        c.commit()
        c.close()
        return path

    monkeypatch.setattr(vault, "write_group", slow)
    await vault.write_pending(env.bot)
    assert [r["md"] for r in await db.pending()] == ["v2"]
    assert reactions(env.bot) == []


async def test_no_temp_files_remain(env):
    await put(5, "x", files=[attachment(env, "5_a.jpg")])
    await vault.write_pending(env.bot)
    assert [p.name for p in env.root.rglob(".*")] == []


async def test_files_and_folders_go_to_the_ob_user(env, monkeypatch):
    monkeypatch.setattr(settings, "vault_uid", 1000)
    owned = []
    monkeypatch.setattr(vault.os, "chown", lambda p, u, g: owned.append((Path(p).name, u, g)))
    await put(5, "x", files=[attachment(env, "5_a.jpg")])
    await vault.write_pending(env.bot)
    names = {n for n, u, g in owned if u == g == 1000}
    assert {"Work", "_files", ".5_a.jpg.tmp", ".2026-10-26_5.md.tmp"} <= names


async def test_api_stops_serving_the_queue_once_the_bot_writes_the_vault(env, monkeypatch):
    await put(5, "x")
    headers = {"Authorization": f"Bearer {settings.api_token}"}
    async with TestClient(TestServer(build_app(AsyncMock()))) as c:
        assert (await (await c.get("/pending", headers=headers)).json())["records"] == []
        monkeypatch.setattr(settings, "vault_dir", "")
        assert len((await (await c.get("/pending", headers=headers)).json())["records"]) == 1


async def test_loop_stays_off_without_vault_dir(env, monkeypatch):
    monkeypatch.setattr(settings, "vault_dir", "")
    await put(5, "x")
    await vault.vault_loop(env.bot)              # returns at once
    assert len(await db.pending()) == 1
