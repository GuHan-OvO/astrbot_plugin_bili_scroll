"""A4 意图与指代：否定/纠正优先、正文>引用>会话唯一指代>模型传参、歧义只问清。

覆盖定稿 Q1–Q6 语义与三入口（自动/命令/工具）共用决策，以及多候选、
同群号跨平台/账号/发起人/角色隔离、过期指代的反例。
"""

import re
import sys
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401  （装好 astrbot.core.agent 桩）
from core.share import ShareMixin  # noqa: E402
from core.tools import create_tools  # noqa: E402

BV_A = "BV1AAAAAAAAA"
BV_B = "BV1BBBBBBBBB"
BV_C = "BV1CCCCCCCCC"
URL_A = f"https://www.bilibili.com/video/{BV_A}"
URL_B = f"https://www.bilibili.com/video/{BV_B}"


class Reply:
    def __init__(self, text):
        self.text = text
        self.message_str = text

    def __str__(self):
        return f"<Reply {self.text}>"


class Event:
    def __init__(self, text, *, quoted="", sender="10001", self_id="999",
                 platform="qq", session="group:123", role="GroupMessage"):
        self.message_str = text
        self.unified_msg_origin = f"{platform}:{role}:{session}"
        self._platform = platform
        self._sender = sender
        self._self_id = self_id
        self._session = session
        self._role = role
        comps = [Reply(quoted)] if quoted else []
        self.message_obj = types.SimpleNamespace(
            message=comps,
            raw_message={"message_str": text},
            self_id=self_id,
            group_id=session.split(":")[-1] if "group" in session else None,
        )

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

    async def send(self, result):
        self.sent = getattr(self, "sent", []) + [result]


class IntentProbe(ShareMixin):
    def __init__(self, mode="reply", auto=True):
        self.config = {
            "ENABLE_BILI_SHARE_PARSE": True,
            "BILI_SHARE_PARSE_AUTO_TRIGGER_ENABLED": auto,
            "BILI_SHARE_PARSE_MANUAL_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_LLM_TRIGGER_ENABLED": True,
            "BILI_SHARE_PARSE_COOLDOWN": 0,
            "BILI_SHARE_PARSE_MODE": mode,
            "BILI_SHARE_PENDING_MAX_AGE": 1800,
        }
        self.info_targets = []
        self.cards = []
        self.watch_calls = []
        self.messages = []

    def _save_self_memory_record(self, *args, **kwargs):
        self.memory_records = getattr(self, "memory_records", []) + [(args, kwargs)]
        async def _noop():
            return None
        return _noop()

    async def _get_video_info_by_share_target(self, target):
        self.info_targets.append(target)
        return {
            "bvid": target.get("bvid") or target.get("aid") or "",
            "title": f"标题-{target.get('bvid')}",
            "duration": 60,
            "owner_name": "UP",
            "owner_mid": "1",
            "desc": "简介",
        }

    async def _send_share_reply(self, event, info, intro, bvid):
        self.cards.append(bvid)
        yield event.plain_result(f"card:{bvid}")

    async def _watch_video_and_save_memory(self, bvid, **kwargs):
        self.watch_calls.append((bvid, kwargs))
        return {"ok": True, "message": "已分析", "basis": "subtitles", "summary": "摘要",
                "video_info": {"title": "标题"}, "bvid": bvid, "from_cache": False}

    def _share_video_intro(self, info):
        return "简介"


def _ctx(event):
    return types.SimpleNamespace(context=types.SimpleNamespace(event=event))


async def _drain(bot, event, **kwargs):
    out = []
    async for item in bot._handle_bili_share(event, **kwargs):
        out.append(getattr(item, "text", str(item)))
    return out


