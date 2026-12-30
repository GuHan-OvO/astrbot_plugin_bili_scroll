"""B7：直播弹幕背压——回复优先、记忆异步提交、有界队列、满时策略与计数。

全部用本地假记忆写入与真实 LiveDanmakuMixin，不联网、不写真实数据目录。
"""

from __future__ import annotations

import asyncio
import time

import pytest

from core.live_danmaku import LiveDanmakuMixin
from core.runtime import EventRuntime


class FakeMemoryAPI:
    """可控延迟/阻塞/失败的记忆写入替身，记录并发与调用顺序。"""

    def __init__(self, *, event_gate=None, reply_gate=None, event_delay=0.0, reply_delay=0.0, fail_event_ids=()):
        self.event_gate = event_gate
        self.reply_gate = reply_gate
        self.event_delay = event_delay
        self.reply_delay = reply_delay
        self.fail_event_ids = set(fail_event_ids)
        self.calls = []
        self.event_calls = []
        self.reply_calls = []
        self.concurrent = 0
        self.max_concurrent = 0

    async def record_live_event(self, **kwargs):
        event_id = str(kwargs.get("event_id") or "")
        return await self._run("event", event_id, kwargs, self.event_gate, self.event_delay)

    async def record(self, text, **kwargs):
        extra = kwargs.get("extra") or {}
        payload = {"text": text, **kwargs}
        return await self._run("reply", str(extra.get("external_event_id") or ""), payload, self.reply_gate, self.reply_delay)

    async def _run(self, kind, event_id, payload, gate, delay):
        self.concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self.concurrent)
        record = {
            "kind": kind,
            "event_id": event_id,
            "payload": payload,
            "start": time.monotonic(),
            "end": None,
        }
        self.calls.append(record)
        (self.event_calls if kind == "event" else self.reply_calls).append(record)
        try:
            if gate is not None:
                await gate.wait()
            await asyncio.sleep(delay if delay > 0 else 0)
            if kind == "event" and event_id in self.fail_event_ids:
                raise RuntimeError("模拟记忆写入失败")
            record["end"] = time.monotonic()
            return "rpid-test"
        finally:
            self.concurrent -= 1


class LiveBot(LiveDanmakuMixin):
    def __init__(
        self,
        memory_api,
        *,
        queue_max=None,
        batch_size=None,
        reply_decision="reply",
        reply_gate=None,
        generate_delay=0.0,
    ):
        if queue_max is not None:
            self.LIVE_MEMORY_QUEUE_MAXSIZE = queue_max
        if batch_size is not None:
            self.LIVE_MEMORY_BATCH_SIZE = batch_size
        self.config = {
            "ENABLE_LIVE_DANMAKU_REPLY": True,
            "LIVE_DANMAKU_ROOM_ID": 777,
            "DEDE_USER_ID": "999",
            "OWNER_MID": "1",
            "ENABLE_AFFECTION": False,
            "LIVE_DANMAKU_MAX_PER_MINUTE": 60,
        }
        self._running = True
        self.event_runtime = EventRuntime()
        self.memory_api = memory_api
        self._affection = {}
        self._fake_files = {}
        self._bilibili_username = "Bili"
        self.reply_decision = reply_decision
        self.reply_gate = reply_gate
        self.generate_delay = generate_delay
        self.generate_calls = []
        self.sent = []
        self._init_live_danmaku_state()
        self._live_initialized = True
        self._live_session_id = "bilibili:live:test"
        self._live_reply_cooldown = lambda: 0.0

    def _is_owner(self, uid):
        return False

    def _get_level(self, score, uid):
        return "stranger"

    def _update_user_profile(self, *args, **kwargs):
        return None

    def _load_json(self, path, default=None):
        return self._fake_files.get(str(path), default)

    def _save_json(self, path, data):
        self._fake_files[str(path)] = data

    async def _generate_reply(self, content, uid, username, *args, **kwargs):
        self.generate_calls.append({"at": time.monotonic(), "content": content, "uid": uid, "username": username})
        if self.generate_delay:
            await asyncio.sleep(self.generate_delay)
        if self.reply_gate is not None:
            await self.reply_gate.wait()
        if self.reply_decision == "reply":
            return {
                "decision": "reply",
                "reply": f"回你：{content[:8]}",
                "_protocol_validated": True,
                "score_delta": 1,
                "mood": "开心",
                "review": "",
                "impression": "",
                "user_facts": [],
            }
        return {"decision": "ignore"}

    async def _send_live_danmaku_text(self, text):
        self.sent.append((time.monotonic(), text))
        return 1


