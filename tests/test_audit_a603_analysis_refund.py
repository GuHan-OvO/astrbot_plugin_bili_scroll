"""A6-03 余项：主动看视频的分析调用若抛异常，必须退当天额度而不是吃掉。"""

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

TREE = ast.parse((ROOT / "core" / "proactive.py").read_text(encoding="utf-8"))

CALLS = ("_analyze_video_with_vision",)


def _try_blocks():
    for node in ast.walk(TREE):
        if isinstance(node, ast.Try) and node.handlers:
            yield node


def _calls_analysis(node):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and getattr(sub.func, "attr", "") in CALLS:
            return sub
    return None


def _handler_calls_refund(handler):
    for sub in ast.walk(handler):
        if isinstance(sub, ast.Call) and getattr(sub.func, "attr", "") == "_refund_proactive_watch":
            return sub
    return None


class AnalysisFailureRefundTests(unittest.TestCase):
    def test_两处分析调用都被try包住且异常退额度(self):
        guarded = []
        for block in _try_blocks():
            for stmt in block.body:
                if _calls_analysis(stmt) is not None and len(block.handlers) > 0:
                    refund = _handler_calls_refund(block.handlers[0])
                    if refund is not None:
                        guarded.append(block)
                    break
        self.assertEqual(len(guarded), 2, f"只有 {len(guarded)} 处分析调用带退款守卫")

    def test_退款原因写着analysis_failed(self):
        reasons = []
        for block in _try_blocks():
            for stmt in block.body:
                if _calls_analysis(stmt) is not None and block.handlers:
                    refund = _handler_calls_refund(block.handlers[0])
                    if refund is not None and len(refund.args) >= 2:
                        arg = refund.args[1]
                        if isinstance(arg, ast.Constant):
                            reasons.append(arg.value)
                    break
        self.assertEqual(reasons.count("analysis_failed"), 2, reasons)


if __name__ == "__main__":
    unittest.main()
