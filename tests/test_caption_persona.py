"""画面转述带人设（方案 C）：system/user 分层 + 先看后写约束。

只验证调用契约（system_prompt 是否真的传下去、人设是否截断、
提示词是否含硬约束），不连真实模型。
"""

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.video import VideoMixin  # noqa: E402
from core.vision import VisionMixin  # noqa: E402


class _Resp:
    def __init__(self, text):
        self.completion_text = text


def make_vision_bot(generated="画面描述"):
    bot = VisionMixin()
    bot.config = {}
    bot.context = types.SimpleNamespace(
        llm_generate=AsyncMock(return_value=_Resp(generated))
    )
    return bot


class MultimodalSystemPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_人设传到system_prompt(self):
        bot = make_vision_bot()
        out = await bot._astrbot_multimodal_generate(
            "prov", [{"type": "text", "text": "看图"}],
            max_tokens=100, system_prompt="她是一个温柔的人",
        )
        self.assertEqual(out, "画面描述")
        kwargs = bot.context.llm_generate.call_args.kwargs
        self.assertEqual(kwargs["system_prompt"], "她是一个温柔的人")
        self.assertEqual(kwargs["chat_provider_id"], "prov")

    async def test_没给system_prompt时不传该参数(self):
        bot = make_vision_bot()
        await bot._astrbot_multimodal_generate("prov", [{"type": "text", "text": "x"}])
        self.assertNotIn("system_prompt", bot.context.llm_generate.call_args.kwargs)


class VisionCallSystemTests(unittest.IsolatedAsyncioTestCase):
    async def test_独立客户端调用把system放在messages首位(self):
        bot = make_vision_bot()
        create = AsyncMock(
            return_value=types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="好"))]
            )
        )
        client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
        )
        out = await bot._vision_call(
            client, "m", [{"type": "text", "text": "看图"}], system_prompt="人设"
        )
        self.assertEqual(out, "好")
        messages = create.call_args.kwargs["messages"]
        self.assertEqual(messages[0], {"role": "system", "content": "人设"})
        self.assertEqual(messages[1]["role"], "user")

    async def test_没有人设时只有user一条(self):
        bot = make_vision_bot()
        create = AsyncMock(
            return_value=types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="好"))]
            )
        )
        client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
        )
        await bot._vision_call(client, "m", [{"type": "text", "text": "看图"}])
        messages = create.call_args.kwargs["messages"]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["role"], "user")


class CaptionPersonaHintTests(unittest.IsolatedAsyncioTestCase):
    async def test_人设截断到800字(self):
        bot = VideoMixin()
        bot.config = {}
        bot._get_system_prompt = AsyncMock(return_value="设" * 2000)
        self.assertEqual(len(await bot._caption_persona_hint()), 800)

    async def test_读取失败不影响转述(self):
        bot = VideoMixin()
        bot.config = {}
        bot._get_system_prompt = AsyncMock(side_effect=RuntimeError("boom"))
        self.assertEqual(await bot._caption_persona_hint(), "")


class CaptionPromptConstraintTests(unittest.TestCase):
    def test_提示词含先看后写约束(self):
        # 2026-12-08 A3：观察规程从 video.py 的 user 位搬进 video_prompt.py 的静态头，
        # 目的是让这段固定文本落在图片之前、能命中提示词缓存。
        protocol = (ROOT / "core" / "video_prompt.py").read_text(encoding="utf-8")
        self.assertIn("先写画面里实际可见的东西", protocol)
        self.assertIn("看不见、听不到、读不清的", protocol)

    def test_载体元素不描述也不评价(self):
        caption = (ROOT / "core" / "video_prompt.py").read_text(encoding="utf-8")
        self.assertIn("属于「载体」", caption)
        self.assertIn("不要描述它们", caption)
        # 评价阶段同样不能拿水印当理由
        evaluate = (ROOT / "core" / "proactive.py").read_text(encoding="utf-8")
        self.assertIn("不要拿来当评分理由或感想素材", evaluate)

    def test_转述调用都带人设(self):
        source = (ROOT / "core" / "video.py").read_text(encoding="utf-8")
        # 2026-12-08 A3：人设并进静态头，system 位传 build_static_prefix 的结果。
        self.assertIn("static_prefix = build_static_prefix(persona_hint)", source)
        # 截帧与直读两条路都要带
        self.assertGreaterEqual(source.count("system_prompt=static_prefix"), 2)
        self.assertGreaterEqual(source.count("system_prompt=static_prefix or persona_hint"), 2)

    def test_静态头与变量分离(self):
        """静态头装规程、变量只装视频信息——这是提示词缓存能命中的前提。"""
        import core.video_prompt as video_prompt

        static = video_prompt.build_static_prefix("她是一个温柔的人")
        self.assertIn("她是一个温柔的人", static)
        self.assertIn("先写画面里实际可见的东西", static)
        prompt = video_prompt.build_segment_prompt(
            {"title": "标题A", "desc": "简介B"}, label="第2/3段", subtitle_slice="本段字幕"
        )
        self.assertIn("标题A", prompt)
        self.assertIn("本段字幕", prompt)
        self.assertNotIn("先写画面里实际可见的东西", prompt, "规程不该再进变量部分")


if __name__ == "__main__":
    unittest.main()
