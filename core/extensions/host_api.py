"""Capability-limited façade exposed to one discovered extension."""
from __future__ import annotations

import hashlib
import inspect
import json
import math
from pathlib import Path
from typing import Any, Awaitable, Callable

from .contracts import EXTENSION_API_VERSION, HOST_VERSION
from .permissions import ExtensionGrant

ActionExecutor = Callable[..., Awaitable[Any]]


def _config_value(plugin: Any, key: str, default: Any = None) -> Any:
    config = getattr(plugin, "config", None)
    try:
        return config.get(key, default)
    except Exception:
        data = getattr(config, "data", {})
        return data.get(key, default) if isinstance(data, dict) else default


def _public_memory(item: dict[str, Any]) -> dict[str, Any]:
    allowed = {"rpid", "text", "time", "memory_type", "level", "importance", "source", "bvid", "video_title", "score"}
    return {key: item.get(key) for key in allowed if item.get(key) not in (None, "")}


def _read_json(path: str | Path, default: Any) -> Any:
    target = Path(path)
    try:
        value = json.loads(target.read_text(encoding="utf-8-sig"))
        return value
    except Exception:
        return default


def _signal_text(value: Any, limit: int) -> str:
    """只接受标量文本；dict/list 等结构不拼成 repr 混进对外字段。"""
    if value is None or isinstance(value, (bool, dict, list, tuple, set)):
        return ""
    return str(value).strip()[:limit]


def _signal_first_text(item: dict[str, Any], keys: tuple[str, ...], limit: int) -> str:
    for key in keys:
        text = _signal_text(item.get(key), limit)
        if text:
            return text
    return ""


def _signal_number(value: Any) -> float:
    """非法、NaN/Infinity、布尔值一律按 0.0，避免一条坏记录打断整个列表。"""
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _signal_tokens(value: Any, *, max_items: int, max_length: int) -> list[str]:
    if isinstance(value, str):
        text = value.strip()[:max_length]
        return [text] if text else []
    if not isinstance(value, (list, tuple)):
        return []
    tokens: list[str] = []
    for entry in value:
        if len(tokens) >= max_items:
            break
        if not isinstance(entry, str):
            continue
        text = entry.strip()[:max_length]
        if text:
            tokens.append(text)
    return tokens


def _signal_summary(item: dict[str, Any]) -> str:
    """在摘要类文本里取最长的一条（video_memory 的 analysis 通常长于 summary）。"""
    longest = ""
    for key in ("summary", "analysis", "review", "reason"):
        text = _signal_text(item.get(key), 600)
        if len(text) > len(longest):
            longest = text
    return longest


def _signal_source_ref(item: dict[str, Any], source: str, ref_key: str, title: str, captured_at: str) -> str:
    """生成稳定且非空的 source_ref，旧日志缺编号时按内容生成确定摘要。"""
    ref = _signal_first_text(item, (ref_key, "bvid", "id"), 200)
    if not ref and source == "bangumi":
        season = _signal_text(item.get("season_id"), 80)
        episode = _signal_text(item.get("ep_index"), 40)
        if season and episode:
            ref = f"{season}:{episode}"
        elif season:
            ref = f"season:{season}"
    if ref:
        return ref
    basis = "\x1f".join(
        (
            source,
            captured_at,
            title,
            _signal_text(item.get("text"), 400),
            _signal_text(item.get("image_prompt"), 200),
            _signal_text(item.get("summary"), 400),
        )
    )
    return f"{source}-{hashlib.sha1(basis.encode('utf-8')).hexdigest()[:16]}"


def _signal_value_empty(value: Any) -> bool:
    return value in (None, "", [], 0.0)


