"""A13-01 第③步：写工具执行入口按 Caller 问一次 ToolGate（legacy 下不变）。"""

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401

from core.security.identity import Role  # noqa: E402
from core.security.scopes import Scope  # noqa: E402
from core.security.toolgate import Decision, Tier, ToolGate, ToolSpec  # noqa: E402
from core.tools import _authorize_write_tool, _caller_from_event  # noqa: E402


class _Event:
    def __init__(self, admin=False, kind="GroupMessage", uid="1001"):
        self._admin = admin
        self._kind = kind
        self._uid = uid

    def is_admin(self):
        return self._admin

    def get_message_type(self):
        return self._kind

    def get_sender_id(self):
        return self._uid


def _context(event):
    return types.SimpleNamespace(context=types.SimpleNamespace(event=event))


def _plugin(mode="legacy", enable_write=False):
    gate = ToolGate(lambda key, default=None: {
        "SECURITY_ENFORCEMENT_MODE": mode,
        "SECURITY_ENABLE_WRITE_TOOLS": enable_write,
    }.get(key, default))
    gate.register(ToolSpec(
        name="bili_action",
        tier=Tier.WRITE,
        description="",
        handler=lambda **_: None,
        read_only=False,
        needs_capability=True,
    ))
    return types.SimpleNamespace(layered_runtime=types.SimpleNamespace(tool_gate=gate))


class CallerFromEventTests(unittest.TestCase):
    def test_管理员群消息(self):
        caller = _caller_from_event(_Event(admin=True, kind="GroupMessage"))
        self.assertIs(caller.role, Role.ADMIN)
        self.assertIs(caller.scope, Scope.QQ_GROUP)
        self.assertEqual(caller.actor_id, "1001")

    def test_普通用户私聊(self):
        caller = _caller_from_event(_Event(admin=False, kind="FriendMessage"))
        self.assertIs(caller.role, Role.STRANGER)
        self.assertIs(caller.scope, Scope.QQ_PRIVATE)

    def test_读不到消息类型时归到最严通道(self):
        caller = _caller_from_event(_Event(admin=True, kind=None))
        self.assertIs(caller.scope, Scope.COMMENT)
        caller2 = _caller_from_event(_Event(admin=True, kind="OtherMessage"))
        self.assertIs(caller2.scope, Scope.COMMENT)

    def test_没有事件返回None(self):
        self.assertIsNone(_caller_from_event(None))


class AuthorizeWriteToolTests(unittest.TestCase):
    def test_legacy放行(self):
        decision = _authorize_write_tool(_plugin(), _context(_Event(admin=True)), "bili_action")
        self.assertIsNotNone(decision)
        self.assertTrue(decision.allowed)

    def test_strict且未开写开关则拒绝(self):
        decision = _authorize_write_tool(
            _plugin("strict"), _context(_Event(admin=True)), "bili_action"
        )
        self.assertFalse(decision.allowed)
        self.assertIn("SECURITY_ENABLE_WRITE_TOOLS", decision.reason)

    def test_strict且开了写开关但群通道非管理员则拒绝(self):
        decision = _authorize_write_tool(
            _plugin("strict", enable_write=True), _context(_Event(admin=False)), "bili_action"
        )
        self.assertFalse(decision.allowed)

    def test_没有gate或没有工具名时返回None(self):
        self.assertIsNone(_authorize_write_tool(types.SimpleNamespace(), _context(_Event()), "x"))
        self.assertIsNone(_authorize_write_tool(_plugin(), _context(_Event()), ""))

    def test_未知工具名返回None(self):
        self.assertIsNone(_authorize_write_tool(_plugin(), _context(_Event()), "not_a_tool"))


if __name__ == "__main__":
    unittest.main()
