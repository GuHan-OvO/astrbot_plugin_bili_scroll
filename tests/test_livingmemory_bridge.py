"""LivingMemory 适配：写入 / 召回 / 降级。

只测 HTTP 契约（URL、Bearer、幂等键、状态码处理），不连真实插件。
"""

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import core.lm_bridge as lm_bridge  # noqa: E402
from core.lm_bridge import (  # noqa: E402
    LM_DEFAULT_API_BASE,
    livingmemory_ready,
    recall_watch_memory,
    remember_watch_entry,
)

ENTRY = {
    "bvid": "BV1AaBbCcDd",
    "title": "标题",
    "up_name": "UP",
    "score": 8.2,
    "comment": "有细节",
    "review": "挺好看",
}


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._payload = payload if payload is not None else {"status": "ok"}
        self.text_calls = []

    async def json(self, content_type=None):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Session:
    def __init__(self, sink, resp):
        self.sink = sink
        self.resp = resp

    def post(self, url, **kwargs):
        self.sink.append((url, kwargs))
        return self.resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def make_plugin(**config):
    return types.SimpleNamespace(config=dict(config))


def install(sink, resp):
    """把 plugin_http_session 换成不联网的假会话。"""
    return patch.object(lm_bridge, "plugin_http_session", lambda _config: _Session(sink, resp))


class ReadyTests(unittest.TestCase):
    def test_默认关闭(self):
        ready, reason = livingmemory_ready(make_plugin())
        self.assertFalse(ready)
        self.assertIn("BILI_LIVINGMEMORY_ENABLE", reason)

    def test_缺key(self):
        plugin = make_plugin(BILI_LIVINGMEMORY_ENABLE=True)
        ready, reason = livingmemory_ready(plugin)
        self.assertFalse(ready)
        self.assertIn("API Key", reason)

    def test_齐全(self):
        plugin = make_plugin(
            BILI_LIVINGMEMORY_ENABLE=True,
            BILI_LIVINGMEMORY_API_KEY="lm_test",
        )
        self.assertEqual(livingmemory_ready(plugin), (True, ""))


class RememberTests(unittest.IsolatedAsyncioTestCase):
    async def test_开关关时不发请求(self):
        sink = []
        with install(sink, _Resp()):
            ok = await remember_watch_entry(make_plugin(), ENTRY)
        self.assertFalse(ok)
        self.assertEqual(sink, [])

    async def test_正常写入的契约(self):
        sink = []
        plugin = make_plugin(
            BILI_LIVINGMEMORY_ENABLE=True,
            BILI_LIVINGMEMORY_API_KEY="lm_test",
        )
        with install(sink, _Resp(200, {"status": "ok"})):
            ok = await remember_watch_entry(plugin, ENTRY)
        self.assertTrue(ok)
        self.assertEqual(len(sink), 1)
        url, kwargs = sink[0]
        self.assertEqual(url, f"{LM_DEFAULT_API_BASE}/memories")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer lm_test")
        self.assertEqual(kwargs["json"]["idempotency_key"], "bilibot_watch_BV1AaBbCcDd")
        self.assertIn("content", kwargs["json"])

    async def test_自定义地址末尾斜杠被去掉(self):
        sink = []
        plugin = make_plugin(
            BILI_LIVINGMEMORY_ENABLE=True,
            BILI_LIVINGMEMORY_API_KEY="lm_test",
            BILI_LIVINGMEMORY_API_BASE="http://127.0.0.1:9999/page/external/",
        )
        with install(sink, _Resp()):
            await remember_watch_entry(plugin, ENTRY)
        self.assertEqual(sink[0][0], "http://127.0.0.1:9999/page/external/memories")

    async def test_非200按失败处理(self):
        plugin = make_plugin(
            BILI_LIVINGMEMORY_ENABLE=True,
            BILI_LIVINGMEMORY_API_KEY="lm_test",
        )
        with install([], _Resp(500, {"status": "error"})):
            self.assertFalse(await remember_watch_entry(plugin, ENTRY))

    async def test_响应不是ok按失败处理(self):
        plugin = make_plugin(
            BILI_LIVINGMEMORY_ENABLE=True,
            BILI_LIVINGMEMORY_API_KEY="lm_test",
        )
        with install([], _Resp(200, {"status": "error", "message": "越界"})):
            self.assertFalse(await remember_watch_entry(plugin, ENTRY))

    async def test_请求异常静默降级(self):
        plugin = make_plugin(
            BILI_LIVINGMEMORY_ENABLE=True,
            BILI_LIVINGMEMORY_API_KEY="lm_test",
        )

        class Boom(_Session):
            def post(self, url, **kwargs):
                raise RuntimeError("connection refused")

        with patch.object(lm_bridge, "plugin_http_session", lambda _c: Boom([], _Resp())):
            self.assertFalse(await remember_watch_entry(plugin, ENTRY))


class RecallTests(unittest.IsolatedAsyncioTestCase):
    async def test_关闭时返回空(self):
        self.assertEqual(await recall_watch_memory(make_plugin(), "关键词"), [])

    async def test_正常召回(self):
        sink = []
        plugin = make_plugin(
            BILI_LIVINGMEMORY_ENABLE=True,
            BILI_LIVINGMEMORY_API_KEY="lm_test",
        )
        with install(sink, _Resp(200, {"status": "ok", "data": [{"content": "x"}]})):
            items = await recall_watch_memory(plugin, "关键词", k=3)
        self.assertEqual(len(items), 1)
        self.assertEqual(sink[0][1]["json"], {"query": "关键词", "k": 3})


if __name__ == "__main__":
    unittest.main()
