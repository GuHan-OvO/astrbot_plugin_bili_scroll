"""R9-6：锁定 strict 下群通道不能写工具（设计如此：写操作只允许受信私有通道）。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.security.identity import Caller, Role  # noqa: E402
from core.security.scopes import Scope  # noqa: E402
from core.security.toolgate import Tier, ToolGate, ToolSpec  # noqa: E402


def _gate(config):
    return ToolGate(lambda key, default=None: config.get(key, default))


SPEC = ToolSpec(
    name="bili_action",
    tier=Tier.WRITE,
    description="",
    handler=lambda **_: None,
    read_only=False,
    needs_capability=True,
)


class GroupAdminStrictTests(unittest.TestCase):
    def test_strict下群管理员也不能写(self):
        gate = _gate({
            "SECURITY_ENFORCEMENT_MODE": "strict",
            "SECURITY_ENABLE_WRITE_TOOLS": True,
        })
        caller = Caller(actor_id="1001", role=Role.ADMIN, scope=Scope.QQ_GROUP)
        decision = gate.authorize(SPEC, caller)
        self.assertFalse(decision.allowed)
        self.assertIn("qq_group", decision.reason)

    def test_strict下私聊管理员可以写(self):
        gate = _gate({
            "SECURITY_ENFORCEMENT_MODE": "strict",
            "SECURITY_ENABLE_WRITE_TOOLS": True,
        })
        caller = Caller(actor_id="1001", role=Role.ADMIN, scope=Scope.QQ_PRIVATE)
        self.assertTrue(gate.authorize(SPEC, caller).allowed)


if __name__ == "__main__":
    unittest.main()
