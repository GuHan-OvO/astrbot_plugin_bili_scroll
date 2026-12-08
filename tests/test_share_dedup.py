"""解析去重：同一条链接被「原文」与「引用」两条入口看到时只处理一次。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.share import ShareMixin  # noqa: E402


class FakeEvent:
    def __init__(self, session="s1"):
        self._session = session

    def get_session_id(self):
        return self._session


class Probe(ShareMixin):
    def __init__(self):
        self.config = {}


def key_of(target, session="s1"):
    return Probe()._share_dedup_key(FakeEvent(session), target)


class DedupKeyTests(unittest.TestCase):
    def test_bvid优先(self):
        self.assertEqual(key_of({"bvid": "BV1xx", "url": "https://x"}), "s1:bvid:BV1xx")

    def test_aid次之(self):
        self.assertEqual(key_of({"aid": 123}), "s1:aid:123")

    def test_url去查询串(self):
        got = key_of({"url": "https://www.bilibili.com/video/BV1xx?p=2#t=3"})
        self.assertEqual(got, "s1:url:https://www.bilibili.com/video/BV1xx")

    def test_未知字段兜底成raw(self):
        got = key_of({"foo": "bar"})
        self.assertEqual(got, "s1:raw:foo=bar")

    def test_空target没有键(self):
        self.assertEqual(key_of({}), "")
        self.assertEqual(key_of(None), "")

    def test_不同会话不共享(self):
        self.assertNotEqual(key_of({"bvid": "BV1"}, "a"), key_of({"bvid": "BV1"}, "b"))


class DedupHitTests(unittest.TestCase):
    def test_首次放行第二次命中(self):
        probe = Probe()
        self.assertFalse(probe._share_dedup_hit("k"))
        self.assertTrue(probe._share_dedup_hit("k"))

    def test_命中不刷新窗口(self):
        """连续引用不该把窗口一直往后推。"""
        probe = Probe()
        probe._share_dedup_hit("k")
        first = probe._bili_share_dedup["k"]
        probe._share_dedup_hit("k")
        self.assertEqual(probe._bili_share_dedup["k"], first)

    def test_不同键互不影响(self):
        probe = Probe()
        probe._share_dedup_hit("a")
        self.assertFalse(probe._share_dedup_hit("b"))

    def test_空键永远放行(self):
        probe = Probe()
        self.assertFalse(probe._share_dedup_hit(""))
        self.assertFalse(probe._share_dedup_hit(""))

    def test_超过窗口后可再次处理(self):
        import time

        probe = Probe()
        probe._bili_share_dedup = {}
        probe._share_dedup_hit("k")
        # 手动把时间戳推到窗口之外
        probe._bili_share_dedup["k"] = time.time() - probe._SHARE_DEDUP_SECONDS - 1
        self.assertFalse(probe._share_dedup_hit("k"))


if __name__ == "__main__":
    unittest.main()
