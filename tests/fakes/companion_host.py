"""陪伴端 CEP v2 扩展门面的内存替身（测试用，不联网、不依赖真实插件）。

行为按陪伴端 7.6.7（``origin/main@72384a1a``）的
``astrbot_host/integration_registry.py`` / ``extension_access.py`` /
``extension_bus.py`` / ``companion_v2/diagnostics/extension_readonly.py`` 校准：

- ``capabilities()`` / ``negotiate_cep(...)``：镜像真实产品/协议/能力字段与错误码；
- ``register_extension(...)`` → ``extension_token``：未知能力抛 ``ValueError``；
  ``plugin=self`` 时校验活跃 Star 与 ``plugin_id``；带当前 token 再注册会轮换新
  token（旧 token 随即失效）；调用方自报账号范围会被
  ``PermissionError("host_account_grant_required")`` 拒绝；
- ``grant_window(...)`` / ``revoke_windows(...)`` / ``rebind_window(...)``：管理员在
  陪伴小屋按私聊窗口保存授权的**宿主侧布置助手**，不是生产 API。窗口行持久保存，
  可多窗；每次保存换 ``authorization_version``；保存空能力等于全撤销（行保留但
  不再匹配）；``afterglow.record`` 不在 7.6.7 的窗口能力清单里；
- ``get_extension_target(...)``：用 token + 原目标身份取当前授权回执与版本；
- ``submit_proactive_signal(...)``：主机入队契约（截断/净化/幂等/去重/错误形状）；
- ``get_proactive_contact_status(...)``：先做 CEP v2 目标/凭证/能力/窗口版本鉴权，
  再按目标窗口范围读状态；成功形状无伪造的 ``ok`` 键；
- ``unregister_extension(...)``、``set_extension_enabled(...)``、``reload()`` /
  ``reload_host(full=...)``、``stop()`` / ``close()``：凭证轮换、停用与代际语义；
- ``record_external_afterglow(...)`` / ``recent_external_afterglows(...)``：只保留
  “窗口模式拿不到该能力”的负向真值，不伪造正例。

与真实宿主对齐的几个「坑」：
- 窗口数据面必须带当次的 ``authorization_version``；带错/旧/非空版本而失配，或
  授权已被全撤销，返回 ``authorization_changed``；完全不带版本且没有任何匹配行
  才是 ``account_not_authorized``；未声明能力是 ``capability_denied``；
- 窗口模式要求真实注册 ``plugin=self`` 且活跃（否则 ``host_account_grant_required`` /
  ``unregistered_extension``）；
- ``user_explicit`` 一律被拒（``forbidden_privilege_claim``）；超长 summary 被折叠
  空白并截到 500，不是拒绝；``facts`` / ``media_ref`` 按真实上限净化；
- 缺 token 返回 ``extension_credential_required``，错 token 是
  ``extension_credential_mismatch``，未注册/停用/失活是 ``unregistered_extension``，
  host/bus 停止是 ``lifecycle_stopped``；先查活跃注册再验 token；
- 真实宿主还会做睡眠、免打扰、日限、忙碌等统一门控；本替身**不模拟**这些门控，
  入队成功只表示通过校验，不能证明真实可送达。

它**不是**协议真源：真接口以目标版本的源码与文档为准。

``ForkCompanionHost`` 是同一门面在 ``feat/cep-extension-life@aa17aec2`` 的超集：
额外声明并实现 F1 ``record_video_watch``（``role_activities.write``）与 F2
``routine.register`` / ``unregister_routine`` / ``list_routines``（含窗口能力
``routine.execute``）。默认 ``FakeCompanionHost`` 不声明、不实现这些能力。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import inspect
import json
import math
import re
import secrets
import time
from typing import Any
from uuid import uuid4


#: 7.6.7 ``extension_access.WINDOW_CAPABILITIES``（原样抄录，2026-12-30 对基线核对）。
#: 注意：不含 ``afterglow.record``、``proactive.ability``、``activity_lease.manage``，
#: 也不含 worktree 里尚未落定的 ``role_activities.write``。
WINDOW_CAPABILITIES = frozenset({
    "external_state.write", "external_state.read", "role_identity.read",
    "room_state.sync", "media_moment.submit", "proactive.signal", "artifacts.read",
    "album.write", "device_context.read", "memory.sync", "role_context.read",
    "role_activities.read", "image.generate", "scene_chat.reply", "scene_chat.deliver",
})

#: 7.6.7 ``extension_bus.ALLOWED_EXTENSION_DATA_CAPABILITIES``（登记时只做名字白名单
#: 校验；真正能否使用还要看窗口授权）。不含 ``role_activities.write`` / ``routine.register``。
ALLOWED_EXTENSION_DATA_CAPABILITIES = frozenset({
    "artifacts.read", "image.generate", "scene_chat.reply", "scene_chat.deliver",
    "role_activities.read", "together.tools", "device_context.read", "proactive.signal",
    "external_state.write", "external_state.read", "activity_lease.manage",
    "afterglow.record", "proactive.ability", "room_state.sync", "media_moment.submit",
    "album.write", "role_identity.read", "memory.sync", "role_context.read",
})

#: 兼容旧引用；与真实白名单同一集合。
KNOWN_CAPABILITIES = ALLOWED_EXTENSION_DATA_CAPABILITIES

ALLOWED_URGENCIES = frozenset({"ambient", "timely"})
FORBIDDEN_URGENCIES = frozenset({"user_explicit"})

PROACTIVE_CONTACT_STATUS_SCHEMA = "companion.proactive-contact-status.v1"

_EXTENSION_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,119}$")
_CEP_VERSION_RE = re.compile(r"^cep\.v[0-9]+$")

_LEGACY_PRIMITIVES = (
    "context_providers",
    "event_bus",
    "gateway_extensions",
    "ui_cards",
    "mobile_game_providers",
    "media_resolvers",
    "mobile_actions",
    "mobile_extension_catalog",
    "mobile_event_push",
)
_CEP_V2_PRIMITIVES = _LEGACY_PRIMITIVES + (
    "register_rollback_extras",
    "context_provider_stability",
    "register_extension",
    "negotiate_cep",
    "record_external_album_image",
    "submit_extension_media_moment",
    "sync_room_state",
    "put_external_state",
    "begin_activity_lease",
    "record_external_afterglow",
    "read_extension_artifact",
    "get_device_context",
    "submit_proactive_signal",
    "register_proactive_ability",
    "get_role_public_identity",
)
_IMPLEMENTED_DOMAINS = (
    "conversation",
    "identity_relationships",
    "memory",
    "life_journal",
    "media_sources",
    "proactive_tasks",
    "capability_room",
    "diagnostics",
)

#: R:4624-4631 中映射到 ``denied`` 分支的错误码。注意 7.6.7 的
#: ``unavailable_proactive_contact_status`` 只接受 pending/delivered/skipped/failed/
#: not_found/unavailable，传入的 ``denied`` 会被归一化成 ``unavailable``；具体码仍
#: 由 ``reason`` 与 ``error`` 两个字段携带。本替身照源码真实输出实现。
_DENIED_STATUS_CODES = frozenset({
    "unregistered_extension",
    "extension_credential_required",
    "extension_credential_mismatch",
    "capability_denied",
    "account_not_authorized",
})
_UNAVAILABLE_STATUSES = frozenset({"pending", "delivered", "skipped", "failed", "not_found", "unavailable"})

#: 确定性故障注入（ERR-01/02）：仅支持这些方法和模式。
#: raise_before / timeout 在状态变更前抛错；raise_after / timeout_after 在执行完成、
#: 响应返回前抛错（例如 submit 已入队记账后丢响应，调用方只能记为 unknown）。
_FAULT_MODES = frozenset({"raise_before", "raise_after", "timeout", "timeout_after"})
_FAULTABLE_METHODS = frozenset({
    "capabilities", "negotiate_cep", "register_extension",
    "submit_proactive_signal", "get_proactive_contact_status",
})


def _clean_text(value: Any, limit: int = 240) -> str:
    """B:261-264：折叠空白（NUL 视作空白）后截断；非字符串为空。"""
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\x00", " ").split())[:limit]


def _sanitize_json_value(value: Any, *, depth: int = 0, max_depth: int = 3, max_str: int = 200) -> Any:
    """B:354-384：逐值净化，超深/非有限数为 None，映射最多 24 键、列表最多 16 项。"""
    if depth > max_depth or value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _clean_text(value, max_str)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            if len(out) >= 24:
                break
            key = _clean_text(str(raw_k or ""), 64)
            if not key:
                continue
            cleaned = _sanitize_json_value(
                raw_v, depth=depth + 1, max_depth=max_depth, max_str=max_str
            )
            if cleaned is not None:
                out[key] = cleaned
        return out
    if isinstance(value, (list, tuple)):
        items = []
        for item in value[:16]:
            cleaned = _sanitize_json_value(
                item, depth=depth + 1, max_depth=max_depth, max_str=max_str
            )
            if cleaned is not None:
                items.append(cleaned)
        return items
    return _clean_text(str(value), max_str)


def _sanitize_bounded_mapping(
    raw: Any,
    *,
    max_keys: int = 24,
    max_depth: int = 3,
    max_str: int = 200,
    max_bytes: int = 2048,
) -> dict[str, Any]:
    """B:387-415：有界映射净化；超字节预算即停止接收后续键（不报错）。"""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Any] = {}
    for raw_k, raw_v in raw.items():
        if len(out) >= max_keys:
            break
        key = _clean_text(str(raw_k or ""), 64)
        if not key:
            continue
        cleaned = _sanitize_json_value(raw_v, depth=1, max_depth=max_depth, max_str=max_str)
        if cleaned in (None, "", [], {}):
            continue
        candidate = {**out, key: cleaned}
        try:
            encoded = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            continue
        if len(encoded.encode("utf-8")) > max_bytes:
            break
        out[key] = cleaned
    return out


def _digest(value: Any) -> str:
    """与 ``companion_v2.execution.models.digest`` 对 JSON 值的编码一致。"""
    encoded = json.dumps(
        value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _clean_cep_v2_id(value: Any, *, max_len: int = 160) -> tuple[str, bool]:
    """R:1024-1034：空/空白视为省略；非字符串、过长或含控制字符为非法。"""
    if value is None or value == "":
        return "", True
    if not isinstance(value, str):
        return "", False
    text = value.strip()
    if not text:
        return "", True
    if len(text) > max_len or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return "", False
    return text, True


def _valid_token(value: Any, *, max_len: int = 160) -> str:
    """diagnostics/extension_readonly.py:_valid_token。"""
    if type(value) is not str:
        return ""
    text = value.strip()
    if not text or len(text) > max_len or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return ""
    return text


def _bounded_id(value: Any) -> bool:
    """A:137-139 ``_bounded``：非空、≤160、无首尾空白、无控制字符的 str。"""
    return (
        type(value) is str
        and 0 < len(value) <= 160
        and value.strip() == value
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    )


def _origin_key(user_id: str, role_id: str, window_id: str, account_id: str = "") -> str:
    """替身给每个私聊窗口身份分配的稳定、不可读路由键（近似真实 context.key）。"""
    return "fake-window:" + _digest([user_id, role_id, window_id, account_id])[:32]


@dataclass
class _Registration:
    extension_id: str
    token: str
    capabilities: frozenset
    plugin: Any = None
    plugin_id: str = ""
    enabled: bool = True
    is_active: Any = None


@dataclass
class _WindowGrant:
    extension_id: str
    user_id: str
    role_id: str = ""
    window_id: str = ""
    account_id: str = ""
    capabilities: frozenset = field(default_factory=frozenset)
    version: str = ""
    stale: bool = False


class FakeCompanionHost:
    """模拟陪伴端 ``extension_api``（金标准：PC 7.6.7 / origin-main 72384a1a）。"""

    #: 本替身默认是 7.6.7 的能力集；``ForkCompanionHost`` 才扩展 F1/F2。
    _window_capabilities = WINDOW_CAPABILITIES
    _allowed_capabilities = ALLOWED_EXTENSION_DATA_CAPABILITIES

    api_version = "companion.product.v1"
    product_id = "private_companion.v2"
    cep_version = "cep.v2"
    legacy_cep_version = "cep.v1"
    #: 兼容字段：真实宿主的 cep_protocol_version 仍是 v1；v2 看 cep_v2_version/protocols。
    cep_protocol_version = "cep.v1"
    cep_v2_version = "cep.v2"
    supported_cep_versions = ("cep.v1", "cep.v2")
    external_proactive_api_version = "companion.external-proactive.v1"
    external_state_api_version = "companion.external-state.v1"
    readonly_context_api_version = "companion.readonly-context.v1"
    memory_provider_api_version = "companion.external-memory.v1"
    game_session_api_version = "companion.game-session.v1"
    artifact_read_api_version = "companion.extension-artifact.v1"
    #: 只作测试辅助，不进入 ``capabilities()`` DTO（真实 DTO 无 host_version 键）。
    version = "7.6.7"

    def __init__(self, *, version: str = "7.6.7"):
        self.version = version
        self.generation = 1
        self.reload_count = 0
        self._stopped = False
        self._closed = False
        #: 模拟宿主已加载且活跃的 Star：plugin_id -> {plugin, activated}。
        self._stars: dict[str, dict] = {}
        self._registrations: dict[str, _Registration] = {}
        #: 管理员保存的持久窗口行：extension_id -> [行]。
        self._grants: dict[str, list[_WindowGrant]] = {}
        self._latest_grant: dict[str, _WindowGrant] = {}
        self._signals: list[dict] = []
        self._contacts: dict[str, dict] = {}
        #: (user_id, source_plugin, idempotency_key) -> (contact_id, expires_at)。
        self._idempotency: dict[tuple[str, str, str], tuple[str, float]] = {}
        self._scheduled: list[tuple[str, float]] = []
        self._consumed_signal_ids: set[str] = set()
        self._now = time.time()
        self.call_log: list[str] = []
        self._faults: dict[str, list[str]] = {}

    # ── 测试辅助：活跃 Star 与确定性时钟 ────────────────────────────────────
    def install_plugin(self, plugin_id: str, plugin: Any, *, activated: bool = True) -> Any:
        """模拟宿主加载活跃 Star；同 ID 再装会令旧实例不再活跃。"""
        self._stars[str(plugin_id)] = {"plugin": plugin, "activated": activated is True}
        return plugin

    def replace_plugin(self, plugin_id: str, plugin: Any, *, activated: bool = True) -> Any:
        """模拟 BiliBot 插件热重载后的新 Star 实例（宿主不重启）。"""
        return self.install_plugin(plugin_id, plugin, activated=activated)

    def set_plugin_activated(self, plugin_id: str, activated: bool) -> None:
        record = self._stars.get(str(plugin_id))
        if record is not None:
            record["activated"] = activated is True

    def remove_plugin(self, plugin_id: str) -> None:
        self._stars.pop(str(plugin_id), None)

    def _plugin_active(self, plugin_id: Any, plugin: Any) -> bool:
        if not plugin_id or plugin is None or self._stopped:
            return False
        record = self._stars.get(plugin_id)
        return (
            record is not None
            and record.get("activated") is True
            and record.get("plugin") is plugin
        )

    @staticmethod
    def _check_is_active(callback: Any) -> bool:
        """B:462-473：None 视为活跃；只认 ``is True``；异常/awaitable 视为不活跃。"""
        if callback is None:
            return True
        try:
            result = callback()
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                return False
            return result is True
        except Exception:
            return False

    @property
    def now(self) -> float:
        return self._now

    def advance_time(self, seconds: float) -> float:
        """推进替身时钟（秒），用于幂等/回执 TTL 与过期用例。"""
        self._now += float(seconds)
        return self._now

    def fail_next(self, method: str, mode: str = "raise_before") -> None:
        """对下一次 ``method`` 调用注入确定性故障（消费一次）。

        - ``raise_before`` / ``timeout``：状态变更前抛 ``RuntimeError`` / ``TimeoutError``；
        - ``raise_after`` / ``timeout_after``：操作执行完成后、返回前抛
          ``RuntimeError`` / ``TimeoutError``（响应丢失，宿主状态已改变）。
        """
        if method not in _FAULTABLE_METHODS:
            raise ValueError(f"method does not support fault injection: {method}")
        if mode not in _FAULT_MODES:
            raise ValueError(f"unsupported fault mode: {mode}")
        self._faults.setdefault(method, []).append(mode)

    def _fault_before(self, method: str) -> None:
        queue = self._faults.get(method)
        if not queue:
            return
        mode = queue[0]
        if mode in ("raise_before", "timeout"):
            queue.pop(0)
            if not queue:
                self._faults.pop(method, None)
            exc = TimeoutError if mode == "timeout" else RuntimeError
            raise exc(f"injected {mode} for {method}")

    def _fault_after(self, method: str) -> None:
        queue = self._faults.get(method)
        if not queue:
            return
        mode = queue[0]
        if mode in ("raise_after", "timeout_after"):
            queue.pop(0)
            if not queue:
                self._faults.pop(method, None)
            exc = TimeoutError if mode == "timeout_after" else RuntimeError
            raise exc(f"injected {mode} for {method}")

    # ── 发现 / 协商 ────────────────────────────────────────────────────────
    def capabilities(self) -> dict:
        """R:3399-3451 的真实键集合；无 ``host_version``。"""
        self._fault_before("capabilities")
        result = self._capabilities_dto()
        self._fault_after("capabilities")
        return result

    def _capabilities_dto(self) -> dict:
        protocols = {
            "cep": self.cep_version,
            "external_memory": self.memory_provider_api_version,
            "readonly_context": self.readonly_context_api_version,
            "external_state": self.external_state_api_version,
            "external_proactive": self.external_proactive_api_version,
            "game_session": self.game_session_api_version,
            "artifact_read": self.artifact_read_api_version,
        }
        return {
            "api_version": self.api_version,
            "product_id": self.product_id,
            "implemented_domains": list(_IMPLEMENTED_DOMAINS),
            "lifecycle_state": "stopped" if self._stopped else "ready",
            "cep_protocol_version": self.cep_protocol_version,
            "cep_v2_version": self.cep_v2_version,
            "supported_cep_versions": list(self.supported_cep_versions),
            "extension_data_capabilities": sorted(ALLOWED_EXTENSION_DATA_CAPABILITIES),
            **protocols,
            "protocols": dict(protocols),
            "cep_primitives": list(_LEGACY_PRIMITIVES),
            "cep_v2_primitives": list(_CEP_V2_PRIMITIVES),
        }

    def negotiate_cep(self, client_versions=("cep.v2", "cep.v1"), required_primitives=(),
                      required_capabilities=(), expected_api_version: str = "") -> dict:
        """B:3233-3411 协商逻辑的忠实移植（输入为当前宿主 capabilities）。"""
        self.call_log.append("negotiate_cep")
        self._fault_before("negotiate_cep")
        result = self._negotiate_cep_impl(
            client_versions, required_primitives, required_capabilities, expected_api_version
        )
        self._fault_after("negotiate_cep")
        return result

    def _negotiate_cep_impl(self, client_versions, required_primitives,
                            required_capabilities, expected_api_version) -> dict:
        host_capabilities = self.capabilities()

        def _fail(code: str, **extra: Any) -> dict:
            return {
                "ok": False,
                "negotiated_version": "",
                "error": code,
                "reason": code,
                **extra,
            }

        lifecycle = str(host_capabilities.get("lifecycle_state") or "").strip().lower()
        if lifecycle == "stopped":
            return _fail("lifecycle_stopped")
        if expected_api_version:
            host_api_ver = str(host_capabilities.get("api_version") or "").strip()
            if host_api_ver != str(expected_api_version).strip():
                return _fail("api_version_mismatch", host_api_version=host_api_ver)

        def _clean_version(raw: Any) -> str:
            if not isinstance(raw, str):
                return ""
            text = raw.strip().lower()
            return text if _CEP_VERSION_RE.fullmatch(text) else ""

        if isinstance(client_versions, str):
            raw_client_versions = [client_versions]
        elif isinstance(client_versions, (list, tuple)):
            raw_client_versions = list(client_versions)
        else:
            return _fail("invalid_client_versions")
        req_versions: list[str] = []
        for item in raw_client_versions:
            version = _clean_version(item)
            if not version:
                return _fail("invalid_client_versions")
            if version not in req_versions:
                req_versions.append(version)
        if not req_versions:
            return _fail("invalid_client_versions")

        legacy_proto = _clean_version(host_capabilities.get("cep_protocol_version"))
        legacy_catalog = _clean_version(host_capabilities.get("cep_version"))
        legacy_version = legacy_proto or legacy_catalog
        host_versions: list[str] = []

        def _add_host_ver(val: Any) -> None:
            cleaned = _clean_version(val)
            if cleaned and cleaned not in host_versions:
                host_versions.append(cleaned)

        if legacy_proto:
            _add_host_ver(legacy_proto)
        if legacy_catalog:
            _add_host_ver(legacy_catalog)
        has_v2_version_fields = False
        raw_supported = host_capabilities.get("supported_cep_versions")
        if isinstance(raw_supported, (list, tuple, set, frozenset)):
            for item in raw_supported:
                cleaned = _clean_version(item)
                if cleaned:
                    has_v2_version_fields = True
                    _add_host_ver(cleaned)
        for key in ("cep", "cep_v2_version"):
            cleaned = _clean_version(host_capabilities.get(key))
            if cleaned:
                has_v2_version_fields = True
                _add_host_ver(cleaned)
        protocols = host_capabilities.get("protocols")
        if isinstance(protocols, Mapping):
            cleaned = _clean_version(protocols.get("cep"))
            if cleaned:
                has_v2_version_fields = True
                _add_host_ver(cleaned)
        if not host_versions:
            return _fail("cep_version_missing", host_versions=[])

        chosen = next((v for v in req_versions if v in host_versions), "")
        if not chosen:
            return _fail(
                "cep_version_unsupported",
                legacy_version=legacy_version,
                host_versions=host_versions,
                using_legacy_fields=bool(legacy_version and not has_v2_version_fields),
            )

        def _clean_str_list(raw: Any, label: str) -> tuple[list[str] | None, str]:
            if raw is None or raw == ():
                return [], ""
            if isinstance(raw, str):
                items = [raw]
            elif isinstance(raw, (list, tuple, set, frozenset)):
                items = list(raw)
            else:
                return None, f"invalid_{label}"
            cleaned_list: list[str] = []
            for item in items:
                if not isinstance(item, str) or not item.strip():
                    return None, f"invalid_{label}"
                val = item.strip()
                if val not in cleaned_list:
                    cleaned_list.append(val)
            return cleaned_list, ""

        req_prims, prim_err = _clean_str_list(required_primitives, "required_primitives")
        if prim_err or req_prims is None:
            return _fail(prim_err or "invalid_required_primitives")
        if req_prims:
            raw_host_prims = host_capabilities.get("cep_primitives")
            if chosen == "cep.v2":
                raw_host_prims = host_capabilities.get("cep_v2_primitives", raw_host_prims)
            host_prims = (
                {str(p).strip() for p in raw_host_prims if isinstance(p, str) and p.strip()}
                if isinstance(raw_host_prims, (list, tuple, set, frozenset))
                else set()
            )
            missing_prims = [p for p in req_prims if p not in host_prims]
            if missing_prims:
                return _fail(
                    "missing_primitives",
                    negotiated_candidate=chosen,
                    legacy_version=legacy_version,
                    host_versions=host_versions,
                    missing_primitives=missing_prims,
                    using_legacy_fields=bool(legacy_version and not has_v2_version_fields),
                )

        req_caps, cap_err = _clean_str_list(required_capabilities, "required_capabilities")
        if cap_err or req_caps is None:
            return _fail(cap_err or "invalid_required_capabilities")
        if req_caps:
            raw_host_caps = (
                host_capabilities.get("extension_data_capabilities")
                if chosen == "cep.v2" else ()
            )
            host_caps = (
                {str(c).strip().lower() for c in raw_host_caps if isinstance(c, str) and c.strip()}
                if isinstance(raw_host_caps, (list, tuple, set, frozenset))
                else set()
            )
            missing_caps = [c for c in req_caps if c.lower() not in host_caps]
            if missing_caps:
                return _fail(
                    "missing_capabilities",
                    negotiated_candidate=chosen,
                    legacy_version=legacy_version,
                    host_versions=host_versions,
                    missing_capabilities=missing_caps,
                    using_legacy_fields=bool(legacy_version and not has_v2_version_fields),
                )

        return {
            "ok": True,
            "negotiated_version": chosen,
            "legacy_version": legacy_version,
            "host_versions": host_versions,
            "using_legacy_fields": bool(legacy_version and not has_v2_version_fields),
            "primitives_verified": req_prims,
            "capabilities_verified": [c.lower() for c in req_caps],
            "reason": "negotiated",
        }

    # ── 扩展登记 ───────────────────────────────────────────────────────────
    @staticmethod
    def _normalize_optional_id(value: Any, *, label: str, max_len: int = 160) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"{label} must be a string")
        text = value.strip()
        if not text:
            return ""
        if len(text) > max_len or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise ValueError(f"{label} contains invalid characters or exceeds {max_len} chars")
        return text

    def _normalize_capability_set(self, raw: Any) -> frozenset:
        if raw is None:
            return frozenset()
        if isinstance(raw, str):
            items = [raw]
        elif isinstance(raw, (list, tuple, set, frozenset)):
            items = list(raw)
        else:
            raise ValueError("capabilities must be a sequence or set of strings")
        out: set[str] = set()
        for item in items:
            if not isinstance(item, str):
                raise ValueError("capability must be a string")
            cleaned = item.strip().lower()
            if cleaned not in self._allowed_capabilities:
                raise ValueError(f"unsupported extension capability '{cleaned}'")
            out.add(cleaned)
        return frozenset(out)

    def register_extension(self, extension_id: str, *, capabilities=(), plugin=None,
                           plugin_id: str = "", enabled: bool = True, is_active=None,
                           extension_token: str = "", authorized_accounts=(),
                           authorized_roles=(), authorized_windows=(),
                           host_grant_authority=None) -> str:
        """返回扩展凭证；未知能力 ``ValueError``；带当前 token 再注册会轮换新 token。"""
        self.call_log.append("register_extension")
        self._fault_before("register_extension")
        if self._stopped:
            raise ValueError("extension host is stopped")
        if plugin is not None:
            if plugin_id != extension_id or not self._plugin_active(plugin_id, plugin):
                raise PermissionError("extension_instance_mismatch")
            # R:875-878：宿主换了 Star 但旧实例没收到 shutdown，先注销旧项。
            previous = self._registrations.get(extension_id)
            if previous is not None and previous.plugin is not plugin and previous.plugin is not None:
                self._registrations.pop(extension_id, None)
        if not isinstance(extension_id, str) or not _EXTENSION_ID_RE.fullmatch(extension_id.strip()):
            raise ValueError("extension_id must match ^[A-Za-z][A-Za-z0-9_.:-]{0,119}$")
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a bool")
        if is_active is not None and not callable(is_active):
            raise ValueError("is_active must be callable or None")
        clean_id = extension_id.strip()
        clean_plugin = self._normalize_optional_id(plugin_id, label="plugin_id", max_len=120) if plugin_id else ""
        caps = self._normalize_capability_set(capabilities)
        if authorized_accounts or authorized_roles or authorized_windows:
            # 替身不签发宿主账号范围；非空的账号/角色/窗口自报一律拒绝。
            raise PermissionError("host_account_grant_required")
        caller_token = extension_token.strip() if isinstance(extension_token, str) else ""
        if self._closed:
            raise ValueError("extension registry is closed")
        existing = self._registrations.get(clean_id)
        if existing is not None:
            if not (caller_token and caller_token.isascii()
                    and hmac.compare_digest(existing.token, caller_token)):
                raise PermissionError("extension_id_already_registered")
        token = f"ext:{clean_id}:{secrets.token_hex(24)}"
        stored_is_active = is_active
        if plugin is not None:
            user_callback = is_active
            pid, bound_plugin = plugin_id, plugin

            def stored_is_active(pid=pid, bound_plugin=bound_plugin, user_callback=user_callback):
                return (self._plugin_active(pid, bound_plugin)
                        and self._check_is_active(user_callback))

        self._registrations[clean_id] = _Registration(
            extension_id=clean_id, token=token, capabilities=caps,
            plugin=plugin, plugin_id=clean_plugin, enabled=enabled,
            is_active=stored_is_active,
        )
        self._fault_after("register_extension")
        return token

    def unregister_extension(self, token_or_id: str, *, extension_token: str = "",
                             host_grant_authority=None) -> bool:
        """B:2771-2797：raw token 直接注销；按 ID 需匹配凭据（缺 required、错 mismatch）。"""
        self.call_log.append("unregister_extension")
        if not isinstance(token_or_id, str) or not token_or_id:
            return False
        raw = token_or_id.strip()
        caller_token = extension_token.strip() if isinstance(extension_token, str) else ""
        for ext_id, reg in tuple(self._registrations.items()):
            if raw.isascii() and hmac.compare_digest(reg.token, raw):
                del self._registrations[ext_id]
                return True
        existing = self._registrations.get(raw)
        if existing is not None:
            if not caller_token:
                raise PermissionError("extension_credential_required")
            if not (caller_token.isascii() and hmac.compare_digest(existing.token, caller_token)):
                raise PermissionError("extension_credential_mismatch")
            del self._registrations[raw]
            return True
        return False

    def set_extension_enabled(self, extension_id: str, enabled: bool, *,
                              extension_token: str = "", host_grant_authority=None) -> bool:
        """R:936-949 / B:2799-2832：启停保留原 token；之后数据面按 active 判定。"""
        self.call_log.append("set_extension_enabled")
        if not isinstance(extension_id, str) or not extension_id.strip() or not isinstance(enabled, bool):
            return False
        clean_id = extension_id.strip()
        caller_token = extension_token.strip() if isinstance(extension_token, str) else ""
        existing = self._registrations.get(clean_id)
        if existing is None or self._closed:
            return False
        if not caller_token:
            raise PermissionError("extension_credential_required")
        if not (caller_token.isascii() and hmac.compare_digest(existing.token, caller_token)):
            raise PermissionError("extension_credential_mismatch")
        existing.enabled = enabled
        return True

    #: 总线层别名（真实门面名为 set_extension_enabled）。
    def set_enabled(self, extension_id: str, enabled: bool, **kwargs) -> bool:
        return self.set_extension_enabled(extension_id, enabled, **kwargs)

    def reload(self) -> None:
        """模拟 PC 陪伴宿主到新代：注册清空、内存幂等/信号/回执账本丢失；持久窗口行保留。"""
        self.reload_host(full=True)

    def reload_host(self, *, full: bool = True) -> None:
        """新宿主代际。``full=True`` 等价进程重启（清内存账本）；``False`` 保留账本仅清注册。"""
        self.reload_count += 1
        self.generation += 1
        self._registrations.clear()
        if full:
            self._signals.clear()
            self._contacts.clear()
            self._idempotency.clear()
            self._scheduled.clear()
            self._consumed_signal_ids.clear()

    def stop(self) -> None:
        """模拟宿主终止：``capabilities().lifecycle_state='stopped'``，数据面 lifecycle_stopped。"""
        self._stopped = True

    def close(self) -> None:
        """模拟宿主关闭：注册与内存信号账本清空，数据面/协商均为 stopped 语义。"""
        self._stopped = True
        self._closed = True
        self._registrations.clear()
        self._signals.clear()
        self._contacts.clear()
        self._idempotency.clear()
        self._scheduled.clear()
        self._consumed_signal_ids.clear()

    # ── 宿主侧授权（管理员在陪伴小屋按私聊窗口勾选；非生产 API） ─────────────
    def grant_window(self, extension_id: str, *, user_id: str, role_id: str = "",
                     window_id: str = "", capabilities=None, account_id: str = "") -> str:
        """管理员保存某私聊窗口的授权；返回新 authorization_version。

        仅作测试布置：可多窗，每窗一行；对同一身份再次保存换新版本；保存空能力等于
        全部撤销（行保留但不再匹配）。生产扩展没有本方法，只能走管理员小屋并读
        ``get_extension_target`` 回执。
        """
        self.call_log.append("grant_window")
        reg = self._registrations.get(extension_id)
        if reg is None:
            raise PermissionError("unregistered_extension")
        requested = set(reg.capabilities) & set(self._window_capabilities)
        if capabilities is None:
            caps = set(requested)
        else:
            try:
                raw_caps = list(capabilities)
            except TypeError as exc:
                raise ValueError("capabilities must be a sequence of strings") from exc
            caps = set()
            for cap in raw_caps:
                if not isinstance(cap, str):
                    raise ValueError("capability must be a string")
                caps.add(cap.strip().lower())
            if not caps <= requested:
                raise PermissionError("capability_denied")
        version = secrets.token_hex(16)
        identity = (str(user_id), str(role_id), str(window_id), str(account_id))
        rows = self._grants.setdefault(extension_id, [])
        for row in rows:
            if (row.user_id, row.role_id, row.window_id, row.account_id) == identity:
                row.capabilities = frozenset(caps)
                row.version = version
                row.stale = False
                latest = row
                break
        else:
            latest = _WindowGrant(
                extension_id=extension_id, user_id=identity[0], role_id=identity[1],
                window_id=identity[2], account_id=identity[3],
                capabilities=frozenset(caps), version=version,
            )
            rows.append(latest)
        self._latest_grant[extension_id] = latest
        return version

    def revoke_windows(self, extension_id: str) -> bool:
        """布置助手：把该扩展每个窗口行保存为 capabilities=[]（各换新版本，token 不吊销）。"""
        self.call_log.append("revoke_windows")
        rows = self._grants.get(extension_id)
        if not rows:
            return False
        for row in rows:
            row.capabilities = frozenset()
            row.version = secrets.token_hex(16)
            row.stale = False
        self._latest_grant[extension_id] = rows[-1]
        return True

    def rebind_window(self, extension_id: str, *, user_id: str, role_id: str = "",
                      window_id: str = "", account_id: str = "") -> bool:
        """布置助手：模拟该窗口绑定/角色变更，令旧保存行的身份摘要失配（stale）。"""
        identity = (str(user_id), str(role_id), str(window_id), str(account_id))
        marked = False
        for row in self._grants.get(extension_id, ()):
            if (row.user_id, row.role_id, row.window_id, row.account_id) == identity:
                row.stale = True
                marked = True
        return marked

    def window_grant(self, extension_id: str) -> _WindowGrant | None:
        """最近一次保存的窗口行（测试观察用）。"""
        return self._latest_grant.get(extension_id)

    def window_grants(self, extension_id: str) -> list[_WindowGrant]:
        return list(self._grants.get(extension_id, ()))

    # ── 内部校验 ───────────────────────────────────────────────────────────
    @staticmethod
    def _deny_submit(signal_id: str, code: str, **extra: Any) -> dict:
        return {
            "ok": False,
            "accepted": False,
            "signal_id": signal_id,
            "contact_id": "",
            "error": code,
            "reason": code,
            **extra,
        }

    def _active_entry(self, extension_id: Any) -> tuple[_Registration | None, str]:
        if self._closed or self._stopped:
            return None, "lifecycle_stopped"
        if not isinstance(extension_id, str) or not extension_id.strip():
            return None, "unregistered_extension"
        reg = self._registrations.get(extension_id.strip())
        if reg is None or not reg.enabled or not self._check_is_active(reg.is_active):
            return None, "unregistered_extension"
        return reg, "authorized"

    def authenticate(self, extension_id: Any, *, extension_token: Any = "") -> tuple[_Registration | None, str]:
        reg, error = self._active_entry(extension_id)
        if reg is None:
            return None, error
        if not isinstance(extension_token, str) or not extension_token.strip():
            return None, "extension_credential_required"
        if not extension_token.isascii() or not hmac.compare_digest(reg.token, extension_token.strip()):
            return None, "extension_credential_mismatch"
        return reg, "authorized"

    def _validate_caller(self, extension_id: Any, extension_token: Any, capability: str):
        reg, error = self.authenticate(extension_id, extension_token=extension_token)
        if reg is None:
            return None, error
        clean_cap = str(capability or "").strip().lower()
        if not clean_cap or clean_cap not in reg.capabilities:
            return None, "capability_denied"
        return reg, "authorized"

    def _resolve_window(self, entry: _Registration, *, capability: str = "", version: str = "",
                        user_id: Any = "", account_id: Any = "", role_id: Any = "",
                        window_id: Any = "") -> tuple[dict | None, str | None]:
        """A:390-425 WindowGrants.resolve 的替身模型（返回回执或固定错误码）。"""
        if not (entry.plugin is not None and entry.plugin_id == entry.extension_id):
            return None, "host_account_grant_required"
        if not self._check_is_active(entry.is_active):
            return None, "unregistered_extension"
        ids = {
            "user_id": user_id, "account_id": account_id,
            "role_id": role_id, "window_id": window_id,
        }
        if not all(value == "" or _bounded_id(value) for value in ids.values()):
            return None, "invalid_target_id"
        matches: list[tuple[_WindowGrant, list[str]]] = []
        stale = False
        for row in self._grants.get(entry.extension_id, ()):
            if not row.capabilities:
                continue
            if version and row.version != version:
                continue
            if role_id and role_id != row.role_id:
                continue
            if row.stale:
                stale = True
                continue
            identity = {
                "account_id": row.account_id, "user_id": row.user_id,
                "role_id": row.role_id, "window_id": row.window_id,
            }
            if any(value and identity.get(key) != value for key, value in ids.items()):
                continue
            allowed = sorted(entry.capabilities & self._window_capabilities & set(row.capabilities))
            if allowed:
                matches.append((row, allowed))
        if not matches:
            return None, ("authorization_changed" if version or stale else "account_not_authorized")
        if len(matches) > 1:
            return None, "ambiguous_target"
        row, allowed = matches[0]
        if capability:
            if version != row.version:
                return None, "authorization_changed"
            if capability not in allowed:
                return None, "capability_denied"
        receipt = {
            "account_id": row.account_id,
            "user_id": row.user_id,
            "role_id": row.role_id,
            "window_id": row.window_id,
            "authorization_version": row.version,
            "capabilities": allowed,
        }
        return receipt, None

    def _resolve_target(self, *, extension_id: Any, extension_token: Any,
                        authorization_version: Any = "", capability: str,
                        user_id: Any = "", account_id: Any = "", role_id: Any = "",
                        window_id: Any = "") -> tuple[dict | None, str | None]:
        """R:1168-1214 ``_resolve_cep_v2_target`` 的窗口模式；非窗口账号授予替身不建模。"""
        if self._stopped:
            return None, "lifecycle_stopped"
        entry, error = self._validate_caller(extension_id, extension_token, capability)
        if entry is None:
            return None, error
        if entry.plugin is not None or authorization_version:
            return self._resolve_window(
                entry, capability=capability, version=authorization_version,
                user_id=user_id, account_id=account_id, role_id=role_id, window_id=window_id,
            )
        # plugin=None 且未带版本：真实走宿主账号授予分支；替身未签发账号授予。
        return None, "account_not_authorized"

    def get_extension_target(self, *, extension_id: str, extension_token: str,
                             user_id: Any = "", account_id: Any = "", role_id: Any = "",
                             window_id: Any = "") -> dict:
        """R:911-927：成功回执含 authorization_version 与当前允许的 capabilities。"""
        self.call_log.append("get_extension_target")
        entry, error = self.authenticate(extension_id, extension_token=extension_token)
        if entry is not None:
            receipt, resolve_err = self._resolve_window(
                entry, user_id=user_id, account_id=account_id, role_id=role_id, window_id=window_id,
            )
            if resolve_err is None and receipt is not None:
                return {"ok": True, **receipt}
            error = resolve_err
        return {"ok": False, "error": error, "reason": error}

    # ── 主动信号（push） ───────────────────────────────────────────────────
    @staticmethod
    def _validate_source_plugin(entry: _Registration, source_plugin: Any) -> tuple[str, str | None]:
        """R:1125-1138：省略走默认；格式非法 invalid_source_plugin；冒称他源未授权。"""
        if source_plugin is None or source_plugin == "":
            return (entry.plugin_id or entry.extension_id), None
        if not isinstance(source_plugin, str):
            return "", "invalid_source_plugin"
        cleaned = source_plugin.strip()
        if not cleaned or len(cleaned) > 120 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            return "", "invalid_source_plugin"
        allowed = {entry.extension_id}
        if entry.plugin_id:
            allowed.add(entry.plugin_id)
        if cleaned not in allowed:
            return "", "account_not_authorized"
        return cleaned, None

    def _prune_idempotency(self, now_ts: float) -> None:
        for key, (_cid, expires_at) in tuple(self._idempotency.items()):
            if expires_at <= now_ts:
                self._idempotency.pop(key, None)

    def _prune_contacts(self, now_ts: float) -> None:
        for cid, rec in tuple(self._contacts.items()):
            if float(rec.get("retain_until") or 0.0) <= now_ts:
                self._contacts.pop(cid, None)

    def _prune_scheduled(self, now_ts: float) -> None:
        self._scheduled = [(sid, exp) for sid, exp in self._scheduled if exp > now_ts]
        self._scheduled = self._scheduled[-32:]

    def _enqueue_schedule(self, signal_id: str, ttl_seconds: int, now_ts: float) -> bool:
        """调度器对外部候选的 signal_id 去重 + TTL 缓冲（S:264-305）。"""
        self._prune_scheduled(now_ts)
        if signal_id in self._consumed_signal_ids:
            return False
        if any(existing == signal_id for existing, _exp in self._scheduled):
            return False
        self._scheduled.append((signal_id, now_ts + float(ttl_seconds)))
        self._scheduled = self._scheduled[-32:]
        return True

    def _lookup_duplicate(self, user_id: str, source_plugin: str, idem: str, now_ts: float) -> str | None:
        self._prune_idempotency(now_ts)
        existing = self._idempotency.get((user_id, source_plugin, idem))
        if existing is not None and existing[1] > now_ts:
            return existing[0]
        return None

    def _verify_contact_exists(self, *, origin_key: str, contact_id: str, now_ts: float) -> bool:
        self._prune_contacts(now_ts)
        rec = self._contacts.get(str(contact_id or "").strip())
        return isinstance(rec, dict) and rec.get("origin_key") == origin_key

    async def submit_proactive_signal(self, signal_id: str, *, extension_id: str = "",
                                      extension_token: str = "", authorization_version: str = "",
                                      user_id: str = "", account_id: str = "", role_id: str = "",
                                      window_id: str = "", contact_id: str = "",
                                      source_plugin: str = "", purpose: str = "chat",
                                      summary: str = "", facts=None, urgency: str = "ambient",
                                      user_explicit: bool = False, media_ref=None,
                                      ttl_seconds: int = 1800,
                                      idempotency_key: str | None = None) -> dict:
        """R:2260-2522 的校验/净化/幂等/入账顺序；不模拟真实宿主的睡眠等门控。"""
        self.call_log.append("submit_proactive_signal")
        self._fault_before("submit_proactive_signal")
        result = await self._submit_proactive_signal_impl(
            signal_id, extension_id=extension_id, extension_token=extension_token,
            authorization_version=authorization_version, user_id=user_id,
            account_id=account_id, role_id=role_id, window_id=window_id,
            contact_id=contact_id, source_plugin=source_plugin, purpose=purpose,
            summary=summary, facts=facts, urgency=urgency, user_explicit=user_explicit,
            media_ref=media_ref, ttl_seconds=ttl_seconds, idempotency_key=idempotency_key,
        )
        self._fault_after("submit_proactive_signal")
        return result

    async def _submit_proactive_signal_impl(self, signal_id: str, *, extension_id: str = "",
                                            extension_token: str = "",
                                            authorization_version: str = "",
                                            user_id: str = "", account_id: str = "",
                                            role_id: str = "", window_id: str = "",
                                            contact_id: str = "", source_plugin: str = "",
                                            purpose: str = "chat", summary: str = "",
                                            facts=None, urgency: str = "ambient",
                                            user_explicit: bool = False, media_ref=None,
                                            ttl_seconds: int = 1800,
                                            idempotency_key: str | None = None) -> dict:
        sid = _clean_text(signal_id, 120) if isinstance(signal_id, str) else ""
        if self._stopped:
            return self._deny_submit(sid, "lifecycle_stopped")
        caller_entry, caller_err = self._validate_caller(
            extension_id, extension_token, "proactive.signal"
        )
        if caller_entry is None:
            return self._deny_submit(sid, caller_err)
        if not sid:
            return self._deny_submit(sid, "invalid_signal_id")

        clean_urgency = str(urgency or "ambient").strip().lower()
        facts_is_mapping = isinstance(facts, Mapping)
        facts_claims_explicit = facts_is_mapping and bool(facts.get("user_explicit"))
        if (bool(user_explicit) or clean_urgency in FORBIDDEN_URGENCIES
                or facts_claims_explicit):
            return self._deny_submit(sid, "forbidden_privilege_claim")
        if clean_urgency not in ALLOWED_URGENCIES:
            return self._deny_submit(sid, "invalid_urgency")

        src_plugin, src_err = self._validate_source_plugin(caller_entry, source_plugin)
        if src_err is not None:
            return self._deny_submit(sid, src_err)

        clean_summary = _clean_text(summary, 500) if isinstance(summary, str) else ""
        clean_summary = clean_summary.replace("<", "‹").replace(">", "›").strip()
        if not clean_summary:
            return self._deny_submit(sid, "empty_summary")
        clean_purpose = _clean_text(purpose, 40).lower() if isinstance(purpose, str) else "chat"
        clean_purpose = clean_purpose or "chat"
        clean_facts = (
            _sanitize_bounded_mapping(facts, max_keys=24, max_depth=3, max_str=160, max_bytes=2048)
            if facts_is_mapping else {}
        )
        clean_facts.pop("user_explicit", None)
        if isinstance(media_ref, str):
            clean_media = _clean_text(media_ref, 512)
        elif isinstance(media_ref, Mapping):
            clean_media = _sanitize_bounded_mapping(
                media_ref, max_keys=12, max_depth=2, max_str=200, max_bytes=1024
            )
        else:
            clean_media = None
        try:
            ttl_val = max(60, min(7200, int(ttl_seconds)))
        except (TypeError, ValueError):
            ttl_val = 1800
        if isinstance(idempotency_key, str) and idempotency_key.strip():
            idem = _clean_text(idempotency_key, 128)
        else:
            idem = f"{src_plugin}:{sid}"

        receipt, target_err = self._resolve_target(
            extension_id=extension_id, extension_token=extension_token,
            authorization_version=authorization_version, capability="proactive.signal",
            user_id=user_id, account_id=account_id, role_id=role_id, window_id=window_id,
        )
        if target_err is not None or receipt is None:
            return self._deny_submit(sid, target_err or "target_not_found")
        req_user = receipt["user_id"]
        resolved_role_id = receipt["role_id"]
        origin_key = _origin_key(
            receipt["user_id"], receipt["role_id"], receipt["window_id"], receipt.get("account_id", "")
        )
        now_ts = self._now

        req_contact, ok_c = _clean_cep_v2_id(contact_id)
        if not ok_c:
            return self._deny_submit(sid, "invalid_contact_id")
        if req_contact and not self._verify_contact_exists(
            origin_key=origin_key, contact_id=req_contact, now_ts=now_ts
        ):
            return self._deny_submit(sid, "contact_not_found")

        prev_cid = self._lookup_duplicate(req_user, src_plugin, idem, now_ts)
        if prev_cid is not None:
            return {
                "ok": False,
                "accepted": False,
                "deduplicated": True,
                "signal_id": sid,
                "contact_id": prev_cid,
                "error": "duplicate_idempotency_key",
                "reason": "duplicate_idempotency_key",
            }

        # 真实宿主此处还有驾驶/忙碌/角色快照/睡眠/日限等统一门控；替身不建模。
        cid = "ext-contact-" + _digest([origin_key or req_user, src_plugin, idem])[:16]
        if not self._enqueue_schedule(sid, ttl_val, now_ts):
            return self._deny_submit(sid, "duplicate_or_rejected")

        expires_at = now_ts + float(ttl_val)
        self._idempotency[(req_user, src_plugin, idem)] = (cid, expires_at)
        self._contacts[cid] = {
            "contact_id": cid,
            "origin_key": origin_key,
            "user_id": req_user,
            "role_id": resolved_role_id,
            "signal_id": sid,
            "source_plugin": src_plugin,
            "urgency": clean_urgency,
            "status": "pending",
            "reason": "queued_in_schedule",
            "delivery_state": "pending",
            "judge_decision": "",
            "delivered": False,
            "delivered_at": None,
            "created_at": now_ts,
            "expires_at": expires_at,
            "retain_until": expires_at + 3600.0,
        }
        self._signals.append({
            "signal_id": sid,
            "contact_id": cid,
            "idempotency_key": idem,
            "extension_id": caller_entry.extension_id,
            "source_plugin": src_plugin,
            "kind": "external_proactive_signal",
            "purpose": clean_purpose,
            "summary": clean_summary,
            "facts": clean_facts,
            "urgency": clean_urgency,
            "user_explicit": False,
            "media_ref": clean_media,
            "role_id": resolved_role_id,
            "user_id": req_user,
            "created_at": datetime.fromtimestamp(now_ts, timezone.utc).isoformat(),
            "ttl_seconds": ttl_val,
        })
        return {
            "ok": True,
            "accepted": True,
            "signal_id": sid,
            "contact_id": cid,
            "reason": "queued",
            "urgency": clean_urgency,
            "user_explicit": False,
        }

    @staticmethod
    def _unavailable_status(contact_id: Any, *, status: str = "unavailable",
                            reason: str = "companion_unavailable") -> dict:
        """diagnostics/extension_readonly.py:111-130 的真实形状（含 denied→unavailable 归一化）。"""
        normalized = status if status in _UNAVAILABLE_STATUSES else "unavailable"
        reason_text = _clean_text(reason, 120) or normalized
        return {
            "schema": PROACTIVE_CONTACT_STATUS_SCHEMA,
            "contact_id": _valid_token(contact_id),
            "status": normalized,
            "delivered": False,
            "reason": reason_text,
            "delivery_state": "",
            "judge_decision": "",
            "delivered_at": None,
        }

    @staticmethod
    def _contact_payload(contact: dict, *, status: str, reason: str) -> dict:
        """R:4674-4683 账本回执形状：没有 ``ok`` 键。"""
        delivered = status == "delivered"
        return {
            "schema": PROACTIVE_CONTACT_STATUS_SCHEMA,
            "contact_id": contact["contact_id"],
            "status": status,
            "delivered": delivered,
            "reason": reason,
            "delivery_state": status,
            "judge_decision": contact.get("judge_decision") or ("send" if delivered else ""),
            "delivered_at": contact.get("delivered_at") if delivered else None,
        }

    async def get_proactive_contact_status(self, user_id: str, contact_id: str, *,
                                           extension_id: str | None = None,
                                           extension_token: str = "",
                                           authorization_version: str = "",
                                           account_id: str = "", role_id: str = "",
                                           window_id: str = "") -> dict:
        """R:4586-4684：先做 CEP v2 完整鉴权，再按解析目标窗口的 origin_key 读回执。"""
        self.call_log.append("get_proactive_contact_status")
        self._fault_before("get_proactive_contact_status")
        result = await self._get_proactive_contact_status_impl(
            user_id, contact_id, extension_id=extension_id, extension_token=extension_token,
            authorization_version=authorization_version, account_id=account_id,
            role_id=role_id, window_id=window_id,
        )
        self._fault_after("get_proactive_contact_status")
        return result

    async def _get_proactive_contact_status_impl(self, user_id: str, contact_id: str, *,
                                                 extension_id: str | None = None,
                                                 extension_token: str = "",
                                                 authorization_version: str = "",
                                                 account_id: str = "", role_id: str = "",
                                                 window_id: str = "") -> dict:
        if extension_id is None:
            # 真实非 CEP 旧路径需宿主已验证的私聊目标；替身只建模 CEP v2 受保护数据面。
            return self._unavailable_status(
                contact_id, status="unavailable", reason="target_unavailable"
            )
        receipt, err = self._resolve_target(
            extension_id=extension_id, extension_token=extension_token,
            authorization_version=authorization_version, capability="proactive.signal",
            user_id=user_id, account_id=account_id, role_id=role_id, window_id=window_id,
        )
        if err is not None or receipt is None:
            code = err or "target_not_found"
            # R:4622-4633 的映射；denied 经 unavailable 构造器归一化为 unavailable。
            status_arg = "denied" if code in _DENIED_STATUS_CODES else "not_found"
            payload = self._unavailable_status(contact_id, status=status_arg, reason=code)
            payload["error"] = code
            return payload

        now_ts = self._now
        self._prune_contacts(now_ts)
        if not _valid_token(contact_id):
            return self._unavailable_status(
                contact_id, status="not_found", reason="invalid_contact_id"
            )
        cid = _valid_token(contact_id)
        origin_key = _origin_key(
            receipt["user_id"], receipt["role_id"], receipt["window_id"], receipt.get("account_id", "")
        )
        contact = self._contacts.get(cid)
        if contact is None or contact.get("origin_key") != origin_key:
            # 不存在或属于别的窗口/用户：范围外统一 not_found，不泄露存在性。
            return self._unavailable_status(cid, status="not_found", reason="contact_not_found")
        status = str(contact.get("status") or "pending")
        reason = str(contact.get("reason") or status)
        if (status == "pending" and not contact.get("delivered")
                and float(contact.get("expires_at") or 0.0) <= now_ts):
            status, reason = "skipped", "signal_expired"
        return self._contact_payload(contact, status=status, reason=reason)

    # ── 余韵：7.6.7 窗口模式拿不到的负向真值（不补假正例） ─────────────────
    def record_external_afterglow(self, event_id: str, *, extension_id: str = "",
                                  extension_token: str = "", user_id: str = "",
                                  account_id: str = "", role_id: str = "",
                                  window_id: str = "", source_plugin: str = "",
                                  kind: str = "", summary: str = "", mood_cue: str = "",
                                  invite_interest=None, ttl_seconds: float = 7200,
                                  metadata=None, now: float | None = None) -> dict:
        """真实签名不含 authorization_version；plugin=self 必然走窗口解析而拿不到授权。"""
        self.call_log.append("record_external_afterglow")
        receipt, err = self._resolve_target(
            extension_id=extension_id, extension_token=extension_token,
            authorization_version="", capability="afterglow.record",
            user_id=user_id, account_id=account_id, role_id=role_id, window_id=window_id,
        )
        if err is not None or receipt is None:
            code = err or "target_not_found"
            return {"ok": False, "error": code, "reason": code}
        # 不可达：afterglow.record 不在 WINDOW_CAPABILITIES，且无版本调用过不了
        # resolve 的 version == current 检查。仍不提供成功写入，避免伪造正例。
        code = "capability_denied"
        return {"ok": False, "error": code, "reason": code}

    @staticmethod
    def _raise_cep_v2_error(code: str) -> None:
        if code in (
            "unregistered_extension", "extension_credential_required",
            "extension_credential_mismatch", "host_account_grant_required",
            "capability_denied", "account_not_authorized", "group_scope_forbidden",
        ):
            raise PermissionError(code)
        if code in ("target_not_found", "role_not_found", "contact_not_found"):
            raise LookupError(code)
        raise ValueError(code)

    def recent_external_afterglows(self, *, extension_id: str = "", extension_token: str = "",
                                   user_id: str = "", account_id: str = "", role_id: str = "",
                                   window_id: str = "", source_plugin: str = "", kind: str = "",
                                   scope: str = "private", limit: int = 8,
                                   now: float | None = None) -> list:
        """真实窗口路径同样拿不到 afterglow.record；失败按 R:_raise_cep_v2_error 抛。"""
        self.call_log.append("recent_external_afterglows")
        if str(scope or "private").strip().lower() == "group":
            entry, auth_err = self._validate_caller(
                extension_id, extension_token, "afterglow.record"
            )
            if entry is None:
                self._raise_cep_v2_error(auth_err)
            return []
        receipt, err = self._resolve_target(
            extension_id=extension_id, extension_token=extension_token,
            authorization_version="", capability="afterglow.record",
            user_id=user_id, account_id=account_id, role_id=role_id, window_id=window_id,
        )
        if err is not None or receipt is None:
            self._raise_cep_v2_error(err or "target_not_found")
        return []

    # ── 测试观察辅助 ───────────────────────────────────────────────────────
    @property
    def signals(self) -> list[dict]:
        return list(self._signals)

    def mark_delivered(self, contact_id: str, *, delivered_at: str | None = None) -> None:
        """synthetic 读取夹具：布置“宿主已有送达证据”的状态形状，不代表真实送达。"""
        contact = self._contacts[contact_id]
        contact["status"] = "delivered"
        contact["delivered"] = True
        contact["reason"] = "delivered"
        contact["delivery_state"] = "delivered"
        contact["judge_decision"] = "send"
        contact["delivered_at"] = delivered_at or datetime.fromtimestamp(
            self._now, timezone.utc
        ).isoformat(timespec="microseconds")
        signal_id = contact.get("signal_id")
        if signal_id:
            self._consumed_signal_ids.add(str(signal_id))


# ── 以下为 fork（feat/cep-extension-life@aa17aec2）新增的 F1/F2 能力替身 ──────
FORK_ROLE_WORK_CAPABILITIES = frozenset({"role_activities.write", "routine.register", "routine.execute"})
FORK_WINDOW_CAPABILITIES = WINDOW_CAPABILITIES | {"role_activities.write", "routine.execute"}
FORK_ALLOWED_CAPABILITIES = ALLOWED_EXTENSION_DATA_CAPABILITIES | FORK_ROLE_WORK_CAPABILITIES
FORK_V2_PRIMITIVES = _CEP_V2_PRIMITIVES + (
    "record_video_watch", "register_routine", "unregister_routine", "list_routines",
)
VIDEO_WATCH_SCHEMA = "companion.video-watch.v1"
ROUTINE_SCHEMA = "companion.external-routine.v1"


def _watch_result(*, ok: bool, status: str, recorded: bool, duplicate: bool, ingested: bool,
                  activity_id: str, receipt_id: str, error: str = "") -> dict:
    payload = {
        "ok": ok, "schema": VIDEO_WATCH_SCHEMA, "status": status, "recorded": recorded,
        "duplicate": duplicate, "ingested": bool(ingested), "activity_id": activity_id,
        "receipt_id": receipt_id, "ingest_state": "ingested" if ingested else "pending",
    }
    if error:
        payload["error"] = error
        payload["reason"] = error
    return payload


class ForkCompanionHost(FakeCompanionHost):
    """``feat/cep-extension-life@aa17aec2`` 的新增能力：F1 record_video_watch 与 F2 routine.register。

    仅作 C-4 插件侧契约替身：默认 7.6.7 的 ``FakeCompanionHost`` 仍然不声明、不响应这些能力。
    真实宿主还做 role_life_operations 两跳账本、记忆摄取、窗口级 routine.execute 派发校验与
    领取幂等；这里只复刻客户端可见的声明、校验顺序与返回形状。
    """

    external_proactive_api_version = "companion.external-proactive.v1"
    video_watch_api_version = "companion.video-watch.v1"
    external_routine_api_version = "companion.external-routine.v1"
    _window_capabilities = FORK_WINDOW_CAPABILITIES
    _allowed_capabilities = FORK_ALLOWED_CAPABILITIES

    def __init__(self, *, version: str = "7.6.7"):
        super().__init__(version=version)
        self._video_watches: dict[tuple[str, str, str, str], dict] = {}
        self._routines: dict[str, dict] = {}
        self._routine_owners: dict[str, str] = {}

    def _capabilities_dto(self) -> dict:
        dto = super()._capabilities_dto()
        dto["extension_data_capabilities"] = sorted(self._allowed_capabilities)
        dto["cep_v2_primitives"] = list(FORK_V2_PRIMITIVES)
        protocols = dict(dto["protocols"])
        protocols["video_watch"] = self.video_watch_api_version
        protocols["external_routine"] = self.external_routine_api_version
        dto["protocols"] = protocols
        dto["video_watch"] = self.video_watch_api_version
        dto["external_routine"] = self.external_routine_api_version
        return dto

    # ── F1：record_video_watch（签名对齐 integration_registry.py:2066-2141） ──

    def record_video_watch(self, watch_id: str, *, extension_id: str = "",
                           extension_token: str = "", authorization_version: str = "",
                           user_id: str = "", account_id: str = "", role_id: str = "",
                           window_id: str = "", video_ref: str = "", watched_at=None,
                           evidence: str = "full", title: str = "", summary: str = "",
                           reflection: str = "") -> dict:
        self.call_log.append("record_video_watch")

        def _deny(code: str) -> dict:
            return {
                "ok": False, "schema": VIDEO_WATCH_SCHEMA, "status": "rejected",
                "recorded": False, "duplicate": False, "ingested": False,
                "activity_id": "", "receipt_id": "", "error": code, "reason": code,
            }

        if self._stopped:
            return _deny("lifecycle_stopped")
        if not isinstance(watch_id, str) or not watch_id.strip() or len(watch_id.strip()) > 120:
            return _deny("invalid_watch_id")
        receipt, err = self._resolve_target(
            extension_id=extension_id, extension_token=extension_token,
            authorization_version=authorization_version,
            capability="role_activities.write",
            user_id=user_id, account_id=account_id, role_id=role_id, window_id=window_id,
        )
        if err is not None or receipt is None:
            return _deny(err or "target_not_found")

        clean_watch_id = watch_id.strip()
        clean_ref = _clean_text(video_ref, 200)
        if not clean_ref:
            return _deny("invalid_video_ref")
        clean_title = _clean_text(title, 80)
        clean_summary = _clean_text(summary, 160)
        clean_reflection = _clean_text(reflection, 80)
        if not (clean_summary or clean_title):
            return _deny("empty_summary")
        clean_evidence = evidence.strip().lower() if isinstance(evidence, str) else ""
        if clean_evidence not in {"full", "partial", "subtitles", "audio"}:
            return _deny("invalid_evidence")
        if isinstance(watched_at, str):
            try:
                watched_raw = datetime.fromisoformat(watched_at.strip().replace("Z", "+00:00"))
            except ValueError:
                return _deny("invalid_watched_at")
        elif isinstance(watched_at, datetime):
            watched_raw = watched_at
        else:
            return _deny("invalid_watched_at")
        if watched_raw.tzinfo is None:
            return _deny("invalid_watched_at")
        observed_at = watched_raw.astimezone(timezone.utc)
        now_dt = datetime.fromtimestamp(self._now, timezone.utc)
        if observed_at > now_dt + timedelta(seconds=300):
            return _deny("watched_at_in_future")
        if observed_at.year < 2000:
            return _deny("invalid_watched_at")

        identity = [extension_id, receipt["user_id"], receipt["role_id"], receipt["window_id"]]
        activity_id = "video-watch-" + _digest([*identity, "video-watch", clean_watch_id])[:52]
        receipt_id = "video-watch-done-" + _digest([activity_id, "completed"])[:48]
        marker = _digest([clean_ref, clean_title, observed_at.isoformat(), clean_evidence])
        key = (receipt["user_id"], receipt["role_id"], receipt["window_id"], clean_watch_id)
        existing = self._video_watches.get(key)
        if existing is not None:
            if existing["marker"] != marker or existing["observed_at"] != observed_at.isoformat():
                return _watch_result(
                    ok=False, status="conflict", recorded=False, duplicate=False, ingested=False,
                    activity_id=activity_id, receipt_id=receipt_id, error="activity_conflict",
                )
            return _watch_result(
                ok=True, status="duplicate", recorded=False, duplicate=True, ingested=True,
                activity_id=activity_id, receipt_id=receipt_id,
            )
        self._video_watches[key] = {
            "extension_id": extension_id, "watch_id": clean_watch_id,
            "video_ref": clean_ref, "title": clean_title, "summary": clean_summary,
            "reflection": clean_reflection, "evidence": clean_evidence,
            "observed_at": observed_at.isoformat(), "marker": marker,
            "activity_id": activity_id, "receipt_id": receipt_id,
        }
        return _watch_result(
            ok=True, status="recorded", recorded=True, duplicate=False, ingested=True,
            activity_id=activity_id, receipt_id=receipt_id,
        )

    @property
    def recorded_watches(self) -> list[dict]:
        return [dict(item) for item in self._video_watches.values()]

    # ── F2：routine.register / unregister_routine / list_routines ──────────────

    @staticmethod
    def _routine_text(value: Any, *, label: str, limit: int, required: bool = False) -> str:
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError(f"{label} must be a string")
        cleaned = " ".join(value.replace("\x00", " ").split())
        if required and not cleaned:
            raise ValueError(f"{label} is required")
        if len(cleaned) > limit:
            raise ValueError(f"{label} exceeds {limit} characters")
        return cleaned

    @staticmethod
    def _routine_minutes(value: Any, *, label: str, default: int) -> int:
        if value is None:
            return int(default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{label} must be an integer")
        if not 1 <= value <= 240:
            raise ValueError(f"{label} must be between 1 and 240 minutes")
        return int(value)

    def _routine_live(self, routine: dict) -> bool:
        if self._closed or self._stopped:
            return False
        reg, _err = self.authenticate(
            routine["extension_id"], extension_token=routine["extension_token"],
        )
        if reg is None or reg.token != routine["extension_token"]:
            return False
        return self._check_is_active(routine.get("is_active"))

    def _routine_ready(self, routine: dict) -> bool:
        return self._routine_live(routine) and self._check_is_active(routine.get("is_available"))

    def register_routine(self, routine_id: str, *, extension_id: str = "",
                         extension_token: str = "", title: str = "", detail: str = "",
                         presence: str = "", description: str = "", min_minutes=None,
                         max_minutes=None, runner=None, executor=None, is_available=None,
                         available=None, is_active=None) -> str:
        self.call_log.append("register_routine")
        if self._stopped:
            raise ValueError("extension host is stopped")
        entry, auth_err = self._validate_caller(extension_id, extension_token, "routine.register")
        if entry is None:
            self._raise_cep_v2_error(auth_err)
        if runner is None:
            runner = executor
        if is_available is None:
            is_available = available
        if not isinstance(routine_id, str):
            raise ValueError("routine_id must be a string")
        clean_id = routine_id.strip()
        if not re.fullmatch(r"^[a-z][a-z0-9_.-]{0,47}$", clean_id):
            raise ValueError("routine_id must match ^[a-z][a-z0-9_.-]{0,47}$")
        if clean_id in {"reading", "writing", "phone"}:
            raise ValueError("routine_id is reserved by a built-in routine")
        if not callable(runner):
            raise ValueError("runner must be callable")
        if is_active is not None and not callable(is_active):
            raise ValueError("is_active must be callable or None")
        if is_available is not None and not callable(is_available):
            raise ValueError("is_available must be callable or None")
        clean_title = self._routine_text(title, label="title", limit=80, required=True)
        clean_detail = self._routine_text(detail, label="detail", limit=500)
        clean_description = self._routine_text(description, label="description", limit=240)
        clean_presence = self._routine_text(presence, label="presence", limit=8)
        clean_min = self._routine_minutes(min_minutes, label="min_minutes", default=5)
        clean_max = self._routine_minutes(max_minutes, label="max_minutes", default=60)
        if clean_min > clean_max:
            raise ValueError("min_minutes must not exceed max_minutes")
        previous_owner = self._routine_owners.get(clean_id)
        if previous_owner is not None and previous_owner != entry.extension_id:
            raise PermissionError("routine_id_conflict")
        existing = self._routines.get(clean_id)
        if existing is not None and self._routine_live(existing):
            raise ValueError("routine_already_registered")
        token = f"rou:{clean_id}:{uuid4().hex}"
        self._routines[clean_id] = {
            "routine_id": clean_id, "token": token, "extension_id": entry.extension_id,
            "extension_token": str(extension_token),
            "title": clean_title, "detail": clean_detail, "presence": clean_presence,
            "description": clean_description, "min_minutes": clean_min,
            "max_minutes": clean_max, "runner": runner, "is_available": is_available,
            "is_active": is_active,
        }
        self._routine_owners[clean_id] = entry.extension_id
        return token

    def unregister_routine(self, token_or_id: str, *, extension_id: str = "",
                           extension_token: str = "") -> bool:
        self.call_log.append("unregister_routine")
        if not isinstance(token_or_id, str) or not token_or_id.strip() or self._closed:
            return False
        raw = token_or_id.strip()
        for rid, routine in tuple(self._routines.items()):
            if raw.isascii() and hmac.compare_digest(routine["token"], raw):
                if extension_id and extension_id.strip() != routine["extension_id"]:
                    raise PermissionError("routine_not_owned")
                self._routines.pop(rid, None)
                return True
        routine = self._routines.get(raw.lower())
        if routine is None:
            return False
        if not extension_id or not extension_token:
            raise PermissionError("extension_credential_required")
        reg, _err = self.authenticate(extension_id, extension_token=extension_token)
        if reg is None:
            raise PermissionError("extension_credential_mismatch")
        if reg.extension_id != routine["extension_id"]:
            raise PermissionError("routine_not_owned")
        self._routines.pop(routine["routine_id"], None)
        return True

    def list_routines(self) -> list[dict]:
        if self._stopped or self._closed:
            return []
        result = []
        for entry in sorted(self._routines.values(), key=lambda item: item["routine_id"]):
            if not self._routine_live(entry):
                continue
            result.append({
                "routine_id": entry["routine_id"], "extension_id": entry["extension_id"],
                "title": entry["title"], "detail": entry["detail"],
                "presence": entry["presence"], "description": entry["description"],
                "min_minutes": entry["min_minutes"], "max_minutes": entry["max_minutes"],
                "is_available": self._check_is_active(entry.get("is_available")),
                "active": True,
            })
        return result

    async def invoke_routine(self, request: dict) -> Any:
        """测试辅助：按宿主派发契约检查存活/可用后调用 runner（不模拟窗口级 routine.execute）。"""
        routine = self._routines.get(str(request.get("routine_id") or ""))
        if routine is None or not self._routine_live(routine):
            return {"status": "routine_unavailable"}
        if not self._check_is_active(routine.get("is_available")):
            return {"status": "routine_unavailable"}
        result = routine["runner"](request)
        if inspect.isawaitable(result):
            result = await result
        return result
