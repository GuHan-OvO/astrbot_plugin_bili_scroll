"""A13-01 第③步回归：写工具目录里除显式豁免项外，call 的**首句**必须是权限守卫。"""

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.layered_runtime import _WRITE_TOOLS  # noqa: E402

# 豁免集只活在测试里（R10-2：生产侧曾有一个从未被引用的同名常量）
GUARDLESS_WRITE_TOOLS = {"bili_parse_video", "bili_download_video"}

TREE = ast.parse((ROOT / "core" / "tools.py").read_text(encoding="utf-8"))


def _tool_classes():
    found = {}
    for node in ast.walk(TREE):
        if not isinstance(node, ast.ClassDef):
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and getattr(stmt.target, "id", "") == "name":
                value = stmt.value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    found[value.value] = node
    return found


def _call_first_stmt(class_node):
    for stmt in class_node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == "call":
            return stmt.body[0] if stmt.body else None
    return None


def _is_guard(stmt):
    """首句必须是 `denied = _write_permission_denied(...)`（位置敏感）。"""
    if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
        return False
    call = stmt.value
    return isinstance(call, ast.Call) and getattr(call.func, "id", "") == "_write_permission_denied"


class WriteToolGuardTests(unittest.TestCase):
    def test_除豁免项外每个写工具首句都是守卫(self):
        classes = _tool_classes()
        bad = []
        for name in sorted(_WRITE_TOOLS - GUARDLESS_WRITE_TOOLS):
            node = classes.get(name)
            if node is None:
                bad.append(f"{name}(找不到工具类)")
                continue
            if not _is_guard(_call_first_stmt(node)):
                bad.append(f"{name}(首句不是守卫)")
        self.assertEqual(bad, [], f"这些写工具首句不是守卫：{bad}")

    def test_只豁免把视频送进当前会话的两个工具(self):
        self.assertEqual(GUARDLESS_WRITE_TOOLS, {"bili_parse_video", "bili_download_video"})
        self.assertTrue(GUARDLESS_WRITE_TOOLS <= _WRITE_TOOLS)

    def test_会真写B站的工具首句必须是守卫(self):
        classes = _tool_classes()
        for name in ("watch_and_share_video_private", "bili_watch_videos", "bili_action"):
            self.assertTrue(_is_guard(_call_first_stmt(classes[name])), name)


if __name__ == "__main__":
    unittest.main()
