"""审计 B2 批次回归：A3-02 / A7-04（outbox 覆盖丢条目）、A11-01（私信失败不落 FAILED）。"""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import test_write_tools  # noqa: E402,F401

from core.memory_outbox import MemoryOutbox  # noqa: E402
from core.private_messages import PrivateMessageMixin  # noqa: E402
from core.runtime import EventState  # noqa: E402


class OutboxFlushTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="bili-outbox-")
        self.box = MemoryOutbox(os.path.join(self._dir, "memory_outbox.json"))

    def _entries(self):
        return {item["key"]: item for item in self.box._load()["entries"]}

    def test_投递期间新入队的条目不会被覆盖(self):
        self.box.enqueue("persona_life", {"content": "旧"}, key="old-1")

        async def sender(kind, payload):
            # 模拟 await 期间 mc_bridge 又失败一次、同步写进外发件箱
            self.box.enqueue("persona_life", {"content": "新"}, key="new-1")
            return True

        result = asyncio.run(self.box.flush(sender))
        self.assertEqual(result["sent"], 1)
        entries = self._entries()
        self.assertIn("old-1", entries)
        self.assertIn("new-1", entries, "投递期间新入队的条目被起始快照覆盖了")
        self.assertEqual(entries["old-1"]["state"], "sent")
        self.assertEqual(entries["new-1"]["state"], "pending")

    def test_失败累加attempts并转retry(self):
        self.box.enqueue("persona_life", {"content": "x"}, key="k1")

        async def sender(kind, payload):
            return False

        result = asyncio.run(self.box.flush(sender))
        entry = self._entries()["k1"]
        self.assertEqual(result["failed"], 1)
        self.assertEqual(entry["state"], "retry")
        self.assertEqual(entry["attempts"], 1)

    def test_连续失败到上限进dead_letter(self):
        self.box.enqueue("persona_life", {"content": "x"}, key="k1")

        async def sender(kind, payload):
            return False

        for _ in range(5):
            asyncio.run(self.box.flush(sender))
        self.assertEqual(self._entries()["k1"]["state"], "dead_letter")

    def test_重复空key不会互相覆盖(self):
        # mc_bridge 在缺 rpid/bvid/msg_key 时会产出 key=""，两条空 key 必须各自独立跟踪
        self.box.enqueue("persona_life", {"content": "第一条"}, key="")
        self.box.enqueue("persona_life", {"content": "第二条"}, key="")
        seen = []

        async def sender(kind, payload):
            seen.append(payload["content"])
            return payload["content"] == "第二条"

        result = asyncio.run(self.box.flush(sender))
        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["failed"], 1)
        states = sorted(item["state"] for item in self.box._load()["entries"])
        self.assertEqual(states, ["retry", "sent"], "失败的那条被另一条空 key 的 sent 覆盖了")

    def test_旧sent记录不被后续失败改写(self):
        import json

        path = self.box.path
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"entries": [
                {"key": "k", "kind": "persona_life", "payload": {"content": "旧的"},
                 "state": "sent", "attempts": 1, "created": "2026-01-01 00:00:00",
                 "updated": "2026-01-01 00:00:00"},
                {"key": "k", "kind": "persona_life", "payload": {"content": "新的"},
                 "state": "pending", "attempts": 0, "created": "2026-01-01 00:01:00",
                 "updated": "2026-01-01 00:01:00"},
            ]}, handle, ensure_ascii=False)

        async def sender(kind, payload):
            return False

        asyncio.run(self.box.flush(sender))
        entries = self.box._load()["entries"]
        old = next(e for e in entries if e["payload"]["content"] == "旧的")
        new = next(e for e in entries if e["payload"]["content"] == "新的")
        self.assertEqual(old["state"], "sent", "旧的已发送记录被后续失败改写了")
        self.assertEqual(new["state"], "retry")

    def test_异常也计入失败且留下错误(self):
        self.box.enqueue("persona_life", {"content": "x"}, key="k1")

        async def sender(kind, payload):
            raise RuntimeError("对端超时")

        asyncio.run(self.box.flush(sender))
        entry = self._entries()["k1"]
        self.assertEqual(entry["state"], "retry")
        self.assertIn("对端超时", entry.get("last_error", ""))


class _Runtime:
    def __init__(self):
        self.calls = []

    async def transition(self, key, state, reason):
        self.calls.append((key, state, reason))


class PrivateFinishReplyTests(unittest.TestCase):
    def _stub(self, applied):
        class _Stub(PrivateMessageMixin):
            def __init__(self):
                self.event_runtime = _Runtime()
                self.applied = applied

            async def _apply_private_reply_result(self, message, result, thread_id=None):
                return self.applied

        return _Stub()

    def _run(self, stub):
        claim = types.SimpleNamespace(event_key="bilibili:private:m1")
        message = {"sender_uid": "1", "username": "u", "msg_key": "m1", "content": "hi"}
        return asyncio.run(
            stub._finish_private_reply(claim, message, {"reply": "在的"}, thread_id="t1")
        )

    def test_没落地时把事件标成FAILED(self):
        stub = self._stub(False)
        self.assertFalse(self._run(stub))
        self.assertEqual(
            stub.event_runtime.calls,
            [("bilibili:private:m1", EventState.FAILED, "private_reply_not_applied")],
        )

    def test_落地成功时不标FAILED(self):
        stub = self._stub(True)
        self.assertTrue(self._run(stub))
        self.assertEqual(stub.event_runtime.calls, [])


if __name__ == "__main__":
    unittest.main()
