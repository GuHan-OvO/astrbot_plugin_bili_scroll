"""回归：群聊自动解析只在准确 @ 机器人本人时触发；下载并发原视频作为独立 LLM 工具。

- 未 @、@全体、@别人、纯文本「@昵称」、引用旧消息都不得触发群聊自动入口；
- 自动触发关闭时,不得先发澄清话术再检查开关；
- 新工具 bili_download_video 下载并把原视频文件送进当前会话,不发解析卡、不写预览记忆；
- 它仍走统一意图判定:否定优先、引用需明确请求、模糊/缺目标只返回确认提示不下载。
"""

import asyncio
import re
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401  （装好 astrbot.core.agent 桩）
from core.intent import extract_local_targets, is_bot_exactly_mentioned  # noqa: E402
from core.share import ShareMixin  # noqa: E402
from core.tools import create_tools  # noqa: E402

BV_A = "BV1AAAAAAAAA"
BV_B = "BV1BBBBBBBBB"
BV_C = "BV1CCCCCCCCC"
URL_A = f"https://www.bilibili.com/video/{BV_A}"
URL_B = f"https://www.bilibili.com/video/{BV_B}"
URL_C = f"https://www.bilibili.com/video/{BV_C}"


class Reply:
    def __init__(self, text):
        self.text = text
        self.message_str = text

    def __str__(self):
        return f"<Reply {self.text}>"


class Plain:
    def __init__(self, text):
        self.text = text


class At:
    def __init__(self, qq):
        self.qq = qq

    def __str__(self):
        return f"[At:{self.qq}]"


class AtAll:
    def __init__(self):
        self.qq = "all"

    def __str__(self):
        return "[At:全体成员]"


class Event:
    def __init__(self, text="", *, components=None, quoted="", sender="2002",
                 self_id="999", platform="qq", session="group:123", role="GroupMessage"):
        self.message_str = text
        self.unified_msg_origin = f"{platform}:{role}:{session}"
        self._platform = platform
        self._sender = sender
        self._self_id = self_id
        self._session = session
        self._role = role
        comps = list(components or [])
        if quoted:
            comps = [Reply(quoted)] + comps
        self.message_obj = types.SimpleNamespace(
            message=comps,
            raw_message={"message_str": text},
            self_id=self_id,
            group_id=session.split(":")[-1] if "group" in str(role).lower() else None,
        )
        self.sent = []

    def get_platform_name(self):
        return self._platform

    def get_self_id(self):
        return self._self_id

    def get_sender_id(self):
        return self._sender

    def get_session_id(self):
        return self._session

    def get_message_type(self):
        return self._role

    def plain_result(self, text):
        return types.SimpleNamespace(text=text)

    def chain_result(self, components):
        return types.SimpleNamespace(components=list(components))

    async def send(self, result):
        self.sent.append(result)


class Probe(ShareMixin):
    """只测分享入口与下载工具,不联网、不写盘。"""

    def __init__(self, *, auto=True, mode="reply", send_video=True, ytdlp=True, forward=True):
        self.config = {
            "ENABLE_LLM_TOOLS": True,
            "ENABLE_BILI_SHARE_PARSE": True,
            "BILI_SHARE_PARSE_AUTO_TRIGGER_ENABLED": auto,
            "BILI_SHARE_PARSE_MANUAL_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_LLM_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_COOLDOWN": 0,
            "BILI_SHARE_PARSE_MODE": mode,
            "BILI_SHARE_PARSE_SEND_VIDEO": send_video,
            "BILI_SHARE_PARSE_PENDING_MAX_AGE": 1800,
            "BILI_SHARE_PARSE_VIDEO_MAX_HEIGHT": 720,
        }
        self.info_targets = []
        self.cards = []
        self.downloads = []
        self.cleaned = []
        self.ytdlp = ytdlp
        self.forward_supported = forward
        self._dedup = set()
        self._recent = set()
        self._pending = {}
        self._cleanup_tasks = set()

    def _find_command(self, name):
        return "/usr/bin/yt-dlp" if (name == "yt-dlp" and self.ytdlp) else ""

    async def _get_video_info_by_share_target(self, target):
        self.info_targets.append(target)
        raw = str(target.get("bvid") or target.get("raw") or target.get("url") or "")
        m = re.search(r"(BV[0-9A-Za-z]{10,})", raw, re.IGNORECASE)
        bvid = ("BV" + m.group(1)[2:]) if m else ""
        if not bvid:
            return {}
        return {"bvid": bvid, "title": f"标题-{bvid}", "duration": 60,
                "owner_name": "UP", "owner_mid": "1", "desc": "简介"}

    async def _send_share_reply(self, event, info, intro, bvid):
        self.cards.append(bvid)
        yield event.plain_result(f"card:{bvid}")

    async def _watch_video_and_save_memory(self, bvid, **kwargs):
        return {"ok": True, "message": "已分析", "basis": "subtitles", "summary": "摘要",
                "video_info": {"title": "标题"}, "bvid": bvid, "from_cache": False}

    def _share_video_intro(self, info):
        return "简介"

    async def _download_video(self, bvid, *, max_height=720, duration=0):
        self.downloads.append({"bvid": bvid, "max_height": max_height, "duration": duration})
        return f"/tmp/{bvid}.mp4"

    async def _split_share_video_for_chat(self, path):
        return [path], False

    def _prepare_share_send_files(self, paths, bvid):
        return list(paths)

    def _share_video_component(self, path):
        return ("video", path)

    def _share_forward_component(self, event, components):
        if len(components) > 1 and self.forward_supported:
            return ("forward", list(components))
        return None

    async def _cleanup_share_video_files_later(self, paths, delay=1200):
        self.cleaned.append(list(paths))


