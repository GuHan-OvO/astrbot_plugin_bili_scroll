"""ffmpeg 完整性标签自愈（方案 B）。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.utils import UtilsMixin  # noqa: E402


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class IntegrityHealTests(unittest.TestCase):
    def setUp(self):
        self.bot = UtilsMixin()
        self.bot.config = {}

    def _run_with(self, results):
        """按顺序返回预置的 icacls 结果，并记录每次调用的参数。"""
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return results.pop(0) if results else _Result()

        return calls, fake_run

    def test_非windows直接跳过(self):
        calls, fake = self._run_with([])
        with patch.object(os, "name", "posix"), patch("subprocess.run", fake):
            self.bot._heal_command_integrity("C:/x/ffmpeg.exe")
        self.assertEqual(calls, [])

    def test_medium时不恢复(self):
        calls, fake = self._run_with([_Result(stdout="Mandatory Label\\Medium Mandatory Level")])
        with patch.object(os, "name", "nt"), patch("subprocess.run", fake):
            self.bot._heal_command_integrity("C:/x/ffmpeg.exe")
        self.assertEqual(len(calls), 1, "只查一次，不该去改")
        self.assertNotIn("/setintegritylevel", calls[0])

    def test_low时自动恢复(self):
        calls, fake = self._run_with([
            _Result(stdout="Mandatory Label\\Low Mandatory Level:(I)(NW)"),
            _Result(returncode=0),
        ])
        with patch.object(os, "name", "nt"), patch("subprocess.run", fake):
            self.bot._heal_command_integrity("C:/x/ffmpeg.exe")
        self.assertEqual(len(calls), 2)
        self.assertIn("/setintegritylevel", calls[1])
        self.assertIn("Medium", calls[1])

    def test_同一路径十分钟内不重复检查(self):
        calls, fake = self._run_with([_Result(stdout="Medium Mandatory Level")])
        with patch.object(os, "name", "nt"), patch("subprocess.run", fake):
            self.bot._heal_command_integrity("C:/x/ffmpeg.exe")
            self.bot._heal_command_integrity("C:/x/ffmpeg.exe")
        self.assertEqual(len(calls), 1)

    def test_恢复失败也不抛异常(self):
        _calls, fake = self._run_with([
            _Result(stdout="Low Mandatory Level"),
            _Result(returncode=1, stderr="denied"),
        ])
        with patch.object(os, "name", "nt"), patch("subprocess.run", fake):
            self.bot._heal_command_integrity("C:/x/ffmpeg.exe")  # 不应抛

    def test_icacls本身报错时静默(self):
        def boom(*_a, **_k):
            raise OSError("icacls missing")

        with patch.object(os, "name", "nt"), patch("subprocess.run", boom):
            self.bot._heal_command_integrity("C:/x/ffmpeg.exe")  # 不应抛


class FindCommandHealTests(unittest.TestCase):
    def test_find_command命中后触发自愈(self):
        bot = UtilsMixin()
        bot.config = {}
        healed = []
        with patch("shutil.which", return_value="C:/TOOL/ffmpeg.exe"), \
             patch.object(UtilsMixin, "_heal_command_integrity",
                          lambda self, path: healed.append(path)):
            got = bot._find_command("ffmpeg")
        self.assertEqual(got, "C:/TOOL/ffmpeg.exe")
        self.assertEqual(healed, ["C:/TOOL/ffmpeg.exe"])


if __name__ == "__main__":
    unittest.main()
