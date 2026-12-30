"""A1 观看证据：预览不算看过、正向内容证据、结构化结果、silent/off、只读污染清单。"""

import copy
import json
import sys
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import config, evidence, trial  # noqa: E402
from core.memory import MemoryMixin  # noqa: E402
from core.proactive import ProactiveMixin  # noqa: E402
from core.share import ShareMixin  # noqa: E402
from core.video import VideoMixin  # noqa: E402

BV = "BV1xx411c7mD"
URL = f"https://www.bilibili.com/video/{BV}"


class Event:
    def __init__(self, text):
        self.message_str = text
        self.unified_msg_origin = "qq:GroupMessage:123"
        self.message_obj = types.SimpleNamespace(message=[], raw_message=None)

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
        return types.SimpleNamespace(text=text)


class EvidenceBot(VideoMixin, ShareMixin, MemoryMixin, ProactiveMixin):
    def __init__(self, mode="reply", eval_result=None):
        self.config = {
            "ENABLE_BILI_SHARE_PARSE": True,
            "BILI_SHARE_PARSE_SEND_VIDEO": False,
            "BILI_SHARE_PARSE_MODE": mode,
            "BILI_SHARE_PARSE_COOLDOWN": 0,
            "ENABLE_VIDEO_LONG_TERM_MEMORY": True,
            "DEDE_USER_ID": "42",
        }
        if mode == "off":
            # off 只在会话键上合法（全局 off 会退回 reply）
            self.config["BILI_SHARE_PARSE_MODE"] = "reply"
            self.config["BILI_SHARE_PARSE_MODE_GROUP"] = "off"
        self.files = {}
        self._memory = []
        self.analysis_calls = 0
        self.eval_calls = 0
        self.eval_inputs = []
        self.memory_writes = []
        self.save_calls = 0
        self.analysis_text = "先切木料，再做榫卯，最后演示抽屉合拢。"
        self.analysis_basis = "video_media"
        self.eval_result = eval_result if eval_result is not None else {
            "score": 8.3, "score_reason": "榫卯演示清楚", "mood": "开心",
            "review": "抽屉合拢时看懂了榫头", "comment": "榫卯那段讲得明白",
            "preference_signals": [], "search_keywords": [], "recommend_reason": "",
        }

    def _load_json(self, path, default=None):
        key = str(path)
        return copy.deepcopy(self.files.get(key, default))

    def _save_json(self, path, value):
        self.save_calls += 1
        self.files[str(path)] = copy.deepcopy(value)

    async def _get_embedding(self, _text):
        return [1.0, 0.0]

    @staticmethod
    def _cosine_similarity(left, right):
        return sum(a * b for a, b in zip(left, right))

    async def _get_video_oid(self, _bvid):
        return 123

    async def _get_video_info(self, _oid):
        return {
            "bvid": BV, "title": "木工抽屉", "desc": "制作抽屉",
            "owner_name": "工匠", "owner_mid": "42", "tname": "手工",
            "duration": 90, "pic": "", "cid": 2,
        }

    async def _get_video_tags(self, _bvid):
        return []

    async def _get_hot_comments(self, _oid):
        return []

    async def _analyze_video_with_vision_inner(self, info):
        self.analysis_calls += 1
        if self.analysis_basis is not None:
            info["analysis_basis"] = self.analysis_basis
        return self.analysis_text

    async def _evaluate_video(self, info, description):
        if not evidence.has_watchable_evidence({**info, "content_summary": description}):
            return None
        self.eval_calls += 1
        self.eval_inputs.append((dict(info), description))
        if callable(self.eval_result):
            return self.eval_result(info, description)
        return copy.deepcopy(self.eval_result)

    async def _save_self_memory_record(
        self, thread_id, text, source="bilibili", memory_type="chat",
        user_id="self", extra=None,
    ):
        record = {
            "thread_id": thread_id, "text": text, "source": source,
            "memory_type": memory_type, "user_id": user_id,
            "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
            **(extra or {}),
        }
        self.memory_writes.append({"memory_type": memory_type, "record": record})
        if memory_type in {"video", "video_preview"}:
            self._memory.append(record)


