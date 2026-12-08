"""#1 弹幕提纯 / #2 分组熔断 / #3 字幕闸 / #5 缓存准入 / #6 空话过滤 / #7 帧去噪。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.bilibili import BilibiliAPIMixin as BilibiliMixin  # noqa: E402
from core.cookie_keeper import (  # noqa: E402
    EndpointRiskGate,
    READ_RISK_LADDER,
    classify_endpoint_group,
)
from core.subtitle_guard import (  # noqa: E402
    order_tracks,
    subtitle_url_belongs_to,
    track_priority,
    validate_segments,
)
from core.video import VideoMixin  # noqa: E402
from core.video_timeline import is_filler_timeline  # noqa: E402


class SubtitleOwnerTests(unittest.TestCase):
    def test_stem里有cid判属于(self):
        ok, why = subtitle_url_belongs_to(
            "//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/1130000000123456789123456.json", "123456789"
        )
        self.assertIs(ok, True)

    def test_长stem里没有cid判不属于(self):
        ok, why = subtitle_url_belongs_to(
            "https://aisubtitle.hdslb.com/bfs/ai_subtitle/prod/9999999999999999998888888.json", "123456789"
        )
        self.assertIs(ok, False)
        self.assertEqual(why, "cid_missing_in_stem")

    def test_短stem无法判定放行(self):
        ok, _ = subtitle_url_belongs_to("https://x/y/abc.json", "123456789")
        self.assertIsNone(ok)

    def test_空URL或空cid放行(self):
        self.assertIsNone(subtitle_url_belongs_to("", "1")[0])
        self.assertIsNone(subtitle_url_belongs_to("https://x/abc.json", "")[0])


class TrackOrderTests(unittest.TestCase):
    def test_简体优先于ai与繁体(self):
        tracks = [
            {"lan": "zh-Hant"},
            {"lan": "ai-zh"},
            {"lan": "zh-CN"},
            {"lan": "en-US"},
        ]
        ordered = [t["lan"] for t in order_tracks(tracks)]
        self.assertEqual(ordered[0], "zh-CN")
        self.assertEqual(ordered[1], "ai-zh")
        self.assertEqual(ordered[2], "zh-Hant")
        self.assertLess(track_priority("zh-CN"), track_priority("ai-zh"))
        self.assertLess(track_priority("ai-zh"), track_priority("zh-Hant"))


class SegmentValidateTests(unittest.TestCase):
    OK = [
        {"from": 0.0, "to": 2.0, "text": "第一句"},
        {"from": 2.0, "to": 4.0, "text": "第二句"},
        {"from": 4.0, "to": 6.0, "text": "第三句"},
    ]

    def test_正常通过(self):
        self.assertEqual(validate_segments(self.OK, 10), (True, "ok"))

    def test_空列表判废(self):
        self.assertEqual(validate_segments([], 10), (False, "empty_segments"))

    def test_时间戳倒序判废(self):
        rows = [
            {"from": 30.0, "to": 32.0, "text": "a"},
            {"from": 20.0, "to": 22.0, "text": "b"},
            {"from": 10.0, "to": 12.0, "text": "c"},
        ]
        self.assertEqual(validate_segments(rows, 60), (False, "timestamps_out_of_order"))

    def test_from大于to判废(self):
        rows = [
            {"from": 5.0, "to": 1.0, "text": "a"},
            {"from": 6.0, "to": 2.0, "text": "b"},
        ]
        self.assertEqual(validate_segments(rows, 60)[1], "invalid_time_range")

    def test_超出时长判废(self):
        rows = [{"from": 100.0, "to": 900.0, "text": "a"}]
        self.assertEqual(validate_segments(rows, 100)[1], "timestamps_exceed_duration")

    def test_时长未知时不判超时(self):
        rows = [{"from": 100.0, "to": 900.0, "text": "a"}]
        self.assertEqual(validate_segments(rows, 0)[0], True)

    def test_编码损坏判废(self):
        rows = [{"from": float(i), "to": float(i + 1), "text": "\ufffd\ufffd\ufffd"} for i in range(6)]
        self.assertEqual(validate_segments(rows, 60)[1], "text_encoding_broken")


class DanmakuTests(unittest.TestCase):
    def _rows(self, bucket_texts):
        rows = []
        for at, texts in bucket_texts:
            for text in texts:
                rows.append({"t": at, "text": text})
        return rows

    def test_长视频不会只保留开头(self):
        """200+ 桶时选密度最高的窗，后半段高潮不该被截断吃掉。"""
        rows = []
        for sec in range(0, 3000, 30):  # 100 个桶，铺满 50 分钟
            rows.append({"t": sec, "text": f"第{sec}秒的普通反应"})
        # 末尾两个桶给高密度
        for i in range(30):
            rows.append({"t": 2400, "text": f"高潮A{i}"})
            rows.append({"t": 2700, "text": f"高潮B{i}"})
        out = BilibiliMixin._digest_danmaku(rows)
        lines = out.splitlines()
        self.assertLessEqual(len(lines), 3, "最多 3 个窗")
        self.assertTrue(any("40:00" in line for line in lines), out)
        self.assertTrue(any("45:00" in line for line in lines), out)

    def test_近重复短句被合并(self):
        rows = [{"t": 0, "text": "太好听了"}, {"t": 0, "text": "太好听啦"}, {"t": 0, "text": "太好听了吧"}]
        out = BilibiliMixin._digest_danmaku(rows, peak_windows=1)
        self.assertEqual(out.count("/"), 0, out)

    def test_笑声归一(self):
        self.assertEqual(BilibiliMixin._danmaku_norm("哈哈哈哈哈"), "哈哈哈")
        self.assertEqual(BilibiliMixin._danmaku_norm("啊啊啊啊"), "啊啊啊")

    def test_低信号仅样本足够时过滤(self):
        small = [{"t": 0, "text": "打卡"}] * 5
        self.assertIn("打卡", BilibiliMixin._digest_danmaku(small, peak_windows=1))
        big = [{"t": i, "text": "打卡"} for i in range(300)]
        big += [{"t": i, "text": f"具体内容{i}"} for i in range(300)]
        out = BilibiliMixin._digest_danmaku(big, peak_windows=1)
        self.assertNotIn("打卡", out)

    def test_空输入(self):
        self.assertEqual(BilibiliMixin._digest_danmaku([]), "")


class RiskGateTests(unittest.TestCase):
    def test_首次风控按第一档(self):
        gate = EndpointRiskGate()
        self.assertEqual(gate.trip("subtitle", now=1000), READ_RISK_LADDER[0])
        self.assertGreater(gate.blocked_for("subtitle", now=1001), 0)

    def test_连续风控递进(self):
        gate = EndpointRiskGate()
        spans = [gate.trip("search", now=0) for _ in range(5)]
        self.assertEqual(spans[:4], list(READ_RISK_LADDER))
        self.assertEqual(spans[4], READ_RISK_LADDER[-1], "到顶后保持最高档")

    def test_分组互不影响(self):
        gate = EndpointRiskGate()
        gate.trip("subtitle", now=0)
        self.assertGreater(gate.blocked_for("subtitle", now=1), 0)
        self.assertEqual(gate.blocked_for("search", now=1), 0)

    def test_成功后清零(self):
        gate = EndpointRiskGate()
        gate.trip("view", now=0)
        gate.trip("view", now=0)
        gate.record_success("view")
        self.assertEqual(gate.strikes("view"), 0)
        self.assertEqual(gate.blocked_for("view", now=1), 0)
        self.assertEqual(gate.trip("view", now=1), READ_RISK_LADDER[0])

    def test_冷却到期自动放行(self):
        gate = EndpointRiskGate()
        span = gate.trip("dm", now=0)
        self.assertGreater(gate.blocked_for("dm", now=span - 1), 0)
        self.assertEqual(gate.blocked_for("dm", now=span + 1), 0)

    def test_接口归类(self):
        self.assertEqual(classify_endpoint_group("https://api.bilibili.com/x/web-interface/wbi/search/type"), "search")
        self.assertEqual(classify_endpoint_group("https://api.bilibili.com/x/player/v2"), "view")
        self.assertEqual(classify_endpoint_group("https://api.bilibili.com/x/space/wbi/arc/search"), "search")
        self.assertEqual(classify_endpoint_group("https://aisubtitle.hdslb.com/bfs/ai_subtitle/x.json"), "subtitle")
        self.assertEqual(classify_endpoint_group("https://api.bilibili.com/x/v2/reply/wbi/main"), "reply")
        self.assertEqual(classify_endpoint_group(""), "other")


class FillerTests(unittest.TestCase):
    def test_空话被判掉(self):
        for line in (
            "00:12 画面切换",
            "01:30 BGM响起",
            "00:05 UP主开始讲解",
            "02:00 进入正题",
            "00:03 视频开始",
        ):
            self.assertTrue(is_filler_timeline(line), line)

    def test_具体内容保留(self):
        for line in (
            "00:12 他拿起一只蓝花纹的碗",
            "01:30 字幕写「我甚至都没意识到」",
            "03:05 镜头推到成品切面",
        ):
            self.assertFalse(is_filler_timeline(line), line)

    def test_短而有内容是有效内容(self):
        # 「翻书」只有两个字，但它是具体动作，不该被当过短空话丢掉。
        self.assertFalse(is_filler_timeline("00:12 翻书"))

    def test_没内容的行判空话(self):
        self.assertTrue(is_filler_timeline("00:05"))


class FrameDenoiseTests(unittest.TestCase):
    def setUp(self):
        try:
            from PIL import Image  # noqa: F401
        except Exception:  # pragma: no cover
            self.skipTest("PIL 不可用")
        self.dir = tempfile.mkdtemp(prefix="bili-denoise-")

    def tearDown(self):
        for name in os.listdir(self.dir):
            try:
                os.remove(os.path.join(self.dir, name))
            except OSError:
                pass
        try:
            os.rmdir(self.dir)
        except OSError:
            pass

    def test_纯色帧被判掉(self):
        from PIL import Image

        path = os.path.join(self.dir, "flat.jpg")
        Image.new("RGB", (160, 90), (10, 10, 10)).save(path, quality=95)
        usable, reason, _ = VideoMixin._frame_acceptable(path, [])
        self.assertFalse(usable)
        self.assertEqual(reason, "flat_frame")

    def test_近重复帧被判掉(self):
        from PIL import Image, ImageDraw

        first = os.path.join(self.dir, "a.jpg")
        second = os.path.join(self.dir, "b.jpg")
        for path in (first, second):
            img = Image.new("RGB", (160, 90), (120, 120, 120))
            draw = ImageDraw.Draw(img)
            draw.rectangle([10, 10, 80, 50], fill=(200, 30, 30))
            img.save(path, quality=95)
        usable, _, fingerprint = VideoMixin._frame_acceptable(first, [])
        self.assertTrue(usable)
        usable2, reason2, _ = VideoMixin._frame_acceptable(second, [fingerprint])
        self.assertFalse(usable2)
        self.assertEqual(reason2, "near_duplicate")

    def test_有内容的帧通过(self):
        from PIL import Image, ImageDraw

        path = os.path.join(self.dir, "rich.jpg")
        img = Image.new("RGB", (160, 90), (30, 60, 90))
        draw = ImageDraw.Draw(img)
        for i in range(0, 160, 12):
            draw.line([i, 0, 160 - i, 90], fill=(240, 220, 100), width=2)
        img.save(path, quality=95)
        usable, reason, _ = VideoMixin._frame_acceptable(path, [])
        self.assertTrue(usable, reason)


if __name__ == "__main__":
    unittest.main()
