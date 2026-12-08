"""记忆桥：观看/评论/私信三类写入的落点与 tags。

关键契约：
- tags 是记忆插件里唯一参与词面打分的字段（query_anchors 不进 _haystack）；
- 评论回复走 persona_life（她的经历），不给陌生 B站 用户开 private_pair；
- 私信只有在「主人 + 能拿到主人 QQ 身份」时才走 record_external_memory。
"""

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import core.mc_bridge as mc_bridge  # noqa: E402


def _bridge():
    return types.SimpleNamespace(
        record_persona_life=AsyncMock(return_value="mem-1"),
        record_external_memory=AsyncMock(return_value={"ok": True, "memory_id": "mem-2"}),
    )


def _run(coro, bridge):
    async def _inner():
        with patch.object(mc_bridge, "find_mc_bridge", AsyncMock(return_value=bridge)):
            return await coro

    return asyncio.run(_inner())


class WatchTagsTests(unittest.TestCase):
    def test_观看tags含口语实词(self):
        tags = mc_bridge._watch_tags({"bvid": "BV1xx", "tname": "动画"})
        for word in ("B站", "刷视频", "看了", "视频", "看了什么"):
            self.assertIn(word, tags)
        self.assertIn("BV1xx", tags)

    def test_不把会被剔除的脚手架词当锚(self):
        tags = mc_bridge._watch_tags({"bvid": "BV1xx"})
        self.assertNotIn("最近", tags)
        self.assertNotIn("什么", tags)


class CommentMemoryTests(unittest.TestCase):
    def test_评论写成她的自述(self):
        text = mc_bridge.build_comment_memory_text("小明", "这视频真好", "确实")
        self.assertIn("评论区", text)
        self.assertIn("小明", text)
        self.assertIn("确实", text)

    def test_没有回复正文就不写(self):
        self.assertEqual(mc_bridge.build_comment_memory_text("小明", "说了句", ""), "")

    def test_评论走persona_life并按rpid幂等(self):
        bridge = _bridge()
        ok = _run(
            mc_bridge.remember_comment_reply(
                object(), rpid="12345", oid="999", bvid="BV1", username="小明",
                content="这视频真好", ai_reply="确实",
            ),
            bridge,
        )
        self.assertTrue(ok)
        bridge.record_external_memory.assert_not_awaited()
        kwargs = bridge.record_persona_life.call_args.kwargs
        self.assertEqual(kwargs["memory_id"], "bili_reply_12345")
        self.assertEqual(kwargs["session_id"], "bilibot:comment")
        self.assertIn("评论区", kwargs["tags"])


class PrivateMemoryTests(unittest.TestCase):
    def test_主人且知道QQ身份走external_memory(self):
        bridge = _bridge()
        ok = _run(
            mc_bridge.remember_private_message(
                object(), msg_key="m1", mid="42", username="主人", content="在吗",
                ai_reply="在的", is_owner=True, owner_user_id="10001",
            ),
            bridge,
        )
        self.assertTrue(ok)
        kwargs = bridge.record_external_memory.call_args.kwargs
        self.assertEqual(kwargs["user_id"], "10001")
        self.assertEqual(kwargs["idempotency_key"], "bili_dm_m1")
        bridge.record_persona_life.assert_not_awaited()

    def test_主人但拿不到QQ身份时降级persona_life(self):
        bridge = _bridge()
        ok = _run(
            mc_bridge.remember_private_message(
                object(), msg_key="m2", mid="42", username="主人", content="在吗",
                ai_reply="在的", is_owner=True, owner_user_id="",
            ),
            bridge,
        )
        self.assertTrue(ok)
        bridge.record_external_memory.assert_not_awaited()
        kwargs = bridge.record_persona_life.call_args.kwargs
        self.assertEqual(kwargs["memory_id"], "bili_dm_m2")

    def test_非主人不写私聊域(self):
        bridge = _bridge()
        _run(
            mc_bridge.remember_private_message(
                object(), msg_key="m3", mid="7", username="路人", content="你好",
                ai_reply="你好呀", is_owner=False, owner_user_id="10001",
            ),
            bridge,
        )
        bridge.record_external_memory.assert_not_awaited()
        bridge.record_persona_life.assert_awaited_once()

    def test_没有桥时不抛(self):
        ok = _run(
            mc_bridge.remember_comment_reply(object(), rpid="1", ai_reply="嗯"),
            None,
        )
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
