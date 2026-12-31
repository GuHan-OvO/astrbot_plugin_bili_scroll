"""审计 B4：安全门禁的工具分类表回归（A13-03）。

背景：`_WRITE_TOOLS` 漏了 `bili_block_user`、`bili_post_dynamic`、`bili_watch_videos`，
三者会被登记成 PUBLIC_READ；一旦 `ToolGate` 接线，它们就会对任意角色放行。
本测试锁住「所有会写 B站 的工具必须被标成写」。
"""

import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401

from core.layered_runtime import LayeredRuntime  # noqa: E402

WRITE_TOOLS = {
    "bili_action",
    "bili_parse_video",
    "bili_download_video",
    "watch_and_share_video_private",
    "bili_block_user",
    "bili_post_dynamic",
    "bili_watch_videos",
}
READ_TOOLS = {
    "recall_user",
    "recall_conversation",
    "recall_today",
    "recall_video",
    "recall_dynamic",
    "recall_bangumi",
    "check_following_updates",
    "check_following_live",
    "watch_video",
}


def _runtime():
    return LayeredRuntime({}, os.path.join(tempfile.mkdtemp(prefix="bili-b4-"), "bot.sqlite3"))


def _tool(name):
    return types.SimpleNamespace(name=name, description="", parameters={}, call=lambda **_: None)


def _specs(names):
    runtime = _runtime()
    runtime.register_tools([_tool(name) for name in names])
    return {spec.name: spec for spec in runtime.tool_gate.all_specs()}


def test_会写B站的工具必须标成写():
    specs = _specs(WRITE_TOOLS)
    for name in sorted(WRITE_TOOLS):
        assert specs[name].read_only is False, f"{name} 被当成只读工具了"
        assert specs[name].needs_capability is True, f"{name} 没要求能力票据"


def test_只读工具不被误标成写():
    specs = _specs(READ_TOOLS)
    for name in sorted(READ_TOOLS):
        assert specs[name].read_only is True, f"{name} 被误标成写工具"


def test_未登记的新工具默认只读():
    specs = _specs(["some_new_read_tool"])
    assert specs["some_new_read_tool"].read_only is True
