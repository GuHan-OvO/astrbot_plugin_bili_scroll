"""A2 写请求三态：单次尝试、unknown 不当失败/成功、不退额不重试、带图不降级、旧桥不换渠道。

全部离线：用 tests/fakes/http.py 的 FakeHttp 驱动真实的 ``_http_post`` 与各写接口，
用真实 SQLite（LayeredRuntime）+ EventRuntime 验证预算与状态迁移。
"""

import asyncio
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

# core/tools.py 需要 astrbot.core.agent 的桩（test_write_tools 导入时会装好）。
import test_write_tools  # noqa: E402,F401

from fakes.http import FakeHttp, HttpOutcome, install_fake_http  # noqa: E402

from core.bilibili import BilibiliAPIMixin  # noqa: E402
from core.config import BILI_DYNAMIC_IMAGE_URL, BILI_DYNAMIC_TEXT_URL  # noqa: E402
from core.dynamic import DynamicMixin  # noqa: E402
from core.layered_runtime import LayeredRuntime  # noqa: E402
from core.pc_bridge import (  # noqa: E402
    PC_API_VERSION,
    deliver_via_pc,
    share_via_pc,
)
from core.proactive import ProactiveMixin  # noqa: E402
from core.runtime import ActionRequest, EventRuntime  # noqa: E402
from core.tools import create_tools  # noqa: E402
from core.utils import UtilsMixin  # noqa: E402
from core.write_result import WriteResult, WriteState  # noqa: E402

WRITE_STATES = {"ok", "failed_definitely", "unknown"}


class _HttpProbe(UtilsMixin):
    def __init__(self):
        self.config = {"BILI_JCT": "csrf", "DEDE_USER_ID": "10001"}
        self._wbi_keys_cache = {}


class _WriteBot(UtilsMixin, BilibiliAPIMixin):
    def __init__(self, config=None):
        self.config = {
            "BILI_JCT": "csrf",
            "DEDE_USER_ID": "10001",
            "COMMENT_VERIFY_ENABLED": False,
            "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0,
            "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0,
            "AUTONOMOUS_REPLY_DAILY_LIMIT": 0,
            "AUTONOMOUS_PRIVATE_DAILY_LIMIT": 0,
            "PROACTIVE_COMMENT_DAILY_LIMIT": 1,
            "BILI_WRITE_TOOL_PERMISSION": "anyone",
            **(config or {}),
        }


class _ProactiveWriteBot(_WriteBot, ProactiveMixin):
    def __init__(self, config=None, runtime=None):
        super().__init__(config)
        self.event_runtime = runtime

    def _load_json(self, path, default=None):
        return default


class _DynamicWriteBot(_WriteBot, DynamicMixin):
    pass


def _folder_ok():
    return HttpOutcome.json({"code": 0, "data": {"list": [{"id": 7, "title": "默认收藏夹"}]}})


class HttpLayerTests(unittest.IsolatedAsyncioTestCase):
    async def test_写请求默认只尝试一次_超时与断连(self):
        for outcome, exc_type in (
            (HttpOutcome.timeout(), asyncio.TimeoutError),
            (HttpOutcome.disconnect(), ConnectionResetError),
        ):
            with self.subTest(outcome=outcome.kind):
                server = FakeHttp(outcome, outcome, outcome)
                with install_fake_http(server, modules=("core.utils",)):
                    with self.assertRaises(exc_type):
                        await _HttpProbe()._http_post("https://api.bilibili.com/x/write", headers={}, data={})
                self.assertEqual(len(server.attempts), 1, "写请求默认不得重试")
                self.assertEqual(len(server.dispatched), 1)

    async def test_写请求412只尝试一次(self):
        server = FakeHttp(HttpOutcome.http_412(), HttpOutcome.http_412())
        with install_fake_http(server, modules=("core.utils",)):
            payload, response = await _HttpProbe()._http_post("https://api.bilibili.com/x/write", headers={}, data={})
        self.assertEqual(payload["code"], -412)
        self.assertEqual(response.status, 412)
        self.assertEqual(len(server.attempts), 1)

    async def test_写请求响应体损坏只尝试一次并抛出解析错误(self):
        server = FakeHttp(HttpOutcome.corrupt(), HttpOutcome.corrupt())
        with install_fake_http(server, modules=("core.utils",)):
            with self.assertRaises(ValueError):
                await _HttpProbe()._http_post("https://api.bilibili.com/x/write", headers={}, data={})
        self.assertEqual(len(server.attempts), 1)

    async def test_读请求保留退避重试(self):
        server = FakeHttp(HttpOutcome.timeout(), HttpOutcome.timeout(), HttpOutcome.timeout())
        with install_fake_http(server, modules=("core.utils",)), patch(
            "core.utils.asyncio.sleep", new=AsyncMock()
        ) as sleep:
            with self.assertRaises(asyncio.TimeoutError):
                await _HttpProbe()._http_get("https://api.bilibili.com/x/read", headers={"User-Agent": "ua"})
        self.assertEqual(len(server.attempts), 3, "读请求默认仍重试 2 次（共 3 次尝试）")
        self.assertEqual(sleep.await_count, 2)


