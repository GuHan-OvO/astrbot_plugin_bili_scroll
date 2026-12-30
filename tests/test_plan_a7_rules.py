"""A7 动作门槛统一：普通 / 特关 / 番剧 / 预演共用 core.action_rules.decide_action。

- 阈值设 10、评分 8 → 点赞/投币/收藏/评论/关注按各自阈值全部不提交；
- 投币关闭满分也不投；want_follow=false（或缺失）不关注；
- 四个入口（普通/特关/番剧/预演）判定一致，除各自独立授权/范围限制；
- 无配置时保持现有默认阈值与开关；
- 番剧真实流程不再使用硬编码阈值。
"""

import copy
import re
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.action_rules import (  # noqa: E402
    action_enabled,
    action_plan,
    action_threshold,
    decide_action,
    public_write_allowed,
)
from core.bangumi import BangumiMixin  # noqa: E402
from core.proactive import ProactiveMixin  # noqa: E402
from core.trial import run_trial  # noqa: E402

ACTIONS = ("like", "coin", "favorite", "comment", "follow")
SCOPES = ("proactive", "special_follow", "bangumi")
ALL_10 = {
    "PROACTIVE_LIKE_MIN_SCORE": 10,
    "PROACTIVE_COIN_MIN_SCORE": 10,
    "PROACTIVE_FAV_MIN_SCORE": 10,
    "PROACTIVE_COMMENT_MIN_SCORE": 10,
    "PROACTIVE_FOLLOW_MIN_SCORE": 10,
    "PROACTIVE_COIN": True,
}


def _check(action, config, *, score=8, want_follow=True, **kwargs):
    return decide_action(
        action,
        score=score,
        config=config,
        want_follow=want_follow,
        target_id=kwargs.pop("target_id", "222"),
        owner_mid=kwargs.pop("owner_mid", "999"),
        **kwargs,
    )


