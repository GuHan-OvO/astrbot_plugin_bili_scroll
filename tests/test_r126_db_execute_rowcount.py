"""R12-6：db.execute 的返回值——INSERT 给 lastrowid，DELETE/UPDATE 给 rowcount。"""

import asyncio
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


class ExecuteRowcountTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(prefix="bili-r126-"), "b.sqlite3")
        self.db = Database(self.path)
        asyncio.run(self.db.open())
        asyncio.run(self.db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)"))
        asyncio.run(self.db.execute("INSERT INTO t (v) VALUES (?)", ("a",)))
        asyncio.run(self.db.execute("INSERT INTO t (v) VALUES (?)", ("b",)))

    def tearDown(self):
        asyncio.run(self.db.close())

    def test_删除返回真实删除行数(self):
        deleted = asyncio.run(self.db.execute("DELETE FROM t"))
        self.assertEqual(deleted, 2)

    def test_删除零行返回0(self):
        asyncio.run(self.db.execute("DELETE FROM t"))
        self.assertEqual(asyncio.run(self.db.execute("DELETE FROM t")), 0)

    def test_插入仍返回lastrowid(self):
        new_id = asyncio.run(self.db.execute("INSERT INTO t (v) VALUES (?)", ("c",)))
        self.assertGreater(new_id, 0)

    def test_更新返回受影响行数(self):
        changed = asyncio.run(self.db.execute("UPDATE t SET v = ? WHERE v = ?", ("z", "a")))
        self.assertEqual(changed, 1)


if __name__ == "__main__":
    unittest.main()
