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
    """直接看视频模式回的那一句：只消费本次结构化结果，不泄露 UID/oid。

    A1：空摘要/仅痕迹/仅标题/部分内容分开说，不再出现「看完了」。
    """

    def _probe(self, cache):
        return WatchLineProbe({VIDEO_MEMORY_FILE: cache})

    def test_本次结果有摘要(self):
        probe = self._probe({})
        line = probe._build_watch_line("BV1", {"title": "我观鸟"}, {
            "ok": True, "basis": "subtitles", "summary": "在成都公园一路看鸟",
            "from_cache": False, "faded": False, "partial": False,
        })
        self.assertEqual(line, "看了《我观鸟》——在成都公园一路看鸟")
        self.assertNotIn("看完了", line)

    def test_本次结果为空摘要不称看完(self):
        probe = self._probe({})
        line = probe._build_watch_line("BV1", {"title": "我观鸟"}, {
            "ok": True, "basis": "video_media", "summary": "",
            "from_cache": False, "faded": False, "partial": False,
        })
        self.assertIn("没拿到", line)
        self.assertNotIn("看完了", line)

    def test_不回读缓存猜结论(self):
        # 缓存里即使有摘要，本次结果为空也不能拿来当「看完了」的依据。
        probe = self._probe({"BV1": {"title": "我观鸟", "summary": "缓存里的旧摘要"}})
        line = probe._build_watch_line("BV1", {"title": "我观鸟"}, {
            "ok": True, "basis": "video_media", "summary": "",
        })
        self.assertNotIn("缓存里的旧摘要", line)
        self.assertNotIn("看完了", line)

    def test_仅痕迹不声称看完(self):
        probe = self._probe({})
        line = probe._build_watch_line("BV1", {"title": "我观鸟"}, {
            "ok": True, "basis": "seen_only", "seen_only": True,
            "from_cache": True, "faded": False, "partial": False,
        })
        self.assertIn("以前看过", line)
        self.assertNotIn("看完了", line)

    def test_仅标题简介不声称看完(self):
        probe = self._probe({})
        line = probe._build_watch_line("BV1", {"title": "我观鸟"}, {
            "ok": True, "basis": "metadata", "summary": "简介文本",
            "from_cache": False, "faded": False, "partial": False,
        })
        self.assertIn("标题和简介", line)
        self.assertNotIn("看完了", line)
        self.assertNotIn("简介文本", line)

    def test_部分片段单独话术(self):
        probe = self._probe({})
        line = probe._build_watch_line("BV1", {"title": "我观鸟"}, {
            "ok": True, "basis": "video_media", "summary": "在成都公园一路看鸟",
            "from_cache": False, "faded": False, "partial": True,
        })
        self.assertIn("部分片段", line)
        self.assertNotIn("看完了", line)

    def test_记忆读取与淡忘分开(self):
        probe = self._probe({})
        cached = probe._build_watch_line("BV1", {"title": "我观鸟"}, {
            "ok": True, "basis": "subtitles", "summary": "在成都公园一路看鸟",
            "from_cache": True, "faded": False, "partial": False,
        })
        faded = probe._build_watch_line("BV1", {"title": "我观鸟"}, {
            "ok": True, "basis": "subtitles", "summary": "在成都公园一路看鸟",
            "from_cache": True, "faded": True, "partial": False,
        })
        self.assertIn("以前看过的记忆", cached)
        self.assertIn("淡了", faded)
        self.assertNotIn("看完了", cached + faded)

    def test_摘要超长被截断(self):
        probe = self._probe({"BV1": {"title": "t", "summary": "字" * 400}})
        line = probe._build_watch_line("BV1", {}, {
            "ok": True, "basis": "subtitles", "summary": "字" * 400,
        })
        self.assertLess(len(line), 220)

    def test_不带uid与oid(self):
        probe = self._probe({"BV1": {"title": "t", "summary": "s", "owner_mid": "123", "oid": "9"}})
        result = {"ok": True, "basis": "subtitles", "summary": "s", "owner_mid": "123", "oid": "9"}
        line = probe._build_watch_line("BV1", {"title": "t"}, result)
        self.assertNotIn("123", line)
        self.assertNotIn("oid", line)


if __name__ == "__main__":
    unittest.main()
