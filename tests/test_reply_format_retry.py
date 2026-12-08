"""4.2：私信回复被判 invalid_json 时带原回答再要一次，不能整条丢弃。"""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402
from test_output_protocol import valid_payload  # noqa: E402

_install_astrbot_stub()

from core.reply import ReplyMixin  # noqa: E402

# 现场日志里的真实形态：模型直接说人话，整条不是 JSON
PLAIN_TEXT = "欸……又掉了呀。我这就重新登一下，你等我两分钟嘛。"
MISSING_FIELD = "{}"


def reply_json(text="好啊，你等我两分钟"):
    payload = valid_payload(decision="reply")
    payload.update(reply=text, score_delta=1, impression="", user_facts=[])
    return json.dumps(payload, ensure_ascii=False)


class PrivateReplyBot(ReplyMixin):
    """只桩掉 _generate_reply 需要的外部依赖，其余走真实实现。"""

    def __init__(self, responses):
        self.config = {"OWNER_NAME": "", "ENABLE_WEB_SEARCH": False}
        self._llm_call = AsyncMock(side_effect=responses)
        self._affection = {}

    async def _get_system_prompt(self):
        return "persona"

    def _is_owner(self, _mid):
        return True

    def _get_level(self, *_args):
        return "normal"

    def _get_level_prompts(self):
        return {"normal": "normal"}

    def _sanitize_user_input(self, content, *_args):
        return content, False, ""

    async def _build_memory_context(self, *_args, **_kwargs):
        return ""

    async def _relevant_feedback_context(self, _content):
        return ""

    def _get_today_mood(self):
        return ("平静", "")

    def _get_festival_prompt(self):
        return ""

    def _get_personality_prompt(self, *_args):
        return ""

    def _wrap_user_content(self, text):
        return text

    async def _should_search_for_reply(self, *_args, **_kwargs):
        return False

    async def reply(self):
        return await self._generate_reply(
            "宝宝你的QQ又掉线了，，",
            "1",
            "主人",
            "thread-1",
            123,
            1,
            channel="private",
        )


class ReplyFormatRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_json_后纠正一次并成功回复(self):
        bot = PrivateReplyBot([PLAIN_TEXT, reply_json()])
        result = await bot.reply()
        self.assertEqual(result["decision"], "reply")
        self.assertEqual(result["reply"], "好啊，你等我两分钟")
        self.assertEqual(bot._llm_call.await_count, 2, "应带原回答再要一次 JSON")
        correction_prompt = bot._llm_call.call_args.args[0]
        self.assertIn("你上一次的回答是", correction_prompt)
        self.assertIn("只输出那一个 JSON 对象", correction_prompt)

    async def test_纠正后仍不合规才放弃(self):
        bot = PrivateReplyBot([PLAIN_TEXT, PLAIN_TEXT])
        result = await bot.reply()
        self.assertEqual(result["decision"], "error")
        self.assertEqual(result["error"], "invalid_model_output")
        self.assertEqual(bot._llm_call.await_count, 2)

    async def test_字段缺失不触发重试(self):
        """schema 不符不是格式遗忘，纠正没用，不该多花一次调用。"""
        bot = PrivateReplyBot([MISSING_FIELD])
        result = await bot.reply()
        self.assertEqual(result["decision"], "error")
        self.assertEqual(result["error"], "invalid_model_output")
        self.assertEqual(bot._llm_call.await_count, 1)


if __name__ == "__main__":
    unittest.main()
