"""B13：插件级 HTTP 连接池复用、代理切换退役与带在途请求的退出回归。"""
import asyncio
import ast
from pathlib import Path
import types
import unittest
from unittest.mock import patch

import aiohttp

from core import network as network_module
from core.network import (
    PluginHttpPoolClosedError,
    close_plugin_clients,
    close_plugin_http_pools,
    plugin_http_session,
    reset_plugin_http_pools,
)
from core.runtime import ActionRequest, EventRuntime

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "main.py"
PROXY_A = "http://127.0.0.1:18081"
PROXY_B = "http://127.0.0.1:18082"


async def _wait_until(predicate, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("等待条件超时")
        await asyncio.sleep(0.005)


class _FakeSession:
    """只记录构造/关闭/请求的假 aiohttp.ClientSession。"""

    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        self.close_calls = 0
        self.requests = []
        type(self).instances.append(self)

    async def get(self, url, **kwargs):
        self.requests.append(("GET", url, kwargs))
        return {"ok": True}

    async def post(self, url, **kwargs):
        self.requests.append(("POST", url, kwargs))
        return {"ok": True}

    async def close(self):
        self.close_calls += 1
        self.closed = True


class PoolReuseAndSwitchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _FakeSession.instances = []
        reset_plugin_http_pools()
        self.patcher = patch.object(network_module.aiohttp, "ClientSession", _FakeSession)
        self.patcher.start()

    async def asyncTearDown(self):
        try:
            await close_plugin_http_pools(timeout=0)
        finally:
            self.patcher.stop()
            reset_plugin_http_pools()
            _FakeSession.instances = []

    async def test_多次请求复用同一会话(self):
        config = {"PROXY_URL": PROXY_A}
        async with plugin_http_session(config) as first:
            await first.get("http://bilibot.invalid/one")
        self.assertEqual(len(_FakeSession.instances), 1)
        raw = _FakeSession.instances[0]
        self.assertFalse(raw.closed)
        self.assertIsInstance(raw.kwargs["cookie_jar"], aiohttp.DummyCookieJar)

        # 等价的 config 副本（同一代理）仍走同一会话。
        async with plugin_http_session(dict(config)) as second:
            await second.get("http://bilibot.invalid/two")
        self.assertEqual(len(_FakeSession.instances), 1)
        self.assertFalse(raw.closed)
        self.assertEqual(
            [(method, url) for method, url, _ in raw.requests],
            [("GET", "http://bilibot.invalid/one"), ("GET", "http://bilibot.invalid/two")],
        )
        self.assertTrue(all(kwargs.get("proxy") == PROXY_A for _, _, kwargs in raw.requests))

    async def test_并发借用互不关闭_最后一个释放前会话保持打开(self):
        config = {"PROXY_URL": PROXY_A}
        first_cm = plugin_http_session(config)
        first = await first_cm.__aenter__()
        second_cm = plugin_http_session(config)
        second = await second_cm.__aenter__()
        try:
            await first.get("http://bilibot.invalid/first")
            await second.get("http://bilibot.invalid/second")
            self.assertEqual(len(_FakeSession.instances), 1)
            raw = _FakeSession.instances[0]
            self.assertEqual(len(raw.requests), 2)

            await first_cm.__aexit__(None, None, None)
            self.assertFalse(raw.closed, "另一个借用者还在用，不能跟着关会话")

            await second_cm.__aexit__(None, None, None)
            self.assertFalse(raw.closed, "池仍是当前池，归还后应保持热复用")
            self.assertEqual(raw.close_calls, 0)
        finally:
            for cm in (first_cm, second_cm):
                try:
                    await cm.__aexit__(None, None, None)
                except Exception:
                    pass

        drained = await close_plugin_clients(types.SimpleNamespace(config=config))
        self.assertTrue(drained)
        self.assertTrue(raw.closed)
        self.assertEqual(raw.close_calls, 1)

    async def test_配置变化旧池退役_等旧借用者退出再关且新请求用新池(self):
        config_a = {"PROXY_URL": PROXY_A}
        config_b = {"PROXY_URL": PROXY_B}
        cm_a = plugin_http_session(config_a)
        session_a = await cm_a.__aenter__()
        try:
            await session_a.get("http://bilibot.invalid/a1")
            raw_a = _FakeSession.instances[0]

            async with plugin_http_session(config_b) as session_b:
                await session_b.get("http://bilibot.invalid/b1")
                self.assertEqual(len(_FakeSession.instances), 2)
                raw_b = _FakeSession.instances[1]
                self.assertFalse(raw_a.closed, "旧借用者尚未退出，旧会话不能提前关")
                self.assertFalse(raw_b.closed)
                # 退役中的旧会话仍可服务已借出的请求。
                await session_a.get("http://bilibot.invalid/a2")
                self.assertEqual(len(raw_a.requests), 2)

            self.assertFalse(raw_b.closed, "当前池空闲也不应被关闭")
            self.assertFalse(raw_a.closed)
            await cm_a.__aexit__(None, None, None)
            self.assertTrue(raw_a.closed, "旧借用者全部退出后旧池才关闭")
            self.assertEqual(raw_a.close_calls, 1)
        finally:
            try:
                await cm_a.__aexit__(None, None, None)
            except Exception:
                pass

        async with plugin_http_session(config_b) as again_b:
            await again_b.get("http://bilibot.invalid/b2")
        self.assertEqual(len(_FakeSession.instances), 2, "代理未变时应复用 B 池的会话")
        self.assertFalse(raw_b.closed)
        self.assertEqual(
            [url for _, url, _ in raw_b.requests],
            ["http://bilibot.invalid/b1", "http://bilibot.invalid/b2"],
        )

        # 切回 A：空闲的 B 池立即退役关闭，A 使用全新会话。
        async with plugin_http_session(config_a) as fresh_a:
            await fresh_a.get("http://bilibot.invalid/a3")
            self.assertEqual(len(_FakeSession.instances), 3)
            raw_a2 = _FakeSession.instances[2]
            self.assertIsNot(raw_a2, raw_a)
            self.assertTrue(raw_b.closed)
            self.assertEqual(raw_b.close_calls, 1)
            self.assertFalse(raw_a2.closed)
        self.assertFalse(raw_a2.closed)

    async def test_关闭等待在途借用者退出_期间及之后拒绝新借用(self):
        config = {"PROXY_URL": PROXY_A}
        cm = plugin_http_session(config)
        session = await cm.__aenter__()
        try:
            await session.get("http://bilibot.invalid/inflight")
            raw = _FakeSession.instances[0]
            close_task = asyncio.create_task(
                close_plugin_clients(types.SimpleNamespace(config=config))
            )
            pool = network_module._current_pool()
            await _wait_until(lambda: pool.closed)
            with self.assertRaises(PluginHttpPoolClosedError):
                async with plugin_http_session(config):
                    self.fail("关闭中的池不应接受新借用")
            self.assertFalse(close_task.done())
            self.assertFalse(raw.closed, "在途借用未退出前不能关闭会话")
            await cm.__aexit__(None, None, None)
            drained = await asyncio.wait_for(close_task, 2)
            self.assertTrue(drained)
            self.assertTrue(raw.closed)
            self.assertEqual(raw.close_calls, 1)
        finally:
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                pass

        self.assertEqual(len(_FakeSession.instances), 1)
        with self.assertRaises(PluginHttpPoolClosedError):
            async with plugin_http_session(config):
                self.fail("关闭完成后仍应拒绝新借用")
        self.assertEqual(len(_FakeSession.instances), 1)

    async def test_关闭超时强制关闭会话_借用稍后释放不重复关闭(self):
        config = {"PROXY_URL": PROXY_A}
        cm = plugin_http_session(config)
        await cm.__aenter__()
        try:
            raw = _FakeSession.instances[0]
            drained = await close_plugin_clients(
                types.SimpleNamespace(config=config), timeout=0.02
            )
            self.assertFalse(drained, "超时强关应报告未优雅关闭")
            self.assertTrue(raw.closed)
            self.assertEqual(raw.close_calls, 1)
        finally:
            await cm.__aexit__(None, None, None)
        self.assertEqual(raw.close_calls, 1)

    async def test_关闭等待被取消后可重试_超时强关剩余借用(self):
        config = {"PROXY_URL": PROXY_A}
        cm = plugin_http_session(config)
        await cm.__aenter__()
        try:
            raw = _FakeSession.instances[0]
            pool = network_module._current_pool()
            first = asyncio.create_task(close_plugin_http_pools(timeout=5))
            await _wait_until(lambda: pool.closed)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertFalse(raw.closed, "等待被取消不等于借用者已退出")

            drained = await close_plugin_http_pools(timeout=0.02)
            self.assertFalse(drained)
            self.assertTrue(raw.closed)
            self.assertEqual(raw.close_calls, 1)
        finally:
            await cm.__aexit__(None, None, None)
        self.assertEqual(raw.close_calls, 1)

    async def test_关闭后拒绝新请求_重置后可重新建立会话池(self):
        config = {"PROXY_URL": PROXY_A}
        async with plugin_http_session(config) as session:
            await session.get("http://bilibot.invalid/first")
        raw_first = _FakeSession.instances[0]
        drained = await close_plugin_clients(types.SimpleNamespace(config=config))
        self.assertTrue(drained)
        self.assertTrue(raw_first.closed)
        with self.assertRaises(PluginHttpPoolClosedError):
            async with plugin_http_session(config):
                self.fail("关闭后不应新建会话")
        self.assertEqual(len(_FakeSession.instances), 1)

        # 插件重新 initialize 时丢弃上一代已关闭的池；新实例可重新借用。
        reset_plugin_http_pools()
        async with plugin_http_session(config) as again:
            await again.get("http://bilibot.invalid/after-reload")
        self.assertEqual(len(_FakeSession.instances), 2)
        raw_second = _FakeSession.instances[1]
        self.assertIsNot(raw_second, raw_first)
        self.assertFalse(raw_second.closed)

    async def test_从未借用过也可关闭并拒绝新请求(self):
        drained = await close_plugin_http_pools()
        self.assertTrue(drained)
        with self.assertRaises(PluginHttpPoolClosedError):
            async with plugin_http_session({}):
                self.fail("关闭后不应新建会话")
        self.assertEqual(_FakeSession.instances, [])


class _DelayedHttpServer:
    """本地延迟 HTTP 服务：收到请求后等测试放行才回响应。"""

    def __init__(self):
        self.received = asyncio.Event()
        self.release = asyncio.Event()
        self.server = None
        self.url = ""
        self._tasks = set()

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/slow"

    async def _handle(self, reader, writer):
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            self.received.set()
            try:
                await asyncio.wait_for(self.release.wait(), 5)
            except asyncio.TimeoutError:
                return
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b'Content-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}'
            )
            await writer.drain()
        except Exception:
            pass
        finally:
            self._tasks.discard(task)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def stop(self):
        self.release.set()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        pending = [task for task in self._tasks if not task.done()]
        if pending:
            await asyncio.wait(pending, timeout=2)


