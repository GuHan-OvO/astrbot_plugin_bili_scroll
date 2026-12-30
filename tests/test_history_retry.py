"""补评（原失败重试）：按 watch_id 定位原观看，沿用原时间与依据，不重下、不追补互动。"""

import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import config  # noqa: E402
from core.trial import RETRY_MAX_PARALLEL, retry_status, start_retry  # noqa: E402

BV = "BV1AaBbCcDd"
WATCH_ID = "w_1700000000000000000_abc12345"


def _row(**over):
    row = {
        "time": "2026-11-30 09:19",
        "bvid": BV,
        "title": "木工视频",
        "up_name": "工匠",
        "watch_id": WATCH_ID,
        "attempt_id": "att_watch_old",
        "request_id": "req_old",
        "evaluation_status": "failed",
        "diagnostic": {"stage": "evaluation_schema"},
        "analysis_basis": "subtitles",
        "content_analyzed": True,
        "content_summary": "先切木料再做榫卯。",
        "comment": "评价失败",
        "actions": [],
    }
    row.update(over)
    return row


class FakePlugin:
    def __init__(self, result=None, rows=None, cache=None, raises=None):
        self.config = {}
        self._result = result or {
            "score": 8.5, "score_reason": "结构清楚", "mood": "开心",
            "review": "榫卯那段讲得明白", "comment": "榫卯讲得清楚",
        }
        self.raises = raises
        self.files = {
            config.WATCH_LOG_FILE: list(rows if rows is not None else [_row()]),
            config.VIDEO_MEMORY_FILE: dict(cache if cache is not None else {BV: {
                "bvid": BV, "title": "木工视频", "analysis": "先切木料再做榫卯。",
                "summary": "先切木料再做榫卯。", "analysis_basis": "subtitles",
                "content_analyzed": True, "watch_id": WATCH_ID,
                "time": "2026-11-30 09:19", "source": "proactive_watch",
            }}),
        }
        self.watch_calls = []
        self.evaluate_calls = []
        self.interaction_calls = []

    def _load_json(self, path, default=None):
        return self.files.get(path, default)

    def _save_json(self, path, value):
        self.files[path] = value

    async def _watch_video_and_save_memory(self, *args, **kwargs):
        self.watch_calls.append((args, kwargs))
        raise AssertionError("补评不应重新下载/观看")

    async def _evaluate_video(self, info, description):
        self.evaluate_calls.append((dict(info), description))
        if self.raises:
            raise self.raises
        return dict(self._result) if self._result else None


class StartRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_无效key直接拒绝(self):
        plugin = FakePlugin()
        for bad in ("", "  ", "不是BV号", "av123"):
            res = start_retry(plugin, bad)
            self.assertFalse(res["started"], bad)
            self.assertEqual(res["reason"], "bvid 无效")
        self.assertEqual(plugin.evaluate_calls, [])

    async def test_正常补评沿用原watch_id时间与原依据(self):
        plugin = FakePlugin()
        res = start_retry(plugin, WATCH_ID)
        self.assertTrue(res["started"])
        await asyncio.sleep(0.05)
        self.assertEqual(plugin.watch_calls, [], "补评不重下、不重看")
        self.assertEqual(plugin.interaction_calls, [], "补评不追补互动")
        self.assertEqual(len(plugin.evaluate_calls), 1)
        info, description = plugin.evaluate_calls[0]
        self.assertEqual(info["analysis_basis"], "subtitles")
        self.assertEqual(description, "先切木料再做榫卯。")
        result = retry_status(plugin)["results"][WATCH_ID]
        self.assertTrue(result["ok"])
        self.assertTrue(result["folded"])
        self.assertEqual(result["watch_id"], WATCH_ID)
        rows = plugin.files[config.WATCH_LOG_FILE]
        self.assertEqual(len(rows), 1, "回写原记录，不新增一条")
        after = rows[0]
        self.assertEqual(after["watch_id"], WATCH_ID)
        self.assertEqual(after["time"], "2026-11-30 09:19", "不改原观看时间")
        self.assertEqual(after["evaluation_status"], "")
        self.assertEqual(after["score"], 8.5)
        self.assertEqual(after["review"], "榫卯那段讲得明白")
        self.assertIsNone(after["diagnostic"])
        self.assertNotEqual(after["attempt_id"], "att_watch_old", "补评生成新的 attempt_id")
        self.assertEqual(after["actions"], [])
        self.assertEqual(plugin.files[config.VIDEO_MEMORY_FILE][BV]["watch_id"], WATCH_ID)

    async def test_旧口径bvid也能补评最近的失败记录(self):
        legacy = _row(watch_id="", attempt_id="", time="2026-11-29 08:00")
        newer_ok = _row(watch_id="w_other", evaluation_status="", score=7.0, time="2026-11-30 09:00")
        plugin = FakePlugin(rows=[legacy, newer_ok], cache={BV: {
            "bvid": BV, "analysis": "先切木料再做榫卯。", "analysis_basis": "subtitles",
            "content_analyzed": True, "watch_id": "", "time": "2026-11-29 08:00",
        }})
        res = start_retry(plugin, BV)
        self.assertTrue(res["started"])
        await asyncio.sleep(0.05)
        rows = plugin.files[config.WATCH_LOG_FILE]
        self.assertEqual(rows[0]["watch_id"], "", "旧记录保持原样（旧数据口径）")
        self.assertEqual(rows[0]["time"], "2026-11-29 08:00")
        self.assertEqual(rows[0]["evaluation_status"], "")
        self.assertEqual(rows[1]["watch_id"], "w_other")
        self.assertEqual(rows[1]["score"], 7.0, "不能覆写另一次观看")

    async def test_只命中指定watch_id不误改同BV同分钟另一次(self):
        first = _row(watch_id="w_first", time="2026-11-30 09:19", evaluation_status="failed")
        second = _row(watch_id="w_second", time="2026-11-30 09:19", evaluation_status="failed",
                      content_summary="另一次观看内容")
        plugin = FakePlugin(rows=[first, second], cache={})
        res = start_retry(plugin, "w_second")
        self.assertTrue(res["started"])
        await asyncio.sleep(0.05)
        rows = plugin.files[config.WATCH_LOG_FILE]
        self.assertEqual(rows[0]["evaluation_status"], "failed", "另一次观看不受影响")
        self.assertEqual(rows[1]["watch_id"], "w_second")
        self.assertEqual(rows[1]["evaluation_status"], "")
        self.assertEqual(rows[0]["time"], rows[1]["time"])

    async def test_没有内容依据不重下不评分(self):
        plugin = FakePlugin(rows=[_row(analysis_basis="metadata", content_summary="只有简介")], cache={})
        start_retry(plugin, WATCH_ID)
        await asyncio.sleep(0.05)
        result = retry_status(plugin)["results"][WATCH_ID]
        self.assertFalse(result["ok"])
        self.assertIn("未重新下载", result["message"])
        self.assertEqual(plugin.evaluate_calls, [])
        self.assertEqual(plugin.watch_calls, [])

    async def test_同一条不重复启动(self):
        plugin = FakePlugin()
        plugin._trial_retry_state = {
            "running": {WATCH_ID: 1.0},
            "results": {},
        }
        res = start_retry(plugin, WATCH_ID)
        self.assertFalse(res["started"])
        self.assertIn("正在重试", res["reason"])

    async def test_并发上限(self):
        plugin = FakePlugin()
        plugin._trial_retry_state = {
            "running": {f"BV1Test{i:05d}": 1.0 for i in range(RETRY_MAX_PARALLEL)},
            "results": {},
        }
        res = start_retry(plugin, WATCH_ID)
        self.assertFalse(res["started"])
        self.assertIn(str(RETRY_MAX_PARALLEL), res["reason"])

    async def test_补评抛异常也记成失败(self):
        plugin = FakePlugin(raises=RuntimeError("评价服务炸了"))
        start_retry(plugin, WATCH_ID)
        await asyncio.sleep(0.05)
        result = retry_status(plugin)["results"][WATCH_ID]
        self.assertFalse(result["ok"])
        self.assertIn("评价服务炸了", result["message"])
        row = plugin.files[config.WATCH_LOG_FILE][0]
        self.assertEqual(row["evaluation_status"], "failed", "评价失败不伪造成成功")


if __name__ == "__main__":
    unittest.main()
