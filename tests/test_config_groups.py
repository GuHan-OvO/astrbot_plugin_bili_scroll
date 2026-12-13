"""配置分组真源的离线测试。

分组口径只在 ``core/config_groups.py`` 一处定义，经 ``GET config/groups`` 下发给前端，
前端不再各自解析 ``【…】``。这里守三件事：规则本身、「真实 schema 每个键都有归属」、
以及「没有键掉进兜底组」。
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.config_groups import GROUP_DEFINITIONS, build_groups, group_id_for, group_prefix  # noqa: E402
from core.model_options import MODEL_CONFIG_KEYS  # noqa: E402

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "_conf_schema.json"
EXPECTED_GROUP_COUNT = 21


def _field(prefix):
    return {"description": f"【{prefix}】某某配置项"}


class GroupRuleTests(unittest.TestCase):
    def test_取前缀(self):
        self.assertEqual(group_prefix(_field("账号")), "账号")
        self.assertEqual(group_prefix({"description": "没有前缀"}), "")

    def test_网络代理归账号(self):
        self.assertEqual(group_id_for(_field("网络代理")), "account")

    def test_带点的子组按最长前缀跟随父组(self):
        self.assertEqual(group_id_for(_field("高级·记忆")), "persona")
        self.assertEqual(group_id_for(_field("主动看视频·来源")), "proactive")
        self.assertEqual(group_id_for(_field("私信·回复")), "dm")
        self.assertEqual(group_id_for(_field("视频分析·评分标准")), "video")
        self.assertEqual(group_id_for(_field("高级·图片生成")), "imggen")
        self.assertEqual(group_id_for(_field("自主安排·上限")), "autonomy")
        self.assertEqual(group_id_for(_field("总结·图片")), "summary")

    def test_高级视觉靠键名区分(self):
        # 同一前缀下既有视频直读又有评论图片识别，纯前缀分不开
        self.assertEqual(group_id_for(_field("高级·视觉")), "advanced")
        self.assertEqual(group_id_for(_field("高级·视觉"), "VIDEO_VISION_FPS"), "video")
        self.assertEqual(group_id_for(_field("高级·视觉"), "IMAGE_VISION_MODEL"), "vision")

    def test_各组代表项(self):
        cases = {
            "账号": "account",
            "网络代理": "account",
            "兼容": "legacy",
            "联动": "bridge",
            "人设": "persona",
            "模型可靠性": "persona",
            "总结模型": "persona",
            "生成模型": "persona",
            "回复": "reply",
            "回复筛选": "reply",
            "评论复核": "reply",
            "自主查询": "reply",
            "好感度": "relation",
            "好感度提示词": "relation",
            "心情": "relation",
            "私信": "dm",
            "直播": "live",
            "直播互动": "live",
            "分享解析": "share",
            "解析": "share",
            "门禁": "share",
            "番剧": "bangumi",
            "动态": "bangumi",
            "动态发布": "bangumi",
            "关注动态巡视": "bangumi",
            "视频": "video",
            "看视频详细程度": "video",
            "本地视频": "video",
            "视频分析": "video",
            "观影日志": "video",
            "主动看视频": "proactive",
            "主动行为": "proactive",
            "给主人推荐": "proactive",
            "特别关注": "proactive",
            "跨端活动与分享": "proactive",
            "总结": "summary",
            "日总结": "summary",
            "周总结": "summary",
            "自主安排": "autonomy",
            "作息": "autonomy",
            "固定计划": "autonomy",
            "行为调度": "behavior",
            "演化": "evolution",
            "性格演化": "evolution",
            "安全与工具": "security",
            "记忆隔离": "security",
            "恶意告警": "security",
            "拉黑": "security",
            "联网搜索": "websearch",
            "高级·图片生成": "imggen",
            "高级": "advanced",
        }
        for prefix, expected in cases.items():
            with self.subTest(prefix=prefix):
                self.assertEqual(group_id_for(_field(prefix)), expected)

    def test_未知前缀兜底(self):
        self.assertEqual(group_id_for(_field("从来没见过的组")), "other")
        self.assertEqual(group_id_for({"description": "没有前缀的项"}), "other")


class BuildGroupsTests(unittest.TestCase):
    def test_空分组不出现(self):
        payload = build_groups({"A": _field("账号")})
        self.assertEqual([group["id"] for group in payload["groups"]], ["account"])

    def test_key归属表覆盖全部键(self):
        schema = {"A": _field("账号"), "B": _field("私信"), "C": {"description": "无前缀"}}
        payload = build_groups(schema)
        self.assertEqual(set(payload["of_key"]), set(schema))
        ids = {group["id"] for group in payload["groups"]}
        self.assertTrue(set(payload["of_key"].values()) <= ids)

    def test_真实schema每个键都有归属(self):
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        payload = build_groups(schema)
        self.assertEqual(set(payload["of_key"]), set(schema))
        ids = {group["id"] for group in payload["groups"]}
        self.assertTrue(set(payload["of_key"].values()) <= ids)
        grouped = sum(len(group["keys"]) for group in payload["groups"])
        self.assertEqual(grouped, len(schema))

    def test_真实schema没有键掉进兜底组(self):
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        payload = build_groups(schema)
        self.assertNotIn(
            "other",
            {group["id"] for group in payload["groups"]},
            "有配置键没归进任何分组，说明前缀表漏了这个键的【…】前缀",
        )

    def test_真实schema分组数量(self):
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        payload = build_groups(schema)
        self.assertEqual(len(payload["groups"]), EXPECTED_GROUP_COUNT)
        self.assertEqual(len(GROUP_DEFINITIONS), EXPECTED_GROUP_COUNT)

    def test_真实schema里模型选择项都有归属(self):
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        payload = build_groups(schema)
        # 视频/图片视觉的 provider 键跟着它们的业务分组走，其余模型键统一进「人设与模型」
        visual = {
            "VIDEO_VISION_PROVIDER_ID": "video",
            "IMAGE_VISION_PROVIDER_ID": "vision",
        }
        for key in MODEL_CONFIG_KEYS:
            with self.subTest(key=key):
                self.assertIn(key, schema)
                self.assertEqual(payload["of_key"][key], visual.get(key, "persona"))


if __name__ == "__main__":
    unittest.main()