class WriteTriStateTests(unittest.IsolatedAsyncioTestCase):
    """每个写接口：超时/断连/响应损坏 → 恰好 1 次请求、unknown；412 → 1 次、failed_definitely。"""

    async def _call(self, action, bot, server):
        with install_fake_http(server):
            if action == "like":
                return await bot._like_video(4242)
            if action == "coin":
                return await bot._coin_video(4242, num=1)
            if action == "comment":
                return await bot._send_comment(4242, "写得不错")
            if action == "reply":
                return await bot._send_reply(4242, 100, 1, "回复你一下")
            if action == "fav":
                return await bot._fav_video(4242)
            if action == "follow":
                return await bot._follow_user(10002)
            raise AssertionError(action)

    async def test_七类写动作超时断连损坏均为unknown且只发一次(self):
        actions = ("like", "coin", "comment", "reply", "fav", "follow")
        for action in actions:
            for outcome in (HttpOutcome.timeout(), HttpOutcome.disconnect(), HttpOutcome.corrupt()):
                with self.subTest(action=action, outcome=outcome.kind):
                    bot = _WriteBot()
                    if action == "fav":
                        server = FakeHttp(_folder_ok(), outcome, outcome, outcome)
                    else:
                        server = FakeHttp(outcome, outcome, outcome)
                    result = await self._call(action, bot, server)
                    self.assertIsInstance(result, WriteResult)
                    self.assertIs(result.state, WriteState.UNKNOWN)
                    self.assertEqual(result.state.value, "unknown")
                    self.assertFalse(result, "unknown 不能被当作成功")
                    self.assertFalse(result.ok)
                    self.assertEqual(server.count("POST"), 1, "写请求只能派发一次")
                    self.assertEqual(len(server.dispatched_posts), 1)
                    self.assertEqual(len(server.attempts), 2 if action == "fav" else 1)

    async def test_写请求412是一次请求且属明确拒绝(self):
        for action in ("like", "coin", "comment", "reply", "fav", "follow"):
            with self.subTest(action=action):
                bot = _WriteBot()
                if action == "fav":
                    server = FakeHttp(_folder_ok(), HttpOutcome.http_412(), HttpOutcome.http_412())
                else:
                    server = FakeHttp(HttpOutcome.http_412(), HttpOutcome.http_412())
                result = await self._call(action, bot, server)
                self.assertIs(result.state, WriteState.FAILED_DEFINITELY)
                self.assertFalse(result)
                self.assertEqual(server.count("POST"), 1, "412 不得重试")
                self.assertEqual(result.code, -412)

    async def test_平台明确拒绝是failed_definitely并保留code与原因(self):
        bot = _WriteBot()
        server = FakeHttp(HttpOutcome.json({"code": 12002, "message": "评论区已关闭"}))
        with install_fake_http(server):
            sink = {}
            result = await bot._send_comment(4242, "你好", error_sink=sink)
        self.assertIs(result.state, WriteState.FAILED_DEFINITELY)
        self.assertEqual(result.code, 12002)
        self.assertIn("评论区已关闭", sink.get("hint", ""))
        self.assertEqual(len(server.attempts), 1)

    async def test_回执缺code或非dict不算成功(self):
        for payload in ({"data": {"rpid": 9}}, {"code": None}, "not-a-dict", None):
            with self.subTest(payload=payload):
                bot = _WriteBot()
                server = FakeHttp(HttpOutcome.json(payload))
                with install_fake_http(server):
                    result = await bot._send_comment(4242, "你好")
                self.assertIs(result.state, WriteState.UNKNOWN)
                self.assertFalse(result)

    async def test_成功回执保留rpid(self):
        bot = _WriteBot()
        server = FakeHttp(HttpOutcome.json({"code": 0, "data": {"rpid": 98765}}))
        with install_fake_http(server):
            result = await bot._send_comment(4242, "你好")
        self.assertTrue(result.ok)
        self.assertTrue(result)
        self.assertEqual(result.rpid, 98765)
        self.assertEqual(result.value, 98765)


