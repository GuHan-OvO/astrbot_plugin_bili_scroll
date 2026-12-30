"""阶段 0 替身层自测：只证明替身本身按约定工作，不绑定任何尚未修复的旧行为。

- FakeHttp：六种 outcome 的 attempts / dispatched 语义与真实 ``_http_post`` 的接入
- FaultyDatabase：写失败、条件 UPDATE 归零、事务回滚
- FakeCompanionHost：金标准自测，按陪伴端 7.6.7（origin/main 72384a1a）校准——
  CEP 协商、注册凭证与轮换、活跃/停用、窗口授权/撤销/重绑、目标回执、
  push 净化/幂等/去重/查询鉴权、超时时钟与宿主重载边界
"""

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
for _p in (ROOT, HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import aiohttp  # noqa: E402

from fakes.companion_host import FakeCompanionHost, WINDOW_CAPABILITIES  # noqa: E402
from fakes.http import FakeHttp, HttpOutcome, install_fake_http  # noqa: E402
from fakes.storage import FaultyDatabase  # noqa: E402


def _probe():
    """只带 ``_http_post`` 需要的 config 的最小对象（借 UtilsMixin）。"""
    from core.utils import UtilsMixin

    class Probe(UtilsMixin):
        def __init__(self):
            self.config = {}
            self._wbi_keys_cache = {}

    return Probe()


class FakeHttpOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_ok_counts_one_attempt_one_dispatch(self):
        server = FakeHttp(HttpOutcome.json({"code": 0, "data": {"x": 1}}))
        async with server({}) as session:
            async with session.post("https://api.bilibili.com/x/test", data={"a": "1"}) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.json(content_type=None), {"code": 0, "data": {"x": 1}})
        self.assertEqual(len(server.attempts), 1)
        self.assertEqual(len(server.dispatched), 1)
        self.assertEqual(server.attempts[0].method, "POST")
        self.assertEqual(server.attempts[0].kwargs["data"], {"a": "1"})

    async def test_timeout_is_dispatched_then_raises(self):
        server = FakeHttp(HttpOutcome.timeout())
        request = None
        async with server({}) as session:
            request = session.post("https://api.bilibili.com/x/test")
        with self.assertRaises(asyncio.TimeoutError):
            await request.__aenter__()
        self.assertEqual(len(server.attempts), 1)
        self.assertEqual(len(server.dispatched), 1)

    async def test_not_dispatched_does_not_count_as_dispatched(self):
        server = FakeHttp(HttpOutcome.not_dispatched())
        with self.assertRaises(aiohttp.ClientConnectionError):
            async with server({}) as session:
                async with session.post("https://api.bilibili.com/x/test") as _:
                    pass
        self.assertEqual(len(server.attempts), 1)
        self.assertEqual(len(server.dispatched), 0)

    async def test_disconnect_is_dispatched_then_raises(self):
        server = FakeHttp(HttpOutcome.disconnect())
        with self.assertRaises(ConnectionResetError):
            async with server({}) as session:
                async with session.post("https://api.bilibili.com/x/test") as _:
                    pass
        self.assertEqual(len(server.attempts), 1)
        self.assertEqual(len(server.dispatched), 1)

    async def test_http_412_returns_html_status(self):
        server = FakeHttp(HttpOutcome.http_412())
        async with server({}) as session:
            async with session.post("https://api.bilibili.com/x/test") as response:
                self.assertEqual(response.status, 412)
                self.assertIn("412", await response.text())
        self.assertEqual(len(server.attempts), 1)
        self.assertEqual(len(server.dispatched), 1)

    async def test_corrupt_body_raises_on_json_not_on_enter(self):
        server = FakeHttp(HttpOutcome.corrupt())
        async with server({}) as session:
            async with session.post("https://api.bilibili.com/x/test") as response:
                self.assertEqual(response.status, 200)
                with self.assertRaises(json.JSONDecodeError):
                    await response.json(content_type=None)
        self.assertEqual(len(server.dispatched), 1)

    async def test_script_order_default_and_exhaustion(self):
        server = FakeHttp(HttpOutcome.json({"code": 0}), HttpOutcome.http_412())
        async with server({}) as session:
            async with session.get("https://api.bilibili.com/x/one") as first:
                self.assertEqual(first.status, 200)
            async with session.get("https://api.bilibili.com/x/two") as second:
                self.assertEqual(second.status, 412)
            with self.assertRaises(AssertionError):
                async with session.get("https://api.bilibili.com/x/unexpected") as _:
                    pass
        self.assertEqual(len(server.attempts), 3)
        self.assertEqual(len(server.dispatched), 2)

    async def test_install_fake_http_drives_real_http_post(self):
        from core import utils as core_utils
        original = core_utils.plugin_http_session
        server = FakeHttp(HttpOutcome.json({"code": 0, "data": {"ok": 1}}))
        with install_fake_http(server, modules=("core.utils",)):
            payload, response = await _probe()._http_post(
                "https://api.bilibili.com/x/test", headers={}, data={"x": 1}
            )
        self.assertEqual(payload, {"code": 0, "data": {"ok": 1}})
        self.assertEqual(response.status, 200)
        self.assertEqual(len(server.attempts), 1)
        self.assertEqual(server.attempts[0].url, "https://api.bilibili.com/x/test")
        self.assertIs(core_utils.plugin_http_session, original)

    async def test_install_fake_http_412_short_circuits_without_json(self):
        server = FakeHttp(HttpOutcome.http_412())
        with install_fake_http(server, modules=("core.utils",)):
            payload, response = await _probe()._http_post(
                "https://api.bilibili.com/x/like", headers={}, data={"x": 1}
            )
        self.assertEqual(payload["code"], -412)
        self.assertEqual(response.status, 412)
        self.assertEqual(len(server.attempts), 1)


class FaultyDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-faulty-db-")
        from core.storage.db import Database

        self.inner = Database(str(Path(self._tmp.name) / "test.sqlite3"))
        await self.inner.open()
        self.db = FaultyDatabase(self.inner)
        await self.db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)", ("seed", '"v1"', 1.0)
        )

    async def asyncTearDown(self):
        await self.db.close()
        self._tmp.cleanup()

    async def _value(self, key):
        row = await self.db.fetch_one("SELECT value FROM kv WHERE key=?", (key,))
        return None if row is None else row["value"]

    async def test_zero_rows_update_reports_zero_and_does_not_write(self):
        self.db.add_rule("UPDATE kv SET value", action="zero_rows")
        affected = await self.db.execute(
            "UPDATE kv SET value=? WHERE key=?", ('"v2"', "seed")
        )
        self.assertEqual(affected, 0)
        self.assertEqual(await self._value("seed"), '"v1"')

    async def test_write_failure_raises_and_leaves_no_row(self):
        self.db.add_rule("INSERT INTO kv", action="raise")
        with self.assertRaises(sqlite3.OperationalError):
            await self.db.execute(
                "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)", ("lost", '"x"', 1.0)
            )
        self.assertIsNone(await self._value("lost"))

    async def test_run_failure_rolls_back_transaction(self):
        self.db.add_rule("UPDATE kv SET value", action="raise")
        with self.assertRaises(sqlite3.OperationalError):
            await self.db.run(lambda conn: conn.execute(
                "UPDATE kv SET value=? WHERE key=?", ('"v3"', "seed")
            ))
        self.assertEqual(await self._value("seed"), '"v1"')

    async def test_transaction_rolls_back_all_steps_on_faulty_step(self):
        self.db.add_rule("UPDATE kv SET value", action="raise")
        with self.assertRaises(sqlite3.OperationalError):
            await self.db.transaction([
                ("INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)", ("rolled", '"x"', 1.0)),
                ("UPDATE kv SET value=? WHERE key=?", ('"v4"', "seed")),
            ])
        self.assertIsNone(await self._value("rolled"))
        self.assertEqual(await self._value("seed"), '"v1"')

    async def test_rule_times_one_then_passes(self):
        self.db.add_rule("INSERT INTO kv", action="raise", times=1)
        with self.assertRaises(sqlite3.OperationalError):
            await self.db.execute(
                "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)", ("twice", '"x"', 1.0)
            )
        await self.db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)", ("twice", '"x"', 1.0)
        )
        self.assertEqual(await self._value("twice"), '"x"')

    async def test_clear_rules_restores_normal_write(self):
        self.db.add_rule("UPDATE kv SET value", action="zero_rows")
        self.assertEqual(
            await self.db.execute("UPDATE kv SET value=? WHERE key=?", ('"v5"', "seed")), 0
        )
        self.db.clear_rules()
        affected = await self.db.execute("UPDATE kv SET value=? WHERE key=?", ('"v5"', "seed"))
        self.assertEqual(affected, 1)
        self.assertEqual(await self._value("seed"), '"v5"')
        self.assertTrue(self.db.is_open)


