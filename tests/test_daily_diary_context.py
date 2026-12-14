"""日记的额外素材：最近几篇的余味 + 陪伴语境（都取不到时必须退化成空）。"""

import asyncio
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.config import DAILY_SUMMARY_FILE  # noqa: E402
from core.weekly import WeeklySummaryMixin  # noqa: E402


class Probe(WeeklySummaryMixin):
    def __init__(self, config=None, store=None):
        self.config = dict(config or {})
        self._store = dict(store or {})

    def _load_json(self, path, default=None):
        return self._store.get(path, default)


def _day(offset):
    return (datetime.now() - timedelta(days=offset)).strftime("%Y-%m-%d")


def _records():
    return [
        {"date": _day(3), "summary": "第一天写的"},
        {"date": _day(2), "summary": "第二天写的\n换行要压平"},
        {"date": _day(1), "summary": "第三天写的"},
        {"date": _day(0), "summary": "今天的不能进去"},
        {"date": _day(1), "summary": "   "},
    ]


class RecentDiaryContextTests(unittest.TestCase):
    def test_排除今天并取最近几条(self):
        probe = Probe(store={DAILY_SUMMARY_FILE: _records()})
        text = probe._recent_daily_diary_context(limit=2)
        self.assertIn(_day(1), text)
        self.assertIn(_day(2), text)
        self.assertNotIn("今天的不能进去", text)
        self.assertNotIn(_day(3), text, "limit=2 时只留最近两条")

    def test_默认取三条(self):
        probe = Probe(store={DAILY_SUMMARY_FILE: _records()})
        text = probe._recent_daily_diary_context()
        self.assertEqual(len(text.splitlines()), 3)

    def test_换行被压平(self):
        probe = Probe(store={DAILY_SUMMARY_FILE: _records()})
        text = probe._recent_daily_diary_context()
        self.assertNotIn("写的\n换行", text)

    def test_空数据返回空串(self):
        self.assertEqual(Probe()._recent_daily_diary_context(), "")
        self.assertEqual(
            Probe(store={DAILY_SUMMARY_FILE: [{"date": _day(0), "summary": "只有今天"}]})
            ._recent_daily_diary_context(),
            "",
        )

    def test_摘要被截断(self):
        long = "字" * 500
        probe = Probe(store={DAILY_SUMMARY_FILE: [{"date": _day(2), "summary": long}]})
        text = probe._recent_daily_diary_context()
        self.assertLess(len(text), 200)


class CompanionContextTests(unittest.TestCase):
    def test_没有UMO时返回空(self):
        probe = Probe()
        self.assertEqual(asyncio.run(probe._daily_companion_context()), "")

    def test_配置了UMO但取不到时也不抛(self):
        probe = Probe(config={"DAILY_SUMMARY_QQ_UMO": "aiocqhttp:FriendMessage:12345"})
        self.assertEqual(asyncio.run(probe._daily_companion_context()), "")


if __name__ == "__main__":
    unittest.main()
