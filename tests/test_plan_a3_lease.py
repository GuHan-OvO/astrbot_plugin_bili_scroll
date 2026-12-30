"""A3 一次观看一个执行者：条件领取租约、三入口并发、分P独立、整稿动作防重、
分析与评价失败的退额边界、取消/崩溃/重启/跨日对账。
"""

import asyncio
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from proactive_harness import VIDEO, FlowBot, patch_archive_dir, patch_fast_random  # noqa: E402

from core import trial  # noqa: E402
from core.behavior_budget import BehaviorBudget  # noqa: E402
from core.layered_runtime import LayeredRuntime  # noqa: E402

WATCH_BUCKET = "behavior:proactive_watch:day"
SCOPE = "10001|BV1test00001|p1"
BV = "BV1test00001"

BASE_LAYERED = {
    "DEDE_USER_ID": "10001",
    "BILI_JCT": "csrf",
    "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0,
    "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0,
    "AUTONOMOUS_REPLY_DAILY_LIMIT": 0,
    "AUTONOMOUS_PRIVATE_DAILY_LIMIT": 0,
    "BEHAVIOR_BUDGET_ENABLED": True,
}


def _normal_config(**extra):
    config = {
        "PROACTIVE_FOLLOW_UIDS": ["555"],
        "ENABLE_OWNER_RECOMMEND": False,
        "PROACTIVE_COIN": False,
    }
    config.update(extra)
    return config


def _high_eval(**extra):
    evaluation = {
        "score": 9.0, "score_reason": "榫卯讲得清楚", "mood": "开心",
        "review": "机关很巧", "comment": "这个抽屉机关真巧妙",
        "want_follow": False, "recommend_owner": False, "recommend_reason": "",
        "partition": "手工", "preference_signals": [], "search_keywords": [],
    }
    evaluation.update(extra)
    return evaluation


class LeaseTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-a3-")
        self.db_path = Path(self._tmp.name) / "bot.sqlite3"
        self.layered = None
        self.bots = []

    async def asyncTearDown(self):
        for bot in self.bots:
            try:
                await bot.event_runtime.close()
            except Exception:
                pass
        if self.layered is not None:
            try:
                await self.layered.close()
            except Exception:
                pass
        self._tmp.cleanup()

    async def _open_with(self, extra=None):
        if self.layered is not None and getattr(self.layered, "is_open", False):
            await self.layered.close()
        config = dict(BASE_LAYERED)
        config.update(extra or {})
        self.layered = LayeredRuntime(config, self.db_path)
        await self.layered.open()
        return self.layered

    def _bot(self, **kwargs):
        config = kwargs.pop("config", {})
        layered = self.layered
        bot = FlowBot(config, layered=layered, **kwargs)
        self.bots.append(bot)
        return bot

    def _patches(self):
        return patch_archive_dir(Path(self._tmp.name) / "no-archive")

    async def _counter(self, bucket=WATCH_BUCKET):
        value = await self.layered.db.fetch_value(
            "SELECT COALESCE(SUM(count),0) FROM counters WHERE bucket=?", (bucket,), 0
        )
        return float(value or 0)

    async def _lease(self, scope=SCOPE):
        return await self.layered.db.fetch_one(
            "SELECT * FROM watch_leases WHERE scope_key=?", (scope,)
        )

    async def _counters_by_window(self, bucket=WATCH_BUCKET):
        rows = await self.layered.db.fetch_all(
            "SELECT window_key,count FROM counters WHERE bucket=? ORDER BY window_key", (bucket,)
        )
        return {str(row["window_key"]): float(row["count"]) for row in rows}


