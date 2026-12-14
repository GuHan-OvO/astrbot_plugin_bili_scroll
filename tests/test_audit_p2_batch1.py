"""P2 批次 1 回归：A3-06 坏 JSON 留档、A13-07 execute 失败回滚。"""

import asyncio
import io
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

from core.storage.db import Database  # noqa: E402
from core.utils import UtilsMixin  # noqa: E402


class LoadJsonQuarantineTests(unittest.TestCase):
    """A3-06：坏文件先改名留档，不能被下一次写入覆盖。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bili-a3-06-")
        self.plugin = UtilsMixin()
        self.plugin.config = {}

    def _corrupts(self):
        return [n for n in os.listdir(self.dir) if ".corrupt-" in n]

    def test_坏文件另存为corrupt再返回默认值(self):
        path = os.path.join(self.dir, "watch_log.json")
        with io.open(path, "w", encoding="utf-8") as handle:
            handle.write('{"broken": ')
        got = self.plugin._load_json(path, {"default": True})
        self.assertEqual(got, {"default": True})
        self.assertFalse(os.path.exists(path), "坏文件应被改名，否则下次写入会覆盖掉历史")
        leftovers = self._corrupts()
        self.assertEqual(len(leftovers), 1)
        with io.open(os.path.join(self.dir, leftovers[0]), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), '{"broken": ')

    def test_同一秒两次坏读不互相覆盖(self):
        path = os.path.join(self.dir, "twice.json")
        for payload in ('{"first":1', '{"second":2'):
            with io.open(path, "w", encoding="utf-8") as handle:
                handle.write(payload)
            self.plugin._load_json(path, {})
        backups = sorted(self._corrupts())
        self.assertEqual(len(backups), 2, "两次坏读应留下两份留档")
        contents = sorted(
            io.open(os.path.join(self.dir, name), encoding="utf-8").read()
            for name in backups
        )
        self.assertEqual(contents, ['{"first":1', '{"second":2'])

    def test_文件不存在不产生corrupt(self):
        path = os.path.join(self.dir, "missing.json")
        self.assertEqual(self.plugin._load_json(path, {}), {})
        self.assertEqual(self._corrupts(), [])

    def test_正常文件照常解析(self):
        path = os.path.join(self.dir, "ok.json")
        with io.open(path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"a": 1}))
        self.assertEqual(self.plugin._load_json(path, {}), {"a": 1})
        self.assertEqual(self._corrupts(), [])


class DbRollbackTests(unittest.TestCase):
    """A13-07：一次失败不能把连接留在未结束的事务里。"""

    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(prefix="bili-a13-07-"), "bot.sqlite3")
        self.db = Database(self.path)
        asyncio.run(self.db.open())
        asyncio.run(self.db.execute("CREATE TABLE t (x INTEGER PRIMARY KEY)"))

    def tearDown(self):
        asyncio.run(self.db.close())

    def test_写入失败后事务仍可用(self):
        asyncio.run(self.db.execute("INSERT INTO t (x) VALUES (?)", (1,)))
        with self.assertRaises(Exception):
            asyncio.run(self.db.execute("INSERT INTO t (x) VALUES (?)", (1,)))
        # 修复前这里会抛 cannot start a transaction within a transaction
        asyncio.run(self.db.transaction([("INSERT INTO t (x) VALUES (?)", (2,))]))
        rows = asyncio.run(self.db.fetch_all("SELECT x FROM t ORDER BY x"))
        self.assertEqual([row["x"] for row in rows], [1, 2])

    def test_批量失败也不留事务(self):
        asyncio.run(self.db.execute("INSERT INTO t (x) VALUES (?)", (1,)))
        with self.assertRaises(Exception):
            asyncio.run(self.db.execute_many("INSERT INTO t (x) VALUES (?)", [(2,), (1,)]))
        asyncio.run(self.db.run(lambda conn: conn.execute("INSERT INTO t (x) VALUES (3)")))
        rows = asyncio.run(self.db.fetch_all("SELECT x FROM t ORDER BY x"))
        self.assertEqual([row["x"] for row in rows], [1, 3])


if __name__ == "__main__":
    unittest.main()
