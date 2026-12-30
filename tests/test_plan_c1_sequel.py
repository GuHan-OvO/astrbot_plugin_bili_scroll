"""C1 行为与体验 08：从单次观看延伸到话题追踪 / 续集提案。

覆盖：强线索建档与证据门、同 UP 续集匹配与 hook 依据、同名无关/泛词不误接、
序号推进与保留待下集、预告→正片、计数结束、暂停/恢复/结束/归档/长期无更新、
持久化重载/坏 JSON/过期边界、主人拒收边界与钩子、原有选片/观看/提示接线。
"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from proactive_harness import FlowBot  # noqa: E402

import core.proactive as proactive_module  # noqa: E402
from core import config  # noqa: E402
from core.proactive import ProactiveMixin  # noqa: E402
from core.topic_tracking import (  # noqa: E402
    STALE_ARCHIVE_DAYS,
    TopicTracker,
    annotate_candidates_safe,
    is_owner_rejected as topic_owner_rejected,
    observe_watch_safe,
    parse_title_clues,
)
from core.utils import UtilsMixin  # noqa: E402
from core.video import VideoMixin  # noqa: E402

BASE = datetime(2026, 12, 1, 10, 0, 0)
ORIGIN = {
    "bvid": "BV1origin00001",
    "title": "自制键盘上集：外壳还卡着",
    "up_mid": "555",
    "up_name": "工匠小王",
    "watch_id": "w_origin_1",
}
_UNSET = object()


class _FilePlugin(UtilsMixin):
    def __init__(self, config=None):
        self.config = dict(config or {})


class _MemPlugin:
    """内存版存取，记录写过哪些路径，便于确认标注层不碰 seen/观看记录。"""

    def __init__(self):
        self.config = {}
        self.files = {}
        self.saved_paths = []

    def _load_json(self, path, default=None):
        key = str(path)
        if key in self.files:
            return copy.deepcopy(self.files[key])
        return copy.deepcopy(default)

    def _save_json(self, path, value):
        self.saved_paths.append(str(path))
        self.files[str(path)] = copy.deepcopy(value)


def _candidate(bvid="BV1seq0000001", title="自制键盘下集：外壳终于装上了", up_mid="555", up_name="工匠小王", **extra):
    item = {"bvid": bvid, "title": title, "up_mid": up_mid, "up_name": up_name}
    item.update(extra)
    return item


class TopicTrackingCoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "topic_tracking.json")
        self.plugin = _FilePlugin()

    def _tracker(self, *, now=BASE, stale_days=_UNSET, plugin=None, path=None):
        kwargs = {}
        if stale_days is not _UNSET:
            kwargs["stale_days"] = stale_days
        return TopicTracker(plugin or self.plugin, path=path or self.path, now=now, **kwargs)

    # ── 建档与证据门 ────────────────────────────────────────────────
    def test_看完上集创建追踪并记录完整字段(self):
        track = self._tracker().observe_watch(**ORIGIN)
        self.assertIsNotNone(track)
        self.assertEqual(track["origin_bvid"], "BV1origin00001")
        self.assertEqual(track["origin_watch_id"], "w_origin_1")
        self.assertEqual(track["bvid"], "BV1origin00001")
        self.assertEqual(track["watch_id"], "w_origin_1")
        self.assertEqual(track["up_mid"], "555")
        self.assertEqual(track["up_name"], "工匠小王")
        self.assertEqual(track["title"], ORIGIN["title"])
        self.assertEqual(track["series_key"], "自制键盘")
        self.assertIn("键盘", track["keywords"])
        self.assertEqual(track["open_question"], "自制键盘接下来的内容（上次留下：外壳还卡着）")
        self.assertEqual(track["status"], "active")
        self.assertEqual(track["seen_sequels"], [])
        self.assertEqual(track["end_condition"], {"mode": "finale"})
        self.assertEqual(track["expires_at"], "")
        self.assertEqual(track["created_at"], "2026-12-01 10:00:00")
        self.assertEqual(track["last_checked_at"], "2026-12-01 10:00:00")
        self.assertEqual(track["last_progress_at"], "2026-12-01 10:00:00")
        self.assertTrue(os.path.exists(self.path))
        with open(self.path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(payload["version"], 1)
        self.assertEqual(len(payload["tracks"]), 1)
        self.assertEqual(payload["tracks"][0]["id"], track["id"])

        # 重复观看同一原视频 / 同 UP 同主题：不重复建档。
        tracker = self._tracker()
        again = tracker.observe_watch(**{**ORIGIN, "watch_id": "w_origin_2"})
        self.assertEqual(again["id"], track["id"])
        same_topic = tracker.observe_watch(
            bvid="BV1origin00002", title="自制键盘 上", up_mid="555", up_name="工匠小王",
            watch_id="w_origin_3",
        )
        self.assertEqual(same_topic["id"], track["id"])
        self.assertEqual(len(tracker.list_tracks()), 1)

    def test_预览仅痕迹缓存或评价失败不建档_无强线索不建档(self):
        tracker = self._tracker()
        for index, extra in enumerate((
            {"evidence": False},
            {"evaluation_ok": False},
            {"from_cache": True},
            {"seen_only": True},
        )):
            result = tracker.observe_watch(**{
                **ORIGIN, "bvid": f"BV1gate000000{index}", "watch_id": f"w_gate_{index}", **extra,
            })
            self.assertIsNone(result, extra)
        self.assertEqual(tracker.list_tracks(), [])
        self.assertFalse(os.path.exists(self.path), "被证据门挡下时不应写追踪文件")

        # 普通单集、只有泛词的标题、收尾集、续作本身、纯集数：都不建追踪。
        plain_cases = [
            ("BV1plain000001", "木工抽屉制作"),
            ("BV1plain000002", "开箱上集"),
            ("BV1plain000003", "第1期"),
            ("BV1plain000004", "自制键盘下集"),
            ("BV1plain000005", "自制键盘大结局"),
            ("BV1plain000006", "自制键盘 续集"),
            ("BV1plain000007", "预告"),
        ]
        for bvid, title in plain_cases:
            self.assertIsNone(
                tracker.observe_watch(
                    bvid=bvid, title=title, up_mid="555", up_name="工匠小王",
                    watch_id=f"w_{bvid}",
                ),
                title,
            )
        self.assertEqual(tracker.list_tracks(), [])

        # 调用方显式传入 open_question：普通标题也可建档并保留字段。
        explicit = tracker.observe_watch(
            bvid="BV1explicit001", title="木工抽屉制作", up_mid="555", up_name="工匠小王",
            watch_id="w_explicit", open_question="抽屉的滑轨最后有没有装好？",
        )
        self.assertIsNotNone(explicit)
        self.assertEqual(explicit["open_question"], "抽屉的滑轨最后有没有装好？")
        self.assertEqual(explicit["origin_marker"], "open")
        self.assertTrue(explicit["keywords"])

        # 元数据表明系列/教程分P：标题没有上集字样也可建档，系列元数据优先。
        meta = tracker.observe_watch(
            bvid="BV1meta0000001", title="第一课 外壳安装", up_mid="777", up_name="教程老师",
            watch_id="w_meta", series="自制键盘教程", total_parts=6,
        )
        self.assertIsNotNone(meta)
        self.assertEqual(meta["series"], "自制键盘教程")
        self.assertEqual(meta["series_key"], "自制键盘教程")
        self.assertIn("键盘", meta["keywords"])
        self.assertIn("外壳", meta["keywords"])

    def test_标题线索解析边界(self):
        cases = {
            "自制键盘上集": ("stage", 1, None, False),
            "自制键盘下集": ("stage", 3, None, True),
            "自制键盘（二）": ("number", None, 2, False),
            "从零做键盘 第1期": ("number", None, 1, False),
            "自制键盘 EP.02": ("number", None, 2, False),
            "自制键盘 P2": ("number", None, 2, False),
            "自制键盘上集 大结局": ("stage", 4, None, True),
            "自制键盘下集预告": ("teaser", None, None, False),
            "自制键盘预告解析": ("none", None, None, False),
            "自制键盘（2024）": ("none", None, None, False),
            "1080p60 自制键盘": ("none", None, None, False),
        }
        for title, (kind, stage_rank, number, closing) in cases.items():
            clues = parse_title_clues(title)
            self.assertEqual(clues["marker_kind"], kind, title)
            self.assertEqual(clues["stage_rank"], stage_rank, title)
            self.assertEqual(clues["number"], number, title)
            self.assertEqual(clues["stage_closing"], closing, title)

    # ── 匹配与防误接 ────────────────────────────────────────────────
    def test_同UP真续集被关联并带历史依据hook(self):
        tracker = self._tracker()
        track = tracker.observe_watch(**ORIGIN)
        candidates = [
            _candidate("BV1seq0000001", "自制键盘下集：外壳终于装上了", "555", "工匠小王"),
            _candidate("BV1seq0000002", "自制键盘下集", "556", "工匠小王"),
            _candidate("BV1seq0000003", "自制键盘下集", "555", "改了名字"),
            _candidate("BV1seq0000004", "自制键盘下集", None, " 工匠小王 "),
            _candidate("BV1seq0000005", "自制键盘下集", "556", "别的UP"),
            _candidate("BV1seq0000006", "自制键盘下集", None, None),
            _candidate("BV1seq0000007", "自制键盘上集", "555", "工匠小王"),
        ]
        result = tracker.annotate_candidates(candidates, now=BASE)
        self.assertEqual(len(result), len(candidates))
        real = result[0]
        self.assertEqual(real["_sequel_of"], "BV1origin00001")
        self.assertEqual(real["_sequel_track_id"], track["id"])
        hook = real["_sequel_hook"]
        self.assertIn("《自制键盘上集：外壳还卡着》", hook)
        self.assertIn("外壳还卡着", hook)
        self.assertIn("同一个UP", hook)
        self.assertIn("《自制键盘下集：外壳终于装上了》", hook)
        self.assertIn("新标题里提到「外壳终于装上了」", hook)
        self.assertIn("视频里没看到就不能当成已经解决", hook)
        self.assertEqual(result[1].get("_sequel_of"), None, "不同 UP 即使同名也不关联")
        self.assertNotIn("_sequel_hook", result[1])
        self.assertEqual(result[2].get("_sequel_of"), "BV1origin00001", "up_mid 优先，改名仍是同一 UP")
        self.assertEqual(result[3].get("_sequel_of"), "BV1origin00001", "无 mid 时规范化 up_name 全等")
        self.assertNotIn("_sequel_of", result[4])
        self.assertNotIn("_sequel_of", result[5], "缺少 UP 信息不猜")
        self.assertNotIn("_sequel_of", result[6], "上一集不当作新续集")
        # 标注不写 seen：seen_sequels 仍为空，只读 match 也一样。
        saved = tracker.get_track(track["id"])
        self.assertEqual(saved["seen_sequels"], [])
        info = tracker.match_sequel(_candidate())
        self.assertEqual(info["track_id"], track["id"])
        self.assertEqual(info["origin_bvid"], "BV1origin00001")
        self.assertTrue(info["hook"])

    def test_同名不同UP与同UP泛词不同主题不关联(self):
        tracker = self._tracker()
        track = tracker.observe_watch(
            bvid="BV1origin00002", title="手机开箱上集：新机到了", up_mid="700", up_name="评测君",
            watch_id="w_origin_2",
        )
        self.assertIsNotNone(track)
        candidates = [
            _candidate("BV1s1", "手机开箱下集", "701", "评测君"),
            _candidate("BV1s2", "耳机开箱下集", "700", "评测君"),
            _candidate("BV1s3", "手机壳测评下集", "700", "评测君"),
            _candidate("BV1s4", "手机充电评测下集", "700", "评测君"),
            _candidate("BV1s5", "完全无关下集", "700", "评测君"),
        ]
        tracker.annotate_candidates(candidates, now=BASE)
        for item in candidates:
            self.assertNotIn("_sequel_of", item, item["title"])
            self.assertNotIn("_sequel_hook", item, item["title"])
        # 正对照：同 UP 同主题的下一集成立。
        positive = _candidate("BV1s6", "手机开箱下集：配件也到了", "700", "评测君")
        tracker.annotate_candidates([positive], now=BASE)
        self.assertEqual(positive.get("_sequel_of"), "BV1origin00002")

    # ── 推进与结束条件 ──────────────────────────────────────────────
    def test_序号系列只接更靠后的集数_看完保留待下集_收尾自动结束(self):
        tracker = self._tracker()
        track = tracker.observe_watch(
            bvid="BV1key00000001", title="从零做键盘 第1期：外壳卡住了", up_mid="555", up_name="工匠小王",
            watch_id="w_key_1",
        )
        self.assertEqual(track["origin_marker"], "number")
        self.assertEqual(track["last_episode"], 1)
        self.assertIsNone(track["last_stage_rank"])
        self.assertEqual(track["status"], "active")
        self.assertEqual(track["end_condition"], {"mode": "finale"})

        same_ep = _candidate("BV1key00000002", "从零做键盘 第1期", "555", "工匠小王")
        old_ep = _candidate("BV1key00000003", "从零做键盘 第0期", "555", "工匠小王")
        next_ep = _candidate("BV1key00000010", "从零做键盘 第2期：轴体到货", "555", "工匠小王")
        tracker.annotate_candidates([same_ep, old_ep, next_ep], now=BASE)
        self.assertNotIn("_sequel_of", same_ep, "同一集不重复提醒")
        self.assertNotIn("_sequel_of", old_ep)
        self.assertEqual(next_ep.get("_sequel_of"), "BV1key00000001")
        self.assertEqual(tracker.list_tracks()[0]["last_episode"], 1, "标注不推进进度，只有真看完才推进")

        # 真正看完第 2 期：记录续集、进度更新，但非收尾，保留等待下一集。
        t2 = tracker.observe_watch(
            bvid="BV1key00000010", title=next_ep["title"], up_mid="555", up_name="工匠小王",
            watch_id="w_key_2", now=BASE + timedelta(hours=1),
        )
        self.assertEqual(t2["status"], "active")
        self.assertEqual(t2["last_episode"], 2)
        self.assertEqual([item["bvid"] for item in t2["seen_sequels"]], ["BV1key00000010"])
        self.assertEqual(t2["seen_sequels"][0]["episode"], 2)
        self.assertEqual(t2["seen_sequels"][0]["watch_id"], "w_key_2")
        self.assertEqual(t2["seen_sequels"][0]["seen_at"], "2026-12-01 11:00:00")
        self.assertIsNone(t2["ended_at"] if "ended_at" in t2 else None)
        self.assertEqual(t2["end_condition"], {"mode": "finale"})

        # 同一续集重复观看（不同 watch_id）不重复记入 seen_sequels。
        again = tracker.observe_watch(
            bvid="BV1key00000010", title=next_ep["title"], up_mid="555", up_name="工匠小王",
            watch_id="w_key_2_again", now=BASE + timedelta(hours=2),
        )
        self.assertEqual(len(again["seen_sequels"]), 1)
        self.assertEqual(again["last_episode"], 2)
        self.assertEqual(again["status"], "active")

        already = _candidate("BV1key00000010", next_ep["title"], "555", "工匠小王")
        ep3 = _candidate("BV1key00000020", "从零做键盘 第3期 大结局", "555", "工匠小王")
        tracker.annotate_candidates([already, ep3], now=BASE + timedelta(hours=2))
        self.assertNotIn("_sequel_of", already, "已看同一 BV 不再提醒")
        self.assertEqual(ep3.get("_sequel_of"), "BV1key00000001")

        t3 = tracker.observe_watch(
            bvid="BV1key00000020", title=ep3["title"], up_mid="555", up_name="工匠小王",
            watch_id="w_key_3", now=BASE + timedelta(hours=3),
        )
        self.assertEqual(t3["status"], "ended")
        self.assertEqual(t3["end_reason"], "goal_reached")
        self.assertEqual(t3["last_episode"], 3)
        self.assertEqual([item["bvid"] for item in t3["seen_sequels"]], ["BV1key00000010", "BV1key00000020"])
        self.assertEqual(t3["seen_sequels"][1]["stage"], "finale")
        after_end = _candidate("BV1key00000030", "从零做键盘 第4期", "555", "工匠小王")
        tracker.annotate_candidates([after_end], now=BASE + timedelta(hours=4))
        self.assertNotIn("_sequel_of", after_end)

    def test_预告追踪到正片结束_以及显式计数结束条件(self):
        tracker = self._tracker()
        teaser = tracker.observe_watch(
            bvid="BV1tea00000001", title="自制键盘 预告", up_mid="555", up_name="工匠小王", watch_id="w_t",
        )
        self.assertEqual(teaser["origin_marker"], "teaser")
        self.assertTrue(teaser["awaiting_main"])
        self.assertIsNone(teaser["last_episode"])
        self.assertIn("正片内容", teaser["open_question"])
        main = _candidate("BV1main000001", "自制键盘", "555", "工匠小王")
        teaser_again = _candidate("BV1main000002", "自制键盘 预告", "555", "工匠小王")
        tracker.annotate_candidates([main, teaser_again], now=BASE)
        self.assertEqual(main.get("_sequel_of"), "BV1tea00000001")
        self.assertIn("正片内容", main.get("_sequel_hook", ""))
        self.assertNotIn("_sequel_of", teaser_again, "另一条预告不当作正片")
        done = tracker.observe_watch(
            bvid="BV1main000001", title="自制键盘", up_mid="555", up_name="工匠小王",
            watch_id="w_m", now=BASE + timedelta(minutes=5),
        )
        self.assertEqual(done["status"], "ended")
        self.assertEqual(done["end_reason"], "goal_reached")
        self.assertFalse(done["awaiting_main"])
        self.assertEqual([item["bvid"] for item in done["seen_sequels"]], ["BV1main000001"])
        # 「XX预告解析」不是官方预告，不建档也不接续。
        self.assertIsNone(tracker.observe_watch(
            bvid="BV1review00001", title="自制键盘 预告解析", up_mid="888", up_name="路人", watch_id="w_r",
        ))

        count_track = tracker.observe_watch(
            bvid="BV1cnt00000001", title="手工木工教程 第1期", up_mid="900", up_name="木工老李",
            watch_id="w_c1", end_after=2,
        )
        self.assertEqual(count_track["end_condition"], {"mode": "count", "remaining": 2})
        c1 = tracker.observe_watch(
            bvid="BV1cnt00000002", title="手工木工教程 第2期", up_mid="900", up_name="木工老李",
            watch_id="w_c2", now=BASE + timedelta(hours=1),
        )
        self.assertEqual(c1["status"], "active")
        self.assertEqual(c1["end_condition"], {"mode": "count", "remaining": 1})
        # 同一集重复观看不重复扣减剩余数。
        c1_dup = tracker.observe_watch(
            bvid="BV1cnt00000002", title="手工木工教程 第2期", up_mid="900", up_name="木工老李",
            watch_id="w_c2_dup", now=BASE + timedelta(hours=2),
        )
        self.assertEqual(len(c1_dup["seen_sequels"]), 1)
        self.assertEqual(c1_dup["end_condition"], {"mode": "count", "remaining": 1})
        self.assertEqual(c1_dup["status"], "active")
        c2 = tracker.observe_watch(
            bvid="BV1cnt00000003", title="手工木工教程 第3期", up_mid="900", up_name="木工老李",
            watch_id="w_c3", now=BASE + timedelta(hours=3),
        )
        self.assertEqual(c2["status"], "ended")
        self.assertEqual(c2["end_reason"], "goal_reached")
        self.assertEqual(c2["end_condition"], {"mode": "count", "remaining": 0})
        self.assertEqual(len(c2["seen_sequels"]), 2)

    # ── 标注层边界 ──────────────────────────────────────────────────
    def test_标注不写seen不耗额度_重复候选与已看BV不重复提醒(self):
        plugin = _MemPlugin()
        plugin.files[config.SEEN_VIDEOS_FILE] = {"BV1origin00001": {"bvid": "BV1origin00001"}}
        plugin.files[config.WATCH_LOG_FILE] = [{"bvid": "BV1origin00001", "watch_id": "w_origin_1"}]
        tracker = TopicTracker(plugin, path=config.TOPIC_TRACKING_FILE, now=BASE)
        track = tracker.observe_watch(**ORIGIN)
        self.assertEqual(plugin.saved_paths, [config.TOPIC_TRACKING_FILE])
        plugin.saved_paths.clear()
        seen_before = copy.deepcopy(plugin.files[config.SEEN_VIDEOS_FILE])
        log_before = copy.deepcopy(plugin.files[config.WATCH_LOG_FILE])

        first = _candidate("BV1seq0000001", "自制键盘下集", "555", "工匠小王")
        dup = _candidate("BV1seq0000001", "自制键盘下集", "555", "工匠小王")
        origin_self = _candidate("BV1origin00001", ORIGIN["title"], "555", "工匠小王")
        tracker.annotate_candidates([first, dup, origin_self, "not-a-dict"], now=BASE)
        self.assertEqual(first.get("_sequel_of"), "BV1origin00001")
        self.assertNotIn("_sequel_of", dup, "同批重复候选只标注一次")
        self.assertNotIn("_sequel_of", origin_self, "原视频本身不是自己的续集")
        self.assertEqual(plugin.saved_paths, [config.TOPIC_TRACKING_FILE], "标注只写追踪存储")
        self.assertEqual(plugin.files[config.SEEN_VIDEOS_FILE], seen_before, "标注不写 seen_videos")
        self.assertEqual(plugin.files[config.WATCH_LOG_FILE], log_before, "标注不写观看记录、不耗额度")
        self.assertEqual(tracker.get_track(track["id"])["seen_sequels"], [])
        self.assertEqual(tracker.get_track(track["id"])["last_checked_at"], "2026-12-01 10:00:00")

        # 真正看完后：同一 BV 不再提醒，也不再生成 hook。
        watched = tracker.observe_watch(
            bvid="BV1seq0000001", title="自制键盘下集", up_mid="555", up_name="工匠小王",
            watch_id="w_seq_1", now=BASE + timedelta(hours=1),
        )
        self.assertEqual(len(watched["seen_sequels"]), 1)
        self.assertEqual(plugin.files[config.SEEN_VIDEOS_FILE], seen_before, "追踪层自己不写 seen")
        plugin.saved_paths.clear()
        again = _candidate("BV1seq0000001", "自制键盘下集", "555", "工匠小王")
        tracker.annotate_candidates([again], now=BASE + timedelta(hours=2))
        self.assertNotIn("_sequel_of", again)
        self.assertNotIn("_sequel_hook", again)
        self.assertTrue(all(path == config.TOPIC_TRACKING_FILE for path in plugin.saved_paths))
        self.assertNotIn(config.SEEN_VIDEOS_FILE, plugin.saved_paths)
        self.assertNotIn(config.WATCH_LOG_FILE, plugin.saved_paths)

    # ── 生命周期 ────────────────────────────────────────────────────
    def test_暂停后不返回_继续恢复_结束与归档后不再追踪(self):
        clock = [BASE]
        tracker = self._tracker(now=lambda: clock[0])
        track = tracker.observe_watch(**ORIGIN)
        tid = track["id"]

        paused = tracker.pause(tid)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(tracker.pause(tid)["status"], "paused", "暂停幂等")
        blocked = _candidate()
        self.assertIsNone(tracker.match_sequel(blocked, now=clock[0]))
        self.assertNotIn("_sequel_of", blocked, "暂停后不返回关联")
        self.assertEqual(blocked, _candidate(), "暂停后也不附带 hook 字段")

        clock[0] = BASE + timedelta(hours=2)
        resumed = tracker.resume(tid)
        self.assertEqual(resumed["status"], "active")
        self.assertEqual(resumed["last_progress_at"], "2026-12-01 12:00:00", "恢复重置长期无更新计时")
        allowed = _candidate()
        tracker.annotate_candidates([allowed], now=clock[0])
        self.assertEqual(allowed.get("_sequel_of"), "BV1origin00001")
        self.assertTrue(allowed.get("_sequel_hook"))

        ended = tracker.end(tid)
        self.assertEqual(ended["status"], "ended")
        self.assertEqual(ended["end_reason"], "user")
        after_end = _candidate("BV1seq0000002", "自制键盘下集", "555", "工匠小王")
        tracker.annotate_candidates([after_end], now=clock[0])
        self.assertNotIn("_sequel_of", after_end, "结束后不再追踪")
        self.assertEqual(tracker.resume(tid)["status"], "ended", "已结束不可恢复")
        self.assertNotIn("_sequel_of", tracker.match_sequel(_candidate("BV1seq0000003")) or {})

        second = tracker.observe_watch(
            bvid="BV1origin00003", title="手机开箱上集", up_mid="700", up_name="评测君", watch_id="w_2",
        )
        archived = tracker.archive(second["id"])
        self.assertEqual(archived["status"], "archived")
        self.assertEqual(tracker.resume(second["id"])["status"], "archived")
        after_archive = _candidate("BV1seq0000004", "手机开箱下集", "700", "评测君")
        tracker.annotate_candidates([after_archive], now=clock[0])
        self.assertNotIn("_sequel_of", after_archive, "归档后不再追踪")

        # 暂停期间真看完了一条非收尾续集：只记录已看事实，不主动恢复/追踪。
        third = tracker.observe_watch(
            bvid="BV1origin00004", title="手工木工教程 第1期", up_mid="900", up_name="木工老李",
            watch_id="w_3",
        )
        tracker.pause(third["id"])
        during = tracker.observe_watch(
            bvid="BV1seq0000005", title="手工木工教程 第2期", up_mid="900", up_name="木工老李",
            watch_id="w_during_pause", now=clock[0],
        )
        self.assertEqual(during["status"], "paused")
        self.assertEqual([item["bvid"] for item in during["seen_sequels"]], ["BV1seq0000005"])

    def test_长期无更新自动归档_边界_配置覆盖_进度刷新(self):
        clock = [BASE]
        tracker = self._tracker(now=lambda: clock[0])
        track = tracker.observe_watch(**ORIGIN)
        self.assertEqual(tracker.stale_days, float(STALE_ARCHIVE_DAYS))

        clock[0] = BASE + timedelta(days=30) - timedelta(seconds=1)
        near = _candidate("BV1near000001", "自制键盘下集", "555", "工匠小王")
        tracker.annotate_candidates([near], now=clock[0])
        self.assertEqual(near.get("_sequel_of"), "BV1origin00001")
        self.assertEqual(tracker.get_track(track["id"])["status"], "active")

        clock[0] = BASE + timedelta(days=30)
        boundary = _candidate("BV1boundary01", "自制键盘下集", "555", "工匠小王")
        tracker.annotate_candidates([boundary], now=clock[0])
        self.assertNotIn("_sequel_of", boundary, "达到 30 天即自动归档")
        archived = tracker.get_track(track["id"])
        self.assertEqual(archived["status"], "archived")
        self.assertEqual(archived["archive_reason"], "stale")
        self.assertEqual(archived["archived_at"], "2026-12-31 10:00:00")

        # 配置覆盖：TOPIC_TRACKING_STALE_DAYS=7。
        plugin7 = _FilePlugin({"TOPIC_TRACKING_STALE_DAYS": 7})
        path7 = os.path.join(self._tmp.name, "topic7.json")
        clock7 = [BASE]
        tracker7 = TopicTracker(plugin7, path=path7, now=lambda: clock7[0])
        self.assertEqual(tracker7.stale_days, 7.0)
        t7 = tracker7.observe_watch(
            bvid="BV1cfg00000001", title="手机开箱上集", up_mid="700", up_name="评测君", watch_id="w_7",
        )
        clock7[0] = BASE + timedelta(days=7) - timedelta(seconds=1)
        self.assertEqual(tracker7.get_track(t7["id"])["status"], "active")
        clock7[0] = BASE + timedelta(days=7)
        self.assertEqual(tracker7.get_track(t7["id"])["status"], "archived")

        # 看完新续集会刷新进度：创建后第 20 天看完第 2 期，第 45 天仍 active，第 50 天归档。
        path_progress = os.path.join(self._tmp.name, "topic_progress.json")
        clock_p = [BASE]
        tracker_p = TopicTracker(_FilePlugin(), path=path_progress, now=lambda: clock_p[0])
        tp = tracker_p.observe_watch(
            bvid="BV1prog0000001", title="手工木工教程 第1期", up_mid="900", up_name="木工老李",
            watch_id="w_p1",
        )
        clock_p[0] = BASE + timedelta(days=20)
        after_second = tracker_p.observe_watch(
            bvid="BV1prog0000002", title="手工木工教程 第2期", up_mid="900", up_name="木工老李",
            watch_id="w_p2",
        )
        self.assertEqual(after_second["last_progress_at"], "2026-12-21 10:00:00")
        clock_p[0] = BASE + timedelta(days=45)
        self.assertEqual(tracker_p.get_track(tp["id"])["status"], "active")
        clock_p[0] = BASE + timedelta(days=50)
        self.assertEqual(tracker_p.get_track(tp["id"])["status"], "archived")

        # 暂停不按无更新自动归档；恢复后重新计时。
        path_pause = os.path.join(self._tmp.name, "topic_pause.json")
        clock_s = [BASE]
        tracker_s = TopicTracker(_FilePlugin(), path=path_pause, now=lambda: clock_s[0])
        ts = tracker_s.observe_watch(**ORIGIN)
        tracker_s.pause(ts["id"])
        clock_s[0] = BASE + timedelta(days=40)
        self.assertEqual(tracker_s.get_track(ts["id"])["status"], "paused")
        tracker_s.resume(ts["id"])
        clock_s[0] = BASE + timedelta(days=40) + timedelta(days=30) - timedelta(seconds=1)
        self.assertEqual(tracker_s.get_track(ts["id"])["status"], "active")
        clock_s[0] = BASE + timedelta(days=40) + timedelta(days=30)
        self.assertEqual(tracker_s.get_track(ts["id"])["status"], "archived")

    # ── 持久化、坏数据、过期 ────────────────────────────────────────
    def test_持久化重载_坏JSON不崩_坏形状容错(self):
        tracker = self._tracker(now=BASE)
        track = tracker.observe_watch(**ORIGIN)
        # 模拟重启：新实例从磁盘重载，仍可关联同一追踪条目。
        reloaded = TopicTracker(self.plugin, path=self.path, now=BASE + timedelta(minutes=10))
        candidate = _candidate()
        reloaded.annotate_candidates([candidate], now=BASE + timedelta(minutes=10))
        self.assertEqual(candidate.get("_sequel_of"), "BV1origin00001")
        self.assertEqual(candidate.get("_sequel_track_id"), track["id"])
        self.assertEqual(reloaded.get_track(track["id"])["title"], ORIGIN["title"])

        # 坏 JSON：插件读取层留档并回退空状态，不崩、不误关联；之后还能重新写入。
        bad_path = os.path.join(self._tmp.name, "bad.json")
        with open(bad_path, "w", encoding="utf-8") as handle:
            handle.write("{这不是合法JSON")
        bad_tracker = TopicTracker(_FilePlugin(), path=bad_path, now=BASE)
        self.assertEqual(bad_tracker.list_tracks(), [])
        c_bad = _candidate()
        bad_tracker.annotate_candidates([c_bad], now=BASE)
        self.assertNotIn("_sequel_of", c_bad)
        self.assertTrue(any(".corrupt-" in name for name in os.listdir(self._tmp.name)))
        created = bad_tracker.observe_watch(**ORIGIN)
        self.assertIsNotNone(created)
        self.assertEqual(len(bad_tracker.list_tracks()), 1)

        # 形状不对（tracks 不是列表 / 列表混入垃圾）不崩。
        shape_path = os.path.join(self._tmp.name, "shape.json")
        for payload in ({"version": 1, "tracks": "坏数据"}, [1, "x", None, {"no_bvid": True}], 42):
            with open(shape_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            self.assertEqual(TopicTracker(_FilePlugin(), path=shape_path, now=BASE).list_tracks(), [])

        # 旧/精简记录：缺字段可归一化补全并参与匹配。
        legacy_path = os.path.join(self._tmp.name, "legacy.json")
        with open(legacy_path, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "tracks": [{
                "origin_bvid": "BV1legacy00001", "title": "自制键盘上集：外壳还卡着",
                "up_mid": "555", "up_name": "工匠小王", "status": "active",
            }]}, handle, ensure_ascii=False)
        legacy_tracker = TopicTracker(_FilePlugin(), path=legacy_path, now=BASE)
        loaded = legacy_tracker.list_tracks()
        self.assertEqual(len(loaded), 1)
        self.assertTrue(loaded[0]["id"])
        self.assertTrue(loaded[0]["keywords"])
        self.assertTrue(loaded[0]["open_question"])
        c_legacy = _candidate("BV1legacyseq01", "自制键盘下集", "555", "工匠小王")
        legacy_tracker.annotate_candidates([c_legacy], now=BASE)
        self.assertEqual(c_legacy.get("_sequel_of"), "BV1legacy00001")

    def test_时间过期边界与存储失败不影响主流程(self):
        expires = BASE + timedelta(hours=2)
        tracker = self._tracker(now=lambda: BASE)
        created = tracker.observe_watch(**ORIGIN, expires_at=expires)
        self.assertEqual(created["expires_at"], "2026-12-01 12:00:00")
        self.assertEqual(created["status"], "active")

        before = TopicTracker(self.plugin, path=self.path, now=expires - timedelta(seconds=1))
        near = _candidate("BV1expseq00001", "自制键盘下集", "555", "工匠小王")
        before.annotate_candidates([near], now=expires - timedelta(seconds=1))
        self.assertEqual(near.get("_sequel_of"), "BV1origin00001", "过期前一秒仍有效")

        at = TopicTracker(self.plugin, path=self.path, now=expires)
        boundary = _candidate("BV1expseq00002", "自制键盘下集", "555", "工匠小王")
        at.annotate_candidates([boundary], now=expires)
        self.assertNotIn("_sequel_of", boundary, "到过期时刻即失效")
        expired = at.get_track(created["id"])
        self.assertEqual(expired["status"], "ended")
        self.assertEqual(expired["end_reason"], "expired")
        self.assertEqual(expired["ended_at"], "2026-12-01 12:00:00")
        self.assertEqual(at.resume(created["id"])["status"], "ended", "过期结束不可恢复")

        # 存储异常：observe/annotate 安全包装不外抛，主流程不受影响。
        class _BrokenSave(_FilePlugin):
            def _save_json(self, *_args, **_kwargs):
                raise OSError("disk full")

        broken_path = os.path.join(self._tmp.name, "broken.json")
        broken = TopicTracker(_BrokenSave(), path=broken_path, now=BASE)
        self.assertIsNotNone(broken.observe_watch(**ORIGIN), "保存失败仍返回本次观察结果，不抛异常")
        c_broken = _candidate()
        # 直接调公开 annotate 也不抛（保存失败被记录为警告）。
        self.assertEqual(broken.annotate_candidates([c_broken], now=BASE), [c_broken])
        # 安全包装在完全坏掉的插件上也不外抛。
        class _Exploding(_MemPlugin):
            def _load_json(self, *_args, **_kwargs):
                raise RuntimeError("boom")

        safe_items = [_candidate()]
        self.assertEqual(annotate_candidates_safe(_Exploding(), safe_items), safe_items)
        self.assertNotIn("_sequel_of", safe_items[0])
        # 读取失败时安全包装按「未建档」处理即可，不外抛异常。
        observe_watch_safe(_Exploding(), **ORIGIN)

    # ── 主人反馈边界 ────────────────────────────────────────────────
    def test_主人拒收标记与钩子_续集不放行对外分享也不被内部标注(self):
        # 既有门：拒收标记的评价即使分数高、理由足也不推荐。
        bot = FlowBot({
            "ENABLE_OWNER_RECOMMEND": True,
            "RECOMMEND_OWNER_DELIVERY": "private_message",
            "RECOMMEND_OWNER_MIN_GAP_MINUTES": 0,
            "RECOMMEND_OWNER_DAILY_LIMIT": 3,
        })
        evaluation = {"recommend_owner": True, "recommend_reason": "机关很巧妙"}
        self.assertTrue(bot._can_recommend_owner(evaluation, 9.0, 0))
        self.assertFalse(bot._can_recommend_owner({**evaluation, "_owner_rejected": True}, 9.0, 0))
        self.assertFalse(bot._can_recommend_owner({**evaluation, "owner_rejected": True}, 9.0, 0))
        self.assertFalse(bot._can_recommend_owner({**evaluation, "_topic_owner_rejected": True}, 9.0, 0))
        # 原有推荐意图为 False 时，续集标注不会把它改成 True。
        tracker = TopicTracker(bot, path=config.TOPIC_TRACKING_FILE, now=BASE)
        track = tracker.observe_watch(**ORIGIN)
        candidate = _candidate()
        tracker.annotate_candidates([candidate], now=BASE)
        self.assertEqual(candidate.get("_sequel_of"), "BV1origin00001")
        self.assertNotIn("recommend_owner", candidate)
        self.assertFalse(bot._can_recommend_owner({"recommend_owner": False, "recommend_reason": ""}, 9.0, 0))

        # 候选自带 _owner_rejected：标注层不返回关联、不生成 hook。
        rejected_candidate = _candidate("BV1rej0000001", "自制键盘下集", "555", "工匠小王", _owner_rejected=True)
        self.assertIsNone(tracker.match_sequel(rejected_candidate))
        self.assertNotIn("_sequel_of", rejected_candidate)
        self.assertNotIn("_sequel_hook", rejected_candidate)
        self.assertTrue(topic_owner_rejected(bot, rejected_candidate, evaluation, strict=True))

        # 预留插件钩子：按主人拒收的题材/UP 拦截，候选不被标注，对外门也不放行。
        hook_candidate = _candidate("BV1rej0000002", "自制键盘下集", "555", "工匠小王")
        hook_bot = FlowBot({"ENABLE_OWNER_RECOMMEND": True, "RECOMMEND_OWNER_DELIVERY": "private_message"})
        hook_bot._is_topic_owner_rejected = lambda cand: str((cand or {}).get("up_mid")) == "555"
        hook_tracker = TopicTracker(hook_bot, path=config.TOPIC_TRACKING_FILE, now=BASE)
        hook_tracker.observe_watch(**ORIGIN)
        hook_tracker.annotate_candidates([hook_candidate], now=BASE)
        self.assertNotIn("_sequel_of", hook_candidate)
        self.assertNotIn("_sequel_hook", hook_candidate)
        self.assertTrue(topic_owner_rejected(hook_bot, hook_candidate, evaluation, strict=True))
        alias_bot = FlowBot({"ENABLE_OWNER_RECOMMEND": True, "RECOMMEND_OWNER_DELIVERY": "private_message"})
        alias_bot.is_owner_rejected = lambda cand: True
        self.assertTrue(topic_owner_rejected(alias_bot, hook_candidate, evaluation, strict=True))
        # 钩子异常：对外门保守拦截，内部标注按未拒收处理（不因钩子坏掉就崩）。
        boom_bot = FlowBot({"ENABLE_OWNER_RECOMMEND": True, "RECOMMEND_OWNER_DELIVERY": "private_message"})
        boom_bot._is_topic_owner_rejected = lambda cand: (_ for _ in ()).throw(RuntimeError("hook boom"))
        self.assertTrue(topic_owner_rejected(boom_bot, hook_candidate, evaluation, strict=True))
        self.assertFalse(topic_owner_rejected(boom_bot, hook_candidate, evaluation, strict=False))


# ── 异步：选片/观看/提示接线 ─────────────────────────────────────────
_FLOW_CONFIG = {
    "ENABLE_OWNER_RECOMMEND": False,
    "PROACTIVE_DAILY_LIMIT": 10,
    "PROACTIVE_VIDEO_COUNT": 2,
    "PROACTIVE_FOLLOW_UIDS": [],
    "PROACTIVE_LIKE": False,
    "PROACTIVE_COIN": False,
    "PROACTIVE_FAV": False,
    "PROACTIVE_COMMENT": False,
    "PROACTIVE_FOLLOW": False,
    "ENABLE_VIDEO_LONG_TERM_MEMORY": True,
}


class _FollowFlowBot(FlowBot):
    def __init__(self, config=None, *, feed_items=None, search_videos=None, **kwargs):
        super().__init__(config, **kwargs)
        self.feed_items = list(feed_items or [])
        self.search_videos = list(search_videos or [])
        self.search_queries = []

    async def get_following_updates(self, limit=20):
        return copy.deepcopy(self.feed_items)

    async def get_followings(self, mid=None):
        return []

    async def _get_up_latest_video(self, mid):
        return None

    async def _decide_proactive_search_queries(self, watch_log=None):
        if not self.search_videos:
            return []
        return ["续集搜索词"]

    async def _get_proactive_search_videos(self, keywords, limit, watched_bvids=None):
        self.search_queries.append((list(keywords or []), limit))
        return copy.deepcopy(self.search_videos)

    async def _seen_video_bvids(self):
        return set((self.files.get(config.SEEN_VIDEOS_FILE) or {}).keys())


def _feed_item(bvid, mid, title, up_name="工匠小王", **extra):
    item = {
        "dynamic_id": f"dyn-{bvid}",
        "up_name": up_name,
        "up_mid": str(mid),
        "type": "DYNAMIC_TYPE_AV",
        "text": "",
        "video_title": title,
        "video_bvid": bvid,
        "pubdate": 0,
    }
    item.update(extra)
    return item


class _WatchBot(VideoMixin):
    """只跑 _watch_video_and_save_memory 的最小替身。"""

    def __init__(self, *, analysis_basis="video_media", analysis_text="拆开外壳，卡扣还没装好。",
                 eval_result="default", seen_record=None, files=None):
        self.config = {"DEDE_USER_ID": "10001", "ENABLE_VIDEO_LONG_TERM_MEMORY": True}
        self.files = copy.deepcopy(files or {})
        self.analysis_basis = analysis_basis
        self.analysis_text = analysis_text
        self.seen_record = copy.deepcopy(seen_record)
        if eval_result == "default":
            eval_result = {
                "score": 8.5, "score_reason": "外壳卡扣讲得清楚", "mood": "开心",
                "review": "看出卡扣还差最后一扣", "comment": "卡扣那一段挺具体",
                "recommend_owner": False, "recommend_reason": "", "partition": "手工",
                "want_follow": False, "preference_signals": [], "search_keywords": [],
            }
        self.eval_result = eval_result
        self.analysis_calls = 0
        self.eval_calls = 0

    def _load_json(self, path, default=None):
        key = str(path)
        return copy.deepcopy(self.files.get(key, default))

    def _save_json(self, path, value):
        self.files[str(path)] = copy.deepcopy(value)

    async def _seen_video_record(self, bvid):
        return copy.deepcopy(self.seen_record)

    async def _mark_video_seen(self, bvid, info=None, source="watch", *, increment=True, watch_id=None):
        return True

    async def _analyze_video_with_vision(self, info):
        self.analysis_calls += 1
        info["analysis_basis"] = self.analysis_basis
        return self.analysis_text

    async def _evaluate_video(self, info, description):
        self.eval_calls += 1
        return copy.deepcopy(self.eval_result)

    async def _save_self_memory_record(self, *args, **kwargs):
        return None


def _detail(bvid, title):
    return {
        "bvid": bvid, "title": title, "oid": 4242, "desc": "系列制作过程",
        "owner_name": "工匠小王", "owner_mid": "555", "tname": "手工", "duration": 300, "pic": "",
    }


class SequelWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_关注候选标注_续集观看后记入seen并因下集自动结束(self):
        bot = _FollowFlowBot(
            _FLOW_CONFIG,
            feed_items=[_feed_item("BV1seq0000001", "555", "自制键盘下集：外壳终于装上了")],
        )
        tracker = TopicTracker(bot, path=config.TOPIC_TRACKING_FILE, now=datetime.now())
        track = tracker.observe_watch(
            bvid="BV1origin00001", title=ORIGIN["title"], up_mid="555", up_name="工匠小王",
            watch_id="w_origin_1",
        )
        # 只发现候选并标注：不写 seen、不耗额度、不发生观看。
        candidates = await bot._follow_candidates(
            4, {"fav": 0, "follow": 1, "search": 0, "pool": 0}, set()
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].get("_sequel_of"), "BV1origin00001")
        self.assertEqual(candidates[0].get("_sequel_track_id"), track["id"])
        self.assertIn("外壳终于装上了", candidates[0].get("_sequel_hook", ""))
        self.assertEqual(bot.analysis_calls, 0)
        self.assertEqual(bot.watch_entries(), [])
        self.assertEqual(bot.files[config.TOPIC_TRACKING_FILE]["tracks"][0]["seen_sequels"], [])
        self.assertNotIn(config.SEEN_VIDEOS_FILE, bot.files, "标注不写 seen_videos")

        with patch.object(proactive_module.random, "randint", return_value=40):
            result = await bot._run_proactive_inner(max_watch=1, request_id="req_c1_seq")
        self.assertEqual(result, "")
        entries = bot.watch_entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["bvid"], "BV1seq0000001")
        self.assertEqual(entry["sequel_of"], "BV1origin00001")
        self.assertEqual(entry["sequel_track_id"], track["id"])
        self.assertTrue(entry["sequel_hook"])
        self.assertIn("自制键盘上集", entry["sequel_hook"])
        self.assertEqual(bot.analysis_calls, 1)
        saved_tracks = bot.files[config.TOPIC_TRACKING_FILE]["tracks"]
        self.assertEqual(len(saved_tracks), 1, "下集不另建新追踪")
        saved = saved_tracks[0]
        self.assertEqual(saved["status"], "ended")
        self.assertEqual(saved["end_reason"], "goal_reached")
        self.assertEqual([item["bvid"] for item in saved["seen_sequels"]], ["BV1seq0000001"])
        self.assertEqual(saved["seen_sequels"][0]["watch_id"], entry["watch_id"])

    async def test_重复候选只观看入账一次_标注不产生二次观看(self):
        bot = _FollowFlowBot(
            _FLOW_CONFIG,
            feed_items=[_feed_item("BV1seq0000002", "555", "从零做键盘 第2期：轴体到货")],
            search_videos=[{
                "bvid": "BV1seq0000002", "title": "从零做键盘 第2期：轴体到货",
                "up_name": "工匠小王", "up_mid": "555", "desc": "", "pubdate": 0,
            }],
        )
        tracker = TopicTracker(bot, path=config.TOPIC_TRACKING_FILE, now=datetime.now())
        track = tracker.observe_watch(
            bvid="BV1origin00002", title="从零做键盘 第1期：外壳卡住了", up_mid="555", up_name="工匠小王",
            watch_id="w_origin_2",
        )
        self.assertEqual(track["status"], "active")
        with patch.object(proactive_module.random, "randint", return_value=40):
            result = await bot._run_proactive_inner(max_watch=2, request_id="req_c1_dup")
        self.assertEqual(result, "")
        self.assertEqual(bot.search_queries, [(["续集搜索词"], 5)], "搜索候选仍走原有取数")
        self.assertEqual(bot.analysis_calls, 1, "同一 BV 不因重复候选被二次分析")
        self.assertEqual(bot.eval_calls, 1)
        entries = bot.watch_entries()
        self.assertEqual(len(entries), 1, "只产生一次观看入账")
        self.assertEqual(entries[0]["bvid"], "BV1seq0000002")
        self.assertEqual(entries[0]["sequel_of"], "BV1origin00002")
        self.assertTrue(entries[0]["sequel_hook"])
        saved = bot.files[config.TOPIC_TRACKING_FILE]["tracks"][0]
        self.assertEqual(saved["status"], "active", "第2期非收尾，保留等待下集")
        self.assertEqual(saved["last_episode"], 2)
        self.assertEqual([item["bvid"] for item in saved["seen_sequels"]], ["BV1seq0000002"])
        self.assertEqual(len(bot.files[config.TOPIC_TRACKING_FILE]["tracks"]), 1)

    async def test_分享观看成功出口建档_缓存仅痕迹评价失败不建档(self):
        title = "自制键盘上集：外壳还卡着"
        bot = _WatchBot()
        result = await bot._watch_video_and_save_memory(
            "BV1origin00001", video_info=_detail("BV1origin00001", title), watch_id="w_share_1",
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["evaluated"])
        self.assertEqual(bot.eval_calls, 1, "追踪只用确定性规则，不新增模型调用")
        tracks = bot.files[config.TOPIC_TRACKING_FILE]["tracks"]
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["origin_bvid"], "BV1origin00001")
        self.assertEqual(tracks[0]["status"], "active")
        self.assertEqual(tracks[0]["title"], title)

        # 重复观看（命中短期缓存）：不重复建档、不重复记续集。
        again = await bot._watch_video_and_save_memory(
            "BV1origin00001", video_info=_detail("BV1origin00001", title), watch_id="w_share_2",
        )
        self.assertTrue(again["ok"])
        self.assertTrue(again["from_cache"])
        self.assertEqual(len(bot.files[config.TOPIC_TRACKING_FILE]["tracks"]), 1)

        # 评价失败：不建档。
        failed_bot = _WatchBot(eval_result=None)
        failed = await failed_bot._watch_video_and_save_memory(
            "BV1fail0000001", video_info=_detail("BV1fail0000001", title), watch_id="w_fail",
        )
        self.assertTrue(failed["ok"])
        self.assertFalse(failed["evaluated"])
        self.assertEqual((failed_bot.files.get(config.TOPIC_TRACKING_FILE) or {}).get("tracks", []), [])

        # 仅元数据（无正向内容证据）：不建档。
        metadata_bot = _WatchBot(analysis_basis="metadata", analysis_text="只有标题与简介")
        await metadata_bot._watch_video_and_save_memory(
            "BV1meta0000001", video_info=_detail("BV1meta0000001", title), watch_id="w_meta_only",
        )
        self.assertEqual((metadata_bot.files.get(config.TOPIC_TRACKING_FILE) or {}).get("tracks", []), [])

        # 仅旧观看痕迹（seen_only）：不建档。
        seen_bot = _WatchBot(seen_record={"title": "旧痕迹", "bvid": "BV1seen0000001"})
        seen = await seen_bot._watch_video_and_save_memory(
            "BV1seen0000001", video_info=_detail("BV1seen0000001", title), watch_id="w_seen_only",
        )
        self.assertTrue(seen["seen_only"])
        self.assertEqual((seen_bot.files.get(config.TOPIC_TRACKING_FILE) or {}).get("tracks", []), [])

        # 只读缓存（另一实例已有内容缓存）：不建档。
        cached_files = {config.VIDEO_MEMORY_FILE: {
            "BV1cache000001": {
                "bvid": "BV1cache000001", "title": title, "analysis": "上次真实字幕摘要",
                "summary": "上次真实字幕摘要", "analysis_basis": "subtitles",
                "content_analyzed": True, "score": 8.0, "evaluation_status": "ok",
                "watch_id": "w_cached_old",
            },
        }}
        cached_bot = _WatchBot(files=cached_files)
        cached = await cached_bot._watch_video_and_save_memory(
            "BV1cache000001", video_info=_detail("BV1cache000001", title), watch_id="w_cache_read",
        )
        self.assertTrue(cached["from_cache"])
        self.assertEqual((cached_bot.files.get(config.TOPIC_TRACKING_FILE) or {}).get("tracks", []), [])

    async def test_评测提示与陪伴提示只在有hook时出现(self):
        evaluation_json = {
            "score": 8.5, "score_reason": "外壳卡扣讲得清楚", "comment": "卡扣挺具体",
            "mood": "开心", "review": "看出卡扣最后才扣上", "want_follow": False,
            "recommend_owner": False, "recommend_reason": "", "partition": "手工",
            "preference_signals": [], "search_keywords": [],
        }

        class _PromptBot(ProactiveMixin):
            def __init__(self):
                self.config = {
                    "OWNER_NAME": "主人", "ENABLE_MOOD": False,
                    "DEDE_USER_ID": "10001", "ENABLE_VIDEO_LONG_TERM_MEMORY": True,
                }
                self.files = {}
                self.prompts = []

            def _load_json(self, path, default=None):
                return copy.deepcopy(self.files.get(str(path), default))

            def _save_json(self, path, value):
                self.files[str(path)] = copy.deepcopy(value)

            async def _get_system_prompt(self):
                return "persona"

            def _format_recent_taste_summary(self, watch_log=None):
                return "（无）"

            def _format_recent_preference_summary(self, watch_log=None):
                return "（无）"

            def _get_today_mood(self):
                return ("平静", "")

            async def _owner_recommendation_context(self, query_text):
                return ""

            async def _generation_llm_call(self, prompt, **kwargs):
                self.prompts.append(prompt)
                return json.dumps(evaluation_json, ensure_ascii=False)

            async def _llm_call(self, prompt, **kwargs):
                return await self._generation_llm_call(prompt, **kwargs)

        hook = "上次看《自制键盘上集：外壳还卡着》时留下的线索：自制键盘接下来的内容。"
        prompt_bot = _PromptBot()
        hooked_info = {
            "title": "自制键盘下集：外壳终于装上了", "up_name": "工匠小王", "desc": "",
            "analysis_basis": "video_media", "content_analyzed": True, "_sequel_hook": hook,
        }
        ev = await prompt_bot._evaluate_video_inner(hooked_info, "从零安装外壳，最后把卡扣扣上。")
        self.assertEqual(ev["score"], 8.5)
        hooked_prompt = prompt_bot.prompts[0]
        self.assertIn("上次观看的延续", hooked_prompt)
        self.assertIn(hook, hooked_prompt)
        self.assertIn("只作背景线索", hooked_prompt)
        self.assertIn("没看到或没证据就不要说已经接上", hooked_prompt)

        plain_bot = _PromptBot()
        plain_info = dict(hooked_info)
        plain_info.pop("_sequel_hook")
        await plain_bot._evaluate_video_inner(plain_info, "从零安装外壳，最后把卡扣扣上。")
        plain_prompt = plain_bot.prompts[0]
        self.assertNotIn("上次观看的延续", plain_prompt)
        self.assertNotIn("只作背景线索", plain_prompt)

        entry = {
            "title": "自制键盘下集", "up_name": "工匠小王", "tname": "手工",
            "content_summary": "外壳装好了", "score": 8.5, "comment": "不错", "review": "看懂了",
            "sequel_hook": hook,
        }
        pc_prompt = ProactiveMixin._build_pc_watch_prompt(entry)
        self.assertIn(f"上次的线索：{hook}", pc_prompt)
        plain_pc_prompt = ProactiveMixin._build_pc_watch_prompt({**entry, "sequel_hook": ""})
        self.assertNotIn("上次的线索", plain_pc_prompt)

    async def test_拒收钩子在主动流程中拦住对外推荐(self):
        evaluation = {
            "score": 8.5, "score_reason": "榫卯演示清楚", "mood": "开心", "review": "看懂了榫头",
            "comment": "榫卯那段讲得明白", "want_follow": False, "recommend_owner": True,
            "recommend_reason": "这个机关很巧妙", "partition": "手工",
            "preference_signals": [], "search_keywords": [],
        }

        def make_bot():
            return FlowBot(
                {
                    "PROACTIVE_FOLLOW_UIDS": ["555"],
                    "RECOMMEND_OWNER_MIN_GAP_MINUTES": 0,
                    "ENABLE_OWNER_RECOMMEND": True,
                    "RECOMMEND_OWNER_DELIVERY": "private_message",
                    "PROACTIVE_COMMENT": False,
                    "PROACTIVE_COIN": False,
                    "PROACTIVE_FAV": False,
                    "PROACTIVE_LIKE": False,
                    "PROACTIVE_FOLLOW": False,
                },
                evaluation=evaluation,
                owner_rec_text="这个抽屉机关真巧妙",
            )

        baseline = make_bot()
        with patch.object(proactive_module.random, "randint", return_value=40):
            self.assertEqual(await baseline.run_normal(max_watch=1), "")
        self.assertEqual(len(baseline.writes_named("private_message")), 1, "对照：未拒收时会分享")
        self.assertTrue(any("推荐给主人" in action for action in baseline.watch_entries()[0]["actions"]))

        blocked = make_bot()
        blocked._is_topic_owner_rejected = lambda candidate: True
        with patch.object(proactive_module.random, "randint", return_value=40):
            self.assertEqual(await blocked.run_normal(max_watch=1), "")
        self.assertEqual(blocked.writes_named("private_message"), [], "主人拒收的题材不因评价高分/续集而外推")
        self.assertFalse(any("推荐给主人" in action for action in blocked.watch_entries()[0]["actions"]))


if __name__ == "__main__":
    unittest.main()
