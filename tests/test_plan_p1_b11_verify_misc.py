"""P1 B11：可见性复核重启续查、日记本地自然日、用量只读所需区间。"""

import asyncio
import copy
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

import core.usage as usage  # noqa: E402
import core.verify as verify  # noqa: E402
from core.diary_materials import collect_diary_materials  # noqa: E402
from core.verify import STATE_PENDING, STATE_SELF_ONLY, STATE_UNVERIFIED  # noqa: E402


# ─────────────────────────── B11 · 日记本地自然日 ───────────────────────────


class _DiaryProbe:
    def __init__(self, watch=None, reply=None, dynamic=None):
        self._memories = {
            "watch": watch or [],
            "reply": reply or [],
            "dynamic": dynamic or [],
        }

    def _load_json(self, path, default=None):
        text = str(path).replace("\\\\", "/")
        for key, rows in self._memories.items():
            if key in text:
                return rows
        return default


def _local_day(offset):
    return (datetime.now() + timedelta(days=offset)).strftime("%Y-%m-%d")


class DiaryLocalDayTests(unittest.TestCase):
    def _rows(self, prefix="watch"):
        if prefix == "watch":
            return [
                {"time": "{} 23:59".format(_local_day(0)), "title": "今天的记录", "score": 8},
                {"time": "{} 00:01".format(_local_day(0)), "title": "今天凌晨", "score": 7},
                {"time": "{} 23:59".format(_local_day(-1)), "title": "昨天的记录", "score": 8},
                {"time": "{} 12:00".format(_local_day(1)), "title": "明天的记录", "score": 8},
                {"title": "无日期记录", "score": 8},
                {"time": "", "title": "空时间记录", "score": 8},
                {"time": "not-a-date 12:00", "title": "坏日期记录", "score": 8},
            ]
        if prefix == "reply":
            return [
                {"time": "{} 10:00".format(_local_day(0)), "reply": "今天回复", "username": "a", "rpid": "1"},
                {"time": "{} 10:00".format(_local_day(-1)), "reply": "昨天回复", "username": "b", "rpid": "2"},
                {"reply": "无日期回复", "username": "c", "rpid": "3"},
            ]
        return [
            {"time": "{} 20:00".format(_local_day(0)), "text": "今天动态"},
            {"time": "{} 20:00".format(_local_day(-1)), "text": "昨天动态"},
            {"text": "无日期动态"},
        ]

    def test_默认只取今天本地自然日(self):
        probe = _DiaryProbe(
            watch=self._rows("watch"),
            reply=self._rows("reply"),
            dynamic=self._rows("dynamic"),
        )
        items = collect_diary_materials(probe)
        texts = "\n".join(item["text"] for item in items)
        self.assertIn("今天的记录", texts)
        self.assertIn("今天凌晨", texts)
        self.assertIn("今天回复", texts)
        self.assertIn("今天动态", texts)
        for excluded in ("昨天的记录", "明天的记录", "无日期记录", "空时间记录", "坏日期记录",
                         "昨天回复", "无日期回复", "昨天动态", "无日期动态"):
            self.assertNotIn(excluded, texts, f"{excluded} 不应归入今天")

    def test_近N天按自然日含今天和前两天(self):
        yesterday = _local_day(-1)
        day_before = _local_day(-2)
        two_days_ago = _local_day(-3)
        probe = _DiaryProbe(watch=[
            {"time": f"{_local_day(0)} 08:00", "title": "今天", "score": 8},
            {"time": f"{yesterday} 23:59", "title": "昨天", "score": 8},
            {"time": f"{day_before} 00:01", "title": "前天", "score": 8},
            {"time": f"{two_days_ago} 23:59", "title": "大前天", "score": 8},
            {"title": "无日期", "score": 8},
        ])
        texts = "\n".join(item["text"] for item in collect_diary_materials(probe, days=3))
        self.assertIn("今天", texts)
        self.assertIn("昨天", texts)
        self.assertIn("前天", texts)
        self.assertNotIn("大前天", texts)
        self.assertNotIn("无日期", texts)

    def test_今天为空时不把昨天当今天(self):
        probe = _DiaryProbe(watch=[
            {"time": f"{_local_day(-1)} 23:30", "title": "昨天晚间", "score": 8},
        ])
        self.assertEqual(collect_diary_materials(probe), [])


