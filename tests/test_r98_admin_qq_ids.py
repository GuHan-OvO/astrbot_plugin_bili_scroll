"""R9-8：Caller 的管理员身份也认插件 ADMIN_QQ_IDS，而不只是宿主 is_admin。"""

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.security.identity import Role  # noqa: E402
from core.tools import _caller_from_event  # noqa: E402


class _Event:
    def __init__(self, admin=False, uid="1001"):
        self._admin = admin
        self._uid = uid

    def is_admin(self):
        return self._admin

    def get_message_type(self):
        return "FriendMessage"

    def get_sender_id(self):
        return self._uid


class AdminQqIdsTests(unittest.TestCase):
    def test_在插件管理员名单内也算管理员(self):
        plugin = types.SimpleNamespace(config={"ADMIN_QQ_IDS": ["1001"]})
        caller = _caller_from_event(_Event(admin=False, uid="1001"), plugin)
        self.assertIs(caller.role, Role.ADMIN)

    def test_不在名单里仍是陌生人(self):
        plugin = types.SimpleNamespace(config={"ADMIN_QQ_IDS": ["9999"]})
        caller = _caller_from_event(_Event(admin=False, uid="1001"), plugin)
        self.assertIs(caller.role, Role.STRANGER)

    def test_不传plugin时行为不变(self):
        caller = _caller_from_event(_Event(admin=True))
        self.assertIs(caller.role, Role.ADMIN)

    def test_名单是逗号字符串也认(self):
        plugin = types.SimpleNamespace(config={"ADMIN_QQ_IDS": "1001,1002"})
        caller = _caller_from_event(_Event(admin=False, uid="1002"), plugin)
        self.assertIs(caller.role, Role.ADMIN)


if __name__ == "__main__":
    unittest.main()
