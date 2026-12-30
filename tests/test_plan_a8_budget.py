"""A8 预算记账边界：推荐独立类型、合并文案一次公开写+一次推荐意图、两种零语义分开、
同分钟多动作并账、公开 @ 纳入公开额度。

用真实 EventRuntime + LayeredRuntime + SQLite（内存计数器）与真实主动观看流程夹具。
"""

import asyncio
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from proactive_harness import FlowBot, patch_archive_dir, patch_fast_random  # noqa: E402

from core.behavior_budget import BehaviorBudget  # noqa: E402
from core.layered_runtime import LayeredRuntime  # noqa: E402
from core.proactive import ProactiveMixin  # noqa: E402
from core.runtime import ActionRequest, EventRuntime  # noqa: E402

PUBLIC_BUCKET = "behavior:proactive_comment:day"
REC_BUCKET = "behavior:proactive_owner_recommend:day"
GLOBAL_MINUTE_BUCKET = "behavior:global:minute"


def _budget(config):
    return BehaviorBudget(lambda key, default=None: config.get(key, default))


def _request(kind, metadata=None):
    return types.SimpleNamespace(kind=kind, metadata=dict(metadata or {}))


def _rules(config, kind, metadata=None):
    at = 1_800_000_000.0
    return {bucket: limit for bucket, _window, limit in _budget(config).rules_for(_request(kind, metadata), at)}


class BudgetRuleBoundaryTests(unittest.TestCase):
    BASE = {
        "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0,
        "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0,
        "PROACTIVE_COMMENT_DAILY_LIMIT": 2,
        "RECOMMEND_OWNER_DAILY_LIMIT": 3,
    }

    def test_推荐私信与QQ不扣评论专项只走推荐类型(self):
        for channel in ("private_message", "qq_private"):
            with self.subTest(channel=channel):
                rules = _rules(dict(self.BASE), "proactive_owner_recommend", {"channel": channel})
                self.assertNotIn(PUBLIC_BUCKET, rules)
                self.assertEqual(rules.get(REC_BUCKET), 3)

    def test_公开at同时计公开额度与推荐意图(self):
        rules = _rules(
            dict(self.BASE), "proactive_owner_recommend",
            {"channel": "comment", "public_write": True, "recommend_intent": True},
        )
        self.assertEqual(rules.get(PUBLIC_BUCKET), 2, "公开 @ 必须占公开评论额度")
        self.assertEqual(rules.get(REC_BUCKET), 3, "公开 @ 仍是一次推荐意图")
        # 普通主动评论只占公开额度，不占推荐额度
        plain = _rules(dict(self.BASE), "proactive_comment")
        self.assertEqual(plain.get(PUBLIC_BUCKET), 2)
        self.assertNotIn(REC_BUCKET, plain)

    def test_合并文案只算一次公开写加一次推荐意图(self):
        rules = _rules(
            dict(self.BASE), "proactive_comment",
            {"public_write": True, "recommend_intent": True, "merged_owner_recommend": True},
        )
        self.assertEqual(rules.get(PUBLIC_BUCKET), 2)
        self.assertEqual(rules.get(REC_BUCKET), 3)
        self.assertEqual(len(rules), 2, "合并文案只有公开写与推荐意图两个专项桶，各记一次")

    def test_评论上限0必有规则_推荐日限0不设桶(self):
        config = dict(self.BASE, PROACTIVE_COMMENT_DAILY_LIMIT=0, RECOMMEND_OWNER_DAILY_LIMIT=0)
        comment_rules = _rules(config, "proactive_comment")
        self.assertIn(PUBLIC_BUCKET, comment_rules, "评论上限 0 = 禁止，必须保留规则让预占失败")
        self.assertEqual(comment_rules[PUBLIC_BUCKET], 0)
        recommend_rules = _rules(config, "proactive_owner_recommend", {"channel": "private_message"})
        self.assertNotIn(REC_BUCKET, recommend_rules, "推荐日限 0 = 不限，不设推荐桶")
        self.assertNotIn(PUBLIC_BUCKET, recommend_rules)
        self.assertEqual(recommend_rules, {})
        at_rules = _rules(config, "proactive_owner_recommend", {"channel": "comment", "public_write": True})
        self.assertEqual(at_rules.get(PUBLIC_BUCKET), 0, "公开 @ 也受公开额度 0=禁止约束")