class ThresholdUnificationTests(unittest.TestCase):
    def test_阈值10评分8四入口五动作全部不提交(self):
        for scope in SCOPES:
            for action in ACTIONS:
                with self.subTest(scope=scope, action=action):
                    decision = _check(action, dict(ALL_10), scope=scope)
                    self.assertFalse(decision.allowed)
                    self.assertFalse(decision.execute)
                    self.assertEqual(decision.reason, "below_threshold")
                    self.assertEqual(decision.threshold, 10)
                    self.assertEqual(decision.score, 8.0)
        # 预演（dry_run）只算不执行：同样的输入同样拒绝
        for action in ACTIONS:
            with self.subTest(scope="dry_run", action=action):
                decision = _check(action, dict(ALL_10), scope="proactive", dry_run=True)
                self.assertFalse(decision.allowed)
                self.assertFalse(decision.execute)

    def test_各自动作阈值独立_达到自己门槛才允许(self):
        config = {
            "PROACTIVE_LIKE_MIN_SCORE": 6,
            "PROACTIVE_COIN_MIN_SCORE": 9,
            "PROACTIVE_FAV_MIN_SCORE": 8,
            "PROACTIVE_COMMENT_MIN_SCORE": 7,
            "PROACTIVE_FOLLOW_MIN_SCORE": 9,
            "PROACTIVE_COIN": True,
        }
        expected = {"like": 6, "coin": 9, "favorite": 8, "comment": 7, "follow": 9}
        for scope in SCOPES:
            for action, threshold in expected.items():
                with self.subTest(scope=scope, action=action):
                    below = _check(action, config, score=threshold - 0.1, scope=scope)
                    at = _check(action, config, score=threshold, scope=scope)
                    self.assertFalse(below.allowed)
                    self.assertTrue(at.allowed, at.reason)
                    self.assertFalse(_check(action, config, score=threshold, scope=scope, dry_run=True).execute)

    def test_投币关闭时满分也不投(self):
        config = dict(ALL_10, PROACTIVE_COIN=False)
        for scope in SCOPES:
            for score in (8, 10):
                with self.subTest(scope=scope, score=score):
                    decision = _check("coin", config, score=score, scope=scope)
                    self.assertFalse(decision.allowed)
                    self.assertEqual(decision.reason, "switch_off")
        # 默认配置投币也是关的
        self.assertFalse(_check("coin", {}, score=10).allowed)

    def test_want_follow为假或缺失不关注(self):
        config = {
            "PROACTIVE_FOLLOW_MIN_SCORE": 9,
            "PROACTIVE_FOLLOW": True,
        }
        for scope in SCOPES:
            for signal in (False, None):
                with self.subTest(scope=scope, signal=signal):
                    decision = _check("follow", config, score=10, want_follow=signal, scope=scope)
                    self.assertFalse(decision.allowed)
                    self.assertEqual(decision.reason, "no_follow_intent")
            allowed = _check("follow", config, score=10, want_follow=True, scope=scope)
            self.assertTrue(allowed.allowed, allowed.reason)

    def test_目标限制_不关注主人自己(self):
        config = {"PROACTIVE_FOLLOW_MIN_SCORE": 9, "OWNER_MID": "999"}
        decision = _check("follow", config, score=10, want_follow=True, target_id="999", owner_mid="999")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "target_is_owner")
        other = _check("follow", config, score=10, want_follow=True, target_id="222", owner_mid="999")
        self.assertTrue(other.allowed)

    def test_评论单次观看上限与开关(self):
        config = {"PROACTIVE_COMMENT_MIN_SCORE": 7, "PROACTIVE_COMMENT": True, "PROACTIVE_COMMENT_COUNT": 1, "PROACTIVE_COMMENT_DAILY_LIMIT": 2}
        self.assertTrue(_check("comment", config, score=7).allowed)
        self.assertFalse(_check("comment", config, score=7, per_video_used=1).allowed)
        self.assertFalse(_check("comment", config, score=7, per_video_used=0, per_video_limit=0).allowed)
        self.assertTrue(_check("comment", config, score=7, daily_used=1).allowed)
        self.assertFalse(_check("comment", config, score=7, daily_used=2).allowed)
        self.assertFalse(_check("comment", config, score=7, daily_limit=0).allowed)
        self.assertFalse(_check("comment", dict(config, PROACTIVE_COMMENT=False), score=10).allowed)

    def test_无配置时默认阈值与开关保持现状(self):
        self.assertEqual([action_threshold(action, {}) for action in ACTIONS], [6, 8, 8, 7, 9])
        self.assertEqual([action_enabled(action, {}) for action in ACTIONS], [True, False, True, True, True])
        self.assertTrue(_check("like", {}, score=6).allowed)
        self.assertFalse(_check("like", {}, score=5.9).allowed)
        self.assertTrue(_check("coin", {"PROACTIVE_COIN": True}, score=8).allowed)
        self.assertFalse(_check("coin", {"PROACTIVE_COIN": True}, score=7.9).allowed)
        self.assertTrue(_check("favorite", {}, score=8).allowed)
        self.assertFalse(_check("favorite", {}, score=7.9).allowed)
        self.assertTrue(_check("comment", {}, score=7).allowed)
        self.assertFalse(_check("comment", {}, score=6.9).allowed)
        self.assertTrue(_check("follow", {}, score=9, want_follow=True).allowed)
        self.assertFalse(_check("follow", {}, score=8.9, want_follow=True).allowed)

    def test_非法评分一律不允许(self):
        for score in (None, True, "9", float("nan"), float("inf"), float("-inf")):
            with self.subTest(score=score):
                self.assertFalse(_check("like", {}, score=score).allowed)

    def test_公开评论上限0是禁止而不是不限(self):
        self.assertFalse(public_write_allowed({"PROACTIVE_COMMENT_DAILY_LIMIT": 0}, 0))
        self.assertFalse(public_write_allowed({}, 0, daily_limit=0))
        self.assertTrue(public_write_allowed({"PROACTIVE_COMMENT_DAILY_LIMIT": 1}, 0))
        self.assertFalse(public_write_allowed({"PROACTIVE_COMMENT_DAILY_LIMIT": 1}, 1))

    def test_预演计划只读反映统一规则(self):
        plan = {item["key"]: item for item in action_plan(dict(ALL_10, PROACTIVE_COIN=False))}
        self.assertEqual(set(plan), set(ACTIONS))
        for action in ACTIONS:
            self.assertEqual(plan[action]["threshold"], 10)
        self.assertFalse(plan["coin"]["enabled"])
        self.assertTrue(plan["like"]["enabled"])


