"""R-3-2：uid 落盘失败时，下一次 _load 仍要发出同一个 uid。"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.memory_outbox import MemoryOutbox  # noqa: E402


class UidStabilityTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bili-r32-")
        self.path = os.path.join(self.dir, "outbox.json")
        # 老数据：没有 uid
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"entries": [{"key": "k", "kind": "persona_life",
                                    "payload": {"content": "x"}, "state": "pending"}]}, f)
        self.box = MemoryOutbox(self.path)

    def test_写盘失败时两次load拿到同一个uid(self):
        self.box._save = lambda data: False
        first = self.box._load()["entries"][0]["uid"]
        second = self.box._load()["entries"][0]["uid"]
        self.assertEqual(first, second)

    def test_写盘成功时uid照样稳定(self):
        first = self.box._load()["entries"][0]["uid"]
        second = self.box._load()["entries"][0]["uid"]
        self.assertEqual(first, second)

    def test_save返回布尔(self):
        data = {"entries": []}
        self.assertTrue(self.box._save(data))


if __name__ == "__main__":
    unittest.main()
