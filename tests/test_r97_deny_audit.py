"""R9-7：安全层拒绝写工具时要留一条审计（此前全仓没有调用 gate.audit）。"""

import asyncio
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.security.toolgate import Decision, Tier, ToolSpec  # noqa: E402
from core.tools import _authorize_write_tool  # noqa: E402


class _Gate:
    def __init__(self):
        self.audits = []

    def get(self, name):
        return ToolSpec(name=name, tier=Tier.WRITE, description="", handler=lambda **_: None,
                        read_only=False, needs_capability=True)

    def authorize(self, spec, caller):
        return Decision(False, "denied-for-test")

    async def audit(self, kind, caller, tool="", decision="", detail=""):
        self.audits.append((kind, tool, decision, detail))


class _Event:
    def is_admin(self):
        return True

    def get_message_type(self):
        return "FriendMessage"

    def get_sender_id(self):
        return "1"


class DenyAuditTests(unittest.TestCase):
    def test_拒绝时写审计(self):
        gate = _Gate()
        plugin = types.SimpleNamespace(layered_runtime=types.SimpleNamespace(tool_gate=gate))
        ctx = types.SimpleNamespace(context=types.SimpleNamespace(event=_Event()))

        async def run():
            _authorize_write_tool(plugin, ctx, "bili_action")
            await asyncio.sleep(0)
            return gate.audits

        audits = asyncio.run(run())
        self.assertTrue(audits, "拒绝后没有写审计")
        kind, tool, decision, detail = audits[0]
        self.assertEqual(kind, "tool_denied")
        self.assertEqual(tool, "bili_action")
        self.assertEqual(decision, "denied")
        self.assertIn("denied-for-test", detail)


if __name__ == "__main__":
    unittest.main()
