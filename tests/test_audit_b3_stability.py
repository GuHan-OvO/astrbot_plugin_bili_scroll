"""审计 B3 批次回归：A1-03（文本请求无 412/熔断）、A5-01（视觉客户端无超时）。

A3-01（记忆写入移出事件循环）与 A5-02（重试话术）没有独立单测：
前者需要完整运行时，用探针验证（见变更集记录）；后者是文档口径修正。
"""

import asyncio
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401

from core.utils import UtilsMixin, _BlockedResponse  # noqa: E402
from core.llm import LLMMixin  # noqa: E402
from core.vision import VisionMixin  # noqa: E402


class _Gate:
    def __init__(self, remain=0):
        self.remain = remain
        self.trips = []
        self.successes = []

    def blocked_for(self, group):
        return self.remain

    def trip(self, group):
        self.trips.append(group)
        return 60

    def record_success(self, group):
        self.successes.append(group)


class _Resp:
    def __init__(self, status=200, text="ok"):
        self.status = status
        self._text = text

    async def text(self):
        return self._text


class _GetCM:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, resp):
        self._resp = resp
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        return _GetCM(self._resp)


class _SessionCM:
    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc):
        return False


class HttpGetTextTests(unittest.TestCase):
    def _plugin(self, gate):
        plugin = UtilsMixin()
        plugin.config = {"USER_AGENT": "test-agent"}
        plugin._wbi_keys_cache = ("cached",)
        plugin._read_risk_gate = lambda: gate
        return plugin

    def test_412_不重试且清WBI缓存(self):
        plugin = self._plugin(_Gate())
        session = _Session(_Resp(status=412, text="<html>risk</html>"))
        with patch("core.utils.plugin_http_session", lambda cfg: _SessionCM(session)):
            text, resp = asyncio.run(plugin._http_get_text("https://api.bilibili.com/x/test"))
        self.assertEqual(text, "")
        self.assertEqual(resp.status, 412)
        self.assertEqual(session.calls, 1, "412 不应进入重试")
        self.assertIsNone(plugin._wbi_keys_cache, "412 后必须清 WBI 缓存")

    def test_412_推动分组熔断(self):
        gate = _Gate()
        plugin = self._plugin(gate)
        session = _Session(_Resp(status=412))
        with patch("core.utils.plugin_http_session", lambda cfg: _SessionCM(session)):
            asyncio.run(plugin._http_get_text("https://api.bilibili.com/x/test"))
        self.assertEqual(len(gate.trips), 1, "412 应让该组进入冷却")

    def test_冷却期不发请求(self):
        gate = _Gate(remain=30)
        plugin = self._plugin(gate)
        session = _Session(_Resp())
        with patch("core.utils.plugin_http_session", lambda cfg: _SessionCM(session)):
            text, resp = asyncio.run(plugin._http_get_text("https://api.bilibili.com/x/test"))
        self.assertEqual(text, "")
        self.assertIsInstance(resp, _BlockedResponse)
        self.assertEqual(session.calls, 0, "冷却期不得真的发请求")

    def test_正常响应原样返回并清零风控档位(self):
        gate = _Gate()
        plugin = self._plugin(gate)
        session = _Session(_Resp(status=200, text="hello"))
        with patch("core.utils.plugin_http_session", lambda cfg: _SessionCM(session)):
            text, resp = asyncio.run(plugin._http_get_text("https://api.bilibili.com/x/test"))
        self.assertEqual(text, "hello")
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(gate.successes), 1, "200 应把该组风控档位清零")

    def test_5xx不把风控档位清零(self):
        gate = _Gate()
        plugin = self._plugin(gate)
        session = _Session(_Resp(status=500, text="<html>500</html>"))
        with patch("core.utils.plugin_http_session", lambda cfg: _SessionCM(session)):
            text, _ = asyncio.run(plugin._http_get_text("https://api.bilibili.com/x/test"))
        self.assertEqual(text, "<html>500</html>")
        self.assertEqual(gate.successes, [], "服务器故障不能当成风控恢复")


class CircuitDisabledTests(unittest.TestCase):
    def _plugin(self, threshold):
        plugin = LLMMixin()
        plugin.config = {
            "LLM_CIRCUIT_FAILURE_THRESHOLD": threshold,
            "LLM_CIRCUIT_COOLDOWN_SECONDS": 120,
        }
        return plugin

    def test_threshold_为0时熔断关闭(self):
        plugin = self._plugin(0)
        # 即使熔断此前已打开，0 也必须直接放行
        plugin._llm_circuit_open_until = time.monotonic() + 600
        self.assertEqual(asyncio.run(plugin._enter_llm_circuit()), "disabled")

    def test_冷却期只放行一次探测(self):
        plugin = self._plugin(3)
        plugin._llm_circuit_open_until = time.monotonic() - 1
        self.assertEqual(asyncio.run(plugin._enter_llm_circuit()), "probe")
        self.assertIsNone(asyncio.run(plugin._enter_llm_circuit()))


class VisionClientTests(unittest.TestCase):
    def _plugin(self):
        plugin = VisionMixin()
        plugin._video_vision_client = None
        plugin._image_vision_client = None
        # 归一化函数在 LLMMixin 里，这里只测客户端参数，给个直通实现
        plugin._normalize_openai_base_url = lambda raw: str(raw or "").strip()
        plugin.config = {
            "VIDEO_VISION_API_KEY": "sk-test",
            "VIDEO_VISION_API_BASE": "https://api.siliconflow.cn/v1",
            "IMAGE_VISION_API_KEY": "sk-test",
            "IMAGE_VISION_API_BASE": "https://api.siliconflow.cn/v1",
        }
        return plugin

    def test_视频视觉客户端有超时且不重试(self):
        plugin = self._plugin()
        client = plugin._get_video_vision_client()
        self.assertIsNotNone(client)
        self.assertEqual(client.max_retries, 0, "SDK 默认会重试 2 次，必须显式关掉")
        self.assertEqual(float(client.timeout), 120.0)
        asyncio.run(client.close())

    def test_图片视觉客户端有超时且不重试(self):
        plugin = self._plugin()
        client = plugin._get_image_vision_client()
        self.assertIsNotNone(client)
        self.assertEqual(client.max_retries, 0)
        self.assertEqual(float(client.timeout), 120.0)
        asyncio.run(client.close())

    def test_空的Base配置回落到代码默认(self):
        # A9-01：schema 默认 "" 会把代码里的备用地址遮死，SDK 收到空 base 直接报
        # httpx.UnsupportedProtocol，视觉分析整条链路失效。
        plugin = self._plugin()
        plugin.config["VIDEO_VISION_API_BASE"] = ""
        client = plugin._get_video_vision_client()
        self.assertIn("siliconflow.cn", str(client.base_url))
        asyncio.run(client.close())

    def test_没有key时返回None(self):
        plugin = self._plugin()
        plugin.config = {}
        self.assertIsNone(plugin._get_video_vision_client())


if __name__ == "__main__":
    unittest.main()
