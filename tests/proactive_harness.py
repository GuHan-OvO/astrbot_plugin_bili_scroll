"""主动观看流程的离线测试夹具（A8/A3 共用，不联网、不写真实数据目录）。

FlowBot 继承真实的 ProactiveMixin：动作门槛、预算意图、动作运行时、watch_log
写入都走生产代码；只替掉 B站 I/O、模型生成和 JSON 落盘。
"""

from __future__ import annotations

import asyncio
import copy
import types
from unittest.mock import AsyncMock, patch

import core.proactive as proactive_module
import core.watch_log as watch_log_module
from core import config as core_config
from core.content_protocol import ContentProtocolError
from core.proactive import ProactiveMixin
from core.runtime import EventRuntime
from core.video import VideoMixin
from core.write_result import WriteResult, WriteState

VIDEO = {
    "bvid": "BV1test00001",
    "title": "木工抽屉制作",
    "up_name": "工匠",
    "up_mid": "555",
    "oid": 4242,
    "duration": 300,
    "tname": "手工",
    "pic": "",
}

EVALUATION = {
    "score": 8.5,
    "score_reason": "榫卯演示清楚",
    "mood": "开心",
    "review": "抽屉合拢时看懂了榫头",
    "comment": "榫卯那段讲得明白",
    "want_follow": False,
    "recommend_owner": False,
    "recommend_reason": "",
    "partition": "手工",
    "preference_signals": [],
    "search_keywords": [],
}


