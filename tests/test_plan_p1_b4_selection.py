"""B4 选片与等待回归：关注候选按缺口限量获取 + 跨轮冷却 + 领取前只读预检。

覆盖：
- 零关注配额时特关/动态流/关注列表零查询；动态流一页够用时不逐个查普通 UP；
- 稀疏时普通关注最多补查 min(8, 2×缺口+1) 人，只在两次查询之间节流（3 人 2 次）；
- 看完最后一条/候选耗尽立即结束，不再固定 sleep 30–120/30–90 秒；
- 冷却账本跨轮生效（普通轮与特关轮共用、绝对时间跨日不被清零）；
- 手动触发不读不写冷却、不被误挡；
- 领取协议：只读预检（不占额不写行）→ 等待 → 重查 → A3 原子领取；
  等待中被取消不占额不记成功；等待后已被别人看完则放弃；仍可领取时原子领取成功。
"""

from __future__ import annotations

import asyncio
import copy
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from proactive_harness import FlowBot, patch_archive_dir  # noqa: E402

import core.proactive as proactive_module  # noqa: E402
from core.identity import watch_scope_key  # noqa: E402
from core.layered_runtime import LayeredRuntime  # noqa: E402
from core.watch_lease import DONE as LEASE_DONE, get_watch_lease_manager  # noqa: E402

WATCH_BUCKET = "behavior:proactive_watch:day"
ACCOUNT = "10001"


def _today_noon_ts():
    now = datetime.now()
    return int(now.replace(hour=12, minute=0, second=0, microsecond=0).timestamp())


def _make_video(bvid, mid, *, pubdate=0, title=None):
    return {
        "bvid": bvid,
        "title": title or f"视频{bvid}",
        "up_name": f"UP{mid}",
        "up_mid": str(mid),
        "oid": 4000 + int(str(mid)[-3:]) if str(mid)[-3:].isdigit() else 4000,
        "pubdate": pubdate,
        "pic": "",
        "tname": "手工",
    }


def _feed_item(bvid, mid, **extra):
    item = {
        "dynamic_id": f"dyn-{bvid}",
        "up_name": f"UP{mid}",
        "up_mid": str(mid),
        "type": "DYNAMIC_TYPE_AV",
        "major_type": "MAJOR_TYPE_ARCHIVE",
        "text": "",
        "video_title": f"动态投稿{bvid}",
        "video_bvid": bvid,
        "live_title": "",
        "pub_time": "刚刚",
    }
    item.update(extra)
    return item


@contextmanager
def _capture_follow_sleeps(sink):
    """只截获关注补查之间 0.5–1.5 秒的节流等待，其它 asyncio.sleep 原样放行。"""
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *args, **kwargs):
        if isinstance(delay, (int, float)) and not isinstance(delay, bool) and 0.5 <= float(delay) <= 1.5:
            sink.append(float(delay))
            return None
        return await real_sleep(delay, *args, **kwargs)

    with patch.object(proactive_module.asyncio, "sleep", fake_sleep):
        yield


class ClockFlowBot(FlowBot):
    """FlowBot + 假冷却时钟 + 可观测的关注/动态流替身。"""

    def __init__(self, config=None, *, feed_items=None, followings=None, **kwargs):
        super().__init__(config, **kwargs)
        self.clock = [1_900_000_000.0]
        self.watch_sleeps = []
        self.watch_sleep_hook = None
        self.up_queries = []
        self.feed_calls = []
        self.feed_items = list(feed_items or [])
        self.followings = list(followings or [])
        self.following_calls = 0

    def _watch_now(self):
        return self.clock[0]

    async def _sleep_watch_interval(self, seconds):
        seconds = float(seconds)
        self.watch_sleeps.append(round(seconds, 3))
        self.clock[0] += seconds
        hook = self.watch_sleep_hook
        if hook is not None:
            result = hook(seconds)
            if asyncio.iscoroutine(result):
                await result

    async def _get_up_latest_video(self, mid):
        self.up_queries.append(str(mid))
        return await super()._get_up_latest_video(mid)

    async def get_followings(self, mid=None):
        self.following_calls += 1
        return list(self.followings)

    async def get_following_updates(self, limit=20):
        self.feed_calls.append(limit)
        return copy.deepcopy(self.feed_items)


