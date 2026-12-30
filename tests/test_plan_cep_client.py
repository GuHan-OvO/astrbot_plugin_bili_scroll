"""C-3/C-4 CEP 客户端契约测试（只对假宿主，不依赖真实网络或真实陪伴插件）。

覆盖：发现/协商/注册、窗口授权前 needs_auth → 授权后可提交、宿主重载后重新注册、
无授权/无能力不提交、信号内容与幂等、未知结果不重发、F1 与 F2 基本约定、状态脱敏。
"""
from __future__ import annotations

import asyncio
import copy
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
for _p in (ROOT, HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from fakes.companion_host import (  # noqa: E402
    FakeCompanionHost,
    ForkCompanionHost,
)
from core import config as core_config  # noqa: E402
from core.companion_cep import (  # noqa: E402
    CepClient,
    PLUGIN_ID,
    ROUTINE_ID,
    build_watch_candidate,
    build_watch_fact,
    discover_companion,
)

PC_NAME = "astrbot_plugin_private_companion"


def make_star(host, *, root_dir_name=PC_NAME, name=PC_NAME, activated=True, version="7.6.7"):
    return types.SimpleNamespace(
        root_dir_name=root_dir_name,
        name=name,
        activated=activated,
        version=version,
        star_cls=types.SimpleNamespace(extension_api=host),
    )


class FakeStarContext:
    def __init__(self, stars=None):
        self.stars = list(stars or [])

    def get_all_stars(self):
        return list(self.stars)


class StubPlugin:
    """最小插件替身：配置 + 内存 JSON 文件 + 可选主动流程桩。"""

    def __init__(self, config=None, *, watch_result="skipped"):
        self.config = {
            "CEP_LINK_ENABLE": True,
            "RECOMMEND_OWNER_MIN_SCORE": 7,
            "RECOMMEND_OWNER_DAILY_LIMIT": 3,
            "RECOMMEND_OWNER_MIN_GAP_MINUTES": 0,
            "ENABLE_PROACTIVE": True,
            "SESSDATA": "canary-sessdata",
            **(config or {}),
        }
        self.files: dict[str, object] = {}
        self.context = FakeStarContext([])
        self._proactive_task = None
        self.proactive_calls: list[dict] = []
        self.watch_result = watch_result
        self.fail_proactive = False

    def _has_cookie(self):
        return True

    def _load_json(self, path, default=None):
        return copy.deepcopy(self.files.get(str(path), default))

    def _save_json(self, path, value):
        self.files[str(path)] = copy.deepcopy(value)

    def _proactive_gate_reason(self, *, check_task=True):
        return True, ""

    async def _run_proactive_inner(self, max_watch=None, max_comment=None, request_id=""):
        self.proactive_calls.append({"max_watch": max_watch, "request_id": request_id})
        if self.fail_proactive:
            raise RuntimeError("canary-proactive-failure")
        if self.watch_result == "completed":
            entries = self._load_json(core_config.WATCH_LOG_FILE, [])
            entries.append({
                "time": "2026-12-30 08:00", "bvid": "BV1test00001",
                "watch_id": "watch_routine_0001", "score": 8.5,
                "recommend_reason": "想分享这个机关",
                "evaluation_status": "ok", "content_summary": "榫卯抽屉",
            })
            self._save_json(core_config.WATCH_LOG_FILE, entries)
            self.watch_result = "skipped"
            return None
        return "今天看过了"


def make_client(plugin, host, *, clock=None):
    plugin.context = FakeStarContext([make_star(host)])
    host.install_plugin(PLUGIN_ID, plugin)
    client = CepClient(plugin, clock=clock or (lambda: host.now))
    plugin._cep_client = client
    return client


def make_candidate(host, *, bvid="BV1test00001", title="木工抽屉制作", score=8.5,
                   review="抽屉合拢时看懂了榫头", content="先切木料，再做榫卯，最后演示抽屉合拢。"):
    plugin = getattr(host, "_test_plugin", None)
    candidate = build_watch_candidate(
        plugin, bvid=bvid, title=title, score=score, review=review,
        content_summary=content, now=host.now,
    )
    assert candidate is not None
    return candidate


class CepClientDiscoveryAndAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.host = FakeCompanionHost()
        self.plugin = StubPlugin()
        self.host._test_plugin = self.plugin
        self.client = make_client(self.plugin, self.host)

    def _grant(self, *, capabilities=None, user_id="u1", role_id="r1", window_id="w1", account_id=""):
        # 管理员保存窗口授权前，扩展必须已经注册；先做一次核对。
        if PLUGIN_ID not in self.host._registrations:
            self.client.sync_now()
        return self.host.grant_window(
            PLUGIN_ID, user_id=user_id, role_id=role_id, window_id=window_id,
            account_id=account_id, capabilities=capabilities,
        )

    def _snapshot(self):
        return self.client.snapshot()

    def _push(self, dto=None):
        dto = dto or self._snapshot()
        return dto["capabilities"][0]

    async def test_发现只认活跃且目录名匹配的陪伴实例(self):
        # 显示名对、目录名不对 → 不认
        wrong_root = make_star(self.host, root_dir_name="other_plugin", name=PC_NAME)
        self.assertEqual(discover_companion(FakeStarContext([wrong_root]))["api"], None)
        # 目录名对但未激活 → 不认
        inactive = make_star(self.host, activated=False)
        self.assertEqual(discover_companion(FakeStarContext([inactive]))["api"], None)
        # 目录名对（优先于显示名）且激活 → 认
        right_root = make_star(self.host, root_dir_name=PC_NAME, name="随便的显示名")
        found = discover_companion(FakeStarContext([right_root]))
        self.assertIs(found["api"], self.host)
        self.assertEqual(found["version"], "7.6.7")
        # 没有 root_dir_name 时退回 name
        legacy = make_star(self.host, root_dir_name="", name=PC_NAME)
        self.assertIs(discover_companion(FakeStarContext([legacy]))["api"], self.host)
        # 版本非法 → None
        bad_ver = make_star(self.host, version="7.6.7 / canary")
        self.assertIsNone(discover_companion(FakeStarContext([bad_ver]))["version"])
        # API 版本不符 → incompatible，不给 facade
        bad_api = FakeCompanionHost()
        bad_api.api_version = "companion.product.v0"
        found = discover_companion(FakeStarContext([make_star(bad_api)]))
        self.assertIsNone(found["api"])
        self.assertEqual(found["state"], "incompatible")
        self.assertEqual(found["reason"], "api_version_mismatch")

    async def test_开关关闭时全非绿且不调用宿主(self):
        self.plugin.config["CEP_LINK_ENABLE"] = False
        dto = self._snapshot()
        self.assertEqual(self.host.call_log, [])
        self.assertEqual(dto["host"], {"id": None, "version": None, "state": "unavailable"})
        self.assertEqual(dto["authorization"], {"state": "unavailable", "windows": None, "scopes": [], "expires_at": None})
        push = self._push(dto)
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("disabled", "local_only", "local_switch_off"))
        self.assertEqual(push["config_key"], "CEP_LINK_ENABLE")
        self.assertEqual([row["state"] for row in dto["capabilities"][1:]], [
            "disabled", "disabled", "disabled", "disabled", "disabled", "disabled",
            "unsupported", "unsupported", "disabled",
        ])
        self.assertNotIn("enabled", [row["state"] for row in dto["capabilities"]])
        self.client.sync_now()
        self.assertEqual(self.host.call_log, [])
        self.assertIsNone(self.client._token)

    async def test_开闸未握手为pending_注册后未授权为needs_auth(self):
        dto = self._snapshot()
        self.assertEqual(dto["host"]["state"], "unavailable")
        self.assertEqual(dto["authorization"]["state"], "pending")
        self.assertIsNone(dto["authorization"]["windows"])
        push = self._push(dto)
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("pending", "local_only", "awaiting_host_ack"))
        self.assertEqual(self.host.call_log, [])

        self.client.sync_now()
        self.assertIn("register_extension", self.host.call_log)
        self.assertIn("get_extension_target", self.host.call_log)
        reg = self.host._registrations[PLUGIN_ID]
        self.assertEqual(set(reg.capabilities), {"proactive.signal"})
        self.assertEqual(reg.plugin_id, PLUGIN_ID)
        self.assertIs(reg.plugin, self.plugin)
        self.assertTrue(self.client._token and self.client._token != "")
        self.assertTrue(self.client.diagnostics()["registered"])

        dto = self._snapshot()
        self.assertEqual(dto["host"], {"id": "private_companion.v2", "version": "7.6.7", "state": "connected"})
        self.assertEqual(dto["authorization"], {"state": "needs_auth", "windows": 0, "scopes": [], "expires_at": None})
        push = self._push(dto)
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("needs_auth", "host_ack", "account_not_authorized"))
        self.assertTrue(dto["ok"])
        self.assertEqual([row["state"] for row in dto["capabilities"] if row["state"] == "enabled"], [])

    async def test_授权后唯一绿色且提交内容合规幂等(self):
        self._grant(user_id="u-canary-uid", role_id="role-canary-rid",
            window_id="win-canary-wid", capabilities=("proactive.signal",),
        )
        self.client.sync_now()
        dto = self._snapshot()
        self.assertEqual(dto["authorization"], {
            "state": "authorized", "windows": 1, "scopes": ["proactive.signal"], "expires_at": None,
        })
        self.assertEqual(dto["role"], {"id": None, "name": None})
        enabled = [row["id"] for row in dto["capabilities"] if row["state"] == "enabled"]
        self.assertEqual(enabled, ["proactive.signal"])
        push = self._push(dto)
        self.assertEqual((push["evidence"], push["reason"]), ("host_ack", ""))
        self.assertIn("仅入队", push["title"])

        candidate = make_candidate(self.host)
        self.assertLessEqual(len(candidate["summary"]), 500)
        self.assertIn("木工抽屉制作", candidate["summary"])
        self.assertIn("8.5", candidate["summary"])
        result = await self.client.publish_watch_recommendation(candidate)
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["code"], "")
        self.assertTrue(result["contact_id"].startswith("ext-contact-"))
        self.assertEqual(len(self.host.signals), 1)
        signal = self.host.signals[0]
        self.assertEqual(signal["extension_id"], PLUGIN_ID)
        self.assertEqual(signal["source_plugin"], PLUGIN_ID)
        self.assertEqual(signal["purpose"], "chat")
        self.assertEqual(signal["urgency"], "ambient")
        self.assertIs(signal["user_explicit"], False)
        self.assertEqual(signal["signal_id"], candidate["signal_id"])
        self.assertEqual(signal["idempotency_key"], candidate["idempotency_key"])
        self.assertTrue(signal["idempotency_key"].startswith("bili:BV1test00001:"))
        self.assertLessEqual(len(signal["signal_id"]), 96)
        self.assertLessEqual(len(signal["summary"]), 500)
        self.assertEqual(signal["facts"], {"kind": "bili_video", "bvid": "BV1test00001", "score": 8.5})
        self.assertNotIn("user_explicit", signal["facts"])
        self.assertEqual(signal["ttl_seconds"], 1800)
        self.assertEqual(signal["user_id"], "u-canary-uid")
        self.assertEqual(signal["role_id"], "role-canary-rid")

        submits_before = self.host.call_log.count("submit_proactive_signal")
        again = await self.client.publish_watch_recommendation(candidate)
        self.assertEqual(again["status"], "blocked")
        self.assertEqual(again["code"], "already_attempted")
        self.assertEqual(len(self.host.signals), 1)
        self.assertEqual(self.host.call_log.count("submit_proactive_signal"), submits_before)
        ledger = self.plugin.files[core_config.CEP_LINK_STATE_FILE]
        record = ledger["candidates"][candidate["idempotency_key"]]
        self.assertEqual(record["status"], "queued")
        self.assertNotIn("canary", json.dumps(ledger, ensure_ascii=False).replace("u-canary-uid", ""))

    async def test_授权轮换后用旧版本被拒立即降needs_auth(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        self.assertEqual(self._push()["state"], "enabled")
        # 管理员重新保存 → 版本轮换；客户端手里仍是旧版本
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        candidate = make_candidate(self.host)
        result = await self.client.publish_watch_recommendation(candidate)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["code"], "authorization_changed")
        self.assertEqual(self.host.signals, [])
        dto = self._snapshot()
        self.assertEqual(dto["authorization"]["state"], "needs_auth")
        self.assertEqual(dto["authorization"]["windows"], 0)
        push = self._push(dto)
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("needs_auth", "host_ack", "authorization_changed"))
        # 核对后拿到新版本，可以提交新的候选
        self.client.sync_now()
        self.assertEqual(self._push()["state"], "enabled")
        result2 = await self.client.publish_watch_recommendation(make_candidate(self.host, bvid="BV1test00002"))
        self.assertEqual(result2["status"], "queued")
        self.assertEqual(len(self.host.signals), 1)

    async def test_撤权后非绿且不再提交(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        self.assertEqual(self._push()["state"], "enabled")
        self.host.revoke_windows(PLUGIN_ID)
        self.client.sync_now()
        dto = self._snapshot()
        self.assertEqual(dto["authorization"], {"state": "needs_auth", "windows": 0, "scopes": [], "expires_at": None})
        push = self._push(dto)
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("needs_auth", "host_ack", "account_not_authorized"))
        result = await self.client.publish_watch_recommendation(make_candidate(self.host))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.host.signals, [])

    async def test_能力协商失败或宿主停止都不注册不亮绿(self):
        class V1Only(FakeCompanionHost):
            def _capabilities_dto(self):
                dto = super()._capabilities_dto()
                for key in ("cep", "cep_v2_version"):
                    dto[key] = "cep.v1"
                dto["supported_cep_versions"] = ["cep.v1"]
                dto["protocols"] = {**dto["protocols"], "cep": "cep.v1"}
                return dto

        host = V1Only()
        plugin = StubPlugin()
        client = make_client(plugin, host)
        client.sync_now()
        self.assertEqual(host._registrations, {})
        dto = client.snapshot()
        self.assertEqual(dto["host"]["state"], "incompatible")
        push = dto["capabilities"][0]
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("unsupported", "host_ack", "protocol_not_supported"))
        self.assertNotIn("enabled", [row["state"] for row in dto["capabilities"]])

        host2 = FakeCompanionHost()
        plugin2 = StubPlugin()
        client2 = make_client(plugin2, host2)
        host2.stop()
        client2.sync_now()
        dto = client2.snapshot()
        self.assertEqual(dto["host"]["state"], "unavailable")
        push = dto["capabilities"][0]
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("unavailable", "local_only", "lifecycle_stopped"))
        self.assertEqual(host2._registrations, {})

    async def test_无宿主与API版本不符都降级不抛异常(self):
        plugin = StubPlugin()
        plugin.context = FakeStarContext([])
        client = CepClient(plugin, clock=lambda: self.host.now)
        client.sync_now()
        dto = client.snapshot()
        self.assertEqual(dto["host"]["state"], "unavailable")
        push = dto["capabilities"][0]
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("unavailable", "local_only", "host_not_found"))
        self.assertEqual(dto["authorization"]["state"], "unavailable")
        result = await client.publish_watch_recommendation({
            "signal_id": "s", "idempotency_key": "k", "summary": "x", "facts": {},
        })
        self.assertEqual(result["status"], "blocked")

        # 宿主对象抛异常 → 固定 host_timeout，不透传异常文本
        class BrokenContext:
            def get_all_stars(self):
                raise RuntimeError("canary-secret-/tmp/path")

        plugin.context = BrokenContext()
        client.sync_now()
        push = client.snapshot()["capabilities"][0]
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("unavailable", "local_only", "host_timeout"))
        self.assertNotIn("canary-secret", json.dumps(client.snapshot(), ensure_ascii=False))

    async def test_注册被拒显示真实码且恢复后能注册(self):
        other = object()
        self.host.install_plugin(PLUGIN_ID, other)  # 活跃 Star 不是本实例 → wrapper 拒绝
        self.client.sync_now()
        self.assertIsNone(self.client._token)
        dto = self._snapshot()
        self.assertEqual(dto["host"]["state"], "connected")
        push = self._push(dto)
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("needs_auth", "host_ack", "extension_instance_mismatch"))
        self.assertEqual(dto["authorization"]["state"], "needs_auth")
        self.assertNotIn("enabled", [row["state"] for row in dto["capabilities"]])

        self.host.install_plugin(PLUGIN_ID, self.plugin)  # 插件激活后自动恢复
        self.client.sync_now()
        self.assertTrue(self.client._token)
        self.assertEqual(self._push()["state"], "needs_auth")  # 仍未授权窗口，但已注册

    async def test_宿主重载后旧token失效并重新注册(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        old_token = self.client._token
        self.assertEqual(self._push()["state"], "enabled")
        self.host.reload()  # 宿主重启：注册清空，持久窗口授权保留
        self.client.sync_now()
        new_token = self.client._token
        self.assertTrue(new_token and new_token != old_token)
        self.assertIn("register_extension", self.host.call_log)
        # 旧 token 现在对应不上（同 ID 已重注册）
        stale = self.host.get_extension_target(extension_id=PLUGIN_ID, extension_token=old_token)
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["error"], "extension_credential_mismatch")
        # 新 token + 持久窗口版本继续可用
        dto = self._snapshot()
        self.assertEqual(dto["authorization"]["state"], "authorized")
        self.assertEqual(self._push()["state"], "enabled")
        result = await self.client.publish_watch_recommendation(make_candidate(self.host))
        self.assertEqual(result["status"], "queued")
        # 状态/诊断/日志文本里都没有 token
        blob = json.dumps(dto, ensure_ascii=False) + json.dumps(self.client.diagnostics(), ensure_ascii=False, default=str)
        self.assertNotIn(new_token, blob)
        self.assertNotIn(old_token, blob)

    async def test_换新宿主对象丢弃旧代凭证(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        old_token = self.client._token
        self.assertEqual(self._push()["state"], "enabled")
        new_host = FakeCompanionHost()
        self.plugin.context = FakeStarContext([make_star(new_host)])
        new_host.install_plugin(PLUGIN_ID, self.plugin)
        self.client.sync_now()
        self.assertTrue(self.client._token and self.client._token != old_token)
        self.assertIn(PLUGIN_ID, new_host._registrations)
        dto = self._snapshot()
        self.assertEqual(dto["host"]["state"], "connected")
        # 新宿主尚未保存窗口授权 → needs_auth，不沿用旧代 ack
        self.assertEqual(dto["authorization"]["state"], "needs_auth")
        push = self._push(dto)
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("needs_auth", "host_ack", "account_not_authorized"))

    async def test_宿主不声明proactive_signal不注册能力也不提交(self):
        class NoPushHost(FakeCompanionHost):
            def _capabilities_dto(self):
                dto = super()._capabilities_dto()
                dto["extension_data_capabilities"] = [c for c in dto["extension_data_capabilities"] if c != "proactive.signal"]
                return dto

        host = NoPushHost()
        plugin = StubPlugin()
        client = make_client(plugin, host)
        client.sync_now()
        reg = host._registrations[PLUGIN_ID]
        self.assertEqual(set(reg.capabilities), set())
        dto = client.snapshot()
        self.assertEqual(dto["host"]["state"], "connected")
        push = dto["capabilities"][0]
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("unsupported", "host_ack", "capability_not_advertised"))
        result = await client.publish_watch_recommendation(make_candidate(host))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(host.signals, [])
        self.assertNotIn("submit_proactive_signal", host.call_log)

    async def test_提交丢响应记unknown且不重发(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        candidate = make_candidate(self.host)
        self.host.fail_next("submit_proactive_signal", "raise_after")
        result = await self.client.publish_watch_recommendation(candidate)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["code"], "submit_error")
        self.assertEqual(len(self.host.signals), 1)  # 宿主其实已入队
        self.assertEqual(self.host.call_log.count("submit_proactive_signal"), 1)
        again = await self.client.publish_watch_recommendation(candidate)
        self.assertEqual(again["status"], "blocked")
        self.assertEqual(self.host.call_log.count("submit_proactive_signal"), 1)
        self.assertEqual(len(self.host.signals), 1)
        record = self.plugin.files[core_config.CEP_LINK_STATE_FILE]["candidates"][candidate["idempotency_key"]]
        self.assertEqual(record["status"], "unknown")
        # 新候选另计
        fresh = await self.client.publish_watch_recommendation(make_candidate(self.host, bvid="BV1test00002"))
        self.assertEqual(fresh["status"], "queued")

    async def test_超时丢响应同样是unknown不重发(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        candidate = make_candidate(self.host)
        self.host.fail_next("submit_proactive_signal", "timeout_after")
        result = await self.client.publish_watch_recommendation(candidate)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["code"], "submit_timeout")
        self.assertEqual(self.host.call_log.count("submit_proactive_signal"), 1)
        self.assertEqual(len(self.host.signals), 1)

    async def test_明确拒绝与重复幂等返回如实记录(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        candidate = make_candidate(self.host)
        with patch.object(
            self.host, "submit_proactive_signal",
            new=AsyncMock(return_value={"ok": False, "accepted": False, "error": "role_sleeping", "reason": "role_sleeping"}),
        ) as mocked:
            result = await self.client.publish_watch_recommendation(candidate)
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["code"], "role_sleeping")
            self.assertEqual(mocked.await_count, 1)
            again = await self.client.publish_watch_recommendation(candidate)
            self.assertEqual(again["status"], "blocked")
            self.assertEqual(mocked.await_count, 1)
        # 业务拒绝不改变授权状态
        self.assertEqual(self._push()["state"], "enabled")

        candidate2 = make_candidate(self.host, bvid="BV1test00003")
        with patch.object(self.host, "submit_proactive_signal", new=AsyncMock(return_value="not-a-dict")):
            result = await self.client.publish_watch_recommendation(candidate2)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["code"], "invalid_response")
        record = self.plugin.files[core_config.CEP_LINK_STATE_FILE]["candidates"][candidate2["idempotency_key"]]
        self.assertEqual(record["status"], "unknown")

        # deduplicated：宿主已有同键记录（本地台账丢失场景）→ 关联旧 contact，不算新成功
        candidate3 = make_candidate(self.host, bvid="BV1test00004")
        target = self.host.window_grant(PLUGIN_ID)
        first = await self.host.submit_proactive_signal(
            "manual-signal", extension_id=PLUGIN_ID, extension_token=self.client._token,
            authorization_version=target.version, user_id=target.user_id, role_id=target.role_id,
            window_id=target.window_id, source_plugin=PLUGIN_ID, purpose="chat", summary="已有候选",
            urgency="ambient", idempotency_key=candidate3["idempotency_key"],
        )
        self.assertTrue(first["accepted"])
        dedup = await self.client.publish_watch_recommendation(candidate3)
        self.assertEqual(dedup["status"], "deduplicated")
        self.assertEqual(dedup["code"], "duplicate_idempotency_key")
        self.assertEqual(dedup["contact_id"], first["contact_id"])
        self.assertEqual(len(self.host.signals), 1)
        record3 = self.plugin.files[core_config.CEP_LINK_STATE_FILE]["candidates"][candidate3["idempotency_key"]]
        self.assertEqual(record3["status"], "deduplicated")
        self.assertEqual(record3["contact_id"], first["contact_id"])

    async def test_本地日限与最小间隔抑制提交(self):
        self.plugin.config["RECOMMEND_OWNER_DAILY_LIMIT"] = 1
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        first = await self.client.publish_watch_recommendation(make_candidate(self.host, bvid="BV1test00001"))
        self.assertEqual(first["status"], "queued")
        second = await self.client.publish_watch_recommendation(make_candidate(self.host, bvid="BV1test00002"))
        self.assertEqual((second["status"], second["code"]), ("blocked", "daily_limit"))
        self.assertEqual(len(self.host.signals), 1)

    async def test_开关运行中关闭注销一次且重新打开可恢复(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        self.assertEqual(self._push()["state"], "enabled")
        before = len(self.host.call_log)
        self.plugin.config["CEP_LINK_ENABLE"] = False
        dto = self._snapshot()
        self.assertEqual(len(self.host.call_log), before)  # GET 只读，不注销不探测
        push = self._push(dto)
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("disabled", "local_only", "local_switch_off"))
        self.assertEqual(dto["authorization"]["state"], "unavailable")
        self.assertEqual(dto["host"]["state"], "unavailable")
        self.client.sync_now()
        self.assertEqual(self.host.call_log.count("unregister_extension"), 1)
        self.assertIsNone(self.client._token)
        self.client.sync_now()
        self.assertEqual(self.host.call_log.count("unregister_extension"), 1)
        self.plugin.config["CEP_LINK_ENABLE"] = True
        self.client.sync_now()
        self.assertTrue(self.client._token)
        self.assertEqual(self._push()["state"], "enabled")

    async def test_回执超过TTL立即降级且快照只读(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        self.assertEqual(self._push()["state"], "enabled")
        self.host.advance_time(29.0)
        self.assertEqual(self._push()["state"], "enabled")
        self.host.advance_time(1.0)  # 恰好 30s：到 TTL 即陈旧
        dto = self._snapshot()
        self.assertEqual(dto["host"]["state"], "unavailable")
        self.assertIsNone(dto["host"]["id"])
        self.assertEqual(dto["authorization"]["state"], "pending")
        self.assertIsNone(dto["authorization"]["windows"])
        push = self._push(dto)
        self.assertEqual((push["state"], push["evidence"], push["reason"]), ("pending", "local_only", "host_ack_stale"))
        self.assertNotIn("enabled", [row["state"] for row in dto["capabilities"]])
        # 多次 GET 只读：不产生宿主调用；返回 DTO 深拷贝不能被改坏后续快照
        count = len(self.host.call_log)
        for _ in range(20):
            self.client.snapshot()
        self.assertEqual(len(self.host.call_log), count)
        mutated = self.client.snapshot()
        mutated["capabilities"][0]["state"] = "enabled"
        mutated["capabilities"].clear()
        self.assertEqual(len(self.client.snapshot()["capabilities"]), 10)
        self.client.sync_now()
        self.assertEqual(self._push()["state"], "enabled")

    async def test_状态DTO不含凭证与身份原值(self):
        self._grant(user_id="uid-canary-9182", role_id="role-canary-7731",
            window_id="win-canary-5512", capabilities=("proactive.signal",),
        )
        self.client.sync_now()
        token = self.client._token
        blob = json.dumps(self.client.snapshot(), ensure_ascii=False)
        for canary in (token, "uid-canary-9182", "role-canary-7731", "win-canary-5512",
                       "canary-sessdata", "ext:", "fake-window:"):
            self.assertNotIn(canary, blob)
        dto = self.client.snapshot()
        self.assertEqual(list(dto), ["ok", "checked_at", "host", "authorization", "role", "capabilities"])
        self.assertRegex(dto["checked_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(dto["role"], {"id": None, "name": None})
        allowed_row = {"id", "title", "state", "evidence", "reason", "config_key", "description"}
        for row in dto["capabilities"]:
            self.assertEqual(set(row), allowed_row)
            self.assertLessEqual(len(row["title"]), 40)
            self.assertLessEqual(len(row["description"]), 240)
        self.assertEqual([row["id"] for row in dto["capabilities"]], [
            "proactive.signal", "role_identity.read", "role_context.read", "external_state.write",
            "external_state.read", "memory.sync", "role_activities.read", "proactive.ability",
            "activity_lease.manage", "afterglow.record",
        ])


class CepF1RecordVideoWatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.host = ForkCompanionHost()
        self.plugin = StubPlugin({
            "CEP_ROLE_ACTIVITY_WRITE_ENABLE": True,
        })
        self.client = make_client(self.plugin, self.host)

    def _grant(self, *, capabilities=None, user_id="u1", role_id="r1", window_id="w1", account_id=""):
        # 管理员保存窗口授权前，扩展必须已经注册；先做一次核对。
        if PLUGIN_ID not in self.host._registrations:
            self.client.sync_now()
        return self.host.grant_window(
            PLUGIN_ID, user_id=user_id, role_id=role_id, window_id=window_id,
            account_id=account_id, capabilities=capabilities,
        )

    def _fact(self, **overrides):
        watch_item = {"watch_id": "watch_f1_0001", "content_summary": "榫卯抽屉的制作过程"}
        fact = build_watch_fact(
            watch_item=watch_item, bvid="BV1test00001", title="木工抽屉制作",
            review="抽屉合拢时看懂了榫头", content_summary="先切木料，再做榫卯，最后演示抽屉合拢。",
            basis="video_media", partial=False,
        )
        fact.update(overrides)
        return fact

    async def test_扩展宿主声明后才声明F1能力_未授权不写(self):
        self.client.sync_now()
        reg = self.host._registrations[PLUGIN_ID]
        self.assertEqual(set(reg.capabilities), {
            "proactive.signal", "role_activities.write", "routine.register", "routine.execute",
        })
        diag = self.client.diagnostics()
        self.assertEqual((diag["f1"]["state"], diag["f1"]["evidence"], diag["f1"]["reason"]),
                         ("needs_auth", "host_ack", "account_not_authorized"))
        # 未授权窗口：不发 F1
        blocked = await self.client.record_video_watch(self._fact())
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(self.host.recorded_watches, [])
        self.assertNotIn("record_video_watch", self.host.call_log)

    async def test_仅授予主动信号时F1仍未授权(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1", capabilities=("proactive.signal",))
        self.client.sync_now()
        diag = self.client.diagnostics()
        self.assertEqual((diag["f1"]["state"], diag["f1"]["evidence"], diag["f1"]["reason"]),
                         ("needs_auth", "host_ack", "capability_denied"))
        result = await self.client.record_video_watch(self._fact())
        self.assertEqual((result["status"], result["code"]), ("blocked", "capability_denied"))
        self.assertEqual(self.host.recorded_watches, [])

    async def test_授权后记录_重放duplicate_冲突conflict(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1",
            capabilities=("proactive.signal", "role_activities.write"),
        )
        self.client.sync_now()
        diag = self.client.diagnostics()
        self.assertEqual((diag["f1"]["state"], diag["f1"]["evidence"], diag["f1"]["reason"]), ("enabled", "host_ack", ""))
        fact = self._fact()
        first = await self.client.record_video_watch(fact)
        self.assertEqual(first["status"], "recorded")
        self.assertTrue(first["recorded"])
        self.assertFalse(first["duplicate"])
        self.assertEqual(len(self.host.recorded_watches), 1)
        stored = self.host.recorded_watches[0]
        self.assertEqual(stored["watch_id"], "watch_f1_0001")
        self.assertEqual(stored["video_ref"], "BV1test00001")
        self.assertEqual(stored["title"], "木工抽屉制作")
        self.assertEqual(stored["summary"], "先切木料，再做榫卯，最后演示抽屉合拢。")
        self.assertEqual(stored["reflection"], "抽屉合拢时看懂了榫头")
        self.assertEqual(stored["evidence"], "full")
        # 同一 watch_id 同内容重放 → duplicate（不是新的 recorded）
        second = await self.client.record_video_watch(fact)
        self.assertEqual(second["status"], "duplicate")
        self.assertFalse(second["recorded"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(self.host.recorded_watches), 1)
        # 同 watch_id 不同内容 → conflict，不覆盖旧事实
        third = await self.client.record_video_watch(self._fact(title="换了个标题"))
        self.assertEqual(third["status"], "conflict")
        self.assertEqual(third["code"], "activity_conflict")
        self.assertFalse(third["recorded"])
        self.assertEqual(self.host.recorded_watches[0]["title"], "木工抽屉制作")

    async def test_subtitles与partial证据映射(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1",
            capabilities=("role_activities.write",),
        )
        self.client.sync_now()
        sub = build_watch_fact(
            watch_item={"watch_id": "watch_sub_1"}, bvid="BV1test00001", title="字幕视频",
            review="讲得清楚", content_summary="靠字幕看完", basis="subtitles", partial=False,
        )
        r1 = await self.client.record_video_watch(sub)
        self.assertEqual(r1["status"], "recorded")
        self.assertEqual(self.host.recorded_watches[-1]["evidence"], "subtitles")
        part = build_watch_fact(
            watch_item={"watch_id": "watch_part_1"}, bvid="BV1test00002", title="片段视频",
            review="只看了片段", content_summary="画面片段", basis="video_media", partial=True,
        )
        r2 = await self.client.record_video_watch(part)
        self.assertEqual(r2["status"], "recorded")
        self.assertEqual(self.host.recorded_watches[-1]["evidence"], "partial")

    async def test_F1开关关闭或宿主抛错都不外抛不重试(self):
        self.plugin.config["CEP_ROLE_ACTIVITY_WRITE_ENABLE"] = False
        self._grant(user_id="u1", role_id="r1", window_id="w1",
            capabilities=("role_activities.write",),
        )
        self.client.sync_now()
        disabled = await self.client.record_video_watch(self._fact())
        self.assertEqual((disabled["status"], disabled["code"]), ("disabled", "local_switch_off"))
        self.assertNotIn("record_video_watch", self.host.call_log)

        self.plugin.config["CEP_ROLE_ACTIVITY_WRITE_ENABLE"] = True
        self.client.sync_now()
        with patch.object(self.host, "record_video_watch", side_effect=RuntimeError("canary-host-error")) as mocked:
            failed = await self.client.record_video_watch(self._fact())
            self.assertEqual(failed["status"], "unknown")
            self.assertEqual(failed["code"], "host_error")
            self.assertEqual(mocked.call_count, 1)
        self.assertEqual(self.client.diagnostics()["f1"]["last_status"], "unknown")

    async def test_撤权后F1拒绝并降needs_auth(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1",
            capabilities=("role_activities.write",),
        )
        self.client.sync_now()
        self.assertEqual(self.client.diagnostics()["f1"]["state"], "enabled")
        self.host.revoke_windows(PLUGIN_ID)
        result = await self.client.record_video_watch(self._fact())
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["code"], "authorization_changed")
        self.assertEqual(self.host.recorded_watches, [])
        diag = self.client.diagnostics()
        self.assertNotEqual(diag["f1"]["state"], "enabled")
        self.assertEqual(diag["host"]["state"], "connected")
        self.assertNotIn("enabled", [c["state"] for c in self.client.snapshot()["capabilities"]])


class CepF2RoutineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.host = ForkCompanionHost()
        self.plugin = StubPlugin({"CEP_ROUTINE_ENABLE": True}, watch_result="completed")
        self.client = make_client(self.plugin, self.host)

    def _grant(self, *, capabilities=None, user_id="u1", role_id="r1", window_id="w1", account_id=""):
        # 管理员保存窗口授权前，扩展必须已经注册；先做一次核对。
        if PLUGIN_ID not in self.host._registrations:
            self.client.sync_now()
        return self.host.grant_window(
            PLUGIN_ID, user_id=user_id, role_id=role_id, window_id=window_id,
            account_id=account_id, capabilities=capabilities,
        )

    def _request(self, **overrides):
        request = {
            "schema": "companion.external-routine.v1",
            "routine_id": ROUTINE_ID,
            "extension_id": PLUGIN_ID,
            "execution_id": "routine:occ-1:0",
            "generation": "g" * 40,
            "occurrence_id": "occ-1",
            "sequence": 0,
            "timezone": "Asia/Shanghai",
            "start": "2026-12-30T12:00:00+08:00",
            "deadline": "2026-12-30T12:10:00+08:00",
            "max_watches": 1,
            "title": "刷会儿视频",
            "window": {"window_id": "w1", "authorization_version": "v"},
        }
        request.update(overrides)
        return request

    async def test_宿主声明后登记routine_无需窗口授权_不伪造执行授权(self):
        self.client.sync_now()
        routines = self.host.list_routines()
        self.assertEqual(len(routines), 1)
        item = routines[0]
        self.assertEqual(item["routine_id"], ROUTINE_ID)
        self.assertEqual(item["extension_id"], PLUGIN_ID)
        self.assertEqual(item["title"], "刷会儿视频")
        self.assertEqual((item["min_minutes"], item["max_minutes"]), (1, 15))
        self.assertTrue(item["active"])
        self.assertTrue(item["is_available"])
        self.assertLessEqual(len(item["title"]), 80)
        self.assertLessEqual(len(item["detail"]), 500)
        self.assertLessEqual(len(item["description"]), 240)
        self.assertLessEqual(len(item["presence"]), 8)
        self.assertNotIn("token", item)
        self.assertNotIn("runner", item)
        diag = self.client.diagnostics()
        self.assertEqual((diag["f2"]["state"], diag["f2"]["evidence"], diag["f2"]["reason"]), ("enabled", "host_ack", ""))
        self.assertTrue(diag["f2"]["registered"])
        self.assertFalse(diag["f2"]["execution_authorized"])  # 未授予 routine.execute
        # 快照固定目录仍只有 10 行，F1/F2 不进入 DTO
        self.assertEqual(len(self.client.snapshot()["capabilities"]), 10)
        self.assertNotIn(ROUTINE_ID, json.dumps(self.client.snapshot(), ensure_ascii=False))

    async def test_窗口显式授予routine_execute才显示执行授权(self):
        self._grant(user_id="u1", role_id="r1", window_id="w1",
                               capabilities=("routine.execute",))
        self.client.sync_now()
        diag = self.client.diagnostics()
        self.assertTrue(diag["f2"]["registered"])
        self.assertTrue(diag["f2"]["execution_authorized"])
        self.assertEqual(diag["authorization"]["scopes"], [])  # 不在 P-03 目录内的 scope 不进 DTO
        self.assertEqual(diag["authorization"]["state"], "authorized")

    async def test_runner完成契约与宿主调用(self):
        self.client.sync_now()
        result = await self.host.invoke_routine(self._request())
        self.assertEqual(set(result), {"status", "reason", "watch_event_id", "share_intent"})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reason"], "watched")
        self.assertEqual(result["watch_event_id"], "watch_routine_0001")
        self.assertIs(result["share_intent"], True)
        self.assertEqual(self.plugin.proactive_calls, [{"max_watch": 1, "request_id": "routine:routine:occ-1:0"}])

    async def test_runner跳过失败与非法请求(self):
        self.client.sync_now()
        # 没看成 → skipped + 固定 reason
        self.plugin.watch_result = "skipped"
        skipped = await self.client.run_routine(self._request())
        self.assertEqual((skipped["status"], skipped["reason"], skipped["watch_event_id"]), ("skipped", "no_video_watched", ""))
        # 门禁不过 → skipped not_available，不调用主动流程
        self.plugin._proactive_gate_reason = lambda *, check_task=True: (False, "额度用完了")
        before = len(self.plugin.proactive_calls)
        blocked = await self.client.run_routine(self._request())
        self.assertEqual((blocked["status"], blocked["reason"]), ("skipped", "not_available"))
        self.assertEqual(len(self.plugin.proactive_calls), before)
        # 异常 → failed，不外抛
        self.plugin._proactive_gate_reason = lambda *, check_task=True: (True, "")
        self.plugin.fail_proactive = True
        failed = await self.client.run_routine(self._request())
        self.assertEqual((failed["status"], failed["reason"]), ("failed", "watch_failed"))
        self.plugin.fail_proactive = False
        # 非法请求/routine 不匹配
        self.assertEqual((await self.client.run_routine("bad"))["reason"], "invalid_request")
        wrong = await self.client.run_routine(self._request(routine_id="other"))
        self.assertEqual((wrong["status"], wrong["reason"]), ("skipped", "routine_mismatch"))
        # 取消按契约
        async def _cancel(*_args, **_kwargs):
            raise asyncio.CancelledError()

        self.plugin._run_proactive_inner = _cancel
        cancelled = await self.client.run_routine(self._request())
        self.assertEqual(cancelled["status"], "cancelled")

    async def test_关开关注销routine_停用注销扩展(self):
        self.client.sync_now()
        self.assertEqual(len(self.host.list_routines()), 1)
        self.plugin.config["CEP_ROUTINE_ENABLE"] = False
        self.client.sync_now()
        self.assertEqual(self.host.list_routines(), [])
        self.assertFalse(self.client.diagnostics()["f2"]["registered"])
        self.plugin.config["CEP_ROUTINE_ENABLE"] = True
        self.client.sync_now()
        self.assertEqual(len(self.host.list_routines()), 1)
        await self.client.stop()
        self.assertEqual(self.host.list_routines(), [])
        self.assertEqual(self.host._registrations, {})
        self.assertIsNone(self.client._token)
        self.assertNotEqual(self.client.snapshot()["capabilities"][0]["state"], "enabled")

    async def test_旧宿主未声明F2不调用登记(self):
        old = FakeCompanionHost()
        plugin = StubPlugin({"CEP_ROUTINE_ENABLE": True, "CEP_ROLE_ACTIVITY_WRITE_ENABLE": True})
        client = make_client(plugin, old)
        client.sync_now()
        diag = client.diagnostics()
        self.assertEqual((diag["f2"]["state"], diag["f2"]["evidence"], diag["f2"]["reason"]),
                         ("unsupported", "host_ack", "capability_not_advertised"))
        self.assertEqual((diag["f1"]["state"], diag["f1"]["evidence"], diag["f1"]["reason"]),
                         ("unsupported", "host_ack", "capability_not_advertised"))
        self.assertNotIn("register_routine", old.call_log)
        self.assertEqual(set(old._registrations[PLUGIN_ID].capabilities), {"proactive.signal"})


if __name__ == "__main__":
    unittest.main()
