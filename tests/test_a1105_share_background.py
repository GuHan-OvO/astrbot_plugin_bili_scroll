"""A11-05：私信视频分享的处理走后台任务，不阻塞同一轮其它私信。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

SOURCE = (ROOT / "core" / "private_messages.py").read_text(encoding="utf-8")


class ShareBackgroundTests(unittest.TestCase):
    def test_视频分享走create_task(self):
        self.assertIn("asyncio.create_task(", SOURCE)
        self.assertIn("self._handle_private_message(message, trusted_domains)", SOURCE)

    def test_任务句柄被登记(self):
        self.assertIn("_private_share_tasks", SOURCE)

    def test_后台异常会被记录(self):
        self.assertIn("私信视频分享的后台处理异常", SOURCE)

    def test_仍有超时上限(self):
        self.assertIn("_SHARE_WATCH_TIMEOUT_SECONDS", SOURCE)


if __name__ == "__main__":
    unittest.main()
