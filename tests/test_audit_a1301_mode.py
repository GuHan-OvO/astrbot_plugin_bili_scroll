"""A13-01 第②步：SECURITY_ENFORCEMENT_MODE 的 legacy/strict 行为。"""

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


def _write_spec():
    return ToolSpec(
        name="bili_action",
        tier=Tier.WRITE,
        description="",
        handler=lambda **_: None,
        read_only=False,
        needs_capability=True,
    )


def _caller(**kwargs):
    return Caller(actor_id="1", role=Role.STRANGER, scope=Scope.COMMENT, **kwargs)


class EnforcementModeTests(unittest.TestCase):
    def test_legacy_下写工具仍放行_等同现状(self):
        gate = _gate({})  # 开关全默认
        self.assertTrue(gate.authorize(_write_spec(), _caller()).allowed)

    def test_strict_下未开写开关则拒绝(self):
        gate = _gate({"SECURITY_ENFORCEMENT_MODE": "strict"})
        decision = gate.authorize(_write_spec(), _caller())
        self.assertFalse(decision.allowed)
        self.assertIn("SECURITY_ENABLE_WRITE_TOOLS", decision.reason)

    def test_legacy_下紧急停止仍然生效(self):
        gate = _gate({"SECURITY_EMERGENCY_STOP": True})
        self.assertFalse(gate.authorize(_write_spec(), _caller()).allowed)

    def test_未知模式按legacy处理(self):
        gate = _gate({"SECURITY_ENFORCEMENT_MODE": "随便写的"})
        self.assertTrue(gate.authorize(_write_spec(), _caller()).allowed)


if __name__ == "__main__":
    unittest.main()
