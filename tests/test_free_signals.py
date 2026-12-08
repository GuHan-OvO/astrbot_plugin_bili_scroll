"""A6/A7/A8：官方 AI 总结、章节、弹幕聚合——都是 0 token 的结构信号。"""

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.bilibili import BilibiliAPIMixin  # noqa: E402


class SignalProbe(BilibiliAPIMixin):
    def __init__(self, wbi=None, text=""):
        self.config = {}
        self._wbi = wbi or {}
        self._text = text

    async def _wbi_get(self, url, params):
        return self._wbi.get(url, {}), None

    async def _http_get_text(self, url, headers=None, params=None, **kwargs):
        return self._text, None


class OfficialSummaryTests(unittest.TestCase):
    URL = "https://api.bilibili.com/x/web-interface/view/conclusion/get"

    def test_解析摘要与带时间戳提纲(self):
        probe = SignalProbe({
            self.URL: {
                "code": 0,
                "data": {
                    "code": 0,
                    "model_result": {
                        "summary": "整段概括",
                        "outline": [
                            {
                                "timestamp": 61,
                                "title": "第一段",
                                "part_outline": [
                                    {"timestamp": 62, "content": "要点A"},
                                    {"timestamp": 70, "content": "要点B"},
                                ],
                            }
                        ],
                    },
                },
            }
        })
        out = asyncio.run(probe._get_official_ai_summary("BV1", 2, 3))
        self.assertEqual(out["summary"], "整段概括")
        self.assertEqual(out["outline"][0]["t"], 61)
        self.assertEqual(out["outline"][0]["points"], ["要点A", "要点B"])

    def test_没有摘要返回空(self):
        probe = SignalProbe({self.URL: {"code": 0, "data": {"code": 1, "model_result": {}}}})
        self.assertEqual(asyncio.run(probe._get_official_ai_summary("BV1", 2)), {})

    def test_接口失败返回空(self):
        probe = SignalProbe({})
        self.assertEqual(asyncio.run(probe._get_official_ai_summary("BV1", 2)), {})


class ChapterTests(unittest.TestCase):
    URL = "https://api.bilibili.com/x/player/wbi/v2"

    def test_解析章节(self):
        probe = SignalProbe({
            self.URL: {
                "code": 0,
                "data": {"view_points": [{"from": 0, "content": "开头"}, {"from": 305, "content": "中段"}]},
            }
        })
        chapters = asyncio.run(probe._get_video_chapters("BV1", 2))
        self.assertEqual([c["from"] for c in chapters], [0, 305])
        self.assertEqual(chapters[1]["content"], "中段")

    def test_无章节返回空(self):
        probe = SignalProbe({self.URL: {"code": 0, "data": {}}})
        self.assertEqual(asyncio.run(probe._get_video_chapters("BV1", 2)), [])


class DanmakuTests(unittest.TestCase):
    XML = (
        '<i><d p="12.5,1,25,16777215,1,0,abc,1">哈哈</d>'
        '<d p="13.0,1,25,16777215,1,0,abc,2">前排</d>'
        '<d p="95.0,1,25,16777215,1,0,abc,3">名场面</d></i>'
    )

    def test_解析弹幕并取秒数(self):
        probe = SignalProbe(text=self.XML)
        rows = asyncio.run(probe._get_video_danmaku(2))
        self.assertEqual([r["t"] for r in rows], [12, 13, 95])
        self.assertEqual(rows[0]["text"], "哈哈")

    def test_聚合按时间桶取高频(self):
        rows = [
            {"t": 0, "text": "哈哈"},
            {"t": 1, "text": "哈哈"},
            {"t": 2, "text": "前排"},
            {"t": 100, "text": "名场面"},
        ]
        text = BilibiliAPIMixin._digest_danmaku(rows)
        self.assertIn("00:00", text)
        self.assertIn("哈哈", text)
        # 100 秒落在 90 秒那个 30 秒桶里，桶起点是 01:30
        self.assertIn("01:30", text)
        # 同一桶里重复的「哈哈」只出现一次
        self.assertEqual(text.count("哈哈"), 1)

    def test_聚合限长(self):
        rows = [{"t": i, "text": "第%d条弹幕" % i} for i in range(2000)]
        self.assertLessEqual(len(BilibiliAPIMixin._digest_danmaku(rows, max_chars=300)), 300)

    def test_空输入返回空串(self):
        self.assertEqual(BilibiliAPIMixin._digest_danmaku([]), "")


if __name__ == "__main__":
    unittest.main()