def make_row(index, **overrides):
    row = {
        "id_str": f"m{index}",
        "uid": str(1000 + index),
        "nickname": f"观众{index}",
        "text": f"弹幕内容{index}",
        "timeline": f"2026-08-30 12:00:{index % 60:02d}",
        "rnd": str(index),
    }
    row.update(overrides)
    return row


async def feed_row(bot, index, **overrides):
    row = make_row(index, **overrides)
    key = bot._live_event_key(row)
    await bot._handle_live_danmaku_row(key, row)
    return key, row


async def wait_for(predicate, *, timeout=2.0, what="condition"):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"等待超时: {what}")
        await asyncio.sleep(0.002)


def memory_status(bot):
    return bot._live_danmaku_status()["memory"]


def assert_memory_invariants(snap):
    assert snap["received"] == snap["enqueued"] + snap["coalesced"] + snap["dropped_full"] + snap["rejected_stopping"]
    assert snap["enqueued"] == (
        snap["completed"]
        + snap["failed"]
        + snap["dropped_evicted"]
        + snap["dropped_shutdown"]
        + snap["queued"]
        + snap["in_flight"]
    )
    assert snap["dropped"] == (
        snap["dropped_full"] + snap["dropped_evicted"] + snap["dropped_shutdown"] + snap["rejected_stopping"]
    )
    assert snap["pending"] == snap["queued"] + snap["in_flight"]
    assert snap["in_flight"] <= snap["batch_size"]
    assert snap["queued"] <= snap["maxsize"]
    assert snap["peak_in_flight"] <= snap["batch_size"]
    assert snap["peak_queued"] <= snap["maxsize"]
    if snap["queue_latency_samples"]:
        assert snap["queue_latency_avg_ms"] == pytest.approx(
            snap["queue_latency_total_ms"] / snap["queue_latency_samples"]
        )
        assert snap["queue_latency_max_ms"] >= snap["queue_latency_avg_ms"] >= 0.0


