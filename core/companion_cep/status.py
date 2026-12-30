"""P-03 只读联动状态：白名单 DTO、固定能力目录、六态投影与进程内限流。

本模块是纯投影：输入只有客户端维护的白名单状态（``ProjectionState``，不含 token、
目标 ID 或宿主原始响应）与本地开关，输出新的 dict；不调用任何宿主方法、不写文件。
"""
from __future__ import annotations

import copy
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

#: 宿主回执新鲜期（秒）。到点即视为陈旧，不得继续当当前事实。
HOST_ACK_TTL = 30.0

#: 宿主公开产品常量（companion_v2/product/__init__.py:5），不是插件显示名。
HOST_PRODUCT_ID = "private_companion.v2"

#: 宿主公开元数据版本只透传这种形状；取不到就是 null。
HOST_VERSION_RE = re.compile(r"^[0-9A-Za-z._+-]{1,32}$")

#: 本地配置键（必须与 _conf_schema.json 真实键一致）。
CONFIG_KEY_PUSH = "CEP_LINK_ENABLE"
CONFIG_KEY_ROLE_ACTIVITY_WRITE = "CEP_ROLE_ACTIVITY_WRITE_ENABLE"
CONFIG_KEY_ROUTINE = "CEP_ROUTINE_ENABLE"

STATES = frozenset({"enabled", "disabled", "pending", "needs_auth", "unsupported", "unavailable"})
EVIDENCES = frozenset({"host_ack", "local_only"})

PUSH_CAPABILITY = "proactive.signal"
ROLE_ACTIVITY_WRITE_CAPABILITY = "role_activities.write"
ROUTINE_REGISTER_CAPABILITY = "routine.register"
ROUTINE_EXECUTE_CAPABILITY = "routine.execute"

#: P-03 §4 固定目录（顺序不可变；只允许这 10 项，F1/F2 不进入本 DTO）。
CATALOG: tuple[dict[str, str], ...] = (
    {
        "id": "proactive.signal",
        "title": "主动分享候选（仅入队）",
        "description": "只提交客观候选给宿主统一门控与入队；不代表已发送。",
    },
    {
        "id": "role_identity.read",
        "title": "公开角色身份（只读）",
        "description": "可选只读公开角色名；不继承人设或私聊。",
    },
    {
        "id": "role_context.read",
        "title": "角色状态（只读）",
        "description": "可选隐私安全摘要；首版不启用。",
    },
    {
        "id": "external_state.write",
        "title": "短期外部状态（写）",
        "description": "可选窗口短期状态；本计划不排期。",
    },
    {
        "id": "external_state.read",
        "title": "短期外部状态（读）",
        "description": "可选状态读取；本计划不排期。",
    },
    {
        "id": "memory.sync",
        "title": "长期记忆同步（预留）",
        "description": "首版不申请；授权门禁不等于写入成功，旧桥记忆不冒充。",
    },
    {
        "id": "role_activities.read",
        "title": "角色活动元数据（只读）",
        "description": "可选读取宿主已有活动；首版不启用。",
    },
    {
        "id": "proactive.ability",
        "title": "声明式主动能力（pull）",
        "description": "需宿主账号授予，窗口授权不能授予；首版只走 push。",
    },
    {
        "id": "activity_lease.manage",
        "title": "共同活动租约（陪同避让）",
        "description": "7.6.7 窗口授权不可用；首版不申请、不创建租约。",
    },
    {
        "id": "afterglow.record",
        "title": "事件余韵",
        "description": "首版默认关；7.6.7 窗口授权拿不到，不证明送达，不替代长期经历。",
    },
)
CATALOG_IDS = tuple(item["id"] for item in CATALOG)
_CATALOG_ID_SET = frozenset(CATALOG_IDS)

#: 固定非绿行（首版未实现 / 明确不纳入）。值为 (state, evidence, reason)。
STATIC_CAPABILITY_ROWS: dict[str, tuple[str, str, str]] = {
    "role_identity.read": ("disabled", "local_only", "not_implemented"),
    "role_context.read": ("disabled", "local_only", "not_requested"),
    "external_state.write": ("disabled", "local_only", "not_implemented"),
    "external_state.read": ("disabled", "local_only", "not_implemented"),
    "memory.sync": ("disabled", "local_only", "not_requested"),
    "role_activities.read": ("disabled", "local_only", "not_requested"),
    "proactive.ability": ("unsupported", "local_only", "requires_host_granted_accounts"),
    "activity_lease.manage": ("unsupported", "local_only", "window_capability_unavailable"),
    "afterglow.record": ("disabled", "local_only", "first_version_off"),
}

