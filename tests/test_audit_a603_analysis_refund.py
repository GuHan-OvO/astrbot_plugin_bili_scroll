"""A6-03 余项：分析失败必须退当天额度（行为断言，不是 AST 锁）。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.proactive import _analysis_failed  # noqa: E402

SOURCE = (ROOT / "core" / "proactive.py").read_text(encoding="utf-8")


class AnalysisFailedDetectionTests(unittest.TestCase):
    def test_有analysis诊断就算失败(self):
        info = {"_media_diagnostics": [{"stage": "analysis", "reason": "boom"}]}
        self.assertTrue(_analysis_failed(info))

    def test_只有下载失败不算分析失败(self):
        info = {"_media_diagnostics": [{"stage": "download", "reason": "404"}]}
        self.assertFalse(_analysis_failed(info))

    def test_没有诊断信息不算失败(self):
        self.assertFalse(_analysis_failed({}))
        self.assertFalse(_analysis_failed(None))

    def test_诊断里有脏数据也不抛(self):
        info = {"_media_diagnostics": [None, "x", {"stage": "analysis"}]}
        self.assertTrue(_analysis_failed(info))

    def test_两处调用点都用了这个判定并退款(self):
        # 结构上锁：必须出现两次「_analysis_failed( → 退款」，否则说明有人把守卫删了
        self.assertGreaterEqual(SOURCE.count("if _analysis_failed(analysis_info):"), 2)
        self.assertEqual(SOURCE.count('_refund_proactive_watch(bvid, "analysis_failed")'), 2)


if __name__ == "__main__":
    unittest.main()