class IntentToolTests(unittest.IsolatedAsyncioTestCase):
    def _tool(self, plugin):
        return {t.name: t for t in create_tools(plugin)}["bili_parse_video"]

    async def test_Q1_只是感叹不查(self):
        plugin = IntentProbe()
        event = Event("这也太有意思了", quoted=URL_B)
        result = await self._tool(plugin).call(_ctx(event), target=BV_B)
        self.assertEqual(plugin.info_targets, [])
        self.assertEqual(plugin.watch_calls, [])
        self.assertIn("引用", str(result))

    async def test_Q2_看看这个加目标B_查B(self):
        plugin = IntentProbe()
        event = Event("看看这个")
        result = await self._tool(plugin).call(_ctx(event), target=BV_B)
        self.assertEqual([t.get("bvid") for t in plugin.info_targets], [BV_B])
        self.assertEqual(plugin.cards, [BV_B])
        self.assertIn("解析结果已直接发送", str(result))

    async def test_Q2_看看这个加引用B_查B(self):
        plugin = IntentProbe()
        event = Event("看看这个", quoted=URL_B)
        await self._tool(plugin).call(_ctx(event), target=BV_B)
        self.assertEqual([t.get("bvid") for t in plugin.info_targets], [BV_B])

    async def test_Q3_别发我_不下载不外发不建观看(self):
        probe = IntentProbe()
        before_pending = dict(getattr(probe, "_pending_bili_shares", {}))
        event = Event("别发我", quoted=URL_B)
        result = await self._tool(probe).call(_ctx(event), target=BV_B)
        self.assertEqual(probe.info_targets, [])
        self.assertEqual(probe.cards, [])
        self.assertEqual(probe.watch_calls, [])
        self.assertEqual(getattr(probe, "_pending_bili_shares", {}), before_pending)
        self.assertTrue(result)
        # 同一句还有正向关键词「发我」：否定必须优先
        self.assertNotIn("解析结果已直接发送", str(result))

    async def test_只讲内容不要发_拒绝且允许文字回复(self):
        probe = IntentProbe()
        event = Event("只讲内容不要发", quoted=URL_B)
        result = await self._tool(probe).call(_ctx(event), target=BV_B)
        self.assertEqual(probe.info_targets, [])
        self.assertTrue(str(result).strip(), "应返回可转述的文字说明")

    async def test_别发了_不解析链接(self):
        probe = IntentProbe()
        event = Event(f"别发了 {URL_B}")
        result = await self._tool(probe).call(_ctx(event), target=BV_B)
        self.assertEqual(probe.info_targets, [])
        self.assertTrue(str(result).strip())

    async def test_Q4_上一个加模型B_指代A(self):
        plugin = IntentProbe()
        event = Event("上一个")
        plugin._remember_pending_bili_share(event, URL_A, target=BV_A)
        await self._tool(plugin).call(_ctx(event), target=BV_B)
        self.assertEqual([t.get("bvid") for t in plugin.info_targets], [BV_A])
        self.assertEqual(plugin.cards, [BV_A])

    async def test_Q5_上一个加recent_指代A(self):
        plugin = IntentProbe()
        event = Event("上一个")
        plugin._remember_pending_bili_share(event, URL_A, target=BV_A)
        await self._tool(plugin).call(_ctx(event), target="recent")
        self.assertEqual([t.get("bvid") for t in plugin.info_targets], [BV_A])
        self.assertEqual(plugin.cards, [BV_A])

    async def test_Q6_正文A加模型B_用A(self):
        plugin = IntentProbe()
        event = Event(f"帮我解析 {URL_A}")
        await self._tool(plugin).call(_ctx(event), target=BV_B)
        self.assertEqual([t.get("bvid") for t in plugin.info_targets], [BV_A])
        self.assertEqual(plugin.cards, [BV_A])

    async def test_模型传参不构成授权(self):
        plugin = IntentProbe()
        event = Event("嗯")
        await self._tool(plugin).call(_ctx(event), target=BV_B)
        self.assertEqual(plugin.info_targets, [])

    async def test_纠正后明确新目标按新目标解析(self):
        plugin = IntentProbe()
        event = Event(f"不是这个，是 {URL_A}", quoted=URL_B)
        await self._tool(plugin).call(_ctx(event), target=BV_B)
        self.assertEqual([t.get("bvid") for t in plugin.info_targets], [BV_A])

    async def test_仅纠正不下载只问清(self):
        plugin = IntentProbe()
        event = Event("不是这个", quoted=URL_B)
        result = await self._tool(plugin).call(_ctx(event), target=BV_B)
        self.assertEqual(plugin.info_targets, [])
        self.assertTrue(str(result).strip())

    async def test_多候选只问清不下载(self):
        plugin = IntentProbe()
        event = Event(f"看看这两个 {URL_A} {URL_B}")
        result = await self._tool(plugin).call(_ctx(event), target=BV_A)
        self.assertEqual(plugin.info_targets, [])
        self.assertIn("不止一条", str(result))


