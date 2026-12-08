"""解析模式：reply（发出来）/ silent（只当看视频）。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.config import VIDEO_MEMORY_FILE  # noqa: E402
from core.share import ShareMixin  # noqa: E402


class Probe(ShareMixin):
    def __init__(self, mode=None):
        self.config = {} if mode is None else {"BILI_SHARE_PARSE_MODE": mode}


def mode_of(value=None):
    return Probe(value)._share_parse_mode()


class ShareParseModeTests(unittest.TestCase):
    def test_默认是reply(self):
        self.assertEqual(mode_of(), "reply")

    def test_显式silent(self):
        self.assertEqual(mode_of("silent"), "silent")

    def test_显式watch(self):
        self.assertEqual(mode_of("watch"), "watch")

    def test_显式both(self):
        self.assertEqual(mode_of("both"), "both")

    def test_大小写与空白(self):
        self.assertEqual(mode_of("  SILENT  "), "silent")
        self.assertEqual(mode_of(" Reply "), "reply")
        self.assertEqual(mode_of(" WATCH "), "watch")

    def test_非法值退回reply(self):
        """配置写错不能让解析变成静默，否则用户以为插件坏了。"""
        for bad in ("silence", "quiet", "0", "true", "", "look"):
            self.assertEqual(mode_of(bad), "reply", bad)

    def test_非字符串也不崩(self):
        self.assertEqual(mode_of(None), "reply")
        self.assertEqual(mode_of(123), "reply")


class WatchLineProbe(ShareMixin):
    """真正继承 ShareMixin，因为 _build_watch_line 用到 self._clip_media_text。"""

    def __init__(self, store=None):
        self.config = {}
        self._store = dict(store or {})

    def _load_json(self, path, default=None):
        return self._store.get(path, default)

    def _clip_media_text(self, text, limit):
        body = " ".join(str(text or "").split())
        return body[: max(0, int(limit))]


class WatchLineTests(unittest.TestCase):
    """直接看视频模式回的那一句：只带标题与摘要，不泄露 UID/oid。"""

    def _probe(self, cache):
        return WatchLineProbe({VIDEO_MEMORY_FILE: cache})

    def test_标题加摘要(self):
        probe = self._probe({"BV1": {"title": "我观鸟", "summary": "在成都公园一路看鸟"}})
        line = probe._build_watch_line("BV1", {"title": "我观鸟"})
        self.assertEqual(line, "看完了《我观鸟》——在成都公园一路看鸟")

    def test_没有摘要时只说看完了(self):
        probe = self._probe({})
        self.assertEqual(probe._build_watch_line("BV1", {"title": "我观鸟"}), "看完了《我观鸟》")

    def test_摘要超长被截断(self):
        probe = self._probe({"BV1": {"title": "t", "summary": "字" * 400}})
        line = probe._build_watch_line("BV1", {})
        self.assertLess(len(line), 220)

    def test_不带uid与oid(self):
        probe = self._probe({"BV1": {"title": "t", "summary": "s", "owner_mid": "123", "oid": "9"}})
        line = probe._build_watch_line("BV1", {"title": "t"})
        self.assertNotIn("123", line)
        self.assertNotIn("oid", line)


if __name__ == "__main__":
    unittest.main()
