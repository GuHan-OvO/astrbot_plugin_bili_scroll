"""A5 标识层：watch_id / request_id / attempt_id 贯穿历史、归档、详情、补评、自检。"""

import asyncio
import copy
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import config, history, identity, trial, watch_log  # noqa: E402
from core.selftest import _watch_identity_report  # noqa: E402


class _DiskPlugin:
    """真实读写临时目录的插件替身（复刻 UtilsMixin 的两个持久化方法）。"""

    def __init__(self, root):
        self.root = Path(root)
        self.config = {}

    def _load_json(self, path, default=None):
        try:
            with open(path, encoding="utf-8") as fp:
                return json.load(fp)
        except Exception:
            return [] if default is None else default

    def _save_json(self, path, data):
        os.makedirs(os.path.dirname(str(path)) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False)


class IdentityBasicsTests(unittest.TestCase):
    def test_request_id每次不同(self):
        ids = {identity.new_request_id("trial_live") for _ in range(20)}
        self.assertEqual(len(ids), 20)
        self.assertTrue(all(identity.is_request_id(item) for item in ids))
        self.assertTrue(all(item.startswith("req_trial_live_") for item in ids))

    def test_显式重看生成新watch_id(self):
        first = identity.new_watch_id(account="42", bvid="BV1xx411c7mD", part=1)
        second = identity.new_watch_id(account="42", bvid="BV1xx411c7mD", part=1)
        self.assertNotEqual(first, second)
        self.assertTrue(identity.is_watch_id(first))
        # 作用域键覆盖账号 + 稿件 + 分P
        self.assertNotEqual(
            identity.watch_scope_key("42", "BV1xx411c7mD", 1),
            identity.watch_scope_key("43", "BV1xx411c7mD", 1),
        )
        self.assertNotEqual(
            identity.watch_scope_key("42", "BV1xx411c7mD", 1),
            identity.watch_scope_key("42", "BV1xx411c7mD", 2),
        )
        self.assertNotEqual(
            identity.watch_scope_key("42", "BV1xx411c7mD", 1),
            identity.watch_scope_key("42", "BV2xx411c7mD", 1),
        )
        self.assertEqual(identity.normalize_part("2"), 2)
        self.assertEqual(identity.normalize_part(None), 1)

    def test_attempt_id标识每次尝试(self):
        one = identity.new_attempt_id("w_1", "reevaluate")
        two = identity.new_attempt_id("w_1", "reevaluate")
        self.assertNotEqual(one, two)
        self.assertTrue(identity.is_attempt_id(one))

    def test_存量无watch_id只读迁移映射(self):
        entries = [
            {"time": "2026-10-01 10:00", "bvid": "BV1", "title": "a"},
            {"time": "2026-10-01 10:00", "bvid": "BV1", "title": "a"},
            {"time": "2026-10-02 10:00", "bvid": "BV2", "title": "b"},
            {"time": "2026-10-03 10:00", "bvid": "BV3", "title": "c", "watch_id": "w_keep"},
        ]
        before = copy.deepcopy(entries)
        plan = identity.build_watch_migration_map(entries)
        self.assertEqual(entries, before, "映射必须只读，不能改入参")
        self.assertTrue(plan["read_only"])
        self.assertEqual(plan["total"], 4)
        self.assertEqual(plan["missing_watch_id"], 3)
        self.assertEqual(plan["ambiguous"], 2)
        items = plan["items"]
        self.assertTrue(items[0]["ambiguous"] and items[1]["ambiguous"])
        self.assertEqual(items[0]["proposed_watch_id"], "")
        self.assertEqual(items[1]["proposed_watch_id"], "")
        self.assertTrue(items[2]["proposed_watch_id"].startswith("legacy:"))
        self.assertTrue(items[2]["legacy"])
        self.assertEqual(items[3]["watch_id"], "w_keep")
        self.assertFalse(items[3]["legacy"])


class WatchLogIdentityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.active = str(self.root / "watch_log.json")
        self.archive = self.root / "watch_log_archive"
        self._patches = [
            patch.object(watch_log, "WATCH_LOG_FILE", self.active),
            patch.object(watch_log, "archive_dir", lambda: str(self.archive)),
        ]
        for item in self._patches:
            item.start()
        self.plugin = _DiskPlugin(self.root)

    def tearDown(self):
        for item in reversed(self._patches):
            item.stop()
        self._tmp.cleanup()

    @staticmethod
    def _entry(bvid="BV1", watch_id="w1", time_text="2026-10-01 10:00", score=None):
        row = {"time": time_text, "bvid": bvid, "title": "t", "watch_id": watch_id}
        if score is not None:
            row["score"] = score
        return row

    def test_同分钟同BV两次真实观看不合并(self):
        watch_log.append_watch_entry(self.plugin, self._entry("BV1", "w1", score=5), cap=1)
        watch_log.append_watch_entry(self.plugin, self._entry("BV1", "w2", score=9), cap=1)
        rows = watch_log.load_watch_entries(self.plugin)
        self.assertEqual([r["watch_id"] for r in rows], ["w1", "w2"])
        self.assertEqual([r["score"] for r in rows], [5, 9])
        self.assertEqual(watch_log.watch_entry_count(self.plugin), 2)
        archived = self.plugin._load_json(os.path.join(self.archive, "2026-10.json"), [])
        self.assertEqual([r["watch_id"] for r in archived], ["w1"])

    def test_归档幂等按watch_id区分(self):
        watch_log.append_watch_entry(self.plugin, self._entry("BV1", "w1"), cap=1)
        watch_log.append_watch_entry(self.plugin, self._entry("BV1", "w2"), cap=1)
        watch_log._archive_entries(self.plugin, [self._entry("BV1", "w1")])
        watch_log._archive_entries(self.plugin, [self._entry("BV1", "w3")])
        archived = self.plugin._load_json(os.path.join(self.archive, "2026-10.json"), [])
        self.assertEqual([r["watch_id"] for r in archived], ["w1", "w3"])

    def test_旧记录无watch_id仍按旧口径回退合并(self):
        plugin = self.plugin
        plugin._save_json(self.active, [
            {"time": "2026-10-01 10:00", "bvid": "BVold", "score": 3},
        ])
        rows = watch_log.load_watch_entries(plugin)
        self.assertEqual(len(rows), 1)
        # 新记录即使同分钟同 BV 也单独保留
        watch_log.append_watch_entry(plugin, self._entry("BVold", "wnew"), cap=10)
        rows = watch_log.load_watch_entries(plugin)
        self.assertEqual(len(rows), 2)
        self.assertEqual(len([r for r in rows if not r.get("watch_id")]), 1)

    def test_按watch_id更新只命中那一次且能改归档(self):
        watch_log.append_watch_entry(self.plugin, self._entry("BV1", "w1", score=5), cap=1)
        watch_log.append_watch_entry(self.plugin, self._entry("BV1", "w2", score=9), cap=1)
        self.assertTrue(watch_log.update_watch_entry(self.plugin, "BV1", {"score": 8}, watch_id="w1"))
        rows = watch_log.load_watch_entries(self.plugin)
        by_id = {r["watch_id"]: r for r in rows}
        self.assertEqual(by_id["w1"]["score"], 8)
        self.assertEqual(by_id["w2"]["score"], 9)
        archived = self.plugin._load_json(os.path.join(self.archive, "2026-10.json"), [])
        self.assertEqual(archived[0]["score"], 8)

    def test_不存在的watch_id不回退改同BV(self):
        watch_log.append_watch_entry(self.plugin, self._entry("BV1", "w1", score=5), cap=10)
        self.assertFalse(watch_log.update_watch_entry(self.plugin, "BV1", {"score": 1}, watch_id="w_missing"))
        rows = watch_log.load_watch_entries(self.plugin)
        self.assertEqual(rows[0]["score"], 5)

    def test_旧记录按时间精确更新且重复时不猜(self):
        rows = [
            {"time": "2026-10-01 10:00", "bvid": "BV1", "evaluation_status": "failed"},
            {"time": "2026-10-02 10:00", "bvid": "BV1", "evaluation_status": ""},
        ]
        self.plugin._save_json(self.active, rows)
        self.assertTrue(watch_log.update_watch_entry(
            self.plugin, "BV1", {"evaluation_status": ""}, entry_time="2026-10-01 10:00"
        ))
        stored = self.plugin._load_json(self.active, [])
        self.assertEqual(stored[0]["evaluation_status"], "")
        self.assertEqual(stored[1]["evaluation_status"], "")
        # 同一 (time,bvid) 两条旧记录无法唯一判定：不动
        stored.append({"time": "2026-10-01 10:00", "bvid": "BV1", "evaluation_status": "failed"})
        self.plugin._save_json(self.active, stored)
        self.assertFalse(watch_log.update_watch_entry(
            self.plugin, "BV1", {"evaluation_status": "X"}, entry_time="2026-10-01 10:00"
        ))
        after = self.plugin._load_json(self.active, [])
        self.assertTrue(all(r.get("evaluation_status") != "X" for r in after))


