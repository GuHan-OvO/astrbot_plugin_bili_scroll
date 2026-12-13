"""配置值校验的离线测试。

守两件事：坏值（空、非数字、超范围）必须给出中文提示而不是 Python 原文；
只有 slider 没有 min/max 的键也要被服务端拦住。
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 复用 test_webui_interest 那套更完整的 astrbot 桩（含 astrbot.api.star.Context）
from test_webui_interest import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.webui_bridge import _coerce_config_value, _numeric_bounds  # noqa: E402

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "_conf_schema.json"
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


class NumericBoundsTests(unittest.TestCase):
    def test_优先用_min_max(self):
        self.assertEqual(_numeric_bounds({"min": 0, "max": 10, "slider": {"min": 5, "max": 8}}), (0, 10))

    def test_没有_min_max_时回退_slider(self):
        self.assertEqual(_numeric_bounds({"slider": {"min": 5, "max": 600, "step": 5}}), (5, 600))

    def test_两者都没有时返回_None(self):
        self.assertEqual(_numeric_bounds({}), (None, None))


class IntCoerceTests(unittest.TestCase):
    field = {"type": "int", "min": 0, "max": 10}

    def test_正常整数(self):
        self.assertEqual(_coerce_config_value("X", self.field, 7), 7)
        self.assertEqual(_coerce_config_value("X", self.field, "7"), 7)

    def test_空值给中文提示而不是_Python_原文(self):
        for bad in (None, "", "   "):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as ctx:
                    _coerce_config_value("X", self.field, bad)
                message = str(ctx.exception)
                self.assertIn("X", message)
                self.assertIn("不能留空", message)
                self.assertNotIn("int() argument", message)

    def test_非数字给中文提示(self):
        with self.assertRaises(ValueError) as ctx:
            _coerce_config_value("X", self.field, "abc")
        self.assertIn("必须是整数", str(ctx.exception))
        self.assertNotIn("invalid literal", str(ctx.exception))

    def test_超范围(self):
        with self.assertRaises(ValueError) as ctx:
            _coerce_config_value("X", self.field, 11)
        self.assertIn("不能大于 10", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            _coerce_config_value("X", self.field, -1)
        self.assertIn("不能小于 0", str(ctx.exception))

    def test_布尔值不当整数(self):
        with self.assertRaises(ValueError) as ctx:
            _coerce_config_value("X", self.field, True)
        self.assertIn("必须是整数", str(ctx.exception))


class SliderOnlyTests(unittest.TestCase):
    def test_只有_slider_的键也被拦住(self):
        field = SCHEMA["POLL_INTERVAL"]          # slider 5..600，无 min/max
        self.assertIsNone(field.get("min"))
        with self.assertRaises(ValueError) as ctx:
            _coerce_config_value("POLL_INTERVAL", field, 1)
        self.assertIn("不能小于 5", str(ctx.exception))
        self.assertEqual(_coerce_config_value("POLL_INTERVAL", field, 20), 20)

    def test_负值被拦住(self):
        field = SCHEMA["VIDEO_VISION_FPS"]       # slider 1..10
        with self.assertRaises(ValueError):
            _coerce_config_value("VIDEO_VISION_FPS", field, -3)


class FloatCoerceTests(unittest.TestCase):
    field = {"type": "float", "slider": {"min": 0, "max": 10}}

    def test_正常浮点(self):
        self.assertEqual(_coerce_config_value("Y", self.field, "1.5"), 1.5)

    def test_空值与非数字(self):
        with self.assertRaises(ValueError) as ctx:
            _coerce_config_value("Y", self.field, "")
        self.assertIn("不能留空", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            _coerce_config_value("Y", self.field, "x")
        self.assertIn("必须是数字", str(ctx.exception))
        self.assertNotIn("could not convert", str(ctx.exception))


class ListCoerceTests(unittest.TestCase):
    field = {"type": "list"}

    def test_字符串按换行与逗号切分(self):
        self.assertEqual(_coerce_config_value("L", self.field, "a\nb,c"), ["a", "b", "c"])

    def test_列表去空项(self):
        self.assertEqual(_coerce_config_value("L", self.field, ["a", "  ", "b"]), ["a", "b"])


class ListPatternTests(unittest.TestCase):
    def test_时间格式(self):
        field = SCHEMA["FIXED_PROACTIVE_TIMES"]
        self.assertEqual(_coerce_config_value("K", field, ["10:30"]), ["10:30"])
        with self.assertRaises(ValueError) as ctx:
            _coerce_config_value("K", field, ["10点30"])
        self.assertIn("格式不对", str(ctx.exception))
        self.assertIn("HH:MM", str(ctx.exception))

    def test_时间段格式(self):
        field = SCHEMA["FIXED_PROACTIVE_WINDOWS"]
        self.assertEqual(_coerce_config_value("K", field, "10:00-11:30"), ["10:00-11:30"])
        with self.assertRaises(ValueError):
            _coerce_config_value("K", field, ["10:00~11:30"])

    def test_池权重格式(self):
        field = SCHEMA["PROACTIVE_POOL_WEIGHTS"]
        self.assertEqual(_coerce_config_value("K", field, ["popular:3"]), ["popular:3"])
        with self.assertRaises(ValueError):
            _coerce_config_value("K", field, ["popular-3"])

    def test_没有_pattern的键不受影响(self):
        field = SCHEMA["PRIVATE_MESSAGE_TRUSTED_DOMAINS"]
        self.assertNotIn("item_pattern", field)
        self.assertEqual(_coerce_config_value("K", field, ["a.com", "a-b.tv"]), ["a.com", "a-b.tv"])


if __name__ == "__main__":
    unittest.main()