def _ctx(event):
    return types.SimpleNamespace(context=types.SimpleNamespace(event=event))


async def _drain(agen):
    return [getattr(item, "text", str(item)) async for item in agen]


class MentionGateTests(unittest.IsolatedAsyncioTestCase):
    def test_只认真实At且目标等于机器人本人(self):
        self.assertTrue(is_bot_exactly_mentioned(Event("看看这个", components=[At("999")])))
        self.assertTrue(is_bot_exactly_mentioned(Event("看看这个", components=[At(999)])))
        self.assertTrue(is_bot_exactly_mentioned(Event("看看这个", components=[{"type": "at", "data": {"qq": "999"}}])))
        self.assertTrue(is_bot_exactly_mentioned(Event("看看这个", components=[Plain("hi"), At("999")])))

    def test_全体别人纯文本引用都不算(self):
        for bad in (
            Event("看看这个", components=[AtAll()]),
            Event("看看这个", components=[At("all")]),
            Event("看看这个", components=[At("888")]),
            Event("看看这个", components=[{"type": "at", "data": {"qq": "all"}}]),
            Event("看看这个", components=[{"type": "atall", "data": {"qq": "999"}}]),
            Event("@999 看看这个", components=[Plain("@999 看看这个")]),
            Event("看看这个", components=[], quoted=URL_A),
            Event("看看这个", components=[Reply(URL_A)]),
        ):
            self.assertFalse(is_bot_exactly_mentioned(bad), str(bad.message_obj.message))
        self.assertFalse(is_bot_exactly_mentioned(Event("看看这个", components=[At("999")], self_id="")))
        self.assertFalse(is_bot_exactly_mentioned(None))

    async def test_未准确at的群聊一律静默不解析不回复(self):
        bot = Probe(auto=True)
        for comps in ([], [At("888")], [AtAll()], [Plain("@999 发一下")], [Reply(URL_B)]):
            event = Event(f"看看这个 {URL_B}", components=comps)
            self.assertEqual(await _drain(bot._handle_group_auto_share(event)), [])
            self.assertEqual(event.sent, [])
        self.assertEqual(bot.cards, [])
        self.assertEqual(bot.info_targets, [])

    async def test_群主大坐谁有发一下_未at不发澄清(self):
        bot = Probe(auto=True)
        event = Event("群主大坐谁有发一下，", components=[])
        self.assertEqual(await _drain(bot._handle_group_auto_share(event)), [])
        self.assertEqual(bot.cards, [])
        self.assertEqual(bot.info_targets, [])

    async def test_准确at机器人后明确请求才解析(self):
        bot = Probe(auto=True)
        event = Event("看看这个", components=[At("999")], quoted=URL_B)
        out = await _drain(bot._handle_group_auto_share(event))
        self.assertEqual(out, [f"card:{BV_B}"])
        self.assertEqual(bot.cards, [BV_B])
        # 带目标 @ 机器人也照常
        event2 = Event(f"发一下这个视频 {URL_A}", components=[At("999")])
        out2 = await _drain(bot._handle_group_auto_share(event2))
        self.assertEqual(out2, [f"card:{BV_A}"])

    async def test_自动触发关闭时准确at也不发任何群回复(self):
        bot = Probe(auto=False)
        for text in ("群主大坐谁有发一下，", "看看这个", f"看看这个 {URL_B}"):
            event = Event(text, components=[At("999")], quoted=URL_B if "看看" in text else "")
            self.assertEqual(await _drain(bot._handle_group_auto_share(event)), [])
        self.assertEqual(bot.cards, [])
        self.assertEqual(bot.info_targets, [])

    async def test_私聊自动关闭时也不会发澄清(self):
        bot = Probe(auto=False, mode="reply")
        event = Event("群主大坐谁有发一下，", role="PrivateMessage", session="10001")
        self.assertEqual(await _drain(bot._handle_bili_share(event, trigger_mode="auto")), [])
        self.assertEqual(event.sent, [])

    async def test_源码接线_group入口走准确at封装(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        method = source.split("async def on_group_bili_share", 1)[1].split("async def on_private_bili_share", 1)[0]
        self.assertIn("_handle_group_auto_share(event)", method)
        self.assertNotIn('trigger_mode="auto"', method)


class DownloadVideoToolTests(unittest.IsolatedAsyncioTestCase):
    def _tool(self, bot):
        return {t.name: t for t in create_tools(bot)}["bili_download_video"]

    async def test_下载发视频工具已注册且描述明确(self):
        bot = Probe()
        tool = self._tool(bot)
        self.assertEqual(tool.name, "bili_download_video")
        self.assertIn("download", tool.description.lower())
        self.assertIn("video", tool.description.lower())
        params = tool.parameters.get("properties", {})
        self.assertIn("target", params)

    async def test_准确at后带链接请求_只发原视频不发卡(self):
        bot = Probe(auto=False)  # 自动触发关闭不影响 LLM 工具
        tool = self._tool(bot)
        event = Event(f"下载这个视频 {URL_C}", components=[At("999")])
        result = await tool.call(_ctx(event))
        await asyncio.sleep(0)
        self.assertIn("已下载", result)
        self.assertEqual(bot.info_targets and len(bot.info_targets), 1)
        self.assertEqual(bot.downloads, [{"bvid": BV_C, "max_height": 720, "duration": 60}])
        self.assertEqual(bot.cards, [], "工具不应发解析卡")
        self.assertEqual(len(event.sent), 1)
        self.assertEqual(event.sent[0].components, [("video", f"/tmp/{BV_C}.mp4")])

    async def test_引用视频说下载这个视频_从引用取目标(self):
        bot = Probe()
        tool = self._tool(bot)
        event = Event("下载这个视频", components=[At("999")], quoted=URL_B)
        result = await tool.call(_ctx(event))
        await asyncio.sleep(0)
        self.assertIn("已下载", result)
        self.assertEqual([d["bvid"] for d in bot.downloads], [BV_B])
        self.assertEqual(len(event.sent), 1)

    async def test_否定优先_不下载不发送(self):
        bot = Probe()
        tool = self._tool(bot)
        event = Event(f"别发我 {URL_C}", components=[At("999")])
        result = await tool.call(_ctx(event))
        self.assertIn("不发了", result)
        self.assertEqual(bot.downloads, [])
        self.assertEqual(event.sent, [])

    async def test_只引用没明确提出下载_不下载(self):
        bot = Probe()
        tool = self._tool(bot)
        event = Event("这个视频拍得真不错", components=[At("999")], quoted=URL_C)
        result = await tool.call(_ctx(event))
        self.assertIn("没有明确要求", result)
        self.assertEqual(bot.downloads, [])
        self.assertEqual(event.sent, [])

    async def test_说下载但没目标_只提示不下载(self):
        bot = Probe()
        tool = self._tool(bot)
        event = Event("帮我下载这个视频", components=[At("999")])
        result = await tool.call(_ctx(event))
        self.assertIn("没识别到", result)
        self.assertEqual(bot.downloads, [])
        self.assertEqual(event.sent, [])

    async def test_发送原视频开关关闭_不下载(self):
        bot = Probe(send_video=False)
        tool = self._tool(bot)
        event = Event(f"下载这个视频 {URL_C}", components=[At("999")])
        result = await tool.call(_ctx(event))
        self.assertIn("关闭", result)
        self.assertEqual(bot.downloads, [])
        self.assertEqual(event.sent, [])

    async def test_没装ytdlp_不发送且返回失败原因(self):
        bot = Probe(ytdlp=False)
        tool = self._tool(bot)
        event = Event(f"下载这个视频 {URL_C}", components=[At("999")])
        result = await tool.call(_ctx(event))
        self.assertIn("yt-dlp", result)
        self.assertEqual(bot.downloads, [])
        self.assertEqual(event.sent, [])

    async def test_重复调用同一事件不重复下载(self):
        bot = Probe()
        tool = self._tool(bot)
        event = Event(f"下载这个视频 {URL_C}", components=[At("999")])
        first = await tool.call(_ctx(event))
        second = await tool.call(_ctx(event))
        await asyncio.sleep(0)
        self.assertIn("已下载", first)
        self.assertIn("没有重复", second)
        self.assertEqual(len(bot.downloads), 1)
        self.assertEqual(len(event.sent), 1)


if __name__ == "__main__":
    unittest.main()