def _auto_config(**extra):
    config = {
        "ENABLE_OWNER_RECOMMEND": False,
        "PROACTIVE_COIN": False,
        "PROACTIVE_DAILY_LIMIT": 10,
        "PROACTIVE_VIDEO_COUNT": 1,
        "PROACTIVE_FOLLOW_UIDS": [],
    }
    config.update(extra)
    return config


class FollowSelectionUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_零关注配额不做任何关注侧请求也不等待(self):
        bot = ClockFlowBot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["555"]),
            up_videos={"555": _make_video("BVspecial555", "555", pubdate=_today_noon_ts())},
            feed_items=[_feed_item("BVfeed000001", "777")],
            followings=["801", "802"],
        )
        candidates = await bot._follow_candidates(
            6, {"fav": 0, "follow": 0, "search": 0, "pool": 0}, set()
        )
        self.assertEqual(candidates, [])
        self.assertEqual(bot.up_queries, [], "零配额不得查询特关或普通 UP 最新投稿")
        self.assertEqual(bot.feed_calls, [], "零配额不得拉动态流")
        self.assertEqual(bot.following_calls, 0, "零配额不得取关注列表")

    async def test_自动轮零关注配额时仍零关注侧查询(self):
        day = datetime.now().strftime("%Y-%m-%d")
        seeded = {
            "time": f"{day} 08:00", "bvid": "BValready0001", "title": "今天已看的关注",
            "up_name": "UP", "score": 8.0, "comment": "不错", "source": "special_follow",
            "actions": [],
        }
        bot = ClockFlowBot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["555"], PROACTIVE_VIDEO_COUNT=1),
            watch_log=[seeded],
            up_videos={"555": _make_video("BVspecial555", "555", pubdate=_today_noon_ts())},
            feed_items=[_feed_item("BVfeed000001", "777")],
            followings=["801", "802"],
        )
        # 今天已看过 1 条关注 → 本轮唯一的观看额轮到 search，关注配额为 0。
        with patch.object(proactive_module.random, "randint", return_value=40):
            result = await bot._run_proactive_inner(request_id="req_zero_follow_quota")
        self.assertEqual(result, "")
        self.assertEqual(bot.up_queries, [])
        self.assertEqual(bot.feed_calls, [])
        self.assertEqual(bot.following_calls, 0)
        self.assertEqual(bot.analysis_calls, 0)
        self.assertEqual(bot.watch_sleeps, [])
        self.assertEqual(len(bot.watch_entries()), 1, "只多出预置的那条历史")

    async def test_动态流一页够用时不逐个查UP且字段统一(self):
        today_ts = _today_noon_ts()
        watched = {"BVwatched001"}
        bot = ClockFlowBot(
            _auto_config(),
            up_videos={"801": _make_video("BVtoday00001", "801", pubdate=today_ts)},
            followings=[str(800 + i) for i in range(1, 15)],
            feed_items=[
                {"dynamic_id": "d-text", "up_mid": "1", "text": "纯图文"},
                "not-a-dict",
                _feed_item("", "9", text="直播或专栏"),
                _feed_item("BVwatched001", "777"),
                _feed_item("BVfeed000001", "777", dynamic_id="d1", video_title="动态投稿"),
                _feed_item("BVfeed000001", "777", dynamic_id="d1-dup"),
                _feed_item("BVold0000001", "778", pubdate=today_ts - 86400 * 2),
            ],
        )
        candidates = await bot._follow_candidates(
            6, {"fav": 0, "follow": 1, "search": 0, "pool": 0}, watched
        )
        self.assertEqual([c["bvid"] for c in candidates], ["BVfeed000001"])
        item = candidates[0]
        self.assertEqual(item["_source"], "follow")
        self.assertEqual(item["_source_detail"], "following")
        self.assertEqual(item["title"], "动态投稿")
        self.assertEqual(item["up_name"], "UP777")
        self.assertEqual(item["up_mid"], "777")
        self.assertIsInstance(item["pubdate"], int)
        self.assertEqual(item["dynamic_id"], "d1")
        self.assertEqual(bot.feed_calls, [20], "动态流只取一页（20 条）")
        self.assertEqual(bot.up_queries, [], "动态流够用时不得逐个查普通 UP")
        self.assertEqual(bot.following_calls, 0, "缺口已填满时连关注列表都不取")

    async def test_自动轮用动态流候选入选且不查UP(self):
        bot = ClockFlowBot(
            _auto_config(PROACTIVE_VIDEO_COUNT=1),
            up_videos={"801": _make_video("BVtoday00001", "801", pubdate=_today_noon_ts())},
            followings=["801", "802", "803"],
            feed_items=[_feed_item("BVfeed000001", "777")],
        )
        with patch.object(proactive_module.random, "randint", return_value=40):
            result = await bot._run_proactive_inner(request_id="req_feed_round")
        self.assertEqual(result, "")
        self.assertEqual([e["bvid"] for e in bot.watch_entries()], ["BVfeed000001"])
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual(bot.up_queries, [])
        self.assertEqual(bot.following_calls, 0)
        self.assertEqual(bot.feed_calls, [20])
        self.assertEqual(bot.watch_sleeps, [], "只有一条可看时看完立即结束，不固定长等待")

    async def test_稀疏时普通关注限量补查且只在查询之间节流(self):
        today_ts = _today_noon_ts()
        yesterday_ts = today_ts - 86400
        cases = [
            # (关注配额, 关注人数, 返回视频, 预期查询人数, 预期节流次数)
            (1, 10, "old", 3, 2),
            (2, 10, "old", 5, 4),
            (5, 12, "old", 8, 7),
            (1, 10, "today", 1, 0),
        ]
        for quota, people, mode, expected_queries, expected_sleeps in cases:
            with self.subTest(quota=quota, mode=mode):
                followings = [str(800 + i) for i in range(people)]
                up_videos = {
                    mid: _make_video(
                        f"BVmid{mid}0000", mid, pubdate=today_ts if mode == "today" else yesterday_ts
                    )
                    for mid in followings
                }
                bot = ClockFlowBot(_auto_config(), up_videos=up_videos, followings=followings)
                throttles = []
                with _capture_follow_sleeps(throttles):
                    candidates = await bot._follow_candidates(
                        6, {"fav": 0, "follow": quota, "search": 0, "pool": 0}, set()
                    )
                self.assertEqual(len(bot.up_queries), expected_queries)
                self.assertEqual(len(throttles), expected_sleeps)
                for delay in throttles:
                    self.assertGreaterEqual(delay, 0.5)
                    self.assertLessEqual(delay, 1.5)
                self.assertEqual(bot.following_calls, 1)
                if mode == "old":
                    self.assertEqual(candidates, [], "非今日投稿不算今日更新")
                else:
                    self.assertEqual(len(candidates), 1, "填满缺口即停，不再多查")

    async def test_优先级_特关先于动态流先于普通关注(self):
        today_ts = _today_noon_ts()
        bot = ClockFlowBot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["555"]),
            up_videos={
                "555": _make_video("BVspecial555", "555"),
                "801": _make_video("BVnormal8010", "801", pubdate=today_ts),
            },
            followings=["801"],
            feed_items=[_feed_item("BVfeed000001", "777")],
        )
        throttles = []
        with _capture_follow_sleeps(throttles):
            candidates = await bot._follow_candidates(
                6, {"fav": 0, "follow": 3, "search": 0, "pool": 0}, set()
            )
        self.assertEqual(
            [(c["bvid"], c["_source_detail"]) for c in candidates],
            [
                ("BVspecial555", "special_follow"),
                ("BVfeed000001", "following"),
                ("BVnormal8010", "following"),
            ],
        )
        self.assertEqual(bot.up_queries, ["555", "801"])
        self.assertEqual(throttles, [], "首位普通 UP 就补上缺口时不多等")

    async def test_动态流里特关UP的投稿仍标特关(self):
        bot = ClockFlowBot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["555"]),
            up_videos={"555": None},
            followings=["801"],
            feed_items=[_feed_item("BVspecial555", "555")],
        )
        candidates = await bot._follow_candidates(
            6, {"fav": 0, "follow": 1, "search": 0, "pool": 0}, set()
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["_source_detail"], "special_follow")
        self.assertEqual(bot.following_calls, 0)


class SelectionTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-b4-")
        self.db_path = Path(self._tmp.name) / "bot.sqlite3"
        self.layered = None
        self.bots = []
        self._patch = patch_archive_dir(Path(self._tmp.name) / "no-archive")
        self._patch.start()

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
        self._patch.stop()
        self._tmp.cleanup()

    async def _open_layered(self, extra=None):
        config = {
            "DEDE_USER_ID": ACCOUNT,
            "BILI_JCT": "csrf",
            "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0,
            "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0,
            "AUTONOMOUS_REPLY_DAILY_LIMIT": 0,
            "AUTONOMOUS_PRIVATE_DAILY_LIMIT": 0,
            "BEHAVIOR_BUDGET_ENABLED": True,
        }
        config.update(extra or {})
        self.layered = LayeredRuntime(config, self.db_path)
        await self.layered.open()
        return self.layered

    def _bot(self, config=None, **kwargs):
        layered = kwargs.pop("layered", self.layered)
        kwargs.setdefault("watch_log", self._seed_log())
        bot = ClockFlowBot(config, layered=layered, **kwargs)
        self.bots.append(bot)
        return bot

    async def _counter(self):
        value = await self.layered.db.fetch_value(
            "SELECT COALESCE(SUM(count),0) FROM counters WHERE bucket=?", (WATCH_BUCKET,), 0
        )
        return float(value or 0)

    async def _lease(self, bvid):
        return await self.layered.db.fetch_one(
            "SELECT * FROM watch_leases WHERE scope_key=?",
            (watch_scope_key(ACCOUNT, bvid, 1),),
        )

    def _seed_log(self):
        """预置今天已看的 search/pool 各 2 条：让均衡配额在后续轮次仍给关注来源留槽。"""
        day = datetime.now().strftime("%Y-%m-%d")
        rows = []
        for index, source in enumerate(("search", "search", "pool", "pool")):
            rows.append({
                "time": f"{day} 07:0{index}", "bvid": f"BVseed{source}{index:04d}",
                "title": "预置来源", "up_name": "UP", "score": 7.0, "comment": "不错",
                "source": source, "actions": [],
            })
        return rows

    @staticmethod
    def _new_entries(bot):
        return [
            e for e in bot.watch_entries()
            if not str(e.get("bvid") or "").startswith("BVseed")
        ]

    async def _auto(self, bot, randint_value=40):
        with patch.object(proactive_module.random, "randint", return_value=randint_value):
            return await bot._run_proactive_inner(request_id="req_auto")

    async def _special(self, bot, randint_value=50):
        with patch.object(proactive_module.random, "randint", return_value=randint_value):
            return await bot._run_special_follow_inner()