class FakeSeenStore:
    def __init__(self):
        self.rows = {}

    async def import_many(self, records):
        added = 0
        for rec in records:
            if rec["bvid"] not in self.rows:
                self.rows[rec["bvid"]] = rec
                added += 1
        return added

    async def count(self):
        return len(self.rows)

    async def all_bvids(self):
        return set(self.rows)

    async def mark_seen(self, key, **kwargs):
        self.rows.setdefault(key, {"bvid": key, **kwargs})

    async def get(self, key):
        return self.rows.get(key)


class FakeLayered:
    def __init__(self):
        self.is_open = True
        self.seen_videos = FakeSeenStore()


class EvidencePredicateTests(unittest.TestCase):
    def test_只认正向内容证据(self):
        positive = {"analysis_basis": "subtitles", "content_analyzed": True, "analysis": "字幕摘要"}
        self.assertTrue(evidence.has_watchable_evidence(positive))
        self.assertTrue(evidence.has_watchable_evidence({
            "analysis_basis": "video_media", "summary": "画面摘要",
        }))
        for record in (
            {"analysis_basis": "metadata", "content_summary": "简介"},
            {"analysis_basis": "seen_only", "content_summary": "曾经看过"},
            {"analysis_basis": "legacy", "analysis": "旧的完整分析但无标签"},
            {"analysis": "无标签摘要"},
            {"analysis_basis": "subtitles", "content_analyzed": False, "analysis": "预览"},
            {"record_kind": "preview", "analysis_basis": "video_media", "analysis": "预览卡"},
            {"record_kind": "metadata_only", "analysis_basis": "video_media", "analysis": "仅简介"},
            {"analysis_basis": "video_media", "analysis": ""},
            {"analysis_basis": "subtitles", "summary": "曾经看过该视频，细节已经淡忘"},
            "not a dict", None,
        ):
            self.assertFalse(evidence.has_watchable_evidence(record), record)

    def test_预览记录分型(self):
        self.assertTrue(evidence.is_preview_record({"content_analyzed": False}))
        self.assertTrue(evidence.is_preview_record({"source": "group_share"}))
        self.assertTrue(evidence.is_preview_record({"record_kind": "preview"}))
        self.assertFalse(evidence.is_preview_record({
            "analysis_basis": "video_media", "content_analyzed": True, "summary": "真实内容",
        }))


class CachedMemoryEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_预览语义记忆不回填成可信摘要(self):
        bot = EvidenceBot()
        bot._memory = [{
            "bvid": BV, "memory_type": "video", "source": "bilibili",
            "text": f"[2026-10-01 10:00] 群聊有人分享了B站视频《木工抽屉》，UP:工匠，简介:制作抽屉",
            "video_title": "木工抽屉", "owner_mid": "42",
        }]
        bot.files[config.VIDEO_MEMORY_FILE] = {}
        self.assertIsNone(bot._cached_video_memory(BV))
        self.assertEqual(bot.files.get(config.VIDEO_MEMORY_FILE), {}, "不能把预览写回内容缓存")

    async def test_旧缓存无标签与旧外部摘要都不算证据(self):
        bot = EvidenceBot()
        bot.files[config.VIDEO_MEMORY_FILE] = {
            BV: {"bvid": BV, "title": "木工", "analysis": "摘要", "summary": "摘要",
                 "time": "2026-10-01 10:00"},
        }
        self.assertIsNone(bot._cached_video_memory(BV))
        bot.files[config.VIDEO_MEMORY_FILE] = {}
        bot.files[config.EXTERNAL_MEMORY_FILE] = {
            BV: {"title": "木工", "description": "旧外部简介", "score": 7.8},
        }
        self.assertIsNone(bot._cached_video_memory(BV))

    async def test_带证据的语义记忆与外部摘要可读取(self):
        bot = EvidenceBot()
        bot._memory = [{
            "bvid": BV, "memory_type": "video", "source": "bilibili",
            "text": "[2026-10-01] Bot看了视频《木工抽屉》内容：先切木料再做榫卯",
            "video_summary": "先切木料再做榫卯", "video_title": "木工抽屉",
            "analysis_basis": "video_media", "content_analyzed": True,
            "time": "2026-10-01 10:00",
        }]
        item = bot._cached_video_memory(BV)
        self.assertIsNotNone(item)
        self.assertEqual(item["summary"], "先切木料再做榫卯")
        self.assertEqual(item["source"], "semantic_memory")
        self.assertEqual(item["analysis_basis"], "video_media")
        self.assertIn(BV, bot.files[config.VIDEO_MEMORY_FILE])

        bot2 = EvidenceBot()
        bot2.files[config.EXTERNAL_MEMORY_FILE] = {
            BV: {"title": "木工", "description": "旧但带证据的摘要", "score": 7.8,
                 "analysis_basis": "subtitles", "content_analyzed": True},
        }
        item2 = bot2._cached_video_memory(BV)
        self.assertIsNotNone(item2)
        self.assertEqual(item2["source"], "external_memory")
        self.assertEqual(item2["analysis_basis"], "subtitles")

    async def test_旧数据导入与即时集合只看正向证据(self):
        bot = EvidenceBot()
        bot.files[config.WATCH_LOG_FILE] = [
            {"time": "2026-10-01 10:00", "bvid": "BVpreview00001", "title": "预览"},
        ]
        bot.files[config.VIDEO_MEMORY_FILE] = {
            "BVpreview00001": {"bvid": "BVpreview00001", "source": "group_share",
                               "analysis": "根据标题猜测", "content_analyzed": False},
            "BVlegacy000001": {"bvid": "BVlegacy000001", "analysis": "无标签旧摘要"},
            "BVreal00000001": {"bvid": "BVreal00000001", "analysis": "真实字幕摘要",
                               "analysis_basis": "subtitles", "content_analyzed": True},
        }
        bot.files[config.EXTERNAL_MEMORY_FILE] = {
            "BVextold000001": {"description": "无标签外部摘要"},
        }
        bot.files[config.SEEN_VIDEOS_FILE] = {
            "BVledger000001": {"bvid": "BVledger000001", "watch_count": 1},
        }
        records = bot._legacy_seen_video_records()
        seen = {rec["bvid"] for rec in records}
        self.assertEqual(seen, {"BVreal00000001"})
        self.assertEqual(set(await bot._seen_video_bvids()), {"BVreal00000001"})
        self.assertFalse(await bot._has_seen_video("BVpreview00001"))

    async def test_重启账本迁移不导入预览与无标签旧记录(self):
        bot = EvidenceBot()
        bot.layered_runtime = FakeLayered()
        bot.files[config.WATCH_LOG_FILE] = [
            {"time": "2026-10-01 10:00", "bvid": "BVpreview00001", "content_summary": "看卡片"},
        ]
        bot.files[config.VIDEO_MEMORY_FILE] = {
            "BVlegacy000001": {"bvid": "BVlegacy000001", "summary": "无标签摘要"},
        }
        bot.files[config.EXTERNAL_MEMORY_FILE] = {"BVextold000001": {"description": "旧简介"}}
        count = await bot._initialize_seen_videos()
        self.assertEqual(count, 0)
        self.assertEqual(await bot._seen_video_bvids(), set())
        # 有正向证据的新记录才进账本
        bot.files[config.VIDEO_MEMORY_FILE]["BVreal00000001"] = {
            "bvid": "BVreal00000001", "analysis": "真实内容", "analysis_basis": "video_media",
            "content_analyzed": True,
        }
        count = await bot._initialize_seen_videos()
        self.assertEqual(count, 1)
        self.assertEqual(await bot._seen_video_bvids(), {"BVreal00000001"})

    async def test_语义召回排除预览与无证据视频记忆(self):
        bot = EvidenceBot()
        bot._memory = [
            {"rpid": "p1", "memory_type": "video_preview", "record_kind": "preview",
             "content_analyzed": False, "source": "group_share", "scope": "self",
             "user_id": "self", "text": "分享了木工抽屉", "embedding": [1.0, 0.0]},
            {"rpid": "p2", "memory_type": "video", "source": "bilibili", "scope": "proactive",
             "user_id": "self", "text": "Bot看了视频《木工抽屉》摘要",
             "embedding": [1.0, 0.0]},
            {"rpid": "p3", "memory_type": "video", "source": "proactive_watch", "scope": "proactive",
             "user_id": "self", "analysis_basis": "video_media", "content_analyzed": True,
             "text": "Bot看了视频《木工抽屉》真实摘要", "embedding": [1.0, 0.0]},
        ]
        recalled = await bot._search_memories("木工抽屉", memory_types={"video"}, score_threshold=0.5)
        self.assertEqual(len(recalled), 1)
        self.assertIn("真实摘要", recalled[0])
        raw = await bot._search_memories_raw("木工抽屉", memory_types={"video"}, score_threshold=0.5)
        self.assertEqual([rec.get("rpid") for _, rec in raw], ["p3"])
        glob = await bot._search_global_relevant("木工抽屉", reader_scope="admin")
        self.assertEqual(len(glob), 1)
        self.assertIn("真实摘要", glob[0])


class ReplyColdStartTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply冷启动不标已看且只写预览类型(self):
        bot = EvidenceBot(mode="reply")
        event = Event(URL)
        out = []
        async for chunk in bot._handle_bili_share(event, trigger_mode="auto"):
            out.append(chunk)
        self.assertEqual(len(out), 1, "只发解析卡")
        self.assertEqual(bot.analysis_calls, 0)
        self.assertEqual(bot.eval_calls, 0)
        self.assertFalse(await bot._has_seen_video(BV))
        self.assertNotIn(BV, (bot.files.get(config.SEEN_VIDEOS_FILE) or {}))
        self.assertIsNone(bot._cached_video_memory(BV))
        self.assertEqual(bot.files.get(config.VIDEO_MEMORY_FILE, {}), {}, "reply 不写视频内容型记忆")
        self.assertEqual(bot.files.get(config.WATCH_LOG_FILE, []), [], "预览不算一次观看")
        previews = [w for w in bot.memory_writes if w["memory_type"] != "video"]
        self.assertEqual(len(previews), 1)
        rec = previews[0]["record"]
        self.assertEqual(rec["memory_type"], "video_preview")
        self.assertEqual(rec["record_kind"], "preview")
        self.assertIs(rec["content_analyzed"], False)
        self.assertEqual(rec["source"], "group_share")
        self.assertNotIn("video", [w["memory_type"] for w in bot.memory_writes])
        # 后续 watch 正常分析
        result = await bot._watch_video_and_save_memory(BV)
        self.assertFalse(result["from_cache"])
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(bot.eval_calls, 1)
        self.assertTrue(result["ok"])
        self.assertTrue(await bot._has_seen_video(BV))

    async def test_解析卡记忆不被当内容召回(self):
        bot = EvidenceBot(mode="reply")
        async for _ in bot._handle_bili_share(Event(URL), trigger_mode="auto"):
            pass
        # 给预览记录也放上向量，语义召回仍不能读它
        for rec in bot._memory:
            rec["embedding"] = [1.0, 0.0]
        recalled = await bot._search_memories("木工抽屉", score_threshold=0.5)
        self.assertEqual(recalled, [])

    async def test_清缓存与重启账本三视角都无假已看(self):
        bot = EvidenceBot(mode="reply")
        async for _ in bot._handle_bili_share(Event(URL), trigger_mode="auto"):
            pass
        bot.layered_runtime = FakeLayered()
        self.assertEqual(await bot._initialize_seen_videos(), 0)
        self.assertEqual(await bot._seen_video_bvids(), set())
        bot.files[config.VIDEO_MEMORY_FILE] = {}
        self.assertIsNone(bot._cached_video_memory(BV))
        self.assertFalse(await bot._has_seen_video(BV))


class ShareModesEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_both首次分析评价记录各1评论不超过1(self):
        bot = EvidenceBot(mode="both")
        comments = []
        async def send_comment(*args, **kwargs):
            comments.append((args, kwargs))
            return 1
        bot._send_comment = send_comment
        out = []
        async for chunk in bot._handle_bili_share(Event(URL), trigger_mode="auto"):
            out.append(chunk)
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(bot.eval_calls, 1)
        logs = bot.files.get(config.WATCH_LOG_FILE, [])
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["bvid"], BV)
        self.assertTrue(logs[0].get("watch_id"))
        self.assertEqual(logs[0]["analysis_basis"], "video_media")
        self.assertTrue(await bot._has_seen_video(BV))
        self.assertLessEqual(len(comments), 1)
        # 发卡在前，观看只记录一次
        self.assertTrue(any("木工抽屉" in getattr(c, "text", "") for c in out))
        # 第二次命中缓存：不重复分析/评价/落账
        async for _ in bot._handle_bili_share(Event(URL), trigger_mode="auto"):
            pass
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(bot.eval_calls, 1)
        self.assertEqual(len(bot.files.get(config.WATCH_LOG_FILE, [])), 1)

    async def test_both发卡失败仍真实观看(self):
        bot = EvidenceBot(mode="both")
        async def boom(event, info, intro, bvid):
            raise RuntimeError("send failed")
            yield  # pragma: no cover
        bot._send_share_reply = boom
        out = []
        async for chunk in bot._handle_bili_share(Event(URL), trigger_mode="auto"):
            out.append(chunk)
        self.assertEqual(out, [])
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(bot.eval_calls, 1)
        self.assertEqual(len(bot.files.get(config.WATCH_LOG_FILE, [])), 1)

    async def test_silent真实观看但零消息零推荐零背景注入(self):
        bot = EvidenceBot(mode="silent")
        event = Event(URL)
        out = []
        async for chunk in bot._handle_bili_share(event, trigger_mode="auto"):
            out.append(chunk)
        self.assertEqual(out, [], "silent 零消息")
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(bot.eval_calls, 1)
        logs = bot.files.get(config.WATCH_LOG_FILE, [])
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["actions"], [])
        self.assertEqual(logs[0].get("recommended_at", ""), "")
        self.assertNotIn("recommended_at", logs[0])
        self.assertNotIn(config.OWNER_RECOMMEND_LOG_FILE, bot.files)
        self.assertFalse(getattr(bot, "_owner_recommended_bvids", set()))
        self.assertFalse(bot._recent_group_share_context if hasattr(bot, "_recent_group_share_context") else {})
        req = types.SimpleNamespace(prompt="hi", extra_user_content_parts=[])
        self.assertFalse(bot._inject_recent_group_share_into_request(event, req))
        self.assertEqual(req.prompt, "hi")
        self.assertEqual(bot._get_recent_group_share_prompt(event), "")

    async def test_off完全不解析(self):
        bot = EvidenceBot(mode="off")
        out = []
        async for chunk in bot._handle_bili_share(Event(URL), trigger_mode="auto"):
            out.append(chunk)
        self.assertEqual(out, [])
        self.assertEqual(bot.analysis_calls, 0)
        self.assertEqual(bot.eval_calls, 0)
        self.assertEqual(bot.files, {})
        self.assertEqual(bot.memory_writes, [])
        self.assertEqual(bot._memory, [])

    async def test_watch模式回复只消费本次结构化结果(self):
        bot = EvidenceBot(mode="watch")
        bot.analysis_text = "【仅分析部分视频片段，不能确认全部内容】先切木料，再做榫卯。"
        out = []
        async for chunk in bot._handle_bili_share(Event(URL), trigger_mode="auto"):
            out.append(getattr(chunk, "text", str(chunk)))
        self.assertEqual(len(out), 1)
        self.assertIn("部分片段", out[0])
        self.assertNotIn("看完了", out[0])

    async def test_watch模式无标签摘要不声称看完(self):
        bot = EvidenceBot(mode="watch")
        bot.analysis_basis = "metadata"
        bot.analysis_text = "仅依据标题简介：一个木工视频"
        out = []
        async for chunk in bot._handle_bili_share(Event(URL), trigger_mode="auto"):
            out.append(getattr(chunk, "text", str(chunk)))
        self.assertEqual(len(out), 1)
        self.assertNotIn("看完了", out[0])
        self.assertIn("标题和简介", out[0])
        self.assertEqual(bot.eval_calls, 0)
        self.assertEqual(bot.files.get(config.WATCH_LOG_FILE, []), [])
        self.assertFalse(await bot._has_seen_video(BV))
        self.assertEqual([w for w in bot.memory_writes if w["memory_type"] == "video"], [])


