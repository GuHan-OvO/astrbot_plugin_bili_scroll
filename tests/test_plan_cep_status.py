"""P-03 只读联动状态 GET /companion/status 契约测试（离线，不启动真实宿主）。

用假宿主 + 直接调用 webui_bridge.handle_companion_status 验证：DTO 白名单/六态/证据、
TTL、限流、只读不放大、503/429 固定错误、敏感金丝雀不泄漏、仅 GET 注册。
真实 AstrBot Dashboard 401/挂载由宿主鉴权层负责，这里不伪造该项已验证。
"""
from __future__ import annotations

import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
for _p in (ROOT, HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from test_webui_interest import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from fakes.companion_host import FakeCompanionHost  # noqa: E402
from test_plan_cep_client import PLUGIN_ID, StubPlugin, make_client  # noqa: E402

from core import webui_bridge  # noqa: E402
from core.companion_cep import (  # noqa: E402
    CATALOG_IDS,
    TokenBucketLimiter,
    build_status_dto,
)
from core.companion_cep.status import HOST_ACK_TTL, validate_dto  # noqa: E402

STATES = {"enabled", "disabled", "pending", "needs_auth", "unsupported", "unavailable"}
EVIDENCES = {"host_ack", "local_only"}
FORBIDDEN = {("enabled", "local_only"), ("needs_auth", "local_only"),
             ("disabled", "host_ack"), ("pending", "host_ack")}


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class CompanionStatusHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = FakeClock(1000.0)
        self.host = FakeCompanionHost()
        self.plugin = StubPlugin()
        self.client = make_client(self.plugin, self.host, clock=lambda: self.clock.now)
        self._orig = (
            webui_bridge.json_response, webui_bridge.error_response,
            webui_bridge.request, webui_bridge.COMPANION_STATUS_RATE_LIMITER,
        )

        def _json_response(payload, *, headers=None, status_code=200):
            return types.SimpleNamespace(body=payload, headers=dict(headers or {}), status_code=status_code)

        def _error_response(message, *, status_code=400, data=None, headers=None):
            return types.SimpleNamespace(
                body={"status": "error", "message": message, "data": data},
                headers=dict(headers or {}), status_code=status_code,
            )

        webui_bridge.json_response = _json_response
        webui_bridge.error_response = _error_response
        webui_bridge.request = types.SimpleNamespace(username="admin")
        webui_bridge.COMPANION_STATUS_RATE_LIMITER = TokenBucketLimiter(
            capacity=10, refill_per_second=0.5, clock=lambda: self.clock.now,
        )

    async def asyncTearDown(self):
        (webui_bridge.json_response, webui_bridge.error_response,
         webui_bridge.request, webui_bridge.COMPANION_STATUS_RATE_LIMITER) = self._orig

    async def _get(self, plugin=None):
        return await webui_bridge.handle_companion_status(plugin or self.plugin)

    def _dto(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.assertEqual(response.body["status"], "ok")
        self.assertNotIn("data", response.body["data"])
        dto = response.body["data"]
        validate_dto(dto)
        return dto

    def _grant(self, caps=("proactive.signal",)):
        if PLUGIN_ID not in self.host._registrations:
            self.client.sync_now()
        self.host.grant_window(
            PLUGIN_ID, user_id="uid-canary-8821", role_id="role-canary-4407",
            window_id="win-canary-1193", account_id="acct-canary-6650", capabilities=caps,
        )

    async def test_GET之前未握手_只读不调用宿主且pending不绿(self):
        dto = self._dto(await self._get())
        self.assertEqual(self.host.call_log, [])  # GET 不发现/不协商/不注册/不查授权
        self.assertTrue(dto["ok"])
        self.assertEqual(dto["host"], {"id": None, "version": None, "state": "unavailable"})
        self.assertEqual(dto["authorization"], {"state": "pending", "windows": None, "scopes": [], "expires_at": None})
        self.assertEqual(dto["role"], {"id": None, "name": None})
        self.assertEqual(dto["capabilities"][0]["state"], "pending")
        self.assertEqual(dto["capabilities"][0]["evidence"], "local_only")
        self.assertEqual(dto["capabilities"][0]["reason"], "awaiting_host_ack")
        self.assertEqual(dto["capabilities"][0]["config_key"], "CEP_LINK_ENABLE")
        self.assertNotIn("enabled", [row["state"] for row in dto["capabilities"]])
        self.assertEqual(dto["checked_at"], "1970-01-01T00:16:40Z")

    async def test_本地关闭即使有新鲜ack也不保留绿色(self):
        self._grant()
        self.client.sync_now()
        dto = self._dto(await self._get())
        self.assertEqual(dto["capabilities"][0]["state"], "enabled")
        self.plugin.config["CEP_LINK_ENABLE"] = False
        dto = self._dto(await self._get())
        row = dto["capabilities"][0]
        self.assertEqual((row["state"], row["evidence"], row["reason"]), ("disabled", "local_only", "local_switch_off"))
        self.assertEqual(dto["host"], {"id": None, "version": None, "state": "unavailable"})
        self.assertEqual(dto["authorization"]["state"], "unavailable")
        self.assertNotIn("enabled", [item["state"] for item in dto["capabilities"]])

    async def test_授权后唯一绿色行与授权视图(self):
        self._grant()
        self.client.sync_now()
        dto = self._dto(await self._get())
        self.assertEqual(dto["host"], {"id": "private_companion.v2", "version": "7.6.7", "state": "connected"})
        self.assertEqual(dto["authorization"], {
            "state": "authorized", "windows": 1, "scopes": ["proactive.signal"], "expires_at": None,
        })
        enabled = [(row["id"], row["state"], row["evidence"], row["reason"])
                   for row in dto["capabilities"] if row["state"] == "enabled"]
        self.assertEqual(enabled, [("proactive.signal", "enabled", "host_ack", "")])
        self.assertIn("仅入队", dto["capabilities"][0]["title"])
        # 未实现/不纳入首版的行保持诚实状态，绝不为绿
        by_id = {row["id"]: row for row in dto["capabilities"]}
        self.assertEqual((by_id["role_identity.read"]["state"], by_id["role_identity.read"]["reason"]),
                         ("disabled", "not_implemented"))
        self.assertEqual((by_id["role_context.read"]["reason"], by_id["external_state.write"]["reason"],
                          by_id["external_state.read"]["reason"], by_id["memory.sync"]["reason"],
                          by_id["role_activities.read"]["reason"]),
                         ("not_requested", "not_implemented", "not_implemented", "not_requested", "not_requested"))
        self.assertEqual((by_id["proactive.ability"]["state"], by_id["proactive.ability"]["evidence"],
                          by_id["proactive.ability"]["reason"]),
                         ("unsupported", "local_only", "requires_host_granted_accounts"))
        self.assertEqual((by_id["activity_lease.manage"]["reason"], by_id["activity_lease.manage"]["evidence"]),
                         ("window_capability_unavailable", "local_only"))
        self.assertEqual((by_id["afterglow.record"]["state"], by_id["afterglow.record"]["reason"]),
                         ("disabled", "first_version_off"))
        for row in dto["capabilities"][1:]:
            self.assertIsNone(row["config_key"])

    async def test_撤权后立即非绿_host_ack只在明确拒绝上(self):
        self._grant()
        self.client.sync_now()
        self.assertEqual(self._dto(await self._get())["authorization"]["state"], "authorized")
        self.host.revoke_windows(PLUGIN_ID)
        self.client.sync_now()
        dto = self._dto(await self._get())
        self.assertEqual(dto["authorization"], {"state": "needs_auth", "windows": 0, "scopes": [], "expires_at": None})
        row = dto["capabilities"][0]
        self.assertEqual((row["state"], row["evidence"], row["reason"]), ("needs_auth", "host_ack", "account_not_authorized"))
        self.assertNotIn("enabled", [item["state"] for item in dto["capabilities"]])

    async def test_TTL边界29秒可绿30秒陈旧(self):
        self._grant()
        self.client.sync_now()
        self.clock.advance(29.0)
        self.assertEqual(self._dto(await self._get())["capabilities"][0]["state"], "enabled")
        self.clock.advance(1.0)
        dto = self._dto(await self._get())
        row = dto["capabilities"][0]
        self.assertEqual((row["state"], row["evidence"], row["reason"]), ("pending", "local_only", "host_ack_stale"))
        self.assertEqual(dto["host"], {"id": None, "version": None, "state": "unavailable"})
        self.assertEqual(dto["authorization"], {"state": "pending", "windows": None, "scopes": [], "expires_at": None})
        self.assertNotIn("enabled", [item["state"] for row in [dto] for item in row["capabilities"]])
        self.assertEqual(HOST_ACK_TTL, 30.0)

    async def test_敏感金丝雀不出现在任何输出(self):
        self._grant()
        self.client.sync_now()
        token = self.client._token
        self.assertTrue(token)
        dto = self._dto(await self._get())
        blob = json.dumps(dto, ensure_ascii=False)
        for canary in (token, "ext:", "uid-canary-8821", "role-canary-4407", "win-canary-1193",
                       "acct-canary-6650", "canary-sessdata", "fake-window:", "persona"):
            self.assertNotIn(canary, blob)
        # 递归键白名单
        self.assertEqual(set(dto), {"ok", "checked_at", "host", "authorization", "role", "capabilities"})
        self.assertEqual(set(dto["host"]), {"id", "version", "state"})
        self.assertEqual(set(dto["authorization"]), {"state", "windows", "scopes", "expires_at"})
        self.assertEqual(set(dto["role"]), {"id", "name"})
        self.assertEqual([row["id"] for row in dto["capabilities"]], list(CATALOG_IDS))
        for row in dto["capabilities"]:
            self.assertEqual(set(row), {"id", "title", "state", "evidence", "reason", "config_key", "description"})
            self.assertIn(row["state"], STATES)
            self.assertIn(row["evidence"], EVIDENCES)
            self.assertNotIn((row["state"], row["evidence"]), FORBIDDEN)
            self.assertLessEqual(len(row["title"]), 40)
            self.assertLessEqual(len(row["description"]), 240)
        self.assertEqual(dto["role"], {"id": None, "name": None})

    async def test_连续100次GET宿主调用增量为0且无外发(self):
        self._grant()
        self.client.sync_now()
        before = len(self.host.call_log)
        state_before = self.client.public_state()
        webui_bridge.COMPANION_STATUS_RATE_LIMITER = TokenBucketLimiter(
            capacity=1000, refill_per_second=0.5, clock=lambda: self.clock.now,
        )
        for _ in range(100):
            response = await self._get()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.body["data"]["capabilities"][0]["state"], "enabled")
        self.assertEqual(len(self.host.call_log), before)
        self.assertEqual(self.host.signals, [])
        self.assertEqual(self.client.public_state(), state_before)

    async def test_同一主体前10次200第11次429_时钟推进恢复_不同主体不串桶(self):
        self._grant()
        self.client.sync_now()
        before = len(self.host.call_log)
        for index in range(10):
            response = await self._get()
            self.assertEqual(response.status_code, 200, f"第 {index + 1} 次应放行")
        limited = await self._get()
        self.assertEqual(limited.status_code, 429)
        self.assertNotEqual(limited.body["status"], "ok")
        self.assertEqual(limited.body["data"], {
            "ok": False, "error": "companion_status_rate_limited", "retry_after": 2,
        })
        self.assertEqual(limited.headers.get("Retry-After"), "2")
        self.assertEqual(limited.headers.get("Cache-Control"), "no-store")
        self.assertNotIn("enabled", json.dumps(limited.body, ensure_ascii=False))
        # 限流命中不调用宿主、不改变快照
        self.assertEqual(len(self.host.call_log), before)
        self.clock.advance(2.0)
        recovered = await self._get()
        self.assertEqual(recovered.status_code, 200)
        self.assertEqual((await self._get()).status_code, 429)
        # 不同主体独立令牌桶
        webui_bridge.request = types.SimpleNamespace(username="other-user")
        self.assertEqual((await self._get()).status_code, 200)
        webui_bridge.request = types.SimpleNamespace(username="admin")
        self.assertEqual((await self._get()).status_code, 429)

    async def test_桶表有界(self):
        limiter = TokenBucketLimiter(capacity=10, refill_per_second=0.5, max_keys=4, clock=lambda: self.clock.now)
        for name in ("a", "b", "c", "d", "e", "f", "g"):
            self.assertTrue(limiter.consume(name)[0])
        self.assertLessEqual(len(limiter), 4)
        limiter2 = TokenBucketLimiter(capacity=10, max_keys=8, idle_ttl=10.0, clock=lambda: self.clock.now)
        for name in ("a", "b"):
            limiter2.consume(name)
        self.clock.advance(20.0)
        for name in ("c", "d", "e", "f", "g", "h", "i"):
            limiter2.consume(name)
        self.assertLessEqual(len(limiter2), 8)

    async def test_内部故障返回503固定形状不泄漏(self):
        self._grant()
        self.client.sync_now()
        with patch.object(webui_bridge, "build_companion_status", side_effect=RuntimeError("canary-secret C:\\private\\db.sqlite")):
            response = await self._get()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.body["status"], "error")
        self.assertEqual(response.body["message"], "companion_status_unavailable")
        self.assertEqual(response.body["data"], {"ok": False, "error": "companion_status_unavailable"})
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        blob = json.dumps(response.body, ensure_ascii=False)
        for canary in ("canary-secret", "db.sqlite", "Traceback", "RuntimeError", self.client._token):
            self.assertNotIn(canary, blob)

    async def test_旧宿主不可达也返回200描述性非绿(self):
        host = FakeCompanionHost()
        host.stop()
        plugin = StubPlugin()
        client = make_client(plugin, host, clock=lambda: self.clock.now)
        client.sync_now()
        dto = self._dto(await self._get(plugin))
        self.assertTrue(dto["ok"])
        self.assertEqual(dto["host"]["state"], "unavailable")
        row = dto["capabilities"][0]
        self.assertEqual((row["state"], row["evidence"], row["reason"]), ("unavailable", "local_only", "lifecycle_stopped"))
        self.assertNotIn("enabled", [item["state"] for item in dto["capabilities"]])

    async def test_只注册GET路由且走Dashboard鉴权链路(self):
        calls = []

        class FakeContext:
            def register_web_api(self, route, handler, methods, description):
                calls.append((route, methods, description))

        plugin = types.SimpleNamespace(_bilibot_extension_dispatcher=object())
        webui_bridge.register_webui(plugin, FakeContext())
        status_routes = [item for item in calls if item[0].endswith("/companion/status")]
        self.assertEqual(len(status_routes), 1)
        route, methods, _desc = status_routes[0]
        self.assertEqual(route, "/astrbot_plugin_bili_scroll/companion/status")
        self.assertEqual(methods, ["GET"])
        # handler 不读任何 query 参数/token；request 替身没有 query 属性仍能工作
        webui_bridge.request = types.SimpleNamespace(username="admin")
        response = await self._get()
        self.assertEqual(response.status_code, 200)


