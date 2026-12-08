"""T178：时间线要能被持久化，且失败原因要可分辨。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import re  # noqa: E402

VIDEO_PY = Path(__file__).resolve().parents[1] / "core" / "video.py"
PROACTIVE_PY = Path(__file__).resolve().parents[1] / "core" / "proactive.py"


def _source(path):
    return path.read_text(encoding="utf-8")


class TimelinePersistTests(unittest.TestCase):
    def test_主动刷视频的缓存写入含timeline(self):
        """`_analyze_video_with_vision_impl` 那条路径原先不写 timeline。"""
        text = _source(VIDEO_PY)
        start = text.find("result = await self._analyze_video_with_vision_inner(video_info)")
        self.assertGreater(start, 0)
        block = text[start:start + 2000]
        self.assertIn('"timeline": str(video_info.get("_timeline")', block)
        self.assertIn('"timeline_source"', block)
        self.assertIn('"subtitle_chars"', block)

    def test_两条缓存写入都带timeline(self):
        text = _source(VIDEO_PY)
        self.assertEqual(text.count('"timeline": str(video_info.get("_timeline")'), 1)
        self.assertIn('"timeline": str(vi.get("_timeline") or "")', text)

    def test_来源有四个取值(self):
        text = _source(VIDEO_PY)
        for value in ("segments", "subtitles_call", "call_returned_empty", "no_subtitle"):
            self.assertIn(f'"{value}"', text, value)

    def test_没有字幕时不算失败(self):
        """no_subtitle 这一档不该被记成「调用返回空」。"""
        text = _source(VIDEO_PY)
        self.assertIn('_timeline_source"] = "no_subtitle"', text)

    def test_watch_log记录时间线诊断(self):
        text = _source(PROACTIVE_PY)
        self.assertIn('"timeline_source": analysis_info.get("_timeline_source")', text)
        self.assertIn('"subtitle_chars"', text)
        self.assertIn('"timeline_chars"', text)
        self.assertIn('"frame_stats"', text)


if __name__ == "__main__":
    unittest.main()
