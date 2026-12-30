"""P1 B9：视频私信后台任务必须按（账号, msg_key）结清待办。"""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import core.private_messages as pm  # noqa: E402
from core.runtime import EventRuntime  # noqa: E402


class Bot(pm.PrivateMessageMixin):
    def __init__(self, data_dir, account="999"):
        self.config = {
            "DEDE_USER_ID": account,
            "OWNER_MID": "",
            "ENABLE_PRIVATE_MESSAGES": True,
            "PRIVATE_MESSAGE_MAX_PER_POLL": 3,
            "PRIVATE_MESSAGE_MAX_MESSAGE_AGE": 3600,
            "PRIVATE_MESSAGE_POLL_INTERVAL": 60,
            "PRIVATE_MESSAGE_IDLE_POLL_INTERVAL": 180,
            "PRIVATE_MESSAGE_ACTIVE_WINDOW": 600,
            "PRIVATE_MESSAGE_AUTO_WATCH_VIDEO": True,
            "PRIVATE_MESSAGE_AUTO_REPLY": True,
            "PRIVATE_MESSAGE_REPLY_SCOPE": "all",
            "PRIVATE_MESSAGE_AUTO_BLOCK": False,
            "ENABLE_AFFECTION": True,
        }
        self.event_runtime = EventRuntime()
        self._affection = {}
        self._private_message_next_poll_at = 0.0
        self._private_message_backoff_seconds = 0
        self._private_message_success_streak = 0
        self._private_message_last_activity_at = 0.0
        self._data_dir = data_dir

    @staticmethod
    def _load_json(path, default=None):
        try:
            with open(path, "r", encoding="utf-8") as fp:
                return json.load(fp)
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    @staticmethod
    def _save_json(path, data):
        tmp = f"{path}.{time.time_ns()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False)
        os.replace(tmp, path)

    def _is_owner(self, _mid):
        return False

    def _get_level(self, _score, _mid):
        return "normal"

    def _log_security_event(self, *_args, **_kwargs):
        pass

    def _daily_reply_limit_reached(self, _channel="comment"):
        return False

def _video_message(msg_key="msg-video-1", seqno=12, talker=123, timestamp=None):
    return {
        "msg_key": msg_key,
        "msg_seqno": seqno,
        "talker_id": talker,
        "session_type": 1,
        "sender_uid": str(talker),
        "username": f"user-{talker}",
        "content": "[B站视频分享] 测试视频\nhttps://www.bilibili.com/video/BV1xx411c7mD",
        "content_type": "video_share",
        "timestamp": int(timestamp if timestamp is not None else time.time()),
        "retry_count": 0,
        "next_retry_at": 0,
        "queued_at": int(time.time()),
    }


def _text_message(msg_key="msg-text-1", seqno=20, talker=456, timestamp=None):
    return {
        "msg_key": msg_key,
        "msg_seqno": seqno,
        "talker_id": talker,
        "session_type": 1,
        "sender_uid": str(talker),
        "username": f"user-{talker}",
        "content": "在吗",
        "content_type": "text",
        "timestamp": int(timestamp if timestamp is not None else time.time()),
        "retry_count": 0,
        "next_retry_at": 0,
        "queued_at": int(time.time()),
    }


class PrivatePendingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = self.tmp.name
        self.state_file = os.path.join(self.data_dir, "private_state.json")
        self._patches = [
            patch.object(pm, "PRIVATE_MESSAGE_STATE_FILE", self.state_file),
            patch.object(pm, "DATA_DIR", self.data_dir),
            patch.object(pm, "AFFECTION_FILE", os.path.join(self.data_dir, "affection.json")),
            patch.object(pm, "REPLY_LOG_FILE", os.path.join(self.data_dir, "reply_log.json")),
            patch.object(pm, "LEVEL_NAMES", {"normal": "普通"}),
            patch.object(pm.random, "uniform", return_value=0),
        ]
        for item in self._patches:
            item.start()
        self.bot = Bot(self.data_dir)

    def tearDown(self):
        for item in reversed(self._patches):
            item.stop()
        self.tmp.cleanup()

    # ── 工具 ──
    def _seed(self, bot, pending, *, account="999", sessions=None, processed=None):
        state = bot._default_private_message_state(account)
        state["initialized"] = True
        state["pending_messages"] = [dict(item) for item in pending]
        state["processed_keys"] = list(processed or [])
        if sessions is not None:
            state["sessions"] = dict(sessions)
        bot._save_json(self.state_file, state)
        return state

    def _state(self, bot):
        return bot._load_json(self.state_file, {})

    async def _drain(self, bot, seconds=0.05):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(0.005)
            tasks = getattr(bot, "_private_share_tasks", set())
            if not tasks:
                await asyncio.sleep(0.01)
                return

    # ── 1. 成功：后台任务跑完即结清；下轮不重复分派，能拉新会话 ──
    async def test_后台任务成功后结清待办_下轮拉新私信且不重复分派(self):
        bot = self.bot
        video = _video_message()
        self._seed(bot, [video], sessions={"1:123": 10})
        gate = asyncio.Event()
        handled = []

        async def handler(message, _trusted):
            handled.append(message["msg_key"])
            if message["content_type"] == "video_share":
                await gate.wait()
            return True

        bot._handle_private_message = handler
        # 第二轮：另一个会话有新文字消息
        new_msg = _text_message(msg_key="msg-text-new", talker=456, seqno=5)
        message_payload = {
            "max_seqno": 5,
            "messages": [{
                "msg_key": "msg-text-new",
                "msg_seqno": 5,
                "sender_uid": 456,
                "msg_type": 1,
                "timestamp": int(time.time()),
                "content": json.dumps({"content": "在吗"}, ensure_ascii=False),
            }],
        }

        async def sessions():
            return [
                {"talker_id": 123, "session_type": 1, "max_seqno": 12},
                {"talker_id": 456, "session_type": 1, "max_seqno": 5,
                 "account_info": {"name": "user-456"}},
            ]

        async def fetch(talker_id, _session_type, _begin):
            if int(talker_id) == 456:
                return message_payload
            return {"max_seqno": 12, "messages": []}

        bot._get_private_sessions = sessions
        bot._fetch_private_session_messages = fetch

        await bot._poll_private_messages()
        await asyncio.sleep(0.01)
        self.assertEqual(handled, ["msg-video-1"], "第一轮分派视频后台任务")
        self.assertEqual(len(self._state(bot)["pending_messages"]), 1, "完成前仍待办")

        # 视频仍在分析中，第二轮轮询：跳过处理中项、继续拉取其他会话的新文字
        bot._private_message_next_poll_at = 0
        await bot._poll_private_messages()
        self.assertEqual(handled, ["msg-video-1", "msg-text-new"])
        state = self._state(bot)
        self.assertEqual(
            [item["msg_key"] for item in state["pending_messages"]],
            ["msg-video-1"],
            "处理中的视频不能再被分派，新文字应即时结清",
        )
        self.assertIn("msg-text-new", state["processed_keys"])

        gate.set()
        await self._drain(bot)
        state = self._state(bot)
        self.assertEqual(state["pending_messages"], [], "成功后台任务必须出队")
        self.assertIn("msg-video-1", state["processed_keys"])
        self.assertEqual(getattr(bot, "_private_share_tasks", set()), set())

        # 再轮询：旧视频不再分派，也不阻塞后续收件
        bot._private_message_next_poll_at = 0
        await asyncio.sleep(0)
        await bot._poll_private_messages()
        self.assertEqual(handled.count("msg-video-1"), 1)
        self.assertEqual(self._state(bot)["pending_messages"], [])

    # ── 2. 竞态：任务恰在远端拉取期间完成，保存新列表不得写回旧待办 ──
    async def test_轮询等待远端返回时任务完成_保存不得回写旧待办(self):
        bot = self.bot
        video = _video_message(msg_key="msg-race")
        self._seed(bot, [video], sessions={"1:123": 10})
        gate = asyncio.Event()
        started = asyncio.Event()

        async def handler(message, _trusted):
            if message["msg_key"] == "msg-race":
                started.set()
                await gate.wait()
            return True

        bot._handle_private_message = handler
        await bot._poll_private_messages()
        await asyncio.wait_for(started.wait(), timeout=1)

        waiting = asyncio.Event()
        release = asyncio.Event()

        async def slow_sessions():
            waiting.set()
            await release.wait()
            return [{
                "talker_id": 456, "session_type": 1, "max_seqno": 9,
                "account_info": {"name": "user-456"},
            }]

        async def fetch(talker_id, _session_type, _begin):
            return {
                "max_seqno": 9,
                "messages": [{
                    "msg_key": "msg-text-race",
                    "msg_seqno": 9,
                    "sender_uid": 456,
                    "msg_type": 1,
                    "timestamp": int(time.time()),
                    "content": json.dumps({"content": "新消息"}, ensure_ascii=False),
                }],
            }

        bot._get_private_sessions = slow_sessions
        bot._fetch_private_session_messages = fetch
        bot._private_message_next_poll_at = 0
        poll_task = asyncio.create_task(bot._poll_private_messages())
        await asyncio.wait_for(waiting.wait(), timeout=1)

        # 远端请求还没回来，旧视频任务先完成并结清
        gate.set()
        await self._drain(bot)
        self.assertEqual(
            [item["msg_key"] for item in self._state(bot)["pending_messages"]], [],
            "任务完成后磁盘待办已清空",
        )
        release.set()
        await asyncio.wait_for(poll_task, timeout=1)
        state = self._state(bot)
        self.assertEqual(
            [item["msg_key"] for item in state["pending_messages"]], [],
            "慢轮询保存时不能把已完成的旧待办写回来",
        )
        self.assertIn("msg-race", state["processed_keys"])
        self.assertIn("msg-text-race", state["processed_keys"])

    # ── 3. 明确失败：与普通私信共用退避，三次后隔离，不堵其他会话 ──
    async def test_失败按退避重试_到上限入隔离_其他会话继续处理(self):
        bot = self.bot
        video = _video_message(msg_key="msg-fail", seqno=10, timestamp=time.time() - 5)
        text = _text_message(msg_key="msg-other", seqno=11, talker=456, timestamp=time.time() - 4)
        self._seed(bot, [video, text], sessions={"1:123": 10, "1:456": 10})
        calls = []

        async def handler(message, _trusted):
            calls.append(message["msg_key"])
            if message["msg_key"] == "msg-fail":
                if len([k for k in calls if k == "msg-fail"]) == 1:
                    return False  # 明确失败的一种：处理未完成
                raise RuntimeError("boom")
            return True

        bot._handle_private_message = handler

        async def empty_sessions():
            return []

        bot._get_private_sessions = empty_sessions

        await bot._poll_private_messages()
        await self._drain(bot)
        self.assertEqual(sorted(calls), ["msg-fail", "msg-other"], "同轮其他会话照常处理")
        state = self._state(bot)
        self.assertIn("msg-other", state["processed_keys"])
        pending = state["pending_messages"]
        self.assertEqual([item["msg_key"] for item in pending], ["msg-fail"])
        self.assertEqual(pending[0]["retry_count"], 1)
        self.assertGreaterEqual(pending[0]["next_retry_at"], int(time.time()) + 20)
        self.assertNotIn("msg-fail", state["processed_keys"])
        self.assertLessEqual(bot._private_message_next_poll_at, time.monotonic() + 31)

        # 未到退避时间：不重新分派
        bot._private_message_next_poll_at = 0
        await bot._poll_private_messages()
        self.assertEqual(len(calls), 2)

        # 第二次失败
        state = self._state(bot)
        state["pending_messages"][0]["next_retry_at"] = 0
        bot._save_json(self.state_file, state)
        bot._private_message_next_poll_at = 0
        await bot._poll_private_messages()
        await self._drain(bot)
        pending = self._state(bot)["pending_messages"]
        self.assertEqual(pending[0]["retry_count"], 2)
        self.assertIn("boom", pending[0]["last_error"])
        self.assertGreaterEqual(pending[0]["next_retry_at"], int(time.time()) + 50)

        # 第三次失败：进入失败隔离记录，不再占住收件箱
        state = self._state(bot)
        state["pending_messages"][0]["next_retry_at"] = 0
        bot._save_json(self.state_file, state)
        bot._private_message_next_poll_at = 0
        await bot._poll_private_messages()
        await self._drain(bot)
        state = self._state(bot)
        self.assertEqual(state["pending_messages"], [])
        self.assertIn("msg-fail", state["processed_keys"])
        self.assertEqual(len(state["failed_messages"]), 1)
        self.assertEqual(state["failed_messages"][0]["msg_key"], "msg-fail")
        self.assertIn("boom", state["failed_messages"][0]["last_error"])
        self.assertEqual(calls.count("msg-fail"), 3)

        bot._private_message_next_poll_at = 0
        await bot._poll_private_messages()
        self.assertEqual(calls.count("msg-fail"), 3)

    # ── 4. 真实事件运行时：异常后重试仍能重新领取（事件先标 FAILED） ──
    async def test_真实事件运行时下处理异常仍可重试到隔离(self):
        bot = self.bot
        video = _video_message(msg_key="msg-runtime-fail")
        video["content"] = "分享一条视频"
        self._seed(bot, [video], sessions={"1:123": 10})
        generate_calls = []

        async def failing_generate(*args, **kwargs):
            generate_calls.append(kwargs.get("channel"))
            raise RuntimeError("model down")

        bot._generate_reply = failing_generate

        async def empty_sessions():
            return []

        bot._get_private_sessions = empty_sessions

        for attempt in range(1, 4):
            bot._private_message_next_poll_at = 0
            await bot._poll_private_messages()
            await self._drain(bot)
            self.assertEqual(len(generate_calls), attempt,
                             f"第 {attempt} 次应真正重新进入处理器")
            state = self._state(bot)
            if attempt < 3:
                self.assertEqual(state["pending_messages"][0]["retry_count"], attempt)
                state["pending_messages"][0]["next_retry_at"] = 0
                bot._save_json(self.state_file, state)
        state = self._state(bot)
        self.assertEqual(state["pending_messages"], [])
        self.assertEqual(state["failed_messages"][0]["msg_key"], "msg-runtime-fail")

    # ── 5. 未知结果：处理器按已处理收口，只一次，不重发 ──
    async def test_发送结果未知按已处理收口_不重发(self):
        bot = self.bot
        video = _video_message(msg_key="msg-unknown")
        video["content"] = "分享一条视频"
        self._seed(bot, [video], sessions={"1:123": 10})
        from core.write_result import WriteResult

        sent = []

        class UnknownBot(Bot):
            async def _send_bili_private_message(self, receiver_mid, text):
                sent.append((receiver_mid, text))
                return WriteResult.unknown_state("timeout", "回执丢失")

            def _peek_milestone(self, *_args):
                return None

            def _update_user_profile(self, *_args, **_kwargs):
                pass

            async def _save_memory_record(self, *_args, **_kwargs):
                pass

            async def _compress_thread_memory(self, *_args, **_kwargs):
                pass

            async def _compress_user_memory(self, *_args, **_kwargs):
                pass

            def _commit_milestone(self, *_args, **_kwargs):
                pass

        bot = UnknownBot(self.data_dir)
        self._seed(bot, [video], sessions={"1:123": 10})

        async def generate(*args, **kwargs):
            return {
                "decision": "reply", "_protocol_validated": True,
                "reply": "收到啦", "score_delta": 1,
            }

        bot._generate_reply = generate

        async def empty_sessions():
            return []

        bot._get_private_sessions = empty_sessions

        for _ in range(3):
            bot._private_message_next_poll_at = 0
            await bot._poll_private_messages()
            await self._drain(bot)
            await asyncio.sleep(0.01)
        state = self._state(bot)
        self.assertEqual(len(sent), 1, "未知结果只发送一次，不自动重发")
        self.assertEqual(state["pending_messages"], [])
        self.assertIn("msg-unknown", state["processed_keys"])
        self.assertEqual(state["failed_messages"], [])

    # ── 6. 取消：待办保留为可恢复的重试，不误确认 ──
    async def test_取消后待办转为可恢复重试_不误确认(self):
        bot = self.bot
        video = _video_message(msg_key="msg-cancel")
        self._seed(bot, [video], sessions={"1:123": 10})
        started = asyncio.Event()
        mode = {"hang": True}

        async def handler(message, _trusted):
            if mode["hang"]:
                started.set()
                await asyncio.Event().wait()
            return True

        bot._handle_private_message = handler
        await bot._poll_private_messages()
        await asyncio.wait_for(started.wait(), timeout=1)
        tasks = list(getattr(bot, "_private_share_tasks", set()))
        self.assertEqual(len(tasks), 1)
        tasks[0].cancel()
        await self._drain(bot)
        state = self._state(bot)
        self.assertNotIn("msg-cancel", state["processed_keys"], "取消不能当成功确认")
        self.assertEqual([item["msg_key"] for item in state["pending_messages"]], ["msg-cancel"])
        self.assertEqual(state["pending_messages"][0]["retry_count"], 1)

        # 退避到期后可恢复处理
        state["pending_messages"][0]["next_retry_at"] = 0
        bot._save_json(self.state_file, state)
        bot._private_message_next_poll_at = 0
        mode["hang"] = False
        await bot._poll_private_messages()
        await self._drain(bot)
        state = self._state(bot)
        self.assertEqual(state["pending_messages"], [])
        self.assertIn("msg-cancel", state["processed_keys"])

    # ── 7. 重启：未完成任务落盘恢复，新实例可重放并结清 ──
    async def test_重启后未完成任务在新实例重放并结清(self):
        bot = self.bot
        video = _video_message(msg_key="msg-restart")
        self._seed(bot, [video], sessions={"1:123": 10})
        handled = []

        class RestartedBot(Bot):
            pass

        new_bot = RestartedBot(self.data_dir)
        self.assertFalse(getattr(new_bot, "_private_share_inflight", {}))

        async def handler(message, _trusted):
            handled.append(message["msg_key"])
            return True

        new_bot._handle_private_message = handler

        async def empty_sessions():
            return []

        new_bot._get_private_sessions = empty_sessions
        await new_bot._poll_private_messages()
        await self._drain(new_bot)
        self.assertEqual(handled, ["msg-restart"], "重启后优先重放同账号待办，不依赖远端")
        state = self._state(new_bot)
        self.assertEqual(state["pending_messages"], [])
        self.assertIn("msg-restart", state["processed_keys"])

    # ── 8. 切号：旧账号的后台任务不能确认/污染新账号待办 ──
    async def test_切号后旧任务完成不确认新账号同msg_key待办(self):
        bot = self.bot
        old_video = _video_message(msg_key="msg-shared")
        self._seed(bot, [old_video], account="999", sessions={"1:123": 10})
        gate = asyncio.Event()
        started = asyncio.Event()

        async def handler(message, _trusted):
            started.set()
            await gate.wait()
            return True

        bot._handle_private_message = handler
        await bot._poll_private_messages()
        await asyncio.wait_for(started.wait(), timeout=1)

        # 切换账号
        bot.config["DEDE_USER_ID"] = "888"

        async def new_account_sessions():
            return []

        bot._get_private_sessions = new_account_sessions
        bot._private_message_next_poll_at = 0
        await bot._poll_private_inbox()
        state = self._state(bot)
        self.assertEqual(state["account_uid"], "888")
        self.assertEqual(state["pending_messages"], [])

        # 新账号收到一条同 msg_key 的视频待办
        new_video = _video_message(msg_key="msg-shared", talker=777, seqno=3)
        new_video["content"] = "新账号的视频"
        self._seed(bot, [new_video], account="888", sessions={"1:777": 2})

        # 旧账号的后台任务此时才完成
        gate.set()
        await self._drain(bot)
        state = self._state(bot)
        self.assertEqual(state["account_uid"], "888")
        self.assertEqual(
            [item["msg_key"] for item in state["pending_messages"]], ["msg-shared"],
            "旧账号任务不能把新账号同 msg_key 的待办结清",
        )
        self.assertEqual(state["pending_messages"][0]["content"], "新账号的视频")
        self.assertEqual(state["processed_keys"], [])

    # ── 9. 直接校验 (账号, msg_key) 结清条件 ──
    def test_按账号校验结清_不匹配时不动新账号状态(self):
        bot = self.bot
        self._seed(bot, [_video_message(msg_key="m1")], account="888", sessions={"1:123": 10})
        before = self._state(bot)
        outcome, value = bot._finish_private_message(
            _video_message(msg_key="m1"), error=None, account_uid="999"
        )
        self.assertEqual((outcome, value), ("stale_account", 0))
        self.assertEqual(self._state(bot), before)
        # 匹配当前账号时才确认
        outcome, _ = bot._finish_private_message(
            _video_message(msg_key="m1"), error=None, account_uid="888"
        )
        self.assertEqual(outcome, "acknowledged")
        state = self._state(bot)
        self.assertEqual(state["pending_messages"], [])
        self.assertEqual(state["processed_keys"], ["m1"])


if __name__ == "__main__":
    unittest.main()
