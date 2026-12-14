"""A9-02 死键标注 / A9-03 只补 PERSONA_* 六键。"""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.config_groups import build_groups  # noqa: E402

SCHEMA = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))

PERSONA_KEYS = {
    "PERSONA_ENERGY_DECAY_PER_HOUR": ("float", 5.0),
    "PERSONA_ENERGY_COST_REPLY": ("float", 2.0),
    "PERSONA_SLEEP_START": ("string", "23:00"),
    "PERSONA_SLEEP_END": ("string", "07:00"),
    "PERSONA_TOKEN_BUDGET_DAILY": ("int", 20000),
    "PERSONA_PROACTIVE_ENABLED": ("bool", True),
}


class DeadKeyTests(unittest.TestCase):
    def test_两个死键已标废弃并指向真键(self):
        for key in ("SPECIAL_FOLLOW_MODE", "SPECIAL_FOLLOW_FIXED_TIMES"):
            field = SCHEMA[key]
            self.assertIn("已废弃", field["description"], key)
            self.assertIn("FIXED_SPECIAL_FOLLOW_TIMES", field["hint"], key)

    def test_死键仍在schema里没有被删(self):
        # 删键会破坏老配置与 condition 链，这里锁定「只标注不删除」
        for key in ("SPECIAL_FOLLOW_MODE", "SPECIAL_FOLLOW_FIXED_TIMES"):
            self.assertIn(key, SCHEMA)


class PersonaKeyTests(unittest.TestCase):
    def test_六个键的类型与默认值与代码一致(self):
        for key, (kind, default) in PERSONA_KEYS.items():
            self.assertIn(key, SCHEMA, key)
            self.assertEqual(SCHEMA[key]["type"], kind, key)
            self.assertEqual(SCHEMA[key]["default"], default, key)

    def test_六个键都有分组(self):
        of_key = build_groups(SCHEMA)["of_key"]
        for key in PERSONA_KEYS:
            self.assertIn(key, of_key, key)
            self.assertNotEqual(of_key[key], "other", key)

    def test_不可达模块的键没有补进schema(self):
        # 这些键属于零实例化的子包（schedule/governance），补了就是新的死键
        for key in (
            "SCHEDULE_DAILY_REPORT_TIME",
            "SCHEDULE_DYNAMIC_POST_ENABLED",
            "SCHEDULE_INTEREST_SHARE_TIMES",
            "SCHEDULE_REVISIT_INTERVAL_DAYS",
            "SKILLS_DAILY_TOKEN_BUDGET",
            "PROACTIVE_APPROVAL_REQUIRED",
            "PROACTIVE_MAX_PER_DAY",
        ):
            self.assertNotIn(key, SCHEMA, key)


if __name__ == "__main__":
    unittest.main()