#: 协议/能力中止类协商码：新鲜宿主响应证明 CEP v2 不可用。
PROTOCOL_FAILURE_CODES = frozenset({
    "cep_version_missing",
    "cep_version_unsupported",
    "missing_primitives",
    "missing_capabilities",
    "invalid_capabilities",
    "invalid_client_versions",
    "invalid_required_primitives",
    "invalid_required_capabilities",
    "protocol_not_supported",
})
HOST_UNAVAILABLE_REASONS = frozenset({
    "host_not_found", "api_version_mismatch", "host_timeout", "lifecycle_stopped",
})
_FIXED_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True)
class ProjectionState:
    """客户端公开状态的白名单快照（不含 token、authorization_version、目标 ID）。"""

    checked: bool = False
    host_state: str = "unavailable"  # connected | incompatible | unavailable
    host_reason: str = "awaiting_host_ack"
    host_version: str | None = None
    cep_v2: bool = False
    host_ack_at: float | None = None
    push_advertised: bool = False
    submit_method: bool = False
    registered: bool = False
    registration_error: str = ""
    auth_state: str = "pending"  # pending | authorized | needs_auth
    auth_reason: str = ""
    auth_scopes: tuple[str, ...] = ()
    f1_advertised: bool = False
    f1_method: bool = False
    f2_advertised: bool = False
    f2_methods: bool = False
    f2_registered: bool = False
    f2_reason: str = ""


def fixed_code(value: Any, default: str = "unknown_error") -> str:
    """把任何来源的码折成固定小写蛇形码，不透传原文。"""
    text = str(value or "").strip().lower()
    return text if _FIXED_CODE_RE.fullmatch(text) else default