class WriteBudgetRuntimeTests(unittest.IsolatedAsyncioTestCase):
    """真实 EventRuntime + LayeredRuntime：unknown 不退额不重试，failed_definitely 才退一次并可重试。"""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-a2-")
        self.layered = LayeredRuntime(
            {
                "DEDE_USER_ID": "10001",
                "BILI_JCT": "csrf",
                "COMMENT_VERIFY_ENABLED": False,
                "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0,
                "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0,
                "PROACTIVE_COMMENT_DAILY_LIMIT": 1,
            },
            Path(self._tmp.name) / "bot.sqlite3",
        )
        await self.layered.open()
        self.runtime = EventRuntime(observer=self.layered)
        self.bot = _ProactiveWriteBot(
            {"PROACTIVE_COMMENT_DAILY_LIMIT": 1, "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0, "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0},
            runtime=self.runtime,
        )
        self.bot.layered_runtime = self.layered

    async def asyncTearDown(self):
        await self.runtime.close()
        await self.layered.close()
        self._tmp.cleanup()

    async def _counter(self):
        value = await self.layered.db.fetch_value(
            "SELECT count FROM counters WHERE bucket=?",
            ("behavior:proactive_comment:day",),
            0,
        )
        return float(value or 0)

    async def _action(self, key):
        return await self.layered.db.fetch_one("SELECT state,budget FROM actions WHERE key=?", (key,))

    async def test_unknown不退额不自动重试且同键再试零请求(self):
        key = "proactive_comment:a2-unknown"
        server = FakeHttp(HttpOutcome.timeout(), HttpOutcome.json({"code": 0, "data": {"rpid": 1}}))
        with install_fake_http(server):
            outcome = await self.bot._execute_proactive_action(
                key, "proactive_comment", "BV1", lambda: self.bot._send_comment(4242, "写得不错")
            )
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.state, "unknown")
        self.assertEqual(server.count("POST"), 1)
        self.assertEqual(await self._counter(), 1.0, "unknown 必须保留占额")
        row = await self._action(key)
        self.assertEqual(row["state"], "unknown")
        self.assertNotEqual(row["budget"], "[]", "unknown 不得清空预算占额记录")

        # 同键再试（新进程/新 runtime 也一样）：直接拒绝，不再发请求、不再扣额。
        retry_server = FakeHttp(HttpOutcome.json({"code": 0, "data": {"rpid": 2}}))
        with install_fake_http(retry_server):
            again = await self.bot._execute_proactive_action(
                key, "proactive_comment", "BV1", lambda: self.bot._send_comment(4242, "写得不错")
            )
        self.assertFalse(again.success)
        self.assertTrue(again.duplicate)
        self.assertEqual(again.state, "unknown")
        self.assertEqual(len(retry_server.attempts), 0, "unknown 离开可重试入口")
        self.assertEqual(await self._counter(), 1.0)

        fresh = EventRuntime(observer=self.layered)
        try:
            with install_fake_http(retry_server):
                third = await fresh.execute(
                    ActionRequest(key=key, kind="proactive_comment", target_id="BV1"),
                    lambda: self.bot._send_comment(4242, "写得不错"),
                )
        finally:
            await fresh.close()
        self.assertFalse(third.success)
        self.assertEqual(third.state, "unknown")
        self.assertEqual(len(retry_server.attempts), 0)

    async def test_failed_definitely退一次额且可安全重试(self):
        key = "proactive_comment:a2-definite"
        server = FakeHttp(HttpOutcome.json({"code": 12002, "message": "评论区已关闭"}))
        with install_fake_http(server):
            failed = await self.bot._execute_proactive_action(
                key, "proactive_comment", "BV1", lambda: self.bot._send_comment(4242, "写得不错")
            )
        self.assertFalse(failed.success)
        self.assertEqual(failed.state, "failed")
        self.assertIn("评论区已关闭", failed.reason)
        self.assertEqual(server.count("POST"), 1)
        self.assertEqual(await self._counter(), 0.0, "明确失败必须退回占额")
        row = await self._action(key)
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["budget"], "[]")

        retry_server = FakeHttp(HttpOutcome.json({"code": 0, "data": {"rpid": 555}}))
        with install_fake_http(retry_server):
            retried = await self.bot._execute_proactive_action(
                key, "proactive_comment", "BV1", lambda: self.bot._send_comment(4242, "写得不错")
            )
        self.assertTrue(retried.success)
        self.assertEqual(retried.state, "succeeded")
        self.assertEqual(retried.value.rpid, 555)
        self.assertEqual(retry_server.count("POST"), 1)
        self.assertEqual(await self._counter(), 1.0, "重试只重新占一次额")

    async def test_失败只退一次_不会多退(self):
        key = "proactive_comment:a2-refund-once"
        # 先成功占掉唯一额度，再用另一键明确失败：失败只退自己那一次。
        ok_server = FakeHttp(HttpOutcome.json({"code": 0, "data": {"rpid": 1}}))
        with install_fake_http(ok_server):
            ok = await self.bot._execute_proactive_action(
                "proactive_comment:a2-holder", "proactive_comment", "BV9",
                lambda: self.bot._send_comment(1, "先占位"),
            )
        self.assertTrue(ok.success)
        self.assertEqual(await self._counter(), 1.0)
        # 额度已满：第二个动作直接被预算拦下，不发请求
        blocked_server = FakeHttp(HttpOutcome.json({"code": 0, "data": {"rpid": 2}}))
        with install_fake_http(blocked_server):
            blocked = await self.bot._execute_proactive_action(
                key, "proactive_comment", "BV1", lambda: self.bot._send_comment(4242, "超额"),
            )
        self.assertFalse(blocked.success)
        self.assertTrue(blocked.reason.startswith("budget_exhausted:"))
        self.assertEqual(len(blocked_server.attempts), 0)
        self.assertEqual(await self._counter(), 1.0)

    async def test_工具写评论遇到unknown明确告知不重试(self):
        plugin = _ProactiveWriteBot(
            {"BILI_WRITE_TOOL_PERMISSION": "anyone", "ENABLE_LLM_TOOLS": True}, runtime=self.runtime
        )
        tools = {tool.name: tool for tool in create_tools(plugin)}
        server = FakeHttp(HttpOutcome.timeout(), HttpOutcome.timeout())
        with install_fake_http(server):
            result = await tools["bili_action"].call(None, action="comment", target="4242", text="写得不错")
        self.assertIn("结果未知", result)
        self.assertIn("不会自动重试", result)
        self.assertEqual(server.count("POST"), 1, "工具路径也不得因超时重发")
        row = await self.layered.db.fetch_one(
            "SELECT state FROM actions WHERE kind='tool_comment'"
        )
        self.assertEqual(row["state"], "unknown")

    async def test_工具写评论明确失败回给模型平台原因(self):
        plugin = _ProactiveWriteBot(
            {"BILI_WRITE_TOOL_PERMISSION": "anyone", "ENABLE_LLM_TOOLS": True}, runtime=self.runtime
        )
        tools = {tool.name: tool for tool in create_tools(plugin)}
        server = FakeHttp(HttpOutcome.json({"code": 12002, "message": "评论区已关闭"}))
        with install_fake_http(server):
            result = await tools["bili_action"].call(None, action="comment", target="4242", text="写得不错")
        self.assertIn("失败", result)
        self.assertIn("评论区已关闭", result)
        self.assertEqual(server.count("POST"), 1)
        self.assertEqual(await self._counter(), 0.0)


