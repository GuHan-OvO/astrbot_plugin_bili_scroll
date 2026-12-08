"""失败分级：哪些能重试、哪些不该占额度、视觉模型冷却会不会自动恢复。"""

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.history import (  # noqa: E402
    failure_hint,
    failure_stage,
    is_retryable,
    is_unusable,
)
from core.proactive import ProactiveMixin  # noqa: E402
from core.video import VIDEO_VISION_DEAD_TTL, VideoMixin  # noqa: E402


def entry(stage="", reason="", status="failed"):
    return {
        "time": "2026-11-30 10:00",
        "bvid": "BV1AaBbCcDd",
        "evaluation_status": status,
        "diagnostic": {"stage": stage, "reason": reason} if stage else {},
    }


class FailureTriageTests(unittest.TestCase):
    def test_没有内容的不给重试(self):
        for stage in ("content", "video_id", "frames"):
            self.assertTrue(is_unusable(entry(stage)), stage)
            self.assertFalse(is_retryable(entry(stage)), stage)
            # 文案只陈述事实，不一定出现「重试」二字
            self.assertNotEqual(failure_hint(entry(stage)), "", stage)

    def test_模型与格式问题可以重试(self):
        for stage in ("evaluation_schema", "model_request", "summary"):
            self.assertFalse(is_unusable(entry(stage)), stage)
            self.assertTrue(is_retryable(entry(stage)), stage)
            self.assertNotEqual(failure_hint(entry(stage)), "")

    def test_成功记录没有失败提示(self):
        ok = entry(status="")
        self.assertFalse(is_retryable(ok))
        self.assertFalse(is_unusable(ok))
        self.assertEqual(failure_hint(ok), "")
        self.assertEqual(failure_stage(ok), "")

    def test_invalid_json给出可操作提示(self):
        hint = failure_hint(entry("evaluation_schema", "invalid_json"))
        self.assertIn("JSON", hint)
        self.assertIn("可重试", hint)

    def test_没内容时按实际断点说明(self):
        # 配了视觉但调用失败时，不能笼统说「没有画面」
        item = entry("content")
        item["diagnostic"]["media_errors"] = [
            {"stage": "subtitles", "reason": "x"},
            {"stage": "frame_model", "reason": "HTTP 400"},
        ]
        hint = failure_hint(item)
        self.assertIn("未取得可用字幕", hint)
        self.assertIn("视觉模型调用失败", hint)
        # 画面侧是环境类失败 → 允许重试，不能再写「重试结果预计相同」
        self.assertIn("可重试", hint)
        self.assertNotIn("预计相同", hint)
        self.assertTrue(is_retryable(item), "配好视觉/等额度恢复后应该能重试")

    def test_真的没内容才不给重试(self):
        item = entry("content")
        item["diagnostic"]["media_errors"] = [{"stage": "subtitles", "reason": "x"}]
        self.assertTrue(is_unusable(item))
        self.assertFalse(is_retryable(item))
        self.assertIn("预计相同", failure_hint(item))

    def test_没有断点明细时也给结论(self):
        hint = failure_hint(entry("content"))
        self.assertIn("未取得可用内容", hint)


class VisionDeadTtlTests(unittest.TestCase):
    def setUp(self):
        self.probe = VideoMixin()

    def test_标记后立刻生效(self):
        self.probe._mark_video_vision_dead("k", "HTTP 400")
        self.assertEqual(self.probe._video_vision_dead_reason("k"), "HTTP 400")

    def test_超过冷却期自动恢复(self):
        self.probe._mark_video_vision_dead("k", "HTTP 400")
        # 把标记时间改老，模拟「额度恢复了」
        reason, _ = self.probe._video_vision_dead_map()["k"]
        self.probe._video_vision_dead_map()["k"] = (reason, time.time() - VIDEO_VISION_DEAD_TTL - 1)
        self.assertIsNone(self.probe._video_vision_dead_reason("k"))
        # 过期后应被清掉，而不是留着占位
        self.assertNotIn("k", self.probe._video_vision_dead_map())

    def test_兼容旧的字符串格式(self):
        self.probe._video_vision_dead_map()["k"] = "旧格式原因"
        self.assertEqual(self.probe._video_vision_dead_reason("k"), "旧格式原因")


class FoldRetryResultTests(unittest.TestCase):
    """重试成功后必须回写历史，否则页面永远显示「评价失败」。"""

    def test_把失败记录改成成功(self):
        import json
        import os
        import tempfile
        import types
        from unittest.mock import patch

        import core.config as config_module
        import core.watch_log as watch_log_module
        from core.trial import _fold_retry_result

        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "watch_log.json")
            mem_path = os.path.join(tmp, "video_memory.json")
            json.dump(
                [{"time": "2026-11-30 09:19", "bvid": "BV1AaBbCcDd",
                  "evaluation_status": "failed", "diagnostic": {"stage": "evaluation_schema"}}],
                open(log_path, "w", encoding="utf-8"),
            )
            json.dump(
                {"BV1AaBbCcDd": {"score": 8.0, "score_reason": "细节好", "mood": "开心",
                                 "review": "看完舒服", "analysis_basis": "subtitles"}},
                open(mem_path, "w", encoding="utf-8"),
            )

            def load(path, default=None):
                try:
                    return json.load(open(path, encoding="utf-8"))
                except Exception:
                    return default

            def save(path, value):
                json.dump(value, open(path, "w", encoding="utf-8"))

            plugin = types.SimpleNamespace(config={}, _load_json=load, _save_json=save)
            with patch.object(watch_log_module, "WATCH_LOG_FILE", log_path), \
                 patch.object(config_module, "VIDEO_MEMORY_FILE", mem_path):
                self.assertTrue(_fold_retry_result(plugin, "BV1AaBbCcDd"))

            after = json.load(open(log_path, encoding="utf-8"))[0]
            self.assertEqual(after["evaluation_status"], "")
            self.assertEqual(after["score"], 8.0)
            self.assertEqual(after["mood"], "开心")
            self.assertIsNone(after["diagnostic"])


class _QuotaProbe(ProactiveMixin):
    def __init__(self, log):
        self.config = {"PROACTIVE_DAILY_LIMIT": 0, "PROACTIVE_FAILED_WATCH_MAX": 6}
        self._log = log

    def _load_json(self, _path, default=None):
        return self._log


class QuotaCountingTests(unittest.TestCase):
    def test_没内容的不计入失败额度(self):
        today = time.strftime("%Y-%m-%d")
        log = [
            {**entry("content"), "time": f"{today} 10:00"},
            {**entry("evaluation_schema", "invalid_json"), "time": f"{today} 10:05"},
        ]
        state = _QuotaProbe(log)._proactive_quota_state()
        self.assertEqual(state["today_failed"], 1, "只有 invalid_json 该算失败")
        self.assertEqual(state["today_unusable"], 1, "没内容的单独计数")
        self.assertEqual(len(state["today_watched"]), 0, "两条都没看成")


if __name__ == "__main__":
    unittest.main()
