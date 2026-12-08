"""解析门禁：名单规范化与判定顺序。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import parse_gate  # noqa: E402


class FakeEvent:
    def __init__(self, sender="", role=""):
        self._sender = sender
        self._role = role

    def get_sender_id(self):
        return self._sender

    def get_sender_role(self):
        return self._role


class FakePlugin:
    def __init__(self, **config):
        self.config = config


class NormalizeEntryTests(unittest.TestCase):
    def test_纯数字按qq号(self):
        self.assertEqual(parse_gate.normalize_entry("123456789"), "qq:123456789")

    def test_显式前缀保留(self):
        self.assertEqual(parse_gate.normalize_entry("qq:123"), "qq:123")
        self.assertEqual(parse_gate.normalize_entry("bili:374757"), "bili:374757")

    def test_前缀大小写与空白(self):
        self.assertEqual(parse_gate.normalize_entry("  QQ:123  "), "qq:123")

    def test_未知前缀判非法(self):
        self.assertEqual(parse_gate.normalize_entry("tg:123"), "")
        self.assertEqual(parse_gate.normalize_entry("weibo:1"), "")

    def test_空与非数字判非法(self):
        self.assertEqual(parse_gate.normalize_entry(""), "")
        self.assertEqual(parse_gate.normalize_entry(None), "")
        self.assertEqual(parse_gate.normalize_entry("abc"), "")

    def test_剔除非法字符(self):
        self.assertEqual(parse_gate.normalize_entry("qq:12 3-4_5"), "qq:123-4_5")

    def test_名单整体规范化(self):
        got = parse_gate.normalize_list(["123", "qq:456", "bili:789", "", "bad:x"])
        self.assertEqual(got, {"qq:123", "qq:456", "bili:789"})


class DecideTests(unittest.TestCase):
    def test_没有身份时放行(self):
        self.assertEqual(parse_gate.decide(["qq:1"], [], set()), (True, "no_identity"))

    def test_两张名单都空时放行(self):
        self.assertEqual(parse_gate.decide([], [], {"qq:1"}), (True, "ok"))

    def test_黑名单命中拒(self):
        self.assertEqual(parse_gate.decide(["qq:1"], [], {"qq:1"}), (False, "blocked"))

    def test_白名单非空未命中拒(self):
        self.assertEqual(
            parse_gate.decide([], ["qq:2"], {"qq:1"}), (False, "not_in_allowlist")
        )

    def test_白名单命中放行(self):
        self.assertEqual(parse_gate.decide([], ["qq:1"], {"qq:1"}), (True, "ok"))

    def test_黑名单压过白名单(self):
        """显式拒绝优先：同时命中两张名单时应当拒。"""
        self.assertEqual(
            parse_gate.decide(["qq:1"], ["qq:1"], {"qq:1"}), (False, "blocked")
        )

    def test_名单项与身份形式不一致时不误伤(self):
        """名单写 bili:1，QQ 身份 qq:1 不该被判命中。"""
        self.assertEqual(parse_gate.decide(["bili:1"], [], {"qq:1"}), (True, "ok"))


class CollectIdentitiesTests(unittest.TestCase):
    def test_从事件取qq号(self):
        self.assertEqual(
            parse_gate.collect_identities(FakeEvent(sender="123")), {"qq:123"}
        )

    def test_取不到时不产出(self):
        self.assertEqual(parse_gate.collect_identities(FakeEvent()), set())

    def test_额外身份并入(self):
        got = parse_gate.collect_identities(FakeEvent(sender="123"), extra=["bili:9"])
        self.assertEqual(got, {"qq:123", "bili:9"})


class AllowsEventTests(unittest.TestCase):
    def test_开关关闭时不限制(self):
        plugin = FakePlugin(PARSE_GATE_ENABLE=False, PARSE_GATE_BLOCKED=["qq:1"])
        self.assertTrue(parse_gate.allows_event(plugin, FakeEvent(sender="1")))

    def test_管理员豁免(self):
        plugin = FakePlugin(PARSE_GATE_ENABLE=True, PARSE_GATE_BLOCKED=["qq:1"])
        event = FakeEvent(sender="1", role="admin")
        self.assertTrue(parse_gate.allows_event(plugin, event))

    def test_黑名单命中被拦(self):
        plugin = FakePlugin(PARSE_GATE_ENABLE=True, PARSE_GATE_BLOCKED=["123"])
        self.assertFalse(parse_gate.allows_event(plugin, FakeEvent(sender="123")))

    def test_白名单外被拦(self):
        plugin = FakePlugin(
            PARSE_GATE_ENABLE=True,
            PARSE_GATE_BLOCKED=[],
            PARSE_GATE_ALLOWED=["456"],
        )
        self.assertFalse(parse_gate.allows_event(plugin, FakeEvent(sender="123")))
        self.assertTrue(parse_gate.allows_event(plugin, FakeEvent(sender="456")))

    def test_名单是逗号字符串也能读(self):
        plugin = FakePlugin(
            PARSE_GATE_ENABLE=True,
            PARSE_GATE_BLOCKED="123，456",
            PARSE_GATE_ALLOWED="",
        )
        self.assertFalse(parse_gate.allows_event(plugin, FakeEvent(sender="456")))


if __name__ == "__main__":
    unittest.main()