class _BangumiProbe(BangumiMixin):
    def __init__(self, config, evaluation):
        self.config = dict(config)
        self.evaluation = evaluation
        self.calls = []
        self.files = {}

    async def check_cookie(self):
        return True, ""

    async def _analyze_bangumi_episode(self, season_info, ep_info):
        return "这一集讲了主角如何面对失败并重新站起来，节奏很好。"

    async def _evaluate_bangumi_episode(self, season_info, ep_info, analysis, context):
        return copy.deepcopy(self.evaluation)

    def _save_bangumi_episode_memory(self, **kwargs):
        return None

    async def _save_self_memory_record(self, *args, **kwargs):
        return None

    def _load_json(self, path, default=None):
        return copy.deepcopy(self.files.get(str(path), default))

    def _save_json(self, path, value):
        self.files[str(path)] = copy.deepcopy(value)

    def _today_proactive_comment_count(self, *args, **kwargs):
        return 0

    async def _execute_proactive_action(self, key, kind, target_id, handler, **kwargs):
        self.calls.append((key, kind))
        return types.SimpleNamespace(success=True, value=None)


SEASON = {"season_id": 1001, "title": "测试番"}
EPISODE = {"aid": 4242, "ep_id": 77, "ep_index": 1, "long_title": "第一话"}


class BangumiRuleIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, config, evaluation):
        probe = _BangumiProbe(config, evaluation)
        score, result = await BangumiMixin._watch_bangumi_episode(probe, SEASON, EPISODE, "")
        return probe, score, result

    async def test_番剧不再用硬编码阈值_阈值10评分8不提交任何动作(self):
        probe, score, _ = await self._run(dict(ALL_10), {
            "score": 8, "comment": "这集真不错", "mood": "开心",
            "review": "很感人", "want_continue": True,
        })
        self.assertEqual(score, 8)
        interactions = [call for call in probe.calls if call[1] != "bangumi_watch"]
        self.assertEqual(interactions, [], "8 分低于全部 10 分门槛，点赞/投币/收藏/评论/追番都不应提交")

    async def test_番剧投币关闭时满分也不投(self):
        config = {"PROACTIVE_COIN": False}
        probe, _, _ = await self._run(config, {
            "score": 10, "comment": "这集真不错", "mood": "开心",
            "review": "很感人", "want_continue": True,
        })
        kinds = {kind for _key, kind in probe.calls}
        self.assertNotIn("coin", kinds)
        self.assertTrue({"like", "favorite", "proactive_comment", "follow_bangumi"} <= kinds, kinds)

    async def test_番剧意愿为假不追番(self):
        config = {"PROACTIVE_COIN": False}
        probe, _, _ = await self._run(config, {
            "score": 10, "comment": "这集真不错", "mood": "开心",
            "review": "很感人", "want_continue": False,
        })
        kinds = {kind for _key, kind in probe.calls}
        self.assertNotIn("follow_bangumi", kinds)
        self.assertIn("like", kinds)

    async def test_番剧分项开关关闭时不评论(self):
        config = {"PROACTIVE_COIN": False, "BANGUMI_COMMENT": False}
        probe, _, _ = await self._run(config, {
            "score": 10, "comment": "这集真不错", "mood": "开心",
            "review": "很感人", "want_continue": True,
        })
        kinds = {kind for _key, kind in probe.calls}
        self.assertNotIn("proactive_comment", kinds)
        self.assertIn("follow_bangumi", kinds)

    async def test_番剧追番阈值默认9而不是硬编码7(self):
        probe, _, _ = await self._run({"PROACTIVE_COIN": False}, {
            "score": 8, "comment": "不错", "mood": "开心",
            "review": "还行", "want_continue": True,
        })
        kinds = {kind for _key, kind in probe.calls}
        self.assertNotIn("follow_bangumi", kinds, "8 分低于统一关注门槛 9，不应再按旧硬编码 7 追番")
        self.assertIn("like", kinds)


