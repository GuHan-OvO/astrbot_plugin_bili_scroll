"""A1：字幕保留时间轴、不再硬截 2000 字；A2：视觉调用进账本。"""

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import core.vision as vision_module  # noqa: E402
from core.bilibili import BilibiliAPIMixin  # noqa: E402
from core.vision import VisionMixin  # noqa: E402


class SubtitleProbe(BilibiliAPIMixin):
    def __init__(self, body, subtitles=None):
        self.config = {}
        self._body = body
        self._subtitles = (
            subtitles
            if subtitles is not None
            else [{"lan": "zh-CN", "subtitle_url": "//sub.example/x.json"}]
        )

    async def _http_get(self, url, params=None, **kwargs):
        if "player/v2" in url:
            return {"code": 0, "data": {"subtitle": {"subtitles": self._subtitles}}}, None
        return {"body": self._body}, None


def body_of(count, chars_per=10):
    return [
        {
            "from": float(i * 5),
            "to": float(i * 5 + 4),
            "content": "第%d句" % i + "字" * chars_per,
        }
        for i in range(count)
    ]


class SubtitleTimelineTests(unittest.TestCase):
    def test_保留时间轴(self):
        probe = SubtitleProbe(body_of(3))
        segs = asyncio.run(probe._get_video_subtitles_timed("BV1", 2))
        self.assertEqual([round(s["from"], 1) for s in segs], [0.0, 5.0, 10.0])
        self.assertEqual([round(s["to"], 1) for s in segs], [4.0, 9.0, 14.0])
        self.assertTrue(segs[0]["text"].startswith("第0句"))

    def test_长字幕不再被2000字截断(self):
        probe = SubtitleProbe(body_of(400, chars_per=10))
        text = asyncio.run(probe._get_video_subtitles("BV1", 2))
        self.assertGreater(len(text), 2000, "unlimited 档的 20000 字配置此前被硬编码 2000 吃掉")
        self.assertNotIn("字幕过长已截断", text)

    def test_显式上限仍然生效(self):
        probe = SubtitleProbe(body_of(400, chars_per=10))
        text = asyncio.run(probe._get_video_subtitles("BV1", 2, limit=500))
        self.assertIn("字幕过长已截断", text)
        self.assertTrue(text.startswith("第0句"))

    def test_按区间切字幕(self):
        segs = [
            {"from": 0.0, "to": 4.9, "text": "开头"},
            {"from": 300.0, "to": 305.0, "text": "中段"},
        ]
        self.assertEqual(SubtitleProbe._subtitle_slice(segs, 0, 5), "开头")
        self.assertEqual(SubtitleProbe._subtitle_slice(segs, 299, 306), "中段")
        self.assertEqual(SubtitleProbe._subtitle_slice(segs, 100, 200), "")

    def test_没有字幕返回空(self):
        probe = SubtitleProbe([], subtitles=[])
        self.assertEqual(asyncio.run(probe._get_video_subtitles("BV1", 2)), "")
        self.assertEqual(asyncio.run(probe._get_video_subtitles_timed("BV1", 2)), [])


class VisionUsageTests(unittest.TestCase):
    def _probe(self):
        class Probe(VisionMixin):
            def __init__(self):
                self.config = {}

        return Probe()

    def test_独立视觉调用写账本(self):
        resp = types.SimpleNamespace(
            usage=types.SimpleNamespace(
                prompt_tokens=1200,
                completion_tokens=80,
                prompt_tokens_details=types.SimpleNamespace(cached_tokens=900),
            ),
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="画面描述"))],
        )
        create = AsyncMock(return_value=resp)
        client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
        )
        probe = self._probe()
        with patch.object(vision_module, "record_usage") as rec:
            out = asyncio.run(
                probe._vision_call(client, "vision-model", [{"type": "text", "text": "hi"}])
            )
        self.assertEqual(out, "画面描述")
        rec.assert_called_once()
        kwargs = rec.call_args.kwargs
        self.assertEqual(kwargs["purpose"], "VISION")
        self.assertEqual(kwargs["input_other"], 1200)
        self.assertEqual(kwargs["input_cached"], 900)
        self.assertEqual(kwargs["output"], 80)

    def test_调用失败不写账本(self):
        create = AsyncMock(side_effect=RuntimeError("boom"))
        client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
        )
        probe = self._probe()
        with patch.object(vision_module, "record_usage") as rec:
            out = asyncio.run(
                probe._vision_call(client, "vision-model", [{"type": "text", "text": "hi"}])
            )
        self.assertIsNone(out)
        rec.assert_not_called()


if __name__ == "__main__":
    unittest.main()