class HistoryIdentityTests(unittest.TestCase):
    def _rows(self):
        return [
            {"time": "2026-10-01 10:00", "bvid": "BV9", "watch_id": "w_old", "title": "第一次",
             "score": 5.0, "score_reason": "旧感想", "actions": []},
            {"time": "2026-10-01 10:00", "bvid": "BV9", "watch_id": "w_new", "title": "第二次",
             "score": 9.0, "score_reason": "新感想", "actions": []},
            {"time": "2026-10-01 10:00", "bvid": "BVold", "title": "旧数据", "score": 7.0},
        ]

    def test_详情按watch_id精确命中不取同BV最新(self):
        rows = self._rows()
        hit = history.find_entry(rows, "BV9", watch_id="w_old")
        self.assertEqual(hit["title"], "第一次")
        self.assertEqual(hit["score"], 5.0)
        self.assertEqual(hit["watch_id"], "w_old")
        self.assertEqual(hit["seen_times"], 2)
        # 旧卡片更新只命中原 watch_id
        self.assertEqual(history.find_entry(rows, "BV9", watch_id="w_new")["title"], "第二次")
        self.assertIsNone(history.find_entry(rows, "BV9", watch_id="w_missing"))

    def test_无watch_id时回退旧口径并标旧数据(self):
        rows = self._rows()
        legacy = history.find_entry(rows, "BVold")
        self.assertEqual(legacy["title"], "旧数据")
        self.assertTrue(legacy["legacy_record"])
        latest = history.find_entry(rows, "BV9")
        self.assertEqual(latest["watch_id"], "w_new", "旧口径按 BV 取最新仍可用")

    def test_列表条目带watch_id供前端定位(self):
        out = history.query_history(self._rows(), limit=10)
        by_title = {item["title"]: item for item in out["items"]}
        self.assertEqual(by_title["第一次"]["watch_id"], "w_old")
        self.assertEqual(by_title["第二次"]["watch_id"], "w_new")
        self.assertTrue(by_title["旧数据"]["legacy_record"])
        self.assertFalse(by_title["第一次"]["legacy_record"])


class _TrialPlugin:
    def __init__(self, root, rows=None):
        self.root = Path(root)
        self.config = {}
        self.files = {"watch_log.json": list(rows or [])}

    def _load_json(self, path, default=None):
        name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
        return self.files.get(name, default)

    def _save_json(self, path, value):
        name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
        self.files[name] = value

    async def _run_proactive(self, max_watch=None, max_comment=None, request_id="", **_kw):
        self._rid = request_id


class TrialIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_真跑只认本轮request_id收据_并发追加也不串(self):
        plugin = _TrialPlugin(tempfile.gettempdir(), rows=[
            {"time": "2026-10-01 09:00", "bvid": "BVold", "request_id": "req_old", "score": 3},
        ])
        async def fake_run(max_watch=None, request_id="", **kwargs):
            rows = plugin.files["watch_log.json"]
            rows.append({"time": "2026-10-01 10:00", "bvid": "BVmine", "request_id": request_id,
                         "watch_id": "w_mine", "score": 8.2, "comment": "短评", "actions": [],
                         "posted_comment": "实发原文", "comment_status": "accepted", "comment_rpid": 77})
            rows.append({"time": "2026-10-01 10:01", "bvid": "BVother", "request_id": "req_other", "score": 9})
        plugin._run_proactive = fake_run
        with patch.object(trial, "LIVE_COOLDOWN_SECONDS", 0):
            started = trial.start_live(plugin)
            self.assertTrue(started["started"])
            await asyncio.sleep(0.05)
        state = trial.live_status(plugin)
        self.assertFalse(state["running"])
        self.assertEqual(state["watched"]["bvid"], "BVmine", "不能被后追加的别的任务顶掉")
        self.assertEqual(state["watched"]["watch_id"], "w_mine")
        self.assertEqual(state["status"], "ok")
        self.assertEqual(state["request_id"], started["request_id"])

    async def test_列表封顶滚动后仍能读到本轮收据(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = _DiskPlugin(tmp)
            active = os.path.join(tmp, "watch_log.json")
            archive = os.path.join(tmp, "watch_log_archive")
            with patch.object(watch_log, "WATCH_LOG_FILE", active), \
                 patch.object(watch_log, "archive_dir", lambda: archive):
                for i in range(3):
                    watch_log.append_watch_entry(plugin, {
                        "time": f"2026-10-0{i + 1} 10:00", "bvid": f"BV{i}",
                        "request_id": f"req_{i}",
                    }, cap=2)
                hit = trial._watched_for_request(plugin, "req_0")
                self.assertIsNotNone(hit, "已被归档的本轮收据仍要找到")
                self.assertEqual(hit["bvid"], "BV0")

    async def test_自检展示短评实发受理可见性分列(self):
        plugin = _TrialPlugin(tempfile.gettempdir(), rows=[])
        plugin.files["comment_verify_log.json"] = [
            {"rpid": 77, "state": "visible", "phase": "confirm"},
        ]
        async def fake_run(max_watch=None, request_id="", **kwargs):
            plugin.files["watch_log.json"].append({
                "time": "2026-10-01 10:00", "bvid": "BVmine", "request_id": request_id,
                "watch_id": "w_mine", "score": 8.2, "comment": "观看短评",
                "posted_comment": "实发原文内容", "comment_status": "accepted",
                "comment_rpid": 77, "actions": ["💬评论"],
            })
        plugin._run_proactive = fake_run
        with patch.object(trial, "LIVE_COOLDOWN_SECONDS", 0):
            trial.start_live(plugin)
            await asyncio.sleep(0.05)
        watched = trial.live_status(plugin)["watched"]
        self.assertEqual(watched["comment"], "观看短评")
        self.assertEqual(watched["posted_comment"], "实发原文内容")
        self.assertTrue(watched["platform_accepted"])
        self.assertEqual(watched["comment_rpid"], 77)
        self.assertEqual(watched["visibility"], "visible")
        self.assertFalse(watched["failed"])

    async def test_评价失败状态不冒充完成(self):
        plugin = _TrialPlugin(tempfile.gettempdir(), rows=[])
        async def fake_run(max_watch=None, request_id="", **kwargs):
            plugin.files["watch_log.json"].append({
                "time": "2026-10-01 10:00", "bvid": "BVfail", "request_id": request_id,
                "watch_id": "w_fail", "score": 0, "evaluation_status": "failed",
                "comment": "评价失败",
            })
        plugin._run_proactive = fake_run
        with patch.object(trial, "LIVE_COOLDOWN_SECONDS", 0):
            trial.start_live(plugin)
            await asyncio.sleep(0.05)
        state = trial.live_status(plugin)
        self.assertEqual(state["status"], "evaluation_failed")
        self.assertTrue(state["watched"]["failed"])
        self.assertEqual(state["watched"]["posted_comment"], "")
        self.assertEqual(state["watched"]["comment_status"], "not_attempted")
        self.assertIsNone(state["watched"]["platform_accepted"])

    async def test_后台异常状态为error(self):
        plugin = _TrialPlugin(tempfile.gettempdir(), rows=[])
        async def boom(*a, **k):
            raise RuntimeError("炸了")
        plugin._run_proactive = boom
        with patch.object(trial, "LIVE_COOLDOWN_SECONDS", 0):
            trial.start_live(plugin)
            await asyncio.sleep(0.05)
        self.assertEqual(trial.live_status(plugin)["status"], "error")


class SelfCheckReportTests(unittest.TestCase):
    def test_自检存储报告区分新标识与旧数据口径(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = _DiskPlugin(tmp)
            active = os.path.join(tmp, "watch_log.json")
            plugin._save_json(active, [
                {"time": "2026-10-01 10:00", "bvid": "BV1", "watch_id": "w1"},
                {"time": "2026-10-02 10:00", "bvid": "BV2"},
            ])
            with patch.object(watch_log, "WATCH_LOG_FILE", active):
                report = _watch_identity_report(plugin)
            self.assertEqual(report["identified"], 1)
            self.assertEqual(report["legacy"], 1)
            self.assertEqual(report["latest"]["bvid"], "BV2")
            self.assertTrue(report["latest"]["legacy_record"])
            self.assertFalse(report["latest"]["failed"])


class FrontendIdentityTests(unittest.TestCase):
    def test_历史前端按watch_id定位详情和补评(self):
        source = (ROOT / "pages" / "bilibot" / "views" / "history.js").read_text(encoding="utf-8")
        self.assertIn("item.watch_id || item.bvid", source)
        self.assertIn("watch_id: text", source)
        self.assertIn("history/detail", source)
        self.assertIn("history/retry", source)

    def test_自检前端分列短评实发受理可见性且失败不标绿(self):
        source = (ROOT / "pages" / "bilibot" / "views" / "selftest.js").read_text(encoding="utf-8")
        for token in ("观看短评", "实发原文", "平台受理", "可见性", "evaluationFailed", "VISIBILITY_LABELS"):
            self.assertIn(token, source)
        self.assertIn("watched.failed ? \"评价失败\"", source)


if __name__ == "__main__":
    unittest.main()
