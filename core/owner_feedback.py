"""主人的反馈只改该改的地方（C1-07）。

这里维护两类互不影响的记录：

- **主人接收偏好**（``share_boost`` / ``share_pause`` / ``video_like``）：
  回答“主人愿意收到什么”。只影响给主人的主动分享，不改她的评分、
  观看口味或兴趣画像。
- **角色选片偏好**（``role_downweight``）：
  主人说“你最近少刷点这个吧”时，暂时降低她选这类内容的排序权重；
  只存在于本模块的过期降权层，不写进 PreferenceStore，也不改长期口味，
  到期或撤销后自动恢复。

数据落在 ``<DATA_DIR>/owner_feedback.json``，经插件既有的
``_load_json`` / ``_save_json`` 原子读写；坏 JSON 按空状态处理，不崩溃。
主人的内部 uid 只留在记录里用于归属校验，不进入日志、确认文案或 WebUI DTO。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime
from typing import Any

from .config import BINDING_FILE, OWNER_FEEDBACK_FILE, VIDEO_MEMORY_FILE, WATCH_LOG_FILE
from .intent import extract_local_targets
from .safe_logger import logger


DEFAULT_PAUSE_DAYS = 7
DEFAULT_ROLE_DAYS = 7
DEFAULT_BOOST_DAYS = 30
DEFAULT_REFERENCE_MAX_AGE = 48 * 3600
OWNER_DOWNWEIGHT_PENALTY = 0.40
"""主人要求“少刷点这个”时，候选排序的临时降权幅度。"""

KIND_SHARE_BOOST = "share_boost"
KIND_SHARE_PAUSE = "share_pause"
KIND_VIDEO_LIKE = "video_like"
KIND_ROLE_DOWNWEIGHT = "role_downweight"

_CATEGORY = {
    KIND_SHARE_BOOST: "owner_receive",
    KIND_SHARE_PAUSE: "owner_receive",
    KIND_VIDEO_LIKE: "video_once",
    KIND_ROLE_DOWNWEIGHT: "role_selection",
}
_KIND_LABEL = {
    KIND_SHARE_BOOST: "多给主人分享相似内容",
    KIND_SHARE_PAUSE: "暂停给主人分享",
    KIND_VIDEO_LIKE: "这条视频的一次正反馈",
    KIND_ROLE_DOWNWEIGHT: "她最近少刷这类内容",
}

_SPACE_RE = re.compile(r"\s+")
_BVID_RE = re.compile(r"BV[0-9A-Za-z]{10,}", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\]\[\)\(\"'<>]+", re.IGNORECASE)

# “你最近少刷点这个吧” → 她的选片偏好
_ROLE_RE = re.compile(
    r"(?:(?:你|妳)(?:最近|近来|这段时间|这几天)?少(?:刷|看)|^(?:最近|近来)?少(?:刷|看))"
    r"(?:一?点|一些|些)?"
)
# “以后多给我发这种 / 多给我发这个 UP / 这种多给我发点”
_BOOST_RE = re.compile(
    r"(?:以后|之后|今后|往后|平时)?多(?:给)?我(?:发|推|分享|来)"
    r"|多(?:发|推|分享)(?:一?点|一些|些|几条|几个)?(?:这种|这类|这个UP|这个up|这位UP|这位up|这个题材|这类题材|这种题材|这个分区)"
    r"|(?:这种|这类)(?:的)?(?:可以)?多(?:发|推|分享)"
)
# “最近别给我推这个 UP 了 / 别给我发这个题材了 / 少给我推这个”
_PAUSE_RE = re.compile(
    r"(?:别再?|不要|不用|不许|不想|少)(?:再|老是|总是|一直)?(?:给)?我(?:推|发|分享|送)"
    r"|(?:别再?|不要|不用|不许)(?:再)?(?:推|发|分享)(?:给)?我?"
    r"|(?:这条|这个视频|这条视频|这期|这一期|这个片子)(?:就)?(?:别|不要|不用)(?:再)?(?:发|推|分享)"
)
# “这条挺有意思 / 这条视频不错”
_LIKE_RE = re.compile(
    r"(?:这条|这条视频|这个视频|这期|这一期|这个片子|这集)[^。！？!?\n]{0,8}"
    r"(?:挺有意思|很有意思|有意思|挺好的|挺不错|不错|挺好看|好看|很棒|太棒了|喜欢)"
)
_UP_RE = re.compile(r"(?:up主?|博主|作者|阿婆主)", re.IGNORECASE)
_TOPIC_RE = re.compile(r"(?:题材|分区|类型|主题|领域)")
_VIDEO_RE = re.compile(r"(?:这条|这个视频|这条视频|这期|这一期|这个片子|这集)")
_SIMILAR_RE = re.compile(r"(?:这种|这类)")


def _now(now: Any = None) -> float:
    try:
        return float(now) if now is not None else time.time()
    except (TypeError, ValueError, OverflowError):
        return time.time()


def _clean(value: Any, limit: int = 120) -> str:
    return _SPACE_RE.sub(" ", str(value or "")).strip()[:limit]


def _date_text(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _int_config(config: Any, key: str, default: int, minimum: int = 1, maximum: int = 3650) -> int:
    try:
        raw = config.get(key, default) if config is not None else default
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        value = default
    return max(minimum, min(maximum, value))


def _extract_bvids(text: str) -> list[str]:
    seen: list[str] = []
    for match in _BVID_RE.finditer(str(text or "")):
        bvid = "BV" + match.group(0)[2:]
        if bvid not in seen:
            seen.append(bvid)
    for item in extract_local_targets(text):
        # extract_local_targets 返回 kind/value/raw；BV 型 value 统一成 BVxxxx。
        if isinstance(item, dict) and str(item.get("kind")) == "bvid":
            bvid = "BV" + str(item.get("value") or "")[2:]
            if bvid and bvid not in seen:
                seen.append(bvid)
    return seen


def _dedup_list(values: Any, limit: int = 12) -> list[str]:
    result: list[str] = []
    if isinstance(values, (str, bytes)):
        values = [values]
    for value in values or []:
        text = _clean(value, 80)
        if text and text not in result:
            result.append(text)
        if len(result) >= limit:
            break
    return result


def normalize_share(raw: Any) -> dict[str, Any] | None:
    """把分享/watch 记录（或调用方给的最小上下文）归一成可匹配的对象。"""
    if not isinstance(raw, dict):
        return None
    bvid = _clean(raw.get("bvid") or raw.get("video_id") or "", 40)
    if bvid and not bvid.lower().startswith("bv"):
        bvid = ""
    title = _clean(raw.get("title") or raw.get("video_title") or "", 160)
    up_mid = _clean(
        raw.get("up_mid") or raw.get("owner_mid") or raw.get("mid") or raw.get("uid") or "",
        40,
    )
    up_name = _clean(
        raw.get("up_name") or raw.get("owner_name") or raw.get("author") or raw.get("name") or "",
        80,
    )
    tname = _clean(
        raw.get("tname") or raw.get("partition") or raw.get("category") or "",
        80,
    )
    topic = _clean(raw.get("topic") or raw.get("theme") or raw.get("subject") or "", 80)
    topics = _dedup_list(
        [topic, tname, *(raw.get("topics") or [] if isinstance(raw.get("topics"), list) else []),
         *(raw.get("tags") or [] if isinstance(raw.get("tags"), list) else [])]
    )
    watch_id = _clean(raw.get("watch_id") or "", 80)
    share_id = _clean(raw.get("share_id") or watch_id or (f"bvid:{bvid}" if bvid else ""), 120)
    if not any((bvid, up_mid, up_name, tname, topic, title)):
        return None
    normalized: dict[str, Any] = {
        "share_id": share_id,
        "watch_id": watch_id,
        "bvid": bvid,
        "title": title,
        "up_mid": up_mid,
        "up_name": up_name,
        "tname": tname,
        "topic": topic,
        "topics": topics,
    }
    return normalized


def _share_label(share: dict[str, Any]) -> str:
    title = _clean(share.get("title"), 40)
    if title:
        return f"《{title}》"
    if share.get("bvid"):
        return str(share["bvid"])
    return "那条分享"


class OwnerFeedbackService:
    """主人反馈的持久化与生效判定；不依赖数据库、不直接外发任何消息。"""

    def __init__(self, plugin: Any, *, path: str | None = None) -> None:
        self._plugin = plugin
        self._path = str(path) if path else OWNER_FEEDBACK_FILE

    # ── 存储 ────────────────────────────────────────────────
    @property
    def _config(self) -> Any:
        config = getattr(self._plugin, "config", None)
        return config if config is not None else {}

    def _empty_state(self) -> dict[str, Any]:
        return {"version": 1, "feedback": [], "receipts": {}, "shares": []}

    def _load(self) -> dict[str, Any]:
        loader = getattr(self._plugin, "_load_json", None)
        raw: Any = None
        try:
            if callable(loader):
                raw = loader(self._path, {})
            elif os.path.exists(self._path):
                with open(self._path, "r", encoding="utf-8") as handle:
                    raw = json.load(handle)
        except Exception as exc:  # 坏 JSON / 读盘失败都退回空状态
            logger.warning(f"[BiliBot] 主人反馈记录读取失败，按空状态处理：{type(exc).__name__}")
            raw = None
        if not isinstance(raw, dict):
            return self._empty_state()
        state = self._empty_state()
        entries = raw.get("feedback")
        if isinstance(entries, list):
            state["feedback"] = [dict(item) for item in entries if isinstance(item, dict) and item.get("id")]
        receipts = raw.get("receipts")
        if isinstance(receipts, dict):
            state["receipts"] = {
                str(key): str(value)
                for key, value in receipts.items()
                if str(key) and str(value)
            }
        shares = raw.get("shares")
        if isinstance(shares, list):
            state["shares"] = [dict(item) for item in shares if isinstance(item, dict)]
        return state

    def _save(self, state: dict[str, Any]) -> None:
        saver = getattr(self._plugin, "_save_json", None)
        if callable(saver):
            saver(self._path, state)
            return
        target = os.path.abspath(self._path)
        folder = os.path.dirname(target)
        os.makedirs(folder, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".owner_feedback.", suffix=".tmp", dir=folder, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, target)
        finally:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass

    def _safe_load(self, path: str, default: Any) -> Any:
        loader = getattr(self._plugin, "_load_json", None)
        if callable(loader):
            try:
                value = loader(path, default)
                return value if value is not None else default
            except Exception:
                return default
        return default

    # ── 分享记录（用于把反馈关联到被引用/最近一次分享） ──────────
    def record_share(self, share: Any, *, now: Any = None) -> dict[str, Any] | None:
        normalized = normalize_share(share)
        if normalized is None:
            return None
        state = self._load()
        normalized["created_at"] = _now(now)
        state["shares"].append(normalized)
        if len(state["shares"]) > 200:
            state["shares"] = state["shares"][-200:]
        self._save(state)
        return normalized

    def latest_share(self, *, now: Any = None, max_age: float | None = None) -> dict[str, Any] | None:
        state = self._load()
        limit = DEFAULT_REFERENCE_MAX_AGE if max_age is None else float(max_age)
        current = _now(now)
        for item in reversed(state["shares"]):
            try:
                age = current - float(item.get("created_at", 0) or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if age <= limit:
                return dict(item)
        return None

    def _watch_or_cache(self, bvid: str = "", watch_id: str = "") -> dict[str, Any]:
        found: dict[str, Any] = {}
        history = self._safe_load(WATCH_LOG_FILE, [])
        if isinstance(history, list):
            for entry in reversed(history):
                if not isinstance(entry, dict):
                    continue
                same_watch = watch_id and str(entry.get("watch_id") or "") == watch_id
                same_bvid = bvid and str(entry.get("bvid") or "").lower() == bvid.lower()
                if same_watch or same_bvid:
                    found = {
                        "watch_id": str(entry.get("watch_id") or ""),
                        "bvid": str(entry.get("bvid") or ""),
                        "title": entry.get("title") or "",
                        "up_name": entry.get("up_name") or "",
                        "up_mid": entry.get("up_mid") or "",
                        "tname": entry.get("tname") or "",
                    }
                    break
        if bvid:
            cache = self._safe_load(VIDEO_MEMORY_FILE, {})
            item = cache.get(bvid) if isinstance(cache, dict) else None
            if isinstance(item, dict):
                merged = {
                    "watch_id": found.get("watch_id") or item.get("watch_id") or "",
                    "bvid": bvid,
                    "title": found.get("title") or item.get("title") or "",
                    "up_name": found.get("up_name") or item.get("owner_name") or item.get("up_name") or "",
                    "up_mid": found.get("up_mid") or item.get("owner_mid") or item.get("up_mid") or "",
                    "tname": found.get("tname") or item.get("tname") or "",
                }
                found = {key: value for key, value in merged.items() if value}
        return found

    def _find_recorded_share(self, state: dict[str, Any], *, bvid: str = "", watch_id: str = "", share_id: str = "", title_text: str = "") -> dict[str, Any] | None:
        for item in reversed(state["shares"]):
            if not isinstance(item, dict):
                continue
            if share_id and str(item.get("share_id") or "") == share_id:
                return dict(item)
            if watch_id and str(item.get("watch_id") or "") == watch_id:
                return dict(item)
            if bvid and str(item.get("bvid") or "").lower() == bvid.lower():
                return dict(item)
            title = _clean(item.get("title"), 80)
            if title_text and title and len(title) >= 4 and title in title_text:
                return dict(item)
        return None

    def _merge_share(self, *sources: Any) -> dict[str, Any] | None:
        merged: dict[str, Any] = {}
        for source in sources:
            normalized = normalize_share(source)
            if not normalized:
                continue
            for key, value in normalized.items():
                if key == "topics":
                    merged["topics"] = _dedup_list([*(merged.get("topics") or []), *(value or [])])
                elif value and not merged.get(key):
                    merged[key] = value
        if not any(merged.get(key) for key in ("bvid", "up_mid", "up_name", "tname", "topic", "title")):
            return None
        return merged

    def _resolve_share(
        self,
        state: dict[str, Any],
        *,
        text: str,
        quoted_text: str,
        referenced_share: Any,
        now: float,
    ) -> dict[str, Any] | None:
        if isinstance(referenced_share, dict):
            enriched = self._watch_or_cache(
                str(referenced_share.get("bvid") or ""),
                str(referenced_share.get("watch_id") or ""),
            )
            return self._merge_share(referenced_share, enriched)
        haystack = f"{text}\n{quoted_text}"
        for bvid in _extract_bvids(haystack):
            recorded = self._find_recorded_share(state, bvid=bvid)
            enriched = self._watch_or_cache(bvid)
            merged = self._merge_share(recorded, {"bvid": bvid}, enriched)
            if merged:
                return merged
        for match in _URL_RE.finditer(haystack):
            url = match.group(0).rstrip("。，、,;；:：)）]】}>\"'")
            targets = extract_local_targets(url)
            for target in targets:
                if str(target.get("kind")) == "bvid":
                    bvid = "BV" + str(target.get("value") or "")[2:]
                    recorded = self._find_recorded_share(state, bvid=bvid)
                    enriched = self._watch_or_cache(bvid)
                    merged = self._merge_share(recorded, {"bvid": bvid}, enriched)
                    if merged:
                        return merged
        recorded = self._find_recorded_share(state, title_text=haystack)
        if recorded:
            return recorded
        # 没有可解析的引用时，才退到“最近一次发给主人的分享”。
        latest = self.latest_share(now=now)
        return dict(latest) if latest else None

    # ── 生效状态 ─────────────────────────────────────────────
    @staticmethod
    def _entry_active(entry: dict[str, Any], now: float) -> bool:
        if not isinstance(entry, dict):
            return False
        if entry.get("undone_at") is not None:
            return False
        expires_at = entry.get("expires_at")
        if expires_at is not None:
            try:
                if float(expires_at) <= now:
                    return False
            except (TypeError, ValueError, OverflowError):
                return False
        return True

    def _active_entries(self, state: dict[str, Any], now: float, kind: str | None = None) -> list[dict[str, Any]]:
        result = []
        for entry in state.get("feedback") or []:
            if kind is not None and entry.get("kind") != kind:
                continue
            if self._entry_active(entry, now):
                result.append(entry)
        return result

    @staticmethod
    def _norm(value: Any) -> str:
        return _SPACE_RE.sub(" ", str(value or "")).strip().casefold()

    @classmethod
    def _same_up(cls, target: dict[str, Any], video: dict[str, Any]) -> bool:
        target_mid = _clean(target.get("up_mid"), 40)
        video_mid = _clean(video.get("up_mid") or video.get("owner_mid"), 40)
        if target_mid and video_mid:
            return target_mid == video_mid
        target_name = cls._norm(target.get("up_name"))
        video_name = cls._norm(video.get("up_name") or video.get("owner_name"))
        return bool(target_name and video_name and target_name == video_name)

    @classmethod
    def _same_topic(cls, target: dict[str, Any], video: dict[str, Any]) -> bool:
        video_tname = cls._norm(video.get("tname") or video.get("partition"))
        topics = _dedup_list([
            target.get("topic"),
            target.get("tname"),
            *(target.get("topics") or []),
        ])
        haystack = " ".join(
            filter(None, [
                cls._norm(video.get("title")),
                cls._norm(video.get("up_name") or video.get("owner_name")),
                video_tname,
            ])
        )
        for item in topics:
            topic = cls._norm(item)
            if not topic:
                continue
            if video_tname and video_tname == topic:
                return True
            if len(topic) >= 2 and topic in haystack:
                return True
        return False

    @classmethod
    def _same_video(cls, target: dict[str, Any], video: dict[str, Any], watch_id: str) -> bool:
        target_bvid = _clean(target.get("bvid"), 40).lower()
        video_bvid = _clean(video.get("bvid"), 40).lower()
        if target_bvid and video_bvid and target_bvid == video_bvid:
            return True
        target_watch = _clean(target.get("watch_id"), 80)
        if target_watch and watch_id and target_watch == str(watch_id):
            return True
        return False

    def _entry_matches_video(self, entry: dict[str, Any], video: dict[str, Any], watch_id: str = "") -> bool:
        target = entry.get("target") if isinstance(entry.get("target"), dict) else {}
        scope = str(entry.get("scope") or "")
        if scope == "up":
            return self._same_up(target, video)
        if scope == "topic":
            return self._same_topic(target, video)
        if scope == "video":
            return self._same_video(target, video, watch_id)
        if scope == "similar":
            return self._same_up(target, video) or self._same_topic(target, video)
        return False

    def share_decision(self, video: Any = None, *, evaluation: Any = None, watch_id: str = "", now: Any = None) -> dict[str, Any]:
        """给主动分享判定用：暂停（veto）优先于正反馈（boost）。"""
        current = _now(now)
        candidate = dict(video) if isinstance(video, dict) else {}
        if isinstance(evaluation, dict):
            for key in ("title", "tname", "partition", "up_mid", "up_name", "owner_mid", "owner_name", "bvid"):
                if not candidate.get(key) and evaluation.get(key):
                    candidate[key] = evaluation.get(key)
        if not candidate:
            return {"veto": False, "boost": False, "reason": "", "feedback_ids": []}
        state = self._load()
        active = self._active_entries(state, current)
        for entry in active:
            if entry.get("kind") != KIND_SHARE_PAUSE:
                continue
            if self._entry_matches_video(entry, candidate, watch_id):
                logger.info(
                    f"[BiliBot] 主人的接收偏好生效：暂停分享 {entry.get('scope')}（反馈 {entry.get('id')}）"
                )
                return {
                    "veto": True,
                    "boost": False,
                    "reason": f"owner_pause_{entry.get('scope')}",
                    "feedback_ids": [str(entry.get("id"))],
                    "scope": str(entry.get("scope") or ""),
                }
        boosts = [
            str(entry.get("id"))
            for entry in active
            if entry.get("kind") == KIND_SHARE_BOOST and self._entry_matches_video(entry, candidate, watch_id)
        ]
        return {
            "veto": False,
            "boost": bool(boosts),
            "reason": "owner_boost" if boosts else "",
            "feedback_ids": boosts,
            "scope": "",
        }

    def rank_downweights(self, *, now: Any = None) -> list[dict[str, Any]]:
        """当前生效的临时选片降权项（只含主人要求、未过期的角色选片偏好）。"""
        current = _now(now)
        state = self._load()
        items: list[dict[str, Any]] = []
        for entry in self._active_entries(state, current, KIND_ROLE_DOWNWEIGHT):
            target = entry.get("target") if isinstance(entry.get("target"), dict) else {}
            topics = _dedup_list([target.get("topic"), target.get("tname"), *(target.get("topics") or [])])
            if not topics:
                continue
            items.append({
                "feedback_id": str(entry.get("id") or ""),
                "label": _clean(target.get("label") or topics[0], 60),
                "tname": _clean(target.get("tname"), 80),
                "topics": topics,
                "penalty": OWNER_DOWNWEIGHT_PENALTY,
                "expires_at": entry.get("expires_at"),
                "polarity": "fatigue",
            })
        return items

    # ── 解析反馈意图 ─────────────────────────────────────────
    @staticmethod
    def _parse_intent(text: str) -> dict[str, Any]:
        compact = _SPACE_RE.sub("", str(text or ""))
        if not compact:
            return {"intent": "", "scope": "", "reason": "empty"}
        if _PAUSE_RE.search(compact):
            scopes = []
            if _UP_RE.search(compact):
                scopes.append("up")
            if _TOPIC_RE.search(compact):
                scopes.append("topic")
            if _VIDEO_RE.search(compact) and not _TOPIC_RE.search(compact):
                scopes.append("video")
            if len(scopes) == 1:
                return {"intent": KIND_SHARE_PAUSE, "scope": scopes[0], "reason": ""}
            return {
                "intent": KIND_SHARE_PAUSE,
                "scope": "",
                "reason": "ambiguous_scope" if not scopes or len(scopes) > 1 else "",
            }
        if _ROLE_RE.search(compact):
            return {"intent": KIND_ROLE_DOWNWEIGHT, "scope": "topic", "reason": ""}
        if _BOOST_RE.search(compact):
            has_up = bool(_UP_RE.search(compact))
            has_topic = bool(_TOPIC_RE.search(compact))
            if has_up:
                return {"intent": KIND_SHARE_BOOST, "scope": "up", "reason": ""}
            if has_topic:
                return {"intent": KIND_SHARE_BOOST, "scope": "topic", "reason": ""}
            if _SIMILAR_RE.search(compact):
                return {"intent": KIND_SHARE_BOOST, "scope": "similar", "reason": ""}
            return {"intent": KIND_SHARE_BOOST, "scope": "", "reason": "ambiguous_scope"}
        if _LIKE_RE.search(compact):
            return {"intent": KIND_VIDEO_LIKE, "scope": "video", "reason": ""}
        return {"intent": "", "scope": "", "reason": "not_feedback"}

    # ── 对外主入口 ───────────────────────────────────────────
    def _expected_owner(self) -> str:
        try:
            return str(self._config.get("OWNER_MID", "") or "").strip()
        except Exception:
            return ""

    def _new_id(self, now: float, dedup: str, sequence: int) -> str:
        seed = f"{now:.3f}|{dedup}|{sequence}".encode("utf-8", "ignore")
        return "of" + hashlib.sha256(seed).hexdigest()[:12]

    def _confirmation(self, kind: str, scope: str, target: dict[str, Any], feedback_id: str, expires_at: float | None) -> str:
        label = _clean(target.get("label"), 60) or "这类内容"
        until = _date_text(expires_at) if expires_at is not None else ""
        undo = f"撤销方式：发送「/bili反馈 撤销 {feedback_id}」，或在管理面板调用 WebUI 接口 feedback/undo（id={feedback_id}）。"
        if kind == KIND_SHARE_PAUSE:
            if scope == "up":
                subject = f"UP「{label}」"
            elif scope == "topic":
                subject = f"题材「{label}」"
            else:
                subject = f"这条视频{label}"
            return (
                f"已暂停向主人分享{subject}，截止 {until}（反馈编号 {feedback_id}）。"
                f"这只影响给主人的分享，不影响她自己观看、评分或形成兴趣；到期自动恢复。{undo}"
            )
        if kind == KIND_SHARE_BOOST:
            if scope == "up":
                subject = f"UP「{label}」"
            elif scope == "topic":
                subject = f"「{label}」题材"
            else:
                subject = f"和{label}相似的内容"
            return (
                f"已记下：以后会多给主人分享{subject}，有效至 {until}（反馈编号 {feedback_id}）。"
                f"这只影响给主人分享的倾向，不改变她的评分和观看口味，也不会越过频率、额度和公开写出规则。{undo}"
            )
        if kind == KIND_ROLE_DOWNWEIGHT:
            return (
                f"已记下：她最近会少刷「{label}」这类内容，至 {until} 自动恢复（反馈编号 {feedback_id}）。"
                f"这只是临时的选片降权，她的长期口味、画像和评分都不会改变。{undo}"
            )
        return (
            f"已记下对这条视频{label}的一次正反馈（反馈编号 {feedback_id}）。"
            f"只记录这一条，不会推断主人以后长期喜欢类似内容。{undo}"
        )

    @staticmethod
    def _public_target(target: dict[str, Any]) -> dict[str, Any]:
        return {
            "label": _clean(target.get("label"), 60),
            "title": _clean(target.get("title"), 120),
            "bvid": _clean(target.get("bvid"), 40),
            "up_name": _clean(target.get("up_name"), 80),
            "tname": _clean(target.get("tname"), 80),
        }

    def _result_from_entry(self, entry: dict[str, Any], *, status: str, applied: bool, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        kind = str(entry.get("kind") or "")
        scope = str(entry.get("scope") or "")
        target = entry.get("target") if isinstance(entry.get("target"), dict) else {}
        result = {
            "status": status,
            "applied": applied,
            "changed": applied,
            "category": _CATEGORY.get(kind, ""),
            "preference": {
                KIND_SHARE_BOOST: "owner_receive",
                KIND_SHARE_PAUSE: "owner_receive",
                KIND_VIDEO_LIKE: "video_once",
                KIND_ROLE_DOWNWEIGHT: "role_selection",
            }.get(kind, ""),
            "kind": kind,
            "scope": scope,
            "feedback_id": str(entry.get("id") or ""),
            "expires_at": entry.get("expires_at"),
            "expires_text": _date_text(entry.get("expires_at")) if entry.get("expires_at") is not None else "",
            "confirmation": str(entry.get("confirmation") or ""),
            "undo_command": f"/bili反馈 撤销 {entry.get('id')}",
            "target": self._public_target(target),
        }
        if extra:
            result.update(extra)
        return result

    def handle_feedback(
        self,
        *,
        text: str,
        is_owner: bool = False,
        owner_uid: str = "",
        message_id: str = "",
        event_id: str = "",
        channel: str = "qq",
        quoted_text: str = "",
        referenced_share: Any = None,
        now: Any = None,
    ) -> dict[str, Any]:
        """处理一条声称来自主人的反馈。非主人直接忽略，不读不写任何记录。"""
        current = _now(now)
        expected_owner = self._expected_owner()
        actor = _clean(owner_uid, 80)
        if not is_owner or not expected_owner or actor != expected_owner:
            return {
                "status": "ignored",
                "applied": False,
                "changed": False,
                "reason": "not_owner",
                "kind": "",
                "scope": "",
                "feedback_id": "",
            }
        raw_text = str(text or "").strip()
        parsed = self._parse_intent(raw_text)
        intent = parsed.get("intent") or ""
        scope = parsed.get("scope") or ""
        if not intent:
            return {
                "status": "ignored",
                "applied": False,
                "changed": False,
                "reason": parsed.get("reason") or "not_feedback",
                "kind": "",
                "scope": "",
                "feedback_id": "",
            }

        state = self._load()
        compact = _SPACE_RE.sub("", raw_text)
        explicit_id = _clean(message_id or event_id, 120)
        dedup = f"{_clean(channel, 24) or 'qq'}:{explicit_id}" if explicit_id else ""
        if dedup and dedup in state["receipts"]:
            existing_id = state["receipts"][dedup]
            existing = next((item for item in state["feedback"] if str(item.get("id")) == existing_id), None)
            if existing is not None:
                return self._result_from_entry(
                    existing,
                    status="duplicate",
                    applied=False,
                    extra={"reason": "already_processed", "duplicate_of": existing_id},
                )
        if parsed.get("reason") == "ambiguous_scope":
            return self._clarify(
                "ambiguous_scope",
                "没太确定你指的是哪一类：是这位 UP、这个题材，还是这一条视频？说清范围之前我先不改任何设置。",
                intent=intent,
            )
        share = self._resolve_share(
            state,
            text=raw_text,
            quoted_text=str(quoted_text or ""),
            referenced_share=referenced_share,
            now=current,
        )
        if not share:
            return self._clarify(
                "missing_reference",
                "没找到你指的是哪条分享。引用那条分享，或告诉我具体的 UP / 题材，我再按你的意思记下来；现在还没有改动任何东西。",
                intent=intent,
            )

        target: dict[str, Any] = {}
        if intent == KIND_ROLE_DOWNWEIGHT:
            tname = _clean(share.get("tname"), 80)
            topic = _clean(share.get("topic"), 80)
            topics = _dedup_list([topic, tname, *(share.get("topics") or [])])
            if not topics and share.get("title"):
                fallback = _clean(share.get("title"), 60)
                topics = [fallback] if fallback else []
            if not topics:
                return self._clarify(
                    "missing_topic",
                    "不知道这条分享说的是哪类内容，能告诉我具体题材吗？现在还没有改动任何设置。",
                    intent=intent,
                )
            label = topic or tname or topics[0]
            target = {
                "label": label,
                "topic": topic or label,
                "tname": tname or label,
                "topics": topics,
                "title": _clean(share.get("title"), 160),
                "bvid": _clean(share.get("bvid"), 40),
                "watch_id": _clean(share.get("watch_id"), 80),
                "share_id": _clean(share.get("share_id"), 120),
                "up_mid": _clean(share.get("up_mid"), 40),
                "up_name": _clean(share.get("up_name"), 80),
            }
        elif scope == "up":
            up_mid = _clean(share.get("up_mid"), 40)
            up_name = _clean(share.get("up_name"), 80)
            if not (up_mid or up_name):
                return self._clarify(
                    "missing_up",
                    "不知道这条分享的 UP 是谁，能直接说 UP 的名字吗？现在还没有改动任何设置。",
                    intent=intent,
                )
            target = {
                "label": up_name or up_mid,
                "up_mid": up_mid,
                "up_name": up_name,
                "topic": _clean(share.get("topic"), 80),
                "tname": _clean(share.get("tname"), 80),
                "topics": _dedup_list([share.get("topic"), share.get("tname"), *(share.get("topics") or [])]),
                "title": _clean(share.get("title"), 160),
                "bvid": _clean(share.get("bvid"), 40),
                "watch_id": _clean(share.get("watch_id"), 80),
                "share_id": _clean(share.get("share_id"), 120),
            }
        elif scope in {"topic", "similar"}:
            tname = _clean(share.get("tname"), 80)
            topic = _clean(share.get("topic"), 80)
            topics = _dedup_list([topic, tname, *(share.get("topics") or [])])
            if not topics:
                return self._clarify(
                    "missing_topic",
                    "不知道这条分享属于什么题材，能直接说题材名吗？现在还没有改动任何设置。",
                    intent=intent,
                )
            label = topic or tname or topics[0]
            target = {
                "label": label,
                "topic": topic or label,
                "tname": tname or label,
                "topics": topics,
                "title": _clean(share.get("title"), 160),
                "bvid": _clean(share.get("bvid"), 40),
                "watch_id": _clean(share.get("watch_id"), 80),
                "share_id": _clean(share.get("share_id"), 120),
                "up_mid": _clean(share.get("up_mid"), 40),
                "up_name": _clean(share.get("up_name"), 80),
            }
        else:  # 单条视频（一次正反馈 / 暂停单条）
            bvid = _clean(share.get("bvid"), 40)
            watch_id = _clean(share.get("watch_id"), 80)
            share_id = _clean(share.get("share_id"), 120)
            if not (bvid or watch_id or share_id):
                return self._clarify(
                    "missing_video",
                    "没定位到你说的是哪一条视频，能引用那条分享或直接发 BV 号吗？现在还没有改动任何设置。",
                    intent=intent,
                )
            target = {
                "label": _share_label(share),
                "title": _clean(share.get("title"), 160),
                "bvid": bvid,
                "watch_id": watch_id,
                "share_id": share_id,
                "up_mid": _clean(share.get("up_mid"), 40),
                "up_name": _clean(share.get("up_name"), 80),
                "tname": _clean(share.get("tname"), 80),
            }

        config = self._config
        if intent == KIND_SHARE_PAUSE:
            days = _int_config(config, "OWNER_FEEDBACK_PAUSE_DAYS", DEFAULT_PAUSE_DAYS)
            expires_at: float | None = current + days * 86400
        elif intent == KIND_ROLE_DOWNWEIGHT:
            days = _int_config(config, "OWNER_FEEDBACK_ROLE_DAYS", DEFAULT_ROLE_DAYS)
            expires_at = current + days * 86400
        elif intent == KIND_SHARE_BOOST:
            days = _int_config(config, "OWNER_FEEDBACK_BOOST_DAYS", DEFAULT_BOOST_DAYS)
            expires_at = current + days * 86400
        else:
            expires_at = None

        if not dedup:
            seed = f"{_clean(channel, 24)}|{compact}|{_clean(target.get('bvid'), 40)}"
            dedup = "auto:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
        feedback_id = self._new_id(current, dedup, len(state["feedback"]) + 1)
        existing_ids = {str(item.get("id")) for item in state["feedback"]}
        bump = 1
        while feedback_id in existing_ids:
            bump += 1
            feedback_id = self._new_id(current, dedup, len(state["feedback"]) + bump)
        confirmation = self._confirmation(intent, scope, target, feedback_id, expires_at)
        entry = {
            "id": feedback_id,
            "kind": intent,
            "category": _CATEGORY.get(intent, ""),
            "scope": scope,
            "owner_uid": actor,
            "channel": _clean(channel, 24) or "qq",
            "message_id": dedup,
            "text": _clean(raw_text, 160),
            "target": target,
            "created_at": current,
            "expires_at": expires_at,
            "undone_at": None,
            "confirmation": confirmation,
        }
        state["feedback"].append(entry)
        if len(state["feedback"]) > 500:
            state["feedback"] = state["feedback"][-500:]
        state["receipts"][dedup] = feedback_id
        self._save(state)
        logger.info(
            f"[BiliBot] 🗣️ 已记录主人反馈：kind={intent} scope={scope} id={feedback_id}"
        )
        return self._result_from_entry(entry, status="applied", applied=True)

    @staticmethod
    def _clarify(reason: str, question: str, *, intent: str = "") -> dict[str, Any]:
        return {
            "status": "needs_clarification",
            "applied": False,
            "changed": False,
            "reason": reason,
            "kind": intent,
            "scope": "",
            "feedback_id": "",
            "question": question,
            "confirmation": question,
        }

    def undo(self, feedback_id: str, *, now: Any = None) -> dict[str, Any]:
        """撤销一条反馈：解除暂停/正反馈/临时降权，并释放该消息的幂等占位。"""
        target_id = _clean(feedback_id, 120)
        if not target_id:
            return {"status": "not_found", "changed": False, "feedback_id": ""}
        current = _now(now)
        state = self._load()
        entry = next((item for item in state["feedback"] if str(item.get("id")) == target_id), None)
        if entry is None:
            return {"status": "not_found", "changed": False, "feedback_id": target_id}
        if entry.get("undone_at") is not None:
            return {
                "status": "already_undone",
                "changed": False,
                "feedback_id": target_id,
                "kind": str(entry.get("kind") or ""),
                "scope": str(entry.get("scope") or ""),
            }
        entry["undone_at"] = current
        state["receipts"] = {
            key: value for key, value in state["receipts"].items() if str(value) != target_id
        }
        self._save(state)
        logger.info(
            f"[BiliBot] ↩️ 已撤销主人反馈：id={target_id} kind={entry.get('kind', '')}"
        )
        return {
            "status": "undone",
            "changed": True,
            "feedback_id": target_id,
            "kind": str(entry.get("kind") or ""),
            "scope": str(entry.get("scope") or ""),
            "message": f"已撤销反馈 {target_id}，相关分享或选片行为已恢复。",
        }

    def list_feedback(self, *, now: Any = None) -> dict[str, Any]:
        """返回可安全给 WebUI/命令看的 DTO：不含主人 uid，也不含反馈原文。"""
        current = _now(now)
        state = self._load()
        items = []
        active_count = 0
        for entry in state["feedback"]:
            kind = str(entry.get("kind") or "")
            status = "active"
            if entry.get("undone_at") is not None:
                status = "undone"
            else:
                try:
                    if entry.get("expires_at") is not None and float(entry["expires_at"]) <= current:
                        status = "expired"
                except (TypeError, ValueError, OverflowError):
                    status = "expired"
            if status == "active":
                active_count += 1
            target = entry.get("target") if isinstance(entry.get("target"), dict) else {}
            items.append({
                "id": str(entry.get("id") or ""),
                "kind": kind,
                "category": _CATEGORY.get(kind, ""),
                "kind_label": _KIND_LABEL.get(kind, kind),
                "scope": str(entry.get("scope") or ""),
                "label": _clean(target.get("label"), 60),
                "status": status,
                "active": status == "active",
                "can_undo": status == "active",
                "created_at": entry.get("created_at"),
                "expires_at": entry.get("expires_at"),
                "undone_at": entry.get("undone_at"),
                "created_text": _date_text(entry.get("created_at")),
                "expires_text": _date_text(entry.get("expires_at")) if entry.get("expires_at") is not None else "",
                "target": self._public_target(target),
                "confirmation": str(entry.get("confirmation") or ""),
                "undo_command": f"/bili反馈 撤销 {entry.get('id')}",
            })
        return {"feedback": items, "active_count": active_count, "total": len(items)}


# ── 选片排序钩子（taste_rank 读取） ───────────────────────────────

def owner_rank_downweights(plugin: Any, *, now: Any = None) -> list[dict[str, Any]]:
    try:
        return OwnerFeedbackService(plugin).rank_downweights(now=now)
    except Exception:
        return []


def owner_downweight_matches(video: Any, item: Any) -> bool:
    if not isinstance(video, dict) or not isinstance(item, dict):
        return False
    video_tname = OwnerFeedbackService._norm(video.get("tname") or video.get("partition"))
    topics = _dedup_list([item.get("tname"), *(item.get("topics") or []), item.get("topic")])
    haystack = " ".join(
        filter(None, [
            OwnerFeedbackService._norm(video.get("title")),
            OwnerFeedbackService._norm(video.get("up_name") or video.get("owner_name")),
            video_tname,
        ])
    )
    for value in topics:
        topic = OwnerFeedbackService._norm(value)
        if not topic:
            continue
        if video_tname and video_tname == topic:
            return True
        if len(topic) >= 2 and topic in haystack:
            return True
    return False


# ── 真实入口：QQ/AstrBot 事件 ─────────────────────────────────────

def _sender_id(event: Any) -> str:
    getter = getattr(event, "get_sender_id", None)
    try:
        value = getter() if callable(getter) else ""
    except Exception:
        value = ""
    if not value:
        value = getattr(event, "sender_id", "") or getattr(getattr(event, "message_obj", None), "sender", "")
    return str(value or "").strip()


def _message_id(event: Any) -> str:
    for attr in ("message_id", "event_id"):
        value = getattr(event, attr, None)
        if value:
            return str(value).strip()
    obj = getattr(event, "message_obj", None)
    for attr in ("message_id", "msg_id", "id"):
        value = getattr(obj, attr, None)
        if value:
            return str(value).strip()
    raw = getattr(obj, "raw_message", None)
    if isinstance(raw, dict):
        for key in ("message_id", "msg_id"):
            if raw.get(key):
                return str(raw[key]).strip()
    return ""


def _config_list(config: Any, key: str) -> list[str]:
    try:
        raw = config.get(key, []) if config is not None else []
    except Exception:
        raw = []
    if isinstance(raw, str):
        raw = [piece.strip() for piece in raw.replace("，", ",").split(",")]
    if not isinstance(raw, (list, tuple, set)):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def owner_identity_from_qq_event(plugin: Any, event: Any) -> tuple[bool, str]:
    """只认主人本人：管理员会话 + 与 OWNER_MID 绑定的 QQ / OWNER_QQ_UMO 指向的私聊账号。"""
    config = getattr(plugin, "config", None) or {}
    try:
        owner_mid = str(config.get("OWNER_MID", "") or "").strip()
    except Exception:
        owner_mid = ""
    if not owner_mid:
        return False, ""
    sender = _sender_id(event)
    if not sender:
        return False, ""
    admin = False
    try:
        admin = bool(event.is_admin())
    except Exception:
        admin = False
    if not admin and sender in _config_list(config, "ADMIN_QQ_IDS"):
        admin = True
    if not admin:
        return False, ""
    owner_umo = ""
    try:
        owner_umo = str(config.get("OWNER_QQ_UMO", "") or "").strip()
    except Exception:
        owner_umo = ""
    owner_qq = ""
    if owner_umo and "group" not in owner_umo.lower():
        pieces = owner_umo.split(":")
        if len(pieces) >= 2:
            owner_qq = pieces[-1].strip()
    matches_umo = bool(owner_qq and sender == owner_qq)
    bound = False
    loader = getattr(plugin, "_load_json", None)
    if callable(loader):
        try:
            bindings = loader(BINDING_FILE, {})
            if isinstance(bindings, dict):
                bound = str(bindings.get(sender, "") or "").strip() == owner_mid
        except Exception:
            bound = False
    if matches_umo or bound:
        return True, owner_mid
    return False, ""


def feedback_note_for_outcome(outcome: dict[str, Any]) -> str:
    """把结果转成给模型的本轮临时提示（不落历史、不暴露内部字段）。"""
    status = str(outcome.get("status") or "")
    if status == "applied":
        confirmation = str(outcome.get("confirmation") or "")
        return (
            "【系统提示】主人的这条反馈已经生效，程序已写入记录。请用自然的一两句话向主人确认，"
            "必须原样包含下面的截止时间（如有）与撤销方式，不要编造其他效果，也不要提系统或内部字段：\n"
            f"{confirmation}"
        )
    if status == "duplicate":
        return (
            "【系统提示】这条反馈消息已经处理过，本次没有重复生效，也不要重新设置或改动任何偏好。"
            "可以简短告诉主人这条已经记过了。"
        )
    if status == "needs_clarification":
        question = str(outcome.get("question") or "")
        return (
            "【系统提示】主人刚才的话像是对分享或选片的反馈，但指代还不明确，程序没有改动任何设置。"
            "请先向主人问清，不要声称已经记录或已经生效。参考问法："
            f"{question}"
        )
    return ""


def observe_owner_feedback_event(plugin: Any, event: Any, *, now: Any = None) -> str:
    """QQ/AstrBot 消息入口：只处理主人本人消息，返回要注入本轮回复的临时提示。"""
    try:
        is_owner, owner_uid = owner_identity_from_qq_event(plugin, event)
    except Exception:
        return ""
    if not is_owner:
        return ""
    text = str(getattr(event, "message_str", "") or "").strip()
    if not text:
        return ""
    quoted = ""
    collector = getattr(plugin, "_collect_quoted_text", None)
    if callable(collector):
        try:
            quoted = str(collector(event) or "")
        except Exception:
            quoted = ""
    service = OwnerFeedbackService(plugin)
    outcome = service.handle_feedback(
        text=text,
        is_owner=True,
        owner_uid=owner_uid,
        message_id=_message_id(event),
        channel="qq",
        quoted_text=quoted,
        now=now,
    )
    return feedback_note_for_outcome(outcome)


def remember_owner_share(plugin: Any, share: Any, *, now: Any = None) -> dict[str, Any] | None:
    try:
        return OwnerFeedbackService(plugin).record_share(share, now=now)
    except Exception as exc:
        logger.debug(f"[BiliBot] 记录主人分享上下文失败（不影响分享）：{type(exc).__name__}")
        return None


__all__ = [
    "OwnerFeedbackService",
    "OWNER_DOWNWEIGHT_PENALTY",
    "normalize_share",
    "owner_rank_downweights",
    "owner_downweight_matches",
    "owner_identity_from_qq_event",
    "observe_owner_feedback_event",
    "feedback_note_for_outcome",
    "remember_owner_share",
]