class ThreeEntryConcurrencyTests(LeaseTestBase):
    async def test_普通特关QQ三入口并发_分析评价记录各1评论不超过1扣1份(self):
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 5, "PROACTIVE_COMMENT_DAILY_LIMIT": 2})
        bot = self._bot(
            config=_normal_config(PROACTIVE_DAILY_LIMIT=5, PROACTIVE_COMMENT_DAILY_LIMIT=2),
            video=dict(VIDEO),
            evaluation=_high_eval(),
            analysis_delay=0.08,
        )
        with patch_fast_random(), self._patches():
            normal = asyncio.create_task(bot.run_normal(request_id="req_normal"))
            special = asyncio.create_task(bot.run_special())
            qq = asyncio.create_task(
                bot._watch_video_and_save_memory(BV, memory_source="qq_share")
            )
            normal_result, special_result, qq_result = await asyncio.gather(
                normal, special, qq, return_exceptions=True
            )
            errors = [r for r in (normal_result, special_result, qq_result) if isinstance(r, Exception)]
            if errors:
                raise errors[0]

        self.assertEqual(normal_result, "")
        self.assertIsNone(special_result)
        self.assertEqual(bot.analysis_calls, 1, "三入口并发只能真实分析一次")
        self.assertEqual(bot.eval_calls, 1, "只能评价一次")
        entries = bot.watch_entries()
        self.assertEqual(len(entries), 1, "只能写一条 watch_log")
        entry = entries[0]
        self.assertTrue(entry["watch_id"].startswith("w_"))
        self.assertIn("👍点赞", entry["actions"])
        self.assertIn("💬评论", entry["actions"])
        self.assertEqual(len(bot.writes_named("comment")), 1, "同一次观看最多一条公开评论")
        self.assertEqual(bot.comment_gen_calls, 1)
        self.assertEqual(await self._counter(WATCH_BUCKET), 1.0, "扣 1 份观看额")
        row = await self._lease()
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["watch_id"], entry["watch_id"])
        self.assertNotEqual(row["budget"], "[]")
        comment_row = await self.layered.db.fetch_one(
            "SELECT digest FROM actions WHERE kind='proactive_comment'"
        )
        digest = json.loads(comment_row["digest"])
        self.assertEqual(digest.get("watch_id"), entry["watch_id"], "对外动作以 watch_id 关联")
        self.assertEqual(digest.get("attempt_id"), entry["attempt_id"], "对外动作以 attempt_id 关联")
        self.assertTrue(qq_result["ok"], qq_result)
        self.assertTrue(qq_result["from_cache"], "后到者复用结果，不重新分析")
        self.assertTrue(qq_result["reused"])
        self.assertEqual(qq_result["watch_id"], entry["watch_id"])
        # 后到者确实等过赢家，且没有自己再写一条观看记录
        self.assertEqual(bot.comment_gen_calls, 1)
        self.assertEqual(len(bot.writes_named("comment")), 1)


