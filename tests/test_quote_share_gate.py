"""引用消息里的链接不构成解析意图（T202）。

用户自己发的文字里出现链接 → 解析；
只有被引用的消息里有链接 → 默认不解析，除非显式要求（/bili解析）。
"""
import re
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_share_delivery import Event as _BaseEvent  # noqa: E402
from test_share_delivery import ShareMixin  # noqa: E402

BV_IN_QUOTE = "BV1QuoteOn12"
BV_IN_OWN = "BV1OwnText12"


class Reply:
    """模拟 Reply 组件（带被引用正文）。"""

    def __init__(self, text):
        self.text = text
        self.message_str = text

    def __str__(self):
        return f"<Reply {self.text}>"


class QuoteEvent(_BaseEvent):
    def __init__(self, own_text, quoted_text=""):
        super().__init__("group")
        self.message_str = own_text
        self.message_obj = types.SimpleNamespace(
            message=[Reply(quoted_text)] if quoted_text else [],
            raw_message={"message_str": own_text},
        )

    def get_session_id(self):
        return "test:group:123"


class QuoteProbe(ShareMixin):
    def __init__(self, send_card=True):
        self.config = {
            "ENABLE_BILI_SHARE_PARSE": True,
            "BILI_SHARE_PARSE_AUTO_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_MANUAL_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_LLM_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_COOLDOWN": 600,
        }
        self._send_card = send_card
        self.cards = []
        self.info_calls = 0

    # —— 叶子行为打桩 ——
    def _parse_gate_allows(self, _event):
        return True

    def _share_parse_mode(self, _event):
        return "reply"

    def _has_uploaded_video(self, _event):
        return False

    def _share_scene(self, _event):
        return "group_share", "群聊"

    async def _extract_bili_share_target(self, text):
        m = re.search(r"(BV[0-9A-Za-z]{10})", text or "")
        return {"bvid": m.group(1)} if m else None

    async def _get_video_info_by_share_target(self, target):
        self.info_calls += 1
        return {
            "bvid": target["bvid"],
            "title": "测试视频",
            "duration": 60,
            "owner_name": "UP",
        }

    async def _send_share_reply(self, event, info, intro, bvid):
        self.cards.append(bvid)
        yield event.plain_result(f"card:{bvid}")

    async def _watch_video_and_save_memory(self, _bvid, **_kw):
        return {"ok": True}

    def _share_video_intro(self, _info):
        return "简介"

    def _remember_recent_group_share(self, *_a, **_k):
        pass

    async def _save_self_memory_record(self, *_a, **_k):
        pass


class ReplyDetectionTests(unittest.TestCase):
    """引用判定：dict → 组件 type → 类名，三条任一命中。"""

    def setUp(self):
        self.bot = QuoteProbe()

    def test_dict形态(self):
        self.assertTrue(self.bot._is_reply_component({"type": "reply", "data": {"id": "1"}}))
        self.assertFalse(self.bot._is_reply_component({"type": "text", "data": {}}))

    def test_按组件type判定_类名不同也认(self):
        class _Wrapper:
            type = "Reply"
        self.assertTrue(self.bot._is_reply_component(_Wrapper()))

    def test_按枚举名判定(self):
        class _Kind:
            name = "Reply"
            def __str__(self):
                return "ComponentType.Reply"
        class _Comp:
            type = _Kind()
        self.assertTrue(self.bot._is_reply_component(_Comp()))

    def test_普通组件不算引用(self):
        class Plain:
            type = "Plain"
        self.assertFalse(self.bot._is_reply_component(Plain()))

    def test_类名兜底(self):
        class Reply_:
            pass
        Reply_.__name__ = "Reply"
        self.assertTrue(self.bot._is_reply_component(Reply_()))


class CollectTextTests(unittest.TestCase):
    def test_默认不读引用也不读raw(self):
        bot = QuoteProbe()
        event = QuoteEvent("哈哈", f"看这个 https://www.bilibili.com/video/{BV_IN_QUOTE}")
        text = bot._collect_share_text(event, include_reply=False, include_raw=False)
        self.assertNotIn(BV_IN_QUOTE, text)
        self.assertIn("哈哈", text)

    def test_显式读引用时能看到(self):
        bot = QuoteProbe()
        event = QuoteEvent("哈哈", f"看这个 https://www.bilibili.com/video/{BV_IN_QUOTE}")
        text = bot._collect_share_text(event, include_reply=True)
        self.assertIn(BV_IN_QUOTE, text)

    def test_引用正文单独可取(self):
        bot = QuoteProbe()
        event = QuoteEvent("哈哈", f"https://www.bilibili.com/video/{BV_IN_QUOTE}")
        quoted = bot._collect_quoted_text(event)
        self.assertIn(BV_IN_QUOTE, quoted)
        self.assertNotIn("哈哈", quoted)


class HandleShareGateTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, event, **kwargs):
        bot = QuoteProbe()
        out = []
        async for chunk in bot._handle_bili_share(event, trigger_mode="auto", **kwargs):
            out.append(chunk)
        return bot, out

    async def test_只在引用里的链接不解析(self):
        event = QuoteEvent("哈哈", f"https://www.bilibili.com/video/{BV_IN_QUOTE}")
        bot, out = await self._run(event)
        self.assertEqual(out, [], "不该发卡")
        self.assertEqual(bot.cards, [], "不该解析")
        self.assertEqual(bot.info_calls, 0, "连视频信息都不该取")

    async def test_显式允许时解析引用里的链接(self):
        event = QuoteEvent("解析上面那个")
        bot = QuoteProbe()
        event.message_obj.message = [
            Reply(f"https://www.bilibili.com/video/{BV_IN_QUOTE}")
        ]
        out = []
        async for chunk in bot._handle_bili_share(
            event, trigger_mode="manual", show_errors=True, allow_quote=True
        ):
            out.append(chunk)
        self.assertEqual(bot.cards, [BV_IN_QUOTE])

    async def test_自己发的链接照常解析(self):
        event = QuoteEvent(f"https://www.bilibili.com/video/{BV_IN_OWN}", "闲聊")
        bot, out = await self._run(event)
        self.assertEqual(bot.cards, [BV_IN_OWN])


if __name__ == "__main__":
    unittest.main()