class IntentEntryTests(unittest.IsolatedAsyncioTestCase):
    async def test_自动触发_别发我_零下载零外发零观看(self):
        for text in ("别发我", "别发了", "只讲内容不要发", f"别发我 {URL_B}", f"别发了 {URL_B}", "只讲内容不要发 " + URL_B):
            with self.subTest(text=text):
                plugin = IntentProbe()
                event = Event(text)
                out = await _drain(plugin, event, trigger_mode="auto")
                self.assertEqual(out, [], "自动触发被拒绝时不应外发任何消息")
                self.assertEqual(plugin.info_targets, [])
                self.assertEqual(plugin.cards, [])
                self.assertEqual(plugin.watch_calls, [])
                self.assertEqual(getattr(plugin, "_pending_bili_shares", {}), {})

    async def test_自动触发_否定不建观看_即使静默模式(self):
        plugin = IntentProbe(mode="silent")
        event = Event(f"别发我 {URL_B}")
        out = await _drain(plugin, event, trigger_mode="auto")
        self.assertEqual(out, [])
        self.assertEqual(plugin.info_targets, [])
        self.assertEqual(plugin.watch_calls, [], "显式取消不偷看")

    async def test_手动命令_否定不外发(self):
        plugin = IntentProbe()
        event = Event(f"/bili解析 别发我 {URL_B}")
        out = await _drain(plugin, event, trigger_mode="manual", text_override=f"别发我 {URL_B}", show_errors=True, allow_quote=True)
        self.assertEqual(plugin.info_targets, [])
        self.assertTrue(any("不发" in line or "不处理" in line for line in out), out)

    async def test_手动命令_引用链接可解析(self):
        plugin = IntentProbe()
        event = Event("解析上面那个", quoted=URL_B)
        out = await _drain(plugin, event, trigger_mode="manual", show_errors=True, allow_quote=True)
        self.assertEqual([t.get("bvid") for t in plugin.info_targets], [BV_B])
        self.assertEqual(plugin.cards, [BV_B])

    async def test_自动触发_看看这个加引用B_查B(self):
        plugin = IntentProbe()
        event = Event("看看这个", quoted=URL_B)
        out = await _drain(plugin, event, trigger_mode="auto")
        self.assertEqual([t.get("bvid") for t in plugin.info_targets], [BV_B])
        self.assertEqual(plugin.cards, [BV_B])

    async def test_自动触发_上一个指代最近分享(self):
        plugin = IntentProbe()
        event = Event("上一个")
        plugin._remember_pending_bili_share(event, URL_A, target=BV_A)
        await _drain(plugin, event, trigger_mode="auto")
        self.assertEqual([t.get("bvid") for t in plugin.info_targets], [BV_A])

    async def test_分享后入库待解析供后续指代(self):
        plugin = IntentProbe()
        await _drain(plugin, Event(URL_A), trigger_mode="auto")
        ref = plugin._get_bili_share_reference(Event("上一个"))
        self.assertEqual(ref["status"], "unique")
        self.assertEqual(ref["target"], BV_A)

    async def test_自动触发_多候选只问清(self):
        plugin = IntentProbe()
        out = await _drain(plugin, Event(f"哪个好看 {URL_A} 还是 {URL_B}"), trigger_mode="auto")
        self.assertEqual(plugin.info_targets, [])
        self.assertTrue(any("不止一条" in line for line in out))
        self.assertEqual(plugin.cards, [])


class ReferenceIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def _plugin_with_ref(self, ref_text=URL_A, target=BV_A):
        plugin = IntentProbe()
        base = Event("")
        plugin._remember_pending_bili_share(base, ref_text, target=target)
        return plugin, base

    async def test_同群号跨平台不串指代(self):
        plugin, base = await self._plugin_with_ref()
        other = Event("上一个", platform="telegram")
        self.assertEqual(plugin._get_bili_share_reference(other)["status"], "none")
        self.assertEqual(plugin._get_bili_share_reference(base)["status"], "unique")

    async def test_同群号不同账号不串指代(self):
        plugin, base = await self._plugin_with_ref()
        other = Event("上一个", self_id="1000")
        self.assertEqual(plugin._get_bili_share_reference(other)["status"], "none")

    async def test_同群不同发起人不串指代(self):
        plugin, base = await self._plugin_with_ref()
        other = Event("上一个", sender="20002")
        self.assertEqual(plugin._get_bili_share_reference(other)["status"], "none")
        self.assertEqual(plugin._get_bili_share_reference(base)["status"], "unique")

    async def test_同会话群聊与私聊角色不串(self):
        plugin, base = await self._plugin_with_ref()
        other = Event("上一个", role="FriendMessage")
        self.assertEqual(plugin._get_bili_share_reference(other)["status"], "none")

    async def test_同群不同会话不串(self):
        plugin, base = await self._plugin_with_ref()
        other = Event("上一个", session="group:456")
        self.assertEqual(plugin._get_bili_share_reference(other)["status"], "none")

    async def test_过期指代只问清不下载(self):
        plugin = IntentProbe()
        base = Event("")
        plugin._remember_pending_bili_share(base, URL_A, target=BV_A)
        plugin._pending_bili_shares[plugin._share_actor_key(base)]["time"] = time.time() - 7200
        event = Event("上一个")
        self.assertEqual(plugin._get_bili_share_reference(event)["status"], "expired")
        result = await {t.name: t for t in create_tools(plugin)}["bili_parse_video"].call(_ctx(event), target=BV_A)
        self.assertEqual(plugin.info_targets, [])
        self.assertIn("过期", str(result))

    async def test_待解析与最近分享指向不同目标算歧义(self):
        plugin = IntentProbe()
        actor_event = Event("上一个")
        plugin._remember_pending_bili_share(actor_event, URL_A, target=BV_A)
        plugin._remember_recent_group_share(actor_event, {"bvid": BV_B, "title": "B"}, "简介")
        key = plugin._share_actor_key(actor_event)
        plugin._recent_group_share_context[key]["time"] = time.time()
        self.assertEqual(plugin._get_bili_share_reference(actor_event)["status"], "ambiguous")
        result = await {t.name: t for t in create_tools(plugin)}["bili_parse_video"].call(_ctx(actor_event), target=BV_A)
        self.assertEqual(plugin.info_targets, [])
        self.assertIn("不止一条", str(result))

    async def test_待解析与最近分享同一目标算唯一(self):
        plugin = IntentProbe()
        actor_event = Event("上一个")
        plugin._remember_pending_bili_share(actor_event, URL_A, target=BV_A)
        plugin._remember_recent_group_share(actor_event, {"bvid": BV_A, "title": "A"}, "简介")
        plugin._recent_group_share_context[plugin._share_actor_key(actor_event)]["time"] = time.time()
        self.assertEqual(plugin._get_bili_share_reference(actor_event)["status"], "unique")


if __name__ == "__main__":
    unittest.main()
