"""失败重试：按 bvid 重跑一次分析，同一 bvid 不重复、并发有上限。"""

import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.trial import RETRY_MAX_PARALLEL, retry_status, start_retry  # noqa: E402


class FakePlugin:
    def __init__(self, result=None):
        self.config = {}
        self.calls = []
        self._result = result or {"ok": True, "message": "看完了"}

    async def _watch_video_and_save_memory(self, video_id, memory_source="tool_watch", *, force_rewatch=False):
        self.calls.append((video_id, memory_source, force_rewatch))
        return self._result


class StartRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_bvid无效直接拒绝(self):
        plugin = FakePlugin()
        for bad in ("", "  ", "不是BV号", "av123"):
            res = start_retry(plugin, bad)
            self.assertFalse(res["started"], bad)
            self.assertEqual(res["reason"], "bvid 无效")
        self.assertEqual(plugin.calls, [])

    async def test_正常启动并调用看视频(self):
        plugin = FakePlugin()
        res = start_retry(plugin, "BV1AaBbCcDd")
        self.assertTrue(res["started"])
        await asyncio.sleep(0.05)
        self.assertEqual(plugin.calls, [("BV1AaBbCcDd", "retry", True)])
        self.assertTrue(retry_status(plugin)["results"]["BV1AaBbCcDd"]["ok"])

    async def test_同一条不重复启动(self):
        plugin = FakePlugin()
        plugin._trial_retry_state = {
            "running": {"BV1AaBbCcDd": 1.0},
            "results": {},
        }
        res = start_retry(plugin, "BV1AaBbCcDd")
        self.assertFalse(res["started"])
        self.assertIn("正在重试", res["reason"])

    async def test_并发上限(self):
        plugin = FakePlugin()
        plugin._trial_retry_state = {
            "running": {f"BV1Test{i:05d}": 1.0 for i in range(RETRY_MAX_PARALLEL)},
            "results": {},
        }
        res = start_retry(plugin, "BV1AaBbCcDd")
        self.assertFalse(res["started"])
        self.assertIn(str(RETRY_MAX_PARALLEL), res["reason"])

    async def test_看视频抛异常也记成失败(self):
        class Boom(FakePlugin):
            async def _watch_video_and_save_memory(self, *args, **kwargs):
                raise RuntimeError("下载失败")

        plugin = Boom()
        start_retry(plugin, "BV1AaBbCcDd")
        await asyncio.sleep(0.05)
        result = retry_status(plugin)["results"]["BV1AaBbCcDd"]
        self.assertFalse(result["ok"])
        self.assertIn("下载失败", result["message"])


if __name__ == "__main__":
    unittest.main()