class StructuredWatchResultTests(unittest.IsolatedAsyncioTestCase):
    async def test_首次分析返回结构化结果并落一条观看记录(self):
        bot = EvidenceBot()
        result = await bot._watch_video_and_save_memory(BV)
        self.assertTrue(result["ok"])
        self.assertEqual(result["basis"], "video_media")
        self.assertFalse(result["from_cache"])
        self.assertFalse(result["faded"])
        self.assertFalse(result["partial"])
        self.assertTrue(result["evaluated"])
        self.assertTrue(result["watch_id"])
        self.assertTrue(result["attempt_id"])
        self.assertTrue(result["summary"])
        logs = bot.files[config.WATCH_LOG_FILE]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["watch_id"], result["watch_id"])
        self.assertEqual(logs[0]["analysis_basis"], "video_media")
        self.assertTrue(logs[0]["content_analyzed"])
        second = await bot._watch_video_and_save_memory(BV)
        self.assertTrue(second["from_cache"])
        self.assertFalse(second["evaluated"])
        self.assertEqual(second["basis"], "video_media")
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(len(bot.files[config.WATCH_LOG_FILE]), 1, "缓存读取不算新观看")

    async def test_显式重看生成新watch_id并新增一条(self):
        bot = EvidenceBot()
        first = await bot._watch_video_and_save_memory(BV)
        second = await bot._watch_video_and_save_memory(BV, force_rewatch=True)
        self.assertFalse(second["from_cache"])
        self.assertNotEqual(first["watch_id"], second["watch_id"])
        logs = bot.files[config.WATCH_LOG_FILE]
        self.assertEqual(len(logs), 2)
        self.assertEqual(len({row["watch_id"] for row in logs}), 2)
        self.assertEqual(bot.analysis_calls, 2)

    async def test_partial标记传出但仍按现状评价(self):
        bot = EvidenceBot()
        bot.analysis_text = "【仅分析部分视频片段，不能确认全部内容】只看到前五分钟。"
        result = await bot._watch_video_and_save_memory(BV)
        self.assertTrue(result["partial"])
        self.assertEqual(result["basis"], "video_media")
        self.assertTrue(result["evaluated"], "partial 是否不评分待产品确认，保持现状仍评价")
        self.assertEqual(bot.eval_calls, 1)

    async def test_无标签metadata不评分不落账不写长期记忆(self):
        bot = EvidenceBot()
        bot.analysis_basis = "metadata"
        bot.analysis_text = "仅依据标题简介，没有字幕或画面"
        result = await bot._watch_video_and_save_memory(BV)
        self.assertTrue(result["ok"])
        self.assertEqual(result["basis"], "metadata")
        self.assertFalse(result["evaluated"])
        self.assertEqual(bot.eval_calls, 0)
        self.assertEqual(bot.files.get(config.WATCH_LOG_FILE, []), [])
        self.assertFalse(await bot._has_seen_video(BV))
        self.assertEqual([w for w in bot.memory_writes if w["memory_type"] == "video"], [])
        cached = bot.files[config.VIDEO_MEMORY_FILE][BV]
        self.assertFalse(cached["content_analyzed"])
        self.assertEqual(cached["record_kind"], "metadata_only")
        self.assertIsNone(bot._cached_video_memory(BV))

    async def test_评价失败保留内容与待补评记录_补评沿用原编号时间依据不重下(self):
        bot = EvidenceBot(eval_result=None)
        bot.eval_result = lambda info, desc: None
        result = await bot._watch_video_and_save_memory(BV)
        self.assertTrue(result["ok"])
        self.assertTrue(result["evaluated"] is False)
        self.assertEqual(result["basis"], "video_media")
        logs = bot.files[config.WATCH_LOG_FILE]
        self.assertEqual(len(logs), 1)
        failed = logs[0]
        self.assertEqual(failed["evaluation_status"], "failed")
        self.assertEqual(failed["watch_id"], result["watch_id"])
        self.assertTrue(failed["content_summary"])
        self.assertTrue(await bot._has_seen_video(BV))
        cached = bot.files[config.VIDEO_MEMORY_FILE][BV]
        self.assertIsNone(cached["score"])
        self.assertEqual(cached["evaluation_status"], "failed")
        self.assertEqual(cached["analysis"], bot.analysis_text)
        original_time = failed["time"]
        original_watch_id = failed["watch_id"]
        attempts_before = failed["attempt_id"]
        bot.eval_result = {
            "score": 7.9, "score_reason": "补评理由", "mood": "平静",
            "review": "补评感想", "comment": "补评短评",
        }
        outcome = await trial._reevaluate_watch(bot, original_watch_id)
        self.assertTrue(outcome["ok"])
        self.assertTrue(outcome["folded"])
        self.assertEqual(bot.analysis_calls, 1, "补评不重下不重析")
        logs = bot.files[config.WATCH_LOG_FILE]
        self.assertEqual(len(logs), 1, "不新增记录")
        after = logs[0]
        self.assertEqual(after["watch_id"], original_watch_id)
        self.assertEqual(after["time"], original_time, "不改原观看时间")
        self.assertEqual(after["evaluation_status"], "")
        self.assertEqual(after["score"], 7.9)
        self.assertNotEqual(after["attempt_id"], attempts_before, "补评产生新 attempt_id")
        self.assertEqual(after["actions"], [], "补评不追补互动")

    async def test_淡忘缓存仍带原依据且话术不称看完(self):
        bot = EvidenceBot()
        await bot._watch_video_and_save_memory(BV)
        old = (datetime.now() - timedelta(days=100)).strftime("%Y-%m-%d %H:%M")
        bot.files[config.VIDEO_MEMORY_FILE][BV]["time"] = old
        result = await bot._watch_video_and_save_memory(BV)
        self.assertTrue(result["from_cache"])
        self.assertTrue(result["faded"])
        self.assertEqual(result["basis"], "video_media")
        self.assertTrue(result["summary"])
        line = bot._build_watch_line(BV, {"title": "木工抽屉"}, result)
        self.assertNotIn("看完了", line)
        self.assertIn("记忆", line)
        self.assertEqual(bot.analysis_calls, 1)

    async def test_只剩痕迹只给seen_only不给评分(self):
        bot = EvidenceBot()
        bot.config["ENABLE_VIDEO_LONG_TERM_MEMORY"] = False
        await bot._watch_video_and_save_memory(BV)
        bot.files[config.VIDEO_MEMORY_FILE] = {}
        bot._memory = []
        calls_before = bot.eval_calls
        result = await bot._watch_video_and_save_memory(BV)
        self.assertTrue(result["seen_only"])
        self.assertEqual(result["basis"], "seen_only")
        self.assertFalse(result["evaluated"])
        self.assertEqual(bot.eval_calls, calls_before)
        self.assertEqual(bot.analysis_calls, 1)
        self.assertNotIn("score", result)
        self.assertEqual(len(bot.files[config.WATCH_LOG_FILE]), 1)
        line = bot._build_watch_line(BV, {"title": "木工抽屉"}, result)
        self.assertNotIn("看完了", line)


class EvaluationGateEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def _gate_bot(self):
        bot = EvidenceBot()
        bot._llm_call = AsyncMock()
        bot._get_system_prompt = AsyncMock(return_value="人设")
        bot._get_today_mood = lambda: ("平静", "")
        bot._owner_recommendation_context = AsyncMock(return_value="")
        bot._format_recent_taste_summary = lambda _log: ""
        bot._format_recent_preference_summary = lambda _log: ""
        bot._like_video = AsyncMock()
        bot._coin_video = AsyncMock()
        bot._fav_video = AsyncMock()
        bot._send_comment = AsyncMock()
        bot._follow_user = AsyncMock()
        return bot

    async def test_无标签legacy仅简介摘要不评分不互动(self):
        bot = self._gate_bot()
        for info, description in (
            ({"title": "木工", "analysis_basis": "legacy", "content_summary": "只有标题简介"}, "只有简介"),
            ({"title": "木工", "content_summary": "无标签摘要"}, "只有简介"),
            ({"title": "木工", "analysis_basis": "metadata", "content_summary": "简介"}, "只有简介"),
            ({"title": "木工", "analysis_basis": "seen_only", "content_summary": "痕迹"}, "痕迹"),
            ({"title": "木工", "analysis_basis": "video_media", "content_summary": ""}, ""),
        ):
            with self.subTest(info=info):
                result = await ProactiveMixin._evaluate_video(bot, info, description)
                self.assertIsNone(result)
                self.assertEqual(info["_evaluation_diagnostic"]["stage"], "content")
        bot._llm_call.assert_not_awaited()
        for mock in (bot._like_video, bot._coin_video, bot._fav_video, bot._send_comment, bot._follow_user):
            mock.assert_not_awaited()

    async def test_正向证据可进入评价(self):
        bot = self._gate_bot()
        bot._llm_call = AsyncMock(return_value=json.dumps({
            "score": 8.0, "score_reason": "讲得清楚", "comment": "不错",
            "mood": "开心", "review": "榫卯有意思", "want_follow": False,
            "recommend_owner": False, "recommend_reason": "", "partition": "手工",
            "preference_signals": [], "search_keywords": [],
        }, ensure_ascii=False))
        result = await ProactiveMixin._evaluate_video(
            bot, {"title": "木工", "analysis_basis": "subtitles"}, "先切木料再做榫卯"
        )
        self.assertEqual(result["score"], 8.0)
        bot._llm_call.assert_awaited_once()


class PollutedAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_旧污染清单只读不改数据(self):
        bot = EvidenceBot()
        bot.files[config.WATCH_LOG_FILE] = [
            {"time": "2026-10-01 10:00", "bvid": "BVpreview00001", "analysis_basis": "legacy",
             "title": "旧预览", "score": 7},
            {"time": "2026-10-01 11:00", "bvid": "BVgood0000001", "analysis_basis": "video_media",
             "content_analyzed": True, "content_summary": "真实摘要", "title": "真的"},
        ]
        bot.files[config.VIDEO_MEMORY_FILE] = {
            "BVpreview00001": {"bvid": "BVpreview00001", "source": "group_share",
                               "analysis": "根据标题猜测", "record_kind": "preview",
                               "content_analyzed": False},
            "BVlegacy000001": {"bvid": "BVlegacy000001", "analysis": "无标签旧摘要"},
        }
        bot.files[config.EXTERNAL_MEMORY_FILE] = {
            "BVextold000001": {"description": "无标签外部摘要"},
        }
        bot.files[config.SEEN_VIDEOS_FILE] = {
            "BVledger000001": {"bvid": "BVledger000001", "watch_count": 1},
        }
        bot._memory = [
            {"bvid": "BVpreview00001", "memory_type": "video", "source": "bilibili",
             "text": "群聊分享预览摘要"},
        ]
        before_files = copy.deepcopy(bot.files)
        before_memory = copy.deepcopy(bot._memory)
        bot.save_calls = 0
        report = evidence.audit_polluted_watch_records(bot)
        self.assertTrue(report["read_only"])
        self.assertEqual(bot.save_calls, 0, "审计不能写盘")
        self.assertEqual(bot.files, before_files)
        self.assertEqual(bot._memory, before_memory)
        sources = {row["source"] for row in report["records"]}
        for expected in ("watch_log", "video_memory", "external_memory", "seen_videos", "semantic_memory"):
            self.assertIn(expected, sources)
        bvids = {(row["source"], row["bvid"]) for row in report["records"]}
        self.assertNotIn(("watch_log", "BVgood0000001"), bvids)
        self.assertNotIn(("video_memory", "BVgood0000001"), bvids)
        self.assertEqual(report["total"], len(report["records"]))
        self.assertEqual(sum(report["by_source"].values()), report["total"])


if __name__ == "__main__":
    unittest.main()
