"""A13-01 第③步回归：写工具目录里除显式豁免项外，都必须有权限守卫。"""

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.layered_runtime import _GUARDLESS_WRITE_TOOLS, _WRITE_TOOLS  # noqa: E402

SOURCE = (ROOT / "core" / "tools.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _tool_classes():
    """返回 {工具名: 类节点}，工具名取类体里的 name 默认值。"""
    found = {}
    for node in ast.walk(TREE):
        if not isinstance(node, ast.ClassDef):
            continue
        name = None
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and getattr(stmt.target, "id", "") == "name":
                value = stmt.value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    name = value.value
        if name:
            found[name] = node
    return found


def _has_guard(class_node):
    for node in ast.walk(class_node):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_write_permission_denied":
            return True
    return False


class WriteToolGuardTests(unittest.TestCase):
    def test_除豁免项外每个写工具都有守卫(self):
        classes = _tool_classes()
        missing = []
        for name in sorted(_WRITE_TOOLS - _GUARDLESS_WRITE_TOOLS):
            node = classes.get(name)
            if node is None:
                missing.append(f"{name}(找不到工具类)")
            elif not _has_guard(node):
                missing.append(name)
        self.assertEqual(missing, [], f"这些写工具没有守卫：{missing}")

    def test_豁免项确实是两个且都不在守卫集合里(self):
        self.assertEqual(
            _GUARDLESS_WRITE_TOOLS, {"bili_parse_video", "bili_watch_videos"}
        )
        self.assertTrue(_GUARDLESS_WRITE_TOOLS <= _WRITE_TOOLS)

    def test_真发私信的工具必须有守卫(self):
        node = _tool_classes()["watch_and_share_video_private"]
        self.assertTrue(_has_guard(node))


if __name__ == "__main__":
    unittest.main()