class RealPoolShutdownTests(unittest.IsolatedAsyncioTestCase):
    """真实 aiohttp 会话 + 本地回环服务，验证在途请求的等待/取消/超时语义。"""

    async def asyncSetUp(self):
        reset_plugin_http_pools()
        self.server = _DelayedHttpServer()
        await self.server.start()
        self.created = []
        self._real_session = aiohttp.ClientSession
        self.patcher = patch.object(
            network_module.aiohttp, "ClientSession", self._make_session
        )
        self.patcher.start()

    def _make_session(self, **kwargs):
        session = self._real_session(**kwargs)
        self.created.append(session)
        return session

    async def asyncTearDown(self):
        try:
            await close_plugin_http_pools(timeout=0)
        finally:
            reset_plugin_http_pools()
            self.patcher.stop()
            await self.server.stop()

    async def test_退出等待在途请求完成再关会话(self):
        outcome = {}

        async def request():
            async with plugin_http_session({}) as session:
                async with session.get(
                    self.server.url, timeout=aiohttp.ClientTimeout(total=5)
                ) as response:
                    outcome["status"] = response.status
                    outcome["json"] = await response.json(content_type=None)

        request_task = asyncio.create_task(request())
        try:
            await asyncio.wait_for(self.server.received.wait(), 3)
            raw = self.created[0]
            close_task = asyncio.create_task(
                close_plugin_clients(types.SimpleNamespace(config={}))
            )
            pool = network_module._current_pool()
            await _wait_until(lambda: pool.closed)
            self.assertFalse(close_task.done())
            self.assertFalse(raw.closed, "在途请求未完成，池不能先关会话")
            with self.assertRaises(PluginHttpPoolClosedError):
                async with plugin_http_session({}):
                    self.fail("关闭中不应接受新借用")

            self.server.release.set()
            await asyncio.wait_for(request_task, 3)
            drained = await asyncio.wait_for(close_task, 3)
            self.assertTrue(drained)
            self.assertEqual(outcome, {"status": 200, "json": {"ok": True}})
            self.assertTrue(raw.closed)
        finally:
            if not request_task.done():
                request_task.cancel()
                await asyncio.gather(request_task, return_exceptions=True)

    async def test_退出超时强制关闭在途请求并报告未优雅关闭(self):
        errors = []

        async def request():
            try:
                async with plugin_http_session({}) as session:
                    async with session.get(
                        self.server.url, timeout=aiohttp.ClientTimeout(total=10)
                    ) as response:
                        return await response.read()
            except BaseException as exc:  # noqa: BLE001 - 记录真实退出异常类型
                errors.append(exc)
                raise

        request_task = asyncio.create_task(request())
        try:
            await asyncio.wait_for(self.server.received.wait(), 3)
            raw = self.created[0]
            drained = await close_plugin_clients(
                types.SimpleNamespace(config={}), timeout=0.05
            )
            self.assertFalse(drained)
            self.assertTrue(raw.closed)
            with self.assertRaises(aiohttp.ClientError):
                await asyncio.wait_for(request_task, 3)
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], aiohttp.ClientConnectionError)
            with self.assertRaises(PluginHttpPoolClosedError):
                async with plugin_http_session({}):
                    self.fail("强制关闭后仍应拒绝新借用")
        finally:
            if not request_task.done():
                request_task.cancel()
                await asyncio.gather(request_task, return_exceptions=True)

    async def test_在途请求被取消后释放借用_关闭无需强制(self):
        async def request():
            async with plugin_http_session({}) as session:
                async with session.get(
                    self.server.url, timeout=aiohttp.ClientTimeout(total=10)
                ) as response:
                    return await response.read()

        request_task = asyncio.create_task(request())
        try:
            await asyncio.wait_for(self.server.received.wait(), 3)
            raw = self.created[0]
            request_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request_task
            self.assertFalse(raw.closed)
        finally:
            if not request_task.done():
                request_task.cancel()
                await asyncio.gather(request_task, return_exceptions=True)

        drained = await close_plugin_clients(
            types.SimpleNamespace(config={}), timeout=1
        )
        self.assertTrue(drained, "被取消的在途请求必须已释放借用，关闭不应超时强关")
        self.assertTrue(raw.closed)

    async def test_先关动作队列再关池_在途动作的借用已释放(self):
        runtime = EventRuntime(action_timeout=30)
        request = ActionRequest(key="b13:pool:action:1", kind="comment")

        async def handler():
            async with plugin_http_session({}) as session:
                async with session.get(
                    self.server.url, timeout=aiohttp.ClientTimeout(total=30)
                ) as response:
                    return await response.json(content_type=None)

        outcome_task = asyncio.create_task(runtime.execute(request, handler))
        try:
            await asyncio.wait_for(self.server.received.wait(), 3)
            raw = self.created[0]
            self.assertFalse(raw.closed)

            # 修正后的退出顺序：先关动作队列（取消并等待在途动作退出），再关客户端/会话池。
            await asyncio.wait_for(runtime.close(), 3)
            outcome = await asyncio.wait_for(outcome_task, 3)
            self.assertFalse(outcome.success)
            self.assertEqual(outcome.state, "unknown")
            self.assertIn("worker_cancelled", outcome.reason)

            drained = await asyncio.wait_for(
                close_plugin_clients(types.SimpleNamespace(config={}), timeout=1), 3
            )
            self.assertTrue(drained, "动作退出后借用应已归还，关池无需强制等待")
            self.assertTrue(raw.closed)
        finally:
            if not outcome_task.done():
                outcome_task.cancel()
                await asyncio.gather(outcome_task, return_exceptions=True)
            await runtime.close()


