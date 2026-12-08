"""群聊/私聊独立解析模式：覆盖、inherit、off。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.share import ShareMixin  # noqa: E402


class FakeEvent:
    def __init__(self, kind="", session=""):
        self._kind = kind
        self._session = session

    def get_message_type(self):
        return self._kind

    def get_session_id(self):
        return self._session


class FakePlugin(ShareMixin):
    def __init__(self, **config):
        self.config = config


class SessionKindTests(unittest.TestCase):
    def test_从消息类型判断群聊(self):
        self.assertEqual(FakePlugin()._share_session_kind(FakeEvent("GroupMessage")), "group")

    def test_从消息类型判断私聊(self):
        for kind in ("PrivateMessage", "FriendMessage"):
            self.assertEqual(FakePlugin()._share_session_kind(FakeEvent(kind)), "private")

    def test_消息类型缺失时看会话ID(self):
        probe = FakePlugin()
        self.assertEqual(probe._share_session_kind(FakeEvent("", "x:GroupMessage:123")), "group")
        self.assertEqual(probe._share_session_kind(FakeEvent("", "x:PrivateMessage:9")), "private")

    def test_判不出来返回空(self):
        self.assertEqual(FakePlugin()._share_session_kind(FakeEvent("", "unknown")), "")

    def test_没有事件时不崩(self):
        self.assertEqual(FakePlugin()._share_session_kind(None), "")


class ResolveModeTests(unittest.TestCase):
    def resolve(self, config, event):
        return FakePlugin(**config)._share_parse_mode(event)

    def test_默认跟随全局(self):
        probe = FakePlugin(BILI_SHARE_PARSE_MODE="watch")
        self.assertEqual(probe._share_parse_mode(FakeEvent("GroupMessage")), "watch")

    def test_群聊覆盖生效(self):
        probe = FakePlugin(
            BILI_SHARE_PARSE_MODE="reply",
            BILI_SHARE_PARSE_MODE_GROUP="off",
        )
        self.assertEqual(probe._share_parse_mode(FakeEvent("GroupMessage")), "off")
        self.assertEqual(probe._share_parse_mode(FakeEvent("PrivateMessage")), "reply")

    def test_私聊覆盖不影响群聊(self):
        probe = FakePlugin(
            BILI_SHARE_PARSE_MODE="reply",
            BILI_SHARE_PARSE_MODE_PRIVATE="silent",
        )
        self.assertEqual(probe._share_parse_mode(FakeEvent("PrivateMessage")), "silent")
        self.assertEqual(probe._share_parse_mode(FakeEvent("GroupMessage")), "reply")

    def test_inherit等于跟随全局(self):
        probe = FakePlugin(
            BILI_SHARE_PARSE_MODE="watch",
            BILI_SHARE_PARSE_MODE_GROUP="inherit",
        )
        self.assertEqual(probe._share_parse_mode(FakeEvent("GroupMessage")), "watch")

    def test_判不出会话类型时用全局(self):
        probe = FakePlugin(
            BILI_SHARE_PARSE_MODE="silent",
            BILI_SHARE_PARSE_MODE_GROUP="off",
        )
        self.assertEqual(probe._share_parse_mode(FakeEvent("")), "silent")

    def test_全局非法值退回reply(self):
        probe = FakePlugin(BILI_SHARE_PARSE_MODE="nonsense")
        self.assertEqual(probe._share_parse_mode(FakeEvent("GroupMessage")), "reply")

    def test_覆盖键非法值退回全局(self):
        probe = FakePlugin(
            BILI_SHARE_PARSE_MODE="watch",
            BILI_SHARE_PARSE_MODE_GROUP="bogus",
        )
        self.assertEqual(probe._share_parse_mode(FakeEvent("GroupMessage")), "watch")

    def test_没有事件时用全局(self):
        probe = FakePlugin(BILI_SHARE_PARSE_MODE="watch")
        self.assertEqual(probe._share_parse_mode(None), "watch")

    def test_off只在会话键上合法(self):
        """全局写 off 不该成立（全局关闭应走总开关），退回 reply。"""
        probe = FakePlugin(BILI_SHARE_PARSE_MODE="off")
        self.assertEqual(probe._share_parse_mode(FakeEvent("GroupMessage")), "reply")

    def test_both在全局与覆盖都合法(self):
        self.assertEqual(
            FakePlugin(BILI_SHARE_PARSE_MODE="both")._share_parse_mode(FakeEvent("GroupMessage")),
            "both",
        )
        probe = FakePlugin(
            BILI_SHARE_PARSE_MODE="reply",
            BILI_SHARE_PARSE_MODE_PRIVATE="both",
        )
        self.assertEqual(probe._share_parse_mode(FakeEvent("PrivateMessage")), "both")
        self.assertEqual(probe._share_parse_mode(FakeEvent("GroupMessage")), "reply")


if __name__ == "__main__":
    unittest.main()
