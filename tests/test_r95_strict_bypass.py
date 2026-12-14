"""R9-5：strict 模式下 BILI_WRITE_TOOL_PERMISSION 的 anyone/follow_host 不能跳过闸门。"""

import types
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.tools import _gate_is_strict  # noqa: E402

SOURCE = (ROOT / "core" / "tools.py").read_text(encoding="utf-8")


def _plugin(mode):
    gate = types.SimpleNamespace(_enforcement_mode=lambda: mode)
    return types.SimpleNamespace(layered_runtime=types.SimpleNamespace(tool_gate=gate))


class StrictModeBypassTests(unittest.TestCase):
    def test_strict为真(self):
        self.assertTrue(_gate_is_strict(_plugin("strict")))

    def test_legacy为假(self):
        self.assertFalse(_gate_is_strict(_plugin("legacy")))

    def test_没有gate时为假(self):
        self.assertFalse(_gate_is_strict(types.SimpleNamespace()))

    def test_放行分支带了strict判断(self):
        self.assertIn('if mode in ("anyone", "follow_host") and not _gate_is_strict(plugin):', SOURCE)


if __name__ == "__main__":
    unittest.main()
