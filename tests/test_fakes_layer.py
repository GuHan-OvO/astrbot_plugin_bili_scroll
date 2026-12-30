"""阶段 0 替身层自测：只证明替身本身按约定工作，不绑定任何尚未修复的旧行为。

- FakeHttp：六种 outcome 的 attempts / dispatched 语义与真实 ``_http_post`` 的接入
- FaultyDatabase：写失败、条件 UPDATE 归零、事务回滚
- FakeCompanionHost：CEP 协商、注册、窗口授权、撤销、重载后的凭证失效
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
    async def test_capabilities_and_negotiate(self):
        host = FakeCompanionHost()
        caps = host.capabilities()
        self.assertEqual(caps["cep"], "cep.v2")
        self.assertEqual(caps["api_version"], "companion.product.v1")
        self.assertTrue(host.negotiate_cep(client_versions=("cep.v2",))["ok"])
        self.assertEqual(host.negotiate_cep(client_versions=("cep.v2",))["version"], "cep.v2")
        self.assertFalse(host.negotiate_cep(client_versions=("cep.v9",))["ok"])
        self.assertFalse(host.negotiate_cep(
            client_versions=("cep.v2",), required_primitives=("no.such.primitive",)
        )["ok"])

    async def test_register_rejects_self_claimed_grants(self):
        host = FakeCompanionHost()
        with self.assertRaises(PermissionError):
            host.register_extension("bili", capabilities=("proactive.signal",),
                                    authorized_accounts=("u1",))
        with self.assertRaises(PermissionError):
            host.register_extension("bili", capabilities=("not.a.capability",))
        token = host.register_extension(
            "bili", capabilities=("proactive.signal", "afterglow.record"),
            plugin=object(), plugin_id="bili",
        )
        self.assertTrue(token.startswith("ext:bili:"))
        with self.assertRaises(PermissionError):
            host.register_extension("bili", capabilities=("proactive.signal",))

    async def test_grant_window_rejects_capabilities_outside_window_list(self):
        host = FakeCompanionHost()
        host.register_extension("bili", capabilities=("proactive.signal", "afterglow.record"))
        self.assertNotIn("afterglow.record", WINDOW_CAPABILITIES)
        with self.assertRaises(PermissionError):
            host.grant_window("bili", user_id="u1", capabilities=("afterglow.record",))
        # 只授予请求过的 ∩ 窗口清单；afterglow.record 自动被排除在外。
        host.grant_window("bili", user_id="u1")
        self.assertEqual(set(host.window_grant("bili").capabilities), {"proactive.signal"})

    async def _registered_granted(self):
        host = FakeCompanionHost()
        token = host.register_extension("bili", capabilities=("proactive.signal",))
        version = host.grant_window("bili", user_id="u1", role_id="role-a",
                                    window_id="win-1", capabilities=("proactive.signal",))
        return host, token, version

    async def test_signal_requires_grant_and_authorization_version(self):
        host = FakeCompanionHost()
        token = host.register_extension("bili", capabilities=("proactive.signal",))

        async def submit(**overrides):
            kwargs = dict(extension_id="bili", extension_token=token, user_id="u1",
                          source_plugin="astrbot_plugin_bili_scroll", purpose="life",
                          summary="刚看完一个很喜欢的视频，想跟你说说", urgency="ambient",
                          idempotency_key="BV1TEST")
            kwargs.update(overrides)
            return await host.submit_proactive_signal("sig-1", **kwargs)

        first = await submit()
        self.assertFalse(first["ok"])
        self.assertEqual(first["error"], "account_not_authorized")

        version = host.grant_window("bili", user_id="u1", role_id="role-a",
                                    window_id="win-1", capabilities=("proactive.signal",))
        missing_version = await submit()
        self.assertFalse(missing_version["ok"])
        self.assertEqual(missing_version["error"], "authorization_changed")

        accepted = await submit(authorization_version=version, role_id="role-a", window_id="win-1")
        self.assertTrue(accepted["ok"])
        self.assertTrue(accepted["accepted"])
        self.assertTrue(accepted["contact_id"].startswith("contact-"))
        self.assertEqual(len(host.signals), 1)
        self.assertEqual(host.signals[0]["user_explicit"], False)

        # 同幂等键重放：不产生第二条信号，返回原 contact。
        duplicate = await submit(authorization_version=version, role_id="role-a", window_id="win-1")
        self.assertFalse(duplicate["ok"])
        self.assertTrue(duplicate["deduplicated"])
        self.assertEqual(duplicate["contact_id"], accepted["contact_id"])
        self.assertEqual(len(host.signals), 1)

    async def test_signal_rejects_user_explicit_and_bad_input(self):
        host, token, version = await self._registered_granted()

        async def submit(**overrides):
            kwargs = dict(extension_id="bili", extension_token=token,
                          authorization_version=version, user_id="u1",
                          source_plugin="astrbot_plugin_bili_scroll", purpose="life",
                          summary="有些话想说")
            kwargs.update(overrides)
            return await host.submit_proactive_signal("sig-x", **kwargs)

        self.assertEqual((await submit(user_explicit=True))["error"], "forbidden_privilege_claim")
        self.assertEqual((await submit(urgency="user_explicit"))["error"], "forbidden_privilege_claim")
        self.assertEqual((await submit(facts={"user_explicit": True}))["error"], "forbidden_privilege_claim")
        self.assertEqual((await submit(urgency="urgent"))["error"], "invalid_urgency")
        self.assertEqual((await submit(summary="   "))["error"], "empty_summary")
        self.assertEqual((await submit(summary="x" * 501))["error"], "summary_too_long")
        self.assertEqual((await submit(authorization_version="old"))["error"], "authorization_changed")
        self.assertEqual((await submit(user_id="someone-else"))["error"], "account_not_authorized")
        self.assertEqual(len(host.signals), 0)

    async def test_credential_errors_reload_and_reauth(self):
        host, token, version = await self._registered_granted()
        payload = dict(extension_id="bili", user_id="u1", role_id="role-a", window_id="win-1",
                       authorization_version=version, source_plugin="astrbot_plugin_bili_scroll",
                       purpose="life", summary="看完了")

        missing = await host.submit_proactive_signal("s1", extension_token="", **payload)
        self.assertEqual(missing["error"], "extension_credential_required")
        wrong = await host.submit_proactive_signal("s1", extension_token="ext:bili:wrong", **payload)
        self.assertEqual(wrong["error"], "extension_credential_mismatch")

        host.reload()
        stale = await host.submit_proactive_signal("s1", extension_token=token, **payload)
        self.assertEqual(stale["error"], "unregistered_extension")
        # 授权仍在；重新注册拿新 token，凭原 authorization_version 可继续。
        new_token = host.register_extension("bili", capabilities=("proactive.signal",))
        self.assertNotEqual(new_token, token)
        ok = await host.submit_proactive_signal("s1", extension_token=new_token, **payload)
        self.assertTrue(ok["accepted"])

    async def test_capability_denied_when_not_declared_or_granted(self):
        host = FakeCompanionHost()
        token = host.register_extension("bili", capabilities=("role_identity.read",))
        res = await host.submit_proactive_signal(
            "s1", extension_id="bili", extension_token=token, user_id="u1",
            source_plugin="astrbot_plugin_bili_scroll", summary="hi",
        )
        self.assertEqual(res["error"], "capability_denied")

        host2 = FakeCompanionHost()
        token2 = host2.register_extension("bili", capabilities=("proactive.signal",))
        version = host2.grant_window("bili", user_id="u1", capabilities=())
        res2 = await host2.submit_proactive_signal(
            "s1", extension_id="bili", extension_token=token2, authorization_version=version,
            user_id="u1", source_plugin="astrbot_plugin_bili_scroll", summary="hi",
        )
        self.assertEqual(res2["error"], "capability_denied")

    async def test_revoke_and_contact_status(self):
        host, token, version = await self._registered_granted()
        res = await host.submit_proactive_signal(
            "s1", extension_id="bili", extension_token=token, authorization_version=version,
            user_id="u1", role_id="role-a", window_id="win-1",
            source_plugin="astrbot_plugin_bili_scroll", purpose="life", summary="看完了",
        )
        cid = res["contact_id"]
        pending = await host.get_proactive_contact_status(
            "u1", cid, extension_id="bili", extension_token=token,
        )
        self.assertEqual(pending["status"], "pending")
        self.assertFalse(pending["delivered"])
        # 跨用户探针不泄露存在性。
        other = await host.get_proactive_contact_status(
            "u2", cid, extension_id="bili", extension_token=token,
        )
        self.assertEqual(other["status"], "not_found")
        host.mark_delivered(cid)
        done = await host.get_proactive_contact_status(
            "u1", cid, extension_id="bili", extension_token=token,
        )
        self.assertEqual(done["status"], "delivered")
        self.assertTrue(done["delivered"])

        self.assertTrue(host.revoke_windows("bili"))
        denied = await host.submit_proactive_signal(
            "s2", extension_id="bili", extension_token=token, authorization_version=version,
            user_id="u1", role_id="role-a", window_id="win-1",
            source_plugin="astrbot_plugin_bili_scroll", purpose="life", summary="又看完了",
        )
        self.assertEqual(denied["error"], "account_not_authorized")

    async def test_unregister_paths(self):
        host = FakeCompanionHost()
        token = host.register_extension("bili", capabilities=("proactive.signal",))
        with self.assertRaises(PermissionError):
            host.unregister_extension("bili")  # 按 ID 注销需凭据
        self.assertTrue(host.unregister_extension(token))
        stale = await host.submit_proactive_signal(
            "s1", extension_id="bili", extension_token=token, user_id="u1",
            source_plugin="astrbot_plugin_bili_scroll", summary="hi",
        )
        self.assertEqual(stale["error"], "unregistered_extension")


if __name__ == "__main__":
    unittest.main()
