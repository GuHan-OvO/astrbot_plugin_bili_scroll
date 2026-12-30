"""观看证据：只有拿到有效的字幕/画面内容摘要，才算「看过内容」。

旧逻辑用「没有显式 ``content_analyzed=False`` 就算看过」兜底：发解析卡时写的
预览记忆（带 bvid、没有内容）、只按标题/简介生成的摘要、旧的无标签遗留摘要
都会被当成可信内容，进而被标已看、送去评分。这里把判定收口到唯一入口
``has_watchable_evidence``，只认正向内容证据。

同时提供只读审计 ``audit_polluted_watch_records``：列出可能受污染的旧记录，
不删除、不迁移、不改写任何文件。
"""

from __future__ import annotations

POSITIVE_ANALYSIS_BASES = frozenset({"subtitles", "video_media"})

NON_EVIDENCE_KINDS = frozenset({
    "preview", "metadata", "metadata_only", "seen_only", "trace", "link_preview",
})

_TEXT_FIELDS = (
    "analysis", "content_summary", "summary", "video_summary", "description", "text",
)

_TRACE_ONLY_MARKERS = (
    "曾经看过该视频，细节已经淡忘",
    "仅读取观看痕迹，没有重新分析",
    "细节已经淡忘，仅保留摘要",
)


def record_kind(record) -> str:
    if not isinstance(record, dict):
        return ""
    return str(record.get("record_kind") or "").strip().lower()


def record_content_text(record) -> str:
    """取记录里代表内容摘要的文本（不是标题/简介本身）。"""
    if not isinstance(record, dict):
        return ""
    for field in _TEXT_FIELDS:
        value = str(record.get(field) or "").strip()
        if value:
            return value
    return ""


def is_preview_record(record) -> bool:
    """预览/解析卡记录：看了卡片不等于看过内容。"""
    if not isinstance(record, dict):
        return False
    if record_kind(record) == "preview":
        return True
    if record.get("content_analyzed") is False:
        return True
    if record.get("source") == "group_share" and not record.get("content_analyzed"):
        return True
    return False


def evidence_basis(record) -> str:
    if not isinstance(record, dict):
        return ""
    return str(record.get("analysis_basis") or "").strip().lower()


def has_watchable_evidence(record) -> bool:
    """只有字幕/画面产生的有效摘要才算正向观看证据。

    - 预览卡、metadata-only、seen_only/痕迹记录一律不算；
    - 无标签 legacy（缺 ``analysis_basis``）不再默认放行；
    - 文本摘要为空、或只是「细节淡忘」占位串的也不算。
    """
    if not isinstance(record, dict):
        return False
    kind = record_kind(record)
    if kind in NON_EVIDENCE_KINDS:
        return False
    if record.get("content_analyzed") is False:
        return False
    if evidence_basis(record) not in POSITIVE_ANALYSIS_BASES:
        return False
    text = record_content_text(record)
    if not text:
        return False
    if text in _TRACE_ONLY_MARKERS or any(text.startswith(marker) for marker in _TRACE_ONLY_MARKERS):
        return False
    return True


def is_partial_analysis(text) -> bool:
    """是否只分析了部分片段（视频侧会加固定前缀）。"""
    return "【仅分析部分" in str(text or "")[:40]