def format_utc(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(capability_id: str, state: str, evidence: str, reason: str,
         config_key: str | None = None) -> dict[str, Any]:
    meta = next(item for item in CATALOG if item["id"] == capability_id)
    assert state in STATES and evidence in EVIDENCES
    # 契约禁止的组合在这里直接兜住，投影代码写错也不会输出假绿。
    if state in {"enabled", "needs_auth"}:
        evidence = "host_ack"
    if state in {"disabled", "pending"}:
        evidence = "local_only"
    if state == "enabled":
        reason = ""
    return {
        "id": capability_id,
        "title": meta["title"],
        "state": state,
        "evidence": evidence,
        "reason": str(reason or ""),
        "config_key": config_key,
        "description": meta["description"],
    }


def _certify(state: str, evidence: str, reason: str) -> tuple[str, str, str]:
    """再次兜底“无假绿灯”：只有 enabled+host_ack 能绿；禁止组合归一化。"""
    if state == "enabled" and evidence != "host_ack":
        return "pending", "local_only", reason or "awaiting_host_ack"
    if state == "needs_auth" and evidence != "host_ack":
        return "unavailable", "local_only", reason or "needs_auth_unconfirmed"
    if state == "disabled" and evidence == "host_ack":
        evidence = "local_only"
    if state == "pending" and evidence == "host_ack":
        evidence = "local_only"
    return state, evidence, reason


def _host_fresh(state: ProjectionState, now: float) -> bool:
    if state.host_ack_at is None:
        return False
    age = float(now) - float(state.host_ack_at)
    return 0.0 <= age < HOST_ACK_TTL


def _clean_version(value: Any) -> str | None:
    if isinstance(value, str) and HOST_VERSION_RE.fullmatch(value):
        return value
    return None


def _push_row(state: ProjectionState, *, now: float, local_enabled: bool) -> dict[str, Any]:
    config_key = CONFIG_KEY_PUSH
    if not local_enabled:
        return _row(PUSH_CAPABILITY, "disabled", "local_only", "local_switch_off", config_key)
    if not state.checked:
        return _row(PUSH_CAPABILITY, "pending", "local_only", "awaiting_host_ack", config_key)
    fresh = _host_fresh(state, now)
    if state.host_state == "connected":
        if not fresh:
            return _row(PUSH_CAPABILITY, "pending", "local_only", "host_ack_stale", config_key)
        if not state.push_advertised:
            return _row(PUSH_CAPABILITY, "unsupported", "host_ack", "capability_not_advertised", config_key)
        if not state.submit_method:
            return _row(PUSH_CAPABILITY, "unsupported", "host_ack", "method_missing", config_key)
        if state.registration_error:
            return _row(PUSH_CAPABILITY, "needs_auth", "host_ack", state.registration_error, config_key)
        if not state.registered:
            return _row(PUSH_CAPABILITY, "pending", "local_only", "handshake_in_progress", config_key)
        if state.auth_state == "needs_auth":
            return _row(PUSH_CAPABILITY, "needs_auth", "host_ack",
                        state.auth_reason or "account_not_authorized", config_key)
        if state.auth_state == "authorized":
            if PUSH_CAPABILITY in state.auth_scopes:
                return _row(PUSH_CAPABILITY, "enabled", "host_ack", "", config_key)
            return _row(PUSH_CAPABILITY, "needs_auth", "host_ack", "capability_denied", config_key)
        return _row(PUSH_CAPABILITY, "pending", "local_only", "handshake_in_progress", config_key)
    if state.host_state == "incompatible":
        if state.host_reason == "api_version_mismatch":
            return _row(PUSH_CAPABILITY, "unavailable", "local_only", "api_version_mismatch", config_key)
        if fresh:
            return _row(PUSH_CAPABILITY, "unsupported", "host_ack", "protocol_not_supported", config_key)
        return _row(PUSH_CAPABILITY, "pending", "local_only", "host_ack_stale", config_key)
    reason = state.host_reason if state.host_reason in HOST_UNAVAILABLE_REASONS else "host_not_found"
    return _row(PUSH_CAPABILITY, "unavailable", "local_only", reason, config_key)


def _host_view(state: ProjectionState, *, now: float, local_enabled: bool) -> dict[str, Any]:
    if not local_enabled or not state.checked:
        return {"id": None, "version": None, "state": "unavailable"}
    fresh = _host_fresh(state, now)
    if state.host_state == "connected" and fresh:
        return {
            "id": HOST_PRODUCT_ID,
            "version": _clean_version(state.host_version),
            "state": "connected",
        }
    if state.host_state == "incompatible":
        return {"id": None, "version": None, "state": "incompatible"}
    return {"id": None, "version": None, "state": "unavailable"}


def _authorization_view(state: ProjectionState, *, now: float, local_enabled: bool) -> dict[str, Any]:
    empty = {"windows": None, "scopes": [], "expires_at": None}
    if not local_enabled:
        return {"state": "unavailable", **empty}
    if not state.checked:
        # 本地刚开闸、尚未握手：授权只能是「待确认」，不是已拒绝也不是不可用。
        return {"state": "pending", **empty}
    if state.host_state != "connected":
        return {"state": "unavailable", **empty}
    if not _host_fresh(state, now):
        return {"state": "pending", **empty}
    if state.registration_error:
        return {"state": "needs_auth", "windows": 0, "scopes": [], "expires_at": None}
    if not state.registered:
        return {"state": "pending", **empty}
    if state.auth_state == "authorized":
        scopes = sorted({cap for cap in state.auth_scopes if cap in _CATALOG_ID_SET})
        return {"state": "authorized", "windows": 1, "scopes": scopes, "expires_at": None}
    if state.auth_state == "needs_auth":
        return {"state": "needs_auth", "windows": 0, "scopes": [], "expires_at": None}
    return {"state": "pending", **empty}


def build_status_dto(state: ProjectionState | None, *, now: float, local_enabled: bool) -> dict[str, Any]:
    """把白名单状态投影成 P-03 DTO。``state=None`` 等价于尚未握手的空快照。"""
    state = state if isinstance(state, ProjectionState) else ProjectionState()
    local_enabled = bool(local_enabled)
    push = _push_row(state, now=now, local_enabled=local_enabled)
    rows: list[dict[str, Any]] = []
    for meta in CATALOG:
        cid = meta["id"]
        if cid == PUSH_CAPABILITY:
            rows.append(copy.deepcopy(push))
        else:
            st, ev, reason = _certify(*STATIC_CAPABILITY_ROWS[cid])
            rows.append(_row(cid, st, ev, reason, None))
    dto = {
        "ok": True,
        "checked_at": format_utc(now),
        "host": _host_view(state, now=now, local_enabled=local_enabled),
        "authorization": _authorization_view(state, now=now, local_enabled=local_enabled),
        "role": {"id": None, "name": None},
        "capabilities": rows,
    }
    validate_dto(dto)
    return dto


def validate_dto(dto: Mapping[str, Any]) -> None:
    """封闭对象/枚举/禁配组合自检；投影自身出错时让调用方转 503，不输出半截假绿。"""
    if set(dto) != {"ok", "checked_at", "host", "authorization", "role", "capabilities"}:
        raise ValueError("companion status dto keys mismatch")
    if set(dto["host"]) != {"id", "version", "state"}:
        raise ValueError("companion status host keys mismatch")
    if set(dto["authorization"]) != {"state", "windows", "scopes", "expires_at"}:
        raise ValueError("companion status authorization keys mismatch")
    if set(dto["role"]) != {"id", "name"}:
        raise ValueError("companion status role keys mismatch")
    caps = dto["capabilities"]
    if not isinstance(caps, list) or [row.get("id") for row in caps] != list(CATALOG_IDS):
        raise ValueError("companion status catalog mismatch")
    for row in caps:
        if set(row) != {"id", "title", "state", "evidence", "reason", "config_key", "description"}:
            raise ValueError("companion status capability keys mismatch")
        state, evidence = row["state"], row["evidence"]
        if state not in STATES or evidence not in EVIDENCES:
            raise ValueError("companion status enum mismatch")
        if (state, evidence) in {
            ("enabled", "local_only"), ("needs_auth", "local_only"),
            ("disabled", "host_ack"), ("pending", "host_ack"),
        }:
            raise ValueError("companion status forbidden combination")
        if len(row["title"]) > 40 or len(row["description"]) > 240:
            raise ValueError("companion status text budget exceeded")
        if not isinstance(row["reason"], str):
            raise ValueError("companion status reason type mismatch")
        if state == "enabled" and row["reason"] != "":
            raise ValueError("companion status enabled reason must be empty")


#: 内部诊断用（不进 P-03 DTO）：F1 / F2 的真实状态。
def feature_view(state: ProjectionState, *, now: float, local_enabled: bool, feature: str,
                 feature_enabled: bool, registered: bool = False) -> dict[str, str]:
    feature = feature if feature in {"f1", "f2"} else "f1"
    config_key = CONFIG_KEY_ROLE_ACTIVITY_WRITE if feature == "f1" else CONFIG_KEY_ROUTINE
    if not local_enabled or not feature_enabled:
        return {"state": "disabled", "evidence": "local_only", "reason": "local_switch_off",
                "config_key": config_key}
    if not state.checked:
        return {"state": "pending", "evidence": "local_only", "reason": "awaiting_host_ack",
                "config_key": config_key}
    fresh = _host_fresh(state, now)
    if state.host_state == "connected":
        if not fresh:
            return {"state": "pending", "evidence": "local_only", "reason": "host_ack_stale",
                    "config_key": config_key}
        if feature == "f1":
            if not state.f1_advertised:
                return {"state": "unsupported", "evidence": "host_ack",
                        "reason": "capability_not_advertised", "config_key": config_key}
            if not state.f1_method:
                return {"state": "unsupported", "evidence": "host_ack", "reason": "method_missing",
                        "config_key": config_key}
        else:
            if not state.f2_advertised:
                return {"state": "unsupported", "evidence": "host_ack",
                        "reason": "capability_not_advertised", "config_key": config_key}
            if not state.f2_methods:
                return {"state": "unsupported", "evidence": "host_ack", "reason": "method_missing",
                        "config_key": config_key}
        if state.registration_error:
            return {"state": "needs_auth", "evidence": "host_ack",
                    "reason": state.registration_error, "config_key": config_key}
        if not state.registered:
            return {"state": "pending", "evidence": "local_only", "reason": "handshake_in_progress",
                    "config_key": config_key}
        if feature == "f1":
            if state.auth_state == "needs_auth":
                return {"state": "needs_auth", "evidence": "host_ack",
                        "reason": state.auth_reason or "account_not_authorized", "config_key": config_key}
            if state.auth_state == "authorized":
                if ROLE_ACTIVITY_WRITE_CAPABILITY in state.auth_scopes:
                    return {"state": "enabled", "evidence": "host_ack", "reason": "",
                            "config_key": config_key}
                return {"state": "needs_auth", "evidence": "host_ack", "reason": "capability_denied",
                        "config_key": config_key}
            return {"state": "pending", "evidence": "local_only", "reason": "handshake_in_progress",
                    "config_key": config_key}
        # F2 登记是宿主级能力，不需要窗口授权；能否执行另看 routine.execute 回执。
        if state.f2_registered:
            return {"state": "enabled", "evidence": "host_ack", "reason": "", "config_key": config_key}
        if state.f2_reason:
            return {"state": "needs_auth", "evidence": "host_ack", "reason": state.f2_reason,
                    "config_key": config_key}
        return {"state": "pending", "evidence": "local_only", "reason": "awaiting_host_ack",
                "config_key": config_key}
    if state.host_state == "incompatible":
        if state.host_reason == "api_version_mismatch":
            return {"state": "unavailable", "evidence": "local_only",
                    "reason": "api_version_mismatch", "config_key": config_key}
        if fresh:
            return {"state": "unsupported", "evidence": "host_ack", "reason": "protocol_not_supported",
                    "config_key": config_key}
        return {"state": "pending", "evidence": "local_only", "reason": "host_ack_stale",
                "config_key": config_key}
    reason = state.host_reason if state.host_reason in HOST_UNAVAILABLE_REASONS else "host_not_found"
    return {"state": "unavailable", "evidence": "local_only", "reason": reason, "config_key": config_key}


class TokenBucketLimiter:
    """进程内每主体令牌桶：容量 10，补充 0.5 个/秒（30 次/分钟）。

    主体键只由调用方传入（宿主注入的 dashboard 用户名），不信任 query/IP 头。
    桶表有界：超过 ``max_keys`` 先回收空闲超过 ``idle_ttl`` 的桶，再按最久未用淘汰。
    """

    def __init__(self, *, capacity: int = 10, refill_per_second: float = 0.5,
                 max_keys: int = 1024, idle_ttl: float = 600.0,
                 clock: Callable[[], float] | None = None) -> None:
        self.capacity = max(1, int(capacity))
        self.refill_per_second = max(1e-6, float(refill_per_second))
        self.max_keys = max(1, int(max_keys))
        self.idle_ttl = float(idle_ttl)
        self._clock = clock or time.monotonic
        self._buckets: "OrderedDict[str, tuple[float, float]]" = OrderedDict()

    def _prune(self, now: float) -> None:
        # 空闲回收（只在表大时做，避免每次请求全表扫描）。
        if len(self._buckets) >= self.max_keys:
            stale = [key for key, (_tokens, updated) in self._buckets.items()
                     if now - updated > self.idle_ttl]
            for key in stale:
                self._buckets.pop(key, None)
        while len(self._buckets) >= self.max_keys:
            self._buckets.popitem(last=False)

    def consume(self, subject: Any, *, now: float | None = None) -> tuple[bool, int]:
        """消费 1 个令牌。返回 ``(allowed, retry_after_seconds)``；被拒不改变快照。"""
        now_ts = float(self._clock() if now is None else now)
        key = str(subject if subject is not None else "")
        bucket = self._buckets.get(key)
        if bucket is None and len(self._buckets) >= self.max_keys:
            self._prune(now_ts)
        if bucket is None:
            tokens, updated = float(self.capacity), now_ts
        else:
            tokens, updated = bucket
            elapsed = max(0.0, now_ts - updated)
            tokens = min(float(self.capacity), tokens + elapsed * self.refill_per_second)
        if tokens >= 1.0:
            self._buckets[key] = (tokens - 1.0, now_ts)
            self._buckets.move_to_end(key)
            return True, 0
        self._buckets[key] = (tokens, now_ts)
        self._buckets.move_to_end(key)
        self._prune(now_ts)
        wait = (1.0 - tokens) / self.refill_per_second
        return False, max(1, int(math.ceil(wait)))

    def __len__(self) -> int:
        return len(self._buckets)
