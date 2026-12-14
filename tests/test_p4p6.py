"""P4 按字幕挑帧 / P6 日记素材管线。"""

import asyncio
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

# 素材窗口按「今天」算，写死日期会在隔天全红
_TODAY = datetime.now().strftime("%Y-%m-%d")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.diary_materials import (  # noqa: E402
    MIN_MATERIALS,
    TIER_INBOUND,
    TIER_OWN,
    TIER_OWN_UNVERIFIED,
    collect_diary_materials,
    format_materials,
    select_diary_materials,
)
from core.video import VideoMixin, _loads_first_object  # noqa: E402


class LoadJsonTests(unittest.TestCase):
    def test_带前后文字的能捞出对象(self):
        self.assertEqual(_loads_first_object('好的：{"moments": [12, 40]} 完'), {"moments": [12, 40]})

    def test_没有对象返回None(self):
        self.assertIsNone(_loads_first_object("这段字幕没什么值得看的"))
        self.assertIsNone(_loads_first_object(""))


class PickMomentsTests(unittest.TestCase):
    def _probe(self, reply):
        class Probe(VideoMixin):
            def __init__(self):
                self.config = {}
                self._llm_call = AsyncMock(return_value=reply)

        return Probe()

    def test_有字幕时按模型给的时刻(self):
        probe = self._probe('{"moments": [30, 75, 120]}')
        moments = asyncio.run(probe._pick_frame_moments("[00:30] 他拿起那个东西\n[01:15] 成品对比", 4))
        self.assertEqual(moments, [30.0, 75.0, 120.0])

    def test_没有字幕不发调用(self):
        probe = self._probe('{"moments": [30]}')
        self.assertEqual(asyncio.run(probe._pick_frame_moments("", 4)), [])
        probe._llm_call.assert_not_awaited()

    def test_模型乱答时返回空(self):
        probe = self._probe("我觉得 30 秒那里不错")
        self.assertEqual(asyncio.run(probe._pick_frame_moments("[00:30] x", 4)), [])

    def test_负数与非数字被丢掉(self):
        probe = self._probe('{"moments": [-5, "abc", 40]}')
        self.assertEqual(asyncio.run(probe._pick_frame_moments("[00:40] x", 4)), [40.0])


class CollectTests(unittest.TestCase):
    def _probe(self, watch=None, reply=None, dynamic=None):
        class Probe:
            def __init__(self):
                self._memories = {
                    "watch": watch or [],
                    "reply": reply or [],
                    "dynamic": dynamic or [],
                }

            def _load_json(self, path, default=None):
                text = str(path).replace("\\\\", "/")
                for key, rows in self._memories.items():
                    if key in text:
                        return rows
                return default

        return Probe()

    def test_看视频记录成素材(self):
        probe = self._probe(watch=[{
            "time": f"{_TODAY} 14:17", "bvid": "BV1", "title": "我观鸟",
            "score": 8.6, "tname": "动物圈", "mood": "好笑", "review": "游隼那句太好笑",
        }])
        items = collect_diary_materials(probe)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["kind"], "watch")
        self.assertEqual(items[0]["tier"], TIER_OWN)
        self.assertIn("我观鸟", items[0]["text"])
        self.assertIn("8.6", items[0]["text"])

    def test_评价失败的记录单列一档(self):
        probe = self._probe(watch=[{"time": f"{_TODAY} 14:20", "bvid": "BV2", "title": "乌龟", "score": 0}])
        items = collect_diary_materials(probe)
        self.assertEqual(items[0]["kind"], "watch_raw")
        self.assertIn("没形成评价", items[0]["text"])

    def test_评论是未确认可见_私信是收进来的(self):
        probe = self._probe(reply=[
            {"time": f"{_TODAY} 10:00", "username": "小明", "content": "这视频真好", "reply": "确实", "rpid": "1"},
            {"time": f"{_TODAY} 11:00", "username": "主人", "content": "在吗", "reply": "在的", "channel": "private"},
        ])
        items = collect_diary_materials(probe)
        tiers = {item["kind"]: item["tier"] for item in items}
        self.assertEqual(tiers["comment"], TIER_OWN_UNVERIFIED)
        self.assertEqual(tiers["dm"], TIER_INBOUND)

    def test_动态进素材且标未确认(self):
        probe = self._probe(dynamic=[{"time": f"{_TODAY} 20:00", "text": "白板上的扇形翅膀"}])
        items = collect_diary_materials(probe)
        self.assertEqual(items[0]["tier"], TIER_OWN_UNVERIFIED)

    def test_素材不足时列表就是短(self):
        probe = self._probe(watch=[{"time": f"{_TODAY} 14:17", "title": "只有一条", "score": 7}])
        self.assertLess(len(collect_diary_materials(probe)), MIN_MATERIALS)