class _BudgetEnv:
    @classmethod
    async def create(cls, config):
        self = cls()
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-a8-")
        base = {
            "DEDE_USER_ID": "10001",
            "BILI_JCT": "csrf",
            "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0,
            "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0,
        }
        base.update(config)
        self.layered = LayeredRuntime(base, Path(self._tmp.name) / "bot.sqlite3")
        await self.layered.open()
        self.runtime = EventRuntime(observer=self.layered)
        self.calls = []
        return self

    async def send_ok(self):
        self.calls.append("sent")
        return True

    async def execute(self, key, kind, metadata=None):
        return await self.runtime.execute(
            ActionRequest(key=key, kind=kind, target_id="BV1", metadata=dict(metadata or {})),
            self.send_ok,
        )

    async def count(self, bucket):
        value = await self.layered.db.fetch_value(
            "SELECT count FROM counters WHERE bucket=?", (bucket,), 0
        )
        return float(value or 0)

    async def close(self):
        await self.runtime.close()
        await self.layered.close()
        self._tmp.cleanup()


class BudgetLedgerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = await _BudgetEnv.create(
            {"PROACTIVE_COMMENT_DAILY_LIMIT": 2, "RECOMMEND_OWNER_DAILY_LIMIT": 3}
        )

    async def asyncTearDown(self):
        await self.env.close()

    async def test_分开发时每次公开写都过公开预算(self):
        env = self.env
        normal = await env.execute("comment:1", "proactive_comment", {"public_write": True})
        self.assertTrue(normal.success)
        self.assertEqual(await env.count(PUBLIC_BUCKET), 1.0)
        self.assertEqual(await env.count(REC_BUCKET), 0.0, "普通评论不计推荐意图")

        at = await env.execute(
            "owner_comment:1", "proactive_owner_recommend",
            {"channel": "comment", "public_write": True, "recommend_intent": True},
        )
        self.assertTrue(at.success)
        self.assertEqual(await env.count(PUBLIC_BUCKET), 2.0, "公开 @ 也计入公开额度")
        self.assertEqual(await env.count(REC_BUCKET), 1.0)

        blocked = await env.execute(
            "owner_comment:2", "proactive_owner_recommend",
            {"channel": "comment", "public_write": True, "recommend_intent": True},
        )
        self.assertFalse(blocked.success)
        self.assertTrue(blocked.reason.startswith("budget_exhausted:" + PUBLIC_BUCKET), blocked.reason)
        self.assertEqual(len(env.calls), 2, "公开额度用完后不得再发第三次公开写")
        self.assertEqual(await env.count(REC_BUCKET), 1.0, "被拦下的公开 @ 不占推荐额度")

    async def test_推荐私信不占评论专项可独立发送(self):
        env = self.env
        # 先把公开评论额度用满
        for index in range(2):
            outcome = await env.execute(f"comment:{index}", "proactive_comment", {"public_write": True})
            self.assertTrue(outcome.success)
        self.assertEqual(await env.count(PUBLIC_BUCKET), 2.0)
        # 私信推荐仍然可以走自己的推荐类型，不扣也不受公开评论专项限制
        private = await env.execute(
            "owner_private:1", "proactive_owner_recommend",
            {"channel": "private_message", "recommend_intent": True},
        )
        self.assertTrue(private.success)
        self.assertEqual(await env.count(PUBLIC_BUCKET), 2.0, "私信推荐不扣评论专项")
        self.assertEqual(await env.count(REC_BUCKET), 1.0)


class ZeroSemanticsIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_评论上限0禁止公开写_推荐日限0不限私信推荐(self):
        env = await _BudgetEnv.create({"PROACTIVE_COMMENT_DAILY_LIMIT": 0, "RECOMMEND_OWNER_DAILY_LIMIT": 0})
        try:
            for key, kind, meta in (
                ("comment:zero", "proactive_comment", {"public_write": True}),
                ("owner_at:zero", "proactive_owner_recommend", {"channel": "comment", "public_write": True}),
            ):
                with self.subTest(key=key):
                    blocked = await env.execute(key, kind, meta)
                    self.assertFalse(blocked.success)
                    self.assertIn(PUBLIC_BUCKET, blocked.reason)
                    self.assertIn("0/0", blocked.reason)
            self.assertEqual(env.calls, [], "评论上限 0 时任何公开写都不提交")
            self.assertEqual(await env.count(PUBLIC_BUCKET), 0.0)

            for index in range(4):  # 超过默认 3 次：0 必须是不限
                with self.subTest(index=index):
                    sent = await env.execute(
                        f"owner_private:unlimited:{index}", "proactive_owner_recommend",
                        {"channel": "private_message", "recommend_intent": True},
                    )
                    self.assertTrue(sent.success, sent.reason)
            self.assertEqual(len(env.calls), 4)
            self.assertEqual(await env.count(REC_BUCKET), 0.0, "推荐日限 0 不设推荐额度桶")
        finally:
            await env.close()

    async def test_推荐日限非零时照常受限(self):
        env = await _BudgetEnv.create({"PROACTIVE_COMMENT_DAILY_LIMIT": 2, "RECOMMEND_OWNER_DAILY_LIMIT": 1})
        try:
            first = await env.execute(
                "owner_private:1", "proactive_owner_recommend",
                {"channel": "private_message", "recommend_intent": True},
            )
            self.assertTrue(first.success)
            second = await env.execute(
                "owner_private:2", "proactive_owner_recommend",
                {"channel": "private_message", "recommend_intent": True},
            )
            self.assertFalse(second.success)
            self.assertTrue(second.reason.startswith("budget_exhausted:" + REC_BUCKET), second.reason)
            self.assertEqual(len(env.calls), 1)
        finally:
            await env.close()

    def test_can_recommend_owner的零语义是0不限(self):
        class Probe(ProactiveMixin):
            def __init__(self, config):
                self.config = config

        evaluation = {"recommend_owner": True, "recommend_reason": "机关巧妙"}
        unlimited = Probe({
            "ENABLE_OWNER_RECOMMEND": True, "RECOMMEND_OWNER_DELIVERY": "private_message",
            "RECOMMEND_OWNER_MIN_SCORE": 7, "RECOMMEND_OWNER_DAILY_LIMIT": 0,
            "RECOMMEND_OWNER_MIN_GAP_MINUTES": 0,
        })
        self.assertTrue(unlimited._can_recommend_owner(evaluation, 9, 0))
        self.assertTrue(unlimited._can_recommend_owner(evaluation, 9, 99), "推荐日限 0 = 不限")
        limited = Probe({
            "ENABLE_OWNER_RECOMMEND": True, "RECOMMEND_OWNER_DELIVERY": "private_message",
            "RECOMMEND_OWNER_MIN_SCORE": 7, "RECOMMEND_OWNER_DAILY_LIMIT": 1,
            "RECOMMEND_OWNER_MIN_GAP_MINUTES": 0,
        })
        self.assertTrue(limited._can_recommend_owner(evaluation, 9, 0))
        self.assertFalse(limited._can_recommend_owner(evaluation, 9, 1))