class BiliBotExtensionHostAPI:
    def __init__(self, grant: ExtensionGrant, plugin: Any, action_executor: ActionExecutor):
        self._grant = grant
        self._plugin = plugin
        self._action_executor = action_executor
        self._active = True

    def revoke(self) -> None:
        self._active = False

    def _require(self, permission: str) -> None:
        if not self._active:
            raise PermissionError("extension host binding has been revoked")
        self._grant.require(permission)

    @property
    def extension_id(self) -> str:
        return self._grant.extension_id

    def get_account_snapshot(self) -> dict[str, Any]:
        self._require("account.identity.read")
        return {
            "logged_in": bool(_config_value(self._plugin, "SESSDATA", "")),
            "uid": str(_config_value(self._plugin, "DEDE_USER_ID", "") or ""),
            "name": str(getattr(self._plugin, "_bilibili_username", "") or ""),
            "running": bool(getattr(self._plugin, "_running", False)),
        }

    def describe(self) -> dict[str, Any]:
        if not self._active:
            return {"bound": False, "status": "offline", "granted_permissions": []}
        account = self.get_account_snapshot() if "account.identity.read" in self._grant.permissions else {"logged_in": False, "uid": "", "name": ""}
        return {
            "bound": True, "status": "online", "host_version": HOST_VERSION, "extension_api": EXTENSION_API_VERSION,
            "services": {"bilibili.account": [1], "memory.creator": [1], "activity": [1], "creator.signals": [1], "creator.analytics": [1], "creator.opportunities": [1]},
            "requested_permissions": sorted(self._grant.requested), "granted_permissions": sorted(self._grant.permissions), "account": account,
        }

    async def read_creator_memory(self, query: str = "", *, limit: int = 10) -> list[dict[str, Any]]:
        self._require("memory.creator.read")
        memory_api = getattr(self._plugin, "memory_api", None)
        if memory_api is None:
            return []
        limit = max(1, min(int(limit or 10), 50))
        rows = []
        # Public media is shared; unpublished drafts belong only to their extension.
        for filters in (
            {"memory_types": {"video", "dynamic", "bangumi"}, "reader_scope": "bili_comment"},
            {"memory_types": {"creator"}, "reader_scope": "admin", "source": f"bilibot_extension:{self.extension_id}"},
        ):
            if str(query or "").strip():
                batch = memory_api.search(str(query), **filters, limit=limit, score_threshold=0.2)
            else:
                batch = memory_api.get_recent_memories(**filters, hours=24 * 30, limit=limit)
            batch = await batch if inspect.isawaitable(batch) else batch
            rows.extend(item for item in (batch or []) if isinstance(item, dict))
        rows.sort(key=lambda item: item.get("score", 0) if str(query or "").strip() else str(item.get("time", "")), reverse=True)
        seen = set()
        result = []
        for item in rows:
            identity = item.get("rpid") or (item.get("source"), item.get("text"))
            if identity in seen:
                continue
            seen.add(identity)
            result.append(_public_memory(item))
        return result[:limit]

    async def write_creator_memory(self, entry: dict[str, Any]) -> dict[str, Any]:
        self._require("memory.creator.write")
        memory_api = getattr(self._plugin, "memory_api", None)
        if memory_api is None:
            raise RuntimeError("BiliBot memory service is unavailable")
        text = str(entry.get("text", "")).strip()[:2000]
        if not text:
            raise ValueError("creator memory text is required")
        extra = {"scope": "self", "creator_extension_id": self.extension_id, "creator_entity_id": str(entry.get("entity_id", ""))[:120], "creator_kind": str(entry.get("kind", ""))[:80], "creator_tags": [str(v)[:40] for v in list(entry.get("tags") or [])[:20]]}
        result = memory_api.record(text, user_id="self", username="Creator", source=f"bilibot_extension:{self.extension_id}", memory_type="creator", level="recent", importance=6, extra=extra)
        rpid = await result if inspect.isawaitable(result) else result
        return {"rpid": str(rpid), "stored": True}

    def record_creator_activity(self, event: dict[str, Any]) -> dict[str, Any]:
        self._require("activity.write")
        from ..config import DATA_DIR
        target = Path(DATA_DIR) / "creator_extension_activity.json"
        rows = _read_json(target, [])
        if not isinstance(rows, list): rows = []
        safe = {
            "extension_id": self.extension_id,
            "kind": str(event.get("kind", "event"))[:80],
            "entity_id": str(event.get("entity_id", ""))[:120],
            "title": str(event.get("title", ""))[:240],
            "actor": {"role": str((event.get("actor") or {}).get("role", ""))[:40], "source": str((event.get("actor") or {}).get("source", ""))[:80]},
        }
        from datetime import datetime, timezone
        safe["created_at"] = datetime.now(timezone.utc).isoformat()
        rows.append(safe); rows = rows[-1000:]
        temporary = target.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(target)
        return {"recorded": True}

    def list_creator_signals(self, *, limit: int = 20) -> list[dict[str, Any]]:
        self._require("memory.creator.read")
        from ..config import BANGUMI_WATCH_LOG_FILE, DYNAMIC_LOG_FILE, VIDEO_MEMORY_FILE, WATCH_LOG_FILE
        rows: list[dict[str, Any]] = []
        # video_memory holds the long `analysis` text; watch_log holds the score and
        # the interactions.  Both describe the same bvid, so they are merged below
        # rather than surfaced as two signals for one video.
        sources = ((WATCH_LOG_FILE, "watch", "bvid"), (VIDEO_MEMORY_FILE, "watch", "bvid"), (BANGUMI_WATCH_LOG_FILE, "bangumi", "episode_id"), (DYNAMIC_LOG_FILE, "dynamic", "dynamic_id"))
        for path, source, ref_key in sources:
            data = _read_json(path, [])
            if isinstance(data, dict):
                if path != VIDEO_MEMORY_FILE:
                    # 仅 video_memory 以 bvid 为键存对象；其余日志按列表读取，字典视为格式异常。
                    continue
                data = [
                    {**item, "bvid": item.get("bvid") or key}
                    for key, item in data.items()
                    if isinstance(item, dict)
                ]
            for item in data if isinstance(data, list) else []:
                if not isinstance(item, dict):
                    continue
                if path == VIDEO_MEMORY_FILE and (
                    item.get("content_analyzed") is False
                    or (item.get("source") == "group_share" and not item.get("content_analyzed"))
                    or str(item.get("record_kind") or "") in {"preview", "metadata_only", "legacy_untagged"}
                ):
                    continue
                title = _signal_first_text(item, ("title", "video_title", "season_title", "summary", "text"), 240)
                if not title:
                    continue
                captured_at = _signal_first_text(item, ("time", "created_at"), 80)
                score = _signal_number(item.get("score"))
                rows.append({
                    "title": title,
                    "summary": _signal_summary(item),
                    "source": f"bilibot-{source}",
                    "source_ref": _signal_source_ref(item, source, ref_key, title, captured_at),
                    "tags": _signal_tokens(item.get("tags"), max_items=12, max_length=40),
                    "captured_at": captured_at,
                    "heat_score": score,
                    # A browsing pass already scored the video and wrote down what it
                    # thought; passing only the summary made extensions re-watch to
                    # recover judgement this side had produced and thrown away.
                    "score": score,
                    "mood": _signal_text(item.get("mood"), 40),
                    "review": _signal_text(item.get("review"), 320),
                    "up_name": _signal_first_text(item, ("up_name", "owner_name"), 120),
                    "up_mid": _signal_first_text(item, ("up_mid", "owner_mid"), 80),
                    "tname": _signal_text(item.get("tname"), 80),
                    "pic": _signal_text(item.get("pic"), 400),
                    # The score drives real interactions (点赞 6 / 评论 7 / 投币 8 /
                    # 收藏 8 / 关注 9). Spending a coin or a favourite slot is a scarce
                    # commitment, so this says more about interest than the score.
                    "actions": _signal_tokens(item.get("actions"), max_items=12, max_length=40),
                })
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        loose: list[dict[str, Any]] = []
        for row in rows:
            ref = row.get("source_ref") or ""
            if not ref:
                loose.append(row)
                continue
            # watch_log 与 video_memory 同属 bilibot-watch，按 source_ref 合并成一条；
            # 番剧、动态各自命名空间，避免同号误并。
            merge_key = (row.get("source") or "", ref)
            current = merged.get(merge_key)
            if current is None:
                merged[merge_key] = row
                continue
            # Keep whichever field is actually populated: neither source has all of
            # them, and an empty string must never overwrite real content.
            for key, value in row.items():
                if _signal_value_empty(value) or key in {"source_ref", "source"}:
                    continue
                if _signal_value_empty(current.get(key)):
                    current[key] = value
                elif key == "summary" and len(str(value)) > len(str(current[key])):
                    current[key] = value
        combined = list(merged.values()) + loose
        combined.sort(key=lambda item: item.get("captured_at", ""), reverse=True)
        try:
            cap = int(limit if limit is not None else 20)
        except (TypeError, ValueError):
            cap = 20
        if cap <= 0:
            cap = 20
        return combined[:max(1, min(cap, 100))]

    def list_creator_opportunities(self, *, limit: int = 20) -> list[dict[str, Any]]:
        self._require("opportunities.read")
        signals = self.list_creator_signals(limit=100)
        counts: dict[str, int] = {}
        for signal in signals:
            for tag in signal.get("tags", []): counts[tag] = counts.get(tag, 0) + 1
        return [{"title": f"近期内容标签：{tag}", "kind": "tag", "source": "bilibot-observation", "source_ref": f"tag:{tag}", "summary": f"近期香港内容中出现 {count} 次，可作为投稿标签候选；仍需人工判断相关性。", "tags": [tag], "eligibility": "review_required", "confidence": min(0.95, 0.35 + count * 0.1)} for tag, count in sorted(counts.items(), key=lambda item: item[1], reverse=True)[:max(1, min(int(limit or 20), 50))]]

    async def get_video_metrics(self, *, bvid: str = "", aid: str = "") -> dict[str, Any]:
        self._require("analytics.video.read")
        bvid, aid = str(bvid).strip(), str(aid).strip()
        if not bvid and not aid:
            raise ValueError("bvid or aid is required")
        getter = getattr(self._plugin, "_http_get", None)
        if not callable(getter):
            raise RuntimeError("BiliBot public API client is unavailable")
        endpoint = "https://api.bilibili.com/x/web-interface/view"
        params = {"bvid": bvid} if bvid else {"aid": aid}
        result = getter(endpoint, params=params)
        result = await result if inspect.isawaitable(result) else result
        payload = result[0] if isinstance(result, tuple) else result
        if not isinstance(payload, dict) or payload.get("code") != 0:
            raise RuntimeError(str((payload or {}).get("message", "video metrics unavailable")))
        data = payload.get("data") or {}; stat = data.get("stat") or {}
        return {"bvid": str(data.get("bvid", bvid)), "aid": str(data.get("aid", aid)), "title": str(data.get("title", ""))[:240], "views": int(stat.get("view", 0) or 0), "likes": int(stat.get("like", 0) or 0), "coins": int(stat.get("coin", 0) or 0), "favorites": int(stat.get("favorite", 0) or 0), "shares": int(stat.get("share", 0) or 0), "comments": int(stat.get("reply", 0) or 0), "danmaku": int(stat.get("danmaku", 0) or 0)}

    async def execute_action(self, *, extension_id: str, permission: str, action: str, payload: dict[str, Any], actor: dict[str, Any]) -> Any:
        if extension_id != self._grant.extension_id:
            raise PermissionError("extension identity mismatch")
        self._require(permission)
        result = self._action_executor(extension_id=extension_id, permission=permission, action=action, payload=dict(payload or {}), actor=dict(actor or {}))
        return await result if inspect.isawaitable(result) else result