class FailureBoundaryTests(LeaseTestBase):
    async def test_分析失败只退一次并释放领取_重试成功无成功但未看残留(self):
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 2})
        day_key, _ = BehaviorBudget.window_keys(time.time())
        await self.layered.db.execute(
            "INSERT INTO counters(bucket,window_key,count,updated_at) VALUES(?,?,?,?)",
            (WATCH_BUCKET, day_key, 1.0, time.time()),
        )
        bot = self._bot(config=_normal_config(PROACTIVE_DAILY_LIMIT=2), evaluation=_high_eval())
        bot.analysis_fails = True
        with patch_fast_random(), self._patches():
            await bot.run_normal(request_id="req_fail")
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(bot.eval_calls, 0)
        self.assertEqual(bot.watch_entries(), [], "分析失败不写观看记录")
        self.assertEqual(bot.write_calls, [], "分析失败不得互动")
        self.assertEqual(await self._counter(), 1.0, "预占后只退回试一次（2→1）")
        row = await self._lease()
        self.assertEqual(row["state"], "released")
        self.assertEqual(row["budget"], "[]")
        failed_watch_id = row["watch_id"]
        succeeded_actions = await self.layered.db.fetch_all(
            "SELECT key FROM actions WHERE kind='proactive_watch' AND state='succeeded'"
        )
        self.assertEqual(succeeded_actions, [], "不得留下「成功但未看」的预约")
        self.assertFalse(
            any(str(rec.request.key).startswith("proactive_watch:") for rec in bot.event_runtime._actions.values()),
            "内存运行时也不得残留成功预约",
        )
        # 重复退款不会多退
        await bot._refund_proactive_watch(BV, "repeat-refund")
        self.assertEqual(await self._counter(), 1.0)

        # 同键新一次尝试：拿到新的 watch_id，成功且只扣 1 份
        bot.analysis_fails = False
        with patch_fast_random(), self._patches():
            await bot.run_normal(request_id="req_retry")
        self.assertEqual(bot.analysis_calls, 2)
        self.assertEqual(bot.eval_calls, 1)
        entries = bot.watch_entries()
        self.assertEqual(len(entries), 1)
        row = await self._lease()
        self.assertEqual(row["state"], "done")
        self.assertNotEqual(row["watch_id"], failed_watch_id, "重试是新一次观看，新 watch_id")
        self.assertEqual(row["watch_id"], entries[0]["watch_id"])
        self.assertEqual(await self._counter(), 2.0)

    async def test_评价失败不退款不评论不分享_可补评且不追补(self):
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 1})
        bot = self._bot(
            config=_normal_config(
                PROACTIVE_DAILY_LIMIT=1, PROACTIVE_COIN=True, RECOMMEND_OWNER_DELIVERY="all",
                ENABLE_OWNER_RECOMMEND=True, OWNER_BILI_NAME="主人", OWNER_MID="9001",
            ),
            evaluation=_high_eval(want_follow=True, recommend_owner=True, recommend_reason="机关巧妙"),
            video=dict(VIDEO),
        )
        bot.eval_fails = True
        with patch_fast_random(), self._patches():
            await bot.run_normal(request_id="req_eval_fail")
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(bot.eval_calls, 1)
        self.assertEqual(bot.write_calls, [], "评价失败后不点赞/不评论/不分享/不投币")
        entries = bot.watch_entries()
        self.assertEqual(len(entries), 1)
        failed = entries[0]
        watch_id = failed["watch_id"]
        original_time = failed["time"]
        self.assertEqual(failed["evaluation_status"], "failed")
        self.assertTrue(failed["content_analyzed"])
        self.assertTrue(failed["content_summary"])
        self.assertEqual(await self._counter(), 1.0, "取得有效内容后评分失败不退当日消耗")
        row = await self._lease()
        self.assertEqual(row["state"], "pending_evaluation")
        self.assertNotEqual(row["budget"], "[]")
        from core.config import VIDEO_MEMORY_FILE
        cached = bot.files[VIDEO_MEMORY_FILE][BV]
        self.assertIsNone(cached["score"])
        self.assertEqual(cached["evaluation_status"], "failed")
        self.assertEqual(cached["watch_id"], watch_id)

        # 同一天再次自动选中同一观看：不得重新分析/评价/追补互动
        bot.eval_fails = False
        with patch_fast_random(), self._patches():
            await bot.run_normal(request_id="req_again")
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(bot.eval_calls, 1)
        self.assertEqual(bot.write_calls, [])
        self.assertEqual(len(bot.watch_entries()), 1)
        self.assertEqual(await self._counter(), 1.0)

        # 补评：沿用原 watch_id / 原时间 / 原依据，不重下不追补互动/分享
        bot.evaluation = _high_eval(score=7.9, want_follow=False, recommend_owner=False)
        with patch_fast_random(), self._patches():
            outcome = await trial._reevaluate_watch(bot, watch_id)
        self.assertTrue(outcome["ok"], outcome)
        self.assertTrue(outcome["folded"])
        self.assertEqual(bot.analysis_calls, 1, "补评不重下不重析")
        self.assertEqual(bot.write_calls, [], "补评不追补互动/分享")
        entries = bot.watch_entries()
        self.assertEqual(len(entries), 1)
        after = entries[0]
        self.assertEqual(after["watch_id"], watch_id)
        self.assertEqual(after["time"], original_time)
        self.assertEqual(after["score"], 7.9)
        self.assertEqual(after["evaluation_status"], "")
        self.assertEqual(await self._counter(), 1.0)
        self.assertEqual((await self._lease())["state"], "pending_evaluation")


