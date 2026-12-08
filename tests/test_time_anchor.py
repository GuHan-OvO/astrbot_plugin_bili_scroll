"""时间锚（A10 P0）+ 日总结调度修复。

两组断言：
1. `_maybe_daily_summary` 改为「已过目标点」后，哪些情况该触发、哪些不该；
2. 段落位置 / 帧时间点 / 字幕时间戳真的进了提示词——此前模型不知道段落在整条视频哪里。
"""

import asyncio
import sys
import types
import unittest
from datetime import datetime as real_datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import core.weekly as weekly_module  # noqa: E402
import core.video_prompt as video_prompt  # noqa: E402
from core.bilibili import BilibiliAPIMixin  # noqa: E402
from core.weekly import WeeklySummaryMixin  # noqa: E402


def _at_hour(hour):
    return real_datetime.now().replace(hour=hour, minute=30, second=0, microsecond=0)


class DailySummaryScheduleTests(unittest.TestCase):
    def _probe(self, config, done=False):
        state = {"calls": 0}

        class Probe(WeeklySummaryMixin):
            def __init__(self):
                self.config = dict(config)

            def _daily_summary_done_today(self):
                return done

            async def run_daily_summary(self):
                state["calls"] += 1

        return Probe(), state

    def _run(self, probe, hour):
        fake = _at_hour(hour)
        with patch.object(
            weekly_module, "datetime", types.SimpleNamespace(now=lambda: fake)
        ):
            asyncio.run(probe._maybe_daily_summary())

    def test_过了目标点就触发(self):
        probe, state = self._probe({"ENABLE_DAILY_SUMMARY": True, "DAILY_SUMMARY_HOUR": 11})
        self._run(probe, 11)
        self.assertEqual(state["calls"], 1)

    def test_错过整点也能补(self):
        """原先是 `hour != target_hour`，12 点起来就永远不写。"""
        probe, state = self._probe({"ENABLE_DAILY_SUMMARY": True, "DAILY_SUMMARY_HOUR": 11})
        self._run(probe, 15)
        self.assertEqual(state["calls"], 1)

    def test_还没到点不触发(self):
        probe, state = self._probe({"ENABLE_DAILY_SUMMARY": True, "DAILY_SUMMARY_HOUR": 11})
        self._run(probe, 9)
        self.assertEqual(state["calls"], 0)

    def test_今天写过就不重复(self):
        probe, state = self._probe({"ENABLE_DAILY_SUMMARY": True, "DAILY_SUMMARY_HOUR": 11}, done=True)
        self._run(probe, 20)
        self.assertEqual(state["calls"], 0)

    def test_开关关闭时不触发(self):
        probe, state = self._probe({"ENABLE_DAILY_SUMMARY": False, "DAILY_SUMMARY_HOUR": 11})
        self._run(probe, 23)
        self.assertEqual(state["calls"], 0)


class SegmentPromptTimeAnchorTests(unittest.TestCase):
    def test_段落位置进提示词(self):
        text = video_prompt.build_segment_prompt(
            {"title": "标题", "desc": "简介"},
            label="第2/3段",
            span=video_prompt.segment_span_text(300, 600),
        )
        self.assertIn("第2/3段", text)
        self.assertIn("这是原视频第 5分00秒 到第 10分00秒 之间的片段", text)

    def test_帧时间点进提示词(self):
        text = video_prompt.build_segment_prompt(
            {"title": "标题"}, label="第1/2段", frame_times=[50, 100, 150]
        )
        self.assertIn("第50秒", text)
        self.assertIn("第150秒", text)

    def test_没有时间锚时不出多余行(self):
        text = video_prompt.build_segment_prompt({"title": "标题"})
        self.assertNotIn("这是原视频第", text)
        self.assertNotIn("画面帧依次", text)

    def test_位置文案格式(self):
        self.assertEqual(
            video_prompt.segment_span_text(0, 65),
            "这是原视频第 0分00秒 到第 1分05秒 之间的片段。",
        )


class SubtitleTimedSliceTests(unittest.TestCase):
    SEGS = [
        {"from": 300.0, "to": 304.0, "text": "第一句"},
        {"from": 305.0, "to": 310.0, "text": "第二句"},
        {"from": 900.0, "to": 905.0, "text": "别的段的"},
    ]

    def test_带绝对时间戳(self):
        out = BilibiliAPIMixin._subtitle_slice_timed(self.SEGS, 300, 360)
        self.assertIn("[05:00] 第一句", out)
        self.assertIn("[05:05] 第二句", out)
        self.assertNotIn("别的段的", out)

    def test_限长(self):
        out = BilibiliAPIMixin._subtitle_slice_timed(self.SEGS, 300, 360, limit=20)
        self.assertLessEqual(len(out), 20)

    def test_空输入(self):
        self.assertEqual(BilibiliAPIMixin._subtitle_slice_timed([], 0, 60), "")


if __name__ == "__main__":
    unittest.main()