class ImageDynamicTests(unittest.IsolatedAsyncioTestCase):
    _CONFIG = {
        "DEDE_USER_ID": "10001",
        "BILI_JCT": "csrf",
        "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0,
        "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0,
        "DYNAMIC_DAILY_COUNT": 1,
        "AUTONOMOUS_DYNAMIC_DAILY_LIMIT": 2,
    }

    async def _rebuild(self):
        for name in ("runtime", "layered"):
            existing = getattr(self, name, None)
            if existing is not None:
                await existing.close()
        if self._tmp is None:
            self._tmp = tempfile.TemporaryDirectory(prefix="bili-a2-dyn-")
        self.layered = LayeredRuntime(
            self._CONFIG,
            Path(self._tmp.name) / f"bot-{uuid.uuid4().hex[:8]}.sqlite3",
        )
        await self.layered.open()
        self.runtime = EventRuntime(observer=self.layered)
        self.bot = _DynamicWriteBot()
        self.bot.event_runtime = self.runtime
        self.img = {"img_src": "https://i0.hdslb.com/a.png", "img_width": 10, "img_height": 10}

    async def asyncSetUp(self):
        self._tmp = None
        self.runtime = None
        self.layered = None
        await self._rebuild()

    async def asyncTearDown(self):
        await self.runtime.close()
        await self.layered.close()
        self._tmp.cleanup()

    async def test_带图响应丢失_图片1次纯文字0次状态unknown(self):
        for outcome in (HttpOutcome.timeout(), HttpOutcome.disconnect(), HttpOutcome.corrupt()):
            with self.subTest(outcome=outcome.kind):
                await self._rebuild()
                key = f"post_dynamic:a2:{outcome.kind}"
                state = {"sent": False}
                server = FakeHttp(outcome, HttpOutcome.json({"code": 0}), HttpOutcome.json({"code": 0}))
                with install_fake_http(server):
                    outcome_obj = await self.runtime.execute(
                        ActionRequest(key=key, kind="post_dynamic", target_id="self"),
                        lambda: self.bot._post_dynamic_with_image("今天的小结", self.img, state),
                    )
                self.assertFalse(outcome_obj.success)
                self.assertEqual(outcome_obj.state, "unknown")
                self.assertFalse(state["sent"])
                self.assertEqual(len(server.attempts), 1, "图片请求 1 次、纯文字动态 0 次")
                self.assertEqual(server.attempts[0].url, BILI_DYNAMIC_IMAGE_URL)
                texts = [r for r in server.attempts if r.url == BILI_DYNAMIC_TEXT_URL]
                self.assertEqual(texts, [])
                row = await self.layered.db.fetch_one("SELECT state,budget FROM actions WHERE key=?", (key,))
                self.assertEqual(row["state"], "unknown")
                self.assertNotEqual(row["budget"], "[]", "带图结果未知保留占额")
                count = await self.layered.db.fetch_value(
                    "SELECT count FROM counters WHERE bucket=?",
                    ("behavior:post_dynamic:day",),
                    0,
                )
                self.assertEqual(float(count or 0), 1.0)

    async def test_带图结果未知后同键重放零请求(self):
        key = "post_dynamic:a2:replay"
        state = {"sent": False}
        server = FakeHttp(HttpOutcome.timeout())
        with install_fake_http(server):
            first = await self.runtime.execute(
                ActionRequest(key=key, kind="post_dynamic", target_id="self"),
                lambda: self.bot._post_dynamic_with_image("今天的小结", self.img, state),
            )
        self.assertEqual(first.state, "unknown")
        replay = FakeHttp(HttpOutcome.json({"code": 0}))
        with install_fake_http(replay):
            second = await self.runtime.execute(
                ActionRequest(key=key, kind="post_dynamic", target_id="self"),
                lambda: self.bot._post_dynamic_with_image("今天的小结", self.img, state),
            )
        self.assertFalse(second.success)
        self.assertEqual(second.state, "unknown")
        self.assertEqual(len(replay.attempts), 0)

    async def test_带图平台明确拒绝只发图片一次且不在函数内降级(self):
        state = {"sent": False}
        server = FakeHttp(HttpOutcome.json({"code": 10001, "message": "参数错误"}))
        with install_fake_http(server):
            result = await self.bot._post_dynamic_with_image("今天的小结", self.img, state)
        self.assertIs(result.state, WriteState.FAILED_DEFINITELY)
        self.assertEqual(result.code, 10001)
        self.assertFalse(state["sent"])
        self.assertEqual(len(server.attempts), 1)
        self.assertEqual(server.attempts[0].url, BILI_DYNAMIC_IMAGE_URL)

    async def test_本地校验失败不派发任何请求(self):
        server = FakeHttp(HttpOutcome.json({"code": 0}))
        with install_fake_http(server):
            bad_text = await self.bot._post_dynamic_with_image("   ", self.img)
            bad_img = await self.bot._post_dynamic_with_image("正文", {"img_src": ""})
            bad_text_plain = await self.bot._post_dynamic_text("")
        for result in (bad_text, bad_img, bad_text_plain):
            self.assertIs(result.state, WriteState.FAILED_DEFINITELY)
            self.assertFalse(result)
        self.assertEqual(len(server.attempts), 0)

    async def test_纯文字动态超时也是unknown且一次请求(self):
        server = FakeHttp(HttpOutcome.timeout(), HttpOutcome.timeout())
        with install_fake_http(server):
            result = await self.bot._post_dynamic_text("今天的小结")
        self.assertIs(result.state, WriteState.UNKNOWN)
        self.assertEqual(len(server.attempts), 1)
        self.assertEqual(server.attempts[0].url, BILI_DYNAMIC_TEXT_URL)