class PartAndWholeVideoActionTests(LeaseTestBase):
    async def test_同BV不同P各自成一次观看_整稿投币点赞收藏只一次(self):
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 5, "PROACTIVE_COMMENT_DAILY_LIMIT": 2})
        shared = _normal_config(
            PROACTIVE_DAILY_LIMIT=5, PROACTIVE_COMMENT_DAILY_LIMIT=2,
            PROACTIVE_COIN=True, RECOMMEND_OWNER_DELIVERY="off",
        )
        bot1 = self._bot(config=shared, video=dict(VIDEO, part=1), evaluation=_high_eval(), analysis_delay=0.03)
        bot2 = self._bot(config=shared, video=dict(VIDEO, part=2), evaluation=_high_eval(), analysis_delay=0.03)
        with patch_fast_random(), self._patches():
            results = await asyncio.gather(
                bot1.run_normal(request_id="req_p1"),
                bot2.run_normal(request_id="req_p2"),
                return_exceptions=True,
            )
        errors = [r for r in results if isinstance(r, Exception)]
        if errors:
            raise errors[0]
        self.assertEqual(bot1.analysis_calls + bot2.analysis_calls, 2, "同 BV 不同 P 各自成一次观看")
        self.assertEqual(bot1.eval_calls + bot2.eval_calls, 2)
        entries = bot1.watch_entries() + bot2.watch_entries()
        self.assertEqual(len(entries), 2)
        self.assertEqual({entry["part"] for entry in entries}, {1, 2})
        self.assertEqual(len({entry["watch_id"] for entry in entries}), 2)
        row1 = await self._lease("10001|BV1test00001|p1")
        row2 = await self._lease("10001|BV1test00001|p2")
        self.assertEqual((row1["state"], row2["state"]), ("done", "done"))
        self.assertNotEqual(row1["watch_id"], row2["watch_id"])
        self.assertEqual(await self._counter(), 2.0, "两次观看各扣一份观看额")
        # 整稿动作：两次观看只真正投币/点赞/收藏各一次；评论按观看各一条（同一次观看最多一条）
        self.assertEqual(len(bot1.writes_named("coin")) + len(bot2.writes_named("coin")), 1)
        self.assertEqual(len(bot1.writes_named("like")) + len(bot2.writes_named("like")), 1)
        self.assertEqual(len(bot1.writes_named("favorite")) + len(bot2.writes_named("favorite")), 1)
        self.assertEqual(len(bot1.writes_named("comment")) + len(bot2.writes_named("comment")), 2)
        coin_rows = await self.layered.db.fetch_all(
            "SELECT key,state FROM actions WHERE kind='coin'"
        )
        self.assertEqual(len(coin_rows), 1)
        self.assertEqual(coin_rows[0]["state"], "succeeded")
        coin_key = coin_rows[0]["key"]
        day = datetime.now().strftime("%Y-%m-%d")
        self.assertEqual(coin_key, f"proactive_coin:10001:{BV}:{day}", "整稿动作键 = 账号+稿件+动作+有效期")
        comment_rows = await self.layered.db.fetch_all(
            "SELECT key FROM actions WHERE kind='proactive_comment'"
        )
        self.assertEqual(len(comment_rows), 2, "评论键按 watch_id，不同观看各自最多一条")
        self.assertTrue(all(row["key"].startswith("proactive_comment:w_") for row in comment_rows))


