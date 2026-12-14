"""A8-02 观察版：写请求来源判定（只记录，不阻断）。"""

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_webui_interest import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import core.webui_bridge as bridge  # noqa: E402


def _fake_request(method="POST", origin="", referer="", host="astrbot.local", site=""):
    return types.SimpleNamespace(
        method=method,
        path="/api/plug/bilibot/config",
        headers={"Origin": origin, "Referer": referer, "Host": host, "Sec-Fetch-Site": site},
    )


class OriginReportTests(unittest.TestCase):
    def test_跨源写请求被判为不同源(self):
        bridge.request = _fake_request(origin="http://evil.example")
        report = bridge._webui_origin_report()
        self.assertFalse(report["same_origin"])

    def test_同源写请求放行(self):
        bridge.request = _fake_request(origin="http://astrbot.local")
        report = bridge._webui_origin_report()
        self.assertTrue(report["same_origin"])

    def test_没有来源头按同源处理(self):
        bridge.request = _fake_request()
        report = bridge._webui_origin_report()
        self.assertTrue(report["same_origin"])

    def test_只读请求不记录(self):
        bridge.request = _fake_request(method="GET", origin="http://evil.example")
        self.assertIsNone(bridge._webui_origin_report())

    def test_没有请求上下文时返回None(self):
        bridge.request = None
        self.assertIsNone(bridge._webui_origin_report())


class OriginStrictnessTests(unittest.TestCase):
    def test_相似前缀的域名不算同源(self):
        bridge.request = _fake_request(origin="http://evil-astrbot.local")
        self.assertFalse(bridge._webui_origin_report()["same_origin"])

    def test_子域名不算同源(self):
        bridge.request = _fake_request(origin="http://a.astrbot.local")
        self.assertFalse(bridge._webui_origin_report()["same_origin"])

    def test_referer查询串里带host不算同源(self):
        bridge.request = _fake_request(referer="http://evil.example/?ref=astrbot.local")
        self.assertFalse(bridge._webui_origin_report()["same_origin"])

    def test_Host带端口与Origin同host算同源(self):
        bridge.request = _fake_request(origin="http://astrbot.local:6185", host="astrbot.local:6185")
        self.assertTrue(bridge._webui_origin_report()["same_origin"])

    def test_大小写不同算同源(self):
        bridge.request = _fake_request(origin="http://ASTRBOT.local", host="astrbot.local")
        self.assertTrue(bridge._webui_origin_report()["same_origin"])


class OriginOpacityTests(unittest.TestCase):
    def test_Origin为null时判非同源(self):
        bridge.request = _fake_request(origin="null", referer="http://astrbot.local/page")
        self.assertFalse(bridge._webui_origin_report()["same_origin"])

    def test_端口不同判非同源(self):
        bridge.request = _fake_request(origin="http://astrbot.local:7000", host="astrbot.local:6185")
        self.assertFalse(bridge._webui_origin_report()["same_origin"])

    def test_端口相同判同源(self):
        bridge.request = _fake_request(origin="http://astrbot.local:6185", host="astrbot.local:6185")
        self.assertTrue(bridge._webui_origin_report()["same_origin"])


if __name__ == "__main__":
    unittest.main()
