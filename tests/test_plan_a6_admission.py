"""A6 外发准入 fail-closed：强制准入失败时处理器一次都不能被调用。

真实 EventRuntime + LayeredRuntime + FaultyDatabase 注入四种故障：
before_action 抛错、动作表写抛错、on_action_started 影响 0 行、预算事务回滚；
以及观测器抛错保持 fail-open、结束状态落库失败降级为 unknown。
"""

import asyncio
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from fakes.storage import FaultyDatabase  # noqa: E402

from core.layered_runtime import LayeredRuntime  # noqa: E402
from core.runtime import (  # noqa: E402
    ActionAdmissionError,
    ActionRequest,
    ActionState,
    EventRuntime,
    EventState,
    InboundEvent,
)

KEY = "proactive_comment:a6"


def _config():
    return {
        "DEDE_USER_ID": "10001",
        "BILI_JCT": "csrf",
        "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0,
        "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0,
        "PROACTIVE_COMMENT_DAILY_LIMIT": 1,
    }


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-a6-")
        self.layered = LayeredRuntime(_config(), Path(self._tmp.name) / "bot.sqlite3")
        await self.layered.open()
        self.faulty = FaultyDatabase(self.layered.db)
        self.layered.db = self.faulty
        self.runtime = EventRuntime(observer=self.layered)
        self.calls = 0

    async def asyncTearDown(self):
        await self.runtime.close()
        await self.layered.db.close()
        self._tmp.cleanup()

    async def send(self):
        self.calls += 1
        return True

    def request(self, key=KEY):
        return ActionRequest(key=key, kind="proactive_comment", target_id="BV1")

    async def counter(self):
        return float(
            await self.layered.db.fetch_value(
                "SELECT count FROM counters WHERE bucket=? AND window_key LIKE ?",
                ("behavior:proactive_comment:day", "%"),
                0,
            )
            or 0
        )

    async def action_row(self, key=KEY):
        return await self.layered.db.fetch_one(
            "SELECT state,budget,attempts FROM actions WHERE key=?", (key,)
        )

    # ── 四种强制准入故障：发送函数零调用 ──
    async def test_before_action抛错阻止入队与发送_恢复后可重试(self):
        original = self.layered.before_action
        self.layered.before_action = AsyncMock(side_effect=RuntimeError("policy backend down"))
        with self.assertRaises(RuntimeError):
            await self.runtime.execute(self.request(), self.send)
        self.assertEqual(self.calls, 0, "before_action 抛错时处理器不得被调用")
        self.assertEqual(await self.counter(), 0.0)
        self.assertIsNone(await self.action_row())

        self.layered.before_action = original
        outcome = await self.runtime.execute(self.request(), self.send)
        self.assertTrue(outcome.success)
        self.assertEqual(self.calls, 1, "恢复后只重试那一次")
        self.assertEqual(await self.counter(), 1.0)
        self.assertEqual((await self.action_row())["state"], "succeeded")

    async def test_before_action读库抛错同样阻断(self):
        self.faulty.add_rule("SELECT state FROM actions WHERE key=?", action="raise")
        with self.assertRaises(sqlite3.OperationalError):
            await self.runtime.execute(self.request("proactive_comment:a6-select"), self.send)
        self.assertEqual(self.calls, 0)
        self.faulty.clear_rules()
        outcome = await self.runtime.execute(self.request("proactive_comment:a6-select"), self.send)
        self.assertTrue(outcome.success)
        self.assertEqual(self.calls, 1)

    async def test_动作表写抛错阻断发送且预算事务整体回滚(self):
        self.faulty.add_rule("INSERT INTO actions", action="raise")
        with self.assertRaises(sqlite3.OperationalError):
            await self.runtime.execute(self.request(), self.send)
        self.assertEqual(self.calls, 0, "动作没持久化成功时不得发送")
        self.assertEqual(await self.counter(), 0.0, "预算预占必须随动作表失败一起回滚")
        self.assertIsNone(await self.action_row())

        self.faulty.clear_rules()
        outcome = await self.runtime.execute(self.request(), self.send)
        self.assertTrue(outcome.success)
        self.assertEqual(self.calls, 1)
        self.assertEqual(await self.counter(), 1.0)
        row = await self.action_row()
        self.assertEqual(row["state"], "succeeded")
        self.assertNotEqual(row["budget"], "[]")

    async def test_开始状态影响0行时中止外发并退回可重试(self):
        self.faulty.add_rule("UPDATE actions SET state='running'", action="zero_rows", times=1)
        first = await self.runtime.execute(self.request(), self.send)
        self.assertFalse(first.success)
        self.assertEqual(first.state, "failed")
        self.assertIn("admission_failed", first.reason)
        self.assertIn("on_action_started", first.reason)
        self.assertEqual(self.calls, 0, "开始状态没落库（影响 0 行）时处理器不得被调用")
        row = await self.action_row()
        self.assertEqual(row["state"], "failed", "退回可重试状态，而不是 succeeded/unknown")
        self.assertEqual(row["budget"], "[]", "未派发应退回占额")
        self.assertEqual(int(row["attempts"] or 0), 0)
        self.assertEqual(await self.counter(), 0.0)

        second = await self.runtime.execute(self.request(), self.send)
        self.assertTrue(second.success, "故障消失后同一动作可安全重试")
        self.assertEqual(self.calls, 1, "全程只发送一次")
        row = await self.action_row()
        self.assertEqual(row["state"], "succeeded")
        self.assertEqual(int(row["attempts"] or 0), 1)
        self.assertEqual(await self.counter(), 1.0)

    async def test_开始状态观察器直接抛错也阻断(self):
        original = self.layered.on_action_started
        self.layered.on_action_started = AsyncMock(side_effect=ActionAdmissionError("start unavailable"))
        first = await self.runtime.execute(self.request("proactive_comment:a6-start-boom"), self.send)
        self.assertFalse(first.success)
        self.assertIn("admission_failed", first.reason)
        self.assertEqual(self.calls, 0)
        self.layered.on_action_started = original
        second = await self.runtime.execute(self.request("proactive_comment:a6-start-boom"), self.send)
        self.assertTrue(second.success)
        self.assertEqual(self.calls, 1)

    async def test_预算事务回滚时阻断发送且无残留(self):
        self.faulty.add_rule("INSERT INTO counters", action="raise")
        with self.assertRaises(sqlite3.OperationalError):
            await self.runtime.execute(self.request(), self.send)
        self.assertEqual(self.calls, 0, "预算没预占成功不得发送")
        self.assertEqual(await self.counter(), 0.0)
        self.assertIsNone(await self.action_row(), "动作行也必须随事务回滚")

        self.faulty.clear_rules()
        outcome = await self.runtime.execute(self.request(), self.send)
        self.assertTrue(outcome.success)
        self.assertEqual(self.calls, 1)
        self.assertEqual(await self.counter(), 1.0)

    async def test_预算预占影响0行按准入失败处理(self):
        self.faulty.add_rule("INSERT INTO counters", action="zero_rows", times=1)
        with self.assertRaises(Exception) as caught:
            await self.runtime.execute(self.request("proactive_comment:a6-zero-counter"), self.send)
        self.assertIn("budget_reserve_failed", str(caught.exception))
        self.assertEqual(self.calls, 0)
        self.assertIsNone(await self.action_row("proactive_comment:a6-zero-counter"))
        self.assertEqual(await self.counter(), 0.0)
        ok = await self.runtime.execute(self.request("proactive_comment:a6-zero-counter"), self.send)
        self.assertTrue(ok.success)
        self.assertEqual(self.calls, 1)

    # ── 观测/遥测 fail-open ──
    async def test_观测器抛错不影响已准入动作正常发送(self):
        broken = _TelemetryBrokenObserver(self.layered)
        runtime = EventRuntime(observer=broken)
        try:
            claim = await runtime.claim(
                InboundEvent(source="comment", event_id="a6-evt-1", actor_id="42", content="hi")
            )
            self.assertTrue(claim.accepted)
            self.assertTrue(await runtime.transition(claim.event_key, EventState.PROCESSING, "x"))
            outcome = await runtime.execute(
                ActionRequest(
                    key="proactive_comment:a6-telemetry",
                    kind="proactive_comment",
                    event_key=claim.event_key,
                    target_id="BV1",
                ),
                self.send,
            )
        finally:
            await runtime.close()
        self.assertTrue(outcome.success, "遥测抛错不得把已准入的动作变成失败")
        self.assertEqual(self.calls, 1)
        self.assertEqual(await self.counter(), 1.0)
        row = await self.action_row("proactive_comment:a6-telemetry")
        self.assertEqual(row["state"], "succeeded")
        kinds = {(item["kind"], item["key"]) for item in runtime._recent_failures}
        self.assertIn(("runtime_observer", "on_event_transition"), kinds)

    async def test_结束状态落库失败时成功动作降级为unknown不退额不重试(self):
        self.faulty.add_rule("UPDATE actions SET state=?,budget=?", action="zero_rows")
        first = await self.runtime.execute(self.request("proactive_comment:a6-finish"), self.send)
        self.assertFalse(first.success)
        self.assertEqual(first.state, "unknown", "处理器已成功但结束状态没落库 → 不能当失败重发")
        self.assertEqual(self.calls, 1)
        self.assertEqual(await self.counter(), 1.0, "unknown 不退额")
        again = await self.runtime.execute(self.request("proactive_comment:a6-finish"), self.send)
        self.assertFalse(again.success)
        self.assertTrue(again.duplicate)
        # SQLite 行仍是 running（待重启对账），运行时内存已是 unknown；两处都不允许重试。
        self.assertIn(again.state, {"unknown", "running"})
        self.assertEqual(self.calls, 1, "不得自动重试")
        self.assertEqual(await self.counter(), 1.0)

    async def test_未启用持久化时明确降级为进程内幂等(self):
        runtime = EventRuntime()  # 没有 observer：不提供跨重启持久化准入
        try:
            first = await runtime.execute(self.request("proactive_comment:a6-memory"), self.send)
            second = await runtime.execute(self.request("proactive_comment:a6-memory"), self.send)
        finally:
            await runtime.close()
        self.assertTrue(first.success)
        self.assertTrue(second.success)
        self.assertTrue(second.duplicate)
        self.assertEqual(self.calls, 1)
        self.assertEqual(await self.counter(), 0.0, "没有持久化 observer 就不会写预算表")


class _TelemetryBrokenObserver:
    """把强制准入委托给真实的 LayeredRuntime，只让遥测钩子抛错。"""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def on_event_transition(self, *args, **kwargs):
        raise RuntimeError("audit sink down")


if __name__ == "__main__":
    unittest.main()
