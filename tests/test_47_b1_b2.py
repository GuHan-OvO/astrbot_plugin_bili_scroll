"""#47 记忆评估窗口 / B1 模型节奏 / B2 引用出处校验 的回归。"""

import asyncio
import sys
import time
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.consolidation import EVALUATE_WINDOW_DAYS, _within_days  # noqa: E402
from core.proactive import ProactiveMixin, _extract_pace_json  # noqa: E402
from core.reply import ReplyMixin, _strip_unbacked_quotes  # noqa: E402


def _day(offset):
    return (datetime.now() - timedelta(days=offset)).strftime("%Y-%m-%d")


class EvaluateWindowTests(unittest.TestCase):
    def test_窗口默认三天(self):
        self.assertEqual(EVALUATE_WINDOW_DAYS, 3)

    def test_今天与近两天在窗口内(self):
        today = _day(0)
        for offset in (0, 1, 2):
            self.assertTrue(_within_days(_day(offset), today, 3), offset)

    def test_三天前不在窗口内(self):
        self.assertFalse(_within_days(_day(3), _day(0), 3))

    def test_非法日期不算窗口内(self):
        self.assertFalse(_within_days("", _day(0), 3))
        self.assertFalse(_within_days("2026/12/08", _day(0), 3))


class PaceJsonTests(unittest.TestCase):
    def test_纯json(self):
        self.assertEqual(_extract_pace_json('{"should": true}'), {"should": True})

    def test_前后带解释也能抽出来(self):
        self.assertEqual(
            _extract_pace_json('我看看：{"should": false, "next_check_minutes": 90} 就这样'),
            {"should": False, "next_check_minutes": 90},
        )

    def test_没有json返回None(self):
        self.assertIsNone(_extract_pace_json("今天不想看了"))
        self.assertIsNone(_extract_pace_json(""))


class DecidePaceTests(unittest.TestCase):
    def _probe(self, config, reply_text):
        class Probe(ProactiveMixin):
            def __init__(self):
                self.config = dict(config)
                self._llm_call = AsyncMock(return_value=reply_text)

        return Probe()

    def test_开关关闭时直接放行(self):
        probe = self._probe({}, '{"should": false}')
        ok, reason = asyncio.run(probe._decide_watch_pace({"today_watched": [1], "today_failed": 0}))
        self.assertTrue(ok)
        self.assertEqual(reason, "")
        probe._llm_call.assert_not_awaited()

    def test_模型说不刷时设置冷却(self):
        probe = self._probe(
            {"PROACTIVE_LLM_PACE": True},
            '{"should": false, "next_check_minutes": 90, "reason": "困了"}',
        )
        ok, reason = asyncio.run(probe._decide_watch_pace({"today_watched": [], "today_failed": 0}))
        self.assertFalse(ok)
        self.assertIn("90", reason)
        self.assertIn("困了", reason)
        self.assertGreater(probe._proactive_pace_hold_until, time.time())

    def test_分钟数被夹到30到240(self):
        probe = self._probe(
            {"PROACTIVE_LLM_PACE": True},
            '{"should": false, "next_check_minutes": 9999}',
        )
        asyncio.run(probe._decide_watch_pace({}))
        remain = probe._proactive_pace_hold_until - time.time()
        self.assertLessEqual(remain, 240 * 60 + 5)

    def test_模型说刷就放行(self):
        probe = self._probe({"PROACTIVE_LLM_PACE": True}, '{"should": true}')
        ok, _ = asyncio.run(probe._decide_watch_pace({}))
        self.assertTrue(ok)

    def test_解析失败时放行(self):
        probe = self._probe({"PROACTIVE_LLM_PACE": True}, "今天天气不错")
        ok, _ = asyncio.run(probe._decide_watch_pace({}))
        self.assertTrue(ok)


class QuoteVerifyTests(unittest.TestCase):
    MATERIAL = "视频里他说：这游戏真好玩，画质也顶。评论区在刷「爷青回」。"

    def test_有出处的引用保留(self):
        text, removed = _strip_unbacked_quotes("我也觉得「这游戏真好玩」", self.MATERIAL)
        self.assertEqual(text, "我也觉得「这游戏真好玩」")
        self.assertEqual(removed, 0)

    def test_没出处的引用被改写(self):
        text, removed = _strip_unbacked_quotes("他说「我要去月球拉屎」", self.MATERIAL)
        self.assertNotIn("我要去月球拉屎", text)
        self.assertEqual(removed, 1)

    def test_材料为空时不动(self):
        text, removed = _strip_unbacked_quotes("他说「随便什么」", "")
        self.assertEqual(text, "他说「随便什么」")
        self.assertEqual(removed, 0)

    def test_标点差异不算编造(self):
        text, removed = _strip_unbacked_quotes("「这游戏真好玩画质也顶」", self.MATERIAL)
        self.assertEqual(removed, 0)


class VerifyQuotedLinesTests(unittest.TestCase):
    def _probe(self):
        class Probe(ReplyMixin):
            def __init__(self):
                self.config = {}

        return Probe()

    def test_只处理reply决策(self):
        probe = self._probe()
        result = {"decision": "ignore", "reply": "他说「编的」"}
        self.assertEqual(probe._verify_quoted_lines(result)["reply"], "他说「编的」")

    def test_有trace材料时改写(self):
        probe = self._probe()
        result = {
            "decision": "reply",
            "reply": "他说「完全不存在的一句台词」",
            "_context_trace": [{"tool": "video_subtitles", "detail": "字幕：今天我们来学做蛋糕"}],
        }
        out = probe._verify_quoted_lines(result)
        self.assertNotIn("完全不存在的一句台词", out["reply"])


if __name__ == "__main__":
    unittest.main()
