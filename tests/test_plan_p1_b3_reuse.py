"""P1-B3 详情与素材复用：oid 一次取齐、分享发送/分析共享原片、独立请求有界并发。"""

import asyncio
import copy
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import config  # noqa: E402
from core import share as share_module  # noqa: E402
from core.bilibili import BilibiliAPIMixin  # noqa: E402
from core.share import ShareMixin  # noqa: E402
from core.video import VideoMixin  # noqa: E402

try:
    from PIL import Image  # noqa: E402
except Exception:  # pragma: no cover
    Image = None

BV = "BV1xx411c7mD"
AID = 4242
CID = 777


def _view_payload():
    return {
        "code": 0,
        "data": {
            "aid": AID,
            "bvid": BV,
            "title": "木工抽屉",
            "desc": "制作抽屉的完整过程",
            "owner": {"name": "工匠", "mid": "42"},
            "tname": "手工",
            "duration": 90,
            "pic": "https://i0.hdslb.com/pic.jpg",
            "cid": CID,
        },
    }


class DetailProbe(BilibiliAPIMixin):
    def __init__(self, response=None):
        self.config = {}
        self.calls = []
        self.response = response if response is not None else _view_payload()

    async def _http_get(self, url, params=None, **kwargs):
        self.calls.append((url, dict(params or {})))
        return copy.deepcopy(self.response), None


class GetVideoInfoTests(unittest.IsolatedAsyncioTestCase):
    async def test_bv号一次请求取齐并返回oid(self):
        probe = DetailProbe()
        info = await probe._get_video_info(BV)
        self.assertEqual(len(probe.calls), 1)
        url, params = probe.calls[0]
        self.assertTrue(url.endswith("/x/web-interface/view"))
        self.assertEqual(params, {"bvid": BV})
        self.assertEqual(info["bvid"], BV)
        self.assertEqual(info["oid"], AID)
        self.assertEqual(info["cid"], CID)
        self.assertEqual(info["title"], "木工抽屉")
        self.assertEqual(info["owner_name"], "工匠")

    async def test_aid与av号一次请求取齐并返回oid(self):
        for value, expected in ((AID, {"aid": AID}), ("4242", {"aid": 4242}), ("av4242", {"aid": 4242})):
            with self.subTest(value=value):
                probe = DetailProbe()
                info = await probe._get_video_info(value)
                self.assertEqual(len(probe.calls), 1)
                self.assertEqual(probe.calls[0][1], expected)
                self.assertEqual(info["oid"], AID)
                self.assertEqual(info["bvid"], BV)

    async def test_失败与空输入不返回假详情(self):
        probe = DetailProbe({"code": -404, "message": "啥都木有"})
        self.assertIsNone(await probe._get_video_info(BV))
        probe2 = DetailProbe()
        self.assertIsNone(await probe2._get_video_info(""))
        self.assertIsNone(await probe2._get_video_info(None))
        self.assertEqual(probe2.calls, [])


class ShareTargetProbe(ShareMixin, BilibiliAPIMixin):
    def __init__(self):
        self.config = {}
        self.calls = []

    async def _http_get(self, url, params=None, **kwargs):
        self.calls.append((url, dict(params or {})))
        if url.endswith("/x/web-interface/view"):
            params = params or {}
            if params.get("bvid") == BV or str(params.get("aid")) == str(AID):
                return copy.deepcopy(_view_payload()), None
            return {"code": -404}, None
        return {"code": -404}, None


class ShareTargetDetailTests(unittest.IsolatedAsyncioTestCase):
    async def test_bv目标只打一次详情请求且带oid(self):
        probe = ShareTargetProbe()
        info = await probe._get_video_info_by_share_target({"bvid": BV})
        self.assertEqual(len(probe.calls), 1)
        self.assertEqual(probe.calls[0][1], {"bvid": BV})
        self.assertEqual(info["oid"], AID)
        self.assertEqual(info["bvid"], BV)
        self.assertEqual(info["title"], "木工抽屉")

    async def test_aid目标只打一次详情请求且带oid(self):
        probe = ShareTargetProbe()
        info = await probe._get_video_info_by_share_target({"aid": AID})
        self.assertEqual(len(probe.calls), 1)
        self.assertEqual(probe.calls[0][1], {"aid": AID})
        self.assertEqual(info["oid"], AID)
        self.assertEqual(info["bvid"], BV)


