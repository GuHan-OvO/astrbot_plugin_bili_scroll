"""R-B1-2：单字关键词要能命中「你滚」「滚吧」这类短句，同时不误伤「笑死我了」。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.affection import AffectionMixin  # noqa: E402


class SingleCharKeywordTests(unittest.TestCase):
    def test_你滚要命中(self):
        self.assertTrue(AffectionMixin._is_blocked("你滚"))

    def test_滚吧要命中(self):
        self.assertTrue(AffectionMixin._is_blocked("滚吧"))

    def test_给我滚要命中(self):
        self.assertTrue(AffectionMixin._is_blocked("给我滚"))

    def test_笑死我了不误伤(self):
        self.assertFalse(AffectionMixin._is_blocked("笑死我了"))

    def test_滚动的字幕不误伤(self):
        self.assertFalse(AffectionMixin._is_blocked("滚动的字幕"))

    def test_单独一个死仍命中(self):
        self.assertTrue(AffectionMixin._is_blocked("死"))


if __name__ == "__main__":
    unittest.main()