class _Api:
    api_version = PC_API_VERSION

    def __init__(self, behavior="ok", fail_exc=None):
        self.behavior = behavior
        self.fail_exc = fail_exc
        self.calls = []
        self.recorded = []

    async def send_reality_touch_chat(self, umo, text, **kwargs):
        self.calls.append((umo, text, dict(kwargs)))
        if self.fail_exc is not None:
            raise self.fail_exc
        if self.behavior == "ok":
            return True
        if self.behavior == "none":
            return None
        if self.behavior == "false":
            return False
        if self.behavior == "not_claimed":
            return {"status": "not_claimed", "reason": "host_not_ready"}
        if self.behavior == "delivered_dict":
            return {"status": "delivered"}
        if self.behavior == "ambiguous_dict":
            return {"status": "maybe"}
        raise AssertionError(self.behavior)

    async def record_reality_touch_output(self, user_id, text):
        self.recorded.append((user_id, text))


class _LegacyApi:
    """7.0.0 形状：只收两个位置参数，无 **kwargs。"""

    api_version = PC_API_VERSION

    def __init__(self, result=True, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []

    async def send_reality_touch_chat(self, umo, text):
        self.calls.append((umo, text))
        if self.exc is not None:
            raise self.exc
        return self.result


class _SyncApi:
    """同步门面：发送前 TypeError 也不能证明未领取。"""

    api_version = PC_API_VERSION

    def __init__(self, exc):
        self.exc = exc
        self.calls = []

    def send_reality_touch_chat(self, umo, text):
        self.calls.append((umo, text))
        raise self.exc


class _Star:
    def __init__(self, api):
        self.name = "astrbot_plugin_private_companion"
        self.star_cls = type("X", (), {"extension_api": api})()


class _Context:
    def __init__(self, api=None, umo="aiocqhttp:FriendMessage:10001"):
        self._api = api
        self.umo = umo
        self.qq_direct = []

    def get_all_stars(self):
        if self._api is None:
            return []
        return [_Star(self._api)]

    async def send_message(self, umo, chain):
        self.qq_direct.append(umo)


UMO = "aiocqhttp:FriendMessage:10001"


class PcBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_按签名能力选一种调用不靠异常重调(self):
        kw_api = _Api("ok")
        result = await deliver_via_pc(kw_api, UMO, "看这个视频")
        self.assertEqual(result.state.value, "ok")
        self.assertEqual(len(kw_api.calls), 1)
        self.assertIn("operation_key", kw_api.calls[0][2])

        legacy = _LegacyApi(True)
        result = await deliver_via_pc(legacy, UMO, "看这个视频")
        self.assertEqual(result.state.value, "ok")
        self.assertEqual(legacy.calls, [(UMO, "看这个视频")], "老门面只调用一次、两个位置参数")

    async def test_发送前后TypeError异常None都只能是提前失败或unknown且只调用一次(self):
        cases = {
            "async_发送后TypeError": (_Api(fail_exc=TypeError("bad reply after send")), "unknown"),
            "async_发送后RuntimeError": (_Api(fail_exc=RuntimeError("通道挂了")), "unknown"),
            "返回None": (_Api("none"), "unknown"),
            "返回False假值": (_Api("false"), "unknown"),
            "含糊dict": (_Api("ambiguous_dict"), "unknown"),
            "老门面发送后TypeError": (_LegacyApi(exc=TypeError("after send")), "unknown"),
            "同步门面发送前TypeError": (_SyncApi(TypeError("unexpected keyword argument")), "unknown"),
        }
        for name, (api, expected) in cases.items():
            with self.subTest(name=name):
                result = await deliver_via_pc(api, UMO, "看这个视频")
                self.assertEqual(result.state.value, expected)
                self.assertFalse(result)
                self.assertIn(len(api.calls), (0, 1), "绝不能出现第二次调用")
                self.assertEqual(len(api.calls), 1)

    async def test_宿主明确未领取才是failed_definitely(self):
        result = await deliver_via_pc(_Api("not_claimed"), UMO, "看这个视频")
        self.assertIs(result.state, WriteState.FAILED_DEFINITELY)
        self.assertFalse(result)

    async def test_宿主明确送达是ok(self):
        api = _Api("delivered_dict")
        result = await deliver_via_pc(api, UMO, "看这个视频")
        self.assertTrue(result.ok)
        self.assertEqual(api.recorded, [("10001", "看这个视频")])

    async def test_发送前本地校验失败可直接失败且不调用宿主(self):
        api = _Api("ok")
        self.assertFalse(await deliver_via_pc(api, "", "正文"))
        self.assertFalse(await deliver_via_pc(api, "bad-umo", "正文"))
        self.assertFalse(await deliver_via_pc(api, UMO, ""))
        self.assertEqual(api.calls, [])

    async def test_share_via_pc_无扩展允许退回主通道(self):
        ok, text = await share_via_pc(_Context(None), UMO, "prompt", "兜底")
        self.assertIsInstance(ok, WriteResult)
        self.assertTrue(ok.failed_definitely)
        self.assertEqual(text, "兜底")

    async def test_share_via_pc_异常后结果未知不回退(self):
        api = _Api(fail_exc=TypeError("post-send type error"))
        outcome, _text = await share_via_pc(_Context(api), UMO, "prompt", "兜底")
        self.assertTrue(outcome.unknown)
        self.assertEqual(len(api.calls), 1)


class _RecommendBot(ProactiveMixin):
    def __init__(self, config, context):
        self.config = dict(config)
        self.context = context


class OwnerRecommendChannelTests(unittest.IsolatedAsyncioTestCase):
    def _bot(self, api, **config):
        context = _Context(api)
        bot = _RecommendBot(
            {
                "OWNER_QQ_UMO": UMO,
                "LINK_COMPANION_ENABLE": True,
                "OWNER_NAME": "主人",
                **config,
            },
            context,
        )
        return bot, context

    async def test_旧桥发送后异常TypeError或None均不QQ直发_只调用一次(self):
        for name, api in {
            "发送后异常": _Api(fail_exc=RuntimeError("回执丢了")),
            "发送后TypeError": _Api(fail_exc=TypeError("bad reply")),
            "返回None": _Api("none"),
            "返回False": _Api("false"),
            "同步TypeError": _SyncApi(TypeError("unexpected keyword argument")),
        }.items():
            with self.subTest(name=name):
                bot, context = self._bot(api)
                result = await bot._send_owner_recommend_qq("挺有意思", "BV1xx411c7mD")
                self.assertEqual(result.state.value, "unknown")
                self.assertFalse(result)
                self.assertEqual(len(api.calls), 1, "不得第二次调用")
                self.assertEqual(context.qq_direct, [], "结果未知时不得回退 QQ 直发")

    async def test_找不到陪伴扩展才退回QQ直发一次(self):
        bot, context = self._bot(None)
        result = await bot._send_owner_recommend_qq("挺有意思", "BV1xx411c7mD")
        self.assertTrue(result.ok)
        self.assertEqual(context.qq_direct, [UMO])

    async def test_宿主明确未领取才退回QQ直发(self):
        api = _Api("not_claimed")
        bot, context = self._bot(api)
        result = await bot._send_owner_recommend_qq("挺有意思", "BV1xx411c7mD")
        self.assertTrue(result.ok)
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(context.qq_direct, [UMO])

    async def test_陪伴送达成功不QQ直发(self):
        api = _Api("ok")
        bot, context = self._bot(api)
        result = await bot._send_owner_recommend_qq("挺有意思", "BV1xx411c7mD")
        self.assertTrue(result.ok)
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(context.qq_direct, [])

    async def test_QQ直发异常也算unknown(self):
        api = None
        bot, context = self._bot(api)

        async def boom(umo, chain):
            raise RuntimeError("QQ 平台断线")

        context.send_message = boom
        result = await bot._send_owner_recommend_qq("挺有意思", "BV1xx411c7mD")
        self.assertEqual(result.state.value, "unknown")


if __name__ == "__main__":
    unittest.main()
