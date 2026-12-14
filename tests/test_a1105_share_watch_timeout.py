"""A11-05（部分）：私信视频分享的观看带超时上限，且走 asyncio.wait_for。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.private_messages import _SHARE_WATCH_TIMEOUT_SECONDS  # noqa: E402

SOURCE = (ROOT / "core" / "private_messages.py").read_text(encoding="utf-8")


class ShareWatchTimeoutTests(unittest.TestCase):
    def test_超时常量存在且为正(self):
        self.assertIsInstance(_SHARE_WATCH_TIMEOUT_SECONDS, int)
        self.assertGreater(_SHARE_WATCH_TIMEOUT_SECONDS, 0)

    def test_观看调用被wait_for包住(self):
        self.assertIn("asyncio.wait_for(", SOURCE)
        self.assertIn("timeout=_SHARE_WATCH_TIMEOUT_SECONDS", SOURCE)

    def test_超时按失败处理(self):
        self.assertIn("except asyncio.TimeoutError:", SOURCE)
        self.assertIn('"message": "观看超时"', SOURCE)


if __name__ == "__main__":
    unittest.main()
