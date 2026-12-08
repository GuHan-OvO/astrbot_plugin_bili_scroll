"""P1 记忆外发件箱 / P2 登录态告警 / P3 评论检查台账。"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import core.mc_bridge as mc_bridge  # noqa: E402
from core.cookie_keeper import CookieKeeper  # noqa: E402
from core.memory_outbox import MAX_ATTEMPTS, MemoryOutbox  # noqa: E402


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bili-outbox-")
        self.path = os.path.join(self.dir, "outbox.json")
        self.box = MemoryOutbox(self.path)

    def tearDown(self):
        for name in os.listdir(self.dir):
            try:
                os.remove(os.path.join(self.dir, name))
            except OSError:
                pass
        try:
            os.rmdir(self.dir)
        except OSError:
            pass

    def test_入队后是pending(self):
        self.assertTrue(self.box.enqueue("persona_life", {"content": "看了猫"}, key="k1"))
        pending = self.box.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["state"], "pending")

    def test_同key重复入队只更新不重复(self):
        self.box.enqueue("persona_life", {"content": "看了猫"}, key="k1")
        self.box.enqueue("persona_life", {"content": "看了猫"}, key="k1", error="boom")
        pending = self.box.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["state"], "retry")
        self.assertEqual(pending[0]["attempts"], 1)

    def test_没有正文的不入队(self):
        self.assertFalse(self.box.enqueue("persona_life", {"content": ""}, key="k"))

    def test_送成功后置sent(self):
        self.box.enqueue("persona_life", {"content": "x"}, key="k1")

        async def sender(kind, payload):
            return True

        result = asyncio.run(self.box.flush(sender))
        self.assertEqual(result, {"tried": 1, "sent": 1, "failed": 0, "dead": 0})
        self.assertEqual(self.box.pending(), [])

    def test_连续失败到上限进dead_letter(self):
        self.box.enqueue("persona_life", {"content": "x"}, key="k1")

        async def sender(kind, payload):
            return False

        for _ in range(MAX_ATTEMPTS):
            asyncio.run(self.box.flush(sender))
        self.assertEqual(self.box.pending(), [])
        states = [i["state"] for i in json.loads(Path(self.path).read_text(encoding="utf-8"))["entries"]]
        self.assertIn("dead_letter", states)

    def test_统计只数状态(self):
        self.box.enqueue("persona_life", {"content": "x"}, key="k1")
        self.assertEqual(self.box.stats(), {"pending": 1})


class BridgeOutboxTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bili-bridge-")
        self.box = MemoryOutbox(os.path.join(self.dir, "o.json"))

    def tearDown(self):
        for name in os.listdir(self.dir):
            try:
                os.remove(os.path.join(self.dir, name))
            except OSError:
                pass
        try:
            os.rmdir(self.dir)
        except OSError:
            pass

    def _run(self, coro):
        async def _inner():
            with patch.object(mc_bridge, "OUTBOX", self.box), \
                 patch.object(mc_bridge, "find_mc_bridge", AsyncMock(return_value=None)):
                return await coro

        return asyncio.run(_inner())

    def test_桥不在时观看进箱(self):
        ok = self._run(mc_bridge.remember_watch_entry(object(), {"bvid": "BV1", "title": "猫", "score": 8}))
        self.assertFalse(ok)
        pending = self.box.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["key"], "bilibot_watch_BV1")
        self.assertEqual(pending[0]["kind"], "persona_life")

    def test_桥不在时评论进箱(self):
        ok = self._run(
            mc_bridge.remember_comment_reply(object(), rpid="9", username="小明", content="hi", ai_reply="在")
        )
        self.assertFalse(ok)
        self.assertEqual(self.box.pending()[0]["key"], "bili_reply_9")

    def test_写失败也进箱(self):
        bridge = SimpleNamespace(record_persona_life=AsyncMock(side_effect=RuntimeError("mc down")))

        async def _inner():
            with patch.object(mc_bridge, "OUTBOX", self.box), \
                 patch.object(mc_bridge, "find_mc_bridge", AsyncMock(return_value=bridge)):
                return await mc_bridge.remember_watch_entry(object(), {"bvid": "BV2", "title": "t"})

        self.assertFalse(asyncio.run(_inner()))
        self.assertEqual(self.box.pending()[0]["last_error"], "mc down")


class CookieAlertTests(unittest.TestCase):
    def _keeper(self, refresh_result):
        plugin = SimpleNamespace(
            config={"OWNER_QQ_UMO": "aiocqhttp:FriendMessage:1"},
            context=SimpleNamespace(send_message=AsyncMock()),
            refresh_cookie=AsyncMock(return_value=refresh_result),
            _last_cookie_refresh_at=0.0,
        )
        return CookieKeeper(plugin), plugin

    def test_第一次失败就告警(self):
        keeper, plugin = self._keeper((False, "SESSDATA 过期"))
        asyncio.run(keeper.maybe_refresh(force=True))
        plugin.context.send_message.assert_awaited_once()
        self.assertEqual(keeper._fail_streak, 1)

    def test_同档重复失败不刷屏(self):
        keeper, plugin = self._keeper((False, "坏"))
        # 梯子是 1/2/5/10/20/50：第 3、4 次与第 2 次同档
        self.assertEqual(keeper._alert_tier(1), 0)
        self.assertEqual(keeper._alert_tier(2), 1)
        self.assertEqual(keeper._alert_tier(3), 1)
        self.assertEqual(keeper._alert_tier(5), 2)
        asyncio.run(keeper.maybe_refresh(force=True))  # 第 1 次 → 响
        asyncio.run(keeper.maybe_refresh(force=True))  # 第 2 次 → 新档，响
        asyncio.run(keeper.maybe_refresh(force=True))  # 第 3 次 → 同档，不响
        self.assertEqual(plugin.context.send_message.await_count, 2)
        self.assertEqual(keeper._fail_streak, 3)

    def test_恢复后补一句并重置(self):
        keeper, plugin = self._keeper((False, "坏"))
        asyncio.run(keeper.maybe_refresh(force=True))
        keeper.plugin.refresh_cookie = AsyncMock(return_value=(True, "SESSDATA 已更新"))
        asyncio.run(keeper.maybe_refresh(force=True))
        self.assertEqual(plugin.context.send_message.await_count, 2)
        self.assertEqual(keeper._fail_streak, 0)
        self.assertEqual(keeper._alerted_tier, -1)

    def test_没有UMO时只记日志(self):
        keeper, plugin = self._keeper((False, "坏"))
        plugin.config = {}
        asyncio.run(keeper.maybe_refresh(force=True))
        plugin.context.send_message.assert_not_awaited()


class InspectionLedgerTests(unittest.TestCase):
    def _probe(self):
        class Probe:
            def __init__(self):
                self.saved = {}
                self.appended = []

            def _load_json(self, path, default=None):
                return self.saved.get(path, default)

            def _save_json(self, path, value):
                self.saved[path] = value

            def _append_json_list(self, path, item, cap=200):
                self.appended.append(item)

        from core.comment_context import CommentContextMixin

        class Bot(CommentContextMixin, Probe):
            pass

        return Bot()

    def test_恢复时留interrupted痕迹并清空(self):
        bot = self._probe()
        from core.config import COMMENT_INSPECTION_FILE

        bot.saved[COMMENT_INSPECTION_FILE] = [{"oid": "123", "request": {"name": "video_inspect"}}]
        kept = bot._recover_comment_inspections()
        self.assertEqual(kept, 1)
        self.assertEqual(bot.appended[0]["error"], "interrupted_by_restart")
        self.assertEqual(bot.saved[COMMENT_INSPECTION_FILE], [])

    def test_没有残留时不动(self):
        bot = self._probe()
        self.assertEqual(bot._recover_comment_inspections(), 0)
        self.assertEqual(bot.appended, [])

    def test_落盘只写可恢复字段(self):
        bot = self._probe()
        bot._comment_inspection_jobs = [{
            "request": {"name": "video_inspect", "query": "有猫吗"},
            "oid": "123", "comment_type": 1, "started": 1.0,
            "future": object(), "defer": object(), "resume": object(),
        }]
        bot._persist_inspection_jobs()
        from core.config import COMMENT_INSPECTION_FILE

        rows = bot.saved[COMMENT_INSPECTION_FILE]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["oid"], "123")
        self.assertNotIn("future", rows[0])


if __name__ == "__main__":
    unittest.main()
