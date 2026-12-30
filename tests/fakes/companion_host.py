"""陪伴端 CEP v2 扩展门面的内存替身（测试用，不联网、不依赖真实插件）。

只模拟 BiliBot 侧 MVP 会用到的那一部分契约（对照上游 private_companion
7.6.7 ``astrbot_host/integration_registry.py`` / ``extension_access.py`` /
``extension_bus.py``）：

- ``capabilities()`` / ``negotiate_cep(...)``
- ``register_extension(...)`` → ``extension_token``；调用方自报账号范围会被
  ``PermissionError("host_account_grant_required")`` 拒绝（只能由「宿主」授予）
- ``grant_window(...)`` / ``revoke_windows(...)``：管理员在陪伴小屋按私聊窗口授权；
  授权带 ``authorization_version``；**afterglow.record 不在 7.6.7 的窗口能力清单里**
- ``submit_proactive_signal(...)``（需 `proactive.signal` 能力 + 授权一致）
- ``get_proactive_contact_status(...)``
- ``unregister_extension(...)``、``reload()``（宿主重载后旧 token 失效，授权保留）

与真实宿主保持一致的几个「坑」：
- 窗口授权的调用必须带当次的 ``authorization_version``，否则 ``authorization_changed``；
- ``user_explicit`` 一律被拒（``forbidden_privilege_claim``）；
- 未授权账号返回 ``account_not_authorized``；能力未声明返回 ``capability_denied``；
- 旧 token / 重载前 token 返回 ``unregistered_extension``；
- 缺 token 返回 ``extension_credential_required``。

它**不是**协议真源：真接口以目标版本的 ``docs/extension-development.md`` 与源码为准。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hmac
import secrets
from typing import Any


#: 7.6.7 ``extension_access.WINDOW_CAPABILITIES``（原样抄录，2026-12-23 核对）。
#: 注意：不含 ``afterglow.record``、也不含 worktree 里尚未落定的 ``role_activities.write``。
WINDOW_CAPABILITIES = frozenset({
    "external_state.write", "external_state.read", "role_identity.read",
    "room_state.sync", "media_moment.submit", "proactive.signal", "artifacts.read",
    "album.write", "device_context.read", "memory.sync", "role_context.read",
    "role_activities.read", "image.generate", "scene_chat.reply", "scene_chat.deliver",
})

#: 7.6.7 ``extension_bus.ALLOWED_EXTENSION_DATA_CAPABILITIES`` 里的一批常见能力名
#: （登记时只做「不是乱写的字符串」校验；真正能否使用还要看窗口授权）。
KNOWN_CAPABILITIES = frozenset({
    "artifacts.read", "image.generate", "scene_chat.reply", "scene_chat.deliver",
    "role_activities.read", "together.tools", "device_context.read", "proactive.signal",
    "external_state.write", "external_state.read", "activity_lease.manage",
    "afterglow.record", "proactive.ability", "room_state.sync", "media_moment.submit",
    "album.write", "role_identity.read", "memory.sync", "role_context.read",
})

ALLOWED_URGENCIES = frozenset({"ambient", "timely"})


@dataclass
class _Registration:
    extension_id: str
    token: str
    capabilities: frozenset
    plugin: Any = None
    plugin_id: str = ""
    enabled: bool = True


@dataclass
class _WindowGrant:
    extension_id: str
    user_id: str
    role_id: str = ""
    window_id: str = ""
    capabilities: frozenset = field(default_factory=frozenset)
    version: str = ""


class FakeCompanionHost:
    """模拟陪伴端 ``extension_api``。"""

    api_version = "companion.product.v1"
    cep_protocol_version = "cep.v2"
    supported_cep_versions = ("cep.v2", "cep.v1")
    external_proactive_api_version = "companion.external-proactive.v1"
    external_state_api_version = "companion.external-state.v1"
    readonly_context_api_version = "companion.readonly-context.v1"
    memory_provider_api_version = "companion.external-memory.v1"
    version = "7.6.7"

    def __init__(self, *, version: str = "7.6.7"):
        self.version = version
        self.generation = 1
        self.reload_count = 0
        self._registrations: dict[str, _Registration] = {}
        self._grants: dict[str, _WindowGrant] = {}
        self._signals: list[dict] = []
        self._contacts: dict[str, dict] = {}
        self._idempotency: dict[tuple[str, str, str], str] = {}
        self.call_log: list[str] = []

    # ── 发现 / 协商 ────────────────────────────────────────────────────────
    def capabilities(self) -> dict:
        return {
            "api_version": self.api_version,
            "cep": "cep.v2",
            "cep_protocol_version": self.cep_protocol_version,
            "supported_cep_versions": list(self.supported_cep_versions),
            "external_memory": self.memory_provider_api_version,
            "readonly_context": self.readonly_context_api_version,
            "external_state": self.external_state_api_version,
            "external_proactive": self.external_proactive_api_version,
            "role_activities": "companion.role-activities.v1",
            "host_version": self.version,
        }

    def negotiate_cep(self, client_versions=("cep.v2",), required_primitives=(),
                      required_capabilities=()) -> dict:
        self.call_log.append("negotiate_cep")
        wanted = tuple(str(v) for v in (client_versions or ()))
        if not wanted:
            wanted = ("cep.v2",)
        common = [v for v in wanted if v in self.supported_cep_versions]
        unsupported = [str(p) for p in required_primitives if str(p) not in {
            "register_extension", "get_role_public_identity", "read_extension_artifact",
            "submit_proactive_signal", "register_proactive_ability",
        }]
        if not common:
            return {"ok": False, "error": "unsupported_cep_version", "capabilities": self.capabilities()}
        if unsupported:
            return {"ok": False, "error": "unsupported_primitives", "missing": unsupported}
        return {"ok": True, "version": common[0],
                "capabilities": ["proactive.signal", "role_identity.read", "role_context.read"]}

    # ── 扩展登记 ───────────────────────────────────────────────────────────
    def register_extension(self, extension_id: str, *, capabilities=(), plugin=None,
                           plugin_id: str = "", enabled: bool = True, is_active=None,
                           extension_token: str = "", authorized_accounts=(),
                           authorized_roles=(), authorized_windows=(),
                           host_grant_authority=None) -> str:
        """返回扩展凭证；调用方自报账号范围会被拒绝（必须由宿主 grant_window 授予）。"""
        self.call_log.append("register_extension")
        if not isinstance(extension_id, str) or not extension_id.strip():
            raise ValueError("extension_id must be a non-empty identifier")
        if authorized_accounts or authorized_roles or authorized_windows:
            raise PermissionError("host_account_grant_required")
        unknown = [str(cap) for cap in capabilities if str(cap) not in KNOWN_CAPABILITIES]
        if unknown:
            raise PermissionError("capability_denied")
        existing = self._registrations.get(extension_id)
        if existing is not None:
            if extension_token and hmac.compare_digest(existing.token, extension_token):
                return existing.token
            raise PermissionError("extension_id_already_registered")
        token = f"ext:{extension_id}:{secrets.token_hex(16)}"
        self._registrations[extension_id] = _Registration(
            extension_id=extension_id, token=token,
            capabilities=frozenset(str(cap) for cap in capabilities),
            plugin=plugin, plugin_id=plugin_id or extension_id, enabled=bool(enabled),
        )
        return token

    def unregister_extension(self, token_or_id: str, *, extension_token: str = "",
                             host_grant_authority=None) -> bool:
        self.call_log.append("unregister_extension")
        target = None
        for ext_id, reg in self._registrations.items():
            if token_or_id in (ext_id, reg.token):
                target = ext_id
                break
        if target is None:
            return False
        reg = self._registrations[target]
        if token_or_id == target:
            # 按扩展 ID 注销时要求凭据匹配（宿主 authority 的路径替身不模拟）。
            if not extension_token or not hmac.compare_digest(extension_token, reg.token):
                raise PermissionError("extension_credential_required")
        self._registrations.pop(target, None)
        return True

    def reload(self) -> None:
        """模拟陪伴插件重载：旧 token 全部失效；窗口授权（持久化在宿主侧）保留。"""
        self.reload_count += 1
        self.generation += 1
        self._registrations.clear()

    # ── 宿主侧授权（管理员在陪伴小屋按私聊窗口勾选） ──────────────────────
    def grant_window(self, extension_id: str, *, user_id: str, role_id: str = "",
                     window_id: str = "", capabilities=None) -> str:
        """授予该扩展在某私聊窗口的权限；返回 authorization_version。"""
        self.call_log.append("grant_window")
        reg = self._registrations.get(extension_id)
        if reg is None:
            raise PermissionError("unregistered_extension")
        if capabilities is None:
            caps = set(reg.capabilities) & set(WINDOW_CAPABILITIES)
        else:
            caps = set(capabilities)
            if not caps <= set(reg.capabilities):
                raise PermissionError("capability_denied")
            if not caps <= set(WINDOW_CAPABILITIES):
                raise PermissionError("capability_denied")
        version = secrets.token_hex(16)
        self._grants[extension_id] = _WindowGrant(
            extension_id=extension_id, user_id=str(user_id), role_id=str(role_id),
            window_id=str(window_id), capabilities=frozenset(caps), version=version,
        )
        # 真实宿主在授权被修改时会换 version（旧 authorization_version 失效）。
        return version

    def revoke_windows(self, extension_id: str) -> bool:
        self.call_log.append("revoke_windows")
        return self._grants.pop(extension_id, None) is not None

    def window_grant(self, extension_id: str) -> _WindowGrant | None:
        return self._grants.get(extension_id)

    # ── 内部校验 ───────────────────────────────────────────────────────────
    def _deny(self, code: str) -> dict:
        return {"ok": False, "accepted": False, "error": code, "reason": code}

    def _validate_caller(self, extension_id: str, extension_token: str, capability: str):
        if not extension_token:
            return None, "extension_credential_required"
        reg = self._registrations.get(extension_id)
        if reg is None:
            return None, "unregistered_extension"
        if not hmac.compare_digest(reg.token, extension_token):
            return None, "extension_credential_mismatch"
        if not reg.enabled:
            return None, "unregistered_extension"
        if capability and capability not in reg.capabilities:
            return None, "capability_denied"
        return reg, None

    def _authorize_window(self, extension_id: str, capability: str,
                          authorization_version: str, user_id: str,
                          role_id: str = "", window_id: str = ""):
        grant = self._grants.get(extension_id)
        if grant is None:
            return None, "account_not_authorized"
        if capability not in grant.capabilities:
            return None, "capability_denied"
        if authorization_version != grant.version:
            return None, "authorization_changed"
        if user_id and str(user_id) != grant.user_id:
            return None, "account_not_authorized"
        if role_id and grant.role_id and str(role_id) != grant.role_id:
            return None, "account_not_authorized"
        if window_id and grant.window_id and str(window_id) != grant.window_id:
            return None, "account_not_authorized"
        return grant, None

    # ── 主动信号（push） ───────────────────────────────────────────────────
    async def submit_proactive_signal(self, signal_id: str, *, extension_id: str = "",
                                      extension_token: str = "", authorization_version: str = "",
                                      user_id: str = "", account_id: str = "", role_id: str = "",
                                      window_id: str = "", contact_id: str = "",
                                      source_plugin: str = "", purpose: str = "chat",
                                      summary: str = "", facts=None, urgency: str = "ambient",
                                      user_explicit: bool = False, media_ref=None,
                                      ttl_seconds: int = 1800,
                                      idempotency_key: str | None = None) -> dict:
        """照 7.6.7 ``submit_proactive_signal`` 的关键闸门顺序做的最小实现。"""
        self.call_log.append("submit_proactive_signal")
        reg, error = self._validate_caller(extension_id, extension_token, "proactive.signal")
        if reg is None:
            return self._deny(error)
        if not isinstance(signal_id, str) or not signal_id.strip():
            return self._deny("invalid_signal_id")
        raw_urgency = str(urgency or "ambient").strip().lower()
        facts_is_mapping = isinstance(facts, dict)
        if (bool(user_explicit) or raw_urgency == "user_explicit"
                or (facts_is_mapping and bool(facts.get("user_explicit")))):
            return self._deny("forbidden_privilege_claim")
        if raw_urgency not in ALLOWED_URGENCIES:
            return self._deny("invalid_urgency")
        if not isinstance(summary, str) or not summary.strip():
            return self._deny("empty_summary")
        if len(summary) > 500:
            return self._deny("summary_too_long")
        grant, error = self._authorize_window(
            extension_id, "proactive.signal", authorization_version,
            user_id, role_id, window_id,
        )
        if grant is None:
            return self._deny(error)
        key = idempotency_key or f"{source_plugin}:{signal_id}"
        idem = (extension_id, grant.user_id, str(key))
        prev = self._idempotency.get(idem)
        if prev is not None:
            return {"ok": False, "accepted": False, "deduplicated": True,
                    "signal_id": signal_id, "contact_id": prev, "reason": ""}
        cid = "contact-" + secrets.token_hex(6)
        self._idempotency[idem] = cid
        record = {
            "signal_id": signal_id, "contact_id": cid, "extension_id": extension_id,
            "user_id": grant.user_id, "role_id": grant.role_id or str(role_id or ""),
            "source_plugin": source_plugin, "purpose": purpose, "summary": str(summary).strip(),
            "facts": dict(facts) if facts_is_mapping else {}, "urgency": raw_urgency,
            "user_explicit": False, "idempotency_key": str(key),
            "ttl_seconds": int(ttl_seconds or 1800),
        }
        self._signals.append(record)
        self._contacts[cid] = {"contact_id": cid, "user_id": grant.user_id,
                               "status": "pending", "delivered": False,
                               "reason": "queued_in_schedule"}
        return {"ok": True, "accepted": True, "signal_id": signal_id,
                "contact_id": cid, "reason": "", "deduplicated": False}

    async def get_proactive_contact_status(self, user_id: str, contact_id: str, *,
                                           extension_id: str = "", extension_token: str = "") -> dict:
        self.call_log.append("get_proactive_contact_status")
        reg, error = self._validate_caller(extension_id, extension_token, "")
        if reg is None:
            return self._deny(error)
        contact = self._contacts.get(contact_id)
        if contact is None:
            return {"ok": False, "status": "not_found", "error": "contact_not_found"}
        if str(user_id) != contact["user_id"]:
            # 跨用户探针统一 not_found（不泄露存在性）。
            return {"ok": False, "status": "not_found"}
        return {"ok": True, "schema": "companion.proactive-contact-status.v1",
                "contact_id": contact_id, "status": contact["status"],
                "delivered": bool(contact["delivered"]), "reason": contact["reason"]}

    # ── 测试观察辅助 ───────────────────────────────────────────────────────
    @property
    def signals(self) -> list[dict]:
        return list(self._signals)

    def mark_delivered(self, contact_id: str) -> None:
        contact = self._contacts[contact_id]
        contact["status"] = "delivered"
        contact["delivered"] = True
        contact["reason"] = ""
