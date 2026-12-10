"""事件去重键与内容 hash 的稳定性回归。

两个缺陷同源——「键或摘要按了跟库里不同的东西算」：
1. ``legacy:`` 兜底键用了 ``repr(event)``，含对象内存地址，每次调用都不同，
   于是 ``events`` 的唯一约束永不触发，同一条消息可以无限重复入库。
2. ``content_hash`` 按全文算，而 ``events.content`` 只存前 1200 字，导致
   「前 1200 字相同、后面不同」的两条记录 hash 不同，去重判断与库里内容对不上。
"""

import asyncio
import hashlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.adapter.events import InboundEvent  # noqa: E402
from core.event_adapter import EventAdapter  # noqa: E402
from core.storage import Database  # noqa: E402


class _Event:
    """模拟没有 platform_id / message_id 的旧式事件。"""

    def __init__(self, text="同一条消息", session="s-1"):
        self.message_str = text
        self.message_type = "group"
        self.session_id = session
        self.message_id = ""
        self.raw_message = text
        self.unified_msg_origin = "qq:group:s-1"


class InboundEventHashTests(unittest.TestCase):
    def test_content_hash_uses_the_stored_truncation(self):
        content = "甲" * 2000
        event = InboundEvent(
            account_id="a",
            source_type="comment",
            source_event_id="e1",
            actor_id="u1",
            content=content,
        )
        expected = hashlib.sha256(content[:1200].encode("utf-8")).hexdigest()[:32]
        self.assertEqual(event.content_hash, expected)


class LegacyEventDedupTests(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.db = Database(self.db_path)
        asyncio.run(self.db.open())
        self.adapter = EventAdapter(self.db)

    def tearDown(self):
        asyncio.run(self.db.close())
        os.close(self.db_fd)
        os.unlink(self.db_path)

    def test_same_legacy_event_hits_the_unique_constraint(self):
        async def run():
            # 两个实例必须同时存活：否则前一个被回收后新对象可能复用同一地址，
            # 老实现按 id(repr) 算出的键会「碰巧」相同，测不出缺陷。
            first, second = _Event(), _Event()
            await self.adapter.ingest_message_event(first)
            with self.assertRaises(Exception):
                await self.adapter.ingest_message_event(second)
            rows = await self.db.fetch_all("SELECT source_event_id FROM events")
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["source_event_id"].startswith("legacy:"))
            self.assertEqual(first.session_id, second.session_id)

        asyncio.run(run())

    def test_different_content_gets_a_different_key(self):
        async def run():
            await self.adapter.ingest_message_event(_Event(text="A"))
            await self.adapter.ingest_message_event(_Event(text="B"))
            rows = await self.db.fetch_all(
                "SELECT source_event_id FROM events ORDER BY id"
            )
            self.assertEqual(len(rows), 2)
            self.assertNotEqual(rows[0]["source_event_id"], rows[1]["source_event_id"])

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