def test_slow_memory_write_does_not_block_intake_or_reply_latency():
    async def scenario():
        gate = asyncio.Event()
        slow_memory = FakeMemoryAPI(event_gate=gate, reply_gate=gate)
        slow_bot = LiveBot(slow_memory, queue_max=64, batch_size=4, reply_decision="reply")

        started = time.monotonic()
        for index in range(20):
            await feed_row(slow_bot, index)
        intake_seconds = time.monotonic() - started
        assert intake_seconds < 0.5, f"慢记忆写入拖住了弹幕接收: {intake_seconds:.3f}s"

        await wait_for(lambda: bool(slow_bot.sent), timeout=0.5, what="慢记忆阻塞时的回复发送")
        slow_reply_latency = slow_bot.sent[0][0] - started
        assert slow_reply_latency < 0.5
        # 回复已经发出，而记忆写入仍全部卡在门闩后面。
        assert not gate.is_set()
        assert slow_memory.event_calls and all(record["end"] is None for record in slow_memory.event_calls)
        assert slow_memory.max_concurrent <= 4, "记忆写入并发必须有界"

        await wait_for(lambda: memory_status(slow_bot)["received"] >= 21, what="回复记忆入队")
        blocked = memory_status(slow_bot)
        assert blocked["in_flight"] == 4
        assert blocked["completed"] == 0
        assert blocked["queued"] == 21 - 4
        assert blocked["queued"] + blocked["in_flight"] == 21
        assert blocked["dropped"] == 0
        assert blocked["peak_in_flight"] == 4
        # 20 条弹幕先同步入队（worker 尚未获得调度），随后回复记忆在队尾入队把峰值推到 21。
        assert blocked["peak_queued"] == 20
        assert blocked["peak_pending"] == 21
        assert blocked["danmaku_accepted"] == 20
        assert blocked["worker_running"] is True
        assert_memory_invariants(blocked)

        # 让排队中的记忆在放行前确有等待，Windows 低分辨率时钟下也能测到非零排队时延。
        await asyncio.sleep(0.03)
        gate.set()
        await wait_for(
            lambda: memory_status(slow_bot)["pending"] == 0 and not slow_bot._live_memory_task,
            what="慢记忆队列排空",
        )
        drained = memory_status(slow_bot)
        assert drained["completed"] == 21
        assert drained["failed"] == 0 and drained["dropped"] == 0
        assert drained["queued"] == 0 and drained["in_flight"] == 0
        assert len(slow_memory.event_calls) == 20
        assert len(slow_memory.reply_calls) == 1
        assert drained["queue_latency_samples"] == 21
        assert drained["queue_latency_max_ms"] > 0.0
        assert_memory_invariants(drained)

        # 对照：同样 20 条弹幕，记忆写入瞬时完成时的基线。慢写不应抬高回复时延。
        fast_memory = FakeMemoryAPI()
        fast_bot = LiveBot(fast_memory, queue_max=64, batch_size=4, reply_decision="reply")
        baseline_start = time.monotonic()
        for index in range(20):
            await feed_row(fast_bot, index + 100)
        baseline_intake = time.monotonic() - baseline_start
        await wait_for(lambda: bool(fast_bot.sent), timeout=0.5, what="基线回复发送")
        baseline_reply_latency = fast_bot.sent[0][0] - baseline_start
        await wait_for(
            lambda: memory_status(fast_bot)["pending"] == 0 and not fast_bot._live_memory_task,
            what="基线记忆队列排空",
        )
        assert intake_seconds <= baseline_intake + 0.25
        assert slow_reply_latency <= baseline_reply_latency + 0.25
        assert memory_status(fast_bot)["dropped"] == 0

    asyncio.run(scenario())


def test_bounded_queue_drops_new_danmaku_memory_when_full_and_counts():
    async def scenario():
        gate = asyncio.Event()
        memory = FakeMemoryAPI(event_gate=gate)
        bot = LiveBot(memory, queue_max=8, batch_size=2, reply_decision="ignore")

        for index in range(20):
            await feed_row(bot, index)
            await asyncio.sleep(0)
        await wait_for(lambda: memory_status(bot)["in_flight"] >= 1, what="首批记忆写入开始")
        await asyncio.sleep(0.02)

        blocked = memory_status(bot)
        # 第 1 条被 worker 取走（当时队列只有 1 条，批次未满），随后 8 条入队，其余 11 条满时丢弃。
        assert blocked["received"] == 20
        assert blocked["enqueued"] == 9
        assert blocked["dropped_full"] == 11
        assert blocked["dropped"] == 11
        assert blocked["last_drop_reason"] == "queue_full"
        assert blocked["queued"] == 8 and blocked["in_flight"] == 1
        assert blocked["peak_queued"] == 8 and blocked["peak_in_flight"] == 1 and blocked["peak_pending"] == 9
        assert blocked["completed"] == 0 and blocked["failed"] == 0
        assert len(memory.event_calls) == 1, "满时只允许有界数量的写入在途"
        assert blocked["queue_latency_samples"] == 1
        assert_memory_invariants(blocked)

        gate.set()
        await wait_for(
            lambda: memory_status(bot)["pending"] == 0 and not bot._live_memory_task,
            what="有界队列排空",
        )
        done = memory_status(bot)
        assert done["completed"] == 9
        assert done["failed"] == 0
        assert done["dropped"] == 11 and done["dropped_full"] == 11
        assert done["dropped_evicted"] == 0 and done["dropped_shutdown"] == 0
        assert done["queued"] == 0 and done["in_flight"] == 0
        assert done["batches"] >= 5
        assert len(memory.event_calls) == 9
        assert len({record["event_id"] for record in memory.event_calls}) == 9
        assert memory.max_concurrent == 2, "批量写入应按 batch_size 受控并发"
        assert done["queue_latency_samples"] == 9
        assert done["queue_latency_max_ms"] > 0.0
        assert done["peak_in_flight"] == 2
        assert_memory_invariants(done)

    asyncio.run(scenario())