class CooldownAndClaimTests(SelectionTestBase):
    async def test_看完最后一条立即结束_跨轮补足剩余冷却_到点或已看不白等(self):
        await self._open_layered({"PROACTIVE_DAILY_LIMIT": 10})
        a = _make_video("BVspecial0001", "101")
        b = _make_video("BVspecial0002", "101")
        c = _make_video("BVspecial0003", "101")
        bot = self._bot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["101"], PROACTIVE_VIDEO_COUNT=3),
            up_videos={"101": a},
        )
        t0 = bot.clock[0]
        # 第 1 轮：只有一条可看（请求最多 3 条但候选耗尽）→ 看完立即结束，不 sleep。
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual([e["bvid"] for e in self._new_entries(bot)], ["BVspecial0001"])
        self.assertEqual(bot.watch_sleeps, [], "最后一条/候选耗尽不得再固定等待")
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 40)
        self.assertEqual(bot._followed_updates["kind"], "normal")
        self.assertEqual(await self._counter(), 1.0)

        # 过 10 秒后开下一轮：新候选要等剩余 30 秒，且等待前只读预检不能写任何东西。
        bot.clock[0] += 10
        bot.up_videos["101"] = b
        observed = []

        async def inspect_before_other(_seconds):
            row = await self._lease("BVspecial0002")
            observed.append((row is None, await self._counter()))

        bot.watch_sleep_hook = inspect_before_other
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(bot.watch_sleeps, [30.0])
        self.assertEqual(observed, [(True, 1.0)], "等待期间候选未预约：没有租约行、没有多占额")
        self.assertEqual(bot.analysis_calls, 2)
        self.assertEqual(
            [e["bvid"] for e in self._new_entries(bot)], ["BVspecial0001", "BVspecial0002"]
        )
        self.assertEqual(await self._counter(), 2.0)
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 10 + 30 + 40)
        row_b = await self._lease("BVspecial0002")
        self.assertEqual(row_b["state"], LEASE_DONE)

        # 紧接着第三轮：唯一候选已看完 → 只读预检直接拒绝，不等待、不领取。
        bot.watch_sleep_hook = None
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(bot.watch_sleeps, [30.0], "已看过的候选不得白等剩余冷却")
        self.assertEqual(bot.analysis_calls, 2)
        self.assertEqual(len(self._new_entries(bot)), 2)
        self.assertEqual(await self._counter(), 2.0)
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 80)

        # 冷却到点后（哪怕过了很久）不再等待，直接原子领取新候选。
        bot.clock[0] += 1000
        bot.up_videos["101"] = c
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(bot.watch_sleeps, [30.0])
        self.assertEqual(bot.analysis_calls, 3)
        self.assertEqual(
            [e["bvid"] for e in self._new_entries(bot)],
            ["BVspecial0001", "BVspecial0002", "BVspecial0003"],
        )
        self.assertEqual(await self._counter(), 3.0)

    async def test_手动触发不被冷却误挡且不读不写冷却账本(self):
        await self._open_layered({"PROACTIVE_DAILY_LIMIT": 10})
        bot = self._bot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["101"], PROACTIVE_VIDEO_COUNT=1),
            up_videos={"101": _make_video("BVspecial0001", "101")},
        )
        t0 = bot.clock[0]
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 40)
        bot.up_videos["101"] = _make_video("BVspecial0002", "101")
        # 冷却还剩 40 秒时手动指定看 1 条：不被挡、不等、也不改动冷却账本。
        result = await bot.run_normal(max_watch=1, request_id="req_manual_bypass")
        self.assertEqual(result, "")
        self.assertEqual(bot.watch_sleeps, [])
        self.assertEqual(bot.clock[0], t0, "手动观看没有消耗/推进冷却时钟")
        self.assertEqual(bot.analysis_calls, 2)
        self.assertEqual(
            [e["bvid"] for e in self._new_entries(bot)], ["BVspecial0001", "BVspecial0002"]
        )
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 40)
        self.assertEqual(bot._followed_updates["kind"], "normal")
        self.assertEqual(await self._counter(), 2.0)

    async def test_特关与普通共用冷却_先特关后普通(self):
        await self._open_layered({"PROACTIVE_DAILY_LIMIT": 10})
        bot = self._bot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["555"], PROACTIVE_VIDEO_COUNT=1),
            up_videos={"555": _make_video("BVspecial555a", "555")},
        )
        t0 = bot.clock[0]
        self.assertIsNone(await self._special(bot, 50))
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual([e["bvid"] for e in self._new_entries(bot)], ["BVspecial555a"])
        self.assertEqual(bot.watch_sleeps, [], "单个特关看完即结束本轮")
        self.assertEqual(bot._followed_updates["kind"], "special")
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 50)
        self.assertEqual(bot._followed_updates["interval"], 50)

        # 紧接着普通轮（动态流候选）：必须等特关留下的剩余冷却，再原子领取。
        bot.config["PROACTIVE_FOLLOW_UIDS"] = []
        bot.feed_items = [_feed_item("BVfeed000002", "202")]
        bot.clock[0] += 5
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(bot.watch_sleeps, [45.0])
        self.assertEqual(bot.analysis_calls, 2)
        self.assertEqual(
            [e["bvid"] for e in self._new_entries(bot)], ["BVspecial555a", "BVfeed000002"]
        )
        self.assertEqual(bot._followed_updates["kind"], "normal")
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 5 + 45 + 40)
        self.assertEqual(await self._counter(), 2.0)

    async def test_特关与普通共用冷却_先普通后特关(self):
        await self._open_layered({"PROACTIVE_DAILY_LIMIT": 10})
        bot = self._bot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=[], PROACTIVE_VIDEO_COUNT=1),
            feed_items=[_feed_item("BVfeed000002", "202")],
        )
        t0 = bot.clock[0]
        self.assertEqual(await self._auto(bot, 80), "")
        self.assertEqual([e["bvid"] for e in self._new_entries(bot)], ["BVfeed000002"])
        self.assertEqual(bot.watch_sleeps, [])
        self.assertEqual(bot._followed_updates["kind"], "normal")
        self.assertEqual(bot._followed_updates["interval"], 80)
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 80)

        bot.config["PROACTIVE_FOLLOW_UIDS"] = ["888"]
        bot.up_videos["888"] = _make_video("BVspecial888c", "888")
        bot.clock[0] += 20
        self.assertIsNone(await self._special(bot, 50))
        self.assertEqual(bot.watch_sleeps, [60.0])
        self.assertEqual(bot.analysis_calls, 2)
        self.assertEqual(
            [e["bvid"] for e in self._new_entries(bot)], ["BVfeed000002", "BVspecial888c"]
        )
        self.assertEqual(bot._followed_updates["kind"], "special")
        self.assertEqual(bot._followed_updates["interval"], 50)
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 20 + 60 + 50)
        self.assertEqual(await self._counter(), 2.0)

    async def test_只读预检后重查_等待期间被别人看完则放弃且不占额(self):
        await self._open_layered({"PROACTIVE_DAILY_LIMIT": 10})
        a = _make_video("BVspecial0001", "101")
        b = _make_video("BVspecial0002", "101")
        c = _make_video("BVspecial0003", "101")
        bot = self._bot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["101"], PROACTIVE_VIDEO_COUNT=1),
            up_videos={"101": a},
        )
        t0 = bot.clock[0]
        self.assertEqual(await self._auto(bot, 45), "")
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 45)

        calls = []
        original_reserve = bot._reserve_proactive_watch

        async def spy_reserve(*args, **kwargs):
            calls.append((args, kwargs))
            return await original_reserve(*args, **kwargs)

        bot._reserve_proactive_watch = spy_reserve
        bot.clock[0] += 15
        bot.up_videos["101"] = b
        seen = []

        async def other_actor_finishes_b(_seconds):
            row_before = await self._lease("BVspecial0002")
            counter_before = await self._counter()
            manager = get_watch_lease_manager(bot)
            claim = await manager.acquire(
                bot, account=ACCOUNT, bvid="BVspecial0002", part=1, source="other_actor"
            )
            await manager.finish(bot, claim.watch_id, LEASE_DONE, reason="other_actor")
            seen.append((row_before is None, counter_before, claim.acquired))

        bot.watch_sleep_hook = other_actor_finishes_b
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(seen, [(True, 1.0, True)], "预检只读；等待期间另一个执行者才领取")
        self.assertEqual(bot.watch_sleeps, [30.0])
        self.assertEqual(calls, [], "等待后重查发现已被别人看完，调用方不得再做原子领取")
        self.assertEqual(bot.analysis_calls, 1, "不重复分析/评价别人的观看")
        self.assertEqual([e["bvid"] for e in self._new_entries(bot)], ["BVspecial0001"])
        row_b = await self._lease("BVspecial0002")
        self.assertEqual(row_b["state"], LEASE_DONE)
        self.assertEqual(await self._counter(), 2.0, "1 条自己 + 1 条别人；本入口没有多占额")

        # 之后冷却已到点，新候选仍可正常走原子领取。
        bot.watch_sleep_hook = None
        bot.up_videos["101"] = c
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(bot.watch_sleeps, [30.0])
        self.assertEqual(bot.analysis_calls, 2)
        self.assertEqual(
            [e["bvid"] for e in self._new_entries(bot)], ["BVspecial0001", "BVspecial0003"]
        )
        self.assertEqual(await self._counter(), 3.0)
        self.assertEqual(len(calls), 1, "重查通过后才真正调用一次原子领取")

    async def test_等待中被取消不占额不记成功_下一轮仍遵守剩余冷却并成功领取(self):
        await self._open_layered({"PROACTIVE_DAILY_LIMIT": 10})
        a = _make_video("BVspecial0001", "101")
        b = _make_video("BVspecial0002", "101")
        bot = self._bot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["101"], PROACTIVE_VIDEO_COUNT=1),
            up_videos={"101": a},
        )
        t0 = bot.clock[0]
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 40)

        bot.clock[0] += 10
        bot.up_videos["101"] = b
        fired = []

        async def cancel_during_wait(_seconds):
            if fired:
                return None
            fired.append(True)
            # 模拟等待只过了 10 秒就被取消：时钟回拨 20 秒（等待共 30 秒）。
            bot.clock[0] -= 20.0
            raise asyncio.CancelledError()

        bot.watch_sleep_hook = cancel_during_wait
        with self.assertRaises(asyncio.CancelledError):
            await self._auto(bot, 40)
        self.assertEqual(fired, [True])
        self.assertEqual(bot.watch_sleeps, [30.0])
        self.assertIsNone(await self._lease("BVspecial0002"), "等待中取消：没有租约行")
        self.assertEqual(await self._counter(), 1.0, "等待中取消：没有预占/扣减观看额")
        self.assertEqual(bot.analysis_calls, 1)
        self.assertEqual([e["bvid"] for e in self._new_entries(bot)], ["BVspecial0001"])
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 40, "已记录的冷却不被取消清掉")
        self.assertEqual(bot.clock[0], t0 + 20)

        # 下一轮：仍剩 20 秒冷却 → 等满后重查仍可领取 → 原子领取成功。
        bot.watch_sleep_hook = None
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(bot.watch_sleeps, [30.0, 20.0])
        self.assertEqual(bot.analysis_calls, 2)
        self.assertEqual(
            [e["bvid"] for e in self._new_entries(bot)], ["BVspecial0001", "BVspecial0002"]
        )
        self.assertEqual(await self._counter(), 2.0)
        row_b = await self._lease("BVspecial0002")
        self.assertEqual(row_b["state"], LEASE_DONE)
        self.assertEqual(bot._followed_updates["next_watch_at"], t0 + 20 + 20 + 40)

    async def test_取消耗时后仍可跨轮续等_不产生已预约未观看记录(self):
        await self._open_layered({"PROACTIVE_DAILY_LIMIT": 10})
        bot = self._bot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["101"], PROACTIVE_VIDEO_COUNT=1),
            up_videos={"101": _make_video("BVspecial0001", "101")},
        )
        t0 = bot.clock[0]
        self.assertEqual(await self._auto(bot, 40), "")
        bot.clock[0] += 5
        bot.up_videos["101"] = _make_video("BVspecial0002", "101")

        async def cancel_now(_seconds):
            raise asyncio.CancelledError()

        bot.watch_sleep_hook = cancel_now
        with self.assertRaises(asyncio.CancelledError):
            await self._auto(bot, 40)
        # 时钟已随等待推进到 t0+40（到点），取消后新一轮无需再等即可领取。
        self.assertEqual(bot.clock[0], t0 + 40)
        self.assertIsNone(await self._lease("BVspecial0002"))
        self.assertEqual(await self._counter(), 1.0)
        bot.watch_sleep_hook = None
        self.assertEqual(await self._auto(bot, 40), "")
        self.assertEqual(bot.watch_sleeps, [35.0])
        self.assertEqual(
            [e["bvid"] for e in self._new_entries(bot)], ["BVspecial0001", "BVspecial0002"]
        )
        self.assertEqual(await self._counter(), 2.0)

    async def test_冷却按绝对时间跨日生效_过期账本不误挡(self):
        bot = self._bot(
            _auto_config(PROACTIVE_FOLLOW_UIDS=["101"], PROACTIVE_VIDEO_COUNT=1),
            up_videos={"101": _make_video("BVspecial0001", "101")},
            layered=None,
        )
        midnight = (
            datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            + timedelta(days=1)
        ).timestamp()
        # 昨天深夜看完 → 下一次可看时间落在今天凌晨 00:00:30（跨自然日仍按绝对时间等）。
        bot._followed_updates = {
            "next_watch_at": midnight + 30, "kind": "normal", "interval": 40,
            "recorded_at": midnight - 10,
        }
        bot.clock[0] = midnight - 10
        self.assertAlmostEqual(bot._watch_wait_remaining(), 40.0)
        self.assertEqual(await self._auto(bot, 35), "")
        self.assertEqual(bot.watch_sleeps, [40.0])
        self.assertEqual([e["bvid"] for e in self._new_entries(bot)], ["BVspecial0001"])
        self.assertEqual(bot._followed_updates["next_watch_at"], midnight + 30 + 35)
        self.assertEqual(bot._followed_updates["recorded_at"], midnight + 30)

        # 前一天留下的账本早已过期：今天的自动轮不等待。
        bot._followed_updates = {
            "next_watch_at": midnight - 5, "kind": "normal", "interval": 40,
            "recorded_at": midnight - 45,
        }
        bot.clock[0] = midnight + 1
        self.assertEqual(bot._watch_wait_remaining(), 0.0)
        bot.up_videos["101"] = _make_video("BVspecial0002", "101")
        self.assertEqual(await self._auto(bot, 35), "")
        self.assertEqual(bot.watch_sleeps, [40.0], "过期账本不再追加等待")
        self.assertEqual(
            [e["bvid"] for e in self._new_entries(bot)], ["BVspecial0001", "BVspecial0002"]
        )

    async def test_冷却回拨不超过原固定等待上限(self):
        bot = self._bot(_auto_config(), layered=None)
        bot.clock[0] = 1_900_000_000.0
        bot._followed_updates = {"next_watch_at": bot.clock[0] + 100000, "kind": "normal"}
        self.assertEqual(bot._watch_wait_remaining(), 120.0)
        bot._followed_updates = {"next_watch_at": "bad"}
        self.assertEqual(bot._watch_wait_remaining(), 0.0)


if __name__ == "__main__":
    unittest.main()