class RestartAndReconciliationTests(LeaseTestBase):
    async def test_领取后取消保留占额_不自动重跑_重启仍对账一致(self):
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 1})
        bot = self._bot(config=_normal_config(PROACTIVE_DAILY_LIMIT=1), evaluation=_high_eval())
        gate = asyncio.Event()
        bot.analysis_waiter = lambda: gate.wait()
        bot.analysis_started = asyncio.Event()
        with patch_fast_random(), self._patches():
            task = asyncio.create_task(bot.run_normal(request_id="req_cancel"))
            await asyncio.wait_for(bot.analysis_started.wait(), 2)
            self.assertEqual(await self._counter(), 1.0, "领取时已与预算同事务扣减")
            self.assertEqual((await self._lease())["state"], "active")
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        row = await self._lease()
        self.assertEqual(row["state"], "unknown", "取消属于结果未知")
        self.assertNotEqual(row["budget"], "[]")
        self.assertEqual(await self._counter(), 1.0, "结果未知保留占额")
        self.assertEqual(bot.watch_entries(), [])
        self.assertEqual(bot.eval_calls, 0)
        # 不自动重跑
        bot.analysis_waiter = None
        bot.analysis_started = None
        with patch_fast_random(), self._patches():
            await bot.run_normal(request_id="req_after_cancel")
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(await self._counter(), 1.0)
        # 重启后仍保留占额且不自动重跑
        await bot.event_runtime.close()
        await self.layered.close()
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 1})
        row = await self._lease()
        self.assertEqual(row["state"], "unknown")
        self.assertEqual(await self._counter(), 1.0)
        bot2 = self._bot(config=_normal_config(PROACTIVE_DAILY_LIMIT=1), evaluation=_high_eval())
        with patch_fast_random(), self._patches():
            await bot2.run_normal(request_id="req_restart")
        self.assertEqual(bot2.analysis_calls, 0)
        qq = await bot2._watch_video_and_save_memory(BV, memory_source="qq_share")
        self.assertFalse(qq["ok"])
        self.assertTrue(qq.get("unknown"))
        self.assertEqual(bot2.analysis_calls, 0)
        self.assertEqual(await self._counter(), 1.0)

    async def test_进程崩溃_active重启转unknown保留占额不自动重跑(self):
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 1})
        crash_bv = "BVcrash00001"
        bot = self._bot(config=_normal_config(PROACTIVE_DAILY_LIMIT=1), video=dict(VIDEO, bvid=crash_bv))
        claim = await bot._reserve_proactive_watch(crash_bv, "pool", part=1, account="10001")
        self.assertTrue(claim.success)
        self.assertEqual(await self._counter(), 1.0)
        self.assertEqual((await self._lease(f"10001|{crash_bv}|p1"))["state"], "active")
        # 模拟进程中断：不落定租约、丢弃内存持有者
        await bot.event_runtime.close()
        await self.layered.close()
        bot._watch_lease_manager = None  # 新进程没有内存里的持有者
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 1})
        row = await self._lease(f"10001|{crash_bv}|p1")
        self.assertEqual(row["state"], "unknown")
        self.assertEqual(row["detail"], "restart_during_watch")
        self.assertNotEqual(row["budget"], "[]")
        self.assertEqual(await self._counter(), 1.0, "重启对账保留占额")

        bot2 = self._bot(
            config=_normal_config(PROACTIVE_DAILY_LIMIT=1), video=dict(VIDEO, bvid=crash_bv), evaluation=_high_eval()
        )
        with patch_fast_random(), self._patches():
            await bot2.run_normal(request_id="req_after_crash")
        self.assertEqual(bot2.analysis_calls, 0, "未知结果不得自动重跑")
        qq = await bot2._watch_video_and_save_memory(crash_bv, memory_source="qq_share")
        self.assertFalse(qq["ok"])
        self.assertTrue(qq.get("unknown"))
        self.assertEqual(bot2.analysis_calls, 0)
        self.assertEqual(await self._counter(), 1.0)

    async def test_退款后重启计数一致且可重试(self):
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 1})
        bot = self._bot(config=_normal_config(PROACTIVE_DAILY_LIMIT=1), evaluation=_high_eval())
        bot.analysis_fails = True
        with patch_fast_random(), self._patches():
            await bot.run_normal(request_id="req_fail")
        self.assertEqual(await self._counter(), 0.0)
        self.assertEqual((await self._lease())["state"], "released")
        await bot.event_runtime.close()
        await self.layered.close()
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 1})
        row = await self._lease()
        self.assertEqual(row["state"], "released", "重启不应把已退款租约算成成功")
        self.assertEqual(row["budget"], "[]")
        self.assertEqual(await self._counter(), 0.0)
        bot2 = self._bot(config=_normal_config(PROACTIVE_DAILY_LIMIT=1), evaluation=_high_eval())
        with patch_fast_random(), self._patches():
            await bot2.run_normal(request_id="req_retry_after_restart")
        self.assertEqual(bot2.analysis_calls, 1)
        self.assertEqual(len(bot2.watch_entries()), 1)
        self.assertEqual(await self._counter(), 1.0)
        self.assertEqual((await self._lease())["state"], "done")

    async def test_跨日重放_预算按日分桶_整稿动作键含日期_已完成观看不重跑(self):
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 5})
        config = _normal_config(PROACTIVE_DAILY_LIMIT=5, PROACTIVE_COIN=True)
        bot = self._bot(config=config, video=dict(VIDEO), evaluation=_high_eval())
        with patch_fast_random(), self._patches():
            await bot.run_normal(request_id="req_day1")
        self.assertEqual(len(bot.watch_entries()), 1)
        done_row = await self._lease()
        self.assertEqual(done_row["state"], "done")
        budget = json.loads(done_row["budget"])
        self.assertEqual(len(budget), 1)
        today_key = budget[0]["window_key"]
        self.assertEqual(await self._counter(), 1.0)
        # 整稿动作键包含有效期（日期）：隔日可重新执行，同一天不重复
        self.assertNotEqual(
            bot._whole_video_action_key("coin", "10001", BV, day_key="2026-12-30"),
            bot._whole_video_action_key("coin", "10001", BV, day_key="2026-12-31"),
        )
        self.assertEqual(
            bot._whole_video_action_key("coin", "10001", BV),
            f"proactive_coin:10001:{BV}:{datetime.now().strftime('%Y-%m-%d')}",
        )
        # 重启（同日）：已完成观看不自动重跑、不重复扣额
        await bot.event_runtime.close()
        await self.layered.close()
        await self._open_with({"PROACTIVE_DAILY_LIMIT": 5})
        bot2 = self._bot(config=config, video=dict(VIDEO), evaluation=_high_eval())
        with patch_fast_random(), self._patches():
            await bot2.run_normal(request_id="req_replay")
        self.assertEqual(bot2.analysis_calls, 0)
        self.assertEqual(await self._counter(), 1.0)
        # 新的一天：预算窗口换成新桶，昨日占额不计入今日
        tomorrow = time.time() + 86400
        with patch("core.storage.db.now", return_value=tomorrow):
            claim = await bot2._reserve_proactive_watch("BVother00002", "pool", part=1, account="10001")
        self.assertTrue(claim.success, claim.reason)
        by_window = await self._counters_by_window()
        self.assertEqual(len(by_window), 2)
        self.assertEqual(by_window[today_key], 1.0, "昨日占额保持不变")
        other_keys = [key for key in by_window if key != today_key]
        self.assertEqual(by_window[other_keys[0]], 1.0, "跨日后新一天重新计额")
        self.assertNotEqual(other_keys[0], today_key)

    async def test_旧口径退款同步运行时内存与SQLite状态(self):
        from core.runtime import ActionRequest, ActionState, _ActionRecord

        await self._open_with({"PROACTIVE_DAILY_LIMIT": 1})
        legacy_bv = "BVlegacy0001"
        legacy_key = f"proactive_watch:{legacy_bv}"
        day_key, _ = BehaviorBudget.window_keys(time.time())
        reservation = [{"bucket": WATCH_BUCKET, "window_key": day_key, "amount": 1}]
        await self.layered.db.execute(
            "INSERT INTO counters(bucket,window_key,count,updated_at) VALUES(?,?,?,?)",
            (WATCH_BUCKET, day_key, 1.0, time.time()),
        )
        await self.layered.db.execute(
            "INSERT INTO actions(key,kind,target_id,state,budget,attempts,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (legacy_key, "proactive_watch", legacy_bv, "succeeded", json.dumps(reservation), 1, 0.0, 0.0),
        )
        bot = self._bot(config=_normal_config(PROACTIVE_DAILY_LIMIT=1))
        request = ActionRequest(key=legacy_key, kind="proactive_watch", target_id=legacy_bv)
        bot.event_runtime._actions[legacy_key] = _ActionRecord(
            request=request, state=ActionState.SUCCEEDED, value=True
        )
        refunded = await bot._refund_proactive_watch(legacy_bv, "analysis_failed")
        self.assertTrue(refunded)
        self.assertEqual(await self._counter(), 0.0, "SQLite 计数退回")
        row = await self.layered.db.fetch_one("SELECT state,budget FROM actions WHERE key=?", (legacy_key,))
        self.assertEqual((row["state"], row["budget"]), ("failed", "[]"))
        memory = bot.event_runtime._actions[legacy_key]
        self.assertEqual(memory.state, ActionState.FAILED, "内存记录也同步为 failed，不再看起来像成功")
        self.assertIsNone(memory.value)
        # 同键重试不再因为内存仍是成功而返回 duplicate=True
        retried = await bot.event_runtime.execute(
            ActionRequest(key=legacy_key, kind="proactive_watch", target_id=legacy_bv),
            lambda: True,
        )
        self.assertTrue(retried.success)
        self.assertFalse(retried.duplicate)
        self.assertEqual(retried.state, "succeeded")
        row = await self.layered.db.fetch_one("SELECT state FROM actions WHERE key=?", (legacy_key,))
        self.assertEqual(row["state"], "succeeded")
        self.assertEqual(await self._counter(), 1.0)


if __name__ == "__main__":
    unittest.main()