def test_reply_memory_wins_priority_and_evicts_low_priority_when_full():
    async def scenario():
        gate = asyncio.Event()
        reply_gate = asyncio.Event()
        memory = FakeMemoryAPI(event_gate=gate, reply_gate=gate)
        bot = LiveBot(memory, queue_max=4, batch_size=1, reply_decision="reply", reply_gate=reply_gate)

        await feed_row(bot, 1)
        await wait_for(lambda: bool(bot.generate_calls), what="回复生成开始")
        await wait_for(lambda: memory_status(bot)["in_flight"] == 1, what="首条记忆写入占住在途")
        # 再塞 5 条：队列容量 4 条入队，第 5 条满时丢弃（旧弹幕记忆让位丢弃策略）。
        for index in range(2, 7):
            await feed_row(bot, index)
        mid = memory_status(bot)
        assert mid["received"] == 6 and mid["enqueued"] == 5
        assert mid["dropped_full"] == 1 and mid["dropped_evicted"] == 0
        assert mid["queued"] == 4 and mid["in_flight"] == 1
        assert mid["coalesced"] == 0
        assert_memory_invariants(mid)

        # 清掉等待中的后续弹幕（本用例只观察首轮回复），放行回复生成：发送成功后回复记忆入队。
        bot._live_pending_events.clear()
        reply_gate.set()
        await wait_for(lambda: bool(bot.sent), what="回复发送成功")
        await wait_for(lambda: memory_status(bot)["dropped_evicted"] == 1, what="回复记忆挤掉最低优先级弹幕")
        after_reply = memory_status(bot)
        assert after_reply["received"] == 7
        assert after_reply["enqueued"] == 6
        assert after_reply["dropped_full"] == 1
        assert after_reply["dropped_evicted"] == 1
        assert after_reply["dropped"] == 2
        assert after_reply["last_drop_reason"] == "evicted_for_reply"
        assert after_reply["queued"] == 4 and after_reply["in_flight"] == 1
        assert_memory_invariants(after_reply)

        gate.set()
        await wait_for(
            lambda: memory_status(bot)["pending"] == 0 and not bot._live_memory_task,
            what="回复优先队列排空",
        )
        done = memory_status(bot)
        assert done["completed"] == 5
        assert done["failed"] == 0
        assert done["dropped_evicted"] == 1 and done["dropped_full"] == 1
        assert [record["kind"] for record in memory.calls] == ["event", "reply", "event", "event", "event"]
        assert len(memory.event_calls) == 4
        reply_call = memory.reply_calls[0]
        assert "Bot回复：" in reply_call["payload"]["text"]
        assert reply_call["payload"]["memory_type"] == "live"
        assert reply_call["payload"]["source"] == "bilibili_live"
        assert reply_call["payload"]["extra"]["live_event_type"] == "reply"
        assert reply_call["payload"]["extra"]["external_event_id"].endswith(":reply")
        assert_memory_invariants(done)

    asyncio.run(scenario())


