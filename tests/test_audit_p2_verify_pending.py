"""P2 批次 2：A2-01 复核待办落盘 + 重启留痕。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401

import core.verify as verify  # noqa: E402


class _Store:
    def __init__(self):
        self.data = {}

    def _load_json(self, path, default=None):
        return self.data.get(str(path), default)

    def _save_json(self, path, value):
        self.data[str(path)] = value

    def _append_json_list(self, path, entry, cap=None):
        items = list(self.data.get(str(path), []))
        items.append(entry)
        if cap:
            items = items[-cap:]
        self.data[str(path)] = items
        return items


class VerifyPendingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bili-a2-01-")
        self.log = os.path.join(self.dir, "verify_log.json")
        self.plugin = _Store()
        self._patch = patch("core.verify.VERIFY_LOG_FILE", self.log)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def _pending(self):
        return self.plugin.data.get(os.path.join(self.dir, "verify_pending.json"), {})

    def test_排程后落盘_完成即清除(self):
        verify._remember_pending(self.plugin, 100, 200, "comment", 1, 0)
        self.assertIn("200", self._pending())
        verify._forget_pending(self.plugin, 200)
        self.assertNotIn("200", self._pending())

    def test_重启后留痕(self):
        verify._remember_pending(self.plugin, 100, 200, "comment", 1, 0)
        verify._remember_pending(self.plugin, 101, 201, "comment", 1, 0)
        count = verify.recover_interrupted_verifications(self.plugin)
        self.assertEqual(count, 2)
        self.assertEqual(self._pending(), {}, "恢复后应清空待办")
        log = self.plugin.data[self.log]
        self.assertEqual(len(log), 2)
        self.assertTrue(all(item["error"] == "interrupted_by_restart" for item in log))
        self.assertTrue(all(item["phase"] == "restart" for item in log))

    def test_没有待办时不写日志(self):
        self.assertEqual(verify.recover_interrupted_verifications(self.plugin), 0)
        self.assertNotIn(self.log, self.plugin.data)


if __name__ == "__main__":
    unittest.main()