class FlowBot(ProactiveMixin, VideoMixin):
    def __init__(
        self,
        config=None,
        *,
        layered=None,
        watch_log=None,
        files=None,
        video=None,
        up_videos=None,
        evaluation=None,
        public_comment="榫卯那段讲得明白",
        owner_rec_text="这个抽屉机关真巧妙",
        analysis_text="先切木料，再做榫卯，最后演示抽屉合拢。",
        analysis_basis="video_media",
        analysis_fails=False,
        eval_fails=False,
        analysis_delay=0.0,
        write_result: WriteResult | None = None,
    ):
        self.config = {
            "DEDE_USER_ID": "10001",
            "BILI_JCT": "csrf",
            "OWNER_MID": "9001",
            "OWNER_NAME": "主人",
            "OWNER_BILI_NAME": "主人",
            "ENABLE_PROACTIVE": True,
            "ENABLE_PROACTIVE_LLM_PREFILTER": False,
            "PROACTIVE_LLM_PACE": False,
            "ENABLE_VIDEO_LONG_TERM_MEMORY": True,
            "COMMENT_VERIFY_ENABLED": False,
            "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0,
            "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0,
            "AUTONOMOUS_REPLY_DAILY_LIMIT": 0,
            "AUTONOMOUS_PRIVATE_DAILY_LIMIT": 0,
            "PROACTIVE_LIKE": True,
            "PROACTIVE_COIN": False,
            "PROACTIVE_FAV": True,
            "PROACTIVE_COMMENT": True,
            "PROACTIVE_FOLLOW": True,
            "PROACTIVE_COMMENT_COUNT": 1,
            "PROACTIVE_COMMENT_DAILY_LIMIT": 2,
            "ENABLE_OWNER_RECOMMEND": True,
            "RECOMMEND_OWNER_DELIVERY": "private_message",
            "RECOMMEND_OWNER_MIN_SCORE": 7,
            "RECOMMEND_OWNER_DAILY_LIMIT": 3,
            "RECOMMEND_OWNER_MIN_GAP_MINUTES": 0,
            **(config or {}),
        }
        self.files = {
            core_config.WATCH_LOG_FILE: list(watch_log or []),
            core_config.VIDEO_MEMORY_FILE: {},
            core_config.EXTERNAL_MEMORY_FILE: {},
            core_config.COMMENTED_FILE: [],
            core_config.PROACTIVE_LOG_FILE: [],
            core_config.OWNER_RECOMMEND_LOG_FILE: {},
            core_config.PROACTIVE_TRIGGER_LOG_FILE: [],
        }
        for path, value in (files or {}).items():
            self.files[path] = copy.deepcopy(value)
        self.video = dict(video or VIDEO)
        self.up_videos = dict(up_videos or {})
        if not self.up_videos:
            self.up_videos[str(self.video.get("up_mid", "555"))] = dict(self.video)
        self.evaluation = dict(EVALUATION if evaluation is None else evaluation)
        self.public_comment = public_comment
        self.owner_rec_text = owner_rec_text
        self.analysis_text = analysis_text
        self.analysis_basis = analysis_basis
        self.analysis_fails = analysis_fails
        self.eval_fails = eval_fails
        self.write_result = write_result or WriteResult.success(rpid=7001)
        self.cookie_ok = True
        self._memory = []
        self.analysis_delay = float(analysis_delay or 0.0)
        self.analysis_waiter = None
        self.analysis_started = None

        self.analysis_calls = 0
        self.eval_calls = 0
        self.mark_seen_calls = []
        self.comment_gen_calls = 0
        self.rec_gen_calls = 0
        self.write_calls = []
        self.actions_requested = []
        self.action_outcomes = []
        self.memory_writes = []

        self.layered_runtime = layered
        self.event_runtime = EventRuntime(observer=layered)

    # ── 存储替身 ──────────────────────────────────────────────
    def _load_json(self, path, default=None):
        return copy.deepcopy(self.files.get(str(path), default))

    def _save_json(self, path, value):
        self.files[str(path)] = copy.deepcopy(value)

    # ── 环境与取数 ────────────────────────────────────────────
    def _get_environment_status(self):
        return {"features": {"proactive_video_media": True}}

    async def check_cookie(self):
        return self.cookie_ok, ""

    async def get_followings(self, mid=None):
        return []

    async def _get_up_latest_video(self, mid):
        video = self.up_videos.get(str(mid))
        return copy.deepcopy(video) if video else None

    async def _get_fav_pool_videos(self):
        return []

    async def _get_pool_videos(self, min_pubdate=0):
        return []

    async def _seen_video_bvids(self):
        return set()

    async def _decide_proactive_search_queries(self, watch_log=None):
        return []

    async def _get_proactive_search_videos(self, keywords, limit, watched_bvids=None):
        return []

    def _get_taste_tids(self):
        return []

    async def _should_watch_video_before_download(self, video, taste_tids, rejected_count, max_rejects):
        return True, ""

    async def _get_video_oid(self, bvid):
        return self.video.get("oid", 4242)

    async def _get_video_info(self, oid):
        video = self.video
        return {
            "bvid": video.get("bvid", ""),
            "title": video.get("title", ""),
            "desc": "制作抽屉的完整过程",
            "owner_name": video.get("up_name", ""),
            "owner_mid": str(video.get("up_mid", "")),
            "tname": video.get("tname", ""),
            "duration": video.get("duration", 0),
            "pic": video.get("pic", ""),
            "cid": video.get("cid", 2),
        }

    async def _seen_video_record(self, bvid):
        return None

    async def _analyze_video_with_vision(self, info):
        self.analysis_calls += 1
        if self.analysis_fails:
            info.setdefault("_media_diagnostics", []).append({"stage": "analysis", "reason": "injected"})
            return "视频信息获取失败"
        info["analysis_basis"] = self.analysis_basis
        if self.analysis_started is not None:
            self.analysis_started.set()
        if self.analysis_waiter is not None:
            await self.analysis_waiter()
        if self.analysis_delay:
            await asyncio.sleep(self.analysis_delay)
        return self.analysis_text

    async def _evaluate_video(self, info, description):
        self.eval_calls += 1
        if self.eval_fails:
            return None
        return copy.deepcopy(self.evaluation)

    async def _mark_video_seen(self, bvid, info=None, source="watch", *, increment=True, watch_id=None):
        self.mark_seen_calls.append((bvid, source, increment, watch_id))
        return True

    async def _save_self_memory_record(self, thread_id, text, source="bilibili", memory_type="chat", user_id="self", extra=None):
        self.memory_writes.append((thread_id, text, memory_type, extra or {}))
        return None

    async def _inject_watch_into_companion(self, entry):
        return False

    async def _generate_proactive_comment(self, video_info, video_description):
        self.comment_gen_calls += 1
        return self.public_comment

    async def _compose_owner_recommendation(self, *, on, delivery, title, video_description, review, rec_reason):
        self.rec_gen_calls += 1
        if self.owner_rec_text is None:
            raise ContentProtocolError("recommendation_skipped")
        return self.owner_rec_text

    # ── 动作运行时包装：记录真实请求 ───────────────────────────
    async def _execute_proactive_action(self, key, kind, target_id, handler, *, metadata=None):
        request_meta = dict(metadata or {})
        self.actions_requested.append((key, kind, request_meta))
        outcome = await ProactiveMixin._execute_proactive_action(
            self, key, kind, target_id, handler, metadata=request_meta
        )
        self.action_outcomes.append((key, kind, outcome))
        return outcome

    # ── 写操作替身：返回三态结果并记录 ─────────────────────────
    def _record_write(self, name, *args, **kwargs):
        self.write_calls.append((name, args, kwargs))
        return self.write_result

    async def _like_video(self, aid, error_sink=None):
        return self._record_write("like", aid)

    async def _coin_video(self, aid, num=1, error_sink=None):
        return self._record_write("coin", aid, num=num)

    async def _fav_video(self, aid, error_sink=None):
        return self._record_write("favorite", aid)

    async def _follow_user(self, mid):
        return self._record_write("follow", mid)

    async def _send_comment(self, oid, comment_text, oid_type=1, at_name_to_mid=None, error_sink=None):
        return self._record_write("comment", oid, comment_text, oid_type=oid_type, at_name_to_mid=at_name_to_mid)

    async def _send_bili_private_message(self, receiver_mid, text):
        return self._record_write("private_message", receiver_mid, text)

    async def _send_owner_recommend_qq(self, text, bvid):
        return self._record_write("qq_recommend", text, bvid)

    # ── 断言辅助 ──────────────────────────────────────────────
    def writes_named(self, name):
        return [item for item in self.write_calls if item[0] == name]

    def watch_entries(self):
        return self.files.get(core_config.WATCH_LOG_FILE, [])

    def proactive_log(self):
        return self.files.get(core_config.PROACTIVE_LOG_FILE, [])

    async def run_normal(self, *, max_watch=1, max_comment=None, request_id="req_harness_normal"):
        return await self._run_proactive_inner(max_watch=max_watch, max_comment=max_comment, request_id=request_id)

    async def run_special(self):
        return await self._run_special_follow_inner()


def patch_fast_random():
    """把等待/随机改为 0：只影响 proactive 模块里导入的 random 模块对象。"""
    return patch.object(proactive_module.random, "randint", return_value=0)


def patch_archive_dir(directory):
    return patch.object(watch_log_module, "archive_dir", return_value=str(directory))