def test_duplicate_events_are_coalesced_not_rewritten():
    async def scenario():
        gate = asyncio.Event()
        memory = FakeMemoryAPI(event_gate=gate)
        bot = LiveBot(memory, queue_max=8, batch_size=2, reply_decision="ignore")

        key, row = await feed_row(bot, 1)
        await feed_row(bot, 1)  # 同一轮询里重复返回同一行
        await feed_row(bot, 1)
        await asyncio.sleep(0)
        await wait_for(lambda: memory_status(bot)["in_flight"] == 1, what="首条写入开始")

        # 队列层再收到同一事件与另一条直接提交的事件。
        direct_event = {"event_id": "history:777:direct", "uid": "42", "username": "直投", "content": "直接入队"}
        assert bot._submit_live_memory_event(direct_event) is True
        assert bot._submit_live_memory_event(dict(direct_event)) is False
        mid = memory_status(bot)
        assert mid["danmaku_accepted"] == 1, "运行时 claim 已挡下重复行"
        assert mid["received"] == 3
        assert mid["enqueued"] == 2
        assert mid["coalesced"] == 1
        assert mid["queued"] == 1 and mid["in_flight"] == 1
        assert_memory_invariants(mid)

        gate.set()
        await wait_for(
            lambda: memory_status(bot)["pending"] == 0 and not bot._live_memory_task,
            what="去重队列排空",
        )
        done = memory_status(bot)
        assert done["completed"] == 2
        assert done["dropped"] == 0 and done["coalesced"] == 1
        assert len(memory.event_calls) == 2
        ids = [record["event_id"] for record in memory.event_calls]
        assert len(set(ids)) == 2
        assert "history:777:direct" in ids
        assert key and f"history:777:{key}" in ids
        assert_memory_invariants(done)

    asyncio.run(scenario())


def test_stop_cancels_worker_and_accounts_inflight_and_queued_jobs():
    async def scenario():
        gate = asyncio.Event()
        memory = FakeMemoryAPI(event_gate=gate)
        bot = LiveBot(memory, queue_max=8, batch_size=2, reply_decision="ignore")

        await feed_row(bot, 1)
        await feed_row(bot, 2)
        await asyncio.sleep(0)
        await wait_for(lambda: memory_status(bot)["in_flight"] == 2, what="两条在途写入开始")
        for index in range(3, 13):
            await feed_row(bot, index)
        await wait_for(lambda: memory_status(bot)["queued"] == 8, what="队列填满")
        before = memory_status(bot)
        assert before["received"] == 12
        assert before["enqueued"] == 10
        assert before["dropped_full"] == 2
        assert before["in_flight"] == 2 and before["queued"] == 8
        assert_memory_invariants(before)

        started = time.monotonic()
        await asyncio.wait_for(bot._stop_live_danmaku_listener(), timeout=1.0)
        assert time.monotonic() - started < 0.8, "取消慢写入不应挂起停机"

        stopped = memory_status(bot)
        assert stopped["completed"] == 0 and stopped["failed"] == 0
        assert stopped["dropped_shutdown"] == 10
        assert stopped["dropped_full"] == 2
        assert stopped["dropped"] == 12
        assert stopped["queued"] == 0 and stopped["in_flight"] == 0 and stopped["pending"] == 0
        assert stopped["worker_running"] is False
        assert bot._live_memory_task is None
        assert memory.concurrent == 0
        assert all(record["end"] is None for record in memory.event_calls)
        assert_memory_invariants(stopped)

        # 停机后到达的迟到提交只计数、不再拉起 worker。
        late = {"event_id": "history:777:late", "uid": "7", "username": "迟到", "content": "迟到弹幕"}
        assert bot._submit_live_memory_event(late) is False
        assert bot._submit_live_reply_memory(late, "迟到回复") is False
        after = memory_status(bot)
        assert after["received"] == stopped["received"] + 2
        assert after["rejected_stopping"] == 2
        assert after["pending"] == 0 and after["worker_running"] is False
        assert_memory_invariants(after)

    asyncio.run(scenario())


