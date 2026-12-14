"""A13-05：安全层读取的 8 个键必须存在于 schema、默认值与代码一致、并归入安全/账号组。"""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.config_groups import build_groups  # noqa: E402

SCHEMA_PATH = ROOT / "_conf_schema.json"

# 代码侧读取点：core/security/toolgate.py:104/107/110/116、identity.py:160/166/169/171
EXPECTED = {
    "SECURITY_ENABLE_WRITE_TOOLS": ("bool", False),
    "SECURITY_ENABLE_PRIVATE_READ_TOOLS": ("bool", False),
    "SECURITY_EXTERNAL_TOOL_ALLOWLIST": ("list", []),
    "SECURITY_EMERGENCY_STOP": ("bool", False),
    "ADMIN_QQ_IDS": ("list", []),
    "BLOCKED_UIDS": ("list", []),
    "TRUSTED_BILI_UIDS": ("list", []),
    "TRUSTED_QQ_IDS": ("list", []),
}


class SecuritySchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    def test_八个键都存在且类型默认值与代码一致(self):
        for key, (kind, default) in EXPECTED.items():
            self.assertIn(key, self.schema, key)
            self.assertEqual(self.schema[key]["type"], kind, key)
            self.assertEqual(self.schema[key]["default"], default, key)
            self.assertTrue(self.schema[key].get("hint"), f"{key} 缺 hint")

    def test_没有落进其它组(self):
        groups = build_groups(self.schema)
        for key in EXPECTED:
            self.assertIn(key, groups["of_key"], f"{key} 不在任何分组里")
            self.assertNotEqual(groups["of_key"].get(key), "other", key)

    def test_安全键归入安全与工具组_身份键归入账号组(self):
        of_key = build_groups(self.schema)["of_key"]
        for key in (
            "SECURITY_ENABLE_WRITE_TOOLS",
            "SECURITY_ENABLE_PRIVATE_READ_TOOLS",
            "SECURITY_EXTERNAL_TOOL_ALLOWLIST",
            "SECURITY_EMERGENCY_STOP",
            "BLOCKED_UIDS",
        ):
            self.assertEqual(of_key.get(key), "security", key)
        for key in ("ADMIN_QQ_IDS", "TRUSTED_QQ_IDS", "TRUSTED_BILI_UIDS"):
            self.assertEqual(of_key.get(key), "account", key)

    def test_默认值保持现状_不改行为(self):
        # 四个开关默认关 = 与「门禁尚未接线」的现状等价；接线后才由 ②③ 步生效
        for key in (
            "SECURITY_ENABLE_WRITE_TOOLS",
            "SECURITY_ENABLE_PRIVATE_READ_TOOLS",
            "SECURITY_EMERGENCY_STOP",
        ):
            self.assertFalse(self.schema[key]["default"], key)


if __name__ == "__main__":
    unittest.main()
