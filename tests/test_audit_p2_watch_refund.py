"""P2 批次 2：A6-03 观看未完成时退回当天额度。"""

import asyncio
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

import test_write_tools  # noqa: E402,F401

from core.layered_runtime import LayeredRuntime  # noqa: E402


class RefundBudgetTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(prefix="bili-a6-03-"), "bot.sqlite3")
        self.rt = LayeredRuntime({}, self.path)
        asyncio.run(self.rt.open())

    def tearDown(self):
        asyncio.run(self.rt.close())

    def _seed(self, key="proactive_watch:BV1", budget=None, state="succeeded"):
        bucket = "behavior:proactive_watch:day"
        window = "2026-12-14"
        items = budget if budget is not None else [{"bucket": bucket, "window_key": window, "amount": 1}]
        asyncio.run(self.rt.db.execute(
            "INSERT OR REPLACE INTO counters (bucket,window_key,count,updated_at) VALUES (?,?,?,?)",
            (bucket, window, 1.0, 0.0),
        ))
        asyncio.run(self.rt.db.execute(
            "INSERT OR REPLACE INTO actions (key,kind,event_key,target_id,state,budget,attempts,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (key, "proactive_watch", "", "BV1", state, json.dumps(items), 0, 0.0, 0.0),
        ))
        return bucket, window

    def test_退回后计数归零且动作标失败(self):
        bucket, window = self._seed()
        ok = asyncio.run(self.rt.refund_action_budget("proactive_watch:BV1", "evaluation_failed"))
        self.assertTrue(ok)
        count = asyncio.run(self.rt.db.fetch_value(
            "SELECT count FROM counters WHERE bucket=? AND window_key=?", (bucket, window), 0
        ))
        self.assertEqual(float(count), 0.0)
        row = asyncio.run(self.rt.db.fetch_one(
            "SELECT state,budget FROM actions WHERE key=?", ("proactive_watch:BV1",)
        ))
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["budget"], "[]")

    def test_不存在的key返回False(self):
        self.assertFalse(asyncio.run(self.rt.refund_action_budget("nope", "x")))

    def test_没有预算的行也不报错(self):
        self._seed(budget=[])
        self.assertTrue(asyncio.run(self.rt.refund_action_budget("proactive_watch:BV1", "no_budget")))


if __name__ == "__main__":
    unittest.main()
