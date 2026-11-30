"""Issue #5 的提示词层修复：心情基调、评分锚点、评分说明可配置。

三处都是提示词文本，没有独立函数可调，所以这里用源码契约断言 + schema 断言防回归。
真实行为（模型输出是否更分散）无法在单测里验证，已在交付说明里标注。
"""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.video_evaluation import VIDEO_EVALUATION_SCHEMA_PROMPT  # noqa: E402

PROACTIVE = (ROOT / "core" / "proactive.py").read_text(encoding="utf-8")
SCHEMA = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))


class MoodBaselineTests(unittest.TestCase):
    def test_心情基调受开关控制(self):
        self.assertIn("mood_line", PROACTIVE)
        self.assertIn('self.config.get("ENABLE_MOOD", True) and', PROACTIVE)

    def test_提示词用变量而不是写死的今天心情(self):
        self.assertIn("{mood_line}你最近按真实评分形成的分区倾向", PROACTIVE)
        # 「你此刻的表达基调：」只该出现在 mood_line 的定义里，不再直接写进提示词
        self.assertEqual(PROACTIVE.count("你此刻的表达基调："), 1)


class ScoreAnchorTests(unittest.TestCase):
    def test_示例不含固定分值(self):
        self.assertNotIn('"score":7.0', VIDEO_EVALUATION_SCHEMA_PROMPT)
        self.assertIn('"score":<1-10', VIDEO_EVALUATION_SCHEMA_PROMPT)

    def test_不再要求解释相邻档位(self):
        self.assertNotIn("解释为什么不在相邻档位", PROACTIVE)

    def test_补了采样范围说明(self):
        self.assertIn("不是视频本身的缺点，不要因此扣分", PROACTIVE)

    def test_保留了不预设分数的要求(self):
        self.assertIn("不要预设大部分视频应该落在哪个分数", PROACTIVE)


class CustomRubricTests(unittest.TestCase):
    def test_两个配置键存在且默认为空(self):
        for key in ("CUSTOM_EVALUATION_RUBRIC", "CUSTOM_EVALUATION_REVIEW"):
            self.assertIn(key, SCHEMA)
            self.assertEqual(SCHEMA[key]["default"], "")

    def test_是替换语义而不是追加(self):
        # hint 里必须写明替换，否则又会变成「两套要求互相牵制」
        self.assertIn("替换", SCHEMA["CUSTOM_EVALUATION_RUBRIC"]["hint"])
        self.assertIn("or (", PROACTIVE, "默认段应当是 strip() or 回退写法")

    def test_默认段仍包含五档说明(self):
        self.assertIn("- 8-9：很好看", PROACTIVE)


if __name__ == "__main__":
    unittest.main()
