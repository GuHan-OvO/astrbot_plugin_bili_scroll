"""S1：帧上烧时间码 + 「计划/实际」采样记录。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.video import VideoMixin  # noqa: E402


class SegmentStartTests(unittest.TestCase):
    def test_从span取起点(self):
        self.assertEqual(VideoMixin._segment_start_seconds("1:23-2:45"), 83.0)
        self.assertEqual(VideoMixin._segment_start_seconds("0:00-1:00"), 0.0)

    def test_取不到时归零(self):
        self.assertEqual(VideoMixin._segment_start_seconds(""), 0.0)
        self.assertEqual(VideoMixin._segment_start_seconds("整段"), 0.0)
        self.assertEqual(VideoMixin._segment_start_seconds("x:y-z:w"), 0.0)


class StampTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bili-stamp-")
        try:
            from PIL import Image
        except Exception:  # pragma: no cover
            self.skipTest("PIL 不可用")
        self.path = os.path.join(self.dir, "f0.jpg")
        Image.new("RGB", (320, 180), (90, 90, 90)).save(self.path, quality=95)

    def tearDown(self):
        for name in os.listdir(self.dir):
            try:
                os.remove(os.path.join(self.dir, name))
            except OSError:
                pass
        try:
            os.rmdir(self.dir)
        except OSError:
            pass

    def test_画上时间码并保留原尺寸(self):
        from PIL import Image

        stamped = VideoMixin._stamp_frame_times([self.path], [83.42])
        self.assertEqual(stamped, 1)
        img = Image.open(self.path)
        self.assertEqual(img.size, (320, 180))
        # 左上角应出现深色底块（原本整图是 90,90,90 的灰）
        self.assertLess(sum(img.getpixel((4, 4))), 3 * 60)

    def test_文件不存在时不抛(self):
        missing = os.path.join(self.dir, "nope.jpg")
        self.assertEqual(VideoMixin._stamp_frame_times([missing], [1.0]), 0)

    def test_秒数字符串格式(self):
        # 直接验证格式函数的分支：超过一小时也不该崩
        self.assertEqual(VideoMixin._stamp_frame_times([self.path], [3725.07]), 1)


if __name__ == "__main__":
    unittest.main()
