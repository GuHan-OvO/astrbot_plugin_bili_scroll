"""4.4 / 4.5：下载失败不该把 8 档格式全跑一遍，原因也不该只剩最后一条。"""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import VideoProbe, _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import core.video as video_module  # noqa: E402

SSL_ERROR = (
    "ERROR: unable to download video data: "
    "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1006)"
)
FORMAT_MISSING = "ERROR: Requested format is not available"


class FatalNetworkErrorTests(unittest.TestCase):
    def test_ssl_中断被判死(self):
        probe = VideoProbe({})
        self.assertTrue(probe._is_fatal_network_error(SSL_ERROR))
        self.assertTrue(
            probe._is_fatal_network_error("ConnectionResetError(104, 'Connection reset by peer')")
        )

    def test_格式不存在不算网络硬失败(self):
        probe = VideoProbe({})
        self.assertFalse(probe._is_fatal_network_error(FORMAT_MISSING))
        self.assertFalse(probe._is_fatal_network_error(""))


class DownloadFailureReportTests(unittest.TestCase):
    def _download(self, stderr, tried):
        probe = VideoProbe({})

        async def fake_run_process(*args, **kwargs):
            tried.append(args[args.index("--format") + 1])
            return 1, "", stderr

        probe._run_process = fake_run_process
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("core.video.TEMP_VIDEO_DIR", temp_dir):
                with patch.object(video_module, "set_call_diagnostic") as diag:
                    result = asyncio.run(probe._download_video("BV1TEST12345", max_height=360))
        return result, diag

    def test_ssl_错误只试一档就停(self):
        tried = []
        result, _ = self._download(SSL_ERROR, tried)
        self.assertIsNone(result)
        self.assertEqual(
            len(tried), 1,
            "SSL/EOF 是网络层硬失败，换的是同一条 CDN 流，不该把 8 档全跑一遍",
        )

    def test_格式不存在仍然跑满全部档位(self):
        tried = []
        result, _ = self._download(FORMAT_MISSING, tried)
        self.assertIsNone(result)
        self.assertEqual(len(tried), len(VideoProbe({})._format_fallbacks(360)))

    def test_失败原因带上分类分布(self):
        tried = []
        _, diag = self._download(SSL_ERROR, tried)
        reason = diag.call_args_list[-1].kwargs.get("reason") or ""
        self.assertIn("网络中断×1", reason, "失败原因要写清是哪一类、各几次")

    def test_yt_dlp_重试次数被压到2(self):
        probe = VideoProbe({})
        seen = []

        async def fake_run_process(*args, **kwargs):
            seen.append(list(args))
            return 1, "", FORMAT_MISSING

        probe._run_process = fake_run_process
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("core.video.TEMP_VIDEO_DIR", temp_dir):
                with patch.object(video_module, "set_call_diagnostic"):
                    asyncio.run(probe._download_video("BV1TEST12345", max_height=360))
        args = seen[0]
        self.assertIn("--retries", args)
        self.assertEqual(args[args.index("--retries") + 1], "2")
        self.assertIn("--fragment-retries", args)
        self.assertEqual(args[args.index("--fragment-retries") + 1], "2")


    def test_yt_dlp_强制走IPv4(self):
        # 2026-12-16 实测：B站 CDN 的 IPv6 地址 SYN 无响应（120 秒连不上），
        # 不强制 IPv4 时 8 档格式每档都等满超时才换下一档 → 永远发不出视频。
        probe = VideoProbe({})
        seen = []

        async def fake_run_process(*args, **kwargs):
            seen.append(list(args))
            return 1, "", FORMAT_MISSING

        probe._run_process = fake_run_process
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("core.video.TEMP_VIDEO_DIR", temp_dir):
                with patch.object(video_module, "set_call_diagnostic"):
                    asyncio.run(probe._download_video("BV1TEST12345", max_height=360))
        self.assertTrue(seen, "应当调用 yt-dlp")
        self.assertIn("--force-ipv4", seen[0], "下载必须强制 IPv4")


if __name__ == "__main__":
    unittest.main()
