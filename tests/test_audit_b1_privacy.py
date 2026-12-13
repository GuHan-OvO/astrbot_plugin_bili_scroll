"""审计 B1 批次（隐私/安全三修）回归：A13-02 / A5-04 / A5-03。

- A13-02：LLM 工具 recall_conversation 必须带调用方身份，非管理员只能读自己的对话记忆。
- A5-04：单字关键词（滚/死）不再按裸子串匹配，正常评论不被整条吞掉。
- A5-03：私信入口先查本地黑名单（block_log.json），与评论/直播同源。
"""

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401  # 装 astrbot.core.agent 桩

from core.affection import AffectionMixin  # noqa: E402
from core.memory import MemoryMixin  # noqa: E402
from core.private_messages import PrivateMessageMixin  # noqa: E402
from core.runtime import EventState  # noqa: E402
from core.tools import create_tools  # noqa: E402


class _Event:
    def __init__(self, admin=False, message_type="GroupMessage", uid="42"):
        self._admin = admin
        self._type = message_type
        self._uid = uid

    def is_admin(self):
        return self._admin

    def get_message_type(self):
        return self._type

    def get_sender_id(self):
        return self._uid


class _ToolPlugin:
    """只满足 create_tools 与 recall 工具所需的最小插件壳。"""

    def __init__(self):
        self.config = {"ENABLE_LLM_TOOLS": True}
        self.context = types.SimpleNamespace()
        self.event_runtime = types.SimpleNamespace(execute=None)
        self.calls = []

    def _recall_caller_identity(self, event):
        return MemoryMixin._recall_caller_identity(self, event)

    async def _search_memories(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return []


def _recall(plugin, event, query="上次说的那个", **kwargs):
    """同步跑一次 bili_recall(memory_type="conversation")，返回插件记录到的调用参数。"""
    tool = next(t for t in create_tools(plugin) if t.name == "bili_recall")
    context = types.SimpleNamespace(context=types.SimpleNamespace(event=event))
    asyncio.run(tool.call(context, memory_type="conversation", query=query, **kwargs))
    return plugin.calls[-1][1] if plugin.calls else {}


class BlockedKeywordTests(unittest.TestCase):
    def test_正常评论不再被单字关键词吞掉(self):
        self.assertFalse(AffectionMixin._is_blocked("笑死我了这个弹幕"))
        self.assertFalse(AffectionMixin._is_blocked("滚动屏幕的那个字幕太好笑了"))
        self.assertFalse(AffectionMixin._is_blocked("我都快笑死了"))

    def test_真正的辱骂仍然命中(self):
        self.assertTrue(AffectionMixin._is_blocked("傻逼"))
        self.assertTrue(AffectionMixin._is_blocked("你这个废物"))
        self.assertTrue(AffectionMixin._is_blocked("去死吧"))
        self.assertTrue(AffectionMixin._is_blocked("滚开"))

    def test_单字独立成词才算辱骂(self):
        self.assertTrue(AffectionMixin._is_blocked("滚"))
        self.assertTrue(AffectionMixin._is_blocked("滚！"))
        self.assertTrue(AffectionMixin._is_blocked("  死  "))

    def test_空文本不触发(self):
        self.assertFalse(AffectionMixin._is_blocked(""))
        self.assertFalse(AffectionMixin._is_blocked(None))


class RecallIdentityTests(unittest.TestCase):
    def test_管理员保持全量(self):
        scope, uid = MemoryMixin._recall_caller_identity(object(), _Event(admin=True))
        self.assertEqual(scope, "admin")
        self.assertEqual(uid, "")

    def test_群成员按发言人收窄(self):
        scope, uid = MemoryMixin._recall_caller_identity(
            object(), _Event(admin=False, message_type="GroupMessage", uid="1001")
        )
        self.assertEqual(scope, "qq_group")
        self.assertEqual(uid, "1001")

    def test_私聊单独取域(self):
        scope, uid = MemoryMixin._recall_caller_identity(
            object(), _Event(admin=False, message_type="FriendMessage", uid="1002")
        )
        self.assertEqual(scope, "qq_private")
        self.assertEqual(uid, "1002")

    def test_没有事件时按最严格处理(self):
        self.assertEqual(MemoryMixin._recall_caller_identity(object(), None), ("qq_group", ""))

    def test_跨用户对话记忆不进结果(self):
        memory = MemoryMixin()
        mine = {"scope": "bili_comment", "memory_type": "chat", "user_id": "1001", "text": "a"}
        other = {"scope": "bili_comment", "memory_type": "chat", "user_id": "2002", "text": "b"}
        self.assertTrue(memory._memory_visible_to(mine, "bili_comment", "1001"))
        self.assertFalse(memory._memory_visible_to(other, "bili_comment", "1001"))
        # 不带 user_id 时护栏整段跳过——这正是 A13-02 的成因，工具侧必须补上身份
        self.assertTrue(memory._memory_visible_to(other, "bili_comment", ""))

    def test_群成员调用工具时强制用自己的uid(self):
        plugin = _ToolPlugin()
        kwargs = _recall(plugin, _Event(admin=False, uid="1001"))
        self.assertEqual(kwargs.get("user_id"), "1001")
        self.assertEqual(kwargs.get("reader_scope"), "qq_group")

    def test_模型伪造他人uid无效(self):
        plugin = _ToolPlugin()
        kwargs = _recall(plugin, _Event(admin=False, uid="1001"), user_id="2002")
        self.assertEqual(kwargs.get("user_id"), "1001")

    def test_管理员调用保持不限(self):
        plugin = _ToolPlugin()
        kwargs = _recall(plugin, _Event(admin=True, uid="42"))
        self.assertEqual(kwargs.get("reader_scope"), "admin")
        self.assertIsNone(kwargs.get("user_id"))


class PrivateBlocklistTests(unittest.TestCase):
    class _Stub(PrivateMessageMixin):
        def __init__(self, log):
            self._log = log

        def _load_json(self, path, default=None):
            return self._log

    def test_黑名单内返回真(self):
        stub = self._Stub({"123": {"reason": "x"}})
        self.assertTrue(stub._private_sender_blocked("123"))
        self.assertTrue(stub._private_sender_blocked(123))

    def test_不在黑名单返回假(self):
        stub = self._Stub({"123": {}})
        self.assertFalse(stub._private_sender_blocked("456"))

    def test_损坏文件不抛异常(self):
        self.assertFalse(self._Stub(None)._private_sender_blocked("123"))
        self.assertFalse(self._Stub([])._private_sender_blocked("123"))


class PrivateBlocklistWiringTests(unittest.TestCase):
    """A5-03 的接线测试：只测 helper 抓不到「拦截线被删掉」这种回归。"""

    class _Runtime:
        def __init__(self):
            self.calls = []

        async def claim(self, event, **kwargs):
            return types.SimpleNamespace(accepted=True, event_key="k1")

        async def transition(self, key, state, reason):
            self.calls.append((key, state, reason))

    class _Stub(PrivateMessageMixin):
        def __init__(self):
            self.config = {"OWNER_MID": "", "DEDE_USER_ID": ""}
            self.event_runtime = PrivateBlocklistWiringTests._Runtime()

        def _private_runtime_event(self, message):
            return object()

        def _private_sender_blocked(self, mid):
            return True

        def _private_sender_protected(self, mid):
            return False

    def test_黑名单私信在内容判定前被拦下(self):
        stub = self._Stub()
        message = {
            "sender_uid": "123",
            "username": "u",
            "content": "你好",
            "msg_key": "m1",
            "retry_count": 0,
        }
        with patch("core.private_messages.assess_private_message") as assess:
            handled = asyncio.run(stub._handle_private_message(message, None))
        self.assertTrue(handled)
        assess.assert_not_called()
        self.assertEqual(stub.event_runtime.calls, [("k1", EventState.IGNORED, "blocked_user")])


if __name__ == "__main__":
    unittest.main()
