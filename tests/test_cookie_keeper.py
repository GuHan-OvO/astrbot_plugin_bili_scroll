"""B3：写操作频率闸门 + 风控熔断 + 续期节流。"""

import asyncio
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core.cookie_keeper import CookieKeeper, WriteGuard  # noqa: E402


class WriteGuardTests(unittest.TestCase):
    def test_首次放行(self):
        guard = WriteGuard(limits={"comment": 2})
        self.assertEqual(guard.allowed("comment", now=1000), (True, ""))

    def test_到达上限后拒绝并给出人话(self):
        guard = WriteGuard(limits={"comment": 2})
        guard.record("comment", now=1000)
        guard.record("comment", now=1001)
        ok, reason = guard.allowed("comment", now=1002)
        self.assertFalse(ok)
        self.assertIn("发评论", reason)
        self.assertIn("2", reason)

    def test_不同类别互不影响(self):
        guard = WriteGuard(limits={"comment": 1, "like": 5})
        guard.record("comment", now=1000)
        self.assertFalse(guard.allowed("comment", now=1001)[0])
        self.assertTrue(guard.allowed("like", now=1001)[0])

    def test_窗口过期后重新放行(self):
        guard = WriteGuard(limits={"comment": 1}, window_seconds=60)
        guard.record("comment", now=1000)
        self.assertFalse(guard.allowed("comment", now=1030)[0])
        self.assertTrue(guard.allowed("comment", now=1200)[0])

    def test_风控熔断期间一律拒绝(self):
        guard = WriteGuard(limits={"comment": 10}, cooldown_seconds=600)
        span = guard.trip(now=1000)
        self.assertEqual(span, 600)
        self.assertEqual(guard.cooling_remaining(now=1100), 500)
        for kind in ("comment", "like", "reply"):
            ok, reason = guard.allowed(kind, now=1100)
            self.assertFalse(ok, kind)
            self.assertIn("限流", reason)

    def test_冷却到期恢复(self):
        guard = WriteGuard(limits={"comment": 10}, cooldown_seconds=60)
        guard.trip(now=1000)
        self.assertTrue(guard.allowed("comment", now=1100)[0])

    def test_限额为零表示不限(self):
        guard = WriteGuard(limits={"comment": 0})
        for i in range(100):
            guard.record("comment", now=1000 + i)
        self.assertTrue(guard.allowed("comment", now=1200)[0])


class _Bot:
    def __init__(self, config=None, refresh=None):
        self.config = dict(config or {})
        if refresh is not None:
            self.refresh_cookie = refresh
        self._last_cookie_refresh_at = 0.0


class CookieKeeperTests(unittest.TestCase):
    def test_节流_六小时内不重复检查(self):
        calls = []

        async def refresh():
            calls.append(1)
            return True, "ok"

        bot = _Bot(refresh=refresh)
        keeper = CookieKeeper(bot)
        asyncio.run(keeper.maybe_refresh())
        self.assertEqual(len(calls), 1)
        # 刚检查过，第二次应当被节流跳过
        ok, msg = asyncio.run(keeper.maybe_refresh())
        self.assertFalse(ok)
        self.assertIn("还没到检查时间", msg)
        self.assertEqual(len(calls), 1)

    def test_续期实现缺失时不抛(self):
        keeper = CookieKeeper(_Bot())
        ok, msg = asyncio.run(keeper.maybe_refresh())
        self.assertFalse(ok)
        self.assertIn("续期实现", msg)

    def test_续期异常被吞掉(self):
        async def boom():
            raise RuntimeError("网络炸了")

        keeper = CookieKeeper(_Bot(refresh=boom))
        ok, msg = asyncio.run(keeper.maybe_refresh())
        self.assertFalse(ok)
        self.assertIn("网络炸了", msg)

    def test_支持强制检查(self):
        calls = []

        async def refresh():
            calls.append(1)
            return True, "ok"

        bot = _Bot(refresh=refresh)
        keeper = CookieKeeper(bot)
        asyncio.run(keeper.maybe_refresh())
        asyncio.run(keeper.maybe_refresh(force=True))
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