class CompanionStatusProjectionTests(unittest.TestCase):
    def test_各种状态组合都不出现禁止的假绿组合(self):
        base = {"now": 100.0}
        for local_enabled in (False, True):
            for state in (
                None,
                {"checked": True, "host_state": "unavailable", "host_reason": "host_not_found"},
                {"checked": True, "host_state": "unavailable", "host_reason": "lifecycle_stopped"},
                {"checked": True, "host_state": "incompatible", "host_reason": "protocol_not_supported", "host_ack_at": 99.0},
                {"checked": True, "host_state": "incompatible", "host_reason": "api_version_mismatch"},
                {"checked": True, "host_state": "connected", "host_reason": "", "host_ack_at": 99.0, "cep_v2": True,
                 "push_advertised": True, "submit_method": True, "registered": True, "auth_state": "authorized",
                 "auth_scopes": ("proactive.signal",)},
                {"checked": True, "host_state": "connected", "host_reason": "", "host_ack_at": 50.0, "cep_v2": True,
                 "push_advertised": True, "submit_method": True, "registered": True, "auth_state": "authorized",
                 "auth_scopes": ("proactive.signal",)},
                {"checked": True, "host_state": "connected", "host_reason": "", "host_ack_at": 99.0, "cep_v2": True,
                 "push_advertised": True, "submit_method": True, "registered": True, "auth_state": "authorized",
                 "auth_scopes": ("proactive.signal",), "registered": False},
            ):
                from core.companion_cep.status import ProjectionState
                typed = ProjectionState(**state) if state is not None else None
                dto = build_status_dto(typed, now=base["now"], local_enabled=local_enabled)
                validate_dto(dto)
                for row in dto["capabilities"]:
                    self.assertNotIn((row["state"], row["evidence"]), FORBIDDEN)
                    if row["state"] == "enabled":
                        self.assertEqual(row["evidence"], "host_ack")
                        self.assertEqual(row["reason"], "")
                        self.assertEqual(row["id"], "proactive.signal")
                if not local_enabled:
                    self.assertNotIn("enabled", [row["state"] for row in dto["capabilities"]])
                self.assertEqual(len(dto["capabilities"]), 10)
                self.assertEqual(dto["checked_at"], "1970-01-01T00:01:40Z")

    def test_validate_dto拒绝非法组合(self):
        dto = build_status_dto(None, now=0.0, local_enabled=True)
        bad = json.loads(json.dumps(dto))
        bad["capabilities"][0]["state"] = "enabled"
        bad["capabilities"][0]["evidence"] = "local_only"
        with self.assertRaises(ValueError):
            validate_dto(bad)
        bad2 = json.loads(json.dumps(dto))
        bad2["capabilities"][1]["evidence"] = "host_ack"
        with self.assertRaises(ValueError):
            validate_dto(bad2)
        bad3 = json.loads(json.dumps(dto))
        bad3["capabilities"][0]["extra"] = "nope"
        with self.assertRaises(ValueError):
            validate_dto(bad3)
        bad4 = json.loads(json.dumps(dto))
        bad4["role"]["name"] = "leaked"
        # 额外 key 会让 key 集合校验失败；这里演示结构封闭
        bad4["extra"] = 1
        with self.assertRaises(ValueError):
            validate_dto(bad4)


if __name__ == "__main__":
    unittest.main()
