"""A1/A5 遗留数据离线迁移工具（只读审计/规划 + 可逆回填 watch_id）。

只通过文件路径读取插件数据目录里的 JSON，不导入 ``core.config``、不依赖
AstrBot 运行时；文件布局与 ``core/config.py``、``core/watch_log.py`` 的相对名
一致（见下方 ``*_REL`` 常量，测试里有一致性校验）。

安全边界：

- 默认 ``plan(data_dir)`` / ``python -m core.legacy_migration --data-dir DIR``
  是纯只读：不创建目录、不写任何数据文件；``--output`` 只写用户显式指定的
  报告文件。
- 只有显式 ``--apply --apply-watch-ids`` 且提供 ``--backup-root`` 或
  ``--backup-dir`` 才会写数据：先把所有 watch_log 主档/月档备份到
  ``<backup-root>/bili-legacy-migration-<yyyyMMdd_HHmmss>/``，逐个校验 SHA-256
  后才原子替换；只给「可确定性」的旧记录补 ``watch_id``（值来自
  ``core.identity`` 的 ``legacy:<hash>`` 建议编号），已有编号与 ambiguous /
  编号冲突的记录一律不写。
- 污染记录（A1）默认只列只读清单，不删除、不移动、不标注；``seen_videos`` 仅列人工核对。
  只有显式 ``--apply --apply-quarantine-labels`` 才会给证据最明确的
  ``preview_record`` / ``empty_content`` 记录加隔离标记字段（保留原内容，不删不移）；
  无标签旧摘要、``seen_videos`` 永不因此改写。
- 回填可用 ``--rollback <备份目录> [--apply]`` 从备份还原（默认只校验并报告）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from . import evidence as _evidence
from . import identity as _identity

TOOL_NAME = "bili-legacy-migration"
SCHEMA_VERSION = 1

# 与 core/config.py 的 DATA_DIR 相对路径一致；不直接 import config（会拉起 astrbot）。
WATCH_LOG_REL = "watch_log.json"
WATCH_LOG_ARCHIVE_REL = "watch_log_archive"
VIDEO_MEMORY_REL = "video_memory.json"
EXTERNAL_MEMORY_REL = "external_memory.json"
SEEN_VIDEOS_REL = "seen_videos.json"
SEMANTIC_MEMORY_REL = "memory.json"

BACKUP_PREFIX = "bili-legacy-migration-"
MANIFEST_NAME = "manifest.json"
APPLY_REPORT_NAME = "apply-report.json"

EXIT_OK = 0
EXIT_INVALID = 2
EXIT_APPLY_FAILED = 3

POLLUTION_POLICY = (
    "默认只提供只读清单，不删除、不自动迁移；"
    "仅显式 --apply-quarantine-labels 给 preview_record/empty_content 加隔离标记（保留原内容）；"
    "seen_videos 只有去重痕迹，仅列人工核对"
)
QUARANTINE_REASONS = ("preview_record", "empty_content")
QUARANTINE_STATUS = "insufficient_evidence"
QUARANTINE_REASON_FIELD = "evidence_quarantine_reason"


class MigrationError(Exception):
    """可预期的输入/数据/备份/写入错误，CLI 会转成 JSON 而非静默吞掉。"""

    code = "migration_error"
    exit_code = EXIT_INVALID

    def __init__(self, message: str, *, path: str | None = None, **details: Any):
        super().__init__(message)
        self.message = str(message)
        self.path = path
        self.details = {key: value for key, value in details.items() if value is not None}

    def to_dict(self) -> dict:
        payload: dict[str, Any] = {
            "type": type(self).__name__,
            "code": self.code,
            "message": self.message,
        }
        if self.path is not None:
            payload["path"] = self.path
        payload.update(self.details)
        return payload


class UsageError(MigrationError):
    code = "invalid_arguments"


class BackupRequiredError(UsageError):
    code = "backup_required"


class DataDirError(MigrationError):
    code = "data_dir_unavailable"


class DataReadError(MigrationError):
    code = "data_read_failed"


class DataFormatError(MigrationError):
    code = "invalid_json_or_shape"


class BackupError(MigrationError):
    code = "backup_failed"
    exit_code = EXIT_APPLY_FAILED


class ApplyError(MigrationError):
    code = "apply_failed"
    exit_code = EXIT_APPLY_FAILED


class RollbackError(MigrationError):
    code = "rollback_failed"
    exit_code = EXIT_APPLY_FAILED


@dataclass
class LoadedJson:
    rel: str
    abs_path: str
    exists: bool
    size: int
    sha256: str
    data: Any


# ── 基础工具 ────────────────────────────────────────────────────────────────


def _now_local(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    if now.tzinfo is None:
        return now.astimezone()
    return now


def _iso_time(now: datetime | None = None) -> str:
    return _now_local(now).isoformat(timespec="seconds")


def _timestamp(now: datetime) -> str:
    return _now_local(now).strftime("%Y%m%d_%H%M%S")


def _rel_parts(rel: str) -> list[str]:
    return [part for part in rel.split("/") if part]


def _abs_for_rel(data_dir: str, rel: str) -> str:
    return os.path.join(data_dir, *_rel_parts(rel))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _serialize_json(data: Any) -> bytes:
    """按插件 ``_save_json`` 的口径（utf-8、ensure_ascii=False、indent=2）序列化。"""
    text = json.dumps(data, ensure_ascii=False, indent=2)
    # 插件的文本写入在 Windows 上把 \n 翻成 \r\n；这里显式对齐，保证字节可预测。
    if os.linesep != "\n":
        text = text.replace("\n", os.linesep)
    return text.encode("utf-8")


def _write_exclusive_bytes(path: str, data: bytes) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with open(path, "xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _atomic_write_bytes(path: str, data: bytes) -> None:
    """同目录唯一临时文件 + fsync + os.replace；失败时清理临时文件、保留原目标。"""
    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(target)}.", suffix=".tmp", dir=parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def _validate_data_dir(data_dir) -> str:
    if data_dir is None or not str(data_dir).strip():
        raise DataDirError("缺少数据目录 --data-dir")
    path = os.path.abspath(os.fspath(data_dir))
    if not os.path.exists(path):
        raise DataDirError("数据目录不存在", path=path)
    if not os.path.isdir(path):
        raise DataDirError("数据目录不是目录", path=path)
    return path


def _load_json_file(data_dir: str, rel: str, expected_type: type) -> LoadedJson:
    abs_path = _abs_for_rel(data_dir, rel)
    if not os.path.exists(abs_path):
        return LoadedJson(rel=rel, abs_path=abs_path, exists=False, size=0, sha256="", data=None)
    if not os.path.isfile(abs_path):
        raise DataReadError(f"{rel} 不是普通文件", path=rel)
    try:
        raw = _read_bytes(abs_path)
    except OSError as exc:
        raise DataReadError(f"读取 {rel} 失败: {exc}", path=rel) from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DataFormatError(
            f"{rel} 不是合法 UTF-8: {exc}", path=rel, bytes=len(raw)
        ) from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DataFormatError(
            f"{rel} JSON 解析失败（行 {exc.lineno} 列 {exc.colno}）: {exc.msg}",
            path=rel, line=exc.lineno, column=exc.colno,
        ) from exc
    if not isinstance(data, expected_type):
        raise DataFormatError(
            f"{rel} 顶层类型应为 {expected_type.__name__}，实际为 {type(data).__name__}",
            path=rel, expected=expected_type.__name__, actual=type(data).__name__,
        )
    return LoadedJson(
        rel=rel, abs_path=abs_path, exists=True, size=len(raw),
        sha256=_sha256_bytes(raw), data=data,
    )


# ── watch_log 分析与 A5 映射 ────────────────────────────────────────────────


def _archive_rels(data_dir: str) -> list[str]:
    directory = _abs_for_rel(data_dir, WATCH_LOG_ARCHIVE_REL)
    if not os.path.exists(directory):
        return []
    if not os.path.isdir(directory):
        raise DataReadError(f"{WATCH_LOG_ARCHIVE_REL} 不是目录", path=WATCH_LOG_ARCHIVE_REL)
    try:
        names = sorted(os.listdir(directory))
    except OSError as exc:
        raise DataReadError(f"读取 {WATCH_LOG_ARCHIVE_REL} 失败: {exc}", path=WATCH_LOG_ARCHIVE_REL) from exc
    rels: list[str] = []
    for name in names:
        if not name.endswith(".json"):
            continue
        if not os.path.isfile(os.path.join(directory, name)):
            continue
        rels.append(f"{WATCH_LOG_ARCHIVE_REL}/{name}")
    return rels


def _load_watch_files(data_dir: str) -> list[LoadedJson]:
    files = [_load_json_file(data_dir, WATCH_LOG_REL, list)]
    for rel in _archive_rels(data_dir):
        files.append(_load_json_file(data_dir, rel, list))
    return files


def _analyze_watch_logs(data_dir: str) -> dict:
    loaded = _load_watch_files(data_dir)
    dict_refs: list[tuple[LoadedJson, int, dict]] = []
    non_dict = 0
    for loaded_file in loaded:
        if not loaded_file.exists:
            continue
        for index, entry in enumerate(loaded_file.data):
            if isinstance(entry, dict):
                dict_refs.append((loaded_file, index, entry))
            else:
                non_dict += 1

    entries = [entry for _, _, entry in dict_refs]
    base = _identity.build_watch_migration_map(entries)
    existing_ids = {
        str(entry.get("watch_id") or "").strip()
        for _, _, entry in dict_refs
        if str(entry.get("watch_id") or "").strip()
    }
    raw_items = base["items"]
    proposed_counts: Counter = Counter()
    for item in raw_items:
        if item["legacy"] and not item["ambiguous"] and item["proposed_watch_id"]:
            proposed_counts[item["proposed_watch_id"]] += 1

    items: list[dict] = []
    candidates: dict[str, dict[int, str]] = {}
    ambiguous_reasons: Counter = Counter()
    for item, (loaded_file, index, _entry) in zip(raw_items, dict_refs):
        out = {
            "file": loaded_file.rel,
            "index": index,
            "time": item["time"],
            "bvid": item["bvid"],
            "watch_id": item["watch_id"],
            "legacy": bool(item["legacy"]),
            "ambiguous": bool(item["ambiguous"]),
            "proposed_watch_id": item["proposed_watch_id"],
            "reason": item["reason"],
        }
        if item["legacy"]:
            if item["ambiguous"]:
                out["ambiguous_reason"] = "same_time_bvid"
                ambiguous_reasons["same_time_bvid"] += 1
            else:
                proposal = item["proposed_watch_id"]
                conflict = ""
                if not proposal:
                    conflict = "missing_legacy_id"
                elif proposal in existing_ids:
                    conflict = "legacy_id_conflict"
                elif proposed_counts[proposal] > 1:
                    conflict = "legacy_id_duplicate"
                if conflict:
                    out["ambiguous"] = True
                    out["ambiguous_reason"] = conflict
                    out["proposed_watch_id"] = ""
                    out["reason"] = (
                        f"建议的 legacy 编号与已有 watch_id 或其它建议编号冲突（{conflict}），"
                        "无法唯一回填；保留旧数据口径"
                    )
                    ambiguous_reasons[conflict] += 1
                else:
                    candidates.setdefault(loaded_file.rel, {})[index] = proposal
        items.append(out)

    total = len(items)
    missing = int(base["missing_watch_id"])
    deterministic = sum(1 for item in items if item["legacy"] and not item["ambiguous"])
    ambiguous = sum(1 for item in items if item["legacy"] and item["ambiguous"])
    with_watch_id = total - missing
    if missing != deterministic + ambiguous or with_watch_id != sum(1 for item in items if not item["legacy"]):
        raise MigrationError("watch_log 迁移计数自检失败，已中止")

    files_summary = []
    for loaded_file in loaded:
        file_items = [item for item in items if item["file"] == loaded_file.rel]
        files_summary.append({
            "path": loaded_file.rel,
            "exists": loaded_file.exists,
            "bytes": loaded_file.size,
            "sha256": loaded_file.sha256,
            "entries": len(file_items),
            "with_watch_id": sum(1 for item in file_items if not item["legacy"]),
            "missing_watch_id": sum(1 for item in file_items if item["legacy"]),
            "deterministic": sum(1 for item in file_items if item["legacy"] and not item["ambiguous"]),
            "ambiguous": sum(1 for item in file_items if item["legacy"] and item["ambiguous"]),
        })

    summary = {
        "total": total,
        "with_watch_id": with_watch_id,
        "missing_watch_id": missing,
        "deterministic": deterministic,
        "ambiguous": ambiguous,
        "ambiguous_reasons": dict(sorted(ambiguous_reasons.items())),
        "non_dict_entries": non_dict,
        "archive_dir_exists": os.path.isdir(_abs_for_rel(data_dir, WATCH_LOG_ARCHIVE_REL)),
        "files": files_summary,
    }
    return {
        "loaded": loaded,
        "entries": entries,
        "items": items,
        "candidates": candidates,
        "summary": summary,
    }


def _counts_only(summary: dict) -> dict:
    return {
        "total": summary["total"],
        "with_watch_id": summary["with_watch_id"],
        "missing_watch_id": summary["missing_watch_id"],
        "deterministic": summary["deterministic"],
        "ambiguous": summary["ambiguous"],
        "ambiguous_reasons": dict(summary.get("ambiguous_reasons") or {}),
    }


# ── A1 污染只读审计 ─────────────────────────────────────────────────────────


def _legacy_missing_reason(record: dict) -> str:
    """与 ``evidence.audit_polluted_watch_records`` 的 missing_reason 同文案。"""
    if _evidence.is_preview_record(record):
        return "preview_record"
    basis = _evidence.evidence_basis(record) or "untagged"
    return f"无正向内容证据(analysis_basis={basis})"


def _pollution_reason_code(record: dict) -> str:
    if _evidence.is_preview_record(record):
        return "preview_record"
    kind = _evidence.record_kind(record)
    if kind in _evidence.NON_EVIDENCE_KINDS:
        return f"non_evidence_kind:{kind}"
    basis = _evidence.evidence_basis(record)
    if basis not in _evidence.POSITIVE_ANALYSIS_BASES:
        return f"no_positive_basis:{basis or 'untagged'}"
    if not _evidence.record_content_text(record):
        return "empty_content"
    return "trace_only_or_placeholder"


def audit_pollution(data_dir, *, _watch_state: dict | None = None) -> dict:
    """只读污染清单：与现有 ``audit_polluted_watch_records`` 同口径，额外覆盖归档月档。"""
    data_dir = _validate_data_dir(data_dir)
    watch_state = _watch_state if _watch_state is not None else _analyze_watch_logs(data_dir)
    records: list[dict] = []

    def add(
        source: str, *, bvid="", time_text="", reason="", watch_id="", status="",
        detail="", file="", index=None, reason_code="",
    ) -> None:
        row = {
            "source": source,
            "bvid": str(bvid or ""),
            "time": str(time_text or ""),
            "watch_id": str(watch_id or ""),
            "reason": str(reason or ""),
            "reason_code": str(reason_code or ""),
            "status": str(status or ""),
            "detail": str(detail or "")[:160],
        }
        if file:
            row["file"] = file
        if index is not None:
            row["index"] = index
        records.append(row)

    # watch_log：主档 + 归档月档。现有审计只读主档，这里覆盖全量历史。
    for item, entry in zip(watch_state["items"], watch_state["entries"]):
        if not entry.get("bvid"):
            continue
        if _evidence.has_watchable_evidence(entry):
            continue
        add(
            "watch_log",
            bvid=entry.get("bvid"),
            time_text=entry.get("time"),
            watch_id=entry.get("watch_id"),
            status=entry.get("evaluation_status"),
            reason=_legacy_missing_reason(entry),
            reason_code=_pollution_reason_code(entry),
            detail=entry.get("title") or entry.get("comment") or "",
            file=item["file"],
            index=item["index"],
        )

    video = _load_json_file(data_dir, VIDEO_MEMORY_REL, dict)
    if video.exists:
        for bvid, item in video.data.items():
            if not isinstance(item, dict):
                continue
            if _evidence.has_watchable_evidence(item):
                continue
            if not (
                item.get("analysis") or item.get("summary")
                or item.get("analysis_basis") or _evidence.is_preview_record(item)
            ):
                continue
            add(
                "video_memory",
                bvid=item.get("bvid") or bvid,
                time_text=item.get("time"),
                watch_id=item.get("watch_id"),
                status=item.get("source"),
                reason=_legacy_missing_reason(item),
                reason_code=_pollution_reason_code(item),
                detail=item.get("title") or "",
                file=VIDEO_MEMORY_REL,
            )

    external = _load_json_file(data_dir, EXTERNAL_MEMORY_REL, dict)
    if external.exists:
        for bvid, item in external.data.items():
            if not isinstance(item, dict):
                continue
            if _evidence.has_watchable_evidence(item):
                continue
            if not (item.get("description") or item.get("analysis") or item.get("summary")):
                continue
            add(
                "external_memory",
                bvid=item.get("bvid") or bvid,
                time_text=item.get("watched_at"),
                reason=_legacy_missing_reason(item),
                reason_code=_pollution_reason_code(item),
                detail=item.get("title") or "",
                file=EXTERNAL_MEMORY_REL,
            )

    semantic = _load_json_file(data_dir, SEMANTIC_MEMORY_REL, list)
    if semantic.exists:
        for index, item in enumerate(semantic.data):
            if not isinstance(item, dict):
                continue
            memory_type = str(item.get("memory_type") or "").strip().lower()
            is_video = memory_type == "video" or _evidence.is_preview_record(item)
            if not is_video:
                continue
            if _evidence.has_watchable_evidence(item):
                continue
            add(
                "semantic_memory",
                bvid=item.get("bvid"),
                time_text=item.get("time"),
                status=item.get("source"),
                reason=_legacy_missing_reason(item),
                reason_code=_pollution_reason_code(item),
                detail=item.get("video_title") or item.get("text") or "",
                file=SEMANTIC_MEMORY_REL,
                index=index,
            )

    # 永久去重账本只有 bvid/时间/来源，没有内容证据；仅列人工核对。
    seen = _load_json_file(data_dir, SEEN_VIDEOS_REL, dict)
    if seen.exists:
        for bvid, value in seen.data.items():
            detail = value if isinstance(value, dict) else {}
            add(
                "seen_videos",
                bvid=detail.get("bvid") or bvid,
                time_text=detail.get("last_related_at") or detail.get("first_seen_at"),
                status=detail.get("source"),
                reason="去重账本仅有观看痕迹，无内容证据（需人工核对来源）",
                reason_code="manual_review_only",
                detail=detail.get("title") or "",
                file=SEEN_VIDEOS_REL,
            )

    source_keys = ("watch_log", "video_memory", "external_memory", "semantic_memory", "seen_videos")
    by_source = {key: 0 for key in source_keys}
    by_reason: Counter = Counter()
    for row in records:
        by_source[row["source"]] = by_source.get(row["source"], 0) + 1
        by_reason[row["reason_code"]] += 1
    return {
        "read_only": True,
        "total": len(records),
        "suspected_total": len(records) - by_source["seen_videos"],
        "manual_review": {"seen_videos": by_source["seen_videos"]},
        "by_source": by_source,
        "by_reason": dict(sorted(by_reason.items())),
        "policy": POLLUTION_POLICY,
        "records": records,
    }


# ── 只读规划 ────────────────────────────────────────────────────────────────


def plan(data_dir, *, now: datetime | None = None) -> dict:
    """只读审计/规划：返回结构化 JSON 报告，不写任何文件、不创建目录。"""
    data_dir = _validate_data_dir(data_dir)
    watch_state = _analyze_watch_logs(data_dir)
    pollution = audit_pollution(data_dir, _watch_state=watch_state)
    watch_report = dict(watch_state["summary"])
    watch_report["items"] = watch_state["items"]
    return {
        "ok": True,
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "mode": "plan",
        "dry_run": True,
        "read_only": True,
        "generated_at": _iso_time(now),
        "data_dir": data_dir,
        "watch_log": watch_report,
        "pollution": pollution,
        "warnings": [],
    }


# ── 备份 ────────────────────────────────────────────────────────────────────


def _ensure_outside_data_dir(candidate: str, data_real: str) -> None:
    candidate_real = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([data_real, candidate_real])
    except ValueError:
        return
    if os.path.normcase(common) == os.path.normcase(data_real):
        raise BackupError("备份目录不能位于 data_dir 内部", path=candidate)


def _claim_backup_dir(backup_root, backup_dir, data_dir: str, now: datetime) -> str:
    data_real = os.path.realpath(data_dir)
    if backup_dir is not None:
        target = os.path.abspath(os.fspath(backup_dir))
        _ensure_outside_data_dir(target, data_real)
        if os.path.exists(target):
            raise BackupError("备份目录已存在，拒绝覆盖", path=target)
        try:
            os.makedirs(target, exist_ok=False)
        except OSError as exc:
            raise BackupError(f"无法创建备份目录: {exc}", path=target) from exc
        return target

    root = os.path.abspath(os.fspath(backup_root))
    if os.path.exists(root) and not os.path.isdir(root):
        raise BackupError("--backup-root 指向的是文件，无法作为备份父目录", path=root)
    _ensure_outside_data_dir(root, data_real)
    try:
        os.makedirs(root, exist_ok=True)
    except OSError as exc:
        raise BackupError(f"无法创建备份父目录: {exc}", path=root) from exc
    current = _now_local(now)
    for _ in range(100000):
        candidate = os.path.join(root, BACKUP_PREFIX + _timestamp(current))
        if not os.path.exists(candidate):
            _ensure_outside_data_dir(candidate, data_real)
            try:
                os.makedirs(candidate, exist_ok=False)
            except FileExistsError:
                pass
            except OSError as exc:
                raise BackupError(f"无法创建备份目录: {exc}", path=candidate) from exc
            else:
                return candidate
        current += timedelta(seconds=1)
    raise BackupError("无法分配唯一的备份目录名", path=root)


def _backup_watch_files(
    data_dir: str, backup_path: str, loaded: list[LoadedJson], *, operation: str,
    now: datetime,
) -> dict:
    files_manifest: list[dict] = []
    for loaded_file in loaded:
        if not loaded_file.exists:
            continue
        try:
            raw = _read_bytes(loaded_file.abs_path)
        except OSError as exc:
            raise BackupError(f"读取待备份文件失败 {loaded_file.rel}: {exc}", path=loaded_file.rel) from exc
        actual = _sha256_bytes(raw)
        if actual != loaded_file.sha256 or len(raw) != loaded_file.size:
            raise BackupError(
                f"源文件在分析后发生变化，已中止备份与写入: {loaded_file.rel}",
                path=loaded_file.rel,
            )
        target = _abs_for_rel(backup_path, loaded_file.rel)
        try:
            _write_exclusive_bytes(target, raw)
        except OSError as exc:
            raise BackupError(f"写入备份失败 {loaded_file.rel}: {exc}", path=target) from exc
        try:
            copied_sha = _sha256_file(target)
        except OSError as exc:
            raise BackupError(f"回读备份失败 {loaded_file.rel}: {exc}", path=target) from exc
        if copied_sha != actual:
            raise BackupError(
                f"备份哈希校验失败: {loaded_file.rel}", path=target,
                expected_sha256=actual, actual_sha256=copied_sha,
            )
        files_manifest.append({
            "source": loaded_file.abs_path,
            "relative_path": loaded_file.rel,
            "backup": loaded_file.rel,
            "bytes": len(raw),
            "sha256": actual,
        })

    manifest = {
        "created_at": _iso_time(now),
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "operation": operation,
        "method": "copy",
        "data_dir": data_dir,
        "backup_dir": backup_path,
        "file_count": len(files_manifest),
        "total_bytes": sum(entry["bytes"] for entry in files_manifest),
        "files": files_manifest,
        "note": f"{operation} 写入前备份；逐文件 SHA-256 回读校验通过后才写数据",
    }
    try:
        _atomic_write_bytes(os.path.join(backup_path, MANIFEST_NAME), _serialize_json(manifest))
    except OSError as exc:
        raise BackupError(f"写入 manifest.json 失败: {exc}", path=backup_path) from exc
    return manifest


# ── A5 可逆回填 watch_id ────────────────────────────────────────────────────


def apply_watch_ids(
    data_dir, *, backup_root=None, backup_dir=None, now: datetime | None = None,
) -> dict:
    """仅给可确定性的旧 watch_log 记录补 ``watch_id``；其余一律不动。"""
    data_dir = _validate_data_dir(data_dir)
    if backup_root is not None and not str(backup_root).strip():
        backup_root = None
    if backup_dir is not None and not str(backup_dir).strip():
        backup_dir = None
    if backup_root is None and backup_dir is None:
        raise BackupRequiredError("写入前必须显式提供 --backup-root 或 --backup-dir")
    if backup_root is not None and backup_dir is not None:
        raise UsageError("--backup-root 与 --backup-dir 只能提供一个")
    current = _now_local(now)
    state = _analyze_watch_logs(data_dir)
    summary = state["summary"]
    before = _counts_only(summary)
    candidates = state["candidates"]
    skipped = [
        {
            "file": item["file"],
            "index": item["index"],
            "time": item["time"],
            "bvid": item["bvid"],
            "ambiguous_reason": item.get("ambiguous_reason", ""),
            "reason": item["reason"],
        }
        for item in state["items"]
        if item["legacy"] and item["ambiguous"]
    ]
    unchanged_files = [
        {"path": loaded_file.rel, "bytes": loaded_file.size, "sha256": loaded_file.sha256}
        for loaded_file in state["loaded"]
        if loaded_file.exists and loaded_file.rel not in candidates
    ]

    planned: list[tuple[LoadedJson, bytes, str]] = []
    applied_items: list[dict] = []
    for loaded_file in state["loaded"]:
        file_candidates = candidates.get(loaded_file.rel)
        if not file_candidates:
            continue
        for index in sorted(file_candidates):
            watch_id = file_candidates[index]
            entry = loaded_file.data[index]
            if str(entry.get("watch_id") or "").strip():
                raise ApplyError("内部不一致：候选记录的 watch_id 已存在，已中止", path=loaded_file.rel)
            entry["watch_id"] = watch_id
            applied_items.append({
                "file": loaded_file.rel,
                "index": index,
                "time": str(entry.get("time") or ""),
                "bvid": str(entry.get("bvid") or ""),
                "watch_id": watch_id,
            })
        new_bytes = _serialize_json(loaded_file.data)
        new_sha = _sha256_bytes(new_bytes)
        if new_sha == loaded_file.sha256:
            raise ApplyError("内部不一致：回填后内容哈希未变化，已中止", path=loaded_file.rel)
        planned.append((loaded_file, new_bytes, new_sha))

    if not planned:
        return {
            "ok": True,
            "tool": TOOL_NAME,
            "schema_version": SCHEMA_VERSION,
            "operation": "apply-watch-ids",
            "mode": "apply",
            "status": "no_changes",
            "generated_at": _iso_time(current),
            "data_dir": data_dir,
            "backup_dir": None,
            "manifest": None,
            "apply_report": None,
            "before": before,
            "after": before,
            "applied": 0,
            "applied_items": [],
            "skipped_ambiguous": skipped,
            "changed_files": [],
            "unchanged_files": unchanged_files,
            "note": "没有可确定性回填的 watch_id；未创建备份目录、未写任何文件",
            "policy": POLLUTION_POLICY,
        }

    backup_path = _claim_backup_dir(backup_root, backup_dir, data_dir, current)
    try:
        _backup_watch_files(
            data_dir, backup_path, state["loaded"], operation="apply-watch-ids", now=current
        )
    except BackupError as exc:
        exc.details.setdefault("backup_dir", backup_path)
        raise

    # 备份完成后再次确认源文件没被动过，然后才允许写。
    for loaded_file in state["loaded"]:
        if not loaded_file.exists:
            continue
        try:
            current_sha = _sha256_file(loaded_file.abs_path)
        except OSError as exc:
            raise ApplyError(
                f"备份后复核源文件失败 {loaded_file.rel}: {exc}；未写入任何数据",
                path=loaded_file.rel, backup_dir=backup_path,
            ) from exc
        if current_sha != loaded_file.sha256:
            raise ApplyError(
                f"源文件在备份后发生变化，已中止写入: {loaded_file.rel}",
                path=loaded_file.rel, backup_dir=backup_path,
            )

    written: list[tuple[LoadedJson, bytes, str]] = []
    try:
        for loaded_file, new_bytes, new_sha in planned:
            _atomic_write_bytes(loaded_file.abs_path, new_bytes)
            written.append((loaded_file, new_bytes, new_sha))
            actual_sha = _sha256_file(loaded_file.abs_path)
            if actual_sha != new_sha:
                raise ApplyError(
                    f"写入后哈希校验失败: {loaded_file.rel}", path=loaded_file.rel,
                    expected_sha256=new_sha, actual_sha256=actual_sha,
                )
    except Exception as exc:
        restore_errors: list[str] = []
        for loaded_file, _new_bytes, _new_sha in reversed(written):
            try:
                original = _read_bytes(_abs_for_rel(backup_path, loaded_file.rel))
                if _sha256_bytes(original) != loaded_file.sha256:
                    raise BackupError(f"备份副本哈希与清单不一致: {loaded_file.rel}", path=loaded_file.rel)
                _atomic_write_bytes(loaded_file.abs_path, original)
            except Exception as restore_exc:  # noqa: BLE001 - 必须把恢复失败原样报告
                restore_errors.append(f"{loaded_file.rel}: {type(restore_exc).__name__}: {restore_exc}")
        message = str(exc) if isinstance(exc, MigrationError) else f"写入失败: {type(exc).__name__}: {exc}"
        details: dict[str, Any] = {"backup_dir": backup_path}
        if restore_errors:
            details["restore_errors"] = restore_errors
        elif written:
            details["restored_from_backup"] = [entry[0].rel for entry in reversed(written)]
        raise ApplyError(
            f"{message}；已从备份回滚 {len(written) - len(restore_errors)} 个文件，备份保留在 {backup_path}",
            **details,
        ) from exc

    after_state = _analyze_watch_logs(data_dir)
    after = _counts_only(after_state["summary"])
    expected_with = before["with_watch_id"] + len(applied_items)
    expected_missing = before["missing_watch_id"] - len(applied_items)
    if (
        after["deterministic"] != 0
        or after["ambiguous"] != before["ambiguous"]
        or after["with_watch_id"] != expected_with
        or after["missing_watch_id"] != expected_missing
        or after["total"] != before["total"]
    ):
        raise ApplyError(
            f"写入后复核计数不符合预期；备份保留在 {backup_path}，可用 --rollback 还原",
            backup_dir=backup_path, before=before, after=after,
        )

    changed_files = []
    for loaded_file, new_bytes, new_sha in planned:
        changed_files.append({
            "path": loaded_file.rel,
            "before_sha256": loaded_file.sha256,
            "after_sha256": new_sha,
            "before_bytes": loaded_file.size,
            "after_bytes": len(new_bytes),
            "entries": len(loaded_file.data),
            "applied": len(candidates[loaded_file.rel]),
        })
    report = {
        "ok": True,
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "operation": "apply-watch-ids",
        "mode": "apply",
        "status": "applied",
        "generated_at": _iso_time(current),
        "data_dir": data_dir,
        "backup_dir": backup_path,
        "manifest": os.path.join(backup_path, MANIFEST_NAME),
        "apply_report": os.path.join(backup_path, APPLY_REPORT_NAME),
        "before": before,
        "after": after,
        "applied": len(applied_items),
        "applied_items": applied_items,
        "skipped_ambiguous": skipped,
        "changed_files": changed_files,
        "unchanged_files": unchanged_files,
        "policy": POLLUTION_POLICY,
    }
    try:
        _atomic_write_bytes(os.path.join(backup_path, APPLY_REPORT_NAME), _serialize_json(report))
    except OSError as exc:
        raise ApplyError(
            f"数据已回填，但 apply-report.json 写入失败: {exc}；备份保留在 {backup_path}，可用 --rollback 还原",
            path=backup_path, backup_dir=backup_path,
        ) from exc
    return report


# ── A1 证据最明确污染记录：显式隔离标注（不删除、不移动原内容） ─────────────


def _quarantine_marked(item: dict, reason: str) -> bool:
    return (
        str(item.get("evidence_status") or "") == QUARANTINE_STATUS
        and str(item.get(QUARANTINE_REASON_FIELD) or "") == reason
        and bool(str(item.get("evidence_quarantined_at") or "").strip())
    )


def apply_quarantine_labels(
    data_dir, *, backup_root=None, backup_dir=None, now: datetime | None = None,
    reasons=QUARANTINE_REASONS,
) -> dict:
    """给证据最明确的污染记录加隔离标记；不删除、不移动、不改其它字段。

    仅处理 ``reason_code`` 属于 ``reasons``（默认 preview_record / empty_content）的
    watch_log、video_memory、external_memory、memory.json 记录。``seen_videos`` 与
    untagged 旧摘要等其它原因一律不动。写前先备份全部被检查文件并逐文件校验 SHA-256。
    """
    data_dir = _validate_data_dir(data_dir)
    if backup_root is not None and not str(backup_root).strip():
        backup_root = None
    if backup_dir is not None and not str(backup_dir).strip():
        backup_dir = None
    if backup_root is None and backup_dir is None:
        raise BackupRequiredError("写入前必须显式提供 --backup-root 或 --backup-dir")
    if backup_root is not None and backup_dir is not None:
        raise UsageError("--backup-root 与 --backup-dir 只能提供一个")
    allowed = tuple(str(x) for x in reasons)
    current = _now_local(now)
    stamp = _iso_time(current)

    watch_state = _analyze_watch_logs(data_dir)
    loaded = list(watch_state["loaded"])
    video = _load_json_file(data_dir, VIDEO_MEMORY_REL, dict)
    external = _load_json_file(data_dir, EXTERNAL_MEMORY_REL, dict)
    semantic = _load_json_file(data_dir, SEMANTIC_MEMORY_REL, list)
    for lf in (video, external, semantic):
        if lf.exists:
            loaded.append(lf)

    targets: list[tuple[LoadedJson, dict, dict]] = []
    already_labeled: list[dict] = []
    skipped_other: Counter = Counter()

    def consider(lf: LoadedJson, item: dict, coord: dict, *, included: bool) -> None:
        if not included:
            return
        if _evidence.has_watchable_evidence(item):
            return
        code = _pollution_reason_code(item)
        if code not in allowed:
            skipped_other[code] += 1
            return
        info = {"source": lf.rel, **coord, "reason_code": code}
        if _quarantine_marked(item, code):
            already_labeled.append(info)
            return
        targets.append((lf, item, info))

    for lf in watch_state["loaded"]:
        if not lf.exists:
            continue
        for index, entry in enumerate(lf.data):
            if not isinstance(entry, dict) or not entry.get("bvid"):
                continue
            consider(lf, entry, {"index": index, "bvid": str(entry.get("bvid") or "")}, included=True)

    if video.exists:
        for key, item in video.data.items():
            if not isinstance(item, dict):
                continue
            included = bool(
                item.get("analysis") or item.get("summary") or item.get("analysis_basis")
                or _evidence.is_preview_record(item)
            )
            consider(video, item, {"key": str(key), "bvid": str(item.get("bvid") or key or "")}, included=included)

    if external.exists:
        for key, item in external.data.items():
            if not isinstance(item, dict):
                continue
            included = bool(item.get("description") or item.get("analysis") or item.get("summary"))
            consider(external, item, {"key": str(key), "bvid": str(item.get("bvid") or key or "")}, included=included)

    if semantic.exists:
        for index, item in enumerate(semantic.data):
            if not isinstance(item, dict):
                continue
            mtype = str(item.get("memory_type") or "").strip().lower()
            included = mtype == "video" or _evidence.is_preview_record(item)
            consider(
                semantic, item,
                {"index": index, "bvid": str(item.get("bvid") or "")},
                included=included,
            )

    eligible_total = len(targets) + len(already_labeled)
    before_counts = {"eligible": eligible_total, "already_labeled": len(already_labeled), "to_apply": len(targets)}
    if not targets:
        return {
            "ok": True, "tool": TOOL_NAME, "schema_version": SCHEMA_VERSION,
            "operation": "apply-quarantine-labels", "mode": "apply", "status": "no_changes",
            "generated_at": stamp, "data_dir": data_dir, "backup_dir": None,
            "manifest": None, "apply_report": None, "reasons": list(allowed),
            "before": before_counts, "after": before_counts, "applied": 0,
            "applied_items": [], "already_labeled_items": already_labeled,
            "skipped_other_reasons": dict(sorted(skipped_other.items())),
            "changed_files": [], "policy": POLLUTION_POLICY,
            "note": "没有需要加隔离标记的记录；未创建备份目录、未写任何文件",
        }

    # Apply labels in memory and compute planned outputs per file.
    per_file: dict[str, list[dict]] = {}
    for lf, item, info in targets:
        item["evidence_status"] = QUARANTINE_STATUS
        item[QUARANTINE_REASON_FIELD] = info["reason_code"]
        item["evidence_quarantined_at"] = stamp
        per_file.setdefault(lf.rel, []).append(info)
    planned: list[tuple[LoadedJson, bytes, str]] = []
    for lf in loaded:
        if lf.rel not in per_file:
            continue
        new_bytes = _serialize_json(lf.data)
        new_sha = _sha256_bytes(new_bytes)
        if new_sha == lf.sha256:
            raise ApplyError("内部不一致：隔离标注后内容哈希未变化，已中止", path=lf.rel)
        planned.append((lf, new_bytes, new_sha))

    backup_path = _claim_backup_dir(backup_root, backup_dir, data_dir, current)
    try:
        _backup_watch_files(data_dir, backup_path, loaded, operation="apply-quarantine-labels", now=current)
    except BackupError as exc:
        exc.details.setdefault("backup_dir", backup_path)
        raise

    for lf in loaded:
        if not lf.exists:
            continue
        try:
            current_sha = _sha256_file(lf.abs_path)
        except OSError as exc:
            raise ApplyError(f"备份后复核源文件失败 {lf.rel}: {exc}；未写入任何数据", path=lf.rel, backup_dir=backup_path) from exc
        if current_sha != lf.sha256:
            raise ApplyError(f"源文件在备份后发生变化，已中止写入: {lf.rel}", path=lf.rel, backup_dir=backup_path)

    written: list[tuple[LoadedJson, bytes, str]] = []
    try:
        for lf, new_bytes, new_sha in planned:
            _atomic_write_bytes(lf.abs_path, new_bytes)
            written.append((lf, new_bytes, new_sha))
            actual_sha = _sha256_file(lf.abs_path)
            if actual_sha != new_sha:
                raise ApplyError(f"写入后哈希校验失败: {lf.rel}", path=lf.rel, expected_sha256=new_sha, actual_sha256=actual_sha)
    except Exception as exc:
        restore_errors: list[str] = []
        for lf, _nb, _ns in reversed(written):
            try:
                original = _read_bytes(_abs_for_rel(backup_path, lf.rel))
                if _sha256_bytes(original) != lf.sha256:
                    raise BackupError(f"备份副本哈希与清单不一致: {lf.rel}", path=lf.rel)
                _atomic_write_bytes(lf.abs_path, original)
            except Exception as restore_exc:  # noqa: BLE001
                restore_errors.append(f"{lf.rel}: {type(restore_exc).__name__}: {restore_exc}")
        message = str(exc) if isinstance(exc, MigrationError) else f"写入失败: {type(exc).__name__}: {exc}"
        details: dict[str, Any] = {"backup_dir": backup_path}
        if restore_errors:
            details["restore_errors"] = restore_errors
        elif written:
            details["restored_from_backup"] = [e[0].rel for e in reversed(written)]
        raise ApplyError(f"{message}；备份保留在 {backup_path}", **details) from exc

    changed_files = []
    applied_items: list[dict] = []
    for lf, new_bytes, new_sha in planned:
        changed_files.append({
            "path": lf.rel,
            "before_sha256": lf.sha256,
            "after_sha256": new_sha,
            "before_bytes": lf.size,
            "after_bytes": len(new_bytes),
            "entries": len(lf.data),
            "applied": len(per_file.get(lf.rel, [])),
        })
        applied_items.extend(per_file.get(lf.rel, []))
    report = {
        "ok": True, "tool": TOOL_NAME, "schema_version": SCHEMA_VERSION,
        "operation": "apply-quarantine-labels", "mode": "apply", "status": "applied",
        "generated_at": stamp, "data_dir": data_dir, "backup_dir": backup_path,
        "manifest": os.path.join(backup_path, MANIFEST_NAME),
        "apply_report": os.path.join(backup_path, APPLY_REPORT_NAME),
        "reasons": list(allowed),
        "before": before_counts,
        "after": {"eligible": eligible_total, "already_labeled": eligible_total, "to_apply": 0},
        "applied": len(targets),
        "applied_items": applied_items,
        "already_labeled_items": already_labeled,
        "skipped_other_reasons": dict(sorted(skipped_other.items())),
        "changed_files": changed_files,
        "policy": POLLUTION_POLICY,
        "note": "只在选中的记录上新增 evidence_status/evidence_quarantine_reason/evidence_quarantined_at 三个字段；未删除、未移动、未改动其它字段；可用 --rollback 还原",
    }
    try:
        _atomic_write_bytes(os.path.join(backup_path, APPLY_REPORT_NAME), _serialize_json(report))
    except OSError as exc:
        raise ApplyError(
            f"数据已标注，但 apply-report.json 写入失败: {exc}；备份保留在 {backup_path}，可用 --rollback 还原",
            path=backup_path, backup_dir=backup_path,
        ) from exc
    return report


# ── 回滚 ────────────────────────────────────────────────────────────────────


def _safe_relative(rel) -> list[str]:
    if not isinstance(rel, str) or not rel.strip():
        raise RollbackError("manifest 中存在空的 relative_path")
    normalized = rel.replace("\\", "/")
    parts = normalized.split("/")
    if (
        normalized.startswith("/")
        or ":" in normalized
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise RollbackError("manifest 中的 relative_path 不安全，拒绝还原", path=str(rel))
    return parts


def _inside(root: str, target: str) -> bool:
    try:
        common = os.path.commonpath([root, target])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(root)


def rollback(
    backup_dir, *, data_dir=None, apply: bool = False, now: datetime | None = None,
) -> dict:
    """按 manifest 校验备份并可选择还原。默认 ``apply=False`` 只校验、不写。"""
    if backup_dir is None or not str(backup_dir).strip():
        raise RollbackError("缺少备份目录")
    backup_path = os.path.abspath(os.fspath(backup_dir))
    if not os.path.isdir(backup_path):
        raise RollbackError("备份目录不存在", path=backup_path)
    manifest_path = os.path.join(backup_path, MANIFEST_NAME)
    if not os.path.isfile(manifest_path):
        raise RollbackError("备份目录缺少 manifest.json", path=manifest_path)
    try:
        manifest = json.loads(_read_bytes(manifest_path).decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RollbackError(f"manifest.json 无法解析: {exc}", path=manifest_path) from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("tool") != TOOL_NAME
        or not isinstance(manifest.get("files"), list)
        or not manifest["files"]
    ):
        raise RollbackError("manifest.json 不是本工具生成的有效备份清单", path=manifest_path)

    if data_dir is not None:
        target_root = os.path.abspath(os.fspath(data_dir))
    else:
        raw_root = manifest.get("data_dir")
        if not isinstance(raw_root, str) or not raw_root.strip():
            raise RollbackError("manifest 缺少 data_dir，请显式提供 --data-dir", path=manifest_path)
        target_root = os.path.abspath(raw_root)
    if not os.path.isdir(target_root):
        raise RollbackError("还原目标数据目录不存在", path=target_root)

    files_report: list[dict] = []
    seen: set[str] = set()
    for entry in manifest["files"]:
        if not isinstance(entry, dict):
            raise RollbackError("manifest.json 的 files 条目格式无效", path=manifest_path)
        parts = _safe_relative(entry.get("relative_path"))
        rel = "/".join(parts)
        if rel in seen:
            raise RollbackError("manifest.json 中存在重复的 relative_path", path=rel)
        seen.add(rel)
        expected_sha = str(entry.get("sha256") or "").lower()
        if len(expected_sha) != 64 or any(ch not in "0123456789abcdef" for ch in expected_sha):
            raise RollbackError("manifest.json 中的 sha256 无效", path=rel)
        expected_bytes = entry.get("bytes")
        if not isinstance(expected_bytes, int) or isinstance(expected_bytes, bool) or expected_bytes < 0:
            raise RollbackError("manifest.json 中的 bytes 无效", path=rel)

        backup_file = os.path.abspath(os.path.join(backup_path, *parts))
        if not _inside(backup_path, backup_file) or not os.path.isfile(backup_file):
            raise RollbackError("备份文件缺失或越出备份目录", path=rel)
        try:
            actual_sha = _sha256_file(backup_file)
            actual_bytes = os.path.getsize(backup_file)
        except OSError as exc:
            raise RollbackError(f"读取备份文件失败 {rel}: {exc}", path=rel) from exc
        if actual_sha != expected_sha or actual_bytes != expected_bytes:
            raise RollbackError(
                "备份文件与 manifest 的 SHA-256/字节数不一致，拒绝还原", path=rel,
                expected_sha256=expected_sha, actual_sha256=actual_sha,
            )

        target = os.path.abspath(os.path.join(target_root, *parts))
        if not _inside(target_root, target):
            raise RollbackError("还原目标越出 data_dir，拒绝还原", path=rel)
        current_exists = os.path.isfile(target)
        current_sha = ""
        if current_exists:
            try:
                current_sha = _sha256_file(target)
            except OSError as exc:
                raise RollbackError(f"读取目标文件失败 {rel}: {exc}", path=rel) from exc
        already_matches = current_exists and current_sha == expected_sha
        restored = False
        if apply and not already_matches:
            try:
                raw = _read_bytes(backup_file)
                _atomic_write_bytes(target, raw)
                if _sha256_file(target) != expected_sha:
                    raise RollbackError("还原后哈希校验失败", path=rel)
            except RollbackError:
                raise
            except OSError as exc:
                raise RollbackError(f"还原写入失败 {rel}: {exc}", path=rel) from exc
            restored = True
        files_report.append({
            "path": rel,
            "target": target,
            "backup_file": backup_file,
            "bytes": expected_bytes,
            "expected_sha256": expected_sha,
            "current_exists": current_exists,
            "current_sha256": current_sha,
            "already_matches": already_matches,
            "changed": not already_matches,
            "restored": restored,
        })

    changed_count = sum(1 for row in files_report if row["changed"])
    restored_count = sum(1 for row in files_report if row["restored"])
    if apply:
        status = "restored" if restored_count else "already_matches"
    else:
        status = "dry_run"
    return {
        "ok": True,
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "operation": "rollback",
        "mode": "rollback",
        "dry_run": not apply,
        "generated_at": _iso_time(now),
        "backup_dir": backup_path,
        "manifest": manifest_path,
        "data_dir": target_root,
        "status": status,
        "file_count": len(files_report),
        "would_restore": changed_count,
        "restored": restored_count,
        "already_matches": len(files_report) - changed_count,
        "files": files_report,
    }


# ── CLI ─────────────────────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m core.legacy_migration",
        description="BiliBot A1/A5 遗留数据离线迁移：默认只读规划；写入需显式 --apply 与备份位置。",
    )
    parser.add_argument("--data-dir", help="插件数据目录（只操作该目录；回滚时可选，默认取 manifest）")
    parser.add_argument("--output", help="把 JSON 结果额外写入该报告文件（不写数据目录）")
    parser.add_argument("--apply", action="store_true", help="显式确认写入（配合 --apply-watch-ids / --apply-quarantine-labels / --rollback）")
    parser.add_argument(
        "--apply-watch-ids", action="store_true",
        help="仅给可确定性的旧 watch_log 记录补 legacy watch_id；必须同时给 --apply 与备份位置",
    )
    parser.add_argument(
        "--apply-quarantine-labels", action="store_true",
        help="仅给 preview_record / empty_content 的污染记录加隔离标记（不删除、不移动）；必须同时给 --apply 与备份位置",
    )
    parser.add_argument("--backup-root", help="备份父目录；实际备份写入 <backup-root>/bili-legacy-migration-<时间戳>/")
    parser.add_argument("--backup-dir", help="显式指定完整备份目录（不得已存在；与 --backup-root 二选一）")
    parser.add_argument("--rollback", metavar="BACKUP_DIR", help="从备份目录还原；默认只校验并报告，加 --apply 才写回")
    return parser


def _error_report(exc: MigrationError, now: datetime | None = None) -> dict:
    return {
        "ok": False,
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "generated_at": _iso_time(now),
        "error": exc.to_dict(),
    }


def _dispatch(args: argparse.Namespace) -> dict:
    current = _now_local()
    if args.rollback:
        if args.apply_watch_ids or args.apply_quarantine_labels:
            raise UsageError("--rollback 不能与 --apply-watch-ids / --apply-quarantine-labels 同时使用")
        if args.backup_root or args.backup_dir:
            raise UsageError("--rollback 不使用 --backup-root/--backup-dir")
        return rollback(args.rollback, data_dir=args.data_dir, apply=args.apply, now=current)

    if not args.data_dir:
        raise UsageError("缺少 --data-dir")
    if args.apply_watch_ids:
        if not args.apply:
            raise UsageError("--apply-watch-ids 需要同时显式提供 --apply 才会写入；只读清单请只运行 --data-dir")
        if not args.backup_root and not args.backup_dir:
            raise BackupRequiredError("--apply 写入前必须提供 --backup-root 或 --backup-dir")
        if args.backup_root and args.backup_dir:
            raise UsageError("--backup-root 与 --backup-dir 只能提供其一")
        return apply_watch_ids(
            args.data_dir, backup_root=args.backup_root, backup_dir=args.backup_dir, now=current
        )
    if args.apply_quarantine_labels:
        if args.apply_watch_ids:
            raise UsageError("--apply-watch-ids 与 --apply-quarantine-labels 一次只能指定一个")
        if not args.apply:
            raise UsageError("--apply-quarantine-labels 需要同时显式提供 --apply 才会写入")
        if not args.backup_root and not args.backup_dir:
            raise BackupRequiredError("--apply 写入前必须提供 --backup-root 或 --backup-dir")
        if args.backup_root and args.backup_dir:
            raise UsageError("--backup-root 与 --backup-dir 只能提供其一")
        return apply_quarantine_labels(
            args.data_dir, backup_root=args.backup_root, backup_dir=args.backup_dir, now=current
        )
    if args.apply:
        raise UsageError(
            "--apply 需要配合 --apply-watch-ids、--apply-quarantine-labels 或 --rollback"
        )
    if args.backup_root or args.backup_dir:
        raise UsageError("--backup-root/--backup-dir 只能与 --apply --apply-watch-ids 或 --apply --apply-quarantine-labels 一起使用")
    return plan(args.data_dir, now=current)


def _dumps(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2) + "\n"


def _emit(result: dict, output) -> None:
    text = _dumps(result)
    if output:
        _atomic_write_bytes(os.path.abspath(os.fspath(output)), text.encode("utf-8"))
    sys.stdout.write(text)
    sys.stdout.flush()


def main(argv=None) -> int:
    for stream in (sys.stdout,):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        result = _dispatch(args)
    except MigrationError as exc:
        error = _error_report(exc)
        try:
            _emit(error, args.output)
        except OSError:
            sys.stdout.write(_dumps(error))
            sys.stdout.flush()
        return exc.exit_code
    try:
        _emit(result, args.output)
    except OSError as exc:
        error = _error_report(UsageError(f"写入 --output 或标准输出失败: {exc}"))
        sys.stdout.write(_dumps(error))
        sys.stdout.flush()
        return EXIT_INVALID
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - 由 subprocess 测试覆盖
    sys.exit(main())
