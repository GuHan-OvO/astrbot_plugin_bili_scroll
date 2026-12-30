"""P1 B6：评论通知先按稳定事件键持久化，再由独立消费者按优先级有界消费。"""

import copy
import json
import os
import re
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

import core.reply as reply  # noqa: E402
from core.runtime import EventRuntime  # noqa: E402
from core.write_result import WriteResult  # noqa: E402


class _Crash(BaseException):
    """模拟进程在消费中途直接消失（不是 Exception，不能被业务捕获）。"""


class NotifyBot(reply.ReplyMixin):
    def __init__(self, data_dir, *, first_poll=False, config=None):
        self._data_dir = data_dir
        self.config = {
            "DEDE_USER_ID": "999",
            "OWNER_MID": "1",
            "REPLY_COOLDOWN": 15,
            "REPLY_PROBABILITY_PERCENT": 100,
            "AUTONOMOUS_REPLY_DAILY_LIMIT": 0,
            "ENABLE_SIMILAR_SKIP": False,
            "ENABLE_AFFECTION": True,
            "ENABLE_AUTO_BLOCK": False,
            "ABUSE_ALERT_MODE": "off",
        }
        self.config.update(config or {})
        self._affection = {}
        self.event_runtime = EventRuntime()
        self._first_poll = first_poll
        self._replied_at = set(self._load_json(reply.REPLIED_AT_FILE, []))
        self._reply_cooldown_until = 0.0
        self.reply_payload = {"code": 0, "data": {"items": []}}
        self.at_payload = {"code": 0, "data": {"items": []}}
        self.http_calls = []
        self.http_params = []
        self.generated = []
        self.sent = []
        self.fallback_channels = []
        self.security_events = []
        self.generate_impl = self._default_generate
        self.send_impl = self._default_send
        self.queue_snapshot_in_send = []
        self.context = None

    # ── 文件与 HTTP 替身 ──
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

    async def _http_get(self, url, headers=None, params=None, **kwargs):
        self.http_calls.append(url)
        self.http_params.append(dict(params or {}))
        if url == reply.BILI_NOTIFY_URL:
            return copy.deepcopy(self.reply_payload), None
        if url == reply.BILI_AT_NOTIFY_URL:
            return copy.deepcopy(self.at_payload), None
        raise AssertionError(f"unexpected HTTP url {url}")

    # ── 状态/策略桩 ──
    def _is_owner(self, mid):
        owner = str(self.config.get("OWNER_MID", "") or "").strip()
        return bool(owner) and str(mid) == owner

    def _get_level(self, score, _mid):
        if score >= 80:
            return "special"
        if score >= 60:
            return "close"
        if score >= 40:
            return "friend"
        return "normal"

    def _is_reply_whitelisted(self, _mid):
        return False

    def _is_block_whitelisted(self, _mid):
        return False

    def _strip_at_prefix(self, content):
        return re.sub(r"^@[^ \t\n\r]+\s*", "", str(content or "")).strip()

    def _is_blocked(self, _content):
        return False

    def _interaction_filter_reason(self, _content, _channel="comment"):
        return None

    async def _should_reply_by_interest(self, _content, _username, _channel="comment"):
        return True, "test"

    async def _get_comment_images(self, *_args):
        return []

    def _log_security_event(self, *args):
        self.security_events.append(args)

    # ── 回复/发送替身 ──
    async def _default_generate(self, content, mid, username, thread_id, oid, comment_type, **kwargs):
        return {
            "decision": "reply",
            "_protocol_validated": True,
            "reply": f"回复给{username}",
            "score_delta": 1,
        }

    async def _generate_reply(self, content, mid, username, thread_id, oid, comment_type, **kwargs):
        self.generated.append({"content": content, "mid": str(mid), "username": username})
        result = self.generate_impl(content, mid, username, thread_id, oid, comment_type, **kwargs)
        if hasattr(result, "__await__"):
            result = await result
        return result

    async def _default_send(self, oid, rpid, reply_type, content):
        return WriteResult.success(rpid=int(rpid) + 1000)

    async def _send_reply(self, oid, rpid, reply_type, content):
        self.sent.append({"oid": oid, "rpid": str(rpid), "type": reply_type, "content": content})
        # 发送前必须已经把 processing 状态落盘（先持久化再消费）
        try:
            with open(os.path.join(self._data_dir, reply.NOTIFY_QUEUE_FILENAME), encoding="utf-8") as fp:
                snapshot = json.load(fp)
            self.queue_snapshot_in_send.append(snapshot)
        except FileNotFoundError:
            self.queue_snapshot_in_send.append({})
        result = self.send_impl(oid, rpid, reply_type, content)
        if hasattr(result, "__await__"):
            result = await result
        return result

    async def _send_bili_private_message(self, *_args, **_kwargs):
        self.fallback_channels.append(("private",) + args)
        raise AssertionError("未知发送结果不得换渠道补发")

    async def _oid_to_bvid(self, _oid):
        return ""

    def _peek_milestone(self, *_args):
        return None

    def _commit_milestone(self, *_args, **_kwargs):
        pass

    def _record_relationship_interaction(self, *_args, **_kwargs):
        return {}

    def _update_user_profile(self, *_args, **_kwargs):
        pass

    async def _save_memory_record(self, *_args, **_kwargs):
        pass

    async def _compress_thread_memory(self, *_args, **_kwargs):
        pass

    async def _compress_oid_memory(self, *_args, **_kwargs):
        pass

    async def _compress_user_memory(self, *_args, **_kwargs):
        pass

    # ── 通知夹具 ──
    def set_notifications(self, replies=(), ats=()):
        self.reply_payload = {"code": 0, "data": {"items": [
            {
                "item": {
                    "source_id": str(rpid),
                    "source_content": content,
                    "subject_id": oid,
                    "business_id": 1,
                    "root_id": 0,
                },
                "user": {"mid": str(mid), "nickname": name},
            }
            for rpid, mid, content, oid, name in replies
        ]}}
        self.at_payload = {"code": 0, "data": {"items": [
            {
                "id": str(at_id),
                "item": {
                    "source_id": str(rpid),
                    "source_content": f"@{name} {content}",
                    "subject_id": oid,
                    "business_id": 1,
                    "root_id": 0,
                },
                "user": {"mid": str(mid), "nickname": name},
            }
            for at_id, rpid, mid, content, oid, name in ats
        ]}}