class _TrialProbe:
    def __init__(self, config):
        self.config = dict(config)
        self.write_calls = []

    async def check_cookie(self):
        return True, ""

    async def _get_pool_videos(self):
        return [{"bvid": "BV1", "title": "t", "up_name": "u"}]


class PreviewRuleTests(unittest.IsolatedAsyncioTestCase):
    async def test_预演只算不执行_不扣额不写成功计数(self):
        config = dict(ALL_10, ENABLE_PROACTIVE=True, PROACTIVE_COIN=False)
        probe = _TrialProbe(config)
        out = await run_trial(probe)
        self.assertTrue(out["ok"])
        plan = {item["action"]: item for item in out["plan"]["actions"]}
        self.assertEqual(plan["点赞"]["threshold"], 10)
        self.assertEqual(plan["投币"]["threshold"], 10)
        self.assertFalse(plan["投币"]["enabled"])
        self.assertEqual(probe.write_calls, [], "预演不得执行任何写操作")
        # 同样的配置/评分在预演里只算不执行；allowed 与实际执行口径一致
        for action in ACTIONS:
            dry = _check(action, dict(ALL_10), score=10, scope="bangumi", dry_run=True)
            self.assertTrue(dry.allowed, dry.reason)
            self.assertFalse(dry.execute, "预演即使达标也只能算、不能执行")
            denied = _check(action, dict(ALL_10), score=8, scope="bangumi", dry_run=True)
            self.assertFalse(denied.allowed)
            self.assertFalse(denied.execute)


class SourceContractTests(unittest.TestCase):
    def test_三处流程都调用统一规则(self):
        proactive_src = (ROOT / "core" / "proactive.py").read_text(encoding="utf-8-sig")
        bangumi_src = (ROOT / "core" / "bangumi.py").read_text(encoding="utf-8-sig")
        self.assertGreaterEqual(proactive_src.count('self._action_decision("like"'), 2)
        self.assertGreaterEqual(proactive_src.count('self._action_decision("coin"'), 2)
        self.assertGreaterEqual(proactive_src.count('self._action_decision("favorite"'), 2)
        self.assertGreaterEqual(proactive_src.count('self._action_decision("comment"'), 2)
        self.assertIn('self._action_decision("follow"', proactive_src)
        for action in ACTIONS:
            self.assertIsNotNone(
                re.search(rf'decide_action\(\s*"{re.escape(action)}"', bangumi_src),
                f"bangumi.py 未通过统一规则判定 {action}",
            )
        # 番剧里旧的硬编码阈值判定已移除
        for old in ("score >= 6 and self.config.get(\"PROACTIVE_LIKE\"", "score >= 8 and self.config.get(\"PROACTIVE_COIN\"", "score >= 7 and self.config.get(\"BANGUMI_AUTO_FOLLOW\""):
            self.assertNotIn(old, bangumi_src)

    def test_主动流程仍保留互动失败约束与推荐解耦锚点(self):
        src = (ROOT / "core" / "proactive.py").read_text(encoding="utf-8-sig")
        self.assertIn("if not interaction_failed and", src)
        self.assertIn("owner_recommend_ready = (", src)
        self.assertIn("if owner_recommend_ready:", src)


if __name__ == "__main__":
    unittest.main()
