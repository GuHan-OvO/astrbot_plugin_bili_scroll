"""P2 批次 2：A6-02 来源轮转不该给「未配置的收藏夹」留槽。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401

from core.proactive import ProactiveMixin  # noqa: E402


class SourceQuotaTests(unittest.TestCase):
    def test_没有收藏夹时视频池能拿到配额(self):
        quotas = ProactiveMixin._proactive_batch_source_quotas(
            3, {"fav": 0, "follow": 0, "search": 0, "pool": 0}, ["follow", "search", "pool"]
        )
        # 恒返回四键，被剔除的来源记 0：调用点按固定键取值，不能 KeyError
        self.assertEqual(quotas, {"fav": 0, "follow": 1, "search": 1, "pool": 1})

    def test_有收藏夹时四个来源均分(self):
        quotas = ProactiveMixin._proactive_batch_source_quotas(
            4, {"fav": 0, "follow": 0, "search": 0, "pool": 0}, ["fav", "follow", "search", "pool"]
        )
        self.assertEqual(quotas, {"fav": 1, "follow": 1, "search": 1, "pool": 1})

    def test_承接当天进度(self):
        # 今天已经看了 1 个关注，本轮 2 个应落到 search 与 pool
        quotas = ProactiveMixin._proactive_batch_source_quotas(
            2, {"fav": 0, "follow": 1, "search": 0, "pool": 0}, ["follow", "search", "pool"]
        )
        self.assertEqual(quotas, {"fav": 0, "follow": 0, "search": 1, "pool": 1})

    def test_单来源时全部给它(self):
        quotas = ProactiveMixin._proactive_source_quotas(3, ["pool"])
        self.assertEqual(quotas, {"fav": 0, "follow": 0, "search": 0, "pool": 3})

    def test_缺省行为不变(self):
        self.assertEqual(
            ProactiveMixin._proactive_source_quotas(4),
            {"fav": 1, "follow": 1, "search": 1, "pool": 1},
        )


if __name__ == "__main__":
    unittest.main()