def _r(rpid, mid="42", content=None, name=None, oid=1001):
    return (str(rpid), str(mid), content or f"评论内容{rpid}", int(oid), name or f"user{mid}")


def _a(at_id, rpid, mid="42", content=None, name=None, oid=1001):
    return (str(at_id), str(rpid), str(mid), content or f"评论内容{rpid}", int(oid), name or f"user{mid}")


class NotifyQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = self.tmp.name
        self._patches = [
            patch.object(reply, "DATA_DIR", self.data_dir),
            patch.object(reply, "REPLIED_FILE", os.path.join(self.data_dir, "replied.json")),
            patch.object(reply, "REPLIED_AT_FILE", os.path.join(self.data_dir, "replied_at.json")),
            patch.object(reply, "REPLY_LOG_FILE", os.path.join(self.data_dir, "reply_log.json")),
            patch.object(reply, "AFFECTION_FILE", os.path.join(self.data_dir, "affection.json")),
            patch.object(reply, "REPLIED_CONTENT_KEYS_FILE", os.path.join(self.data_dir, "content_keys.json")),
            patch.object(reply, "VIDEO_MEMORY_FILE", os.path.join(self.data_dir, "video_memory.json")),
        ]
        for item in self._patches:
            item.start()
        self.queue_path = os.path.join(self.data_dir, reply.NOTIFY_QUEUE_FILENAME)

    def tearDown(self):
        for item in reversed(self._patches):
            item.stop()
        self.tmp.cleanup()

    # ── 队列文件工具 ──
    def _queue(self):
        try:
            with open(self.queue_path, encoding="utf-8") as fp:
                return json.load(fp)
        except FileNotFoundError:
            return {}

    def _write_queue(self, data):
        with open(self.queue_path, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False)

    def _clear_cooldown(self, bot):
        bot._reply_cooldown_until = 0.0

    def _force_retry_due(self, bot):
        data = self._queue()
        for record in data.get("pending", []):
            if record.get("state") == "retry_wait":
                record["next_attempt_at"] = 0
        self._write_queue(data)

    def _pending(self, bot):
        return self._queue().get("pending", [])

    def _recent(self, bot):
        return self._queue().get("recent", [])

    # ── 1. 首次接入：跳过历史，并留下已初始化标记 ──
    async def test_首次接入跳过历史并落初始化标记(self):
        bot = NotifyBot(self.data_dir, first_poll=True)
        bot.set_notifications(
            replies=[_r("101", "42"), _r("102", "43")],
            ats=[_a("201", "103", "44")],
        )
        await bot._poll_unified()
        self.assertEqual(bot.generated, [])
        self.assertEqual(bot.sent, [])
        self.assertFalse(bot._first_poll)
        replied = bot._load_json(reply.REPLIED_FILE, [])
        self.assertEqual(sorted(replied), ["101", "102", "103"])
        self.assertIn("201", bot._replied_at)
        queue = self._queue()
        self.assertTrue(queue.get("initialized"))
        self.assertEqual(queue.get("pending", []), [])

        # 首次跳过后，下一次新通知正常处理
        bot.set_notifications(replies=[_r("104", "42")])
        await bot._poll_unified()
        self.assertEqual([g["content"] for g in bot.generated], ["评论内容104"])
        self.assertEqual([s["rpid"] for s in bot.sent], ["104"])

    # ── 2. 正常重启：不跳过历史，恢复上一轮未处理项；不重复处理 ──
    async def test_正常重启恢复未处理项且每个事件只处理一次(self):
        bot1 = NotifyBot(self.data_dir, first_poll=True)
        bot1.set_notifications(replies=[])
        await bot1._poll_unified()  # 首次接入完成（无历史）
        self.assertFalse(bot1._first_poll)

        bot1.set_notifications(replies=[_r("301", "42"), _r("302", "1"), _r("303", "43")])
        await bot1._poll_unified()
        self.assertEqual([g["mid"] for g in bot1.generated], ["1"], "先处理最高优先级的主人评论")
        self.assertEqual(sorted(r["rpid"] for r in self._pending(bot1)), ["301", "303"])

        # 重启：新实例、_first_poll 复位为 True（和 main.py 一样），旧通知已被挤出首页
        bot2 = NotifyBot(self.data_dir, first_poll=True)
        bot2.set_notifications(replies=[_r("304", "44")])
        await bot2._poll_unified()
        self.assertFalse(bot2._first_poll, "正常重启不能走首次跳过分支")
        self.assertEqual([g["content"] for g in bot2.generated], ["评论内容301"],
                         "上一轮持久化的 301 必须先于新通知消费")
        self.assertEqual(sorted(r["rpid"] for r in self._pending(bot2)), ["303", "304"])

        for expected in ("评论内容303", "评论内容304"):
            self._clear_cooldown(bot2)
            await bot2._poll_unified()
            self.assertEqual(bot2.generated[-1]["content"], expected)
        self.assertEqual(self._pending(bot2), [])
        all_generated = [g["content"] for g in bot1.generated + bot2.generated]
        self.assertEqual(sorted(all_generated), ["评论内容301", "评论内容302", "评论内容303", "评论内容304"])
        self.assertEqual(len(bot1.sent) + len(bot2.sent), 4)
        self.assertEqual(sorted(r["rpid"] for r in self._recent(bot2)), ["301", "302", "303", "304"])
        self.assertTrue(all(r["state"] == "succeeded" for r in self._recent(bot2)))

    # ── 3. 第二轮通知全部换新，首轮未处理项仍在 ──
    async def test_第二轮通知全部换新时首轮未处理项仍在(self):
        bot = NotifyBot(self.data_dir, first_poll=False)
        first = [_r(str(400 + i), "42", f"首轮通知{i}") for i in range(1, 11)]
        bot.set_notifications(replies=first)
        await bot._poll_unified()
        self.assertEqual(len(bot.generated), 1)
        self.assertEqual(bot.generated[0]["content"], "首轮通知1")
        pending_after_round1 = {r["rpid"] for r in self._pending(bot)}
        self.assertEqual(pending_after_round1, {str(400 + i) for i in range(2, 11)})

        # 第二轮首页全部换新，首轮未处理项已不在通知接口返回里
        self._clear_cooldown(bot)
        second = [_r(str(500 + i), "42", f"第二轮通知{i}") for i in range(1, 11)]
        bot.set_notifications(replies=second)
        await bot._poll_unified()
        self.assertEqual(bot.generated[-1]["content"], "首轮通知2",
                         "旧积压应继续按先来后到优先消费")
        pending = {r["rpid"] for r in self._pending(bot)}
        expected_old = {str(400 + i) for i in range(3, 11)}
        self.assertTrue(expected_old.issubset(pending), "首轮未处理项一个都不能丢")
        self.assertTrue({str(500 + i) for i in range(1, 11)}.issubset(pending), "第二轮新通知已全部持久化")
        self.assertEqual(len(pending), 18, "首轮还剩 8 条 + 第二轮新入 10 条")

    # ── 4. 回复与 @ 指向同一条评论只处理一次 ──
    async def test_回复与at重复只处理一次(self):
        bot = NotifyBot(self.data_dir, first_poll=False)
        bot.set_notifications(
            replies=[_r("600", "42", "同一条评论")],
            ats=[_a("900", "600", "42", "同一条评论")],
        )
        await bot._poll_unified()
        self.assertEqual(len(bot.generated), 1)
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(self._pending(bot), [])
        recent = self._recent(bot)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["event_key"], "comment:600")
        self.assertEqual(recent[0]["state"], "succeeded")
        self.assertIn("600", bot._load_json(reply.REPLIED_FILE, []))
        self.assertIn("900", bot._replied_at)

        for _ in range(2):
            self._clear_cooldown(bot)
            await bot._poll_unified()
        self.assertEqual(len(bot.sent), 1, "重复轮询不得重复发送")

    # ── 5. 独立消费者按优先级处理（主人 > @ > 普通） ──
    async def test_按优先级处理积压(self):
        bot = NotifyBot(self.data_dir, first_poll=False)
        bot.set_notifications(
            replies=[_r("700", "42", "普通评论"), _r("701", "1", "主人评论")],
            ats=[_a("901", "702", "43", "被@的评论")],
        )
        seen = []
        for _ in range(3):
            await bot._poll_unified()
            seen.append(bot.generated[-1]["mid"])
            self._clear_cooldown(bot)
        self.assertEqual(seen, ["1", "43", "42"])
        self.assertEqual(self._pending(bot), [])

    # ── 6. 冷却期仍拉取并持久化，但不消费 ──
    async def test_冷却期继续持久化新通知但不消费(self):
        bot = NotifyBot(self.data_dir, first_poll=False)
        bot.set_notifications(replies=[_r("800", "42", "第一条")])
        await bot._poll_unified()
        self.assertEqual(len(bot.generated), 1)
        self.assertGreater(bot._reply_cooldown_until, time.time())

        calls_before = len(bot.http_calls)
        bot.set_notifications(replies=[_r("801", "43", "冷却期新1"), _r("802", "44", "冷却期新2")])
        await bot._poll_unified()
        self.assertGreaterEqual(len(bot.http_calls) - calls_before, 2, "冷却期也必须拉取通知")
        self.assertEqual(len(bot.generated), 1, "冷却期不消费")
        self.assertEqual(len(bot.sent), 1)
        pending = {r["rpid"] for r in self._pending(bot)}
        self.assertEqual(pending, {"801", "802"})

        self._clear_cooldown(bot)
        await bot._poll_unified()
        self.assertEqual(len(bot.generated), 2)
        self.assertEqual(bot.generated[-1]["content"], "冷却期新1")
        self.assertEqual({r["rpid"] for r in self._pending(bot)}, {"802"})

    # ── 7. 每日回复上限仍生效 ──
    async def test_每日上限仍生效(self):
        bot = NotifyBot(self.data_dir, first_poll=False, config={"AUTONOMOUS_REPLY_DAILY_LIMIT": 1})
        bot.set_notifications(replies=[_r("851", "42", "甲"), _r("852", "43", "乙"), _r("853", "44", "丙")])
        await bot._poll_unified()
        self.assertEqual(len(bot.generated), 1)
        self.assertEqual(len(bot.sent), 1)
        for _ in range(3):
            self._clear_cooldown(bot)
            await bot._poll_unified()
        self.assertEqual(len(bot.generated), 1, "达到每日上限后不再生成回复")
        self.assertEqual(len(bot.sent), 1, "达到每日上限后不再发送")
        self.assertEqual(self._pending(bot), [])
        recent = {r["rpid"]: r for r in self._recent(bot)}
        self.assertEqual(recent["851"]["state"], "succeeded")
        for rpid in ("852", "853"):
            self.assertEqual(recent[rpid]["state"], "ignored")
            self.assertEqual(recent[rpid]["reason"], "daily_reply_limit")
        self.assertTrue({"852", "853"}.issubset(set(bot._load_json(reply.REPLIED_FILE, []))))

    # ── 8. 回复概率仍生效 ──
    async def test_回复概率仍生效(self):
        bot = NotifyBot(self.data_dir, first_poll=False, config={"REPLY_PROBABILITY_PERCENT": 0})
        bot.set_notifications(replies=[_r("871", "42", "普通评论")])
        await bot._poll_unified()
        self.assertEqual(bot.generated, [])
        self.assertEqual(bot.sent, [])
        self.assertEqual(self._pending(bot), [])
        recent = self._recent(bot)
        self.assertEqual(recent[0]["state"], "ignored")
        self.assertEqual(recent[0]["reason"], "probability_skip")

    # ── 9. 明确失败：先持久化 processing 再发送；有界重试后落定失败 ──
    async def test_明确失败有界重试_发送前已落盘_到上限终止(self):
        bot = NotifyBot(self.data_dir, first_poll=False)
        bot.set_notifications(replies=[_r("950", "42", "会被拒绝的评论")])
        attempts_seen = []

        def failing_send(_oid, _rpid, _type, _content):
            attempts_seen.append(len(bot.queue_snapshot_in_send))
            return WriteResult.failed("rejected", code=10001, message="平台拒绝")

        bot.send_impl = failing_send
        await bot._poll_unified()
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(len(bot.generated), 1)
        # 发送动作执行时队列里已有 processing 记录（先持久化再消费）
        processing = [r for r in bot.queue_snapshot_in_send[0].get("pending", []) if r["rpid"] == "950"]
        self.assertEqual(processing[0]["state"], "processing")
        self.assertEqual(processing[0]["attempts"], 1)

        pending = self._pending(bot)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["state"], "retry_wait")
        self.assertEqual(pending[0]["attempts"], 1)
        self.assertTrue(pending[0]["last_error"])
        self.assertGreaterEqual(pending[0]["next_attempt_at"], int(time.time()) + 20)
        self.assertNotIn("950", bot._load_json(reply.REPLIED_FILE, []))
        self.assertEqual(self._recent(bot), [])

        # 未到重试时间：不重发
        self._clear_cooldown(bot)
        await bot._poll_unified()
        self.assertEqual(len(bot.sent), 1)

        # 第二次明确失败 → 60 秒退避
        self._force_retry_due(bot)
        self._clear_cooldown(bot)
        await bot._poll_unified()
        self.assertEqual(len(bot.sent), 2)
        pending = self._pending(bot)
        self.assertEqual(pending[0]["attempts"], 2)
        self.assertGreaterEqual(pending[0]["next_attempt_at"], int(time.time()) + 50)

        # 第三次失败达到上限 → 终止为 definite_failed，写已处理防重入
        self._force_retry_due(bot)
        self._clear_cooldown(bot)
        await bot._poll_unified()
        self.assertEqual(len(bot.sent), 3)
        self.assertEqual(self._pending(bot), [])
        recent = self._recent(bot)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["rpid"], "950")
        self.assertEqual(recent[0]["state"], "definite_failed")
        self.assertEqual(recent[0]["attempts"], 3)
        self.assertTrue(recent[0]["reason"])
        self.assertIn("950", bot._load_json(reply.REPLIED_FILE, []))

        for _ in range(2):
            self._clear_cooldown(bot)
            await bot._poll_unified()
        self.assertEqual(len(bot.sent), 3, "失败到上限后不得再重试")
        self.assertEqual(len(bot.generated), 3)

    # ── 10. 未知结果：按未知收口，不重试、不换渠道补发 ──
    async def test_未知结果只发一次不重试不换渠道(self):
        bot = NotifyBot(self.data_dir, first_poll=False)
        bot.set_notifications(replies=[_r("960", "42", "回执丢失的评论")])
        bot.send_impl = lambda *_args: WriteResult.unknown_state("timeout", "回执丢失")
        await bot._poll_unified()
        self.assertEqual(len(bot.generated), 1)
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(self._pending(bot), [])
        recent = self._recent(bot)
        self.assertEqual(recent[0]["state"], "unknown")
        self.assertIn("unknown", recent[0]["reason"])
        self.assertIn("960", bot._load_json(reply.REPLIED_FILE, []))
        self.assertEqual(bot.fallback_channels, [], "未知结果不得换渠道补发")

        for _ in range(3):
            self._clear_cooldown(bot)
            await bot._poll_unified()
        self.assertEqual(len(bot.sent), 1, "未知结果不得自动重试或重发")
        self.assertEqual(len(bot.generated), 1)
        self.assertEqual(bot.fallback_channels, [])

    # ── 11. 生成阶段明确失败：有界重试，恢复后只成功发送一次 ──
    async def test_生成失败按明确失败退避_恢复后成功一次(self):
        bot = NotifyBot(self.data_dir, first_poll=False)
        bot.set_notifications(replies=[_r("970", "42", "模型暂时失败")])
        calls = {"n": 0}
        default = bot._default_generate

        async def flaky_generate(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("模型暂时失败")
            return await default(*args, **kwargs)

        bot.generate_impl = flaky_generate
        await bot._poll_unified()
        self.assertEqual(calls["n"], 1)
        self.assertEqual(len(bot.sent), 0)
        pending = self._pending(bot)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["state"], "retry_wait")
        self.assertEqual(pending[0]["attempts"], 1)
        self.assertIn("模型暂时失败", pending[0]["last_error"])
        self.assertNotIn("970", bot._load_json(reply.REPLIED_FILE, []))

        self._force_retry_due(bot)
        self._clear_cooldown(bot)
        await bot._poll_unified()
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(self._pending(bot), [])
        recent = self._recent(bot)
        self.assertEqual(recent[0]["state"], "succeeded")
        self.assertEqual(recent[0]["attempts"], 2)

        self._clear_cooldown(bot)
        await bot._poll_unified()
        self.assertEqual(len(bot.sent), 1)

    # ── 12. 处理一半进程消失：重启后 processing 记未知不重发，其余待办继续 ──
    async def test_处理一半崩溃重启后可恢复其余待办且不重发未知项(self):
        bot1 = NotifyBot(self.data_dir, first_poll=False)
        bot1.set_notifications(replies=[
            _r("981", "42", "处理中崩溃项"),
            _r("982", "43", "待办二"),
            _r("983", "44", "待办三"),
        ])

        async def crash_generate(*args, **kwargs):
            raise _Crash("power lost")

        bot1.generate_impl = crash_generate
        with self.assertRaises(_Crash):
            await bot1._poll_unified()
        queue_after_crash = self._queue()
        crashed = [r for r in queue_after_crash["pending"] if r["state"] == "processing"]
        self.assertEqual(len(crashed), 1)
        self.assertEqual(crashed[0]["rpid"], "981")
        self.assertEqual(crashed[0]["attempts"], 1)
        self.assertEqual(bot1.sent, [])
        self.assertNotIn("981", bot1._load_json(reply.REPLIED_FILE, []))

        # 重启：新实例 _first_poll=True；旧通知已换新，只剩 984
        bot2 = NotifyBot(self.data_dir, first_poll=True)
        bot2.set_notifications(replies=[_r("984", "45", "新通知四")])
        await bot2._poll_unified()
        recent = {r["rpid"]: r for r in self._recent(bot2)}
        self.assertEqual(recent["981"]["state"], "unknown")
        self.assertIn("interrupted", recent["981"]["reason"])
        self.assertIn("981", bot2._load_json(reply.REPLIED_FILE, []))
        self.assertEqual([g["content"] for g in bot2.generated], ["待办二"])
        self.assertEqual({r["rpid"] for r in self._pending(bot2)}, {"983", "984"})

        for expected in ("待办三", "新通知四"):
            self._clear_cooldown(bot2)
            await bot2._poll_unified()
            self.assertEqual(bot2.generated[-1]["content"], expected)
        self.assertEqual(self._pending(bot2), [])
        all_generated = [g["content"] for g in bot1.generated + bot2.generated]
        self.assertEqual(sorted(all_generated), sorted(["处理中崩溃项", "待办二", "待办三", "新通知四"]),
                         "未知项只尝试过一次，其余事件各处理一次")
        self.assertEqual(len(bot2.sent), 3)
        self.assertEqual(sorted(s["rpid"] for s in bot2.sent), ["982", "983", "984"])
        self.assertTrue(all(r["state"] in {"succeeded", "unknown"} for r in self._recent(bot2)))


if __name__ == "__main__":
    unittest.main()