class FakeCompanionHostTests(unittest.IsolatedAsyncioTestCase):
    """金标准契约：对照 PC 7.6.7（origin/main 72384a1a）校准，不锁旧替身的错误行为。"""

    EXT = "astrbot_plugin_bili_scroll"

    def _host_with_star(self, caps=("proactive.signal",)):
        host = FakeCompanionHost()
        star = host.install_plugin(self.EXT, object())
        token = host.register_extension(
            self.EXT, capabilities=caps, plugin=star, plugin_id=self.EXT
        )
        return host, star, token

    def _granted(self, caps=("proactive.signal",), grant_caps=("proactive.signal",)):
        host, star, token = self._host_with_star(caps)
        version = host.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1",
            capabilities=grant_caps,
        )
        return host, token, version

    def _submit_kwargs(self, token, version, **overrides):
        kwargs = dict(
            extension_id=self.EXT, extension_token=token,
            authorization_version=version, user_id="u1", role_id="role-a",
            window_id="win-1", source_plugin=self.EXT, purpose="chat",
            summary="看完一个视频，想分享这个看点", urgency="ambient",
            idempotency_key="BV1TEST",
        )
        kwargs.update(overrides)
        return kwargs

    # ── 发现 / 协商 ────────────────────────────────────────────────────────
    async def test_capabilities_mirror_7_6_7_dto(self):
        host = FakeCompanionHost()
        self.assertEqual(host.version, "7.6.7")  # 仅测试辅助，不进 DTO
        caps = host.capabilities()
        self.assertEqual(set(caps), {
            "api_version", "product_id", "implemented_domains", "lifecycle_state",
            "cep_protocol_version", "cep_v2_version", "supported_cep_versions",
            "extension_data_capabilities", "cep", "external_memory", "readonly_context",
            "external_state", "external_proactive", "game_session", "artifact_read",
            "protocols", "cep_primitives", "cep_v2_primitives",
        })
        self.assertEqual(caps["api_version"], "companion.product.v1")
        self.assertEqual(caps["product_id"], "private_companion.v2")
        self.assertEqual(caps["lifecycle_state"], "ready")
        self.assertEqual(caps["cep_protocol_version"], "cep.v1")
        self.assertEqual(caps["cep_v2_version"], "cep.v2")
        self.assertEqual(caps["supported_cep_versions"], ["cep.v1", "cep.v2"])
        self.assertEqual(caps["cep"], "cep.v2")
        self.assertEqual(caps["protocols"]["cep"], "cep.v2")
        self.assertEqual(caps["external_memory"], "companion.external-memory.v1")
        self.assertEqual(caps["readonly_context"], "companion.readonly-context.v1")
        self.assertEqual(caps["external_state"], "companion.external-state.v1")
        self.assertEqual(caps["external_proactive"], "companion.external-proactive.v1")
        self.assertEqual(caps["game_session"], "companion.game-session.v1")
        self.assertEqual(caps["artifact_read"], "companion.extension-artifact.v1")
        self.assertEqual(caps["implemented_domains"], [
            "conversation", "identity_relationships", "memory", "life_journal",
            "media_sources", "proactive_tasks", "capability_room", "diagnostics",
        ])
        data = caps["extension_data_capabilities"]
        self.assertEqual(data, sorted(data))
        for name in ("proactive.signal", "afterglow.record", "proactive.ability",
                     "activity_lease.manage", "role_identity.read"):
            self.assertIn(name, data)
        for name in ("role_activities.write", "routine.register"):
            self.assertNotIn(name, data)
        self.assertNotIn("host_version", caps)
        self.assertEqual(len(caps["cep_primitives"]), len(set(caps["cep_primitives"])))
        self.assertNotIn("register_extension", caps["cep_primitives"])
        for name in ("register_extension", "negotiate_cep", "submit_proactive_signal",
                     "record_external_afterglow", "register_proactive_ability",
                     "get_role_public_identity"):
            self.assertIn(name, caps["cep_v2_primitives"])
        other = FakeCompanionHost(version="9.9.9")
        self.assertNotIn("host_version", other.capabilities())
        host.stop()
        self.assertEqual(host.capabilities()["lifecycle_state"], "stopped")

    async def test_negotiate_cep_success_and_advertised_optional_caps(self):
        host = FakeCompanionHost()
        res = host.negotiate_cep(
            client_versions=("cep.v2",), required_primitives=("register_extension",),
            required_capabilities=("proactive.signal",),
        )
        self.assertEqual(res, {
            "ok": True,
            "negotiated_version": "cep.v2",
            "legacy_version": "cep.v1",
            "host_versions": ["cep.v1", "cep.v2"],
            "using_legacy_fields": False,
            "primitives_verified": ["register_extension"],
            "capabilities_verified": ["proactive.signal"],
            "reason": "negotiated",
        })
        self.assertNotIn("version", res)
        self.assertNotIn("capabilities", res)
        self.assertEqual(host.negotiate_cep()["negotiated_version"], "cep.v2")
        # NEG-07：可协商/被广告只证明宿主声明，不等于窗口可授或已授权。
        for cap in ("afterglow.record", "proactive.ability"):
            neg = host.negotiate_cep(client_versions=("cep.v2",), required_capabilities=(cap,))
            self.assertTrue(neg["ok"], neg)
            self.assertEqual(neg["negotiated_version"], "cep.v2")
            self.assertEqual(neg["capabilities_verified"], [cap])
        norm = host.negotiate_cep(
            client_versions=(" CEP.V2 ",),
            required_capabilities=(" PROACTIVE.SIGNAL ",),
        )
        self.assertTrue(norm["ok"], norm)
        self.assertEqual(norm["capabilities_verified"], ["proactive.signal"])

    async def test_negotiate_cep_failure_codes_are_real(self):
        host = FakeCompanionHost()
        ver = host.negotiate_cep(client_versions=("cep.v9",))
        self.assertEqual((ver["ok"], ver["error"], ver["reason"], ver["negotiated_version"]),
                         (False, "cep_version_unsupported", "cep_version_unsupported", ""))
        self.assertEqual(ver["host_versions"], ["cep.v1", "cep.v2"])
        miss_prim = host.negotiate_cep(required_primitives=("routine.register",))
        self.assertEqual((miss_prim["ok"], miss_prim["error"], miss_prim["reason"]),
                         (False, "missing_primitives", "missing_primitives"))
        self.assertEqual(miss_prim["missing_primitives"], ["routine.register"])
        self.assertEqual(miss_prim["negotiated_candidate"], "cep.v2")
        self.assertNotIn("missing_capabilities", miss_prim)
        self.assertEqual(miss_prim["negotiated_version"], "")
        miss_cap = host.negotiate_cep(required_capabilities=("routine.register",))
        self.assertEqual((miss_cap["ok"], miss_cap["error"], miss_cap["reason"]),
                         (False, "missing_capabilities", "missing_capabilities"))
        self.assertEqual(miss_cap["missing_capabilities"], ["routine.register"])
        self.assertEqual(miss_cap["negotiated_candidate"], "cep.v2")
        self.assertNotIn("missing_primitives", miss_cap)
        wrong_api = host.negotiate_cep(expected_api_version="companion.product.v9")
        self.assertEqual((wrong_api["ok"], wrong_api["error"], wrong_api["reason"]),
                         (False, "api_version_mismatch", "api_version_mismatch"))
        self.assertEqual(wrong_api["host_api_version"], "companion.product.v1")
        malformed = (
            ({"client_versions": ()}, "invalid_client_versions"),
            ({"client_versions": ("bad",)}, "invalid_client_versions"),
            ({"client_versions": None}, "invalid_client_versions"),
            ({"required_primitives": 123}, "invalid_required_primitives"),
            ({"required_primitives": ("register_extension", "")}, "invalid_required_primitives"),
            ({"required_capabilities": [1]}, "invalid_required_capabilities"),
        )
        for kwargs, expected in malformed:
            res = host.negotiate_cep(**kwargs)
            self.assertEqual((res["ok"], res["error"], res["reason"], res["negotiated_version"]),
                             (False, expected, expected, ""), kwargs)
        host.stop()
        stopped = host.negotiate_cep(client_versions=("cep.v2",), expected_api_version="bogus")
        self.assertEqual((stopped["ok"], stopped["error"], stopped["reason"]),
                         (False, "lifecycle_stopped", "lifecycle_stopped"))

    # ── 注册 / 凭证 / 轮换 / 卸载 ──────────────────────────────────────────
    async def test_register_rejects_bad_inputs_with_real_exception_types(self):
        host = FakeCompanionHost()
        star = host.install_plugin(self.EXT, object())
        for bad in ("not.a.capability", "role_activities.write", "routine.register"):
            with self.assertRaises(ValueError) as ctx:
                host.register_extension(
                    self.EXT, capabilities=(bad,), plugin=star, plugin_id=self.EXT
                )
            self.assertIn("unsupported extension capability", str(ctx.exception))
            self.assertIn(bad, str(ctx.exception))
        with self.assertRaises(ValueError):
            host.register_extension(self.EXT, capabilities=[1], plugin=star, plugin_id=self.EXT)
        with self.assertRaises(ValueError):
            host.register_extension(self.EXT, capabilities=123, plugin=star, plugin_id=self.EXT)
        with self.assertRaises(ValueError):
            host.register_extension("1bad", capabilities=("proactive.signal",))
        with self.assertRaises(ValueError):
            host.register_extension(
                self.EXT, capabilities=("proactive.signal",), plugin=star,
                plugin_id=self.EXT, enabled="yes",
            )
        with self.assertRaises(ValueError):
            host.register_extension(
                self.EXT, capabilities=("proactive.signal",), plugin=star,
                plugin_id=self.EXT, is_active=123,
            )
        for key, value in (("authorized_accounts", ("u1",)),
                           ("authorized_roles", ("role-a",)),
                           ("authorized_windows", ("win-1",))):
            fresh = FakeCompanionHost()
            fresh_star = fresh.install_plugin(self.EXT, object())
            with self.assertRaises(PermissionError) as ctx:
                fresh.register_extension(
                    self.EXT, capabilities=("proactive.signal",), plugin=fresh_star,
                    plugin_id=self.EXT, **{key: value},
                )
            self.assertEqual(str(ctx.exception), "host_account_grant_required")
        token = host.register_extension(
            self.EXT, capabilities=(" Proactive.Signal ",), plugin=star, plugin_id=self.EXT
        )
        prefix = f"ext:{self.EXT}:"
        self.assertTrue(token.startswith(prefix))
        suffix = token[len(prefix):]
        self.assertEqual(len(suffix), 48)
        int(suffix, 16)

    async def test_register_plugin_identity_and_token_rotation(self):
        host = FakeCompanionHost()
        star = object()
        with self.assertRaises(PermissionError) as ctx:
            host.register_extension(
                self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
            )
        self.assertEqual(str(ctx.exception), "extension_instance_mismatch")
        host.install_plugin(self.EXT, star)
        with self.assertRaises(PermissionError) as ctx:
            host.register_extension(
                self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id="other_plugin"
            )
        self.assertEqual(str(ctx.exception), "extension_instance_mismatch")
        token = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
        )
        with self.assertRaises(PermissionError) as ctx:
            host.register_extension(
                self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
            )
        self.assertEqual(str(ctx.exception), "extension_id_already_registered")
        with self.assertRaises(PermissionError) as ctx:
            host.register_extension(
                self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT,
                extension_token="ext:wrong",
            )
        self.assertEqual(str(ctx.exception), "extension_id_already_registered")
        rotated = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT,
            extension_token=token,
        )
        self.assertNotEqual(rotated, token)
        stale_target = host.get_extension_target(extension_id=self.EXT, extension_token=token)
        self.assertEqual((stale_target["ok"], stale_target["error"], stale_target["reason"]),
                         (False, "extension_credential_mismatch", "extension_credential_mismatch"))
        fresh_target = host.get_extension_target(extension_id=self.EXT, extension_token=rotated)
        self.assertEqual((fresh_target["ok"], fresh_target["error"]),
                         (False, "account_not_authorized"))
        stale = await host.submit_proactive_signal(
            "s-old-token",
            **self._submit_kwargs(token, "", role_id="role-a", window_id="win-1"),
        )
        self.assertEqual((stale["ok"], stale["accepted"], stale["error"], stale["contact_id"]),
                         (False, False, "extension_credential_mismatch", ""))

    async def test_active_state_disabled_plugin_hot_reload_and_stop(self):
        host = FakeCompanionHost()
        star = object()
        host.install_plugin(self.EXT, star)
        flag = {"active": True}
        token = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT,
            is_active=lambda: flag["active"],
        )
        version = host.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1",
            capabilities=("proactive.signal",),
        )

        async def submit(sid, ext_token=token, **overrides):
            overrides.setdefault("idempotency_key", f"K-{sid}")
            return await host.submit_proactive_signal(
                sid, **self._submit_kwargs(ext_token, version, **overrides)
            )

        self.assertTrue((await submit("s-active"))["accepted"])
        flag["active"] = False
        self.assertEqual((await submit("s-inactive"))["error"], "unregistered_extension")
        flag["active"] = True
        self.assertTrue((await submit("s-active-2"))["accepted"])

        with self.assertRaises(PermissionError) as ctx:
            host.set_extension_enabled(self.EXT, False)
        self.assertEqual(str(ctx.exception), "extension_credential_required")
        with self.assertRaises(PermissionError) as ctx:
            host.set_extension_enabled(self.EXT, False, extension_token="wrong")
        self.assertEqual(str(ctx.exception), "extension_credential_mismatch")
        self.assertTrue(host.set_extension_enabled(self.EXT, False, extension_token=token))
        self.assertEqual((await submit("s-disabled"))["error"], "unregistered_extension")
        self.assertEqual(
            host.get_extension_target(
                extension_id=self.EXT, extension_token=token, user_id="u1",
                role_id="role-a", window_id="win-1",
            )["error"],
            "unregistered_extension",
        )
        self.assertTrue(host.set_extension_enabled(self.EXT, True, extension_token=token))
        self.assertTrue((await submit("s-enabled"))["accepted"])
        self.assertFalse(host.set_extension_enabled("ghost_ext", True, extension_token=token))
        self.assertFalse(host.set_extension_enabled(self.EXT, "not-bool", extension_token=token))

        host.set_plugin_activated(self.EXT, False)
        self.assertEqual((await submit("s-star-off"))["error"], "unregistered_extension")
        host.set_plugin_activated(self.EXT, True)
        self.assertTrue((await submit("s-star-on"))["accepted"])

        # REL-02：插件热重载的新 Star 实例同 ID 再注册，旧实例/旧 token 失效；窗口行保留。
        new_star = object()
        host.replace_plugin(self.EXT, new_star)
        self.assertEqual((await submit("s-reload-old"))["error"], "unregistered_extension")
        new_token = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=new_star, plugin_id=self.EXT
        )
        self.assertNotEqual(new_token, token)
        self.assertEqual(
            (await submit("s-reload-old2", ext_token=token))["error"],
            "extension_credential_mismatch",
        )
        self.assertTrue((await submit("s-reload-new", ext_token=new_token))["accepted"])

        # enabled=False 注册即回到 unregistered_extension，且停用不吊销 token。
        host2 = FakeCompanionHost()
        star2 = host2.install_plugin(self.EXT, object())
        token2 = host2.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star2, plugin_id=self.EXT,
            enabled=False,
        )
        self.assertEqual(
            host2.get_extension_target(extension_id=self.EXT, extension_token=token2)["error"],
            "unregistered_extension",
        )
        self.assertTrue(host2.set_extension_enabled(self.EXT, True, extension_token=token2))
        self.assertEqual(
            host2.get_extension_target(extension_id=self.EXT, extension_token=token2)["error"],
            "account_not_authorized",
        )

    async def test_unregister_paths_and_credential_check_order(self):
        host = FakeCompanionHost()
        star = host.install_plugin(self.EXT, object())
        token = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
        )
        payload = dict(extension_id=self.EXT, user_id="u1", source_plugin=self.EXT, summary="hi")
        # CRED-03：从未注册的 ID 先查活跃注册，token 缺失也回 unregistered_extension。
        for bad_token in ("", "  ", None, 123, "wrong-token"):
            res = await host.submit_proactive_signal(
                "s-ghost", extension_token=bad_token, **{**payload, "extension_id": "ghost_ext"}
            )
            self.assertEqual((res["error"], res["reason"]),
                             ("unregistered_extension", "unregistered_extension"))
        # 已注册后缺失/空白/非字符串 -> required；非 ASCII/错误 -> mismatch。
        for bad_token in ("", "   ", None, 123):
            res = await host.submit_proactive_signal("s-cred", extension_token=bad_token, **payload)
            self.assertEqual(res["error"], "extension_credential_required")
        self.assertEqual(
            (await host.submit_proactive_signal("s-cred", extension_token="ext:令牌", **payload))["error"],
            "extension_credential_mismatch",
        )
        self.assertEqual(
            (await host.submit_proactive_signal("s-cred", extension_token="ext:wrong", **payload))["error"],
            "extension_credential_mismatch",
        )
        padded = await host.submit_proactive_signal(
            "s-cred", extension_token=f"  {token}  ", **payload
        )
        self.assertEqual(padded["error"], "account_not_authorized")

        with self.assertRaises(PermissionError) as ctx:
            host.unregister_extension(self.EXT)
        self.assertEqual(str(ctx.exception), "extension_credential_required")
        with self.assertRaises(PermissionError) as ctx:
            host.unregister_extension(self.EXT, extension_token="wrong")
        self.assertEqual(str(ctx.exception), "extension_credential_mismatch")
        self.assertFalse(host.unregister_extension("ghost_ext"))
        self.assertFalse(host.unregister_extension(""))
        self.assertTrue(host.unregister_extension(self.EXT, extension_token=token))
        self.assertFalse(host.unregister_extension(self.EXT, extension_token=token))
        after = await host.submit_proactive_signal("s-after", extension_token=token, **payload)
        self.assertEqual(after["error"], "unregistered_extension")

        host2 = FakeCompanionHost()
        star2 = host2.install_plugin(self.EXT, object())
        token2 = host2.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star2, plugin_id=self.EXT
        )
        self.assertTrue(host2.unregister_extension(token2))
        self.assertFalse(host2.unregister_extension(token2))
        stale = await host2.submit_proactive_signal("s-stale", extension_token=token2, **payload)
        self.assertEqual(stale["error"], "unregistered_extension")

    # ── 窗口授权 / 版本 / 目标回执 / 撤销 ─────────────────────────────────
    async def test_get_extension_target_receipt_versions_and_multi_window(self):
        host, star, token = self._host_with_star()
        no_grant = host.get_extension_target(extension_id=self.EXT, extension_token=token)
        self.assertEqual(no_grant, {
            "ok": False, "error": "account_not_authorized", "reason": "account_not_authorized",
        })
        missing = host.get_extension_target(extension_id=self.EXT, extension_token="")
        self.assertEqual((missing["ok"], missing["error"], missing["reason"]),
                         (False, "extension_credential_required", "extension_credential_required"))
        wrong = host.get_extension_target(extension_id=self.EXT, extension_token="ext:wrong")
        self.assertEqual(wrong["error"], "extension_credential_mismatch")
        ghost = host.get_extension_target(extension_id="ghost_ext", extension_token="")
        self.assertEqual(ghost["error"], "unregistered_extension")

        v1 = host.grant_window(self.EXT, user_id="u1", role_id="role-a", window_id="win-1")
        t1 = host.get_extension_target(
            extension_id=self.EXT, extension_token=token,
            user_id="u1", role_id="role-a", window_id="win-1",
        )
        self.assertTrue(t1["ok"], t1)
        self.assertEqual(t1["authorization_version"], v1)
        self.assertEqual(t1["capabilities"], ["proactive.signal"])
        self.assertEqual((t1["user_id"], t1["role_id"], t1["window_id"]),
                         ("u1", "role-a", "win-1"))
        auto = host.get_extension_target(extension_id=self.EXT, extension_token=token)
        self.assertTrue(auto["ok"])
        self.assertEqual(auto["authorization_version"], v1)

        v2 = host.grant_window(self.EXT, user_id="u1", role_id="role-a", window_id="win-1")
        self.assertNotEqual(v2, v1)
        self.assertEqual(
            host.get_extension_target(
                extension_id=self.EXT, extension_token=token,
                user_id="u1", role_id="role-a", window_id="win-1",
            )["authorization_version"],
            v2,
        )
        stale = await host.submit_proactive_signal(
            "s-old-version", **self._submit_kwargs(token, v1)
        )
        self.assertEqual(stale["error"], "authorization_changed")

        v_other = host.grant_window(self.EXT, user_id="u1", role_id="role-b", window_id="win-2")
        ambiguous = host.get_extension_target(
            extension_id=self.EXT, extension_token=token, user_id="u1"
        )
        self.assertEqual((ambiguous["ok"], ambiguous["error"], ambiguous["reason"]),
                         (False, "ambiguous_target", "ambiguous_target"))
        tb = host.get_extension_target(
            extension_id=self.EXT, extension_token=token,
            user_id="u1", role_id="role-b", window_id="win-2",
        )
        self.assertTrue(tb["ok"])
        self.assertEqual(tb["authorization_version"], v_other)
        ta = host.get_extension_target(
            extension_id=self.EXT, extension_token=token,
            user_id="u1", role_id="role-a", window_id="win-1",
        )
        self.assertEqual(ta["authorization_version"], v2)
        wrong_window = await host.submit_proactive_signal(
            "s-wrong-window",
            **self._submit_kwargs(token, v2, role_id="role-a", window_id="win-2"),
        )
        self.assertEqual(wrong_window["error"], "authorization_changed")
        good = await host.submit_proactive_signal("s-good", **self._submit_kwargs(token, v2))
        self.assertTrue(good["accepted"])

    async def test_window_mode_requires_plugin_self(self):
        host = FakeCompanionHost()
        token = host.register_extension(self.EXT, capabilities=("proactive.signal",))
        version = host.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1"
        )
        with_ver = await host.submit_proactive_signal(
            "s-no-plugin", **self._submit_kwargs(token, version)
        )
        self.assertEqual(with_ver["error"], "host_account_grant_required")
        no_ver = await host.submit_proactive_signal(
            "s-no-plugin-nover", **self._submit_kwargs(token, "")
        )
        self.assertEqual(no_ver["error"], "account_not_authorized")
        target = host.get_extension_target(
            extension_id=self.EXT, extension_token=token,
            user_id="u1", role_id="role-a", window_id="win-1",
        )
        self.assertEqual(target["error"], "host_account_grant_required")

    async def test_signal_window_authorization_errors_success_and_dedup(self):
        host, star, token = self._host_with_star()
        first = await host.submit_proactive_signal("s1", **self._submit_kwargs(token, ""))
        self.assertEqual(
            (first["ok"], first["accepted"], first["error"], first["reason"],
             first["signal_id"], first["contact_id"]),
            (False, False, "account_not_authorized", "account_not_authorized", "s1", ""),
        )
        self.assertEqual(len(host.signals), 0)
        bogus = await host.submit_proactive_signal("s1", **self._submit_kwargs(token, "v-bogus"))
        self.assertEqual(bogus["error"], "authorization_changed")

        version = host.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1",
            capabilities=("proactive.signal",),
        )
        missing = await host.submit_proactive_signal("s1", **self._submit_kwargs(token, ""))
        self.assertEqual(missing["error"], "authorization_changed")
        wrong_user_ver = await host.submit_proactive_signal(
            "s1", **self._submit_kwargs(token, version, user_id="u2")
        )
        self.assertEqual(wrong_user_ver["error"], "authorization_changed")
        wrong_user_nover = await host.submit_proactive_signal(
            "s1", **self._submit_kwargs(token, "", user_id="u2")
        )
        self.assertEqual(wrong_user_nover["error"], "account_not_authorized")
        for override in ({"role_id": "role-b"}, {"window_id": "win-2"}):
            bad = await host.submit_proactive_signal(
                "s1", **self._submit_kwargs(token, version, **override)
            )
            self.assertEqual(bad["error"], "authorization_changed")
        padded_id = await host.submit_proactive_signal(
            "s1", **self._submit_kwargs(token, version, user_id=" u1 ")
        )
        self.assertEqual(padded_id["error"], "invalid_target_id")
        self.assertEqual(len(host.signals), 0)

        accepted = await host.submit_proactive_signal(
            "sig-ok", **self._submit_kwargs(token, version)
        )
        self.assertTrue(accepted["ok"])
        self.assertTrue(accepted["accepted"])
        self.assertEqual(accepted["signal_id"], "sig-ok")
        self.assertTrue(accepted["contact_id"].startswith("ext-contact-"))
        self.assertEqual(len(accepted["contact_id"]), len("ext-contact-") + 16)
        self.assertEqual(accepted, {
            "ok": True,
            "accepted": True,
            "signal_id": "sig-ok",
            "contact_id": accepted["contact_id"],
            "reason": "queued",
            "urgency": "ambient",
            "user_explicit": False,
        })
        self.assertEqual(len(host.signals), 1)
        record = host.signals[0]
        self.assertTrue(record["contact_id"].startswith("ext-contact-"))
        self.assertEqual(record["summary"], "看完一个视频，想分享这个看点")
        self.assertEqual(record["source_plugin"], self.EXT)
        self.assertEqual(record["purpose"], "chat")
        self.assertEqual(record["facts"], {})
        self.assertEqual(record["urgency"], "ambient")
        self.assertIs(record["user_explicit"], False)
        self.assertEqual(record["idempotency_key"], "BV1TEST")
        self.assertEqual(record["ttl_seconds"], 1800)
        self.assertEqual(record["user_id"], "u1")
        self.assertEqual(record["role_id"], "role-a")

        # IDEM-01：同 (user, source, idem) 不同 signal_id -> 返回原 contact，不新增。
        dup = await host.submit_proactive_signal(
            "sig-other", **self._submit_kwargs(token, version)
        )
        self.assertEqual(dup, {
            "ok": False,
            "accepted": False,
            "deduplicated": True,
            "signal_id": "sig-other",
            "contact_id": accepted["contact_id"],
            "error": "duplicate_idempotency_key",
            "reason": "duplicate_idempotency_key",
        })
        self.assertEqual(len(host.signals), 1)

    async def test_revocation_empty_caps_and_narrowed_caps(self):
        host, token, version = self._granted()
        accepted = await host.submit_proactive_signal(
            "sig-ok", **self._submit_kwargs(token, version, idempotency_key="K1")
        )
        self.assertTrue(accepted["accepted"])
        self.assertTrue(host.revoke_windows(self.EXT))
        row = host.window_grant(self.EXT)
        self.assertEqual(set(row.capabilities), set())
        self.assertNotEqual(row.version, version)
        for idx, ver in enumerate((version, row.version)):
            denied = await host.submit_proactive_signal(
                f"s-revoked-{idx}", **self._submit_kwargs(token, ver, idempotency_key=f"R{idx}")
            )
            self.assertFalse(denied["accepted"])
            self.assertEqual(denied["error"], "authorization_changed")
        no_ver = await host.submit_proactive_signal(
            "s-revoked-nover", **self._submit_kwargs(token, "", idempotency_key="RN")
        )
        self.assertEqual(no_ver["error"], "account_not_authorized")
        target = host.get_extension_target(
            extension_id=self.EXT, extension_token=token,
            user_id="u1", role_id="role-a", window_id="win-1",
        )
        self.assertEqual((target["ok"], target["error"]), (False, "account_not_authorized"))
        q_rev = await host.get_proactive_contact_status(
            "u1", accepted["contact_id"], extension_id=self.EXT, extension_token=token,
            authorization_version=version, role_id="role-a", window_id="win-1",
        )
        self.assertEqual((q_rev["status"], q_rev["error"], q_rev["delivered"]),
                         ("not_found", "authorization_changed", False))
        self.assertEqual(len(host.signals), 1)

        # 直接保存空能力：旧/新版本都 authorization_changed，而非 capability_denied。
        host2, token2, _old = self._granted()
        empty_ver = host2.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1", capabilities=()
        )
        empty = await host2.submit_proactive_signal(
            "s-empty", **self._submit_kwargs(token2, empty_ver, idempotency_key="E1")
        )
        self.assertEqual(empty["error"], "authorization_changed")
        self.assertEqual(
            host2.get_extension_target(
                extension_id=self.EXT, extension_token=token2,
                user_id="u1", role_id="role-a", window_id="win-1",
            )["error"],
            "account_not_authorized",
        )

        # REV-02 / WIN-08：缩为仅 role_identity.read；旧版本失效，新版本调用主动能力 denied。
        host3, star3, token3 = self._host_with_star(
            caps=("proactive.signal", "role_identity.read")
        )
        v_all = host3.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1",
            capabilities=("proactive.signal", "role_identity.read"),
        )
        v_narrow = host3.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1",
            capabilities=("role_identity.read",),
        )
        self.assertNotEqual(v_all, v_narrow)
        old = await host3.submit_proactive_signal(
            "s-old", **self._submit_kwargs(token3, v_all, idempotency_key="P1")
        )
        self.assertEqual(old["error"], "authorization_changed")
        narrowed = await host3.submit_proactive_signal(
            "s-new", **self._submit_kwargs(token3, v_narrow, idempotency_key="P2")
        )
        self.assertEqual(narrowed["error"], "capability_denied")
        target_narrow = host3.get_extension_target(
            extension_id=self.EXT, extension_token=token3,
            user_id="u1", role_id="role-a", window_id="win-1",
        )
        self.assertTrue(target_narrow["ok"])
        self.assertEqual(target_narrow["capabilities"], ["role_identity.read"])
        self.assertEqual(target_narrow["authorization_version"], v_narrow)
        status_narrow = await host3.get_proactive_contact_status(
            "u1", "ext-contact-0000000000000000", extension_id=self.EXT,
            extension_token=token3, authorization_version=v_narrow,
            role_id="role-a", window_id="win-1",
        )
        self.assertEqual(
            (status_narrow["status"], status_narrow["reason"], status_narrow["error"],
             status_narrow["delivered"]),
            ("unavailable", "capability_denied", "capability_denied", False),
        )
        self.assertEqual(host3.signals, [])

    async def test_rebind_window_invalidates_old_grant(self):
        host, token, version = self._granted()
        self.assertTrue(host.rebind_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1"
        ))
        stale = await host.submit_proactive_signal(
            "s-stale", **self._submit_kwargs(token, version)
        )
        self.assertEqual(stale["error"], "authorization_changed")
        target = host.get_extension_target(
            extension_id=self.EXT, extension_token=token,
            user_id="u1", role_id="role-a", window_id="win-1",
        )
        self.assertEqual((target["ok"], target["error"]), (False, "authorization_changed"))
        v2 = host.grant_window(self.EXT, user_id="u1", role_id="role-b", window_id="win-2")
        self.assertNotEqual(v2, version)
        old_on_new = await host.submit_proactive_signal(
            "s-old-on-new",
            **self._submit_kwargs(token, version, role_id="role-b", window_id="win-2"),
        )
        self.assertEqual(old_on_new["error"], "authorization_changed")
        ok = await host.submit_proactive_signal(
            "s-new-window",
            **self._submit_kwargs(token, v2, role_id="role-b", window_id="win-2"),
        )
        self.assertTrue(ok["accepted"])

    async def test_afterglow_pull_lease_negative_contract(self):
        host, star, token = self._host_with_star(
            caps=("proactive.signal", "afterglow.record", "proactive.ability",
                  "activity_lease.manage")
        )
        for cap in ("afterglow.record", "proactive.ability", "activity_lease.manage"):
            with self.assertRaises(PermissionError) as ctx:
                host.grant_window(self.EXT, user_id="u1", capabilities=(cap,))
            self.assertEqual(str(ctx.exception), "capability_denied")
        host.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1"
        )
        self.assertEqual(set(host.window_grant(self.EXT).capabilities), {"proactive.signal"})

        no_grant, _star2, token2 = self._host_with_star(
            caps=("proactive.signal", "afterglow.record")
        )
        r1 = no_grant.record_external_afterglow(
            "e1", extension_id=self.EXT, extension_token=token2, user_id="u1",
            role_id="role-a", window_id="win-1", source_plugin=self.EXT,
            kind="video", summary="看完了",
        )
        self.assertEqual((r1["ok"], r1["error"], r1["reason"]),
                         (False, "account_not_authorized", "account_not_authorized"))
        # 已有别的窗口行时，无版本入参的调用过不了 version == current 检查。
        r2 = host.record_external_afterglow(
            "e2", extension_id=self.EXT, extension_token=token, user_id="u1",
            role_id="role-a", window_id="win-1", source_plugin=self.EXT,
            kind="video", summary="看完了",
        )
        self.assertEqual((r2["ok"], r2["error"], r2["reason"]),
                         (False, "authorization_changed", "authorization_changed"))
        self.assertEqual(host.signals, [])
        self.assertEqual(no_grant.signals, [])

        plain, star3, token3 = self._host_with_star()
        r3 = plain.record_external_afterglow(
            "e3", extension_id=self.EXT, extension_token=token3, user_id="u1",
            source_plugin=self.EXT, kind="video", summary="x",
        )
        self.assertEqual(r3["error"], "capability_denied")
        with self.assertRaises(PermissionError) as ctx:
            plain.recent_external_afterglows(
                extension_id=self.EXT, extension_token=token3, user_id="u1"
            )
        self.assertEqual(str(ctx.exception), "capability_denied")
        # P-04 首版不做的正例面保持缺失，不能误当已支持。
        for name in ("put_external_state", "list_external_states", "begin_activity_lease",
                     "register_proactive_ability", "get_role_public_identity",
                     "get_role_context_snapshot"):
            self.assertFalse(hasattr(plain, name), name)

    # ── 载荷：summary / facts / media_ref / 来源 / TTL ─────────────────────
    async def test_summary_truncates_500_and_normalizes(self):
        host, token, version = self._granted()

        async def submit(sid, **overrides):
            overrides.setdefault("idempotency_key", f"K-{sid}")
            return await host.submit_proactive_signal(
                sid, **self._submit_kwargs(token, version, **overrides)
            )

        long_res = await submit("sig-long", summary="x" * 600)
        self.assertTrue(long_res["accepted"])
        self.assertEqual(long_res["reason"], "queued")
        self.assertEqual(len(host.signals[-1]["summary"]), 500)
        self.assertEqual(host.signals[-1]["summary"], "x" * 500)
        exact = await submit("sig-exact", summary="y" * 500)
        self.assertTrue(exact["accepted"])
        self.assertEqual(host.signals[-1]["summary"], "y" * 500)
        over = await submit("sig-501", summary="z" * 501)
        self.assertTrue(over["accepted"])
        self.assertEqual(host.signals[-1]["summary"], "z" * 500)
        collapsed = await submit("sig-ws", summary="  <tag> \t  a    b\n<b>  ")
        self.assertTrue(collapsed["accepted"])
        self.assertEqual(host.signals[-1]["summary"], "‹tag› a b ‹b›")
        angle = await submit("sig-angle", summary="<>")
        self.assertTrue(angle["accepted"])
        self.assertEqual(host.signals[-1]["summary"], "‹›")
        for bad in ("", " \t\n", None, 123):
            res = await submit("sig-empty", summary=bad)
            self.assertEqual(res, {
                "ok": False, "accepted": False, "signal_id": "sig-empty",
                "contact_id": "", "error": "empty_summary", "reason": "empty_summary",
            })
        self.assertEqual(len(host.signals), 5)
        for record in host.signals:
            self.assertNotEqual(record.get("error"), "summary_too_long")

        spaced = await submit("  my   signal  ")
        self.assertEqual(spaced["signal_id"], "my signal")
        self.assertEqual(host.signals[-1]["signal_id"], "my signal")
        long_sid = await submit("a" * 130)
        self.assertEqual(long_sid["signal_id"], "a" * 120)
        self.assertEqual(host.signals[-1]["signal_id"], "a" * 120)
        for bad_sid in ("", "   ", None, 123):
            res = await host.submit_proactive_signal(
                bad_sid, **self._submit_kwargs(token, version, idempotency_key="K-bad-sid")
            )
            self.assertEqual((res["ok"], res["accepted"], res["error"], res["reason"],
                              res["signal_id"], res["contact_id"]),
                             (False, False, "invalid_signal_id", "invalid_signal_id", "", ""))

    async def test_facts_sanitization_is_bounded(self):
        host, token, version = self._granted()

        async def submit(sid, **overrides):
            overrides.setdefault("idempotency_key", f"K-{sid}")
            return await host.submit_proactive_signal(
                sid, **self._submit_kwargs(token, version, **overrides)
            )

        many = {f"k{i}": i for i in range(30)}
        res = await submit("sig-keys", facts=many)
        self.assertTrue(res["accepted"])
        self.assertEqual(len(host.signals[-1]["facts"]), 24)
        self.assertEqual(list(host.signals[-1]["facts"]), [f"k{i}" for i in range(24)])
        self.assertEqual(len(many), 30)

        res = await submit("sig-explicit-false", facts={
            "user_explicit": False, "mood": "happy", "n": 0, "flag": False,
        })
        self.assertTrue(res["accepted"])
        stored = host.signals[-1]["facts"]
        self.assertEqual(stored, {"mood": "happy", "n": 0, "flag": False})
        self.assertNotIn("user_explicit", stored)

        res = await submit("sig-long-facts", facts={
            "zh": "汉" * 200, "ascii": "a" * 200, "spaced": "  a\t b  ",
        })
        self.assertTrue(res["accepted"])
        stored = host.signals[-1]["facts"]
        self.assertEqual(len(stored["zh"]), 160)
        self.assertEqual(stored["zh"], "汉" * 160)
        self.assertEqual(len(stored["ascii"]), 160)
        self.assertEqual(stored["spaced"], "a b")

        res = await submit("sig-nested", facts={
            "l1": {"l2": {"l3": "deep-ok", "drop_me": {"l4": "too-deep"}}},
        })
        self.assertTrue(res["accepted"])
        stored = host.signals[-1]["facts"]
        self.assertEqual(stored["l1"]["l2"]["l3"], "deep-ok")
        self.assertNotIn("too-deep", json.dumps(stored, ensure_ascii=False))
        self.assertNotIn("l4", json.dumps(stored, ensure_ascii=False))

        res = await submit("sig-lists", facts={
            "items": list(range(40)), "matrix": [list(range(20))],
        })
        self.assertTrue(res["accepted"])
        stored = host.signals[-1]["facts"]
        self.assertEqual(stored["items"], list(range(16)))
        self.assertEqual(stored["matrix"], [list(range(16))])

        huge = {f"b{i}": "汉" * 160 for i in range(12)}
        res = await submit("sig-bytes", facts=huge)
        self.assertTrue(res["accepted"])
        stored = host.signals[-1]["facts"]
        encoded = json.dumps(stored, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(encoded), 2048)
        self.assertGreater(len(stored), 0)
        self.assertLess(len(stored), 12)
        self.assertEqual(list(stored), [f"b{i}" for i in range(len(stored))])

        for idx, bad in enumerate(([("user_explicit", True)], "text", 123, None)):
            res = await submit(f"sig-nonmap-{idx}", facts=bad)
            self.assertTrue(res["accepted"], (bad, res))
            self.assertEqual(host.signals[-1]["facts"], {})

    async def test_media_ref_is_bounded_per_real_source(self):
        host, token, version = self._granted()

        async def submit(sid, **overrides):
            overrides.setdefault("idempotency_key", f"K-{sid}")
            return await host.submit_proactive_signal(
                sid, **self._submit_kwargs(token, version, **overrides)
            )

        res = await submit("sig-media-str", media_ref="  cover \t https://x.test/a  ")
        self.assertTrue(res["accepted"])
        self.assertEqual(host.signals[-1]["media_ref"], "cover https://x.test/a")
        res = await submit("sig-media-long", media_ref="m" * 600)
        self.assertTrue(res["accepted"])
        self.assertEqual(host.signals[-1]["media_ref"], "m" * 512)
        res = await submit("sig-media-map", media_ref={f"k{i}": "汉" * 250 for i in range(20)})
        self.assertTrue(res["accepted"])
        stored = host.signals[-1]["media_ref"]
        self.assertIsInstance(stored, dict)
        self.assertGreater(len(stored), 0)
        self.assertLessEqual(len(stored), 12)
        encoded = json.dumps(stored, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(encoded), 1024)
        for value in stored.values():
            self.assertLessEqual(len(value), 200)
        for idx, bad in enumerate((123, ["x"], True)):
            res = await submit(f"sig-media-none-{idx}", media_ref=bad)
            self.assertTrue(res["accepted"], (bad, res))
            self.assertIsNone(host.signals[-1]["media_ref"])

    async def test_payload_privilege_urgency_source_and_ttl(self):
        host, token, version = self._granted()

        async def submit(sid, **overrides):
            overrides.setdefault("idempotency_key", f"K-{sid}")
            return await host.submit_proactive_signal(
                sid, **self._submit_kwargs(token, version, **overrides)
            )

        for overrides in (
            {"user_explicit": True}, {"user_explicit": 1},
            {"urgency": "user_explicit"}, {"urgency": " USER_EXPLICIT "},
            {"facts": {"user_explicit": True}}, {"facts": {"user_explicit": 1}},
            {"urgency": "user_explicit", "facts": {"user_explicit": True}},
        ):
            res = await submit("sig-forbidden", **overrides)
            self.assertEqual(res, {
                "ok": False, "accepted": False, "signal_id": "sig-forbidden",
                "contact_id": "", "error": "forbidden_privilege_claim",
                "reason": "forbidden_privilege_claim",
            }, overrides)
        for bad in ("urgent", "urgent_hack", 123, True):
            res = await submit("sig-bad-urgency", urgency=bad)
            self.assertEqual((res["ok"], res["accepted"], res["error"], res["reason"]),
                             (False, False, "invalid_urgency", "invalid_urgency"), bad)
        self.assertEqual(host.signals, [])

        for idx, (raw, expected) in enumerate((
            (" TIMELY ", "timely"), ("AMBIENT", "ambient"), ("", "ambient"), (None, "ambient"),
        )):
            res = await submit(f"sig-urgency-{idx}", urgency=raw)
            self.assertTrue(res["accepted"], (raw, res))
            self.assertEqual(res["urgency"], expected)
            self.assertEqual(host.signals[-1]["urgency"], expected)
            self.assertIs(res["user_explicit"], False)
            self.assertIs(host.signals[-1]["user_explicit"], False)

        res = await submit("sig-facts-false", facts={"user_explicit": False, "mood": "calm"})
        self.assertTrue(res["accepted"])
        self.assertEqual(host.signals[-1]["facts"], {"mood": "calm"})

        default_src = await submit("sig-src-empty", source_plugin="")
        self.assertTrue(default_src["accepted"])
        self.assertEqual(host.signals[-1]["source_plugin"], self.EXT)
        padded_src = await submit("sig-src-padded", source_plugin=f"  {self.EXT}  ")
        self.assertTrue(padded_src["accepted"])
        self.assertEqual(host.signals[-1]["source_plugin"], self.EXT)
        for bad in (123, "   ", "bad\nname", "x" * 121):
            res = await submit("sig-src-bad", source_plugin=bad)
            self.assertEqual((res["ok"], res["accepted"], res["error"], res["reason"]),
                             (False, False, "invalid_source_plugin", "invalid_source_plugin"), bad)
        foreign = await submit("sig-src-foreign", source_plugin="evil_ext")
        self.assertEqual((foreign["ok"], foreign["accepted"], foreign["error"]),
                         (False, False, "account_not_authorized"))

        purpose = await submit("sig-purpose", purpose="  LiFe  ")
        self.assertTrue(purpose["accepted"])
        self.assertEqual(host.signals[-1]["purpose"], "life")
        purpose_none = await submit("sig-purpose-none", purpose=None)
        self.assertEqual(host.signals[-1]["purpose"], "chat")
        purpose_long = await submit("sig-purpose-long", purpose="a" * 60)
        self.assertEqual(host.signals[-1]["purpose"], "a" * 40)

        default_ttl = await submit("sig-ttl-default")
        self.assertEqual(host.signals[-1]["ttl_seconds"], 1800)
        for idx, (raw, expected) in enumerate((
            (1, 60), (0, 60), (-5, 60), (59, 60), (60, 60), (61, 61),
            (999999, 7200), ("999999", 7200), ("1", 60), ("abc", 1800),
            (None, 1800), (1800, 1800),
        )):
            res = await submit(f"sig-ttl-{idx}", ttl_seconds=raw)
            self.assertTrue(res["accepted"], (raw, res))
            self.assertEqual(host.signals[-1]["ttl_seconds"], expected, raw)

    async def test_payload_validation_order_before_target_resolution(self):
        host, token, version = self._granted()
        empty_before_version = await host.submit_proactive_signal(
            "s1", **self._submit_kwargs(token, "wrong-version", summary="  ")
        )
        self.assertEqual(empty_before_version["error"], "empty_summary")
        forbidden_first = await host.submit_proactive_signal(
            "s1", **self._submit_kwargs(
                token, "wrong-version", user_explicit=True, source_plugin="evil", summary=""
            )
        )
        self.assertEqual(forbidden_first["error"], "forbidden_privilege_claim")
        urgency_first = await host.submit_proactive_signal(
            "s1", **self._submit_kwargs(token, version, urgency="urgent", source_plugin="evil")
        )
        self.assertEqual(urgency_first["error"], "invalid_urgency")
        source_first = await host.submit_proactive_signal(
            "s1", **self._submit_kwargs(token, version, source_plugin="evil_ext", summary="")
        )
        self.assertEqual(source_first["error"], "account_not_authorized")
        bad_sid = await host.submit_proactive_signal(
            "", **self._submit_kwargs(token, version, user_explicit=True)
        )
        self.assertEqual(bad_sid["error"], "invalid_signal_id")
        no_token = await host.submit_proactive_signal(
            "", extension_id=self.EXT, extension_token="", user_explicit=True, summary=""
        )
        self.assertEqual((no_token["ok"], no_token["accepted"], no_token["error"],
                          no_token["signal_id"], no_token["contact_id"]),
                         (False, False, "extension_credential_required", "", ""))
        self.assertEqual(host.signals, [])

    # ── 幂等 / TTL / 宿主重载 / 停机关闭 ───────────────────────────────────
    async def test_idempotency_duplicate_signal_and_ttl_expiry(self):
        host, token, version = self._granted()
        first = await host.submit_proactive_signal(
            "sig-same", **self._submit_kwargs(token, version, idempotency_key="BV1")
        )
        self.assertTrue(first["accepted"])
        cid = first["contact_id"]
        self.assertEqual(len(host.signals), 1)
        dup_key = await host.submit_proactive_signal(
            "sig-other", **self._submit_kwargs(token, version, idempotency_key="BV1")
        )
        self.assertEqual(dup_key, {
            "ok": False, "accepted": False, "deduplicated": True,
            "signal_id": "sig-other", "contact_id": cid,
            "error": "duplicate_idempotency_key", "reason": "duplicate_idempotency_key",
        })
        # IDEM-02：同 signal_id 不同幂等键 -> 调度去重拒绝，不落新账本/队列记录。
        dup_sig = await host.submit_proactive_signal(
            "sig-same", **self._submit_kwargs(token, version, idempotency_key="BV2")
        )
        self.assertEqual(dup_sig, {
            "ok": False, "accepted": False, "signal_id": "sig-same", "contact_id": "",
            "error": "duplicate_or_rejected", "reason": "duplicate_or_rejected",
        })
        self.assertEqual(len(host.signals), 1)

        async def owner_status():
            return await host.get_proactive_contact_status(
                "u1", cid, extension_id=self.EXT, extension_token=token,
                authorization_version=version, role_id="role-a", window_id="win-1",
            )

        pending = await owner_status()
        self.assertEqual(pending, {
            "schema": "companion.proactive-contact-status.v1",
            "contact_id": cid, "status": "pending", "delivered": False,
            "reason": "queued_in_schedule", "delivery_state": "pending",
            "judge_decision": "", "delivered_at": None,
        })
        host.advance_time(1801)
        expired = await owner_status()
        self.assertEqual(
            (expired["status"], expired["reason"], expired["delivered"]),
            ("skipped", "signal_expired", False),
        )
        self.assertEqual(expired["delivery_state"], "skipped")
        # 账本 TTL 到期后同键不再保证防重（内存账本/调度缓冲已 prune）。
        again = await host.submit_proactive_signal(
            "sig-same", **self._submit_kwargs(token, version, idempotency_key="BV1")
        )
        self.assertTrue(again["accepted"])
        self.assertNotIn("deduplicated", again)
        self.assertEqual(again["contact_id"], cid)
        self.assertEqual(len(host.signals), 2)
        host.advance_time(5401)
        gone = await owner_status()
        self.assertEqual(
            (gone["status"], gone["reason"], gone["delivered"]),
            ("not_found", "contact_not_found", False),
        )
        self.assertNotIn("ok", gone)

    async def test_reload_generations_and_memory_ledger_boundary(self):
        host = FakeCompanionHost()
        star = host.install_plugin(self.EXT, object())
        token = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
        )
        version = host.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1",
            capabilities=("proactive.signal",),
        )
        first = await host.submit_proactive_signal(
            "sig-r", **self._submit_kwargs(token, version, idempotency_key="R1")
        )
        self.assertTrue(first["accepted"])
        cid = first["contact_id"]
        host.reload()
        self.assertEqual((host.generation, host.reload_count), (2, 1))
        old = await host.submit_proactive_signal(
            "sig-r", **self._submit_kwargs(token, version, idempotency_key="R1")
        )
        self.assertEqual(old["error"], "unregistered_extension")
        new_token = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
        )
        self.assertNotEqual(new_token, token)
        old_after = await host.submit_proactive_signal(
            "sig-r", **self._submit_kwargs(token, version, idempotency_key="R1")
        )
        self.assertEqual(old_after["error"], "extension_credential_mismatch")
        # REL-03：整宿主重载丢内存幂等/回执；持久窗口行仍有效，同键不保证防重。
        replay = await host.submit_proactive_signal(
            "sig-r", **self._submit_kwargs(new_token, version, idempotency_key="R1")
        )
        self.assertTrue(replay["accepted"])
        self.assertNotIn("deduplicated", replay)
        self.assertEqual(replay["contact_id"], cid)
        self.assertEqual(len(host.signals), 1)
        # full=False 仅清注册、保留账本。
        host.reload_host(full=False)
        self.assertEqual((host.generation, host.reload_count), (3, 2))
        token3 = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
        )
        self.assertNotEqual(token3, new_token)
        kept = await host.submit_proactive_signal(
            "sig-again", **self._submit_kwargs(token3, version, idempotency_key="R1")
        )
        self.assertEqual((kept["ok"], kept["deduplicated"], kept["contact_id"],
                          kept["error"], kept["reason"]),
                         (False, True, cid, "duplicate_idempotency_key",
                          "duplicate_idempotency_key"))
        self.assertEqual(len(host.signals), 1)

    async def test_stop_and_close_are_lifecycle_stopped(self):
        host, star, token = self._host_with_star()
        version = host.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1",
            capabilities=("proactive.signal",),
        )
        host.stop()
        self.assertEqual(host.capabilities()["lifecycle_state"], "stopped")
        self.assertEqual(host.negotiate_cep(client_versions=("cep.v2",))["error"],
                         "lifecycle_stopped")
        stopped = await host.submit_proactive_signal(
            "s-stopped", **self._submit_kwargs(token, version)
        )
        self.assertEqual((stopped["ok"], stopped["accepted"], stopped["error"], stopped["reason"]),
                         (False, False, "lifecycle_stopped", "lifecycle_stopped"))
        target = host.get_extension_target(extension_id=self.EXT, extension_token=token)
        self.assertEqual((target["ok"], target["error"]), (False, "lifecycle_stopped"))
        query = await host.get_proactive_contact_status(
            "u1", "ext-contact-0000000000000000", extension_id=self.EXT,
            extension_token=token, authorization_version=version,
            role_id="role-a", window_id="win-1",
        )
        self.assertEqual(
            (query["status"], query["reason"], query["error"], query["delivered"]),
            ("not_found", "lifecycle_stopped", "lifecycle_stopped", False),
        )
        self.assertNotIn("ok", query)
        with self.assertRaises(ValueError) as ctx:
            host.register_extension(
                self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
            )
        self.assertEqual(str(ctx.exception), "extension host is stopped")

        host2, token2, version2 = self._granted()
        host2.close()
        self.assertEqual(host2.capabilities()["lifecycle_state"], "stopped")
        self.assertEqual(host2.signals, [])
        closed = await host2.submit_proactive_signal(
            "s-closed", **self._submit_kwargs(token2, version2)
        )
        self.assertEqual(closed["error"], "lifecycle_stopped")

    # ── 回执查询：鉴权 / 跨用户 / 形状 ─────────────────────────────────────
    async def test_contact_status_owner_pending_delivered_and_scope(self):
        host = FakeCompanionHost()
        star = host.install_plugin(self.EXT, object())
        token = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
        )
        v_a = host.grant_window(self.EXT, user_id="u-a", role_id="role-a", window_id="win-a")
        v_b = host.grant_window(self.EXT, user_id="u-b", role_id="role-b", window_id="win-b")
        res_a = await host.submit_proactive_signal(
            "sig-a", **self._submit_kwargs(
                token, v_a, user_id="u-a", role_id="role-a", window_id="win-a",
                summary="A 的私密摘要", idempotency_key="A1",
            )
        )
        self.assertTrue(res_a["accepted"])
        cid_a = res_a["contact_id"]
        res_b = await host.submit_proactive_signal(
            "sig-b", **self._submit_kwargs(
                token, v_b, user_id="u-b", role_id="role-b", window_id="win-b",
                summary="B 的内容", idempotency_key="B1",
            )
        )
        self.assertTrue(res_b["accepted"])
        cid_b = res_b["contact_id"]

        async def query(user_id, cid, version, role_id, window_id, ext_token=token):
            return await host.get_proactive_contact_status(
                user_id, cid, extension_id=self.EXT, extension_token=ext_token,
                authorization_version=version, role_id=role_id, window_id=window_id,
            )

        pending = await query("u-a", cid_a, v_a, "role-a", "win-a")
        self.assertEqual(pending, {
            "schema": "companion.proactive-contact-status.v1",
            "contact_id": cid_a, "status": "pending", "delivered": False,
            "reason": "queued_in_schedule", "delivery_state": "pending",
            "judge_decision": "", "delivered_at": None,
        })
        self.assertNotIn("ok", pending)
        self.assertNotIn("A 的私密摘要", repr(pending))
        pending_b = await query("u-b", cid_b, v_b, "role-b", "win-b")
        self.assertEqual((pending_b["status"], pending_b["delivered"]),
                         ("pending", False))

        # QRY-02：授权用户 B 拿 A 的 contact_id -> 只在 B 的 origin 范围内查，not_found。
        cross = await query("u-b", cid_a, v_b, "role-b", "win-b")
        self.assertEqual(
            (cross["contact_id"], cross["status"], cross["delivered"], cross["reason"]),
            (cid_a, "not_found", False, "contact_not_found"),
        )
        self.assertNotIn("ok", cross)
        self.assertNotIn("error", cross)
        self.assertNotIn("A 的私密摘要", repr(cross))
        miss = await query("u-a", "ext-contact-deadbeefdeadbeef", v_a, "role-a", "win-a")
        self.assertEqual((miss["status"], miss["reason"], miss["delivered"]),
                         ("not_found", "contact_not_found", False))
        self.assertNotIn("error", miss)
        self.assertNotIn("ok", miss)
        for bad_cid in ("   ", "x" * 161, None, 123, "bad\x00id"):
            invalid = await query("u-a", bad_cid, v_a, "role-a", "win-a")
            self.assertEqual(
                (invalid["status"], invalid["reason"], invalid["contact_id"],
                 invalid["delivered"]),
                ("not_found", "invalid_contact_id", "", False), repr(bad_cid),
            )
            self.assertNotIn("error", invalid)

        # QRY-05：synthetic 送达夹具只布置读取形状，不代表真实送达。
        host.mark_delivered(cid_a, delivered_at="2026-12-30T00:00:00+00:00")
        done = await query("u-a", cid_a, v_a, "role-a", "win-a")
        self.assertEqual(done, {
            "schema": "companion.proactive-contact-status.v1",
            "contact_id": cid_a, "status": "delivered", "delivered": True,
            "reason": "delivered", "delivery_state": "delivered",
            "judge_decision": "send", "delivered_at": "2026-12-30T00:00:00+00:00",
        })
        self.assertNotIn("ok", done)
        still_b = await query("u-b", cid_b, v_b, "role-b", "win-b")
        self.assertEqual((still_b["status"], still_b["delivered"]), ("pending", False))

    async def test_contact_status_spoof_window_and_auth_failures(self):
        host = FakeCompanionHost()
        star = host.install_plugin(self.EXT, object())
        token = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
        )
        v_a = host.grant_window(self.EXT, user_id="u-a", role_id="role-a", window_id="win-a")
        res_a = await host.submit_proactive_signal(
            "sig-a", **self._submit_kwargs(
                token, v_a, user_id="u-a", role_id="role-a", window_id="win-a",
                summary="A 的秘密", idempotency_key="A1",
            )
        )
        cid_a = res_a["contact_id"]
        v_b = host.grant_window(self.EXT, user_id="u-b", role_id="role-b", window_id="win-b")
        res_b = await host.submit_proactive_signal(
            "sig-b", **self._submit_kwargs(
                token, v_b, user_id="u-b", role_id="role-b", window_id="win-b",
                summary="B 的内容", idempotency_key="B1",
            )
        )
        cid_b = res_b["contact_id"]
        # 先撤 A 窗（仅剩 B 窗授权），再测冒用受害者身份。
        empty_a = host.grant_window(
            self.EXT, user_id="u-a", role_id="role-a", window_id="win-a", capabilities=()
        )
        self.assertNotEqual(empty_a, v_a)

        async def query(user_id, cid, version, role_id, window_id, ext_token=token,
                        extension_id=self.EXT):
            return await host.get_proactive_contact_status(
                user_id, cid, extension_id=extension_id, extension_token=ext_token,
                authorization_version=version, role_id=role_id, window_id=window_id,
            )

        own_b = await query("u-b", cid_b, v_b, "role-b", "win-b")
        self.assertEqual((own_b["status"], own_b["delivered"]), ("pending", False))

        # QRY-03：带 B 版本冒用 A 身份 -> 不匹配任何行 -> authorization_changed（不是 denied 码）。
        spoof_ver = await query("u-a", cid_a, v_b, "role-a", "win-a")
        self.assertEqual(
            (spoof_ver["contact_id"], spoof_ver["status"], spoof_ver["reason"],
             spoof_ver["error"], spoof_ver["delivered"]),
            (cid_a, "not_found", "authorization_changed", "authorization_changed", False),
        )
        self.assertNotIn("ok", spoof_ver)
        self.assertNotIn("A 的秘密", repr(spoof_ver))
        # 不带版本冒用 A 身份 -> 只剩 B 有效行不匹配 -> account_not_authorized。
        # 7.6.7 的 unavailable 构造器把 denied 归一化为 unavailable（reason/error 保留真实码）。
        spoof_nover = await query("u-a", cid_a, "", "role-a", "win-a")
        self.assertEqual(
            (spoof_nover["contact_id"], spoof_nover["status"], spoof_nover["reason"],
             spoof_nover["error"], spoof_nover["delivered"]),
            (cid_a, "unavailable", "account_not_authorized", "account_not_authorized", False),
        )
        self.assertNotIn("ok", spoof_nover)
        self.assertNotIn("A 的秘密", repr(spoof_nover))
        wrong_window = await query("u-b", cid_b, v_b, "role-b", "win-other")
        self.assertEqual(
            (wrong_window["status"], wrong_window["reason"], wrong_window["error"],
             wrong_window["delivered"]),
            ("not_found", "authorization_changed", "authorization_changed", False),
        )

        # QRY-04：凭证/能力/授权错误都在读联系人之前拒绝，不泄露存在性。
        for bad_token in ("", "   ", None, 123):
            res = await query("u-b", cid_b, v_b, "role-b", "win-b", ext_token=bad_token)
            self.assertEqual(
                (res["status"], res["reason"], res["error"], res["delivered"]),
                ("unavailable", "extension_credential_required",
                 "extension_credential_required", False), repr(bad_token),
            )
            self.assertNotIn("ok", res)
        wrong_tok = await query("u-b", cid_b, v_b, "role-b", "win-b", ext_token="ext:wrong")
        self.assertEqual(
            (wrong_tok["status"], wrong_tok["error"], wrong_tok["delivered"]),
            ("unavailable", "extension_credential_mismatch", False),
        )
        ghost = await query("u-b", cid_b, v_b, "role-b", "win-b",
                            ext_token="", extension_id="ghost_ext")
        self.assertEqual(
            (ghost["status"], ghost["error"], ghost["delivered"]),
            ("unavailable", "unregistered_extension", False),
        )
        missing_ver = await query("u-b", cid_b, "", "role-b", "win-b")
        self.assertEqual(
            (missing_ver["status"], missing_ver["reason"], missing_ver["error"],
             missing_ver["delivered"]),
            ("not_found", "authorization_changed", "authorization_changed", False),
        )
        stale_ver = await query("u-b", cid_b, "v-old", "role-b", "win-b")
        self.assertEqual((stale_ver["status"], stale_ver["error"]),
                         ("not_found", "authorization_changed"))

        self.assertTrue(host.set_extension_enabled(self.EXT, False, extension_token=token))
        disabled = await query("u-b", cid_b, v_b, "role-b", "win-b")
        self.assertEqual(
            (disabled["status"], disabled["reason"], disabled["error"], disabled["delivered"]),
            ("unavailable", "unregistered_extension", "unregistered_extension", False),
        )
        self.assertTrue(host.set_extension_enabled(self.EXT, True, extension_token=token))

        # 未声明 proactive.signal -> capability_denied。
        no_cap, star2, token2 = self._host_with_star(caps=("role_identity.read",))
        v_cap = no_cap.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1",
            capabilities=("role_identity.read",),
        )
        denied = await no_cap.get_proactive_contact_status(
            "u1", "ext-contact-0000000000000000", extension_id=self.EXT,
            extension_token=token2, authorization_version=v_cap,
            role_id="role-a", window_id="win-1",
        )
        self.assertEqual(
            (denied["status"], denied["reason"], denied["error"], denied["delivered"]),
            ("unavailable", "capability_denied", "capability_denied", False),
        )
        # 已声明但没有任何窗口保存行 -> account_not_authorized，不是 not_found。
        no_grant, star3, token3 = self._host_with_star()
        never = await no_grant.get_proactive_contact_status(
            "u1", "ext-contact-0000000000000000", extension_id=self.EXT,
            extension_token=token3, role_id="role-a", window_id="win-1",
        )
        self.assertEqual(
            (never["status"], never["reason"], never["error"], never["delivered"]),
            ("unavailable", "account_not_authorized", "account_not_authorized", False),
        )

    # ── 确定性故障注入（ERR-01/02） ─────────────────────────────────────────
    async def test_fault_injection_before_and_after_state_change(self):
        host = FakeCompanionHost()
        star = host.install_plugin(self.EXT, object())
        with self.assertRaises(ValueError):
            host.fail_next("no.such.method")
        with self.assertRaises(ValueError):
            host.fail_next("capabilities", mode="explode")

        host.fail_next("capabilities", mode="raise_before")
        with self.assertRaises(RuntimeError):
            host.capabilities()
        self.assertEqual(host.capabilities()["product_id"], "private_companion.v2")
        host.fail_next("negotiate_cep", mode="timeout")
        with self.assertRaises(TimeoutError):
            host.negotiate_cep(client_versions=("cep.v2",))
        self.assertTrue(host.negotiate_cep(client_versions=("cep.v2",))["ok"])

        host.fail_next("register_extension", mode="raise_before")
        with self.assertRaises(RuntimeError):
            host.register_extension(
                self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
            )
        token = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
        )
        # 轮换已生效但响应丢失：旧 token 已失效，调用方拿不到新 token。
        host.fail_next("register_extension", mode="timeout_after")
        with self.assertRaises(TimeoutError):
            host.register_extension(
                self.EXT, capabilities=("proactive.signal",), plugin=star,
                plugin_id=self.EXT, extension_token=token,
            )
        self.assertEqual(
            host.get_extension_target(extension_id=self.EXT, extension_token=token)["error"],
            "extension_credential_mismatch",
        )
        host.reload()
        token = host.register_extension(
            self.EXT, capabilities=("proactive.signal",), plugin=star, plugin_id=self.EXT
        )
        version = host.grant_window(
            self.EXT, user_id="u1", role_id="role-a", window_id="win-1",
            capabilities=("proactive.signal",),
        )

        host.fail_next("submit_proactive_signal", mode="timeout")
        with self.assertRaises(TimeoutError):
            await host.submit_proactive_signal(
                "sig-1", **self._submit_kwargs(token, version, idempotency_key="F1")
            )
        self.assertEqual(host.signals, [])
        first = await host.submit_proactive_signal(
            "sig-1", **self._submit_kwargs(token, version, idempotency_key="F1")
        )
        self.assertTrue(first["accepted"])

        # 宿主已接收并入账后丢响应：调用方只见 TimeoutError；重试同键得到旧回执。
        host.fail_next("submit_proactive_signal", mode="timeout_after")
        with self.assertRaises(TimeoutError):
            await host.submit_proactive_signal(
                "sig-lost", **self._submit_kwargs(token, version, idempotency_key="F2")
            )
        self.assertEqual(len(host.signals), 2)
        retry = await host.submit_proactive_signal(
            "sig-lost", **self._submit_kwargs(token, version, idempotency_key="F2")
        )
        self.assertEqual(
            (retry["ok"], retry["deduplicated"], retry["error"], retry["reason"]),
            (False, True, "duplicate_idempotency_key", "duplicate_idempotency_key"),
        )
        hidden_cid = retry["contact_id"]
        self.assertTrue(hidden_cid.startswith("ext-contact-"))
        self.assertEqual(host.signals[-1]["contact_id"], hidden_cid)
        pending = await host.get_proactive_contact_status(
            "u1", hidden_cid, extension_id=self.EXT, extension_token=token,
            authorization_version=version, role_id="role-a", window_id="win-1",
        )
        self.assertEqual((pending["status"], pending["delivered"]), ("pending", False))

        host.fail_next("get_proactive_contact_status", mode="timeout")
        with self.assertRaises(TimeoutError):
            await host.get_proactive_contact_status(
                "u1", hidden_cid, extension_id=self.EXT, extension_token=token,
                authorization_version=version, role_id="role-a", window_id="win-1",
            )
        host.fail_next("get_proactive_contact_status", mode="raise_after")
        with self.assertRaises(RuntimeError):
            await host.get_proactive_contact_status(
                "u1", hidden_cid, extension_id=self.EXT, extension_token=token,
                authorization_version=version, role_id="role-a", window_id="win-1",
            )
        after = await host.get_proactive_contact_status(
            "u1", hidden_cid, extension_id=self.EXT, extension_token=token,
            authorization_version=version, role_id="role-a", window_id="win-1",
        )
        self.assertEqual((after["status"], after["delivered"]), ("pending", False))


if __name__ == "__main__":
    unittest.main()