# ─────────────────────────── B11 · 用量只读所需区间 ───────────────────────────


class UsageRangeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "usage_log.jsonl")
        self._patch = patch.object(usage, "_path", return_value=self.path)
        self._patch.start()
        self._now = time.time()

    def tearDown(self):
        self._patch.stop()
        self.tmp.cleanup()

    def _write_ledger(self, days=365, per_day=6):
        lines = []
        all_rows = []
        for offset in range(days - 1, -1, -1):
            base = self._now - offset * 86400
            for i in range(per_day):
                entry = usage.make_entry(
                    purpose="GENERATION" if i % 2 == 0 else "SUMMARY",
                    model="m1" if i % 2 == 0 else "m2",
                    input_other=100 + i,
                    input_cached=20,
                    output=30 + i,
                    now=base - i * 60,
                )
                lines.append(json.dumps(entry, ensure_ascii=False))
                all_rows.append(entry)
        with open(self.path, "w", encoding="utf-8", newline="\n") as fp:
            fp.write("\n".join(lines) + "\n")
        return all_rows

    def test_collect结果与全账本聚合一致_1日与30日(self):
        rows = self._write_ledger(days=90, per_day=4)
        for days in (1, 30):
            got = usage.collect(None, days=days, budget=50000)
            want = usage.summarize(rows, days=days, budget=50000)
            self.assertEqual(got["window"], want["window"], f"days={days}")
            self.assertEqual(got["by_purpose"], want["by_purpose"])
            self.assertEqual(got["by_model"], want["by_model"])
            self.assertEqual(got["today"], want["today"])
            self.assertEqual(got["daily"], want["daily"])

    def test_collect按请求天数读取而不是写死KEEP_DAYS(self):
        rows = self._write_ledger(days=70, per_day=2)
        old_entry = next(
            r for r in rows
            if 32 * 86400 < self._now - r["ts"] < 50 * 86400
        )
        self.assertGreater(usage.KEEP_DAYS, 7)
        got = usage.collect(None, days=60, budget=0)
        want = usage.summarize(rows, days=60)
        self.assertEqual(got["window"]["calls"], want["window"]["calls"])
        self.assertIn(old_entry["day"], [d["day"] for d in got["daily"]],
                      "查询 60 天时 45 天前的记录不能因默认保留 30 天被丢掉")

    def test_查询一日只解析尾部所需区间而不是全账本(self):
        total_lines = 365 * 12
        self._write_ledger(days=365, per_day=12)
        real_loads = json.loads
        parsed = {"n": 0}

        def counting_loads(text, *args, **kwargs):
            parsed["n"] += 1
            return real_loads(text, *args, **kwargs)

        with patch.object(usage.json, "loads", side_effect=counting_loads):
            got = usage.collect(None, days=1, budget=0)
        self.assertGreater(got["window"]["calls"], 0)
        self.assertLess(parsed["n"], total_lines // 10,
                        f"1 日查询应只读尾部区间，实际解析 {parsed['n']}/{total_lines} 行")

        parsed["n"] = 0
        with patch.object(usage.json, "loads", side_effect=counting_loads):
            got30 = usage.collect(None, days=30, budget=0)
        self.assertGreater(got30["window"]["calls"], got["window"]["calls"])
        self.assertLess(parsed["n"], total_lines // 2,
                        f"30 日查询不应解析整本 365 天账本，实际 {parsed['n']}/{total_lines}")

    def test_尾部坏行与缺失day不丢更早的有效记录(self):
        now = self._now
        good_today = usage.make_entry(purpose="GENERATION", model="m", input_other=10, output=5, now=now)
        good_yesterday = usage.make_entry(purpose="SUMMARY", model="m", input_other=7, output=3, now=now - 86400)
        # 倒序日期排列，模拟正常追加顺序
        content = "\n".join([
            json.dumps(good_yesterday, ensure_ascii=False),
            "不是 json",
            json.dumps({"purpose": "NO_DAY"}, ensure_ascii=False),
            json.dumps(good_today, ensure_ascii=False),
            '{"ts": 1, "day": "',  # 写到一半断电的半行
        ])
        with open(self.path, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(content)
        rows = usage.load(None, days=1)
        self.assertEqual([r.get("purpose") for r in rows], ["SUMMARY", "GENERATION"])

    def test_load默认仍按KEEP_DAYS只看近30天(self):
        rows = self._write_ledger(days=60, per_day=1)
        loaded = usage.load(None)
        self.assertTrue(all((datetime.now() - datetime.strptime(r["day"], "%Y-%m-%d")).days <= usage.KEEP_DAYS
                            for r in loaded))
        self.assertTrue(loaded, "近 30 天记录应可读")
        self.assertLess(len(loaded), len(rows))


# ─────────────────────────── B11 · 可见性复核续查 ───────────────────────────


def _reply_item(rpid=7, state=0):
    return {"rpid": rpid, "state": state, "attr": 0, "invisible": False,
            "folder": {"is_folded": False, "has_folded": False}}


def _empty_payload():
    return {"code": 0, "data": {"replies": []}}


def _payload_with(item):
    return {"code": 0, "data": {"replies": [item]}}


class _VerifyPlugin:
    """文件型存储 + 构造回执的只读替身；绝不发送任何评论。"""

    def __init__(self, root, *, anon=None, auth=None, sub=None, exc=None, config=None):
        self.root = root
        self.data = {}
        self.config = dict(config or {})
        self.anon = anon if anon is not None else _empty_payload()
        self.auth = auth if auth is not None else _payload_with(_reply_item(7))
        self.sub = sub if sub is not None else {"code": 0, "data": {"replies": []}}
        self.exc = exc
        self.calls = []
        self.sent = []

    def _headers(self):
        return {"Cookie": "SESSDATA=sess; DedeUserID=42; buvid3=b3; buvid4=b4", "User-Agent": "ua"}

    async def sign_wbi_params(self, params):
        out = dict(params)
        out["w_rid"] = "stub"
        return out

    async def _http_get(self, url, headers=None, params=None, **kwargs):
        self.calls.append({"url": url, "params": dict(params or {})})
        if self.exc:
            raise self.exc
        if "reply/reply" in url:
            return copy.deepcopy(self.sub), None
        cookie = str((headers or {}).get("Cookie", ""))
        if "SESSDATA" in cookie:
            return copy.deepcopy(self.auth), None
        return copy.deepcopy(self.anon), None

    async def _send_reply(self, *args, **kwargs):  # 续查绝不能走到发送
        self.sent.append((args, kwargs))
        raise AssertionError("复核续查不得重发评论")

    def _load_json(self, path, default=None):
        value = self.data.get(str(path))
        if value is None:
            return default
        return copy.deepcopy(value)

    def _save_json(self, path, value):
        self.data[str(path)] = copy.deepcopy(value)

    def _append_json_list(self, path, entry, cap=None):
        items = list(self.data.get(str(path), []))
        items.append(copy.deepcopy(entry))
        if cap:
            items = items[-cap:]
        self.data[str(path)] = items
        return items


class VerifyResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = os.path.join(self.tmp.name, "comment_verify_log.json")
        self._patch = patch.object(verify, "VERIFY_LOG_FILE", self.log)
        self._patch.start()
        self._interval = verify.VERIFY_OID_MIN_INTERVAL
        verify.VERIFY_OID_MIN_INTERVAL = 0
        verify._last_oid_check.clear()
        verify._inflight = 0

    def tearDown(self):
        self._patch.stop()
        verify.VERIFY_OID_MIN_INTERVAL = self._interval
        verify._last_oid_check.clear()
        verify._inflight = 0
        self.tmp.cleanup()

    def _pending(self, plugin):
        return plugin.data.get(verify._pending_file(), {})

    def _crash_after_schedule(self, plugin, **kwargs):
        """排程后立刻退出事件循环：等价于任务未执行进程就停了。"""

        async def run():
            return verify.schedule_verify(plugin, 42, 7, **kwargs)

        self.assertTrue(asyncio.run(run()))
        self.assertIn("7", self._pending(plugin), "排程即应把待办落盘")

    def _restart(self, plugin, wait=0.25):
        async def run():
            count = verify.recover_interrupted_verifications(plugin)
            await asyncio.sleep(wait)
            return count

        return asyncio.run(run())

    def test_有效期内重启续查剩余阶段_不重发评论(self):
        plugin = _VerifyPlugin(self.tmp.name)
        self._crash_after_schedule(plugin, delay=0.02, confirm_delay=0.02)
        entry = self._pending(plugin)["7"]
        self.assertEqual(entry.get("phase"), "optimistic")
        self.assertIn("next_check_at", entry)

        count = self._restart(plugin, wait=0.4)
        self.assertEqual(count, 1)
        log = plugin.data.get(self.log, [])
        self.assertEqual([item["phase"] for item in log], ["optimistic", "confirm"])
        self.assertEqual(log[0]["state"], STATE_PENDING)
        self.assertEqual(log[1]["state"], STATE_SELF_ONLY)
        self.assertEqual(plugin.sent, [], "续查只做只读查询，不得重发评论")
        self.assertTrue(plugin.calls, "应该确实发起了只读查询")
        self.assertEqual(self._pending(plugin), {}, "完成后清理待办")
        self.assertEqual(verify._inflight, 0)

    def test_重启前已进入确认阶段则只补确认查询(self):
        plugin = _VerifyPlugin(self.tmp.name)
        self._crash_after_schedule(plugin, delay=0.02, confirm_delay=5)
        pending = self._pending(plugin)
        now = time.time()
        pending["7"].update({
            "phase": "confirm",
            "next_check_at": now - 1,
            "confirm_due_at": now - 1,
            "expires_at": now + 3600,
        })
        plugin.data[verify._pending_file()] = pending

        count = self._restart(plugin, wait=0.25)
        self.assertEqual(count, 1)
        log = plugin.data.get(self.log, [])
        self.assertEqual([item["phase"] for item in log], ["confirm"])
        self.assertEqual(log[0]["state"], STATE_SELF_ONLY)
        self.assertEqual(plugin.sent, [])

    def test_过期待办记中断并清理_不再查询(self):
        plugin = _VerifyPlugin(self.tmp.name)
        self._crash_after_schedule(plugin, delay=0.02, confirm_delay=0.02)
        pending = self._pending(plugin)
        pending["7"]["expires_at"] = time.time() - 1
        plugin.data[verify._pending_file()] = pending

        count = self._restart(plugin, wait=0.1)
        self.assertEqual(count, 1)
        log = plugin.data.get(self.log, [])
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["phase"], "restart")
        self.assertEqual(log[0]["state"], STATE_UNVERIFIED)
        self.assertEqual(log[0]["error"], "interrupted_by_restart")
        self.assertEqual(plugin.calls, [])
        self.assertEqual(plugin.sent, [])
        self.assertEqual(self._pending(plugin), {})

    def test_续查查询失败记未验证不重发也不留挂起(self):
        plugin = _VerifyPlugin(self.tmp.name, exc=RuntimeError("network down"))
        self._crash_after_schedule(plugin, delay=0.02, confirm_delay=0.02)
        count = self._restart(plugin, wait=0.25)
        self.assertEqual(count, 1)
        log = plugin.data.get(self.log, [])
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["state"], STATE_UNVERIFIED)
        self.assertTrue(log[0]["error"])
        self.assertEqual(plugin.sent, [])
        self.assertEqual(self._pending(plugin), {})

    def test_重启时任务被取消则待办保留到下次再续查(self):
        plugin = _VerifyPlugin(self.tmp.name)
        self._crash_after_schedule(plugin, delay=0.02, confirm_delay=0.02)

        async def cancel_after_start():
            count = verify.recover_interrupted_verifications(plugin)
            self.assertEqual(count, 1)
            # 让续查任务刚启动、还停在等待时序里时取消
            await asyncio.sleep(0)
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            return count

        asyncio.run(cancel_after_start())
        self.assertIn("7", self._pending(plugin), "取消不能把待办清掉")
        bounded = self._pending(plugin)["7"]
        self.assertLessEqual(bounded["next_check_at"], time.time() + 3600)


if __name__ == "__main__":
    unittest.main()
