import datetime as dt

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiogram.types import Chat, Document, Message, MessageEntity, User

from bridge import db, handlers
from bridge.api import build_app


@pytest.fixture
async def fresh_db(tmp_path):
    db.configure(str(tmp_path / "b.db"))
    await db.init_db()


async def _put(msg_id, md="x", group=None):
    await db.upsert(chat_id=-100777, msg_id=msg_id, group_key=group or str(msg_id), block="work",
                    md=md, files=[], created_at=db.now(), edited_at=None)


async def test_versioned_ack_keeps_mid_sync_edits_pending(fresh_db):
    await _put(1)
    (row,) = await db.pending()
    await _put(1, "edited")  # edit lands after the Mac fetched v1
    assert await db.ack([(-100777, 1, row["version"])]) == []
    (row2,) = await db.pending()
    assert row2["md"] == "edited" and row2["version"] == 2
    assert await db.ack([(-100777, 1, 2)]) == [(-100777, 1)]
    assert await db.pending() == []


async def test_pending_returns_whole_album(fresh_db):
    await _put(10, group="alb")
    await _put(11, group="alb")
    await db.ack([(-100777, 10, 1), (-100777, 11, 1)])
    await _put(11, "edited", group="alb")
    assert [r["msg_id"] for r in await db.pending()] == [10, 11]


async def test_mark_deleted(fresh_db):
    await _put(3)
    await db.ack([(-100777, 3, 1)])
    assert await db.mark_deleted(-100777, 3)
    (row,) = await db.pending()
    assert row["deleted"] and row["md"] == ""


class FakeBot:
    def __init__(self):
        self.reactions = []

    async def set_message_reaction(self, chat_id, message_id, reaction):
        self.reactions.append(message_id)


async def test_api_auth_pending_ack(fresh_db):
    await _put(5, "hello")
    bot = FakeBot()
    async with TestClient(TestServer(build_app(bot))) as c:
        assert (await c.get("/pending")).status == 401
        h = {"Authorization": "Bearer secret"}
        body = await (await c.get("/pending", headers=h)).json()
        (r,) = body["records"]
        assert r["md"] == "hello" and r["link"] == "https://t.me/c/777/5"
        res = await c.post("/ack", headers=h, json={"items": [
            {"chat_id": r["chat_id"], "msg_id": 5, "version": r["version"]}]})
        assert (await res.json())["acked"] == 1
        # Encoded traversal is reduced to a bare name inside files_dir.
        assert (await c.get("/files/..%2F..%2Fpyproject.toml", headers=h)).status == 404
        assert (await c.get("/files/nope.jpg", headers=h)).status == 404


def _msg(**kw):
    base = dict(
        message_id=50, date=dt.datetime(2026, 10, 26, tzinfo=dt.timezone.utc),
        chat=Chat(id=-100777, type="supergroup"), from_user=User(id=42, is_bot=False, first_name="A"),
        message_thread_id=2, is_topic_message=True,
    )
    base.update(kw)
    return Message(**base)


def test_routing_and_rendering():
    m = _msg(text="hi **", entities=[MessageEntity(type="bold", offset=0, length=2)])
    assert handlers._vault_block(m) == "work"
    assert handlers.render_md(m) == "**hi** **"
    assert handlers._vault_block(_msg(text="x", message_thread_id=5)) is None  # tech topic
    assert handlers._vault_block(_msg(text="x", from_user=User(id=1, is_bot=False, first_name="B"))) is None


def test_too_big_file_is_flagged():
    doc = Document(file_id="f", file_unique_id="u", file_name="../big file?.zip", file_size=30 * 1024 * 1024)
    (f,) = handlers.collect_files(_msg(document=doc))
    assert f["status"] == "too_big" and f["name"] == "50_big file_.zip"
