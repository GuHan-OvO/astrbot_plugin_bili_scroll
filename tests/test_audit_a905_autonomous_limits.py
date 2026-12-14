"""A9-05：AUTONOMOUS_*_DAILY_MAX 别名规则只有一处实现。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.autonomous_limits import BY_MAX_KEY, autonomous_daily_max  # noqa: E402


class _Cfg:
    def __init__(self, data):
        self.data = data

    def get(self, key, default=None):
        return self.data.get(key, default)


class DailyMaxAliasTests(unittest.TestCase):
    def test_新键被改过时用新键(self):
        cfg = _Cfg({"AUTONOMOUS_REPLY_DAILY_MAX": 40, "AUTONOMOUS_REPLY_DAILY_LIMIT": 90})
        self.assertEqual(autonomous_daily_max(cfg.get, "AUTONOMOUS_REPLY_DAILY_MAX", 80), 40)

    def test_新键是默认值且旧键不同时用旧键(self):
        cfg = _Cfg({"AUTONOMOUS_REPLY_DAILY_MAX": 80, "AUTONOMOUS_REPLY_DAILY_LIMIT": 90})
        self.assertEqual(autonomous_daily_max(cfg.get, "AUTONOMOUS_REPLY_DAILY_MAX", 80), 90)

    def test_两个都是默认值时用默认值(self):
        cfg = _Cfg({})
        self.assertEqual(autonomous_daily_max(cfg.get, "AUTONOMOUS_REPLY_DAILY_MAX", 80), 80)

    def test_四个键都在表里(self):
        self.assertEqual(len(BY_MAX_KEY), 4)
        for key in ("AUTONOMOUS_REPLY_DAILY_MAX", "AUTONOMOUS_PRIVATE_DAILY_MAX",
                    "AUTONOMOUS_DYNAMIC_DAILY_MAX", "AUTONOMOUS_PROACTIVE_DAILY_MAX"):
            self.assertIn(key, BY_MAX_KEY)

    def test_两处实现已改为调用统一helper(self):
        bb = (ROOT / "core" / "behavior_budget.py").read_text(encoding="utf-8")
        sm = (ROOT / "core" / "schedule_mixin.py").read_text(encoding="utf-8")
        self.assertIn("autonomous_daily_max", bb)
        self.assertIn("autonomous_daily_max", sm)
        # 旧的表不该再各写一份
        self.assertNotIn("_DAILY_MAX_ALIASES", bb)


class DailyMaxClampTests(unittest.TestCase):
    def test_负值被钳到0_不会让预算恒为exhausted(self):
        cfg = _Cfg({"AUTONOMOUS_REPLY_DAILY_MAX": -1})
        self.assertEqual(autonomous_daily_max(cfg.get, "AUTONOMOUS_REPLY_DAILY_MAX", 80), 0)
