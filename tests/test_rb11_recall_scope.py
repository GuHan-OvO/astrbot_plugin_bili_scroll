"""R-B1-1：recall_video / recall_dynamic 也要带 reader_scope（与 recall_conversation 一致）。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

SOURCE = (ROOT / "core" / "tools.py").read_text(encoding="utf-8")


class RecallScopeTests(unittest.TestCase):
    def test_视频记忆检索带reader_scope(self):
        self.assertIn('memory_types={"video"}, score_threshold=0.5, reader_scope=scope', SOURCE)

    def test_动态记忆检索带reader_scope(self):
        self.assertIn('memory_types={"dynamic"}, score_threshold=0.5, reader_scope=scope', SOURCE)

    def test_两处都取了调用者身份(self):
        self.assertGreaterEqual(SOURCE.count("plugin._recall_caller_identity("), 3)


if __name__ == "__main__":
    unittest.main()
