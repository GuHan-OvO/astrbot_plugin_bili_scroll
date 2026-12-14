"""R12-1：启动路径上要触发一次历史裁剪（purge_expired），否则不点面板按钮就永不裁剪。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

SOURCE = (ROOT / "main.py").read_text(encoding="utf-8")


class StartupPurgeTests(unittest.TestCase):
    def test_启动时调用purge_expired(self):
        self.assertIn("purge_expired", SOURCE)

    def test_调用位置在layered_runtime_open之后(self):
        open_idx = SOURCE.find("await self.layered_runtime.open()")
        purge_idx = SOURCE.find("purge_expired")
        self.assertGreater(open_idx, -1)
        self.assertGreater(purge_idx, -1)
        self.assertGreater(purge_idx, open_idx)

    def test_清理失败不影响启动(self):
        window = SOURCE[SOURCE.find("purge_expired") - 200 : SOURCE.find("purge_expired") + 300]
        self.assertIn("except Exception", window)


if __name__ == "__main__":
    unittest.main()
