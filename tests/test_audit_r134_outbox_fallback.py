"""R13-4 / R13-5：mark() 的 key 回退只在无 uid 时生效；同形老条目不共用 uid。"""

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


class UidFallbackTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bili-r134-")
        self.path = os.path.join(self.dir, "outbox.json")

    def _write(self, entries):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"entries": entries}, f)

    def test_无uid老条目仍可按key命中(self):
        self._write([{"key": "k1", "kind": "persona_life", "payload": {"content": "x"}, "state": "pending"}])
        box = MemoryOutbox(self.path)
        box.mark("k1", "sent")
        self.assertEqual(box._load()["entries"][0].get("state"), "sent")

    def test_同形两条老条目拿到不同uid(self):
        same = {"key": "k", "kind": "persona_life", "payload": {"content": "x"}, "state": "pending"}
        self._write([dict(same), dict(same)])
        box = MemoryOutbox(self.path)
        uids = [item["uid"] for item in box._load()["entries"]]
        self.assertEqual(len(uids), 2)
        self.assertNotEqual(uids[0], uids[1])

    def test_同形两条写盘失败时uid仍稳定且互不相同(self):
        same = {"key": "k", "kind": "persona_life", "payload": {"content": "x"}, "state": "pending"}
        self._write([dict(same), dict(same)])
        box = MemoryOutbox(self.path)
        box._save = lambda data: False
        a = [item["uid"] for item in box._load()["entries"]]
        b = [item["uid"] for item in box._load()["entries"]]
        self.assertEqual(a, b)
        self.assertNotEqual(a[0], a[1])


if __name__ == "__main__":
    unittest.main()