class DetailPassingBot(VideoMixin):
    """只测观看入口是否消费已有详情，不碰网络/下载。"""

    def __init__(self):
        self.config = {"ENABLE_VIDEO_LONG_TERM_MEMORY": False, "DEDE_USER_ID": "42"}
        self.files = {}
        self._memory = []
        self.seen_calls = []
        self.analysis_inputs = []
        self.get_info = AsyncMock(side_effect=AssertionError("不应重复取详情"))
        self.get_oid = AsyncMock(side_effect=AssertionError("不应重复解析 oid"))
        self._get_video_info = self.get_info
        self._get_video_oid = self.get_oid

    def _load_json(self, path, default=None):
        return copy.deepcopy(self.files.get(str(path), default))

    def _save_json(self, path, value):
        self.files[str(path)] = copy.deepcopy(value)

    async def _seen_video_record(self, bvid):
        return None

    async def _mark_video_seen(self, bvid, info=None, source="watch", *, increment=True, watch_id=None):
        self.seen_calls.append((bvid, dict(info or {}), watch_id))
        return True

    async def _analyze_video_with_vision(self, info):
        self.analysis_inputs.append(dict(info))
        info["analysis_basis"] = "video_media"
        return "先切木料，再做榫卯，最后演示抽屉合拢。"

    async def _evaluate_video(self, info, description):
        return {"score": 8.3, "score_reason": "清楚", "mood": "开心", "review": "榫卯清楚",
                "comment": "", "preference_signals": [], "search_keywords": [], "recommend_reason": ""}

    async def _save_self_memory_record(self, *args, **kwargs):
        return None


class WatchDetailReuseTests(unittest.IsolatedAsyncioTestCase):
    async def test_已取到完整详情时观看入口不再取详情或解析oid(self):
        bot = DetailPassingBot()
        detail = {
            "bvid": BV, "oid": AID, "title": "木工抽屉", "desc": "制作抽屉",
            "owner_name": "工匠", "owner_mid": "42", "tname": "手工",
            "duration": 90, "pic": "", "cid": CID,
        }
        result = await bot._watch_video_and_save_memory(BV, memory_source="share_both", video_info=detail)
        self.assertTrue(result["ok"])
        bot.get_info.assert_not_awaited()
        bot.get_oid.assert_not_awaited()
        self.assertEqual(len(bot.analysis_inputs), 1)
        sent = bot.analysis_inputs[0]
        self.assertEqual(sent["oid"], AID)
        self.assertEqual(sent["cid"], CID)
        self.assertEqual(sent["title"], "木工抽屉")
        self.assertIn("木工抽屉", result["message"])
        self.assertEqual(bot.files[config.VIDEO_MEMORY_FILE][BV]["title"], "木工抽屉")
        self.assertEqual(bot.get_info.await_count, 0)

    async def test_只有最小信息时不被当成完整详情(self):
        bot = DetailPassingBot()
        from types import SimpleNamespace
        bot._get_video_info = AsyncMock(return_value={
            "bvid": BV, "oid": AID, "title": "木工抽屉", "desc": "制作抽屉",
            "owner_name": "工匠", "owner_mid": "42", "tname": "手工",
            "duration": 90, "pic": "", "cid": CID,
        })
        bot._get_video_oid = AsyncMock(return_value=AID)
        result = await bot._watch_video_and_save_memory(BV, video_info={"bvid": BV})
        self.assertTrue(result["ok"])
        bot._get_video_info.assert_awaited_once_with(BV)
        bot._get_video_oid.assert_not_awaited()
        self.assertEqual(result["video_info"]["oid"], AID)


def _make_frame(path, ts):
    if Image is None:  # pragma: no cover
        Path(path).write_bytes(b"jpg")
        return
    value = (int(ts * 37) % 180) + 40
    img = Image.new("RGB", (64, 36), (value, 255 - value, (value * 3) % 255))
    for x in range(64):
        for y in range(0, 36, 4):
            img.putpixel((x, y), ((value + x * 7 + y * 3) % 256, (value * 5 + x) % 256, 128))
    img.save(path)