class SameMinuteAccountingTests(unittest.IsolatedAsyncioTestCase):
    def test_同分钟不同动作不合并_同一动作跨分钟不重计(self):
        today = datetime.now().strftime("%Y-%m-%d")
        watch_log = [
            {"time": f"{today} 10:00", "bvid": "BV1", "watch_id": "w_a", "actions": ["💬评论"], "comment_rpid": 11},
            {"time": f"{today} 10:00", "bvid": "BV1", "watch_id": "w_b", "actions": ["💬评论"], "comment_rpid": 12},
        ]
        proactive_log = [
            # 同一次动作被发评记录写在另一分钟：按 watch_id 仍只算一条
            {"time": f"{today} 10:01", "bvid": "BV1", "watch_id": "w_a", "comment": "a", "rpid": 11},
            {"time": f"{today} 10:02", "bvid": "BV1", "watch_id": "w_b", "comment": "b", "rpid": 12},
            # 番剧公开评论用独立的动作编号：同分钟也各算各的
            {"time": f"{today} 10:00", "type": "bangumi", "title": "第1话", "comment": "x", "action_key": "bangumi_comment:77", "rpid": 21},
            {"time": f"{today} 10:00", "type": "bangumi", "title": "第1话", "comment": "y", "action_key": "bangumi_comment:78", "rpid": 22},
            # 合并文案只有一条记录，且与 watch_log 共用 watch_id
            {"time": f"{today} 10:03", "bvid": "BV1", "watch_id": "w_merged", "comment": "合并", "rpid": 13},
        ]
        watch_log.append({"time": f"{today} 10:00", "bvid": "BV1", "watch_id": "w_merged", "actions": ["💬评论", "📢评论区推荐给主人"], "comment_rpid": 13})
        count = ProactiveMixin._today_proactive_comment_count(watch_log, proactive_log)
        self.assertEqual(count, 5, "w_a、w_b、两集番剧、合并记录各一条；跨分钟重复不重复计数")
        # 另一个日期的记录不计入今天
        proactive_log.append({"time": "2000-01-01 10:00", "type": "bangumi", "title": "旧", "action_key": "old"})
        self.assertEqual(ProactiveMixin._today_proactive_comment_count(watch_log, proactive_log), 5)

    def test_同分钟多动作在行为预算里逐笔并账(self):
        async def scenario():
            env = await _BudgetEnv.create({
                "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 3,
                "PROACTIVE_DAILY_LIMIT": 0,
            })
            try:
                fixed = 1_800_000_000.0
                outcomes = []
                with patch("core.layered_runtime.now", return_value=fixed):
                    for index in range(4):
                        outcomes.append(await env.execute(
                            f"watch:{index}", "proactive_watch", {"source": "pool"}
                        ))
                self.assertEqual([item.success for item in outcomes], [True, True, True, False])
                self.assertIn("budget_exhausted:" + GLOBAL_MINUTE_BUCKET, outcomes[-1].reason)
                self.assertEqual(len(env.calls), 3, "同一分钟只放行额度内的 3 个动作")
                self.assertEqual(await env.count(GLOBAL_MINUTE_BUCKET), 3.0, "同分钟多次动作逐笔累加")
            finally:
                await env.close()

        asyncio.run(scenario())


