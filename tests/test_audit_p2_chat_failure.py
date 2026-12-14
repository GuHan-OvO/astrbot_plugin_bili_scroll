"""P2 批次 3：A12-04 聊天侧只给固定失败文案。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401

from core.video import WATCH_FAILED_MESSAGE, watch_failure  # noqa: E402


class WatchFailureTextTests(unittest.TestCase):
    def test_固定文案不含技术细节(self):
        result = watch_failure(RuntimeError("ffmpeg 退出码 1：Permission denied"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], WATCH_FAILED_MESSAGE)
        self.assertNotIn("ffmpeg", result["message"])
        self.assertNotIn("Permission", result["message"])

    def test_细节单独放在error_detail(self):
        result = watch_failure(RuntimeError("连接超时"))
        self.assertIn("连接超时", result["error_detail"])
        self.assertLessEqual(len(result["error_detail"]), 200)

    def test_超长异常被截断(self):
        result = watch_failure(RuntimeError("x" * 500))
        self.assertEqual(len(result["error_detail"]), 200)


if __name__ == "__main__":
    unittest.main()