def test_failed_memory_write_is_counted_and_worker_continues():
    async def scenario():
        memory = FakeMemoryAPI(fail_event_ids={"history:777:m2"})
        bot = LiveBot(memory, queue_max=8, batch_size=2, reply_decision="ignore")
        for index in range(1, 5):
            await feed_row(bot, index)
            await asyncio.sleep(0)
        await wait_for(
            lambda: memory_status(bot)["pending"] == 0 and not bot._live_memory_task,
            what="含失败写入的队列排空",
        )
        done = memory_status(bot)
        assert done["received"] == 4 and done["enqueued"] == 4
        assert done["completed"] == 3 and done["failed"] == 1
        assert done["dropped"] == 0
        assert len(memory.event_calls) == 4
        assert sorted(record["event_id"] for record in memory.event_calls) == [
            "history:777:m1",
            "history:777:m2",
            "history:777:m3",
            "history:777:m4",
        ]
        assert sum(1 for record in memory.event_calls if record["end"] is not None) == 3
        assert_memory_invariants(done)

    asyncio.run(scenario())


def test_default_queue_keeps_normal_volume_without_drops():
    async def scenario():
        memory = FakeMemoryAPI()
        bot = LiveBot(memory, reply_decision="ignore")
        for index in range(1, 51):
            await feed_row(bot, index)
        await wait_for(
            lambda: memory_status(bot)["pending"] == 0 and not bot._live_memory_task,
            what="正常量弹幕记忆排空",
        )
        done = memory_status(bot)
        assert done["maxsize"] == 64
        assert done["batch_size"] == 4
        assert done["danmaku_accepted"] == 50
        assert done["received"] == 50 and done["enqueued"] == 50
        assert done["completed"] == 50
        assert done["dropped"] == 0 and done["failed"] == 0 and done["coalesced"] == 0
        assert memory.max_concurrent == 4
        assert done["peak_in_flight"] == 4
        assert done["peak_queued"] <= 64
        assert done["peak_pending"] == 50
        assert done["queue_latency_samples"] == 50
        assert_memory_invariants(done)

    asyncio.run(scenario())


def test_reply_memory_write_does_not_delay_reply_worker_exit_or_next_round():
    async def scenario():
        reply_gate = asyncio.Event()
        memory = FakeMemoryAPI(reply_gate=reply_gate)
        bot = LiveBot(memory, queue_max=8, batch_size=2, reply_decision="reply")

        await feed_row(bot, 1)
        await wait_for(lambda: len(bot.sent) == 1, what="首轮回复发送")
        await wait_for(lambda: len(memory.reply_calls) == 1, what="回复记忆写入开始")
        await wait_for(lambda: bot._live_reply_task is None, what="回复记忆慢写时后台任务退出")
        first = memory_status(bot)
        assert first["completed"] == 1, "弹幕记忆已完成，回复记忆仍在慢写"
        assert first["in_flight"] == 1 and first["pending"] == 1
        assert first["received"] == 2
        assert len(memory.reply_calls) == 1 and memory.reply_calls[0]["end"] is None
        assert_memory_invariants(first)

        # 回复记忆仍卡住时，下一条弹幕照常接收、调度并发出回复。
        await feed_row(bot, 2)
        await wait_for(lambda: len(bot.sent) == 2, timeout=0.5, what="下一轮回复发送")
        await wait_for(lambda: memory_status(bot)["received"] == 4, what="第二条弹幕与回复记忆提交")
        mid = memory_status(bot)
        assert mid["completed"] == 1
        assert mid["queued"] == 2 and mid["in_flight"] == 1
        assert mid["dropped"] == 0
        assert_memory_invariants(mid)

        reply_gate.set()
        await wait_for(
            lambda: memory_status(bot)["pending"] == 0 and not bot._live_memory_task,
            what="回复记忆排空",
        )
        done = memory_status(bot)
        assert done["completed"] == 4
        assert len(memory.event_calls) == 2 and len(memory.reply_calls) == 2
        assert memory.reply_calls[0]["event_id"].endswith(":reply")
        assert_memory_invariants(done)

    asyncio.run(scenario())
