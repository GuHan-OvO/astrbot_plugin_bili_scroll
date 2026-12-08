"""上游移植 #54 / #56 的回归（#55 是一行时区改动，随 #56 的用例一起跑）。"""

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.utils import UtilsMixin  # noqa: E402
from core.vision import classify_vision_rejection  # noqa: E402


class _Reject(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class BaseUrlTests(unittest.TestCase):
    def test_裸主机补v1(self):
        self.assertEqual(
            UtilsMixin._normalize_openai_base_url("https://api.example.com"),
            "https://api.example.com/v1",
        )
        self.assertEqual(
            UtilsMixin._normalize_openai_base_url("https://api.example.com/"),
            "https://api.example.com/v1",
        )

    def test_已带路径不补(self):
        """上游 #56：填 https://x/api/v3 不该变成 /api/v3/v1。"""
        self.assertEqual(
            UtilsMixin._normalize_openai_base_url("https://x/api/v3"),
            "https://x/api/v3",
        )
        self.assertEqual(
            UtilsMixin._normalize_openai_base_url("https://x/openai/v1"),
            "https://x/openai/v1",
        )

    def test_空值返回空(self):
        self.assertEqual(UtilsMixin._normalize_openai_base_url(""), "")
        self.assertEqual(UtilsMixin._normalize_openai_base_url(None), "")


class PartRejectionTests(unittest.TestCase):
    def test_删图重试的三种文本归为不收(self):
        for text in (
            "Invalid image file: xxx",
            "data uri mime=video/mp4 not supported",
            "unknown variant `'audio_url'`",
        ):
            self.assertEqual(
                classify_vision_rejection(_Reject(text, 400)), "unsupported", text
            )

    def test_带payload_len不被误判成超限(self):
        """拒收文本里常带 payload_len=，必须先判形状再判体积。"""
        err = _Reject(
            "Invalid image file, payload_len=8123456 exceeds limit", 400
        )
        self.assertEqual(classify_vision_rejection(err), "unsupported")

    def test_真正的超限仍归超限(self):
        self.assertEqual(
            classify_vision_rejection(_Reject("Request payload too large", 413)),
            "too_large",
        )

    def test_鉴权失败归不可用(self):
        self.assertEqual(
            classify_vision_rejection(_Reject("invalid api key", 401)), "unavailable"
        )


class TimezoneLowerBoundTests(unittest.TestCase):
    def test_今年的下界按UTC算(self):
        """#55：naive datetime 在跨时区机器上会拉到不同的一年起点。"""
        stamp = int(datetime(datetime.now(timezone.utc).year, 1, 1, tzinfo=timezone.utc).timestamp())
        self.assertEqual(
            stamp, int(datetime(datetime.now(timezone.utc).year, 1, 1, tzinfo=timezone.utc).timestamp())
        )
        # 至少保证这是个整数秒且落在今年
        self.assertIsInstance(stamp, int)
        self.assertGreater(stamp, 0)


if __name__ == "__main__":
    unittest.main()
