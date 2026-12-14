"""P2 批次：A4-05 事件/动作/审计表按天 + 行数上限裁剪。"""

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401

from core.layered_runtime import LayeredRuntime  # noqa: E402


class HistoryTrimTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(prefix="bili-a4-05-"), "bot.sqlite3")
        self.rt = LayeredRuntime({}, self.path)
        asyncio.run(self.rt.open())
        self.old = time.time() - 400 * 86400

    def tearDown(self):
        asyncio.run(self.rt.close())

    def _count(self, table):
        return asyncio.run(self.rt.db.fetch_value(f"SELECT COUNT(*) FROM {table}", (), 0))

    def test_超期记录被删_新记录保留(self):
        for created in (self.old, time.time()):
            asyncio.run(self.rt.db.execute(
                "INSERT INTO events (account_id,source_type,source_event_id,actor_id,session_id,"
                "state,content,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                ("a", "comment", f"e{created}", "bili:1", "bili_comment", "received", "", created, created),
            ))
        asyncio.run(self.rt.db.execute(
            "INSERT INTO audit_log (kind, at) VALUES (?,?)", ("tool_call", self.old)
        ))
        asyncio.run(self.rt.db.execute(
            "INSERT INTO actions (key,kind,state,created_at) VALUES (?,?,?,?)",
            ("old-action", "comment", "succeeded", self.old),
        ))
        result = asyncio.run(self.rt.purge_expired())
        self.assertGreaterEqual(result["history"], 3)
        self.assertEqual(self._count("events"), 1)
        self.assertEqual(self._count("audit_log"), 0)
        self.assertEqual(self._count("actions"), 0)

    def test_行数上限生效(self):
        original = self.rt._HISTORY_MAX_ROWS["audit_log"]
        self.rt._HISTORY_MAX_ROWS["audit_log"] = 3
        try:
            for i in range(10):
                asyncio.run(self.rt.db.execute(
                    "INSERT INTO audit_log (kind, at) VALUES (?,?)", (f"k{i}", time.time())
                ))
            asyncio.run(self.rt.purge_expired())
            self.assertEqual(self._count("audit_log"), 3)
        finally:
            self.rt._HISTORY_MAX_ROWS["audit_log"] = original

    def test_没有数据时不报错(self):
        result = asyncio.run(self.rt.purge_expired())
        self.assertEqual(result["history"], 0)


if __name__ == "__main__":
    unittest.main()
