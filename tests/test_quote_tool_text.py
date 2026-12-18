"""`bili_parse_video` 只认用户自己发的文字里的链接（T202 / T273）。

背景：引用一条含视频卡片的消息时，模型会调用本工具——它看到的是
「上一轮分享的背景（带 BV 号）」或引用内容，于是把那个 BV 传进 target，
结果同一条视频被重新下载一遍（实例日志 2026-12-16 02:59 实测）。

规则：用户自己发的文字（不含引用正文、不含 raw）里必须有 B站 链接/BV，
或者明说「上面那个」这类指代；模型传进来的 target 一律不采信。
"""
import re
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401  （装好 astrbot.core.agent 桩）

from core.tools import create_tools  # noqa: E402

QUOTED_BV = "BV1QuoteOn12"
OWN_BV = "BV1OwnText123"


class _PluginProbe:
    """只实现本工具用到的方法。"""

    def __init__(self, own_text="看看这个", pending=""):
        self.config = {
            "ENABLE_BILI_SHARE_PARSE": True,
            "BILI_SHARE_PARSE_LLM_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_AUTO_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_MANUAL_TRIGGER_ENABLED": True,
            "ENABLE_LLM_TOOLS": True,
        }
        self.own_text = own_text
        self.pending = pending
        self.text_calls = []
        self.handled = []

    def _collect_share_text(self, event, include_reply=False, include_raw=True):
        self.text_calls.append((include_reply, include_raw))
        if include_reply:
            return f"{self.own_text}\nhttps://www.bilibili.com/video/{QUOTED_BV}"
        return self.own_text

    async def _extract_bili_share_target(self, text):
        m = re.search(r"BV[0-9A-Za-z]{10,}", text or "")
        if m:
            return {"bvid": m.group(0)}
        if re.search(r"https?://", text or ""):
            return {"url": text}
        return None

    def _get_pending_bili_share_text(self, event):
        return self.pending

    async def _handle_bili_share(self, event, **kwargs):
        self.handled.append(kwargs)
        if False:  # 让它成为异步生成器
            yield None


def _ctx(event):
    return types.SimpleNamespace(context=types.SimpleNamespace(event=event))


def _event(message_str="看看这个"):
    return types.SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:1",
        message_str=message_str,
        send=None,
    )


class ParseToolQuoteTests(unittest.IsolatedAsyncioTestCase):
    def _tool(self, plugin):
        return {t.name: t for t in create_tools(plugin)}["bili_parse_video"]

    async def test_引用链接且自己没说解析_整个拒绝(self):
        plugin = _PluginProbe(own_text="这个布料解算做的好啊")
        tool = self._tool(plugin)
        result = await tool.call(_ctx(_event("这个布料解算做的好啊")), target=QUOTED_BV)
        self.assertFalse(plugin.handled, "引用/上下文里的 BV 不该触发解析")
        self.assertIn("引用", str(result))

    async def test_说看看这个时引用链接可作目标(self):
        # T284：用户明说要看看/发出来时，引用消息里的链接就是目标
        plugin = _PluginProbe(own_text="看看这个")
        tool = self._tool(plugin)
        await tool.call(_ctx(_event("看看这个")), target=f"https://www.bilibili.com/video/{QUOTED_BV}")
        self.assertTrue(plugin.handled, "「看看这个」是明确想看视频，应放行")
        self.assertIn(QUOTED_BV, str(plugin.handled[0].get("text_override") or ""))

    async def test_说看这个但没给目标时也放行(self):
        plugin = _PluginProbe(own_text="看看这个")
        tool = self._tool(plugin)
        await tool.call(_ctx(_event("看看这个")))
        self.assertTrue(plugin.handled, "「看看这个」即使没传 target 也应放行（走待解析缓存）")
        self.assertEqual(plugin.handled[0].get("trigger_mode"), "llm")

    async def test_用户自己发了链接就解析(self):
        own = f"帮我解析 https://www.bilibili.com/video/{OWN_BV}"
        plugin = _PluginProbe(own_text=own)
        tool = self._tool(plugin)
        await tool.call(_ctx(_event(own)))
        self.assertTrue(plugin.handled, "用户自己发链接应当照常解析")
        self.assertIn(OWN_BV, str(plugin.handled[0].get("text_override") or ""))

    async def test_模型传的目标不在用户话里时忽略它(self):
        own = f"解析这个 https://www.bilibili.com/video/{OWN_BV}"
        plugin = _PluginProbe(own_text=own)
        tool = self._tool(plugin)
        await tool.call(_ctx(_event(own)), target=QUOTED_BV)
        text = str(plugin.handled[0].get("text_override") or "")
        self.assertNotIn(QUOTED_BV, text, "模型传进来的引用 BV 不能被掺进解析输入")
        self.assertIn(OWN_BV, text)

    async def test_说上面那个时走待解析缓存(self):
        plugin = _PluginProbe(own_text="解析上面那个", pending=f"https://www.bilibili.com/video/{OWN_BV}")
        tool = self._tool(plugin)
        await tool.call(_ctx(_event("解析上面那个")), target="recent")
        self.assertTrue(plugin.handled, "「上面那个」是显式指代，应当放行")
        self.assertEqual(plugin.handled[0].get("trigger_mode"), "llm")

    async def test_总是用不含引用和raw的口径收集(self):
        plugin = _PluginProbe(own_text=f"看看 https://www.bilibili.com/video/{OWN_BV}")
        tool = self._tool(plugin)
        await tool.call(_ctx(_event("x")))
        self.assertIn((False, False), plugin.text_calls)


if __name__ == "__main__":
    unittest.main()