class Event:
    def __init__(self, text):
        self.message_str = text
        self.unified_msg_origin = "qq:GroupMessage:123"
        self.message_obj = types.SimpleNamespace(message=[], raw_message=None, group_id="123")

    def get_platform_name(self):
        return "qq"

    def get_self_id(self):
        return "999"

    def get_sender_id(self):
        return "10001"

    def get_session_id(self):
        return "group:123"

    def get_message_type(self):
        return "GroupMessage"

    def plain_result(self, text):
        return [types.SimpleNamespace(type="plain", text=text)]

    def chain_result(self, chain):
        return chain


@unittest.skipIf(Image is None, "PIL 不可用，无法生成真实帧图")
class ReuseBot(BilibiliAPIMixin, VideoMixin, ShareMixin):
    """端到端：真实分享/观看/分析编排，只替换网络、子进程、模型与文件落盘。"""

    def __init__(self, workdir, *, mode="both", subtitle_segments=None):
        self.workdir = str(workdir)
        self.config = {
            "ENABLE_BILI_SHARE_PARSE": True,
            "BILI_SHARE_PARSE_SEND_VIDEO": True,
            "BILI_SHARE_PARSE_MODE": mode,
            "BILI_SHARE_PARSE_COOLDOWN": 0,
            "ENABLE_VIDEO_LONG_TERM_MEMORY": False,
            "DEDE_USER_ID": "42",
            "ANALYSIS_DEPTH": "standard",
            "VIDEO_SEGMENT_MINUTES": 5,
            "FRAME_DENOISE": False,
            "FRAME_PICK_BY_SUBTITLE": False,
            "VIDEO_VISION_FORMAT": "none",
            "VIDEO_VISION_PROVIDER_ID": "provider",
            "VIDEO_VISION_MODEL": "model",
            "BILI_SHARE_PARSE_VIDEO_MAX_HEIGHT": 720,
        }
        self.files = {}
        self._memory = []
        self.subtitle_segments = list(subtitle_segments or [])
        self.view_calls = []
        self.http_calls = []
        self.comment_oids = []
        self.subtitle_calls = []
        self.download_calls = []
        self.cleanup_calls = []
        self.model_prompts = []
        self.llm_prompts = []
        self.validate_calls = []
        self.analysis_infos = []
        self.seen_calls = []
        self._http_log = []

    # ── 网络替身 ──────────────────────────────────────────────
    async def _http_get(self, url, params=None, **kwargs):
        params = dict(params or {})
        self.http_calls.append((url, params))
        if url.endswith("/x/web-interface/view"):
            self.view_calls.append(params)
            if params.get("bvid") == BV or str(params.get("aid")) == str(AID):
                return copy.deepcopy(_view_payload()), None
            return {"code": -404}, None
        if url.endswith("/x/tag/archive/tags"):
            return {"code": 0, "data": [{"tag_name": "木工"}, {"tag_name": "榫卯"}]}, None
        if url.endswith("/x/v2/reply/main"):
            self.comment_oids.append(params.get("oid"))
            return {"code": 0, "data": {"replies": [{"content": {"message": "热评一条"}}]}}, None
        if url.endswith("/x/player/v2"):
            return {"code": 0, "data": {"subtitle": {"subtitles": []}}}, None
        return {"code": -404, "data": {}}, None

    async def _http_get_text(self, url, params=None, **kwargs):
        return "", None

    async def _wbi_get(self, url, params=None, **kwargs):
        return {"code": -404, "data": {}}, None

    async def _get_video_subtitles_timed(self, bvid, cid, duration=0.0):
        self.subtitle_calls.append((bvid, cid))
        # 让出一次事件循环：并发上限/顺序断言才能观察到真实交错。
        await asyncio.sleep(0)
        return copy.deepcopy(self.subtitle_segments)

    async def _get_video_tags(self, bvid):
        self._http_log.append(("tags_start", bvid))
        await asyncio.sleep(0.01)
        result = await super()._get_video_tags(bvid)
        self._http_log.append(("tags_end", bvid))
        return result

    async def _get_hot_comments(self, oid, limit=10):
        self._http_log.append(("comments_start", oid))
        await asyncio.sleep(0.01)
        result = await super()._get_hot_comments(oid, limit=limit)
        self._http_log.append(("comments_end", oid))
        return result

    async def _validate_video_subtitle(self, video_info, subtitle_text, extra=""):
        # 依赖校验：必须等字幕文本与补充信息（标签/热评）都就绪后才执行。
        tags_done = any(event[0] == "tags_end" for event in self._http_log)
        comments_done = any(event[0] == "comments_end" for event in self._http_log)
        self.validate_calls.append({
            "text": subtitle_text, "extra": extra,
            "tags_done": tags_done, "comments_done": comments_done,
            "subtitle_returned": bool(subtitle_text),
        })
        return subtitle_text

    async def _build_free_signal(self, video_info, limit=1500):
        return ""

    async def _get_system_prompt(self):
        return ""

    def _get_video_vision_client(self):
        return None

    # ── 模型/子进程/文件替身 ──────────────────────────────────
    async def _astrbot_multimodal_generate(self, provider_id, content, max_tokens=2500, system_prompt=None):
        text = ""
        for part in content or []:
            if isinstance(part, dict) and part.get("type") == "text":
                text = str(part.get("text") or "")
        self.model_prompts.append(text)
        return "画面里先切木料，再安装榫头。"

    async def _summary_llm_call(self, prompt, max_tokens=900):
        self.llm_prompts.append(str(prompt))
        return "整合摘要：木工抽屉，评论区在讨论榫卯。"

    async def _llm_call(self, prompt, max_tokens=900):
        return await self._summary_llm_call(prompt, max_tokens=max_tokens)

    async def _evaluate_video(self, info, description):
        return {"score": 8.3, "score_reason": "榫卯演示清楚", "mood": "开心",
                "review": "抽屉合拢时看懂了榫头", "comment": "", "recommend_reason": "",
                "preference_signals": [], "search_keywords": []}

    async def _save_self_memory_record(self, *args, **kwargs):
        return None

    async def _mark_video_seen(self, bvid, info=None, source="watch", *, increment=True, watch_id=None):
        self.seen_calls.append((bvid, dict(info or {}), watch_id))
        return True

    async def _seen_video_record(self, bvid):
        return None

    def _load_json(self, path, default=None):
        return copy.deepcopy(self.files.get(str(path), default))

    def _save_json(self, path, value):
        self.files[str(path)] = copy.deepcopy(value)

    async def _download_video(self, bvid, max_height=480, *, output_dir=None, duration=None):
        self.download_calls.append((bvid, max_height, duration))
        path = Path(self.workdir) / f"{bvid}.mp4"
        if not path.exists():
            path.write_bytes(b"source-video")
        return str(path)

    def _find_command(self, name):
        return f"/fake/{name}" if name == "yt-dlp" else name

    def _share_video_component(self, path):
        return types.SimpleNamespace(type="video", path=path)

    async def _cleanup_share_video_files_later(self, paths, delay=600):
        self.cleanup_calls.append((list(paths), delay))

    async def _run_process(self, *args, timeout=300, **kwargs):
        name = str(args[0])
        if name == "ffprobe":
            return 0, "90.0\n", ""
        args = [str(a) for a in args]
        if "-vframes" in args:
            ts = float(args[args.index("-ss") + 1])
            _make_frame(args[-1], ts)
            return 0, "", ""
        if "-t" in args:
            Path(args[-1]).write_bytes(Path(args[args.index("-i") + 1]).read_bytes() + b"-seg")
            return 0, "", ""
        if "-vf" in args and args[-1].endswith("_compressed.mp4"):
            Path(args[-1]).write_bytes(Path(args[args.index("-i") + 1]).read_bytes() + b"-compressed")
            return 0, "", ""
        return 1, "", "unexpected ffmpeg"

    async def _analyze_video_with_vision(self, info):
        self.analysis_infos.append(dict(info))
        return await super()._analyze_video_with_vision(info)

    async def collect(self, event, **kwargs):
        messages = []
        async for chunk in self._handle_bili_share(event, trigger_mode="auto", **kwargs):
            messages.append(chunk)
        tasks = list(getattr(self, "_share_cleanup_tasks", ()) or ())
        if tasks:
            await asyncio.gather(*tasks)
        return messages


class ShareReuseFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_both冷启动需视觉_详情一次下载一次且联合上下文照常(self):
        with tempfile.TemporaryDirectory() as workdir, patch.object(share_module, "TEMP_VIDEO_DIR", workdir):
            bot = ReuseBot(workdir, mode="both")
            messages = await bot.collect(Event(f"https://www.bilibili.com/video/{BV}"))
            self.assertTrue(messages, "both 应产出解析卡与原视频")
            # 详情只打一次 view，且直接按 BV 请求（没有先 BV→aid 再取详情）。
            self.assertEqual(bot.view_calls, [{"bvid": BV}])
            # 发送与视觉分析共用同一次下载。
            self.assertEqual(len(bot.download_calls), 1)
            self.assertEqual(bot.download_calls[0][0], BV)
            # 分析确实走了视觉路径，并带上了 oid/cid。
            self.assertEqual(len(bot.analysis_infos), 1)
            self.assertEqual(bot.analysis_infos[0]["oid"], AID)
            self.assertEqual(bot.analysis_infos[0]["cid"], CID)
            self.assertEqual(len(bot.model_prompts), 1)
            # 没有把分享下载当成本地 _media_path：标签/热评/字幕仍被取到并进入联合整合提示词。
            self.assertNotIn("_media_path", bot.analysis_infos[0])
            self.assertEqual(bot.comment_oids, [AID])
            self.assertEqual(bot.subtitle_calls, [(BV, CID)])
            self.assertTrue(any("标签：木工、榫卯" in p for p in bot.llm_prompts))
            self.assertTrue(any("热评一条" in p for p in bot.llm_prompts))
            self.assertEqual(bot.files[config.VIDEO_MEMORY_FILE][BV]["analysis_basis"], "video_media")
            self.assertEqual(len(bot.files.get(config.WATCH_LOG_FILE, [])), 1)
            # 借来的原片归发送方清理：分析结束不删原片，只删自己压出的副本/帧目录。
            source = Path(workdir) / f"{BV}.mp4"
            self.assertTrue(source.exists())
            leftovers = sorted(p.name for p in Path(workdir).iterdir())
            self.assertIn(f"{BV}.mp4", leftovers)
            self.assertTrue(any(name.startswith(f"share_send_{BV}_") for name in leftovers), "发送副本应已准备好")
            self.assertFalse(any("_compressed" in name or name.endswith("_frames") or "_seg" in name for name in leftovers))
            self.assertEqual(len(bot.cleanup_calls), 1)
            cleanup_paths, delay = bot.cleanup_calls[0]
            self.assertEqual(delay, 1200)
            self.assertIn(str(source), cleanup_paths)
            self.assertTrue(any(str(p).startswith(os.path.join(workdir, "share_send_")) for p in cleanup_paths))

    async def test_纯字幕only或both都不为分析额外下载(self):
        segments = [{"from": 0.0, "to": 3.0, "text": "第一句讲木工"}, {"from": 3.0, "to": 6.0, "text": "第二句讲榫卯"}]
        for mode, expected_downloads in (("silent", 0), ("both", 1)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as workdir, patch.object(share_module, "TEMP_VIDEO_DIR", workdir):
                bot = ReuseBot(workdir, mode=mode, subtitle_segments=segments)
                await bot.collect(Event(f"https://www.bilibili.com/video/{BV}"))
                self.assertEqual(bot.view_calls, [{"bvid": BV}], "详情仍只取一次")
                # 纯字幕：视觉模型完全不该被调用；both 的 1 次下载只属于发送，silent 为 0。
                self.assertEqual(len(bot.download_calls), expected_downloads)
                self.assertEqual(bot.model_prompts, [])
                self.assertTrue(bot.validate_calls, "字幕归属校验必须执行")
                self.assertTrue(all(call["tags_done"] and call["comments_done"] for call in bot.validate_calls))
                self.assertEqual(bot.files[config.VIDEO_MEMORY_FILE][BV]["analysis_basis"], "subtitles")
                self.assertTrue(any("第一句讲木工" in p and "热评一条" in p for p in bot.llm_prompts))
                self.assertTrue(any("标签：木工、榫卯" in p for p in bot.llm_prompts))


class JointContextConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    class _Probe(VideoMixin):
        def __init__(self):
            self.config = {"ENABLE_WEB_SEARCH": False}
            self.active = 0
            self.max_active = 0
            self.events = []
            self.calls = []
            self.oid_lookup_calls = 0

        async def _get_video_oid(self, bvid):
            self.oid_lookup_calls += 1
            self.events.append("oid_start")
            await asyncio.sleep(0.005)
            self.events.append("oid_end")
            return 999

        async def _work(self, name, result, delay=0.03):
            self.calls.append(name)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.events.append(name + "_start")
            try:
                await asyncio.sleep(delay)
            finally:
                self.events.append(name + "_end")
                self.active -= 1
            return result

        async def _get_video_tags(self, bvid):
            return await self._work(f"tags:{bvid}", ["木工", "榫卯"])

        async def _get_hot_comments(self, oid, limit=10):
            return await self._work(f"comments:{oid}", ["热评一条"])

        async def _get_video_subtitles_timed(self, bvid, cid, duration=0.0):
            return await self._work(f"subs:{bvid}:{cid}", [{"from": 0.0, "to": 2.0, "text": "第一句"}])

        async def _build_free_signal(self, video_info, limit=1500):
            return ""

        async def _validate_video_subtitle(self, video_info, subtitle_text, extra=""):
            self.events.append("validate")
            if subtitle_text != "第一句":
                raise AssertionError(f"校验拿到的字幕不对：{subtitle_text!r}")
            if "标签：木工、榫卯" not in extra or "热评一条" not in extra:
                raise AssertionError(f"校验时补充信息未就绪：{extra!r}")
            for name in ("tags:BVt", "subs:BVt:777"):
                if f"{name}_end" not in self.events:
                    raise AssertionError(f"校验早于 {name} 完成")
            if not any(ev.startswith("comments:") and ev.endswith("_end") for ev in self.events):
                raise AssertionError("校验早于热评完成")
            return subtitle_text

    async def test_独立请求并发上限2且校验最后执行(self):
        probe = self._Probe()
        info = {"bvid": "BVt", "cid": 777, "oid": 4242, "title": "标题", "desc": "简介"}
        joint = await probe._build_joint_context(info)
        self.assertEqual(probe.max_active, 2, "三个独立请求最多同时两个在途")
        self.assertGreaterEqual(probe.max_active, 2, "应真正并发，而不是继续串行")
        self.assertEqual(probe.oid_lookup_calls, 0, "已有 oid 不应再解析")
        self.assertCountEqual(probe.calls, ["tags:BVt", "comments:4242", "subs:BVt:777"])
        self.assertEqual(probe.events[-1], "validate")
        self.assertIn("标签：木工、榫卯", joint["extra"])
        self.assertIn("热评一条", joint["extra"])
        self.assertIn("第一句", joint["subtitle"])

    async def test_缺oid时热评任务内部解析一次且仍不绕过并发上限(self):
        probe = self._Probe()
        info = {"bvid": "BVt", "cid": 777, "title": "标题", "desc": "简介"}
        await probe._build_joint_context(info)
        self.assertEqual(probe.oid_lookup_calls, 1)
        self.assertIn("comments:999", probe.calls)
        self.assertEqual(probe.max_active, 2)


class BorrowedSourceLifecycleTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipIf(Image is None, "PIL 不可用，无法生成真实帧图")
    async def test_借来的原片失败或取消时保留_自己的副本清理(self):
        for mode in ("fail_result", "cancel"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as workdir:
                bot = ReuseBot(workdir, mode="silent")
                source = Path(workdir) / f"{BV}.mp4"
                source.write_bytes(b"source-video")
                if mode == "fail_result":
                    async def empty_generate(*args, **kwargs):
                        return ""
                    bot._astrbot_multimodal_generate = empty_generate
                else:
                    async def cancelled_generate(*args, **kwargs):
                        raise asyncio.CancelledError()
                    bot._astrbot_multimodal_generate = cancelled_generate
                info = {
                    "bvid": BV, "oid": AID, "title": "木工抽屉", "desc": "制作抽屉",
                    "owner_name": "工匠", "owner_mid": "42", "tname": "手工",
                    "duration": 90, "pic": "", "cid": CID,
                    "_prefetched_video_path": str(source),
                }
                if mode == "cancel":
                    with self.assertRaises(asyncio.CancelledError):
                        await VideoMixin._analyze_video_media(bot, info)
                else:
                    result = await VideoMixin._analyze_video_media(bot, info)
                    self.assertIsNone(result)
                # 借来的只读原片不能被分析删掉；压缩副本/帧目录只能留不下自己的东西。
                self.assertTrue(source.exists(), "借来的原片归发送方清理")
                leftovers = sorted(p.name for p in Path(workdir).iterdir())
                self.assertEqual(leftovers, [f"{BV}.mp4"])
                # 没借到源时分析自己下载的原片必须由分析自己清掉。
                self.assertEqual(bot.download_calls, [])

    @unittest.skipIf(Image is None, "PIL 不可用，无法生成真实帧图")
    async def test_自己下载的源片在失败或取消时由分析自己清掉(self):
        for mode in ("fail_result", "cancel"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as workdir:
                bot = ReuseBot(workdir, mode="silent")
                if mode == "fail_result":
                    async def empty_generate(*args, **kwargs):
                        return ""
                    bot._astrbot_multimodal_generate = empty_generate
                else:
                    async def cancelled_generate(*args, **kwargs):
                        raise asyncio.CancelledError()
                    bot._astrbot_multimodal_generate = cancelled_generate
                info = {
                    "bvid": BV, "oid": AID, "title": "木工抽屉", "desc": "制作抽屉",
                    "owner_name": "工匠", "owner_mid": "42", "tname": "手工",
                    "duration": 90, "pic": "", "cid": CID,
                }
                if mode == "cancel":
                    with self.assertRaises(asyncio.CancelledError):
                        await VideoMixin._analyze_video_media(bot, info)
                else:
                    self.assertIsNone(await VideoMixin._analyze_video_media(bot, info))
                self.assertEqual(len(bot.download_calls), 1)
                # 源片、压缩副本、帧目录全是分析自己产生的，失败/取消后一个不留。
                self.assertEqual(sorted(p.name for p in Path(workdir).iterdir()), [])


class ProactiveDetailReuseTests(unittest.IsolatedAsyncioTestCase):
    async def _run_flow(self, special, *, keep_oid=False):
        from proactive_harness import FlowBot, patch_archive_dir, patch_fast_random
        class ProbeBot(FlowBot):
            def __init__(self):
                base = _flow_video()
                if not keep_oid:
                    base.pop("oid", None)
                super().__init__(video=base)
                self.info_args = []
                self.oid_calls = 0
                self.analysis_seen = []

            async def _get_video_oid(self, bvid):
                self.oid_calls += 1
                return AID

            async def _get_video_info(self, video_id):
                self.info_args.append(video_id)
                info = await super()._get_video_info(video_id)
                info["oid"] = AID
                return info

            async def _analyze_video_with_vision(self, info):
                self.analysis_seen.append(dict(info))
                return await super()._analyze_video_with_vision(info)

        def _flow_video():
            from proactive_harness import VIDEO
            return dict(VIDEO)

        bot = ProbeBot()
        bot.config["PROACTIVE_FOLLOW_UIDS"] = ["555"]
        with tempfile.TemporaryDirectory() as directory, patch_fast_random(), patch_archive_dir(directory):
            if special:
                await bot.run_special()
            else:
                await bot.run_normal(max_watch=1)
        return bot

    async def test_普通主动观看缺oid时直接按BV取详情一次(self):
        bot = await self._run_flow(False)
        self.assertEqual(bot.oid_calls, 0, "有 oid 时不该再调 _get_video_oid")
        self.assertEqual(bot.info_args, ["BV1test00001"])
        self.assertTrue(bot.analysis_seen)
        self.assertEqual(bot.analysis_seen[0].get("oid"), AID)

    async def test_普通主动观看已有oid时详情只取一次并传给分析(self):
        bot = await self._run_flow(False, keep_oid=True)
        self.assertEqual(bot.oid_calls, 0)
        self.assertEqual(bot.info_args, [AID])
        self.assertEqual(bot.analysis_seen[0].get("oid"), AID)

    async def test_特关观看缺oid时直接按BV取详情不额外解析(self):
        bot = await self._run_flow(True)
        self.assertEqual(bot.oid_calls, 0, "新 _get_video_info 支持 BV，一次取齐含 oid")
        self.assertEqual(len(bot.info_args), 1)
        self.assertEqual(bot.info_args, ["BV1test00001"])
        self.assertTrue(bot.analysis_seen)
        self.assertEqual(bot.analysis_seen[0].get("oid"), AID)


if __name__ == "__main__":
    unittest.main()