class FlowMergeTests(unittest.IsolatedAsyncioTestCase):
    async def _bot(self, **overrides):
        config = {
            "PROACTIVE_FOLLOW_UIDS": ["555"],
            "RECOMMEND_OWNER_DELIVERY": "comment",
            "RECOMMEND_OWNER_MIN_GAP_MINUTES": 0,
            "PROACTIVE_COMMENT_DAILY_LIMIT": 2,
            "RECOMMEND_OWNER_DAILY_LIMIT": 3,
        }
        evaluation = {
            "score": 8.5, "score_reason": "好", "mood": "开心", "review": "不错",
            "comment": "短评", "want_follow": False, "recommend_owner": True,
            "recommend_reason": "机关巧妙", "partition": "手工",
            "preference_signals": [], "search_keywords": [],
        }
        config.update(overrides.pop("config", {}))
        evaluation.update(overrides.pop("evaluation", {}))
        return FlowBot(config, evaluation=evaluation, **overrides)

    async def test_合并文案一次公开写同时记一次公开与一次推荐(self):
        env = await _BudgetEnv.create(
            {"PROACTIVE_COMMENT_DAILY_LIMIT": 2, "RECOMMEND_OWNER_DAILY_LIMIT": 3}
        )
        bot = await self._bot()
        bot.layered_runtime = env.layered
        bot.event_runtime = env.runtime
        try:
            with patch_fast_random(), patch_archive_dir(tempfile.mkdtemp()):
                reason = await bot.run_normal()
            self.assertEqual(reason, "")
            comments = bot.writes_named("comment")
            self.assertEqual(len(comments), 1, "合并文案只产生一次公开写")
            _name, args, kwargs = comments[0]
            text = args[1]
            self.assertIn("榫卯那段讲得明白", text)
            self.assertIn("这个抽屉机关真巧妙", text)
            self.assertTrue(text.startswith("@主人 "), text)
            self.assertEqual(kwargs.get("at_name_to_mid"), {"主人": 9001})
            self.assertEqual(bot.writes_named("private_message"), [])
            entry = bot.watch_entries()[0]
            self.assertIn("💬评论", entry["actions"])
            self.assertIn("📢评论区推荐给主人", entry["actions"])
            self.assertEqual(entry["comment_status"], "accepted")
            self.assertEqual(await env.count(PUBLIC_BUCKET), 1.0, "合并文案只计一次公开写")
            self.assertEqual(await env.count(REC_BUCKET), 1.0, "同一条公开写上的推荐意图只计一次")
            row = await env.layered.db.fetch_one(
                "SELECT state,budget FROM actions WHERE key LIKE 'proactive_comment:%'"
            )
            self.assertEqual(row["state"], "succeeded")
            self.assertIn(PUBLIC_BUCKET, row["budget"])
            self.assertIn(REC_BUCKET, row["budget"])
            self.assertEqual(
                ProactiveMixin._today_proactive_comment_count(bot.watch_entries(), bot.proactive_log()),
                1,
                "观看记录与发评记录共用 watch_id，只算一次公开评论",
            )
        finally:
            await env.close()

    async def test_普通评论未生成时公开at单独走公开额度(self):
        env = await _BudgetEnv.create(
            {"PROACTIVE_COMMENT_DAILY_LIMIT": 1, "RECOMMEND_OWNER_DAILY_LIMIT": 3}
        )
        bot = await self._bot(public_comment="")
        bot.layered_runtime = env.layered
        bot.event_runtime = env.runtime
        try:
            with patch_fast_random(), patch_archive_dir(tempfile.mkdtemp()):
                await bot.run_normal()
            comments = bot.writes_named("comment")
            self.assertEqual(len(comments), 1)
            self.assertEqual(comments[0][1][1], "@主人 这个抽屉机关真巧妙")
            entry = bot.watch_entries()[0]
            self.assertEqual(entry["actions"], ["👍点赞", "⭐收藏", "📢评论区推荐给主人"])
            self.assertNotIn("💬评论", entry["actions"])
            self.assertEqual(await env.count(PUBLIC_BUCKET), 1.0, "公开 @ 也占公开额度")
            self.assertEqual(await env.count(REC_BUCKET), 1.0)
            self.assertEqual(
                ProactiveMixin._today_proactive_comment_count(bot.watch_entries(), bot.proactive_log()),
                1,
            )
        finally:
            await env.close()

    async def test_公开评论为0时普通评论与公开at都不发_私信推荐仍可发(self):
        env = await _BudgetEnv.create(
            {"PROACTIVE_COMMENT_DAILY_LIMIT": 0, "RECOMMEND_OWNER_DAILY_LIMIT": 0}
        )
        bot = await self._bot(config={"RECOMMEND_OWNER_DELIVERY": "bili_private_and_qq"})
        bot.layered_runtime = env.layered
        bot.event_runtime = env.runtime
        try:
            with patch_fast_random(), patch_archive_dir(tempfile.mkdtemp()):
                await bot.run_normal()
            self.assertEqual(bot.writes_named("comment"), [])
            self.assertEqual(len(bot.writes_named("private_message")), 1, "推荐私信不受评论上限 0 影响")
            self.assertEqual(len(bot.writes_named("qq_recommend")), 1, "推荐日限 0 = 不限")
            self.assertEqual(await env.count(PUBLIC_BUCKET), 0.0)
            self.assertEqual(await env.count(REC_BUCKET), 0.0)
        finally:
            await env.close()

    async def test_公开at为0时只发私信推荐(self):
        env = await _BudgetEnv.create(
            {"PROACTIVE_COMMENT_DAILY_LIMIT": 0, "RECOMMEND_OWNER_DAILY_LIMIT": 3}
        )
        bot = await self._bot(config={"RECOMMEND_OWNER_DELIVERY": "all"})
        bot.layered_runtime = env.layered
        bot.event_runtime = env.runtime
        try:
            with patch_fast_random(), patch_archive_dir(tempfile.mkdtemp()):
                await bot.run_normal()
            self.assertEqual(bot.writes_named("comment"), [], "评论上限 0 时公开 @ 也不得发送")
            self.assertEqual(len(bot.writes_named("private_message")), 1)
            self.assertEqual(len(bot.writes_named("qq_recommend")), 1)
            self.assertEqual(await env.count(PUBLIC_BUCKET), 0.0)
            self.assertEqual(await env.count(REC_BUCKET), 2.0, "私信与 QQ 各一次推荐意图")
            entry = bot.watch_entries()[0]
            self.assertNotIn("📢评论区推荐给主人", entry["actions"])
            self.assertIn("✉️私信推荐给主人", entry["actions"])
        finally:
            await env.close()


if __name__ == "__main__":
    unittest.main()