class FormatTests(unittest.TestCase):
    def test_带可信程度标签(self):
        text = format_materials([
            {"text": "看了《我观鸟》", "tier": TIER_OWN},
            {"text": "在评论区回了小明", "tier": TIER_OWN_UNVERIFIED},
        ])
        self.assertIn("1. [她自己的动作]", text)
        self.assertIn("2. [发出去了但没确认是否可见]", text)
        self.assertIn("没确认", text)

    def test_空列表返回空串(self):
        self.assertEqual(format_materials([]), "")


class SelectTests(unittest.TestCase):
    def _probe(self, reply):
        class Probe:
            def __init__(self):
                self._llm_call = AsyncMock(return_value=reply)

        return Probe()

    MATERIALS = [
        {"id": "a", "text": "看了《我观鸟》", "tier": TIER_OWN},
        {"id": "b", "text": "回了小明", "tier": TIER_OWN_UNVERIFIED},
        {"id": "c", "text": "发了动态", "tier": TIER_OWN_UNVERIFIED},
        {"id": "d", "text": "看了《瑞士卷》", "tier": TIER_OWN},
    ]

    def test_按编号挑出素材(self):
        probe = self._probe('{"picks": ["4", "1"]}')
        picked = asyncio.run(select_diary_materials(probe, self.MATERIALS))
        self.assertEqual([item["id"] for item in picked], ["d", "a"])

    def test_越界与重复被丢掉(self):
        probe = self._probe('{"picks": ["9", "1", "1", "x"]}')
        picked = asyncio.run(select_diary_materials(probe, self.MATERIALS))
        self.assertEqual([item["id"] for item in picked], ["a"])

    def test_模型乱答返回空(self):
        probe = self._probe("我觉得第一条和第四条不错")
        self.assertEqual(asyncio.run(select_diary_materials(probe, self.MATERIALS)), [])

    def test_没有候选就不发调用(self):
        probe = self._probe('{"picks": ["1"]}')
        self.assertEqual(asyncio.run(select_diary_materials(probe, [])), [])
        probe._llm_call.assert_not_awaited()


class BuildTimelineTests(unittest.TestCase):
    def _probe(self, reply):
        class Probe(VideoMixin):
            def __init__(self):
                self.config = {}
                self._llm_call = AsyncMock(return_value=reply)

        return Probe()

    SEGMENTS = [
        {"from": 12.0, "text": "翻到一本讲装帧的书"},
        {"from": 40.0, "text": "镜头切到咖啡"},
    ]

    def test_把字幕整理成时间线(self):
        probe = self._probe("00:12 翻到一本讲装帧的书\n00:40 镜头切到咖啡")
        timeline = asyncio.run(probe._build_video_timeline({"_subtitle_segments": self.SEGMENTS}))
        self.assertIn("00:12", timeline)
        self.assertEqual(len(timeline.splitlines()), 2)

    def test_模型写散文时只保留mmss形状的行(self):
        probe = self._probe("这段视频讲的是书店：\n00:12 翻书\n总之值得一看")
        timeline = asyncio.run(probe._build_video_timeline({"_subtitle_segments": self.SEGMENTS}))
        self.assertEqual(timeline, "00:12 翻书")

    def test_没有字幕时不发调用(self):
        probe = self._probe("00:12 翻书")
        self.assertEqual(asyncio.run(probe._build_video_timeline({})), "")
        probe._llm_call.assert_not_awaited()

    def test_行数有上限(self):
        probe = self._probe("\n".join(f"00:{i:02d} 第{i}件事" for i in range(40)))
        timeline = asyncio.run(probe._build_video_timeline({"_subtitle_segments": self.SEGMENTS}, limit=5))
        self.assertLessEqual(len(timeline.splitlines()), 5)


if __name__ == "__main__":
    unittest.main()