def audit_polluted_watch_records(plugin) -> dict:
    """只读审计：列出可能被当作「看过」但没有正向内容证据的旧记录。

    返回 ``{"read_only": True, "records": [...], "by_source": {...}, "total": n}``。
    不删除、不修改任何记录；调用方拿到清单后由用户决定是否备份并迁移。
    """
    from .config import (
        EXTERNAL_MEMORY_FILE, SEEN_VIDEOS_FILE, VIDEO_MEMORY_FILE, WATCH_LOG_FILE,
    )

    def load(path, default):
        loader = getattr(plugin, "_load_json", None)
        if not callable(loader):
            return default
        try:
            value = loader(path, default)
        except Exception:
            return default
        return value if isinstance(value, type(default)) else default

    records: list[dict] = []

    def add(source, *, bvid="", time_text="", reason="", watch_id="", status="", detail=""):
        records.append({
            "source": source,
            "bvid": str(bvid or ""),
            "time": str(time_text or ""),
            "watch_id": str(watch_id or ""),
            "reason": str(reason or ""),
            "status": str(status or ""),
            "detail": str(detail or "")[:160],
        })

    def missing_reason(item, default="无正向内容证据"):
        if is_preview_record(item):
            return "preview_record"
        basis = evidence_basis(item) or "untagged"
        return f"{default}(analysis_basis={basis})"

    watch_log = load(WATCH_LOG_FILE, [])
    for item in watch_log if isinstance(watch_log, list) else []:
        if not isinstance(item, dict) or not item.get("bvid"):
            continue
        if has_watchable_evidence(item):
            continue
        # 评价失败且没有内容的不算「被当成看过」；但仍列出原因供排查。
        add(
            "watch_log", bvid=item.get("bvid"), time_text=item.get("time"),
            watch_id=item.get("watch_id"), status=str(item.get("evaluation_status") or ""),
            reason=missing_reason(item), detail=item.get("title") or item.get("comment") or "",
        )

    video_memory = load(VIDEO_MEMORY_FILE, {})
    for bvid, item in (video_memory.items() if isinstance(video_memory, dict) else []):
        if not isinstance(item, dict):
            continue
        if has_watchable_evidence(item):
            continue
        if not (item.get("analysis") or item.get("summary") or item.get("analysis_basis") or is_preview_record(item)):
            continue
        add(
            "video_memory", bvid=item.get("bvid") or bvid, time_text=item.get("time"),
            watch_id=item.get("watch_id"), status=str(item.get("source") or ""),
            reason=missing_reason(item), detail=item.get("title") or "",
        )

    external_memory = load(EXTERNAL_MEMORY_FILE, {})
    for bvid, item in (external_memory.items() if isinstance(external_memory, dict) else []):
        if not isinstance(item, dict):
            continue
        if has_watchable_evidence(item):
            continue
        if not (item.get("description") or item.get("analysis") or item.get("summary")):
            continue
        add(
            "external_memory", bvid=item.get("bvid") or bvid, time_text=item.get("watched_at"),
            reason=missing_reason(item), detail=item.get("title") or "",
        )

    semantic = getattr(plugin, "_memory", None)
    for item in semantic if isinstance(semantic, list) else []:
        if not isinstance(item, dict):
            continue
        mtype = str(item.get("memory_type") or "").strip().lower()
        is_video = mtype == "video" or is_preview_record(item)
        if not is_video:
            continue
        if has_watchable_evidence(item):
            continue
        add(
            "semantic_memory", bvid=item.get("bvid"), time_text=item.get("time"),
            status=str(item.get("source") or ""), reason=missing_reason(item),
            detail=item.get("video_title") or item.get("text") or "",
        )

    # 永久去重账本只有 bvid/时间/来源，没有内容证据；列入清单供人工核对。
    seen_backup = load(SEEN_VIDEOS_FILE, {})
    for bvid, item in (seen_backup.items() if isinstance(seen_backup, dict) else []):
        detail = item if isinstance(item, dict) else {}
        add(
            "seen_videos", bvid=detail.get("bvid") or bvid,
            time_text=detail.get("last_related_at") or detail.get("first_seen_at"),
            status=str(detail.get("source") or ""),
            reason="去重账本仅有观看痕迹，无内容证据（需人工核对来源）",
            detail=detail.get("title") or "",
        )

    by_source: dict[str, int] = {}
    for row in records:
        by_source[row["source"]] = by_source.get(row["source"], 0) + 1
    return {
        "read_only": True,
        "total": len(records),
        "by_source": by_source,
        "records": records,
    }
