"""P1-B1 抽帧时间轴：文件内 seek 秒与整片绝对时间分开，提示词/烧录/返回帧一致。"""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import video_prompt  # noqa: E402
from core.bilibili import BilibiliAPIMixin  # noqa: E402
from core.video import VideoMixin  # noqa: E402

try:
    from PIL import Image  # noqa: E402
except Exception:  # pragma: no cover
    Image = None


class TimelineBot(VideoMixin):
    """只替换子进程与模型调用：抽帧、去噪、烧录、提示词组装走生产代码。"""

    def __init__(self, *, duration=60.0, flat_at=(), stamp_mode="ok"):
        self.config = {
            "ANALYSIS_DEPTH": "standard",
            "FRAME_DENOISE": False,
            "FRAME_PICK_BY_SUBTITLE": False,
            "VIDEO_VISION_FORMAT": "none",
            "VIDEO_VISION_PROVIDER_ID": "provider",
            "VIDEO_VISION_MODEL": "model",
            "ENABLE_VIDEO_LONG_TERM_MEMORY": False,
        }
        self.duration = float(duration)
        self.duration_by_name = {}
        self.flat_at = set(flat_at)
        self.stamp_mode = stamp_mode
        self.seek_calls = []      # (video_path, -ss 值)
        self.slice_calls = []     # (-ss 值, 输出路径)
        self.stamp_calls = []     # 传给 _stamp_frame_times 的绝对秒
        self.model_calls = []     # 每次送模的文本

    async def _run_process(self, *args, timeout=300, **kwargs):
        name = str(args[0])
        if name == "ffprobe":
            probed_path = str(args[-1])
            probed = self.duration_by_name.get(os.path.basename(probed_path), self.duration)
            return 0, f"{probed}\n", ""
        if name != "ffmpeg":
            return 1, "", f"unexpected command {name}"
        args = [str(a) for a in args]
        if "-vframes" in args:
            ts = float(args[args.index("-ss") + 1])
            video_path = args[args.index("-i") + 1]
            frame_path = args[-1]
            self.seek_calls.append((video_path, ts))
            self._make_frame(frame_path, ts)
            return 0, "", ""
        if "-t" in args:
            start = float(args[args.index("-ss") + 1])
            video_path = args[args.index("-i") + 1]
            out_path = args[-1]
            self.slice_calls.append((start, out_path))
            Path(out_path).write_bytes(Path(video_path).read_bytes() + b"-seg")
            return 0, "", ""
        # _compress_video：短段整片压缩
        out_path = args[-1]
        Path(out_path).write_bytes(Path(args[args.index("-i") + 1]).read_bytes() + b"-compressed")
        return 0, "", ""

    def _make_frame(self, path, ts):
        if Image is None:  # pragma: no cover
            Path(path).write_bytes(b"jpg")
            return
        if any(abs(ts - flat) < 0.05 for flat in self.flat_at):
            Image.new("RGB", (64, 36), (3, 3, 3)).save(path)
            return
        # 每帧内容随 ts 明显不同：既高于方差阈值，也不是近重复帧。
        value = (int(ts * 37) % 180) + 40
        img = Image.new("RGB", (64, 36), (value, 255 - value, (value * 3) % 255))
        for x in range(64):
            for y in range(0, 36, 4):
                img.putpixel((x, y), ((value + x * 7 + y * 3) % 256, (value * 5 + x) % 256, 128))
        img.save(path)

    def _stamp_frame_times(self, frames, seconds):
        self.stamp_calls.append([float(s) for s in seconds])
        if self.stamp_mode == "raise":
            raise RuntimeError("PIL 烧录失败")
        if self.stamp_mode == "zero":
            return 0
        return VideoMixin._stamp_frame_times(frames, seconds)

    def _get_video_vision_client(self):
        return None

    @staticmethod
    def _subtitle_slice_timed(segments, start, end, limit=800):
        return BilibiliAPIMixin._subtitle_slice_timed(segments, start, end, limit=limit)

    async def _astrbot_multimodal_generate(self, provider_id, content, max_tokens=2500, system_prompt=None):
        text = ""
        for part in content or []:
            if isinstance(part, dict) and part.get("type") == "text":
                text = str(part.get("text") or "")
        self.model_calls.append(text)
        return "【时间线】\n（本段无明确时间点）"


def _make_clip(directory, name="seg0.mp4", content=b"video"):
    path = Path(directory) / name
    path.write_bytes(content)
    return str(path)


@unittest.skipIf(Image is None, "PIL 不可用，无法生成真实帧图")
class SegmentStartParsingTests(unittest.TestCase):
    def test_中文段落位置也能取起点(self):
        span = video_prompt.segment_span_text(60, 120)
        self.assertEqual(VideoMixin._segment_start_seconds(span), 60.0)
        self.assertEqual(
            VideoMixin._segment_start_seconds("这是原视频第 2分05秒 到第 3分00秒 之间的片段。"),
            125.0,
        )

    def test_mss与冒号格式(self):
        self.assertEqual(VideoMixin._segment_start_seconds("1:23-2:45"), 83.0)
        self.assertEqual(VideoMixin._segment_start_seconds("0:00-1:00"), 0.0)
        self.assertEqual(VideoMixin._segment_start_seconds("1:02:03-1:05:00"), 3723.0)

    def test_取不到时归零(self):
        for raw in ("", "整段", "x:y-z:w", None):
            self.assertEqual(VideoMixin._segment_start_seconds(raw), 0.0)


