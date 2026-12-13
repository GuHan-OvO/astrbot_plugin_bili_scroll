"""`bili_parse_video` 工具不再把引用正文当解析输入（T202）。

引用一条含链接的消息时，模型可能调用本工具。工具原先用
`_collect_share_text(include_reply=True)` 把被引用正文一并送进解析，
于是「引用一下」就重新下载一遍。现在只读用户自己发的部分；
要解析被引用的视频，模型必须显式把链接/BV 放进 target。
"""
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


class _PluginProbe:
    """只实现本工具用到的三个方法。"""

    def __init__(self):
        self.config = {
            "ENABLE_BILI_SHARE_PARSE": True,
            "BILI_SHARE_PARSE_LLM_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_AUTO_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_MANUAL_TRIGGER_ENABLED": True,
            "ENABLE_LLM_TOOLS": True,
        }
        self.text_calls = []
        self.handled = []

    def _collect_share_text(self, event, include_reply=False, include_raw=True):
        self.text_calls.append((include_reply, include_raw))
        # 模拟：只有引用正文里有链接，用户自己只说了一句话
        if include_reply:
            return f"看看这个\nhttps://www.bilibili.com/video/{QUOTED_BV}"
        return "看看这个"

    def _get_pending_bili_share_text(self, event):
        return ""

    async def _handle_bili_share(self, event, **kwargs):
        self.handled.append(kwargs)
        if False:  # 让它成为异步生成器
            yield None


def _ctx(event):
    return types.SimpleNamespace(context=types.SimpleNamespace(event=event))


def _event():
    return types.SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:1",
        message_str="看看这个",
        send=None,
    )


class ParseToolQuoteTests(unittest.IsolatedAsyncioTestCase):
    def _tool(self, plugin):
        return {t.name: t for t in create_tools(plugin)}["bili_parse_video"]

    async def test_没给目标时不读引用正文(self):
        plugin = _PluginProbe()
        tool = self._tool(plugin)
        await tool.call(_ctx(_event()))
        self.assertTrue(plugin.handled, "应当走 _handle_bili_share")
        text = str(plugin.handled[0].get("text_override") or "")
        self.assertNotIn(QUOTED_BV, text, "引用里的链接不该被当成解析输入")
        self.assertIn("看看这个", text, "用户自己说的话仍然保留")

    async def test_显式给了目标时照常解析(self):
        plugin = _PluginProbe()
        tool = self._tool(plugin)
        await tool.call(_ctx(_event()), target=f"https://www.bilibili.com/video/{QUOTED_BV}")
        text = str(plugin.handled[0].get("text_override") or "")
        self.assertIn(QUOTED_BV, text, "模型显式指定的目标必须解析")

    async def test_总是用不含引用和raw的口径收集(self):
        plugin = _PluginProbe()
        tool = self._tool(plugin)
        await tool.call(_ctx(_event()))
        self.assertIn((False, False), plugin.text_calls)


if __name__ == "__main__":
    unittest.main()
