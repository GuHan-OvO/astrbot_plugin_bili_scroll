"""R-3-3：outbox 的 mark() 必须按 uid 匹配（与 flush 的合并口径一致）。"""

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


class MarkByUidTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bili-r33-")
        self.box = MemoryOutbox(os.path.join(self.dir, "outbox.json"))
        self.box.enqueue("persona_life", {"content": "a"}, key="k1")
        self.box.enqueue("persona_life", {"content": "b"}, key="k2")

    def _entries(self):
        return self.box._load()["entries"]

    def test_两条同key不同uid时只标中目标(self):
        entries = self._entries()
        self.assertEqual(len(entries), 2)
        # 手动把两条的 key 改成一样，模拟同一 key 的多次入队
        for item in entries:
            item["key"] = "same"
        self.box._save({"entries": entries})
        target_uid = entries[0]["uid"]
        self.box.mark(target_uid, "sent")
        after = self._entries()
        states = {item["uid"]: item.get("state") for item in after}
        self.assertEqual(states[target_uid], "sent")
        other = [u for u in states if u != target_uid][0]
        self.assertNotEqual(states[other], "sent")

    def test_老数据没有uid时按key匹配(self):
        entries = self._entries()
        entries[0].pop("uid", None)
        self.box._save({"entries": entries})
        self.box.mark("k1", "sent")
        after = self._entries()
        hit = [item for item in after if item.get("key") == "k1"][0]
        self.assertEqual(hit.get("state"), "sent")


if __name__ == "__main__":
    unittest.main()