@unittest.skipIf(Image is None, "PIL 不可用，无法生成真实帧图")
class FrameTimelinePromptTests(unittest.IsolatedAsyncioTestCase):
    async def _analyze(self, bot, clip, **kwargs):
        info = {"title": "时间轴样片", "desc": "简介", "bvid": "BVtest", "duration": bot.duration}
        return await bot._analyze_single_segment(
            clip, info, "none", "provider", None, "model", **kwargs
        )

    async def test_首段提示词与烧录都是整片绝对时间(self):
        with tempfile.TemporaryDirectory() as directory:
            clip = _make_clip(directory)
            bot = TimelineBot(duration=60)
            result = await self._analyze(
                bot, clip, label="第1/2段",
                span=video_prompt.segment_span_text(0, 60),
                segment_seconds=60, segment_start=0,
            )
            self.assertTrue(result)
            self.assertEqual(len(bot.model_calls), 1)
            text = bot.model_calls[0]
            self.assertIn("这是原视频第 0分00秒 到第 1分00秒 之间的片段", text)
            self.assertIn("第10秒、第20秒、第30秒、第40秒、第50秒", text)
            self.assertEqual(len(bot.stamp_calls), 1)
            self.assertEqual(bot.stamp_calls[0], [10.0, 20.0, 30.0, 40.0, 50.0])
            self.assertIn("每帧左上角烧着它在整条视频中的时间码", text)

    async def test_后段提示词与烧录都加上段起点(self):
        with tempfile.TemporaryDirectory() as directory:
            clip = _make_clip(directory)
            bot = TimelineBot(duration=60)
            result = await self._analyze(
                bot, clip, label="第2/2段",
                span=video_prompt.segment_span_text(60, 120),
                segment_seconds=60, segment_start=60,
            )
            self.assertTrue(result)
            text = bot.model_calls[0]
            self.assertIn("这是原视频第 1分00秒 到第 2分00秒 之间的片段", text)
            self.assertIn("第70秒、第80秒、第90秒、第100秒、第110秒", text)
            self.assertNotIn("第10秒、第20秒", text)
            self.assertEqual(bot.stamp_calls[0], [70.0, 80.0, 90.0, 100.0, 110.0])
            # seek 仍是段文件内的秒数（0..60），不是整片秒数。
            self.assertEqual([ts for _, ts in bot.seek_calls], [10.0, 20.0, 30.0, 40.0, 50.0])
            # 帧上真的烧了 01:10 这类整片时间码（左上角像素被黑底覆盖）。
            # 最终 finally 已清理帧文件，这里只验证烧录入参（上面）与调用不抛。

    async def test_只给中文span也能解析出后段绝对时间(self):
        with tempfile.TemporaryDirectory() as directory:
            clip = _make_clip(directory)
            bot = TimelineBot(duration=60)
            result = await self._analyze(
                bot, clip,
                span=video_prompt.segment_span_text(60, 120),
                segment_seconds=60,
            )
            self.assertTrue(result)
            text = bot.model_calls[0]
            self.assertIn("第70秒、第80秒、第90秒、第100秒、第110秒", text)
            self.assertEqual(bot.stamp_calls[0], [70.0, 80.0, 90.0, 100.0, 110.0])

    async def test_烧录失败时仍给绝对时间且不谎称已烧录(self):
        for mode in ("raise", "zero"):
            with self.subTest(stamp_mode=mode), tempfile.TemporaryDirectory() as directory:
                clip = _make_clip(directory)
                bot = TimelineBot(duration=60, stamp_mode=mode)
                result = await self._analyze(
                    bot, clip, label="第2/2段",
                    span=video_prompt.segment_span_text(60, 120),
                    segment_seconds=60, segment_start=60,
                )
                self.assertTrue(result, "烧录失败不应让整段分析失败")
                self.assertEqual(len(bot.model_calls), 1)
                text = bot.model_calls[0]
                self.assertIn("第70秒、第80秒、第90秒、第100秒、第110秒", text)
                self.assertNotIn("每帧左上角烧着它在整条视频中的时间码", text)
                self.assertIn("未烧录时间码", text)

    async def test_候补补位去噪后时间码与提示词按实际保留帧对应(self):
        with tempfile.TemporaryDirectory() as directory:
            clip = _make_clip(directory)
            # 字幕挑出来的 10s 落在黑帧上被丢弃，候补点补位；全部按整片时间（+60）输出。
            bot = TimelineBot(duration=60, flat_at=[10.0])
            bot.config["FRAME_DENOISE"] = True
            bot.config["FRAME_PICK_BY_SUBTITLE"] = True
            bot._pick_frame_moments = AsyncMock(return_value=[20.0, 10.0])
            result = await self._analyze(
                bot, clip, label="第2/2段",
                span=video_prompt.segment_span_text(60, 120),
                segment_seconds=60, segment_start=60,
                subtitle_slice="[00:10] 这里黑屏",
            )
            self.assertTrue(result)
            self.assertEqual(len(bot.stamp_calls), 1)
            stamp_times = bot.stamp_calls[0]
            self.assertEqual(len(stamp_times), 5)
            self.assertTrue(all(60.0 <= t < 120.0 for t in stamp_times))
            self.assertEqual(stamp_times, sorted(stamp_times))
            # 被丢弃的 10s（整片 70s）没有进入烧录，也没有进入提示词。
            self.assertTrue(all(abs(t - 70.0) > 0.05 for t in stamp_times))
            expected = "、".join("第%d秒" % int(t) for t in stamp_times)
            self.assertIn(expected, bot.model_calls[0])
            self.assertNotIn("第70秒", bot.model_calls[0])
            # 实际 seek 的每个时刻 + 60 恰好等于烧录的绝对时间（顺序一致）。
            # 挑帧点只有 10s/20s，其余保留帧来自均匀候补池（含第一帧 60*1/11）。
            seek_values = [ts for _, ts in bot.seek_calls]
            self.assertTrue(any(abs(ts - 60.0 / 11.0) < 0.05 for ts in seek_values))
            for abs_ts in stamp_times:
                self.assertTrue(
                    any(abs(abs_ts - (60.0 + ts)) < 0.02 for ts in seek_values),
                    f"{abs_ts} 不是任何一次实际 seek 时刻的整片绝对时间",
                )
            # 候补点比挑帧点多：seek 次数 > 5（包含被丢弃的那次尝试）。
            self.assertGreater(len(bot.seek_calls), 5)


