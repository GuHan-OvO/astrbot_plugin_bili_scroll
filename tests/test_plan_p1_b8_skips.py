"""P1 B8：无变化时跳过写回（seen_videos 账本与私信轮询尾部状态）。

- SeenVideoStore：已有行、increment=False 且八个合并值与现有行完全相等时 0 次 UPDATE；
  时间/标题/来源等任一变化正常更新且 watch_count 不增；increment=True 必更新并 +1；
  新建仍 INSERT；旧来源 import_many 重复导入等值也不再 UPDATE。
- 私信轮询：普通轮询无新消息、游标不变、状态不变时尾部不调用 _save_json；
  新消息、账号切换、轮询期间 reset 写入新会话号时持久化正确且不回滚。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import core.private_messages as pm  # noqa: E402
from core.storage.db import Database  # noqa: E402
from core.storage.stores import SeenVideoStore  # noqa: E402


_ROW_FIELDS = (
    "first_seen_at",
    "last_related_at",
    "title",
    "owner_mid",
    "owner_name",
    "tname",
    "last_source",
)


class SeenVideoSkipWriteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-b8-seen-")
        self.db = Database(os.path.join(self._tmp.name, "bilibot.sqlite3"))
        await self.db.open()
        self.store = SeenVideoStore(self.db)
        # 直接跟踪真实 sqlite 连接上执行的 SQL，统计实际发生的 INSERT/UPDATE。
        self.trace = []
        self.db._conn.set_trace_callback(self.trace.append)

    async def asyncTearDown(self):
        try:
            if self.db._conn is not None:
                self.db._conn.set_trace_callback(None)
        finally:
            await self.db.close()
            self._tmp.cleanup()

    def _statements(self, prefix):
        return [sql for sql in self.trace if sql.lstrip().upper().startswith(prefix)]

    def _inserts(self):
        return self._statements("INSERT")

    def _updates(self):
        return self._statements("UPDATE")

    def _clear_trace(self):
        self.trace.clear()

    async def _seed(self, bvid, *, seen_at=1000.0, **overrides):
        params = dict(
            seen_at=seen_at,
            title="原标题",
            owner_mid="42",
            owner_name="UP主",
            tname="知识",
            source="proactive_watch",
            increment=True,
        )
        params.update(overrides)
        self._clear_trace()
        created = await self.store.mark_seen(bvid, **params)
        self.assertTrue(created)
        self.assertEqual(len(self._inserts()), 1, "新记录必须 INSERT")
        self.assertEqual(self._updates(), [], "新记录不走 UPDATE")
        self._clear_trace()

    async def test_已有行等值非增量重复upsert零UPDATE且不新建(self):
        bvid = "BV1xx411c7mD"
        await self._seed(bvid)
        before = await self.store.get(bvid)
        self.assertEqual(before["watch_count"], 1)

        for round_index in range(3):
            created = await self.store.mark_seen(
                bvid,
                seen_at=1000.0,
                title="原标题",
                owner_mid="42",
                owner_name="UP主",
                tname="知识",
                source="proactive_watch",
                increment=False,
            )
            self.assertFalse(created, f"第 {round_index + 1} 次重复 upsert 不是新建")
            self.assertEqual(self._inserts(), [], "不得重复 INSERT")
            self.assertEqual(self._updates(), [], "等值非增量不得执行 UPDATE")
            self.assertEqual(await self.store.get(bvid), before, "行内容逐字段不变")
            self.assertEqual(await self.store.count(), 1)
            self._clear_trace()

        # 空字段按既有实现沿用旧值，合并结果仍与现有行相等 → 依旧跳过。
        created = await self.store.mark_seen(bvid, seen_at=1000.0, increment=False)
        self.assertFalse(created)
        self.assertEqual(self._updates(), [], "缺省字段沿用旧值仍属等值")
        self.assertEqual(self._inserts(), [])
        self.assertEqual(await self.store.get(bvid), before)
        self._clear_trace()

        # 旧来源重复导入（import_many 固定 increment=False）等值同样不写库。
        created_count = await self.store.import_many([
            {
                "bvid": bvid,
                "seen_at": 1000.0,
                "title": "原标题",
                "owner_mid": "42",
                "owner_name": "UP主",
                "tname": "知识",
                "source": "proactive_watch",
            }
        ])
        self.assertEqual(created_count, 0)
        self.assertEqual(self._updates(), [], "旧来源重复导入等值不得 UPDATE")
        self.assertEqual(self._inserts(), [])
        self.assertEqual(await self.store.get(bvid), before)

    async def test_非增量时任一字段变化正常UPDATE且watch_count不增(self):
        cases = [
            ("时间变晚", {"seen_at": 1005.0}, {"last_related_at": 1005.0, "first_seen_at": 1000.0}),
            ("时间变早", {"seen_at": 995.0}, {"first_seen_at": 995.0, "last_related_at": 1000.0}),
            ("标题变化", {"title": "新标题"}, {"title": "新标题"}),
            ("来源变化", {"source": "special_follow"}, {"last_source": "special_follow"}),
            ("UP mid 变化", {"owner_mid": "99"}, {"owner_mid": "99"}),
            ("UP 名变化", {"owner_name": "新UP"}, {"owner_name": "新UP"}),
            ("分区变化", {"tname": "生活"}, {"tname": "生活"}),
        ]
        for index, (label, change, expected) in enumerate(cases):
            with self.subTest(label=label):
                bvid = f"BVchange{index:05d}"
                await self._seed(bvid)
                before = await self.store.get(bvid)
                params = dict(
                    seen_at=1000.0,
                    title="原标题",
                    owner_mid="42",
                    owner_name="UP主",
                    tname="知识",
                    source="proactive_watch",
                    increment=False,
                )
                params.update(change)
                created = await self.store.mark_seen(bvid, **params)
                self.assertFalse(created, "已有行更新不是新建")
                self.assertEqual(len(self._updates()), 1, f"{label} 必须执行一次 UPDATE")
                self.assertEqual(self._inserts(), [], f"{label} 不得 INSERT")
                after = await self.store.get(bvid)
                for field, value in expected.items():
                    self.assertEqual(after[field], value, f"{label}: {field}")
                self.assertEqual(after["watch_count"], 1, f"{label}: 非增量不得增加观看次数")
                self.assertEqual(after["watch_count"], before["watch_count"])
                for field in _ROW_FIELDS:
                    if field not in expected:
                        self.assertEqual(after[field], before[field], f"{label}: 未改字段 {field} 不变")
                self._clear_trace()

    async def test_增量写入必更新且计数加一(self):
        bvid = "BV1xx411c7mE"
        await self._seed(bvid)
        before = await self.store.get(bvid)
        same_args = dict(
            seen_at=1000.0,
            title="原标题",
            owner_mid="42",
            owner_name="UP主",
            tname="知识",
            source="proactive_watch",
        )
        for expected_count in (2, 3):
            created = await self.store.mark_seen(bvid, increment=True, **same_args)
            self.assertFalse(created)
            self.assertEqual(
                len(self._updates()), 1, "increment=True 即使时间与其余字段全等也必须 UPDATE"
            )
            self.assertEqual(self._inserts(), [])
            after = await self.store.get(bvid)
            self.assertEqual(after["watch_count"], expected_count)
            for field in _ROW_FIELDS:
                self.assertEqual(after[field], before[field], f"同值增量不应改动 {field}")
            self._clear_trace()

        # 缺省 increment 默认为 True：同样必须更新并 +1。
        created = await self.store.mark_seen(bvid, **same_args)
        self.assertFalse(created)
        self.assertEqual(len(self._updates()), 1, "默认 increment=True 必须 UPDATE")
        self.assertEqual((await self.store.get(bvid))["watch_count"], 4)

    async def test_新建仍走INSERT并返回True(self):
        for index, increment in enumerate((False, True)):
            with self.subTest(increment=increment):
                bvid = f"BVinsert{index:05d}"
                args = dict(
                    seen_at=2000.0,
                    title="新片",
                    owner_mid="7",
                    owner_name="UP",
                    tname="动画",
                    source="search",
                )
                self._clear_trace()
                created = await self.store.mark_seen(bvid, increment=increment, **args)
                self.assertTrue(created, "首次写入返回 True")
                self.assertEqual(len(self._inserts()), 1, "新记录走 INSERT")
                self.assertEqual(self._updates(), [], "新记录不走 UPDATE")
                row = await self.store.get(bvid)
                self.assertEqual(row["watch_count"], 1, "新建初始计数为 1（非增量也至少 1）")
                self.assertEqual(row["first_seen_at"], 2000.0)
                self.assertEqual(row["last_related_at"], 2000.0)
                self.assertEqual(row["last_source"], "search")

                # 随后同值非增量：不新建也不再 UPDATE。
                self._clear_trace()
                again = await self.store.mark_seen(bvid, increment=False, **args)
                self.assertFalse(again)
                self.assertEqual(self._updates(), [])
                self.assertEqual(self._inserts(), [])
                self.assertEqual(await self.store.get(bvid), row)


class CountingBot(pm.PrivateMessageMixin):
    """最小插件桩：真实读写临时状态文件，并记录每次 _save_json 调用。"""

    def __init__(self, data_dir, account="999"):
        self.config = {
            "DEDE_USER_ID": account,
            "PRIVATE_MESSAGE_MAX_PER_POLL": 3,
            "PRIVATE_MESSAGE_MAX_MESSAGE_AGE": 3600,
        }
        self._data_dir = data_dir
        self.save_calls = []

    def _load_json(self, path, default=None):
        try:
            with open(path, "r", encoding="utf-8") as fp:
                return json.load(fp)
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    def _save_json(self, path, data):
        self.save_calls.append((str(path), json.loads(json.dumps(data, ensure_ascii=False))))
        tmp = f"{path}.{time.time_ns()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False)
        os.replace(tmp, path)


class PrivateInboxSkipWriteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bili-b8-pm-")
        self.data_dir = self.tmp.name
        self.state_file = os.path.join(self.data_dir, "private_state.json")
        self._patches = [
            patch.object(pm, "PRIVATE_MESSAGE_STATE_FILE", self.state_file),
            patch.object(pm, "DATA_DIR", self.data_dir),
        ]
        for item in self._patches:
            item.start()
        self.bot = CountingBot(self.data_dir)

    def tearDown(self):
        for item in reversed(self._patches):
            item.stop()
        self.tmp.cleanup()

    def _seed(self, bot=None, *, account="999", **overrides):
        bot = bot or self.bot
        state = bot._default_private_message_state(account)
        state.update(
            {
                "initialized": True,
                "initialized_at": 1700000000,
                "account_uid": account,
                "device_id": "DEVICE-FIXED",
                "sessions": {"1:123": 10},
            }
        )
        state.update(overrides)
        bot._save_json(self.state_file, state)
        bot.save_calls.clear()
        return state

    def _disk(self):
        with open(self.state_file, "r", encoding="utf-8") as fp:
            return json.load(fp)

    def _raw(self):
        return Path(self.state_file).read_bytes()

    @staticmethod
    def _payload(seqno, msg_key, text="hello", talker=123, sender_uid=123):
        return {
            "max_seqno": seqno,
            "messages": [
                {
                    "msg_key": msg_key,
                    "msg_seqno": seqno,
                    "sender_uid": sender_uid,
                    "msg_type": 1,
                    "timestamp": int(time.time()),
                    "content": json.dumps({"content": text}, ensure_ascii=False),
                }
            ],
        }

    async def test_普通轮询无新消息且游标不变_尾部零写回(self):
        bot = self.bot
        self._seed(
            bot,
            sessions={"1:123": 10},
            processed_keys=["old-key"],
            conversation_ids={"123": "conv-old"},
        )
        raw_before = self._raw()

        async def sessions():
            return [
                {
                    "talker_id": 123,
                    "session_type": 1,
                    "max_seqno": 10,
                    "account_info": {"name": "user-123"},
                }
            ]

        async def fetch(*_args, **_kwargs):
            raise AssertionError("游标未前进时不应拉取会话消息")

        bot._get_private_sessions = sessions
        bot._fetch_private_session_messages = fetch

        for round_index in range(3):
            result = await bot._poll_private_inbox()
            self.assertEqual(result, [], "没有新消息")
            self.assertEqual(
                bot.save_calls, [], f"第 {round_index + 1} 轮无变化不得调用 _save_json"
            )
            self.assertEqual(self._raw(), raw_before, "状态文件字节级不变")
        disk = self._disk()
        self.assertEqual(disk["sessions"], {"1:123": 10})
        self.assertEqual(disk["processed_keys"], ["old-key"])
        self.assertEqual(disk["conversation_ids"], {"123": "conv-old"})

        # 远端最大值回落也不得改写本地游标或触发写盘。
        async def lower_sessions():
            return [{"talker_id": 123, "session_type": 1, "max_seqno": 8}]

        bot._get_private_sessions = lower_sessions
        self.assertEqual(await bot._poll_private_inbox(), [])
        self.assertEqual(bot.save_calls, [], "远端最大值回落时仍不写盘")
        self.assertEqual(self._raw(), raw_before)

    async def test_新消息到达_必保存且游标与待办落盘(self):
        bot = self.bot
        self._seed(bot, sessions={"1:123": 10})

        async def sessions():
            return [
                {
                    "talker_id": 123,
                    "session_type": 1,
                    "max_seqno": 12,
                    "account_info": {"name": "user-123"},
                }
            ]

        async def fetch(_talker_id, _session_type, _begin):
            return self._payload(12, "message-new")

        bot._get_private_sessions = sessions
        bot._fetch_private_session_messages = fetch

        result = await bot._poll_private_inbox()
        self.assertEqual([item["msg_key"] for item in result], ["message-new"])
        self.assertEqual(len(bot.save_calls), 1, "有新消息必须写盘一次")
        self.assertEqual(bot.save_calls[0][0], self.state_file)
        saved_disk = self._disk()
        self.assertEqual(saved_disk["sessions"]["1:123"], 12, "游标前进到已落盘消息")
        self.assertEqual(
            [item["msg_key"] for item in saved_disk["pending_messages"]], ["message-new"]
        )
        self.assertEqual(saved_disk["account_uid"], "999")
        self.assertEqual(saved_disk["processed_keys"], [])

        # 下一轮该待办已到期可重放：直接返回待办，不重复写盘，也不丢失待办。
        raw_after_save = self._raw()
        replay = await bot._poll_private_inbox()
        self.assertEqual([item["msg_key"] for item in replay], ["message-new"])
        self.assertEqual(len(bot.save_calls), 1, "重放在盘待办不需要再写状态")
        self.assertEqual(self._raw(), raw_after_save)
        self.assertEqual(
            [item["msg_key"] for item in self._disk()["pending_messages"]], ["message-new"]
        )

    async def test_轮询期间reset写入新会话号_尾部跳过写回且不回滚(self):
        bot = self.bot
        self._seed(bot, sessions={"1:123": 10}, conversation_ids={"123": "conv-old"})
        self.assertEqual(bot._private_conversation_thread_id("123"), "private:123:conv-old")
        new_threads = []

        async def sessions():
            # 模拟网络等待期间另一路径执行 reset，直接写盘新会话号。
            new_threads.append(bot._reset_private_conversation("123"))
            return [{"talker_id": 123, "session_type": 1, "max_seqno": 10}]

        bot._get_private_sessions = sessions
        result = await bot._poll_private_inbox()
        self.assertEqual(result, [])
        self.assertEqual(len(new_threads), 1)
        self.assertEqual(
            len(bot.save_calls), 1, "只有 reset 自己写盘一次，轮询尾部不再重复写"
        )
        new_id = self._disk()["conversation_ids"]["123"]
        self.assertNotEqual(new_id, "conv-old")
        self.assertEqual(new_threads[0], f"private:123:{new_id}")
        self.assertEqual(
            bot._private_conversation_thread_id("123"),
            new_threads[0],
            "磁盘新会话号未被旧内存状态覆盖",
        )
        self.assertEqual(self._disk()["account_uid"], "999")

    async def test_轮询期间reset后又有新消息_保存保留新会话号(self):
        bot = self.bot
        self._seed(bot, sessions={"1:123": 10}, conversation_ids={"123": "conv-old"})
        new_threads = []

        async def sessions():
            new_threads.append(bot._reset_private_conversation("123"))
            return [
                {
                    "talker_id": 123,
                    "session_type": 1,
                    "max_seqno": 12,
                    "account_info": {"name": "user-123"},
                }
            ]

        async def fetch(_talker_id, _session_type, _begin):
            return self._payload(12, "message-after-reset", text="在吗")

        bot._get_private_sessions = sessions
        bot._fetch_private_session_messages = fetch
        result = await bot._poll_private_inbox()
        self.assertEqual([item["msg_key"] for item in result], ["message-after-reset"])
        self.assertEqual(len(new_threads), 1)
        self.assertEqual(len(bot.save_calls), 2, "reset 一次 + 有新消息的轮询尾部一次")
        disk = self._disk()
        new_id = disk["conversation_ids"]["123"]
        self.assertNotEqual(new_id, "conv-old")
        self.assertEqual(
            new_threads[0], f"private:123:{new_id}", "尾部保存不得把新会话号写回旧值"
        )
        self.assertEqual(disk["sessions"]["1:123"], 12)
        self.assertEqual(
            [item["msg_key"] for item in disk["pending_messages"]], ["message-after-reset"]
        )

    async def test_账号切换_初始化必保存新账号状态且不回滚(self):
        bot = self.bot
        old_pending = {
            "msg_key": "old-account-msg",
            "msg_seqno": 9,
            "talker_id": 123,
            "session_type": 1,
            "sender_uid": "123",
            "username": "old",
            "content": "旧账号待办",
            "content_type": "text",
            "timestamp": 1600000000,
            "retry_count": 0,
            "next_retry_at": 0,
            "queued_at": 1600000000,
        }
        self._seed(
            bot,
            account="999",
            sessions={"1:123": 10},
            processed_keys=["old-key"],
            pending_messages=[old_pending],
            conversation_ids={"123": "conv-old"},
        )
        old_device = self._disk()["device_id"]
        bot.config["DEDE_USER_ID"] = "888"

        async def sessions():
            return [
                {"talker_id": 123, "session_type": 1, "max_seqno": 15},
                {"talker_id": 555, "session_type": 1, "max_seqno": 42},
            ]

        async def fetch(*_args, **_kwargs):
            raise AssertionError("切号后的首次轮询只建立游标，不拉历史消息")

        bot._get_private_sessions = sessions
        bot._fetch_private_session_messages = fetch

        self.assertEqual(await bot._poll_private_inbox(), [])
        self.assertEqual(len(bot.save_calls), 1, "账号切换走初始化写盘")
        disk = self._disk()
        self.assertEqual(disk["account_uid"], "888")
        self.assertIs(disk["initialized"], True)
        self.assertEqual(disk["sessions"], {"1:123": 15, "1:555": 42})
        self.assertEqual(disk["pending_messages"], [], "旧账号待办不得带入新账号")
        self.assertEqual(disk["processed_keys"], [])
        self.assertEqual(disk["conversation_ids"], {})
        self.assertNotEqual(disk["device_id"], old_device, "新账号使用新设备标识")

        raw_after_switch = self._raw()
        # 新账号第二轮：会话与游标均未变 → 尾部跳过写回，账号状态不回滚。
        self.assertEqual(await bot._poll_private_inbox(), [])
        self.assertEqual(len(bot.save_calls), 1, "切号后的安静轮询不再写盘")
        self.assertEqual(self._raw(), raw_after_switch)
        self.assertEqual(self._disk()["account_uid"], "888")


if __name__ == "__main__":
    unittest.main()
