"""工具声明面的回归锁：默认暴露哪几个、总数上限、总开关。

现状是 11 个 tool_specs 里默认注册 9 个；再往里加工具时必须从这里改起，
先红一次再决定要不要加，避免「工具集悄悄膨胀、调用成本跟着涨」。
"""

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

# core/tools.py 还要 astrbot.core.agent 的桩；test_write_tools 导入时会装好。
import test_write_tools  # noqa: E402,F401

from core.tools import create_tools  # noqa: E402

DEFAULT_TOOLS = {
    "bili_recall",
    "bili_parse_video",
    "bili_download_video",
    "search_bilibili",
    "watch_video",
    "bili_bangumi",
    "bili_action",
    "bili_watch_videos",
    "bili_block_user",
}
OPT_IN_TOOLS = {"watch_and_share_video_private", "bili_post_dynamic"}


def make_plugin(config):
    return types.SimpleNamespace(
        config=dict(config),
        context=types.SimpleNamespace(),
        event_runtime=types.SimpleNamespace(execute=AsyncMock()),
    )


class ToolCatalogTests(unittest.TestCase):
    def test_default_catalog_is_exactly_the_nine_public_tools(self):
        names = [tool.name for tool in create_tools(make_plugin({"ENABLE_LLM_TOOLS": True}))]
        self.assertEqual(set(names), DEFAULT_TOOLS)
        self.assertTrue(OPT_IN_TOOLS.isdisjoint(names), "会真的往B站发内容的工具不能默认开")
        self.assertEqual(len(names), len(set(names)), "工具名必须唯一")

    def test_total_declared_tools_stays_under_budget(self):
        names = [
            tool.name
            for tool in create_tools(
                make_plugin(
                    {
                        "ENABLE_LLM_TOOLS": True,
                        "BILI_PRIVATE_SHARE_TOOL_ENABLED": True,
                        "BILI_DYNAMIC_TOOL_ENABLED": True,
                    }
                )
            )
        ]
        self.assertLessEqual(len(names), 16, "工具数膨胀要先过这一关")
        self.assertEqual(len(names), 11)

    def test_master_switch_disables_every_tool(self):
        names = [
            tool.name
            for tool in create_tools(make_plugin({"ENABLE_LLM_TOOLS": False}))
        ]
        self.assertEqual(names, [])


if __name__ == "__main__":
    unittest.main()