@unittest.skipIf(Image is None, "PIL 不可用，无法生成真实帧图")
class TimelinePathTests(unittest.IsolatedAsyncioTestCase):
    async def test_抽帧helper区分文件seek与整片秒并可服务纯抽帧(self):
        """整片文件上按窗口抽帧：seek = 文件内段起点 + 窗口内秒；时间码 = 整片段起点 + 秒。"""
        with tempfile.TemporaryDirectory() as directory:
            clip = _make_clip(directory, "full.mp4")
            bot = TimelineBot(duration=120)
            bot.config["FRAME_DENOISE"] = False
            frames = await bot._extract_video_frames(
                clip, count=5, timeline_offset=60.0, file_seek_offset=60.0,
                window_duration=60.0, stamp=True,
            )
            self.assertEqual(len(frames), 5)
            self.assertEqual([round(ts, 2) for _, ts in bot.seek_calls], [70.0, 80.0, 90.0, 100.0, 110.0])
            self.assertEqual(bot.stamp_calls[0], [70.0, 80.0, 90.0, 100.0, 110.0])
            sample = bot._last_frame_sample
            self.assertEqual(sample["times"], [70.0, 80.0, 90.0, 100.0, 110.0])
            self.assertEqual(sample["stamped"], 5)

    async def test_实体切片两段各走各的整片绝对时间轴(self):
        with tempfile.TemporaryDirectory() as directory:
            source = _make_clip(directory, "BV1test.mp4", b"source")
            bot = TimelineBot(duration=120)
            bot.config["VIDEO_SEGMENT_MINUTES"] = 1
            bot.config["FRAME_DENOISE"] = False
            bot.config["FRAME_PICK_BY_SUBTITLE"] = False
            bot._download_video = AsyncMock(return_value=source)
            bot.duration_by_name = {"BV1test_seg0.mp4": 60.0, "BV1test_seg1.mp4": 60.0}
            async def duration_for(path):
                return 120.0 if os.path.abspath(path) == os.path.abspath(source) else 60.0
            bot._get_video_duration = duration_for
            info = {
                "title": "两段样片", "desc": "简介", "bvid": "BV1test",
                "duration": 120, "oid": 1, "cid": 2,
            }
            result = await VideoMixin._analyze_video_media(bot, info)
            self.assertTrue(result)
            self.assertEqual(bot.slice_calls, [(0.0, os.path.join(directory, "BV1test_seg0.mp4")),
                                               (60.0, os.path.join(directory, "BV1test_seg1.mp4"))])
            self.assertEqual(len(bot.model_calls), 2)
            first, second = bot.model_calls
            self.assertIn("这是原视频第 0分00秒 到第 1分00秒 之间的片段", first)
            self.assertIn("第10秒、第20秒、第30秒、第40秒、第50秒", first)
            self.assertIn("这是原视频第 1分00秒 到第 2分00秒 之间的片段", second)
            self.assertIn("第70秒、第80秒、第90秒、第100秒、第110秒", second)
            self.assertEqual(bot.stamp_calls, [
                [10.0, 20.0, 30.0, 40.0, 50.0],
                [70.0, 80.0, 90.0, 100.0, 110.0],
            ])
            # 两段分析结束后自己的切片与帧目录都已清掉。
            leftovers = [name for name in os.listdir(directory)]
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