class PoolCookieIsolationTests(unittest.IsolatedAsyncioTestCase):
    """共享会话复用连接，但不能把响应 Cookie 带给后续请求（匿名/登录隔离）。"""

    async def test_响应Cookie不跨请求继承_显式Cookie照常发送(self):
        seen = []

        async def handle(reader, writer):
            try:
                headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
                seen.append(headers.decode("latin1"))
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Set-Cookie: SESSDATA=login-secret; Path=/\r\n"
                    b"Content-Length: 11\r\nConnection: close\r\n\r\n{\"ok\":true}"
                )
                await writer.drain()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/cookie"
        try:
            reset_plugin_http_pools()
            async with plugin_http_session({}) as session:
                for _ in range(2):
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=3)) as response:
                        self.assertTrue((await response.json(content_type=None))["ok"])
                async with session.get(
                    url,
                    headers={"Cookie": "SESSDATA=explicit"},
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as response:
                    await response.read()
        finally:
            await close_plugin_http_pools(timeout=1)
            reset_plugin_http_pools()
            server.close()
            await server.wait_closed()

        self.assertEqual(len(seen), 3)
        self.assertNotIn("Cookie:", seen[0])
        self.assertNotIn("SESSDATA=login-secret", seen[1])
        self.assertNotIn("Cookie:", seen[1])
        self.assertIn("Cookie: SESSDATA=explicit", seen[2])
        self.assertNotIn("login-secret", seen[2])


class MainLifecycleWiringTests(unittest.TestCase):
    @staticmethod
    def _method_source(name):
        text = MAIN.read_text(encoding="utf-8-sig")
        tree = ast.parse(text)
        cls = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "BiliBiliBot"
        )
        node = next(
            child
            for child in cls.body
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            and child.name == name
        )
        return ast.get_source_segment(text, node)

    def test_terminate先关动作队列再关插件客户端_最后关四层服务(self):
        source = self._method_source("terminate")
        self.assertIn("await self.event_runtime.close()", source)
        self.assertIn("await close_plugin_clients(self)", source)
        self.assertIn("await self.layered_runtime.close()", source)
        queue_at = source.index("await self.event_runtime.close()")
        clients_at = source.index("await close_plugin_clients(self)")
        layered_at = source.index("await self.layered_runtime.close()")
        self.assertLess(queue_at, clients_at, "必须先关动作队列再关客户端/会话池")
        self.assertLess(clients_at, layered_at)

    def test_initialize重新开放上一代已关闭的会话池(self):
        source = self._method_source("initialize")
        self.assertIn("reset_plugin_http_pools()", source)
        self.assertLess(
            source.index("reset_plugin_http_pools()"),
            source.index("self._cep_client.start()"),
        )


if __name__ == "__main__":
    unittest.main()
