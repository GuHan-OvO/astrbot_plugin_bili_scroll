"""C-3/C-4 插件侧注入点测试：主动链、工具链、旧推荐让位、F1 不与旧陪伴记忆双写。

全程假宿主 + FlowBot 替身，不联网、不发真实消息。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
for _p in (ROOT, HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from fakes.companion_host import FakeCompanionHost, ForkCompanionHost  # noqa: E402
from proactive_harness import FlowBot, patch_archive_dir, patch_fast_random  # noqa: E402
from test_plan_cep_client import FakeStarContext, PLUGIN_ID, make_client, make_star  # noqa: E402

from core import config as core_config  # noqa: E402
from core.companion_cep import CONFIG_KEY_PUSH, CONFIG_KEY_ROLE_ACTIVITY_WRITE  # noqa: E402
from core.layered_runtime import LayeredRuntime  # noqa: E402
from core.proactive import ProactiveMixin  # noqa: E402

BV = "BV1test00001"

BASE_LAYERED = {
    "DEDE_USER_ID": "10001",
    "BILI_JCT": "csrf",
    "BEHAVIOR_GLOBAL_MAX_PER_MINUTE": 0,
    "BEHAVIOR_GLOBAL_DAILY_LIMIT": 0,
    "AUTONOMOUS_REPLY_DAILY_LIMIT": 0,
    "AUTONOMOUS_PRIVATE_DAILY_LIMIT": 0,
    "AUTONOMOUS_PROACTIVE_DAILY_LIMIT": 0,
}


def high_eval(**extra):
    evaluation = {
        "score": 8.5, "score_reason": "榫卯演示清楚", "mood": "开心",
        "review": "抽屉合拢时看懂了榫头", "comment": "榫卯那段讲得明白",
        "want_follow": False, "recommend_owner": True, "recommend_reason": "这个抽屉机关很巧妙",
        "partition": "手工", "preference_signals": [], "search_keywords": [],
    }
    evaluation.update(extra)
    return evaluation


class LegacyFlowBot(FlowBot):
    """不覆盖 _inject_watch_into_companion 的 FlowBot，用来验证旧记忆让位。"""

    async def _inject_watch_into_companion(self, entry):
        return await ProactiveMixin._inject_watch_into_companion(self, entry)


class CepHookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-cep-hooks-")
        self.db_path = Path(self._tmp.name) / "bot.sqlite3"
        self.layered = None
        self.bots = []

    async def asyncTearDown(self):
        for bot in self.bots:
            try:
                await bot.event_runtime.close()
            except Exception:
                pass
        if self.layered is not None:
            try:
                await self.layered.close()
            except Exception:
                pass
        self._tmp.cleanup()

    async def _open_layered(self):
        self.layered = LayeredRuntime(dict(BASE_LAYERED), self.db_path)
        await self.layered.open()
        return self.layered

    async def _bot(self, *, host=None, evaluation=None, config=None, layered=True, bot_cls=FlowBot):
        if layered and self.layered is None:
            await self._open_layered()
        base_config = {
            CONFIG_KEY_PUSH: True,
            "ENABLE_OWNER_RECOMMEND": True,
            "RECOMMEND_OWNER_DELIVERY": "private_message",
            "RECOMMEND_OWNER_MIN_SCORE": 7,
            "RECOMMEND_OWNER_DAILY_LIMIT": 3,
            "RECOMMEND_OWNER_MIN_GAP_MINUTES": 0,
            "PROACTIVE_LIKE": False,
            "PROACTIVE_COIN": False,
            "PROACTIVE_FAV": False,
            "PROACTIVE_COMMENT": False,
            "PROACTIVE_FOLLOW": False,
            "PROACTIVE_DAILY_LIMIT": 5,
            "PROACTIVE_COMMENT_DAILY_LIMIT": 0,
            "PROACTIVE_FOLLOW_UIDS": ["555"],
        }
        base_config.update(config or {})
        bot = bot_cls(
            base_config, layered=self.layered if layered else None,
            evaluation=evaluation if evaluation is not None else high_eval(),
            analysis_basis="video_media",
        )
        self.bots.append(bot)
        if host is not None:
            bot._cep_client = make_client(bot, host)
            host._test_plugin = bot
            # 管理员保存窗口授权前必须先有一次真实注册。
            bot._cep_client.sync_now()
        return bot

    def _patches(self):
        return patch_archive_dir(Path(self._tmp.name) / "no-archive")

    async def test_主动链高分只提交一条signal_旧推荐不直发(self):
        host = FakeCompanionHost()
        bot = await self._bot(host=host)
        host.grant_window(PLUGIN_ID, user_id="uid-owner", role_id="role-1", window_id="win-1",
                          capabilities=("proactive.signal",))
        with patch_fast_random(), self._patches():
            reason = await bot.run_normal(request_id="req_cep_proactive")
        self.assertEqual(reason, "")
        self.assertEqual(len(host.signals), 1)
        signal = host.signals[0]
        self.assertEqual(signal["extension_id"], PLUGIN_ID)
        self.assertEqual(signal["source_plugin"], PLUGIN_ID)
        self.assertEqual(signal["facts"]["bvid"], BV)
        self.assertEqual(signal["urgency"], "ambient")
        self.assertIs(signal["user_explicit"], False)
        self.assertIn("木工抽屉制作", signal["summary"])
        self.assertIn("榫头", signal["summary"])
        self.assertLessEqual(len(signal["summary"]), 500)
        # CEP 接管后：旧推荐不生成文案、不写任何 B站/QQ 通道
        self.assertEqual(bot.rec_gen_calls, 0)
        self.assertEqual(bot.writes_named("private_message"), [])
        self.assertEqual(bot.writes_named("comment"), [])
        self.assertEqual(bot.writes_named("qq_recommend"), [])
        self.assertEqual(bot.write_calls, [])
        # 本地台账记录了 queued + contact，供后续抑制重放
        ledger = bot.files[core_config.CEP_LINK_STATE_FILE]
        records = list(ledger["candidates"].values())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "queued")
        self.assertEqual(records[0]["contact_id"], signal["contact_id"])
        self.assertEqual(records[0]["bvid"], BV)

    async def test_工具链看完同样提交_缓存与同日重看不重复发(self):
        host = FakeCompanionHost()
        bot = await self._bot(host=host)
        host.grant_window(PLUGIN_ID, user_id="uid-owner", role_id="role-1", window_id="win-1",
                          capabilities=("proactive.signal",))
        with self._patches():
            first = await bot._watch_video_and_save_memory(BV)
            self.assertTrue(first["ok"])
            self.assertFalse(first["from_cache"])
            self.assertTrue(first["evaluated"])
            self.assertEqual(len(host.signals), 1)
            self.assertEqual(host.call_log.count("submit_proactive_signal"), 1)
            # 同一条命中缓存：不重复分析，也不重复提交
            cached = await bot._watch_video_and_save_memory(BV)
            self.assertTrue(cached["from_cache"])
            self.assertEqual(len(host.signals), 1)
            self.assertEqual(host.call_log.count("submit_proactive_signal"), 1)
            # 显式重看：同一 bvid + 本地日 的候选已被台账占用 → 不重复提交
            rewatched = await bot._watch_video_and_save_memory(BV, force_rewatch=True)
            self.assertFalse(rewatched["from_cache"])
            self.assertNotEqual(rewatched["watch_id"], first["watch_id"])
            self.assertEqual(len(host.signals), 1)
            self.assertEqual(host.call_log.count("submit_proactive_signal"), 1)
        self.assertEqual(bot.write_calls, [])

    async def test_低分未推荐未授权都不发信号(self):
        # 1) 未推荐
        host = FakeCompanionHost()
        bot = await self._bot(host=host, evaluation=high_eval(recommend_owner=False, recommend_reason=""),
                              config={CONFIG_KEY_PUSH: True})
        host.grant_window(PLUGIN_ID, user_id="u1", role_id="r1", window_id="w1",
                          capabilities=("proactive.signal",))
        with patch_fast_random(), self._patches():
            await bot.run_normal(request_id="req_low1")
        self.assertEqual(host.signals, [])
        self.assertNotIn("submit_proactive_signal", host.call_log)

        # 2) 分数低于阈值
        bot2 = await self._bot(host=host, evaluation=high_eval(score=6.0), config={CONFIG_KEY_PUSH: True})
        with patch_fast_random(), self._patches():
            await bot2.run_normal(request_id="req_low2")
        self.assertEqual(host.signals, [])
        self.assertNotIn("submit_proactive_signal", host.call_log)

        # 3) 高分但宿主还没授权：不发、也不退回旧推荐/QQ/B站直发
        host3 = FakeCompanionHost()
        bot3 = await self._bot(host=host3, config={CONFIG_KEY_PUSH: True})
        with patch_fast_random(), self._patches():
            await bot3.run_normal(request_id="req_low3")
        self.assertEqual(host3.signals, [])
        self.assertNotIn("submit_proactive_signal", host3.call_log)
        self.assertEqual(bot3.rec_gen_calls, 0)
        self.assertEqual(bot3.write_calls, [])
        ledger = bot3.files.get(core_config.CEP_LINK_STATE_FILE, {})
        self.assertEqual(ledger.get("candidates", {}), {})

    async def test_开关关闭时旧推荐行为原样(self):
        host = FakeCompanionHost()
        # 不打开 CEP 总开关；甚至不挂 context/客户端，旧路径必须完全照旧
        bot = await self._bot(host=None, config={CONFIG_KEY_PUSH: False})
        with patch_fast_random(), self._patches():
            reason = await bot.run_normal(request_id="req_legacy")
        self.assertEqual(reason, "")
        self.assertEqual(host.signals, [])
        self.assertEqual(bot.rec_gen_calls, 1)
        self.assertEqual(len(bot.writes_named("private_message")), 1)

    async def test_主动链F1仅在扩展宿主授权后上报且不重复(self):
        host = ForkCompanionHost()
        bot = await self._bot(host=host, config={
            CONFIG_KEY_PUSH: True, CONFIG_KEY_ROLE_ACTIVITY_WRITE: True,
        })
        # 先只授权 proactive.signal：F1 不写
        host.grant_window(PLUGIN_ID, user_id="uid-owner", role_id="role-1", window_id="win-1",
                          capabilities=("proactive.signal",))
        with patch_fast_random(), self._patches():
            await bot.run_normal(request_id="req_f1_a")
        self.assertEqual(len(host.signals), 1)
        self.assertEqual(host.recorded_watches, [])
        self.assertEqual(host.call_log.count("record_video_watch"), 0)

        # 管理员补授 role_activities.write；同一天同 bvid 的 push 已被台账占用，但新的观看仍上报 F1
        host.grant_window(PLUGIN_ID, user_id="uid-owner", role_id="role-1", window_id="win-1",
                          capabilities=("proactive.signal", "role_activities.write"))
        bot._cep_client.sync_now()
        bot.files[core_config.WATCH_LOG_FILE] = []
        bot.video = dict(bot.video, bvid="BV1test00002")
        bot.up_videos = {str(bot.video.get("up_mid", "555")): dict(bot.video)}
        with patch_fast_random(), self._patches():
            await bot.run_normal(request_id="req_f1_b")
        watches = host.recorded_watches
        self.assertEqual(len(watches), 1)
        self.assertEqual(len(host.signals), 2)
        entry = bot.watch_entries()[-1]
        self.assertEqual(watches[0]["watch_id"], entry["watch_id"])
        self.assertEqual(watches[0]["video_ref"], "BV1test00002")
        self.assertEqual(watches[0]["title"], "木工抽屉制作")
        self.assertEqual(watches[0]["evidence"], "full")
        self.assertIn("榫卯", watches[0]["summary"])
        self.assertEqual(watches[0]["reflection"], "抽屉合拢时看懂了榫头")

    async def test_工具链F1与push都走后只记一次(self):
        host = ForkCompanionHost()
        bot = await self._bot(host=host, config={
            CONFIG_KEY_PUSH: True, CONFIG_KEY_ROLE_ACTIVITY_WRITE: True,
        })
        host.grant_window(PLUGIN_ID, user_id="uid-owner", role_id="role-1", window_id="win-1",
                          capabilities=("proactive.signal", "role_activities.write"))
        with self._patches():
            result = await bot._watch_video_and_save_memory(BV)
            self.assertTrue(result["ok"])
            self.assertEqual(len(host.signals), 1)
            self.assertEqual(len(host.recorded_watches), 1)
            self.assertEqual(host.recorded_watches[0]["watch_id"], result["watch_id"])
            await bot._watch_video_and_save_memory(BV)
            self.assertEqual(len(host.signals), 1)
            self.assertEqual(len(host.recorded_watches), 1)

    async def test_CEP异常不影响观看主流程(self):
        host = FakeCompanionHost()
        bot = await self._bot(host=host, config={CONFIG_KEY_PUSH: True})
        host.grant_window(PLUGIN_ID, user_id="uid-owner", role_id="role-1", window_id="win-1",
                          capabilities=("proactive.signal",))
        with patch.object(host, "submit_proactive_signal", side_effect=RuntimeError("canary")), \
                self._patches():
            result = await bot._watch_video_and_save_memory(BV)
        self.assertTrue(result["ok"])
        self.assertEqual(len(bot.watch_entries()), 1)
        self.assertEqual(host.signals, [])


class CepLegacyMemoryHandoverTests(unittest.IsolatedAsyncioTestCase):
    async def test_F1获授权时旧陪伴记忆让位_未授权或关开关时仍走旧路(self):
        host = ForkCompanionHost()
        bot = LegacyFlowBot(
            {
                CONFIG_KEY_PUSH: True, CONFIG_KEY_ROLE_ACTIVITY_WRITE: True,
                "LINK_COMPANION_INJECT_WATCH": True, "LINK_COMPANION_ENABLE": True,
                "OWNER_QQ_UMO": "aiocqhttp:FriendMessage:10001",
            },
            layered=None,
        )
        bot._cep_client = make_client(bot, host)
        host._test_plugin = bot
        bot._cep_client.sync_now()
        entry = {"bvid": BV, "title": "木工抽屉制作", "score": 8.5, "review": "不错",
                 "comment": "短评", "content_summary": "榫卯抽屉", "up_name": "工匠", "tname": "手工"}

        legacy_mock = AsyncMock(return_value=True)
        lm_mock = AsyncMock(return_value=False)
        mc_mock = AsyncMock(return_value=False)
        with patch("core.lm_bridge.remember_watch_entry", lm_mock), \
                patch("core.mc_bridge.remember_watch_entry", mc_mock), \
                patch("core.pc_bridge.remember_watch_context", legacy_mock):
            # 未授权 role_activities.write：F1 不接管，旧陪伴记忆路径照旧
            host.grant_window(PLUGIN_ID, user_id="uid-owner", role_id="role-1", window_id="win-1",
                              capabilities=("proactive.signal",))
            bot._cep_client.sync_now()
            first = await bot._inject_watch_into_companion(entry)
            self.assertTrue(first)
            self.assertEqual(legacy_mock.await_count, 1)
            self.assertEqual(lm_mock.await_count, 1)
            self.assertEqual(mc_mock.await_count, 1)

            # 补授 F1 能力并刷新：F1 接管，旧陪伴记忆不再写（不双写同一经历）
            host.grant_window(PLUGIN_ID, user_id="uid-owner", role_id="role-1", window_id="win-1",
                              capabilities=("proactive.signal", "role_activities.write"))
            bot._cep_client.sync_now()
            claimed = await bot._inject_watch_into_companion(entry)
            self.assertFalse(claimed)
            self.assertEqual(legacy_mock.await_count, 1)

            # 关闭 F1 单项开关：回到旧陪伴记忆路径
            bot.config[CONFIG_KEY_ROLE_ACTIVITY_WRITE] = False
            handled = await bot._inject_watch_into_companion(entry)
            self.assertTrue(handled)
            self.assertEqual(legacy_mock.await_count, 2)


if __name__ == "__main__":
    unittest.main()
