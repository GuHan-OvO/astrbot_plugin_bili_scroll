"""观看标识层：request_id / watch_id / attempt_id。

- ``request_id`` 标识一次命令/自检/后台任务（一次试跑、一轮主动浏览都算一次请求）。
- ``watch_id`` 标识一次真实观看，作用域至少覆盖「账号 + 稿件 + 分P」；
  显式重看会生成新的 watch_id，而不是复用旧记录。
- ``attempt_id`` 标识一次尝试/补评（同一次观看的再次评价沿用原 watch_id，
  但会有新的 attempt_id）。

本模块只做纯计算，不读写文件、不改任何用户数据。存量无 watch_id 的记录
只提供只读的迁移映射/清单（``build_watch_migration_map``），由用户决定是否迁移。
"""

from __future__ import annotations

import hashlib
import time
import uuid
from datetime import datetime

WATCH_ID_PREFIX = "w_"
REQUEST_ID_PREFIX = "req_"
ATTEMPT_ID_PREFIX = "att_"
LEGACY_ID_PREFIX = "legacy:"


def _nonce() -> str:
    return uuid.uuid4().hex[:8]


def normalize_bvid(value) -> str:
    text = str(value or "").strip()
    if len(text) >= 4 and text[:2].lower() == "bv":
        return "BV" + text[2:]
    return text


def normalize_part(value) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 1
    return max(1, number)


def normalize_account(value) -> str:
    text = str(value or "").strip()
    return text or "default"


def watch_scope_key(account="", bvid="", part=1) -> str:
    """一次观看的稳定作用域键：账号 + 稿件 + 分P。

    A3 的领取/预约按这个键判断「同一场观看」；显式重看仍是新 watch_id，
    但作用域键相同，由调用方决定是复用结果还是开启新一场。
    """
    return f"{normalize_account(account)}|{normalize_bvid(bvid)}|p{normalize_part(part)}"


def new_request_id(kind="request") -> str:
    safe = "".join(ch for ch in str(kind or "request").lower() if ch.isalnum() or ch in "_-")[:24]
    return f"{REQUEST_ID_PREFIX}{safe or 'request'}_{time.time_ns()}_{_nonce()}"


def new_watch_id(*, account="", bvid="", part=1) -> str:
    """生成一次真实观看的 watch_id（唯一、带时间戳，显式重看时重新生成）。"""
    return f"{WATCH_ID_PREFIX}{time.time_ns()}_{_nonce()}"


def new_attempt_id(watch_id="", kind="watch") -> str:
    safe = "".join(ch for ch in str(kind or "watch").lower() if ch.isalnum() or ch in "_-")[:24]
    return f"{ATTEMPT_ID_PREFIX}{safe or 'watch'}_{time.time_ns()}_{_nonce()}"


def is_watch_id(value) -> bool:
    text = str(value or "").strip()
    return text.startswith(WATCH_ID_PREFIX) or text.startswith("watch_")


def is_request_id(value) -> bool:
    return str(value or "").strip().startswith(REQUEST_ID_PREFIX)


def is_attempt_id(value) -> bool:
    return str(value or "").strip().startswith(ATTEMPT_ID_PREFIX)


def watch_account_from_plugin(plugin) -> str:
    """当前执行观看的 B站 账号（Bot 自己的 UID）；拿不到用 default。"""
    try:
        config = getattr(plugin, "config", {}) or {}
        value = config.get("DEDE_USER_ID", "")
    except Exception:
        value = ""
    return normalize_account(value)


def entry_watch_id(entry) -> str:
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("watch_id") or "").strip()


def entry_attempt_id(entry) -> str:
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("attempt_id") or entry.get("last_attempt_id") or "").strip()


def entry_part(entry) -> int:
    if not isinstance(entry, dict):
        return 1
    return normalize_part(entry.get("part", 1))


def entry_account(entry) -> str:
    if not isinstance(entry, dict):
        return "default"
    return normalize_account(entry.get("account") or entry.get("account_id") or "")


def _legacy_digest(time_text, bvid, source, title) -> str:
    material = "\x1f".join(str(v or "") for v in (time_text, bvid, source, title))
    return hashlib.sha1(material.encode("utf-8")).hexdigest()[:16]


def legacy_watch_id(entry) -> str:
    """为唯一可判定的旧记录计算一个确定性的只读 watch_id（不写回数据）。"""
    if not isinstance(entry, dict):
        return ""
    bvid = normalize_bvid(entry.get("bvid"))
    time_text = str(entry.get("time") or "")
    digest = _legacy_digest(
        time_text, bvid, entry.get("source") or "", entry.get("title") or ""
    )
    return f"{LEGACY_ID_PREFIX}{digest}"


def build_watch_migration_map(entries) -> dict:
    """只读迁移映射：给没有 watch_id 的旧记录生成清单，不修改入参。

    同一 (time, bvid) 出现多次时无法唯一判定是哪一次观看——这类记录不分配
    新编号，标 ``ambiguous=True`` 且保留「旧数据口径」。唯一可判定的记录给出
    确定性的 ``legacy:<hash>`` 建议编号（仅作映射，不自动写回）。
    """
    rows = [e for e in (entries if isinstance(entries, list) else []) if isinstance(e, dict)]
    grouped: dict[tuple[str, str], int] = {}
    for entry in rows:
        key = (str(entry.get("time") or ""), normalize_bvid(entry.get("bvid")))
        grouped[key] = grouped.get(key, 0) + 1
    items = []
    missing = 0
    ambiguous = 0
    for index, entry in enumerate(rows):
        current = str(entry.get("watch_id") or "").strip()
        time_text = str(entry.get("time") or "")
        bvid = normalize_bvid(entry.get("bvid"))
        if current:
            items.append({
                "index": index, "time": time_text, "bvid": bvid,
                "watch_id": current, "legacy": False, "ambiguous": False,
                "proposed_watch_id": "", "reason": "已有 watch_id",
            })
            continue
        missing += 1
        duplicated = grouped.get((time_text, bvid), 0) > 1
        if duplicated:
            ambiguous += 1
            items.append({
                "index": index, "time": time_text, "bvid": bvid,
                "watch_id": "", "legacy": True, "ambiguous": True,
                "proposed_watch_id": "",
                "reason": "同一时间同一 BV 有多条旧记录，无法唯一判定；保留旧数据口径",
            })
            continue
        items.append({
            "index": index, "time": time_text, "bvid": bvid,
            "watch_id": "", "legacy": True, "ambiguous": False,
            "proposed_watch_id": legacy_watch_id(entry),
            "reason": "无 watch_id 的唯一旧记录，可映射为 legacy 编号（只读建议）",
        })
    return {
        "read_only": True,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total": len(rows),
        "missing_watch_id": missing,
        "ambiguous": ambiguous,
        "items": items,
    }
