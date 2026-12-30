"""陪伴 CEP v2 客户端（P-02 方案 A）。

只经公开字典门面（``star.star_cls.extension_api``）做发现、协商、注册、取窗口回执、
提交主动信号与可选的 F1/F2；不 import 宿主内部类、不读宿主数据库。

凭证只在内存：``extension_token`` 只保存在 ``self._token``，不落盘、不进日志、不进
状态 DTO/异常文本。快照由白名单 ``ProjectionState`` 生成，投影函数拿不到凭证。
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from ..config import CEP_LINK_STATE_FILE, WATCH_LOG_FILE
from ..safe_logger import logger
from .status import (
    CATALOG_IDS,
    CONFIG_KEY_PUSH,
    CONFIG_KEY_ROLE_ACTIVITY_WRITE,
    CONFIG_KEY_ROUTINE,
    HOST_ACK_TTL,
    HOST_VERSION_RE,
    PROTOCOL_FAILURE_CODES,
    PUSH_CAPABILITY,
    ROLE_ACTIVITY_WRITE_CAPABILITY,
    ROUTINE_EXECUTE_CAPABILITY,
    ROUTINE_REGISTER_CAPABILITY,
    ProjectionState,
    TokenBucketLimiter,
    build_status_dto,
    feature_view,
    fixed_code,
)

PLUGIN_ID = "astrbot_plugin_bili_scroll"
PC_PLUGIN_NAME = "astrbot_plugin_private_companion"
API_VERSION = "companion.product.v1"
CEP_VERSION = "cep.v2"
SOURCE_PLUGIN = PLUGIN_ID

ROUTINE_ID = "bili_video_watch"
ROUTINE_TITLE = "刷会儿视频"
ROUTINE_PRESENCE = "刷视频"
ROUTINE_DETAIL = "由B站插件自己挑一个视频看完、评分并记下感受，结果写入插件观影记录。"
ROUTINE_DESCRIPTION = "B站插件自主刷视频：每次最多完整看一条并评分；不代发消息，是否分享由插件与陪伴宿主各自授权决定。"
ROUTINE_MIN_MINUTES = 1
ROUTINE_MAX_MINUTES = 15

SUBMIT_TIMEOUT_SECONDS = 15.0
HEALTH_INTERVAL_SECONDS = 8.0
FAILURE_BACKOFF_BASE = 5.0
FAILURE_BACKOFF_MAX = 60.0
LEDGER_MAX_RECORDS = 200
LEDGER_VERSION = 1

#: 凭证/注册类失败：清内存 token，下次核对重新注册；不重试同一次提交。
CREDENTIAL_ERROR_CODES = frozenset({
    "unregistered_extension",
    "extension_credential_required",
    "extension_credential_mismatch",
    "lifecycle_stopped",
})
#: 授权类明确拒绝：立即把授权快照降为 needs_auth，不用旧版本重试或换目标。
AUTH_REJECTION_CODES = frozenset({
    "account_not_authorized",
    "authorization_changed",
    "capability_denied",
    "target_not_found",
    "role_not_found",
    "ambiguous_target",
    "invalid_target_id",
    "host_account_grant_required",
    "group_scope_forbidden",
})
#: 只保存这些宿主公开码；其余原始文本一律折成固定码。
_REGISTER_REJECTION_CODES = frozenset({
    "extension_instance_mismatch",
    "extension_id_already_registered",
    "host_account_grant_required",
    "capability_denied",
    "extension_credential_required",
    "extension_credential_mismatch",
})


def config_bool(plugin: Any, key: str) -> bool:
    """读本地布尔开关；读不到/异常一律按关闭处理。"""
    try:
        config = getattr(plugin, "config", None)
        if config is None:
            return False
        value = config.get(key, False)
    except Exception:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _exception_code(exc: BaseException, default: str = "host_error") -> str:
    """只取固定错误码或异常类名，绝不透传异常原文（可能含宿主细节/凭证）。"""
    if isinstance(exc, (PermissionError, LookupError, ValueError)):
        code = fixed_code(str(exc), default="")
        if code and code == str(exc).strip().lower():
            return code
    if isinstance(exc, TimeoutError):
        return "timeout"
    return default


def discover_companion(context: Any) -> dict[str, Any]:
    """按宿主推荐方式发现活跃的陪伴实例；返回白名单发现结果。

    - 只认 ``root_dir_name``（优先）或 ``name`` 精确等于 PC 插件目录名，且 ``activated is True``；
    - 取 ``star.star_cls.extension_api``，校验 ``api_version == companion.product.v1``；
    - ``version`` 只取活跃 Star 的公开元数据且匹配固定格式，取不到为 None。
    """
    result: dict[str, Any] = {"api": None, "state": "unavailable", "reason": "host_not_found", "version": None}
    if context is None:
        return result
    try:
        stars = list(context.get_all_stars() or [])
    except Exception:
        result["reason"] = "host_timeout"
        return result
    for star in stars:
        root = str(getattr(star, "root_dir_name", "") or "").strip()
        name = str(getattr(star, "name", "") or "").strip()
        if root:
            if root != PC_PLUGIN_NAME:
                continue
        elif name != PC_PLUGIN_NAME:
            continue
        if getattr(star, "activated", False) is not True:
            continue
        api = getattr(getattr(star, "star_cls", None), "extension_api", None)
        if api is None:
            # 找到了活跃的陪伴实例但没有产品门面：按产品 API 不符处理，不报错。
            return {"api": None, "state": "incompatible", "reason": "api_version_mismatch", "version": None}
        if str(getattr(api, "api_version", "") or "") != API_VERSION:
            return {"api": None, "state": "incompatible", "reason": "api_version_mismatch", "version": None}
        version = getattr(star, "version", None)
        clean_version = version if isinstance(version, str) and HOST_VERSION_RE.fullmatch(version) else None
        return {"api": api, "state": "connected", "reason": "", "version": clean_version}
    return result


class CepClient:
    """单个 BiliBot 插件实例的 CEP v2 客户端（内存凭证 + 白名单快照 + 持久化候选台账）。"""

    def __init__(self, plugin: Any, *, clock: Callable[[], float] | None = None,
                 submit_timeout: float = SUBMIT_TIMEOUT_SECONDS):
        self.plugin = plugin
        self._clock = clock or time.time
        self._submit_timeout = float(submit_timeout)
        # ── 仅内存凭证（不进 ProjectionState / DTO / 日志） ──
        self._api: Any = None
        self._token: str | None = None
        self._authorization_version: str = ""
        self._target: dict[str, str] = {}
        self._routine_handle: str | None = None
        # ── 白名单公开状态 ──
        self._state = ProjectionState()
        self._host_version_meta: str | None = None
        self._last_signal: dict[str, Any] = {"status": "", "code": ""}
        self._f1_last: dict[str, Any] = {"status": "", "code": "", "ingested": False}
        self._f2_last: dict[str, Any] = {"status": "", "code": ""}
        self._routine_registered = False
        self._routine_attempted = False
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._failures = 0
        self._last_attempt_at = 0.0

    # ── 本地开关 ─────────────────────────────────────────────────────────────
    def enabled(self) -> bool:
        return config_bool(self.plugin, CONFIG_KEY_PUSH)

    def f1_enabled(self) -> bool:
        return config_bool(self.plugin, CONFIG_KEY_ROLE_ACTIVITY_WRITE)

    def routine_enabled(self) -> bool:
        return config_bool(self.plugin, CONFIG_KEY_ROUTINE)

    def _is_active_callback(self) -> bool:
        """绑定到宿主注册的 is_active：插件停用或本地总闸关闭即不活跃。"""
        try:
            return (not self._stopped) and self.enabled()
        except Exception:
            return False

    def _routine_is_active(self) -> bool:
        try:
            return (not self._stopped) and self.enabled() and self.routine_enabled()
        except Exception:
            return False

    def _routine_is_available(self) -> bool:
        if not self._routine_is_active():
            return False
        checker = getattr(self.plugin, "_has_cookie", None)
        if callable(checker):
            try:
                if not checker():
                    return False
            except Exception:
                return False
        if not config_bool(self.plugin, "ENABLE_PROACTIVE"):
            return False
        task = getattr(self.plugin, "_proactive_task", None)
        if task is not None and not task.done():
            return False
        return True

    # ── 生命周期 ─────────────────────────────────────────────────────────────
    def start(self) -> None:
        """在插件 initialize 中调用：启动后台只读核对循环（单飞、有限退避）。"""
        self._stopped = False
        if self._task is not None and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._task = loop.create_task(self._run_loop())

    async def stop(self) -> None:
        """插件 terminate/停用：停后台、注销 routine 与扩展注册、清内存凭证。"""
        self._stopped = True
        task = self._task
        self._task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._disconnect(unregister=True)

    async def _run_loop(self) -> None:
        while not self._stopped:
            try:
                self.sync_if_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._failures += 1
            await asyncio.sleep(self._next_delay())

    def _health_interval(self) -> float:
        if self._failures <= 0:
            return HEALTH_INTERVAL_SECONDS
        return min(FAILURE_BACKOFF_MAX, FAILURE_BACKOFF_BASE * (2 ** min(self._failures - 1, 4)))

    def _next_delay(self) -> float:
        if not self.enabled():
            return 5.0
        return self._health_interval()

    def _disconnect(self, *, unregister: bool) -> None:
        api = self._api
        if unregister and api is not None:
            try:
                if self._routine_handle or self._routine_registered:
                    self._unregister_routine(api)
            except Exception:
                logger.debug("[BiliBot] CEP 注销 routine 失败（已忽略）")
            token = self._token
            if token:
                try:
                    api.unregister_extension(token)
                except Exception:
                    logger.debug("[BiliBot] CEP 注销扩展失败（已忽略）")
        self._clear_secrets()
        self._api = None
        self._host_version_meta = None
        self._state = ProjectionState()
        self._failures = 0
        self._last_attempt_at = 0.0

    def _clear_secrets(self) -> None:
        self._token = None
        self._authorization_version = ""
        self._target = {}
        self._routine_handle = None
        self._routine_registered = False
        self._routine_attempted = False

    def _clear_authorization(self) -> None:
        self._authorization_version = ""
        self._target = {}

    # ── 后台/按需核对 ────────────────────────────────────────────────────────
    def sync_if_due(self, *, force: bool = False) -> None:
        now = float(self._clock())
        if not self.enabled():
            if self._token is not None or self._api is not None or self._state.checked:
                self._disconnect(unregister=True)
            return
        if self._stopped:
            return
        if not force and self._last_attempt_at and (now - self._last_attempt_at) < self._health_interval():
            return
        self.sync_now()

    def sync_now(self) -> None:
        """立即做一次只读核对（发现→协商→按需注册→取回执→状态）。不发主动信号。"""
        now = float(self._clock())
        self._last_attempt_at = now
        if not self.enabled():
            self._disconnect(unregister=True)
            return
        try:
            self._sync_enabled(now)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._enter_host_failure("host_timeout", now)

    def _enter_host_failure(self, reason: str, now: float) -> None:
        self._clear_secrets()
        self._api = None
        self._state = ProjectionState(
            checked=True, host_state="unavailable", host_reason=reason, host_ack_at=None,
        )
        self._failures += 1

    def _sync_enabled(self, now: float) -> None:
        found = discover_companion(getattr(self.plugin, "context", None))
        api = found.get("api")
        if api is None:
            self._clear_secrets()
            self._api = None
            state, reason = found.get("state"), found.get("reason")
            if state not in {"incompatible", "unavailable"}:
                state, reason = "unavailable", "host_not_found"
            if reason not in {"api_version_mismatch", "host_timeout", "host_not_found"}:
                reason = "host_not_found"
            self._state = ProjectionState(checked=True, host_state=state, host_reason=reason)
            self._failures += 1
            return

        if api is not self._api:
            # 新宿主代：旧代凭证/授权/回执一律作废，重新注册。
            self._clear_secrets()
            self._api = api
            self._host_version_meta = found.get("version")
        else:
            self._host_version_meta = found.get("version")

        caps = api.capabilities()
        if not isinstance(caps, Mapping):
            raise ValueError("invalid capabilities")
        if str(caps.get("api_version") or "") != API_VERSION:
            self._drop_for_host_state("incompatible", "api_version_mismatch", now)
            return
        if str(caps.get("lifecycle_state") or "").strip().lower() == "stopped":
            self._drop_for_host_state("unavailable", "lifecycle_stopped", now)
            return

        data_caps = caps.get("extension_data_capabilities")
        data_caps = frozenset(
            str(item).strip().lower() for item in data_caps if isinstance(item, str) and item.strip()
        ) if isinstance(data_caps, (list, tuple, set, frozenset)) else frozenset()

        # 基础协商：只要 CEP v2 + register_extension 原语；失败即不注册。
        negotiation = api.negotiate_cep(client_versions=(CEP_VERSION,), required_primitives=("register_extension",))
        if not isinstance(negotiation, Mapping):
            raise ValueError("invalid negotiation")
        if negotiation.get("ok") is not True or str(negotiation.get("negotiated_version") or "") != CEP_VERSION:
            code = fixed_code(negotiation.get("reason") or negotiation.get("error"), "protocol_not_supported")
            if code == "lifecycle_stopped":
                self._drop_for_host_state("unavailable", "lifecycle_stopped", now)
            elif code == "api_version_mismatch":
                self._drop_for_host_state("incompatible", "api_version_mismatch", now)
            elif code in PROTOCOL_FAILURE_CODES:
                self._drop_for_host_state("incompatible", "protocol_not_supported", now, ack=True)
            else:
                self._drop_for_host_state("incompatible", "protocol_not_supported", now, ack=True)
            return

        push_advertised = PUSH_CAPABILITY in data_caps
        if push_advertised:
            push_neg = api.negotiate_cep(client_versions=(CEP_VERSION,), required_capabilities=(PUSH_CAPABILITY,))
            push_advertised = bool(
                isinstance(push_neg, Mapping) and push_neg.get("ok") is True
                and str(push_neg.get("negotiated_version") or "") == CEP_VERSION
            )
        submit_method = callable(getattr(api, "submit_proactive_signal", None))

        f1_method = callable(getattr(api, "record_video_watch", None))
        f1_advertised = f1_method and ROLE_ACTIVITY_WRITE_CAPABILITY in data_caps
        f2_methods = all(callable(getattr(api, name, None)) for name in (
            "register_routine", "unregister_routine", "list_routines",
        ))
        f2_advertised = (
            f2_methods
            and ROUTINE_REGISTER_CAPABILITY in data_caps
            and ROUTINE_EXECUTE_CAPABILITY in data_caps
        )

        declared: list[str] = []
        if PUSH_CAPABILITY in data_caps:
            declared.append(PUSH_CAPABILITY)
        if f1_advertised:
            declared.append(ROLE_ACTIVITY_WRITE_CAPABILITY)
        if f2_advertised:
            declared.extend([ROUTINE_REGISTER_CAPABILITY, ROUTINE_EXECUTE_CAPABILITY])

        common = dict(
            checked=True, host_state="connected", host_reason="",
            host_version=self._host_version_meta, cep_v2=True, host_ack_at=now,
            push_advertised=push_advertised, submit_method=submit_method,
            f1_advertised=f1_advertised, f1_method=f1_method,
            f2_advertised=f2_advertised, f2_methods=f2_methods,
        )

        registration_error = ""
        if self._token is None:
            registration_error = self._register(api, declared)
            if registration_error:
                # 宿主明确拒绝注册（例如插件实例尚未激活/ID 被占用）：保留真实码，不亮绿。
                self._state = self._registration_failure_state(common, registration_error)
                self._failures = 0
                return

        outcome = self._fetch_target(api)
        if outcome is None:
            raise ValueError("invalid target receipt")
        kind, payload = outcome
        if kind == "credential":
            # 旧 token 失效（宿主重载/插件替换）：丢凭证，本代只重新注册一次。
            self._clear_secrets()
            registration_error = self._register(api, declared)
            if registration_error:
                self._state = self._registration_failure_state(common, registration_error)
                self._failures = 0
                return
            outcome = self._fetch_target(api)
            if outcome is None:
                raise ValueError("invalid target receipt")
            kind, payload = outcome
            if kind == "credential":
                self._clear_secrets()
                if payload == "lifecycle_stopped":
                    self._state = ProjectionState(
                        **common, host_state="unavailable", host_reason="lifecycle_stopped",
                        host_ack_at=None, cep_v2=False, registered=False,
                    )
                else:
                    self._state = ProjectionState(
                        **common, registered=False, registration_error=fixed_code(payload, "unregistered_extension"),
                        auth_state="pending", auth_reason="",
                    )
                self._failures = 0
                return

        if kind == "authorized":
            self._authorization_version = payload["authorization_version"]
            self._target = payload["target"]
            scopes = tuple(sorted(payload["scopes"]))
            auth_state, auth_reason = "authorized", ""
        elif kind == "needs_auth":
            self._clear_authorization()
            scopes = ()
            auth_state, auth_reason = "needs_auth", payload
        else:  # pending（理论上不会走到）
            self._clear_authorization()
            scopes = ()
            auth_state, auth_reason = "pending", ""

        self._state = ProjectionState(
            **common, registered=True, registration_error="",
            auth_state=auth_state, auth_reason=auth_reason, auth_scopes=scopes,
        )
        self._failures = 0
        self._sync_routine(api)

    @staticmethod
    def _registration_failure_state(common: dict[str, Any], code: str) -> ProjectionState:
        if code == "lifecycle_stopped":
            merged = dict(common)
            merged.update(
                host_state="unavailable", host_reason="lifecycle_stopped",
                host_ack_at=None, cep_v2=False, registered=False, registration_error="",
                auth_state="pending", auth_reason="",
            )
            return ProjectionState(**merged)
        if code == "host_error":
            merged = dict(common)
            merged.update(
                host_state="unavailable", host_reason="host_timeout",
                host_ack_at=None, cep_v2=False, registered=False, registration_error="",
                auth_state="pending", auth_reason="",
            )
            return ProjectionState(**merged)
        return ProjectionState(
            **common, registered=False, registration_error=code,
            auth_state="pending", auth_reason="",
        )

    def _drop_for_host_state(self, host_state: str, reason: str, now: float, *, ack: bool = False) -> None:
        self._clear_secrets()
        self._api = None
        self._state = ProjectionState(
            checked=True, host_state=host_state, host_reason=reason,
            host_ack_at=now if ack else None, cep_v2=False,
        )
        self._failures += 1

    def _register(self, api: Any, declared: list[str]) -> str:
        """注册当前代扩展；成功返回空串，失败返回固定码（绝不记录 token/异常原文）。"""
        try:
            token = api.register_extension(
                PLUGIN_ID,
                capabilities=tuple(declared),
                plugin=self.plugin,
                plugin_id=PLUGIN_ID,
                is_active=self._is_active_callback,
            )
        except PermissionError as exc:
            code = _exception_code(exc, "register_rejected")
            if code not in _REGISTER_REJECTION_CODES:
                code = "register_rejected"
            logger.debug(f"[BiliBot] CEP 注册被拒：{code}")
            return code
        except ValueError as exc:
            raw = str(exc).strip().lower()
            if "stopped" in raw or "closed" in raw:
                logger.debug("[BiliBot] CEP 注册失败：宿主已停止")
                return "lifecycle_stopped"
            logger.debug("[BiliBot] CEP 注册参数被拒：register_rejected")
            return "register_rejected"
        except Exception:
            logger.debug("[BiliBot] CEP 注册调用异常：host_error")
            return "host_error"
        if not isinstance(token, str) or not token.strip():
            return "host_error"
        self._token = token.strip()
        self._routine_handle = None
        self._routine_registered = False
        self._routine_attempted = False
        self._f1_last = {"status": "", "code": "", "ingested": False}
        logger.info(f"[BiliBot] CEP 已注册 extension_id={PLUGIN_ID} capabilities={','.join(declared) or '-'}")
        return ""

    def _fetch_target(self, api: Any) -> tuple[str, Any] | None:
        """调 get_extension_target。返回 (kind, payload)：authorized/needs_auth/credential。"""
        result = api.get_extension_target(extension_id=PLUGIN_ID, extension_token=self._token)
        if not isinstance(result, Mapping):
            return None
        if result.get("ok") is True:
            version = result.get("authorization_version")
            caps = result.get("capabilities")
            ids = {
                key: str(result.get(key) or "").strip()
                for key in ("user_id", "role_id", "window_id", "account_id")
            }
            if not isinstance(version, str) or not version.strip() or not isinstance(caps, (list, tuple, set, frozenset)):
                return None
            allowed = {
                str(item).strip().lower() for item in caps if isinstance(item, str) and item.strip()
            }
            # 只保留已知能力名；不认识的宿主自由文本不进快照/状态。
            known = allowed & (set(CATALOG_IDS) | {
                ROLE_ACTIVITY_WRITE_CAPABILITY, ROUTINE_REGISTER_CAPABILITY, ROUTINE_EXECUTE_CAPABILITY,
            })
            if not ids["user_id"] or not ids["role_id"] or not ids["window_id"]:
                return None
            return "authorized", {
                "authorization_version": version.strip(),
                "target": ids,
                "scopes": known,
            }
        code = fixed_code(result.get("error") or result.get("reason"), "authorization_required")
        if code in CREDENTIAL_ERROR_CODES:
            return "credential", code
        if code == "lifecycle_stopped":
            return "credential", code
        return "needs_auth", code

    # ── F2：routine 登记（宿主级能力，不代表窗口已授权执行） ─────────────────
    def _sync_routine(self, api: Any) -> None:
        state = self._state
        if not (state.registered and state.f2_advertised and state.f2_methods):
            return
        if not self.routine_enabled():
            if self._routine_registered or self._routine_handle:
                self._unregister_routine(api)
            return
        if self._routine_registered or self._routine_handle:
            if not self._state.f2_registered:
                self._state = replace(self._state, f2_registered=True, f2_reason="")
            return
        if self._routine_attempted:
            return
        self._routine_attempted = True
        try:
            listed = api.list_routines()
            if isinstance(listed, (list, tuple)):
                for item in listed:
                    if (isinstance(item, Mapping) and item.get("routine_id") == ROUTINE_ID
                            and item.get("extension_id") == PLUGIN_ID and item.get("active") is True):
                        # 同代已经登记（例如上次响应丢失）：不重复登记，等下次换代/停用再处理。
                        self._routine_registered = True
                        self._f2_last = {"status": "registered", "code": ""}
                        self._state = replace(self._state, f2_registered=True, f2_reason="")
                        return
            handle = api.register_routine(
                ROUTINE_ID,
                extension_id=PLUGIN_ID,
                extension_token=self._token,
                title=ROUTINE_TITLE,
                detail=ROUTINE_DETAIL,
                presence=ROUTINE_PRESENCE,
                description=ROUTINE_DESCRIPTION,
                min_minutes=ROUTINE_MIN_MINUTES,
                max_minutes=ROUTINE_MAX_MINUTES,
                runner=self.run_routine,
                is_available=self._routine_is_available,
                is_active=self._routine_is_active,
            )
            self._routine_handle = handle.strip() if isinstance(handle, str) and handle.strip() else None
            self._routine_registered = True
            self._f2_last = {"status": "registered", "code": ""}
            self._state = replace(self._state, f2_registered=True, f2_reason="")
            logger.info(f"[BiliBot] CEP routine 已登记 routine_id={ROUTINE_ID}")
        except Exception as exc:
            code = _exception_code(exc, "register_failed")
            if code == "routine_already_registered":
                self._routine_registered = True
                self._f2_last = {"status": "listed", "code": ""}
                self._state = replace(self._state, f2_registered=True, f2_reason="")
            else:
                if code not in {"routine_id_conflict", "extension_credential_mismatch",
                                "extension_credential_required", "unregistered_extension", "capability_denied"}:
                    code = "register_failed"
                self._f2_last = {"status": "failed", "code": code}
                self._state = replace(self._state, f2_registered=False, f2_reason=code)
                logger.debug(f"[BiliBot] CEP routine 登记失败：{code}")

    def _unregister_routine(self, api: Any) -> None:
        handle = self._routine_handle
        try:
            if handle:
                api.unregister_routine(handle)
            elif self._routine_registered and self._token:
                api.unregister_routine(ROUTINE_ID, extension_id=PLUGIN_ID, extension_token=self._token)
        except Exception:
            logger.debug("[BiliBot] CEP routine 注销调用失败（已忽略）")
        self._routine_handle = None
        self._routine_registered = False
        self._routine_attempted = False
        self._f2_last = {"status": "unregistered", "code": ""}
        if self._state.f2_registered or self._state.f2_reason:
            self._state = replace(self._state, f2_registered=False, f2_reason="")

    # ── 只读快照 / 诊断 ──────────────────────────────────────────────────────
    def public_state(self) -> ProjectionState:
        """返回白名单状态的拷贝（不含任何凭证）。"""
        return replace(self._state, auth_scopes=tuple(self._state.auth_scopes))

    def snapshot(self) -> dict[str, Any]:
        """P-03 DTO；纯读，不调用宿主、不修改状态。"""
        now = float(self._clock())
        return build_status_dto(self.public_state(), now=now, local_enabled=self.enabled())

    def diagnostics(self) -> dict[str, Any]:
        """内部诊断（不进 P-03 DTO）：含 F1/F2 真实状态与最近一次回执码。"""
        now = float(self._clock())
        state = self.public_state()
        local = self.enabled()
        dto = build_status_dto(state, now=now, local_enabled=local)
        push = dto["capabilities"][0]
        f1 = feature_view(state, now=now, local_enabled=local, feature="f1",
                          feature_enabled=self.f1_enabled())
        f2 = feature_view(state, now=now, local_enabled=local, feature="f2",
                          feature_enabled=self.routine_enabled())
        return {
            "host": {
                "state": dto["host"]["state"],
                "id": dto["host"]["id"],
                "version": dto["host"]["version"],
                "cep_v2": bool(state.cep_v2 and dto["host"]["state"] == "connected"),
                "reason": state.host_reason,
            },
            "registered": bool(state.registered),
            "registration_error": state.registration_error,
            "authorization": dto["authorization"],
            "proactive_signal": {
                "state": push["state"], "evidence": push["evidence"], "reason": push["reason"],
                "last_status": self._last_signal.get("status", ""),
                "last_code": self._last_signal.get("code", ""),
            },
            "f1": {
                **f1,
                "last_status": self._f1_last.get("status", ""),
                "last_code": self._f1_last.get("code", ""),
                "last_ingested": bool(self._f1_last.get("ingested")),
            },
            "f2": {
                **f2,
                "registered": bool(state.f2_registered),
                "execution_authorized": ROUTINE_EXECUTE_CAPABILITY in state.auth_scopes,
                "last_status": self._f2_last.get("status", ""),
                "last_code": self._f2_last.get("code", ""),
            },
        }

    # ── 候选台账（只存最小状态，不存凭证） ───────────────────────────────────
    def _ledger_path(self) -> str:
        return CEP_LINK_STATE_FILE

    def _load_ledger(self) -> dict[str, Any]:
        data: Any = {}
        loader = getattr(self.plugin, "_load_json", None)
        if callable(loader):
            try:
                data = loader(self._ledger_path(), {})
            except Exception:
                data = {}
        if not isinstance(data, Mapping):
            data = {}
        raw = data.get("candidates")
        candidates: dict[str, dict[str, Any]] = {}
        if isinstance(raw, Mapping):
            for key, value in raw.items():
                if isinstance(key, str) and isinstance(value, Mapping):
                    candidates[key] = dict(value)
        order = [key for key in (data.get("order") or []) if key in candidates]
        for key in candidates:
            if key not in order:
                order.append(key)
        return {"version": LEDGER_VERSION, "candidates": candidates, "order": order[-LEDGER_MAX_RECORDS:]}

    def _save_ledger(self, ledger: dict[str, Any]) -> bool:
        saver = getattr(self.plugin, "_save_json", None)
        if not callable(saver):
            return False
        order = [key for key in ledger.get("order", []) if key in ledger["candidates"]][-LEDGER_MAX_RECORDS:]
        for key in list(ledger["candidates"]):
            if key not in order:
                del ledger["candidates"][key]
        ledger["order"] = order
        try:
            saver(self._ledger_path(), ledger)
            return True
        except Exception:
            logger.debug("[BiliBot] CEP 候选台账写入失败")
            return False

    @staticmethod
    def _local_day(now: float) -> str:
        return datetime.fromtimestamp(float(now)).strftime("%Y%m%d")

    def _within_local_limits(self, ledger: Mapping[str, Any], now: float) -> tuple[bool, str]:
        config = getattr(self.plugin, "config", None)
        try:
            gap = max(0, int(config.get("RECOMMEND_OWNER_MIN_GAP_MINUTES", 120)))
        except Exception:
            gap = 120
        records = [item for item in ledger.get("candidates", {}).values() if isinstance(item, Mapping)]
        last_at = max((float(item.get("at") or 0.0) for item in records), default=0.0)
        if gap and last_at and (now - last_at) < gap * 60:
            return False, "min_gap"
        try:
            limit = max(0, int(config.get("RECOMMEND_OWNER_DAILY_LIMIT", 3)))
        except Exception:
            limit = 3
        if limit:
            today = self._local_day(now)
            used = sum(1 for item in records if str(item.get("day") or "") == today)
            if used >= limit:
                return False, "daily_limit"
        return True, ""

    def _push_ready(self, now: float) -> tuple[bool, str]:
        state = self._state
        if not state.checked or state.host_state != "connected":
            return False, "not_ready"
        if state.host_ack_at is None or not (0.0 <= now - state.host_ack_at < HOST_ACK_TTL):
            return False, "stale"
        if not state.push_advertised:
            return False, "capability_not_advertised"
        if not state.submit_method:
            return False, "method_missing"
        if not state.registered:
            return False, state.registration_error or "not_registered"
        if state.auth_state == "needs_auth":
            return False, state.auth_reason or "needs_auth"
        if state.auth_state != "authorized":
            return False, "pending"
        if PUSH_CAPABILITY not in state.auth_scopes:
            return False, "capability_denied"
        if not self._token or not self._authorization_version or not self._target:
            return False, "not_ready"
        return True, ""

    # ── 主动信号（C-3 push，仅入队） ─────────────────────────────────────────
    async def publish_watch_recommendation(self, candidate: Mapping[str, Any]) -> dict[str, Any]:
        """提交一条高分观看候选。只把 accepted=True 记作已入队；未知/拒绝一律不重发。"""
        now = float(self._clock())
        if self._stopped or not self.enabled():
            return {"status": "blocked", "code": "local_switch_off", "contact_id": ""}
        key = str(candidate.get("idempotency_key") or "").strip()
        signal_id = str(candidate.get("signal_id") or "").strip()
        summary = str(candidate.get("summary") or "").strip()
        if not key or not signal_id or not summary:
            return {"status": "blocked", "code": "invalid_candidate", "contact_id": ""}

        ready, why = self._push_ready(now)
        if not ready:
            self.sync_if_due(force=True)
            now = float(self._clock())
            ready, why = self._push_ready(now)
            if not ready:
                self._last_signal = {"status": "blocked", "code": why}
                return {"status": "blocked", "code": why, "contact_id": ""}

        ledger = self._load_ledger()
        existing = ledger["candidates"].get(key)
        if existing is not None:
            return {
                "status": "blocked",
                "code": "already_attempted",
                "previous_status": fixed_code(existing.get("status"), "unknown"),
                "contact_id": "",
            }
        allowed, limit_code = self._within_local_limits(ledger, now)
        if not allowed:
            self._last_signal = {"status": "blocked", "code": limit_code}
            return {"status": "blocked", "code": limit_code, "contact_id": ""}

        api = self._api
        token = self._token
        auth_version = self._authorization_version
        target = dict(self._target)
        if api is None or not token or not auth_version or not target:
            return {"status": "blocked", "code": "not_ready", "contact_id": ""}

        record = {
            "status": "submitting",
            "signal_id": signal_id,
            "bvid": str(candidate.get("bvid") or "")[:32],
            "day": str(candidate.get("day") or self._local_day(now)),
            "code": "",
            "contact_id": "",
            "at": now,
            "updated_at": now,
        }
        ledger["candidates"][key] = record
        ledger["order"].append(key)
        if not self._save_ledger(ledger):
            # 无法持久化 submitting：不把可能无法抑制重放的候选交给宿主。
            ledger["candidates"].pop(key, None)
            ledger["order"] = [item for item in ledger["order"] if item != key]
            return {"status": "blocked", "code": "ledger_unavailable", "contact_id": ""}

        def _finish(status: str, code: str = "", contact_id: str = "") -> dict[str, Any]:
            record.update(status=status, code=code, contact_id=contact_id, updated_at=float(self._clock()))
            self._save_ledger(ledger)
            self._last_signal = {"status": status, "code": code}
            if status in {"queued", "deduplicated"}:
                logger.info(f"[BiliBot] CEP 候选已交宿主（{status}）：{record['bvid'] or signal_id}")
            elif status == "rejected":
                logger.info(f"[BiliBot] CEP 候选被宿主拒绝（{code}）：{record['bvid'] or signal_id}")
            elif status == "unknown":
                logger.warning(f"[BiliBot] CEP 候选结果未知（{code}），不重发：{record['bvid'] or signal_id}")
            return {"status": status, "code": code, "contact_id": contact_id}

        try:
            pending = api.submit_proactive_signal(
                signal_id,
                extension_id=PLUGIN_ID,
                extension_token=token,
                authorization_version=auth_version,
                user_id=target["user_id"],
                account_id=target.get("account_id", ""),
                role_id=target["role_id"],
                window_id=target["window_id"],
                source_plugin=SOURCE_PLUGIN,
                purpose="chat",
                summary=summary[:500],
                facts=dict(candidate.get("facts") or {}),
                urgency="ambient",
                ttl_seconds=int(candidate.get("ttl_seconds") or 1800),
                idempotency_key=key,
            )
            if inspect.isawaitable(pending):
                response = await asyncio.wait_for(pending, timeout=self._submit_timeout)
            else:
                response = pending
        except asyncio.CancelledError:
            record.update(status="unknown", code="cancelled", updated_at=float(self._clock()))
            self._save_ledger(ledger)
            raise
        except asyncio.TimeoutError:
            return _finish("unknown", "submit_timeout")
        except Exception as exc:
            return _finish("unknown", _exception_code(exc, "submit_error"))

        if not isinstance(response, Mapping):
            return _finish("unknown", "invalid_response")
        contact_id = response.get("contact_id")
        contact = contact_id.strip()[:120] if isinstance(contact_id, str) else ""
        if response.get("ok") is True and response.get("accepted") is True:
            return _finish("queued", "", contact)
        if response.get("accepted") is False and response.get("deduplicated") is True:
            return _finish("deduplicated", "duplicate_idempotency_key", contact)
        if response.get("ok") is False or response.get("accepted") is False:
            code = fixed_code(response.get("error") or response.get("reason"), "rejected")
            result = _finish("rejected", code)
            self._after_rejection(code)
            return result
        return _finish("unknown", "ambiguous_response")

    def _after_rejection(self, code: str) -> None:
        now = float(self._clock())
        if code in CREDENTIAL_ERROR_CODES:
            if code == "lifecycle_stopped":
                self._clear_secrets()
                self._api = None
                self._state = ProjectionState(checked=True, host_state="unavailable",
                                              host_reason="lifecycle_stopped")
            else:
                self._clear_secrets()
                self._state = replace(
                    self._state, registered=False, registration_error="",
                    auth_state="pending", auth_reason="", auth_scopes=(),
                    f2_registered=False, f2_reason="",
                )
            return
        if code in AUTH_REJECTION_CODES:
            self._clear_authorization()
            self._state = replace(
                self._state, host_ack_at=now, auth_state="needs_auth", auth_reason=code, auth_scopes=(),
            )

    # ── F1：record_video_watch ────────────────────────────────────────────────
    def f1_ready(self) -> tuple[bool, str]:
        if self._stopped or not self.enabled():
            return False, "local_switch_off"
        if not self.f1_enabled():
            return False, "local_switch_off"
        now = float(self._clock())
        state = self._state
        if not state.checked:
            return False, "awaiting_host_ack"
        if state.host_state != "connected":
            return False, state.host_reason or "host_not_found"
        if state.host_ack_at is None or not (0.0 <= now - state.host_ack_at < HOST_ACK_TTL):
            return False, "host_ack_stale"
        if not state.f1_advertised:
            return False, "capability_not_advertised"
        if not state.f1_method:
            return False, "method_missing"
        if state.registration_error:
            return False, state.registration_error
        if not state.registered:
            return False, "handshake_in_progress"
        if state.auth_state == "needs_auth":
            return False, state.auth_reason or "needs_auth"
        if state.auth_state != "authorized":
            return False, "pending"
        if ROLE_ACTIVITY_WRITE_CAPABILITY not in state.auth_scopes:
            return False, "capability_denied"
        return True, ""

    def f1_claims_legacy_memory(self) -> bool:
        """F1 真正启用且已获授权时，旧陪伴记忆写入必须让位（不双写同一经历）。"""
        if not self.f1_enabled():
            return False
        ready, _why = self.f1_ready()
        if not ready:
            self.sync_if_due(force=True)
            ready, _why = self.f1_ready()
        return ready

    async def record_video_watch(self, fact: Mapping[str, Any]) -> dict[str, Any]:
        """F1：上报一次已完成的观看事实；失败静默、不重试，不伪成功。"""
        now = float(self._clock())
        if self._stopped or not self.enabled():
            return {"status": "blocked", "code": "local_switch_off"}
        if not self.f1_enabled():
            return {"status": "disabled", "code": "local_switch_off"}
        ready, why = self.f1_ready()
        if not ready:
            self.sync_if_due(force=True)
            now = float(self._clock())
            ready, why = self.f1_ready()
            if not ready:
                self._f1_last = {"status": "blocked", "code": why, "ingested": False}
                return {"status": "blocked", "code": why}
        api = self._api
        token = self._token
        auth_version = self._authorization_version
        target = dict(self._target)
        if api is None or not token or not auth_version or not target:
            return {"status": "blocked", "code": "not_ready"}

        watch_id = str(fact.get("watch_id") or "").strip()
        if not watch_id or len(watch_id) > 120:
            return {"status": "rejected", "code": "invalid_watch_id"}
        video_ref = str(fact.get("video_ref") or "").strip()[:200]
        evidence = str(fact.get("evidence") or "full").strip().lower()
        if evidence not in {"full", "partial", "subtitles", "audio"}:
            evidence = "full"
        watched_at = datetime.fromtimestamp(now, tz=timezone.utc).isoformat().replace("+00:00", "Z")

        try:
            pending = api.record_video_watch(
                watch_id,
                extension_id=PLUGIN_ID,
                extension_token=token,
                authorization_version=auth_version,
                user_id=target["user_id"],
                account_id=target.get("account_id", ""),
                role_id=target["role_id"],
                window_id=target["window_id"],
                video_ref=video_ref,
                watched_at=watched_at,
                evidence=evidence,
                title=str(fact.get("title") or "")[:80],
                summary=str(fact.get("summary") or "")[:160],
                reflection=str(fact.get("reflection") or "")[:80],
            )
            response = await asyncio.wait_for(pending, timeout=self._submit_timeout) if inspect.isawaitable(pending) else pending
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self._f1_last = {"status": "unknown", "code": "timeout", "ingested": False}
            return {"status": "unknown", "code": "timeout"}
        except Exception as exc:
            code = _exception_code(exc, "host_error")
            self._f1_last = {"status": "unknown", "code": code, "ingested": False}
            return {"status": "unknown", "code": code}

        if not isinstance(response, Mapping):
            self._f1_last = {"status": "unknown", "code": "invalid_response", "ingested": False}
            return {"status": "unknown", "code": "invalid_response"}
        status = str(response.get("status") or "").strip().lower()
        code = fixed_code(response.get("error") or response.get("reason"), "")
        if status not in {"recorded", "duplicate", "conflict", "rejected", "retryable"}:
            status = "unknown"
            code = code or "invalid_response"
        result = {
            "status": status,
            "code": code,
            "recorded": response.get("recorded") is True,
            "duplicate": response.get("duplicate") is True,
            "ingested": response.get("ingested") is True,
        }
        self._f1_last = {"status": status, "code": code, "ingested": result["ingested"]}
        if status in {"rejected", "retryable", "conflict"}:
            self._after_rejection(code)
        elif code in AUTH_REJECTION_CODES | CREDENTIAL_ERROR_CODES:
            self._after_rejection(code)
        if status == "recorded":
            logger.info(f"[BiliBot] CEP F1 已记录观看经历（ingested={result['ingested']}）")
        elif status == "duplicate":
            logger.info("[BiliBot] CEP F1 重复观看事实已去重")
        elif status in {"conflict", "rejected", "retryable"}:
            logger.debug(f"[BiliBot] CEP F1 未记录（{status}/{code or '-'}）")
        return result

    # ── F2：宿主日程 routine runner ───────────────────────────────────────────
    async def run_routine(self, request: Any) -> dict[str, Any]:
        """宿主派发的 routine 请求（companion.external-routine.v1）。

        只执行插件自己的主动看视频流程；返回宿主约定的
        ``{status, reason, watch_event_id, share_intent}``。失败/取消按契约。
        """
        if not isinstance(request, Mapping):
            return {"status": "skipped", "reason": "invalid_request", "watch_event_id": "", "share_intent": False}
        if request.get("routine_id") != ROUTINE_ID:
            return {"status": "skipped", "reason": "routine_mismatch", "watch_event_id": "", "share_intent": False}
        if not self._routine_is_active():
            return {"status": "skipped", "reason": "disabled", "watch_event_id": "", "share_intent": False}
        gate = getattr(self.plugin, "_proactive_gate_reason", None)
        if callable(gate):
            try:
                ok, _text = gate()
            except Exception:
                ok = False
            if not ok:
                return {"status": "skipped", "reason": "not_available", "watch_event_id": "", "share_intent": False}

        def _watch_ids() -> set[str]:
            loader = getattr(self.plugin, "_load_json", None)
            watch_log = loader(WATCH_LOG_FILE, []) if callable(loader) else []
            return {
                str(item.get("watch_id")) for item in (watch_log if isinstance(watch_log, list) else [])
                if isinstance(item, Mapping) and item.get("watch_id")
            }

        before = _watch_ids()
        runner = getattr(self.plugin, "_run_proactive_inner", None)
        if not callable(runner):
            return {"status": "failed", "reason": "runner_unavailable", "watch_event_id": "", "share_intent": False}
        execution_id = str(request.get("execution_id") or "")[:96]
        try:
            skipped = await runner(max_watch=1, request_id=f"routine:{execution_id}" if execution_id else "routine")
        except asyncio.CancelledError:
            return {"status": "cancelled", "reason": "cancelled", "watch_event_id": "", "share_intent": False}
        except Exception:
            logger.debug("[BiliBot] CEP routine 执行异常，已按失败回报宿主")
            return {"status": "failed", "reason": "watch_failed", "watch_event_id": "", "share_intent": False}

        loader = getattr(self.plugin, "_load_json", None)
        watch_log = loader(WATCH_LOG_FILE, []) if callable(loader) else []
        new_entries = [
            item for item in (watch_log if isinstance(watch_log, list) else [])
            if isinstance(item, Mapping) and item.get("watch_id") and str(item.get("watch_id")) not in before
            and not str(item.get("evaluation_status") or "") == "failed"
        ]
        if new_entries:
            entry = new_entries[-1]
            return {
                "status": "completed",
                "reason": "watched",
                "watch_event_id": str(entry.get("watch_id"))[:160],
                "share_intent": bool(entry.get("recommend_reason")),
            }
        return {"status": "skipped", "reason": "no_video_watched", "watch_event_id": "", "share_intent": False}
