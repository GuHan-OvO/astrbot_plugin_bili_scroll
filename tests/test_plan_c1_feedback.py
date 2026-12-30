"""C1-07 主人的反馈只改该改的地方。

覆盖：主人接收偏好与角色选片/长期口味的隔离、各种明示反馈的生效对象、
暂停的到期与撤销、重复投递幂等、非主人无效、指代不明先澄清、坏 JSON 与重载、
主动分享判定的真实接线，以及角色选片降权在 taste_rank 中的生效与到期恢复。
"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from proactive_harness import FlowBot, patch_archive_dir, patch_fast_random  # noqa: E402
from test_plan_a8_budget import _BudgetEnv  # noqa: E402

from core import config as core_config  # noqa: E402
from core.companion_cep import glue as cep_glue  # noqa: E402
from core.owner_feedback import (  # noqa: E402
    OWNER_DOWNWEIGHT_PENALTY,
    OwnerFeedbackService,
    observe_owner_feedback_event,
    owner_identity_from_qq_event,
)
from core.private_messages import PrivateMessageMixin  # noqa: E402
from core.runtime import EventRuntime, InboundEvent  # noqa: E402
from core.storage.db import Database  # noqa: E402
from core.storage.stores import PreferenceStore  # noqa: E402
from core.taste_rank import build_index, rank_candidates, score_video  # noqa: E402
from core.utils import UtilsMixin  # noqa: E402
from core.write_result import WriteResult  # noqa: E402

BASE = 1_800_000_000.0
DAY = 86400.0
OWNER_UID = "9001"
OWNER_QQ = "12345"


def _share(**overrides):
    data = {
        "share_id": "w_wood",
        "watch_id": "w_wood",
        "bvid": "BV1wood00001",
        "title": "木工榫卯抽屉制作",
        "up_mid": "555",
        "up_name": "工匠阿木",
        "tname": "手工",
        "topic": "木工",
    }
    data.update(overrides)
    return data


SAME_TOPIC_OTHER_UP = {
    "bvid": "BV1leather001", "title": "手工皮具入门", "up_name": "皮匠老周",
    "up_mid": "666", "tname": "手工",
}
SAME_UP_OTHER_TOPIC = {
    "bvid": "BV1newdance1", "title": "工匠阿木的街舞挑战", "up_name": "工匠阿木",
    "up_mid": "555", "tname": "舞蹈",
}
UNRELATED = {
    "bvid": "BV1dance0001", "title": "街舞基础教学", "up_name": "舞者小七",
    "up_mid": "777", "tname": "舞蹈",
}


class _DiskPlugin(UtilsMixin):
    """真实落盘的插件替身：复用 UtilsMixin 的原子写与坏 JSON 留档。"""

    def __init__(self, config=None):
        self.config = {"OWNER_MID": OWNER_UID, **(config or {})}


class _QQMessage:
    def __init__(self, message_id):
        self.message_id = message_id
        self.message = []


class _QQEvent:
    def __init__(self, text, *, sender="12345", message_id="qq-msg-1", admin=True,
                 origin="aiocqhttp:FriendMessage:12345", quoted=""):
        self.message_str = text
        self.message_obj = _QQMessage(message_id)
        self.unified_msg_origin = origin
        self._sender = sender
        self._admin = admin
        self._quoted = quoted

    def get_sender_id(self):
        return self._sender

    def is_admin(self):
        return self._admin

    def get_platform_name(self):
        return "aiocqhttp"

    def get_session_id(self):
        return "12345"

    def _collect_quoted_text(self):
        return self._quoted


def _apply(service, text, message_id, *, share=None, now=BASE, **kwargs):
    return service.handle_feedback(
        text=text,
        is_owner=True,
        owner_uid=OWNER_UID,
        message_id=message_id,
        referenced_share=share,
        now=now,
        **kwargs,
    )


class ReceivePreferenceTests(unittest.TestCase):
    def test_正反馈只增加对主人分享的倾向_不改评分与角色口味(self):
        bot = FlowBot()
        lifecycle = {"current": [{
            "signal_type": "theme", "value": "木工", "polarity": "like",
            "stage": "stable", "score": 0.9, "evidence_count": 6, "active_weeks": 4,
        }]}
        bot.files[core_config.PREFERENCE_STATE_FILE] = copy.deepcopy(lifecycle)
        before_index = build_index(bot)
        before_scores = {
            "same_up": score_video(_share(), before_index),
            "same_topic": score_video(SAME_TOPIC_OTHER_UP, before_index),
        }
        service = OwnerFeedbackService(bot)

        for text, message_id, scope in (
            ("以后多给我发这个 UP 就好", "boost-up", "up"),
            ("以后多给我发这种", "boost-similar", "similar"),
        ):
            with self.subTest(text=text):
                fresh = FlowBot()
                fresh.files[core_config.PREFERENCE_STATE_FILE] = copy.deepcopy(lifecycle)
                svc = OwnerFeedbackService(fresh)
                outcome = _apply(svc, text, message_id, share=_share())
                self.assertEqual(outcome["status"], "applied")
                self.assertEqual(outcome["kind"], "share_boost")
                self.assertEqual(outcome["scope"], scope)
                self.assertEqual(outcome["preference"], "owner_receive")
                self.assertEqual(outcome["expires_at"], BASE + 30 * DAY)
                self.assertIn("不改变她的评分", outcome["confirmation"])
                self.assertIn("撤销", outcome["confirmation"])
                # 只增加对她自己分享的倾向：她自己的选片降权、口味文件、排序分数都没变
                self.assertEqual(svc.rank_downweights(now=BASE + 1), [])
                self.assertEqual(fresh.files[core_config.PREFERENCE_STATE_FILE], lifecycle)
                after_index = build_index(fresh)
                self.assertEqual(after_index["owner_downweights"], [])
                self.assertEqual(after_index["negative"], before_index["negative"])
                self.assertEqual(score_video(SAME_TOPIC_OTHER_UP, after_index), before_scores["same_topic"])

        # UP 级正反馈：只认这位 UP
        up_bot = FlowBot()
        up_service = OwnerFeedbackService(up_bot)
        _apply(up_service, "以后多给我发这个 UP 就好", "boost-up-2", share=_share())
        self.assertTrue(up_service.share_decision(_share(bvid="BV1new000001"), now=BASE + 1)["boost"])
        self.assertTrue(up_service.share_decision(SAME_UP_OTHER_TOPIC, now=BASE + 1)["boost"])
        self.assertFalse(up_service.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 1)["boost"])
        self.assertFalse(up_service.share_decision(UNRELATED, now=BASE + 1)["boost"])

        # 相似内容正反馈：同 UP 或同题材都算相似
        sim_service = OwnerFeedbackService(FlowBot())
        out = _apply(sim_service, "以后多给我发这种", "boost-sim-2", share=_share())
        self.assertEqual(out["scope"], "similar")
        self.assertTrue(sim_service.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 1)["boost"])
        self.assertTrue(sim_service.share_decision(SAME_UP_OTHER_TOPIC, now=BASE + 1)["boost"])
        self.assertFalse(sim_service.share_decision(UNRELATED, now=BASE + 1)["boost"])

    def test_这条挺有意思只记当条一次_不推断长期偏好(self):
        bot = FlowBot()
        service = OwnerFeedbackService(bot)
        outcome = _apply(service, "这条挺有意思", "like-once", share=_share())
        self.assertEqual(outcome["status"], "applied")
        self.assertEqual(outcome["kind"], "video_like")
        self.assertEqual(outcome["scope"], "video")
        self.assertEqual(outcome["category"], "video_once")
        self.assertIsNone(outcome["expires_at"])
        self.assertIn("只记录这一条", outcome["confirmation"])
        self.assertIn("撤销", outcome["confirmation"])
        # 就算对同一条视频，也不产生分享正反馈或降权；后续相似内容完全不受影响
        self.assertFalse(service.share_decision(_share(), now=BASE + 1)["boost"])
        self.assertFalse(service.share_decision(_share(bvid="BV1new000002"), now=BASE + 1)["boost"])
        self.assertFalse(service.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 1)["boost"])
        self.assertEqual(service.rank_downweights(now=BASE + 1), [])
        self.assertEqual(len(service.list_feedback(now=BASE + 1)["feedback"]), 1)
        self.assertEqual(bot.files.get(core_config.PREFERENCE_STATE_FILE), None)

    def test_暂停UP_有截止时间_只拦该UP_到期与撤销恢复(self):
        bot = FlowBot()
        service = OwnerFeedbackService(bot)
        outcome = _apply(service, "最近别给我推这个 UP 了", "pause-up", share=_share())
        self.assertEqual(outcome["status"], "applied")
        self.assertEqual(outcome["kind"], "share_pause")
        self.assertEqual(outcome["scope"], "up")
        self.assertEqual(outcome["preference"], "owner_receive")
        expires = BASE + 7 * DAY
        self.assertEqual(outcome["expires_at"], expires)
        deadline = datetime.fromtimestamp(expires).strftime("%Y-%m-%d %H:%M")
        confirmation = outcome["confirmation"]
        self.assertIn(deadline, confirmation, "确认回复要写明截止时间")
        self.assertIn("撤销", confirmation, "确认回复要写明撤销方式")
        self.assertIn(outcome["feedback_id"], confirmation)
        self.assertIn("/bili反馈 撤销", confirmation)
        self.assertIn("不影响她自己观看", confirmation)

        self.assertTrue(service.share_decision(_share(bvid="BV1new000003"), now=BASE + 1)["veto"])
        same_up_other = dict(SAME_UP_OTHER_TOPIC, up_name="工匠阿木")
        self.assertTrue(service.share_decision(same_up_other, now=BASE + 1)["veto"])
        self.assertFalse(service.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 1)["veto"])
        self.assertFalse(service.share_decision(UNRELATED, now=BASE + 1)["veto"])
        # 到期自动恢复
        self.assertTrue(service.share_decision(_share(), now=expires - 1)["veto"])
        self.assertFalse(service.share_decision(_share(), now=expires)["veto"])
        self.assertFalse(service.share_decision(_share(), now=expires + DAY)["veto"])
        status = service.list_feedback(now=expires + 1)["feedback"][0]["status"]
        self.assertEqual(status, "expired")

    def test_暂停题材_只拦该题材_数据里只有内部uid不进DTO(self):
        bot = FlowBot()
        service = OwnerFeedbackService(bot)
        outcome = _apply(service, "别给我发这个题材了", "pause-topic", share=_share())
        self.assertEqual(outcome["status"], "applied")
        self.assertEqual(outcome["scope"], "topic")
        self.assertEqual(outcome["expires_at"], BASE + 7 * DAY)
        self.assertTrue(service.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 1)["veto"])
        self.assertTrue(service.share_decision({"bvid": "BV1x", "title": "木工小作", "tname": "生活"}, now=BASE + 1)["veto"])
        self.assertFalse(service.share_decision(SAME_UP_OTHER_TOPIC, now=BASE + 1)["veto"])
        self.assertFalse(service.share_decision(UNRELATED, now=BASE + 1)["veto"])

        raw = bot.files[core_config.OWNER_FEEDBACK_FILE]
        self.assertEqual(raw["feedback"][0]["owner_uid"], OWNER_UID, "内部记录只保留必要的主人uid")
        dto = service.list_feedback(now=BASE + 1)
        dumped = json.dumps(dto, ensure_ascii=False)
        self.assertNotIn("owner_uid", dumped)
        self.assertNotIn(OWNER_UID, dumped)
        self.assertNotIn("别给我发这个题材了", dumped, "DTO 不回显反馈原文")
        self.assertEqual(dto["feedback"][0]["id"], outcome["feedback_id"])
        self.assertEqual(dto["feedback"][0]["status"], "active")

    def test_暂停天数可配置_默认与自定义都生效(self):
        bot = FlowBot({"OWNER_FEEDBACK_PAUSE_DAYS": 3})
        service = OwnerFeedbackService(bot)
        outcome = _apply(service, "最近别给我推这个 UP 了", "pause-3d", share=_share())
        self.assertEqual(outcome["expires_at"], BASE + 3 * DAY)
        self.assertTrue(service.share_decision(_share(), now=BASE + 3 * DAY - 1)["veto"])
        self.assertFalse(service.share_decision(_share(), now=BASE + 3 * DAY)["veto"])

    def test_撤销立即恢复原状态_且释放该消息幂等位(self):
        bot = FlowBot()
        service = OwnerFeedbackService(bot)
        before = service.share_decision(_share(), now=BASE)
        self.assertFalse(before["veto"])
        self.assertFalse(before["boost"])
        outcome = _apply(service, "最近别给我推这个 UP 了", "pause-undo", share=_share())
        self.assertTrue(service.share_decision(_share(), now=BASE + 1)["veto"])
        undone = service.undo(outcome["feedback_id"], now=BASE + 2)
        self.assertEqual(undone["status"], "undone")
        self.assertTrue(undone["changed"])
        after = service.share_decision(_share(), now=BASE + 3)
        self.assertFalse(after["veto"])
        self.assertFalse(after["boost"])
        self.assertEqual(after, before, "撤销后行为与反馈前一致")
        again = service.undo(outcome["feedback_id"], now=BASE + 4)
        self.assertEqual(again["status"], "already_undone")
        self.assertFalse(again["changed"])
        self.assertEqual(service.undo("of_not_exist")["status"], "not_found")
        # 同一消息 id 在 undo 后可再次生效
        replay = _apply(service, "最近别给我推这个 UP 了", "pause-undo", share=_share(), now=BASE + 5)
        self.assertEqual(replay["status"], "applied")
        self.assertNotEqual(replay["feedback_id"], outcome["feedback_id"])
        self.assertTrue(service.share_decision(_share(), now=BASE + 6)["veto"])

    def test_正反馈和角色降权的撤销同样恢复(self):
        boost_svc = OwnerFeedbackService(FlowBot())
        boost = _apply(boost_svc, "以后多给我发这种", "boost-undo", share=_share())
        self.assertTrue(boost_svc.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 1)["boost"])
        boost_svc.undo(boost["feedback_id"], now=BASE + 2)
        self.assertFalse(boost_svc.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 3)["boost"])

        role_svc = OwnerFeedbackService(FlowBot())
        role = _apply(role_svc, "你最近少刷点这个吧", "role-undo", share=_share())
        self.assertEqual(len(role_svc.rank_downweights(now=BASE + 1)), 1)
        role_svc.undo(role["feedback_id"], now=BASE + 2)
        self.assertEqual(role_svc.rank_downweights(now=BASE + 3), [])

    def test_重复投递同一消息只生效一次(self):
        bot = FlowBot()
        service = OwnerFeedbackService(bot)
        first = _apply(service, "最近别给我推这个 UP 了", "dup-1", share=_share())
        self.assertEqual(first["status"], "applied")
        checkpoint = copy.deepcopy(bot.files[core_config.OWNER_FEEDBACK_FILE])
        second = _apply(service, "最近别给我推这个 UP 了", "dup-1", share=_share(), now=BASE + 5)
        self.assertEqual(second["status"], "duplicate")
        self.assertFalse(second["applied"])
        self.assertFalse(second["changed"])
        self.assertEqual(second["feedback_id"], first["feedback_id"])
        self.assertEqual(second["expires_at"], first["expires_at"])
        self.assertEqual(bot.files[core_config.OWNER_FEEDBACK_FILE], checkpoint, "重复投递不改记录")
        self.assertEqual(len(service.list_feedback(now=BASE + 6)["feedback"]), 1)
        # 不同消息 id 是另一条反馈
        other = _apply(service, "以后多给我发这种", "dup-2", share=_share(), now=BASE + 7)
        self.assertEqual(other["status"], "applied")
        self.assertNotEqual(other["feedback_id"], first["feedback_id"])

    def test_非主人和伪冒主人身份都不生效(self):
        bot = FlowBot()
        service = OwnerFeedbackService(bot)
        share = _share()
        for index, text in enumerate((
            "以后多给我发这种", "最近别给我推这个 UP 了",
            "你最近少刷点这个吧", "这条挺有意思",
        )):
            denied = service.handle_feedback(
                text=text, is_owner=False, owner_uid="8888",
                message_id=f"stranger-{index}", referenced_share=share, now=BASE,
            )
            self.assertEqual(denied["status"], "ignored")
            self.assertEqual(denied["reason"], "not_owner")
            forged = service.handle_feedback(
                text=text, is_owner=True, owner_uid="8888",
                message_id=f"forged-{index}", referenced_share=share, now=BASE,
            )
            self.assertEqual(forged["status"], "ignored", "仅 is_owner 标志不够，uid 必须匹配 OWNER_MID")
            self.assertEqual(forged["reason"], "not_owner")
        self.assertEqual(service.list_feedback(now=BASE + 1)["feedback"], [])
        self.assertEqual(service.rank_downweights(now=BASE + 1), [])
        self.assertFalse(service.share_decision(_share(), now=BASE + 1)["veto"])
        self.assertFalse(service.share_decision(_share(), now=BASE + 1)["boost"])
        self.assertNotIn(core_config.OWNER_FEEDBACK_FILE, bot.files)

    def test_无引用与指代不明返回澄清且状态不变(self):
        bot = FlowBot()
        service = OwnerFeedbackService(bot)
        for index, text in enumerate((
            "最近别给我推这个 UP 了", "别给我发这个题材了",
            "你最近少刷点这个吧", "这条挺有意思",
        )):
            outcome = service.handle_feedback(
                text=text, is_owner=True, owner_uid=OWNER_UID,
                message_id=f"noref-{index}", now=BASE,
            )
            self.assertEqual(outcome["status"], "needs_clarification", text)
            self.assertFalse(outcome["applied"])
            self.assertEqual(outcome["reason"], "missing_reference")
        self.assertNotIn(core_config.OWNER_FEEDBACK_FILE, bot.files)

        # 有分享上下文，但“这个/这种”说不清是 UP、题材还是单条：先澄清，什么都不改
        service.record_share(_share(), now=BASE)
        before = copy.deepcopy(bot.files[core_config.OWNER_FEEDBACK_FILE])
        for index, text in enumerate((
            "别给我推这个了", "别给我发这种了", "以后多给我发这个",
        )):
            outcome = _apply(service, text, f"ambiguous-{index}", share=_share(), now=BASE + 1)
            self.assertEqual(outcome["status"], "needs_clarification", text)
            self.assertEqual(outcome["reason"], "ambiguous_scope")
            self.assertIn("UP", outcome["question"])
            self.assertIn("题材", outcome["question"])
        self.assertEqual(bot.files[core_config.OWNER_FEEDBACK_FILE], before, "澄清不产生任何记录变更")

        # 澄清后给出明确范围，可以正常生效
        clear = _apply(service, "以后多给我发这个 UP", "clarified-up", share=_share(), now=BASE + 2)
        self.assertEqual(clear["status"], "applied")
        self.assertEqual(clear["scope"], "up")

    def test_反馈优先关联被引用或最近分享_而不是别的视频(self):
        bot = FlowBot()
        service = OwnerFeedbackService(bot)
        service.record_share(_share(), now=BASE)
        service.record_share(_share(
            share_id="w_other", watch_id="w_other", bvid="BV1other00002",
            title="舞蹈基础教学", up_mid="777", up_name="舞者小七", tname="舞蹈", topic="舞蹈",
        ), now=BASE + 10)
        # 引用消息里带的是较早那条木工分享的 BV → 应命中木工，而不是最近那条舞蹈
        outcome = _apply(
            service, "这条挺有意思", "quoted-ref",
            quoted_text="她分享的视频 https://www.bilibili.com/video/BV1wood00001", now=BASE + 20,
        )
        self.assertEqual(outcome["status"], "applied")
        self.assertEqual(outcome["target"]["bvid"], "BV1wood00001")
        self.assertEqual(outcome["target"]["tname"], "手工")
        # 没有引用时退到最近一次分享（舞蹈）
        latest = _apply(service, "这条挺有意思", "latest-ref", now=BASE + 30)
        self.assertEqual(latest["status"], "applied")
        self.assertEqual(latest["target"]["bvid"], "BV1other00002")
        # 超出有效窗口的最近分享不再冒充“这个”
        expired = _apply(service, "这条挺有意思", "old-ref", now=BASE + 10 + 3 * DAY)
        self.assertEqual(expired["status"], "needs_clarification")


class IdentityAndWiringTests(unittest.TestCase):
    def test_QQ入口只处理主人本人_群友即使管理员也不生效(self):
        bot = FlowBot({"OWNER_QQ_UMO": f"aiocqhttp:FriendMessage:{OWNER_QQ}"})
        service = OwnerFeedbackService(bot)
        service.record_share(_share(), now=BASE)

        owner_event = _QQEvent("最近别给我推这个 UP 了", sender=OWNER_QQ, message_id="owner-1", admin=True)
        self.assertEqual(owner_identity_from_qq_event(bot, owner_event), (True, OWNER_UID))
        note = observe_owner_feedback_event(bot, owner_event, now=BASE)
        self.assertIn("已经生效", note)
        self.assertIn("截止", note)
        self.assertIn("撤销", note)
        active = service.list_feedback(now=BASE + 1)
        self.assertEqual(active["active_count"], 1)
        self.assertEqual(active["feedback"][0]["kind"], "share_pause")
        self.assertFalse(service.share_decision(_share(), now=BASE + 1)["boost"])
        self.assertTrue(service.share_decision(_share(), now=BASE + 1)["veto"])

        # 同一条消息重复投递：只生效一次，不再重复确认生效
        duplicate_note = observe_owner_feedback_event(bot, owner_event, now=BASE + 2)
        self.assertIn("已经处理过", duplicate_note)
        state = service.list_feedback(now=BASE + 3)
        self.assertEqual(state["total"], 1)
        self.assertEqual(state["active_count"], 1)

        # 群友/其他 QQ：即便被适配器标成管理员，也不是主人账号
        for index, (sender, admin) in enumerate((("99999", False), ("99999", True), ("12345", False))):
            stranger = _QQEvent(
                "别给我发这个题材了", sender=sender, message_id=f"stranger-qq-{index}",
                admin=admin, origin=f"aiocqhttp:FriendMessage:{sender}",
            )
            is_owner, _uid = owner_identity_from_qq_event(bot, stranger)
            self.assertFalse(is_owner, f"sender={sender} admin={admin}")
            self.assertEqual(observe_owner_feedback_event(bot, stranger, now=BASE + 4), "")
        self.assertEqual(service.list_feedback(now=BASE + 5)["total"], 1)

        # 撤销后同一事件重新投递可以再次生效
        feedback_id = state["feedback"][0]["id"]
        self.assertEqual(service.undo(feedback_id, now=BASE + 6)["status"], "undone")
        applied_again = observe_owner_feedback_event(bot, owner_event, now=BASE + 7)
        self.assertIn("已经生效", applied_again)
        latest = service.list_feedback(now=BASE + 8)
        self.assertEqual(latest["active_count"], 1)
        active_items = [item for item in latest["feedback"] if item["active"]]
        self.assertEqual(len(active_items), 1)
        self.assertNotEqual(active_items[0]["id"], feedback_id)

    def test_QQ入口也认绑定到OWNER_MID的主人QQ(self):
        bot = FlowBot()
        bot.files[core_config.BINDING_FILE] = {"54321": OWNER_UID}
        event = _QQEvent("你最近少刷点这个吧", sender="54321", message_id="bound-1", admin=True,
                         origin="aiocqhttp:FriendMessage:54321")
        self.assertEqual(owner_identity_from_qq_event(bot, event), (True, OWNER_UID))
        note = observe_owner_feedback_event(bot, event, now=BASE)
        self.assertIn("指代还不明确", note, "没有分享上下文时只澄清，不应冒充已生效")
        self.assertNotIn("程序已写入记录", note)
        self.assertEqual(OwnerFeedbackService(bot).list_feedback(now=BASE)["total"], 0)
        # 先记录一条她发给主人的分享，再说仍可生效
        OwnerFeedbackService(bot).record_share(_share(), now=BASE)
        note2 = observe_owner_feedback_event(bot, event, now=BASE + 1)
        self.assertIn("已经生效", note2)
        self.assertEqual(len(OwnerFeedbackService(bot).rank_downweights(now=BASE + 2)), 1)

    def test_从真实QQ消息到分享暂停和撤销的闭环(self):
        bot = FlowBot({"OWNER_QQ_UMO": f"aiocqhttp:FriendMessage:{OWNER_QQ}"})
        service = OwnerFeedbackService(bot)
        service.record_share(_share(), now=BASE)
        event = _QQEvent("别给我发这个题材了", sender=OWNER_QQ, message_id="qq-close-1", admin=True)
        observe_owner_feedback_event(bot, event, now=BASE)
        self.assertTrue(service.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 1)["veto"])
        state = service.list_feedback(now=BASE + 1)
        undone = service.undo(state["feedback"][0]["id"], now=BASE + 2)
        self.assertEqual(undone["status"], "undone")
        self.assertFalse(service.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 3)["veto"])


class PersistenceTests(unittest.TestCase):
    def test_持久化重载后暂停仍生效_撤销也持久化(self):
        with tempfile.TemporaryDirectory(prefix="bili-c1-fb-") as tmp:
            path = os.path.join(tmp, "owner_feedback.json")
            first = OwnerFeedbackService(_DiskPlugin(), path=path)
            outcome = _apply(first, "最近别给我推这个 UP 了", "persist-1", share=_share())
            self.assertEqual(outcome["status"], "applied")
            self.assertTrue(os.path.exists(path))

            second = OwnerFeedbackService(_DiskPlugin(), path=path)
            self.assertTrue(second.share_decision(_share(), now=BASE + 1)["veto"])
            self.assertFalse(second.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 1)["veto"])
            listed = second.list_feedback(now=BASE + 1)
            self.assertEqual(listed["total"], 1)
            self.assertEqual(listed["feedback"][0]["id"], outcome["feedback_id"])
            self.assertNotIn("owner_uid", json.dumps(listed, ensure_ascii=False))

            self.assertEqual(second.undo(outcome["feedback_id"], now=BASE + 2)["status"], "undone")
            third = OwnerFeedbackService(_DiskPlugin(), path=path)
            self.assertFalse(third.share_decision(_share(), now=BASE + 3)["veto"])
            self.assertEqual(third.list_feedback(now=BASE + 3)["feedback"][0]["status"], "undone")

    def test_角色降权也能持久化并在到期后消失(self):
        with tempfile.TemporaryDirectory(prefix="bili-c1-fb-") as tmp:
            path = os.path.join(tmp, "owner_feedback.json")
            first = OwnerFeedbackService(_DiskPlugin(), path=path)
            outcome = _apply(first, "你最近少刷点这个吧", "persist-role", share=_share())
            self.assertEqual(outcome["status"], "applied")
            second = OwnerFeedbackService(_DiskPlugin(), path=path)
            self.assertEqual(len(second.rank_downweights(now=BASE + 10)), 1)
            self.assertEqual(second.rank_downweights(now=BASE + 8 * DAY), [])

    def test_坏JSON不崩溃_按空状态处理并能重新写入(self):
        with tempfile.TemporaryDirectory(prefix="bili-c1-fb-") as tmp:
            path = os.path.join(tmp, "owner_feedback.json")
            Path(path).write_text("{ this is not valid json", encoding="utf-8")
            service = OwnerFeedbackService(_DiskPlugin(), path=path)
            listed = service.list_feedback(now=BASE)
            self.assertEqual(listed["feedback"], [])
            self.assertEqual(service.rank_downweights(now=BASE), [])
            self.assertFalse(service.share_decision(_share(), now=BASE)["veto"])
            outcome = _apply(service, "以后多给我发这种", "after-corrupt", share=_share())
            self.assertEqual(outcome["status"], "applied")
            reloaded = OwnerFeedbackService(_DiskPlugin(), path=path)
            self.assertTrue(reloaded.share_decision(SAME_TOPIC_OTHER_UP, now=BASE + 1)["boost"])
            # 坏文件按 UtilsMixin 既有约定留档
            self.assertTrue(any(name.startswith("owner_feedback.json.corrupt-") for name in os.listdir(tmp)))

    def test_结构异常的JSON也不崩溃(self):
        with tempfile.TemporaryDirectory(prefix="bili-c1-fb-") as tmp:
            path = os.path.join(tmp, "owner_feedback.json")
            Path(path).write_text(json.dumps({
                "feedback": [None, "bad", {"no_id": True}],
                "receipts": [], "shares": {"bad": True},
            }), encoding="utf-8")
            service = OwnerFeedbackService(_DiskPlugin(), path=path)
            self.assertEqual(service.list_feedback(now=BASE)["feedback"], [])
            self.assertEqual(service.rank_downweights(now=BASE), [])
            self.assertFalse(service.share_decision(_share(), now=BASE)["veto"])


class RankAndTasteIsolationTests(unittest.TestCase):
    def _bot(self, *, files=None):
        class _RankBot(FlowBot):
            def _get_taste_tids(self):
                return [161]  # 手工

        lifecycle = {"current": [{
            "signal_type": "theme", "value": "木工", "polarity": "like",
            "stage": "stable", "score": 0.9, "evidence_count": 6, "active_weeks": 4,
        }]}
        base_files = {core_config.PREFERENCE_STATE_FILE: lifecycle}
        base_files.update(files or {})
        return _RankBot(files=base_files)

    @staticmethod
    def _order(bot):
        items = [
            {"bvid": "BVA", "title": "木工榫卯抽屉制作", "up_name": "工匠阿木", "up_mid": "555", "tname": "手工"},
            {"bvid": "BVB", "title": "街舞基础教学", "up_name": "舞者小七", "up_mid": "777", "tname": "舞蹈"},
        ]
        ranked = rank_candidates({"pool": copy.deepcopy(items)}, build_index(bot), exploration_ratio=0.0)
        return [(item["bvid"], item.get("_rank_reason", "")) for item in ranked["pool"]]

    def test_少刷点这个_角色选片临时降权_长期口味不丢_到期和撤销恢复(self):
        bot = self._bot()
        before_files = copy.deepcopy(bot.files[core_config.PREFERENCE_STATE_FILE])
        before_lifecycle = copy.deepcopy(bot._lifecycle_preference_items())
        before_order = self._order(bot)
        self.assertEqual([item[0] for item in before_order], ["BVA", "BVB"])
        service = OwnerFeedbackService(bot)
        outcome = _apply(service, "你最近少刷点这个吧", "role-rank", share=_share())
        self.assertEqual(outcome["status"], "applied")
        self.assertEqual(outcome["kind"], "role_downweight")
        self.assertEqual(outcome["category"], "role_selection")
        self.assertEqual(outcome["expires_at"], BASE + 7 * DAY)
        self.assertIn("长期口味", outcome["confirmation"])
        self.assertIn("撤销", outcome["confirmation"])
        self.assertIn("自动恢复", outcome["confirmation"])

        with patch("core.owner_feedback.time.time", return_value=BASE + 10):
            index = build_index(bot)
            self.assertEqual(len(index["owner_downweights"]), 1)
            self.assertEqual(index["owner_downweights"][0]["polarity"], "fatigue")
            self.assertEqual(index["owner_downweights"][0]["penalty"], OWNER_DOWNWEIGHT_PENALTY)
            self.assertEqual(self._order(bot), [
                ("BVB", ""),
                ("BVA", "分区:手工、少刷:木工"),
            ], "被点名的题材排到后面")
            down = score_video(
                {"title": "木工榫卯抽屉制作", "up_name": "工匠阿木", "tname": "手工"}, index
            )
            self.assertAlmostEqual(down[0], 0.35 - OWNER_DOWNWEIGHT_PENALTY, places=6)

            # 她的长期口味、兴趣画像与评分依据没有丢，也没有写进 PreferenceStore 的偏好状态
            self.assertEqual(bot.files[core_config.PREFERENCE_STATE_FILE], before_files)
            self.assertEqual(bot._lifecycle_preference_items(), before_lifecycle)
            self.assertIsNone(bot.files.get(core_config.TASTE_PROFILE_FILE))
            self.assertFalse(any(
                item.get("polarity") == "dislike"
                for item in bot.files[core_config.PREFERENCE_STATE_FILE].get("current", [])
            ))

        # 撤销：排序立刻回到反馈前
        service.undo(outcome["feedback_id"], now=BASE + 20)
        with patch("core.owner_feedback.time.time", return_value=BASE + 30):
            self.assertEqual(build_index(bot)["owner_downweights"], [])
            self.assertEqual(self._order(bot), before_order)
        self.assertEqual(bot.files[core_config.PREFERENCE_STATE_FILE], before_files)

        # 再次设置，到期自动恢复（不依赖撤销）
        again = _apply(service, "你最近少刷点这个吧", "role-rank-2", share=_share(), now=BASE + 40)
        self.assertEqual(again["status"], "applied")
        expires = again["expires_at"]
        with patch("core.owner_feedback.time.time", return_value=expires - 1):
            self.assertEqual(self._order(bot)[0][0], "BVB")
        with patch("core.owner_feedback.time.time", return_value=expires + 1):
            self.assertEqual(build_index(bot)["owner_downweights"], [])
            self.assertEqual(self._order(bot), before_order)
        self.assertEqual(bot._lifecycle_preference_items(), before_lifecycle)
        self.assertEqual(bot.files[core_config.PREFERENCE_STATE_FILE], before_files)

    def test_角色降权天数可配置(self):
        bot = self._bot()
        bot.config["OWNER_FEEDBACK_ROLE_DAYS"] = 2
        service = OwnerFeedbackService(bot)
        outcome = _apply(service, "你最近少刷点这个吧", "role-2d", share=_share())
        self.assertEqual(outcome["expires_at"], BASE + 2 * DAY)
        with patch("core.owner_feedback.time.time", return_value=BASE + 2 * DAY):
            self.assertEqual(build_index(bot)["owner_downweights"], [])

    def test_只降权被点名的题材_其他题材不受影响(self):
        bot = self._bot()
        service = OwnerFeedbackService(bot)
        _apply(service, "你最近少刷点这个吧", "role-scope", share=_share())
        with patch("core.owner_feedback.time.time", return_value=BASE + 10):
            index = build_index(bot)
            other = score_video({"title": "街舞基础教学", "up_name": "舞者小七", "tname": "舞蹈"}, index)
            self.assertEqual(other, (0.0, ""))
            wood = score_video({"title": "木工榫卯抽屉制作", "up_name": "工匠阿木", "tname": "手工"}, index)
            self.assertIn("少刷", wood[1])


class ShareDeliveryGateTests(unittest.IsolatedAsyncioTestCase):
    CFG = {
        "PROACTIVE_FOLLOW_UIDS": ["555"],
        "RECOMMEND_OWNER_DELIVERY": "qq_private",
        "RECOMMEND_OWNER_MIN_GAP_MINUTES": 0,
        "PROACTIVE_COMMENT_DAILY_LIMIT": 2,
        "RECOMMEND_OWNER_DAILY_LIMIT": 3,
        "RECOMMEND_OWNER_MIN_SCORE": 7,
    }

    def _evaluation(self, **overrides):
        data = {
            "score": 8.5, "score_reason": "好", "mood": "开心", "review": "不错",
            "comment": "短评", "want_follow": False, "recommend_owner": True,
            "recommend_reason": "榫卯机关巧妙", "partition": "手工",
            "preference_signals": [], "search_keywords": [],
        }
        data.update(overrides)
        return data

    async def _run_flow(self, config_overrides=None, evaluation_overrides=None):
        config = dict(self.CFG)
        config.update(config_overrides or {})
        env = await _BudgetEnv.create({
            "PROACTIVE_COMMENT_DAILY_LIMIT": config.get("PROACTIVE_COMMENT_DAILY_LIMIT", 2),
            "RECOMMEND_OWNER_DAILY_LIMIT": config.get("RECOMMEND_OWNER_DAILY_LIMIT", 3),
        })
        bot = FlowBot(config, evaluation=self._evaluation(**(evaluation_overrides or {})))
        bot.layered_runtime = env.layered
        bot.event_runtime = env.runtime
        return bot, env

    async def _finish(self, env, bot):
        with patch_fast_random(), patch_archive_dir(tempfile.mkdtemp(prefix="bili-c1-fb-arc-")):
            return await bot.run_normal()

    async def test_暂停的UP不被放行_其他UP正常(self):
        bot, env = await self._run_flow()
        try:
            service = OwnerFeedbackService(bot)
            outcome = _apply(service, "最近别给我推这个 UP 了", "flow-pause-up", share=_share())
            self.assertEqual(outcome["status"], "applied")
            paused_video = {"bvid": "BV1test00001", "title": "木工抽屉制作", "up_mid": "555", "up_name": "工匠", "tname": "手工"}
            evaluation = self._evaluation()
            self.assertFalse(bot._can_recommend_owner(evaluation, 8.5, 0, video=paused_video))
            other_up = {"bvid": "BV1test00002", "title": "木工另一作", "up_mid": "556", "up_name": "另一工匠", "tname": "手工"}
            self.assertTrue(bot._can_recommend_owner(evaluation, 8.5, 0, video=other_up))
            reason = await self._finish(env, bot)
            self.assertEqual(reason, "")
            self.assertEqual(bot.writes_named("qq_recommend"), [], "暂停的 UP 不给主人发推荐")
            self.assertEqual(bot.writes_named("private_message"), [])
            # 她仍然正常看、评分和互动
            entries = bot.watch_entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["score"], 8.5)
            self.assertIn("👍点赞", entries[0]["actions"])
            self.assertIn("💬评论", entries[0]["actions"])
            self.assertNotIn("💬QQ推荐给主人", entries[0]["actions"])
        finally:
            if env.runtime is not None and getattr(env, "_tmp", None) is not None:
                try:
                    await env.close()
                except Exception:
                    pass

    async def test_暂停的题材不被放行_她仍能形成自己的兴趣(self):
        bot, env = await self._run_flow()
        try:
            service = OwnerFeedbackService(bot)
            outcome = _apply(service, "别给我发这个题材了", "flow-pause-topic", share=_share())
            self.assertEqual(outcome["status"], "applied")
            same_topic = {"bvid": "BV1test00001", "title": "木工抽屉制作", "up_mid": "555", "up_name": "工匠", "tname": "手工"}
            other_topic = {"bvid": "BV1test00003", "title": "街舞教学", "up_mid": "777", "up_name": "舞者", "tname": "舞蹈"}
            evaluation = self._evaluation()
            self.assertFalse(bot._can_recommend_owner(evaluation, 8.5, 0, video=same_topic))
            self.assertTrue(bot._can_recommend_owner(evaluation, 8.5, 0, video=other_topic))
            reason = await self._finish(env, bot)
            self.assertEqual(reason, "")
            self.assertEqual(bot.writes_named("qq_recommend"), [])
            entries = bot.watch_entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["score"], 8.5)
            self.assertIn("👍点赞", entries[0]["actions"])
            self.assertNotIn("💬QQ推荐给主人", entries[0]["actions"])
        finally:
            try:
                await env.close()
            except Exception:
                pass

        # 她自己对同一题材的观看评分仍照常形成长期兴趣，不因主人拒收而被抹掉或写成 dislike
        db = Database(":memory:")
        await db.open()
        try:
            store = PreferenceStore(db)
            at = BASE
            for weeks in (28, 21, 14, 7):
                await store.record_video_signals(
                    source_ref=f"her-watch-{weeks}",
                    occurred_at=at - weeks * DAY,
                    signals=[{"type": "theme", "value": "木工", "polarity": "like", "strength": 1}],
                )
            result = await store.refresh(at=at)
            current = result["current"]
            self.assertEqual(len(current), 1)
            self.assertEqual(current[0]["value"], "木工")
            self.assertEqual(current[0]["polarity"], "like")
            self.assertEqual(current[0]["stage"], "stable")
        finally:
            await db.close()

    async def test_正反馈让给主人分享更积极_但不越过分数日限与公开写出规则(self):
        # 同样 8.5 分但模型没有主动推荐；主人说过“以后多给我发这个 UP”后仍愿意分享
        bot, env = await self._run_flow(evaluation_overrides={"recommend_owner": False, "recommend_reason": ""})
        try:
            service = OwnerFeedbackService(bot)
            outcome = _apply(service, "以后多给我发这个 UP", "flow-boost", share=_share())
            self.assertEqual(outcome["status"], "applied")
            video = {"bvid": "BV1test00001", "title": "木工抽屉制作", "up_mid": "555", "up_name": "工匠", "tname": "手工"}
            evaluation = self._evaluation(recommend_owner=False, recommend_reason="")
            self.assertTrue(bot._can_recommend_owner(evaluation, 8.5, 0, video=video))
            # 不越过最低分、每日额度、投递开关
            self.assertFalse(bot._can_recommend_owner(evaluation, 6.5, 0, video=video))
            self.assertFalse(bot._can_recommend_owner(evaluation, 8.5, 3, video=video))
            bot.config["ENABLE_OWNER_RECOMMEND"] = False
            self.assertFalse(bot._can_recommend_owner(evaluation, 8.5, 0, video=video))
            bot.config["ENABLE_OWNER_RECOMMEND"] = True
            # 不同 UP 不享受这次正反馈
            other = {"bvid": "BV1test00004", "title": "别的视频", "up_mid": "999", "up_name": "别人", "tname": "生活"}
            self.assertFalse(bot._can_recommend_owner(evaluation, 8.5, 0, video=other))
            reason = await self._finish(env, bot)
            self.assertEqual(reason, "")
            self.assertEqual(len(bot.writes_named("qq_recommend")), 1, "正反馈后愿意给主人分享这一条")
            entries = bot.watch_entries()
            self.assertEqual(entries[0]["score"], 8.5, "评分本身不被正反馈改写")
        finally:
            try:
                await env.close()
            except Exception:
                pass

    async def test_正反馈也不能绕过公开写出额度为0(self):
        bot, env = await self._run_flow(
            {"RECOMMEND_OWNER_DELIVERY": "comment", "PROACTIVE_COMMENT_DAILY_LIMIT": 0},
            {"recommend_owner": False, "recommend_reason": ""},
        )
        try:
            service = OwnerFeedbackService(bot)
            _apply(service, "以后多给我发这个 UP", "flow-boost-public", share=_share())
            reason = await self._finish(env, bot)
            self.assertEqual(reason, "")
            self.assertEqual(bot.writes_named("comment"), [], "公开写额度 0 时正反馈不能越权发评论或 @")
            entries = bot.watch_entries()
            self.assertEqual(entries[0]["actions"], ["👍点赞", "⭐收藏"])
        finally:
            try:
                await env.close()
            except Exception:
                pass

    async def test_暂停优先于正反馈(self):
        bot, env = await self._run_flow()
        try:
            service = OwnerFeedbackService(bot)
            _apply(service, "以后多给我发这个 UP", "both-boost", share=_share(), now=BASE)
            _apply(service, "最近别给我推这个 UP 了", "both-pause", share=_share(), now=BASE + 1)
            with patch("core.owner_feedback.time.time", return_value=BASE + 2):
                decision = service.share_decision(_share(), now=BASE + 2)
                self.assertTrue(decision["veto"])
                self.assertFalse(decision["boost"])
                evaluation = self._evaluation()
                video = {"bvid": "BV1test00001", "title": "木工抽屉制作", "up_mid": "555", "up_name": "工匠", "tname": "手工"}
                self.assertFalse(bot._can_recommend_owner(evaluation, 8.5, 0, video=video))
        finally:
            try:
                await env.close()
            except Exception:
                pass

    async def test_成功分享后留下可被反馈引用的记录(self):
        bot, env = await self._run_flow()
        try:
            reason = await self._finish(env, bot)
            self.assertEqual(reason, "")
            self.assertEqual(len(bot.writes_named("qq_recommend")), 1)
            service = OwnerFeedbackService(bot)
            current = time.time()
            latest = service.latest_share(now=current + 1)
            self.assertIsNotNone(latest, "发给主人的分享要留下 share/watch 记录供反馈关联")
            self.assertEqual(latest["bvid"], "BV1test00001")
            self.assertEqual(latest["up_mid"], "555")
            self.assertEqual(latest["tname"], "手工")
            self.assertTrue(latest["watch_id"])
            entry = bot.watch_entries()[0]
            self.assertEqual(latest["watch_id"], entry["watch_id"])
            # 主人针对这条分享说“这条挺有意思”→ 只记到这一条
            outcome = _apply(service, "这条挺有意思", "after-real-share", now=current + 2)
            self.assertEqual(outcome["status"], "applied")
            self.assertEqual(outcome["target"]["bvid"], "BV1test00001")
            self.assertEqual(outcome["kind"], "video_like")
        finally:
            try:
                await env.close()
            except Exception:
                pass


class PrivateMessageWiringTests(unittest.IsolatedAsyncioTestCase):
    class _PrivateOwnerBot(PrivateMessageMixin):
        def __init__(self, config=None, files=None):
            self.config = {"OWNER_MID": OWNER_UID, "DEDE_USER_ID": "10001", **(config or {})}
            self.files = copy.deepcopy(files or {})
            self.event_runtime = EventRuntime()
            self.sent = []

        def _load_json(self, path, default=None):
            return copy.deepcopy(self.files.get(str(path), default))

        def _save_json(self, path, value):
            self.files[str(path)] = copy.deepcopy(value)

        def _private_runtime_event(self, message):
            return InboundEvent(
                source="private",
                event_id=str(message.get("msg_key") or ""),
                actor_id=str(message.get("sender_uid") or ""),
                actor_name=str(message.get("username") or ""),
                content=str(message.get("content") or ""),
                target_id=str(message.get("sender_uid") or ""),
                metadata={"content_type": "text"},
            )

        def _private_sender_blocked(self, mid):
            return False

        def _is_owner(self, mid):
            return str(mid).strip() == OWNER_UID

        async def _send_bili_private_message(self, receiver_mid, text):
            self.sent.append((str(receiver_mid), str(text)))
            return WriteResult.success(code=0)

    async def test_主人B站私信反馈确定性确认_重复投递不重复生效(self):
        from types import SimpleNamespace

        bot = self._PrivateOwnerBot()
        OwnerFeedbackService(bot).record_share(_share())
        message = {
            "sender_uid": OWNER_UID, "username": "主人", "content": "别给我发这个题材了",
            "msg_key": "pm-feedback-1", "content_type": "text", "retry_count": 0,
        }
        with patch(
            "core.private_messages.assess_private_message",
            return_value=SimpleNamespace(should_block=False, reason=""),
        ):
            handled = await bot._handle_private_message(message, None)
        self.assertTrue(handled)
        self.assertEqual(len(bot.sent), 1)
        receiver, reply = bot.sent[0]
        self.assertEqual(receiver, OWNER_UID)
        self.assertIn("暂停", reply)
        self.assertIn("题材", reply)
        self.assertIn("撤销", reply)
        self.assertIn("/bili反馈 撤销", reply)
        service = OwnerFeedbackService(bot)
        self.assertTrue(service.share_decision(SAME_TOPIC_OTHER_UP)["veto"])
        self.assertFalse(service.share_decision(SAME_UP_OTHER_TOPIC)["veto"])

        # 平台重投同一 msg_key（新进程/新事件运行时）：只回复已处理过，不新增记录
        bot2 = self._PrivateOwnerBot(files=bot.files)
        with patch(
            "core.private_messages.assess_private_message",
            return_value=SimpleNamespace(should_block=False, reason=""),
        ):
            handled2 = await bot2._handle_private_message(message, None)
        self.assertTrue(handled2)
        self.assertEqual(len(bot2.sent), 1)
        self.assertIn("已经处理过", bot2.sent[0][1])
        self.assertEqual(OwnerFeedbackService(bot2).list_feedback()["total"], 1)


class CepShareGateTests(unittest.IsolatedAsyncioTestCase):
    class _FakeClient:
        def __init__(self):
            self.published = []
            self.records = []

        def _clock(self):
            return BASE

        def f1_enabled(self):
            return True

        async def publish_watch_recommendation(self, candidate):
            self.published.append(candidate)

        async def record_video_watch(self, fact):
            self.records.append(fact)

    async def test_陪伴候选提交也尊重主人暂停_观看事实不受影响(self):
        client = self._FakeClient()
        gate = {"veto": True}

        class _Plugin:
            def _owner_share_gate(self, video, *, evaluation=None, watch_id=""):
                self.seen = (video, evaluation, watch_id)
                return dict(gate)

        plugin = _Plugin()
        kwargs = dict(
            watch_item={"bvid": "BV1test00001", "watch_id": "w_cep", "up_mid": "555", "up_name": "工匠", "tname": "手工"},
            evaluation={"partition": "手工", "recommend_owner": True, "recommend_reason": "榫卯机关巧妙"},
            score=8.5, review="不错", content_summary="内容", title="木工抽屉制作",
            bvid="BV1test00001", basis="video_media", partial=False,
        )
        with patch.object(cep_glue, "get_cep_client", return_value=client), \
                patch.object(cep_glue, "config_bool", return_value=True), \
                patch.object(cep_glue, "watch_recommendable", return_value=True), \
                patch.object(cep_glue, "_legacy_recommended", return_value=False), \
                patch.object(cep_glue, "build_watch_candidate", return_value={"signal_id": "s"}), \
                patch.object(cep_glue, "build_watch_fact", return_value={"fact": "f"}):
            await cep_glue.after_watch(plugin, **kwargs)
            self.assertEqual(client.published, [], "暂停时不能把给主人的推荐候选交给陪伴插件")
            self.assertEqual(len(client.records), 1, "她自己的观看事实仍照常记录")
            self.assertEqual(plugin.seen[0]["up_mid"], "555")
            self.assertEqual(plugin.seen[0]["tname"], "手工")
            self.assertEqual(plugin.seen[2], "w_cep")
            gate["veto"] = False
            await cep_glue.after_watch(plugin, **kwargs)
            self.assertEqual(len(client.published), 1, "未暂停时保持原有提交行为")


if __name__ == "__main__":
    unittest.main()
