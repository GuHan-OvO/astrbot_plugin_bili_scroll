"""A10：段分析「印象 + 时间线」两段式的切分与压缩。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.video_timeline import (  # noqa: E402
    TIMELINE_MARK,
    fit_segment_text,
    format_watch,
    split_watch,
    watch_digest,
)

SAMPLE = (
    "这一段是书店 vlog，苹果切片摊在书页上。整体色调偏暖。\n\n"
    "【时间线】\n00:12 翻到一本讲装帧的书\n00:40 镜头切到咖啡\n"
)


class SplitTests(unittest.TestCase):
    def test_有标记就切开(self):
        impression, timeline = split_watch(SAMPLE)
        self.assertTrue(impression.startswith("这一段是书店"))
        self.assertIn("00:12", timeline)
        self.assertNotIn(TIMELINE_MARK, timeline)

    def test_没有标记时整段当印象(self):
        impression, timeline = split_watch("只有一句印象")
        self.assertEqual(impression, "只有一句印象")
        self.assertEqual(timeline, "")

    def test_空输入(self):
        self.assertEqual(split_watch(""), ("", ""))
        self.assertEqual(split_watch(None), ("", ""))


class DigestTests(unittest.TestCase):
    def test_只取印象(self):
        digest = watch_digest(SAMPLE)
        self.assertIn("书店", digest)
        self.assertNotIn("00:12", digest)

    def test_限长(self):
        long_text = "字" * 3000
        self.assertEqual(len(watch_digest(long_text, limit=100)), 100)


class FormatTests(unittest.TestCase):
    def test_拼回去(self):
        out = format_watch("印象", "00:05 一句话")
        self.assertIn("印象", out)
        self.assertIn(TIMELINE_MARK, out)
        self.assertIn("00:05 一句话", out)

    def test_没有时间线只返回印象(self):
        self.assertEqual(format_watch("印象", ""), "印象")

    def test_没有印象只返回时间线(self):
        out = format_watch("", "00:05 一句话")
        self.assertIn(TIMELINE_MARK, out)


class FitTests(unittest.TestCase):
    def test_不超长时原样返回(self):
        # split 会 strip 首尾空白，所以比较去空白后的值
        self.assertEqual(fit_segment_text(SAMPLE, limit=2500), SAMPLE.strip())

    def test_超长时保留印象并裁时间线尾部(self):
        impression = "印" * 200
        lines = "\n".join(f"{i:02d}:00 第{i}个时刻的具体内容" for i in range(40))
        text = f"{impression}\n\n{TIMELINE_MARK}\n{lines}"
        out = fit_segment_text(text, limit=400)
        self.assertTrue(out.startswith(impression[:10]))
        self.assertLessEqual(len(out), 400 + 40, "应保留印象，只裁时间线")
        self.assertIn("00:00", out)
        self.assertNotIn("39:00", out, "尾部时间线应被裁掉")

    def test_印象本身超长时只留印象(self):
        out = fit_segment_text("字" * 500, limit=300)
        self.assertEqual(len(out), 300)


if __name__ == "__main__":
    unittest.main()
