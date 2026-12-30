"""B5 检索、永久去重与历史回归。

覆盖三块：
1. 向量检索：math.sumprod（3.10/3.11 有纯 Python 回退）+ heapq.nlargest + 候选模长缓存；
   新旧 top-K/阈值/稳定排序/可见范围语义等价；零向量、维度不一致、阈值边界、删除、跨用户隔离。
2. 永久去重：seen_videos 独立同步状态与 JSON 回退（断库写后重启不重看、pending 幂等补写）、
   普通/特关热路径轻量缓存不再每轮读五源、单条 contains / 批量 IN 查询。
3. 历史：24 个月 / 1 万条，翻页只读变化月档；主文件追加只读主文件；归档更新只读该月；
   WebUI 列表/详情接口兼容且复用缓存。
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from test_webui_interest import _install_astrbot_stub as _install_webui_stub  # noqa: E402

_install_webui_stub()

import core.memory as memory_module  # noqa: E402
import core.vision as vision_module  # noqa: E402
from core import watch_log  # noqa: E402
from core.layered_runtime import LayeredRuntime  # noqa: E402
from core.memory import MemoryMixin  # noqa: E402
from core.vision import VisionMixin  # noqa: E402


class MemoryProbe(MemoryMixin, VisionMixin):
    """真实 MemoryMixin/VisionMixin；JSON 落盘重定向到临时目录（按 basename 映射）。"""

    def __init__(self, directory, layered=None):
        self.config = {}
        self._memory = []
        self.directory = Path(directory)
        self.layered_runtime = layered
        self.embedding = [1.0, 0.0, 0.0, 0.0]
        self.embed_calls = 0

    async def _get_embedding(self, text):
        self.embed_calls += 1
        return list(self.embedding)

    def _load_json(self, path, default=None):
        file_path = self.directory / os.path.basename(str(path))
        try:
            return json.loads(file_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return copy.deepcopy(default)

    def _save_json(self, path, value):
        file_path = self.directory / os.path.basename(str(path))
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _ref_cosine(left, right):
    """旧实现（逐元素生成器求和）的独立参考。"""
    if len(left) != len(right):
        return 0
    dot = sum(x * y for x, y in zip(left, right))
    na = math.sqrt(sum(x * x for x in left))
    nb = math.sqrt(sum(x * x for x in right))
    return dot / (na * nb) if na and nb else 0


def _old_rank(query, candidates, limit, weight):
    scored = [
        (_ref_cosine(query, record["embedding"]) * weight(record), record)
        for record in candidates
    ]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[:limit]


def _chat(rpid, embedding, text, *, user_id="u1", scope="bili_comment"):
    return {
        "rpid": rpid, "memory_type": "chat", "source": "bilibili", "scope": scope,
        "user_id": user_id, "text": text, "time": "2026-10-01 10:00",
        "level": "today", "importance": 5, "embedding": list(embedding),
    }


def _faded_video(rpid, embedding, text):
    return {
        "rpid": rpid, "memory_type": "video", "source": "proactive_watch",
        "scope": "proactive", "user_id": "self", "text": text,
        "time": "2026-01-01 10:00", "analysis_basis": "video_media",
        "content_analyzed": True, "content_summary": text,
        "video_memory_stage": "faded", "embedding": list(embedding),
    }


class VectorRetrievalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-b5-vector-")
        self.bot = MemoryProbe(self._tmp.name)
        self.query = [1.0, 0.0, 0.0, 0.0]
        self.bot.embedding = list(self.query)
        self.bot._memory = [
            _chat("r1", [1.0, 0.0, 0.0, 0.0], "满分记忆"),
            _chat("r2", [0.6, 0.8, 0.0, 0.0], "阈值0.6记忆"),
            _chat("r3", [0.5, 0.5, 0.5, 0.5], "阈值0.5记忆"),
            _chat("r4", [0.4, math.sqrt(1 - 0.16), 0.0, 0.0], "低于0.5记忆"),
            _chat("rzero", [0.0, 0.0, 0.0, 0.0], "零向量记忆"),
            _chat("rdim", [1.0, 0.0, 0.0], "维度不同记忆"),
            _chat("rneg", [-1.0, 0.0, 0.0, 0.0], "反向记忆"),
            _faded_video("r8", [1.0, 0.0, 0.0, 0.0], "衰减加权视频记忆"),
        ]

    async def asyncTearDown(self):
        self._tmp.cleanup()

    def test_sumprod可用且旧解释器有纯Python回退(self):
        self.assertEqual(vision_module._sumprod([1, 2, 3], [4, 5, 6]), 32)
        self.assertEqual(memory_module._sumprod([1, 2, 3], [4, 5, 6]), 32)
        self.assertEqual(vision_module._dot([1, 2, 3], [4, 5, 6]), 32)
        self.assertEqual(memory_module._dot([1, 2, 3], [4, 5, 6]), 32)
        if sys.version_info >= (3, 12):
            self.assertTrue(hasattr(math, "sumprod"))
            self.assertIs(vision_module._sumprod, math.sumprod)
            self.assertIs(memory_module._sumprod, math.sumprod)

    def test_余弦相似度边界_零向量维度不一致正交反向相同(self):
        cosine = self.bot._cosine_similarity
        self.assertEqual(cosine([1.0, 0.0], [0.0, 0.0]), 0)
        self.assertEqual(cosine([0.0, 0.0], [0.0, 0.0]), 0)
        self.assertEqual(cosine([1.0, 2.0], [1.0, 2.0, 3.0]), 0)
        self.assertEqual(cosine([1.0, 0.0], [0.0, 1.0]), 0.0)
        self.assertAlmostEqual(cosine([3.0, 4.0], [3.0, 4.0]), 1.0)
        self.assertAlmostEqual(cosine([1.0, 0.0], [-1.0, 0.0]), -1.0)
        for left, right in (([0.3, -0.7, 1.2], [0.9, 0.1, -0.4]), ([1.0], [-2.0])):
            self.assertAlmostEqual(
                cosine(left, right), _ref_cosine(left, right), places=12
            )

    async def test_新旧topK与阈值逐项等价_含加权并列零向量维度不一致(self):
        bot = self.bot
        query = self.query
        weight = bot._memory_recall_weight
        self.assertEqual(weight(bot._memory[7]), 0.52, "陈旧视频记忆按 0.52 加权")

        # 1) 底层排名与旧 sorted(...)[:limit] 稳定排序一致（limit 20 含负分/零分/维度不一致）。
        expected_all = _old_rank(query, bot._memory, 20, weight)
        actual_all = bot._rank_semantic_candidates(query, bot._memory, 20)
        self.assertEqual(
            [m["rpid"] for _, m in actual_all], [m["rpid"] for _, m in expected_all]
        )
        for (score, _), (old_score, _) in zip(actual_all, expected_all):
            self.assertAlmostEqual(score, old_score, places=12)
        self.assertEqual(
            [m["rpid"] for _, m in actual_all[:3]], ["r1", "r2", "r8"],
            "加权后 0.52 的陈旧视频排在 0.6 与 0.5 之间",
        )
        # 零向量与维度不一致都是 0 分且保持原顺序；负分最后。
        self.assertEqual(
            [m["rpid"] for _, m in actual_all[-3:]], ["rzero", "rdim", "rneg"]
        )

        # 2) _search_memories_raw：严格大于阈值；0.6 边界、0.5 边界都排除。
        expected_raw = [
            (s, m) for s, m in _old_rank(query, bot._memory, 20, weight) if s > 0.5
        ]
        raw = await bot._search_memories_raw(
            "查询", limit=20, score_threshold=0.5, reader_scope="admin"
        )
        self.assertEqual([m["rpid"] for _, m in raw], ["r1", "r2", "r8"])
        self.assertEqual([m["rpid"] for _, m in raw], [m["rpid"] for _, m in expected_raw])
        for (score, _), (old_score, _) in zip(raw, expected_raw):
            self.assertAlmostEqual(score, old_score, places=12)
        raw_boundary = await bot._search_memories_raw(
            "查询", limit=20, score_threshold=0.6, reader_scope="admin"
        )
        self.assertEqual([m["rpid"] for _, m in raw_boundary], ["r1"], "0.6 严格大于，恰好 0.6 排除")
        raw_negative = await bot._search_memories_raw(
            "查询", limit=5, score_threshold=-1, reader_scope="admin"
        )
        self.assertEqual(
            [m["rpid"] for _, m in raw_negative], ["r1", "r2", "r8", "r3", "r4"]
        )
        self.assertEqual(
            (await bot._search_memories_raw("查询", limit=3, score_threshold=0.5))[0][1]["rpid"],
            "r1",
        )

        # 3) _search_global_relevant：>=0.5 保留（恰好 0.5 也保留），<0.5 截止。
        glob = await bot._search_global_relevant("查询", limit=20, reader_scope="admin")
        expected_global = [
            m for s, m in _old_rank(query, bot._memory, 20, weight) if s >= 0.5
        ]
        self.assertEqual(len(glob), 4)
        for text, record in zip(glob, expected_global):
            self.assertTrue(text.endswith(" " + record["text"]), (text, record["text"]))
        self.assertIn("阈值0.5记忆", glob[-1])
        self.assertNotIn("低于0.5记忆", "\n".join(glob))

        # 4) _get_user_semantic_memories：top MAX_SEMANTIC_RESULTS 后严格 >0.6；0.6 边界排除。
        from core.config import MAX_SEMANTIC_RESULTS

        user_mems = await bot._get_user_semantic_memories("u1", "查询")
        expected_user = [
            m for s, m in _old_rank(query, bot._memory, MAX_SEMANTIC_RESULTS, weight)
            if s > 0.6
        ]
        self.assertEqual(user_mems, [m["text"] for m in expected_user])
        self.assertEqual(user_mems, ["满分记忆"])

    async def test_稳定排序_同分保持候选原顺序且只取前K(self):
        bot = self.bot
        bot._memory = [
            _chat("a", [0.6, 0.8, 0.0, 0.0], "甲"),
            _chat("b", [0.6, 0.8, 0.0, 0.0], "乙"),
            _chat("c", [0.6, 0.8, 0.0, 0.0], "丙"),
            _chat("best", [1.0, 0.0, 0.0, 0.0], "最好"),
        ]
        weight = bot._memory_recall_weight
        for limit in (1, 2, 3, 4, 10):
            expected = _old_rank(self.query, bot._memory, limit, weight)
            actual = bot._rank_semantic_candidates(self.query, bot._memory, limit)
            self.assertEqual(
                [m["rpid"] for _, m in actual], [m["rpid"] for _, m in expected]
            )
        raw = await bot._search_memories_raw("查询", limit=2, score_threshold=0.5, reader_scope="admin")
        self.assertEqual([m["rpid"] for _, m in raw], ["best", "a"])
        raw3 = await bot._search_memories_raw("查询", limit=3, score_threshold=0.5, reader_scope="admin")
        self.assertEqual([m["rpid"] for _, m in raw3], ["best", "a", "b"])
        # limit=None 返回全部；limit<=0 返回空。
        self.assertEqual(
            len(bot._rank_semantic_candidates(self.query, bot._memory, None)), 4
        )
        self.assertEqual(bot._rank_semantic_candidates(self.query, bot._memory, 0), [])

    async def test_模长缓存_查询模长只算一次_替换重算_删除不复活(self):
        bot = self.bot
        bot._memory = [
            _chat("m1", [1.0, 0.0, 0.0, 0.0], "一"),
            _chat("m2", [0.6, 0.8, 0.0, 0.0], "二"),
            _chat("m3", [0.0, 0.0, 1.0, 0.0], "三"),
        ]
        query = self.query
        real = memory_module._sumprod
        calls = []

        def spy(left, right):
            calls.append(1)
            return real(left, right)

        with patch.object(memory_module, "_sumprod", spy):
            first = bot._rank_semantic_candidates(query, bot._memory, 3)
            self.assertEqual(len(first), 3)
            self.assertEqual(len(calls), 1 + 3 * 2, "首次：查询模长 1 + 每候选模长/点积各 1")
            calls.clear()
            second = bot._rank_semantic_candidates(query, bot._memory, 3)
            self.assertEqual([m["rpid"] for _, m in second], [m["rpid"] for _, m in first])
            self.assertEqual(len(calls), 1 + 3, "再次：查询模长 1 + 每候选只做点积")
            # 替换某条 embedding（新列表对象）：只重算这一条模长。
            calls.clear()
            bot._memory[0]["embedding"] = [0.0, 1.0, 0.0, 0.0]
            third = bot._rank_semantic_candidates(query, bot._memory, 3)
            self.assertEqual(len(calls), 1 + 3 + 1)
            # m1 换成与查询正交的向量后为 0 分，与 m3 并列 0 分，保持原顺序 m1 在 m3 前。
            self.assertEqual([m["rpid"] for _, m in third], ["m2", "m1", "m3"])
            # 删除记录：剩余候选仍命中缓存，不复活已删记录。
            calls.clear()
            del bot._memory[1]
            fourth = bot._rank_semantic_candidates(query, bot._memory, 5)
            self.assertEqual(len(calls), 1 + 2)
            self.assertEqual({m["rpid"] for _, m in fourth}, {"m1", "m3"})
        self.assertIsInstance(getattr(bot, "_embedding_norm_cache", None), dict)

    async def test_可见范围与跨用户隔离及删除后检索(self):
        bot = self.bot
        bot._memory = [
            _chat("u1-best", [1.0, 0.0, 0.0, 0.0], "用户一满分", user_id="u1"),
            _chat("u2-best", [1.0, 0.0, 0.0, 0.0], "用户二满分", user_id="u2"),
            _chat("u1-low", [0.6, 0.8, 0.0, 0.0], "用户一零点六", user_id="u1"),
        ]
        glob_u1 = await bot._search_global_relevant(
            "查询", limit=10, reader_scope="admin", user_id="u1"
        )
        self.assertEqual(len(glob_u1), 2)
        self.assertTrue(all("用户一" in text for text in glob_u1))
        self.assertNotIn("用户二满分", "\n".join(glob_u1))

        raw_u1 = await bot._search_memories_raw(
            "查询", limit=10, score_threshold=0.5, reader_scope="admin", user_id="u1"
        )
        self.assertEqual([m["rpid"] for _, m in raw_u1], ["u1-best", "u1-low"])
        user_u2 = await bot._get_user_semantic_memories("u2", "查询")
        self.assertEqual(user_u2, ["用户二满分"])

        # 删除用户一的最佳记录后：其检索结果立即消失，缓存不会复活已删记录。
        bot._memory = [m for m in bot._memory if m["rpid"] != "u1-best"]
        raw_after = await bot._search_memories_raw(
            "查询", limit=10, score_threshold=0.5, reader_scope="admin", user_id="u1"
        )
        self.assertEqual([m["rpid"] for _, m in raw_after], ["u1-low"])
        glob_after = await bot._search_global_relevant(
            "查询", limit=10, reader_scope="admin", user_id="u1"
        )
        self.assertEqual(len(glob_after), 1)
        self.assertIn("用户一零点六", glob_after[0])
        # 用户二不受影响。
        self.assertEqual(
            [m["rpid"] for _, m in await bot._search_memories_raw(
                "查询", limit=10, score_threshold=-1, reader_scope="admin", user_id="u2"
            )],
            ["u2-best"],
        )

    async def test_替换cosine接口时仍沿用替换实现(self):
        bot = self.bot
        bot._memory = [_chat("only", [1.0, 0.0, 0.0, 0.0], "唯一")]
        bot._cosine_similarity = lambda left, right: 0.75
        raw = await bot._search_memories_raw("查询", limit=5, score_threshold=0.7, reader_scope="admin")
        self.assertEqual([(s, m["rpid"]) for s, m in raw], [(0.75, "only")])
        self.assertEqual(bot._embedding_norm_cache if hasattr(bot, "_embedding_norm_cache") else {}, {})

    async def test_模长缓存有界_记录被反复替换后不长期持有旧向量(self):
        bot = self.bot
        for index in range(120):
            bot._memory = [_chat(f"rot{index}", [1.0, 0.0, 0.0, 0.0], f"轮换{index}")]
            bot._rank_semantic_candidates(self.query, bot._memory, 1)
            if index >= 64:
                self.assertLessEqual(
                    len(bot._embedding_norm_cache), 64,
                    "缓存超过上限后应清理为仅剩当前候选的向量",
                )


class SeenVideoSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-b5-seen-")
        self.dir = Path(self._tmp.name)
        self.layered = None
        self._layers = []

    async def asyncTearDown(self):
        for layered in self._layers:
            try:
                await layered.close()
            except Exception:
                pass
        self._tmp.cleanup()

    async def _open_layered(self):
        layered = LayeredRuntime({"DEDE_USER_ID": "10001"}, self.dir / "bilibot.sqlite3")
        await layered.open()
        self._layers.append(layered)
        self.layered = layered
        return layered

    def _bot(self, layered=None):
        return MemoryProbe(self.dir, layered if layered is not None else self.layered)

    def _state(self):
        path = self.dir / "seen_videos_sync.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    def _ledger(self):
        path = self.dir / "seen_videos.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    async def test_断库写保留JSON已验证标记与pending_重启后不重看已看(self):
        layered = await self._open_layered()
        bot = self._bot(layered)
        with patch.object(
            layered.seen_videos, "mark_seen", side_effect=sqlite3.OperationalError("disk down")
        ):
            ok = await bot._mark_video_seen(
                "BVdown000001", {"title": "离线时看的", "up_name": "UP", "up_mid": "42"},
                source="proactive_watch", watch_id="w_down_1",
            )
        self.assertTrue(ok)
        ledger = self._ledger()
        entry = ledger["BVdown000001"]
        self.assertIs(entry["verified_seen"], True, "JSON 账本必须带可独立识别的已验证标记")
        self.assertEqual(entry["last_watch_id"], "w_down_1")
        self.assertEqual(entry["watch_count"], 1)
        state = self._state()
        self.assertTrue(state["pending"])
        self.assertEqual(state["generation"], 1)
        self.assertEqual(state["synced_generation"], 0)
        self.assertFalse(await layered.seen_videos.contains("BVdown000001"), "DB 写入确实失败")
        # 同一进程内 DB 写失败：降级读取也要认得已看（慢路径含已验证 JSON 账本）。
        self.assertIn("BVdown000001", await bot._seen_video_bvids())
        self.assertTrue(await bot._has_seen_video("BVdown000001"))
        self.assertTrue(await bot._has_seen_video("bvdown000001"))

        # 重启：新实例、同一数据目录与已恢复的 DB → 初始化幂等补写并清 pending。
        bot2 = self._bot(layered)
        total = await bot2._initialize_seen_videos()
        self.assertEqual(total, 1)
        state2 = self._state()
        self.assertFalse(state2["pending"])
        self.assertEqual(state2["synced_generation"], state2["generation"])
        self.assertEqual(state2["generation"], 1)
        self.assertTrue(await layered.seen_videos.contains("BVdown000001"))
        self.assertTrue(await bot2._has_seen_video("BVdown000001"))
        self.assertIn("BVdown000001", await bot2._seen_video_bvids())
        self.assertEqual(self._ledger()["BVdown000001"]["watch_count"], 1)

        # 第三个实例（模拟再次重启）：启动迁移幂等、计数不翻倍，仍然认得已看。
        bot3 = self._bot(layered)
        self.assertEqual(await bot3._initialize_seen_videos(), 1)
        record = await layered.seen_videos.get("BVdown000001")
        self.assertEqual(int(record["watch_count"]), 1)
        self.assertTrue(await bot3._has_seen_video("BVdown000001"))

    async def test_重启时DB仍不可写_读回退靠已验证JSON认得已看(self):
        layered = await self._open_layered()
        bot = self._bot(layered)
        with patch.object(
            layered.seen_videos, "mark_seen", side_effect=sqlite3.OperationalError("disk down")
        ):
            await bot._mark_video_seen("BVdown000002", {"title": "重启时库还坏着"}, source="special_follow")
        self.assertTrue(self._state()["pending"])
        bot2 = self._bot(layered)
        with patch.object(
            layered.seen_videos, "import_many", side_effect=sqlite3.OperationalError("disk down")
        ):
            with self.assertRaises(sqlite3.OperationalError):
                await bot2._initialize_seen_videos()
        self.assertFalse(getattr(bot2, "_seen_videos_ready", False))
        self.assertIn("BVdown000002", await bot2._seen_video_bvids())
        self.assertTrue(await bot2._has_seen_video("BVdown000002"))
        self.assertFalse(await layered.seen_videos.contains("BVdown000002"))

    async def test_pending幂等补写_新写入前先补旧账并正确累加观看次数(self):
        layered = await self._open_layered()
        bot = self._bot(layered)
        self.assertEqual(await bot._initialize_seen_videos(), 0)
        with patch.object(
            layered.seen_videos, "mark_seen", side_effect=sqlite3.OperationalError("disk down")
        ):
            await bot._mark_video_seen(
                "BVpending001", {"title": "第一次断库"}, source="proactive_watch", increment=True
            )
        self.assertTrue(self._state()["pending"])
        self.assertFalse(await layered.seen_videos.contains("BVpending001"))

        # DB 恢复后下一次观看写入：先幂等补写旧的 pending，再写新的。
        await bot._mark_video_seen(
            "BVsecond0002", {"title": "第二次正常"}, source="proactive_watch", increment=True
        )
        state = self._state()
        self.assertFalse(state["pending"])
        self.assertEqual(state["generation"], 2)
        self.assertEqual(state["synced_generation"], 2)
        record1 = await layered.seen_videos.get("BVpending001")
        record2 = await layered.seen_videos.get("BVsecond0002")
        self.assertEqual(int(record1["watch_count"]), 1, "补写是导入，不把重试算成再次观看")
        self.assertEqual(int(record2["watch_count"]), 1)
        self.assertIn("BVpending001", await bot._seen_video_bvids())
        self.assertIn("BVsecond0002", await bot._seen_video_bvids())
        self.assertTrue(await bot._has_seen_video("BVpending001"))
        # 再真的重看一次 BVpending001：在已补写的基础上 +1，而不是叠成 3。
        await bot._mark_video_seen(
            "BVpending001", {"title": "恢复后重看"}, source="proactive_watch", increment=True
        )
        record1_again = await layered.seen_videos.get("BVpending001")
        self.assertEqual(int(record1_again["watch_count"]), 2)
        self.assertFalse(self._state()["pending"])
        self.assertEqual(self._state()["generation"], 3)

    async def test_热路径轻量缓存_不再读五源_新观看即时可见_含pending慢路径(self):
        layered = await self._open_layered()
        bot = self._bot(layered)
        self.assertEqual(await bot._initialize_seen_videos(), 0)
        loads = []
        original_load = bot._load_json

        def spy_load(path, default=None):
            loads.append(os.path.basename(str(path)))
            return original_load(path, default)

        bot._load_json = spy_load
        original_legacy = bot._legacy_seen_video_records
        legacy_calls = []

        def spy_legacy():
            legacy_calls.append(1)
            return original_legacy()

        bot._legacy_seen_video_records = spy_legacy

        seen = await bot._seen_video_bvids()
        self.assertEqual(seen, set())
        self.assertEqual(legacy_calls, [], "迁移完成且无 pending：热路径不得扫描旧五源")
        self.assertEqual(set(loads), {"seen_videos_sync.json", "seen_videos.json"})
        self.assertNotIn("watch_log.json", loads)
        self.assertNotIn("memory.json", loads)

        await bot._mark_video_seen("BVhot0000001", {"title": "新看1"}, source="proactive_watch")
        await bot._mark_video_seen("BVhot0000002", {"title": "新看2"}, source="special_follow")
        self.assertIsInstance(bot._seen_bvids_cache, set)
        loads.clear()
        legacy_calls.clear()
        seen2 = await bot._seen_video_bvids()
        self.assertEqual(seen2, {"BVhot0000001", "BVhot0000002"})
        self.assertEqual(legacy_calls, [])
        self.assertEqual(set(loads), {"seen_videos_sync.json", "seen_videos.json"})
        # 返回副本：调用方改集合不会污染缓存。
        seen2.add("BVfake999999")
        self.assertNotIn("BVfake999999", await bot._seen_video_bvids())

        # 单条判断走 SeenVideoStore.contains，不再构建全量集合。
        contains_calls = []
        original_contains = layered.seen_videos.contains

        async def spy_contains(key):
            contains_calls.append(key)
            return await original_contains(key)

        layered.seen_videos.contains = spy_contains
        legacy_calls.clear()
        self.assertTrue(await bot._has_seen_video("BVhot0000001"))
        self.assertTrue(await bot._has_seen_video("bvhot0000002"))
        self.assertFalse(await bot._has_seen_video("BVnotseen0001"))
        self.assertEqual(contains_calls, ["BVhot0000001", "BVhot0000002", "BVnotseen0001"])
        self.assertEqual(legacy_calls, [], "已迁移无 pending 时单查不退回全量五源")

        # 新观看写 DB 失败 → pending：降级为慢路径（含旧五源兼容读取），且仍认得已看。
        with patch.object(
            layered.seen_videos, "mark_seen", side_effect=sqlite3.OperationalError("disk down")
        ):
            await bot._mark_video_seen("BVhot0000003", {"title": "写库失败"}, source="proactive_watch")
        self.assertTrue(self._state()["pending"])
        legacy_calls.clear()
        seen3 = await bot._seen_video_bvids()
        self.assertEqual(len(legacy_calls), 1, "存在 pending 补写时保留旧五源兼容读取")
        self.assertTrue({"BVhot0000003", "BVhot0000001", "BVhot0000002"} <= seen3)
        self.assertTrue(await bot._has_seen_video("BVhot0000003"))

    async def test_未迁移或DB关闭保留旧五源兼容读取_旧无证据痕迹不算已看(self):
        bot = self._bot(layered=None)
        evidence = {
            "analysis_basis": "video_media", "content_analyzed": True,
            "content_summary": "真实内容摘要",
        }
        bot._save_json(memory_module.WATCH_LOG_FILE, [
            {"bvid": "BVwatchlog001", **evidence},
            {"bvid": "BVpreview0001", "content_summary": "只是预览", "record_kind": "preview"},
        ])
        bot._save_json(memory_module.COMMENTED_FILE, ["BVcommented01"])
        bot._save_json(memory_module.VIDEO_MEMORY_FILE, {
            "BVvideomem001": {"bvid": "BVvideomem001", **evidence},
        })
        bot._save_json(memory_module.EXTERNAL_MEMORY_FILE, {
            "BVexternal001": {"description": "旧简介", "analysis_basis": "video_media", "content_analyzed": True},
            "BVextold00001": {"description": "无标签旧外部摘要"},
        })
        bot._save_json(memory_module.SEEN_VIDEOS_FILE, {
            "BVledgerold01": {"bvid": "BVledgerold01", "watch_count": 1},
            "BVverified001": {"bvid": "BVverified001", "verified_seen": True, "watch_count": 1,
                              "first_seen_at": "2026-10-01 10:00", "last_related_at": "2026-10-01 10:00"},
        })
        bot._memory = [{
            "bvid": "BVsemantic001", "memory_type": "video", "source": "bilibili",
            "text": "看过", "time": "2026-10-01 10:00", **evidence,
        }]
        seen = await bot._seen_video_bvids()
        self.assertEqual(seen, {
            "BVwatchlog001", "BVvideomem001", "BVexternal001",
            "BVverified001", "BVsemantic001",
        })
        self.assertNotIn("BVcommented01", seen, "仅 BV 字符串的旧评论痕迹没有正向内容证据")
        self.assertNotIn("BVledgerold01", seen, "旧的无正向证据痕迹账本仍不算已看")
        self.assertNotIn("BVpreview0001", seen)
        self.assertTrue(await bot._has_seen_video("BVverified001"))
        self.assertFalse(await bot._has_seen_video("BVledgerold01"))

    async def test_SeenVideoStore_contains_many按候选IN分批查询(self):
        layered = await self._open_layered()
        store = layered.seen_videos
        present = ["BVbatch000001", "BVbatch000450"]
        for index, key in enumerate(present):
            await store.mark_seen(key, title=f"t{index}")
        self.assertTrue(await store.contains("bvbatch000001"))
        self.assertFalse(await store.contains("BVmissing00001"))
        candidates = [f"BVbatch{i:06d}" for i in range(1, 451)]
        candidates += ["bvbatch000450", "bad", "", None, "av123"]
        calls = []
        original_fetch_all = layered.db.fetch_all

        async def spy_fetch_all(sql, params=()):
            calls.append((sql, tuple(params)))
            return await original_fetch_all(sql, params)

        layered.db.fetch_all = spy_fetch_all
        found = await store.contains_many(candidates)
        self.assertEqual(found, set(present))
        self.assertEqual(len(calls), 2, "450 个候选按默认 400 一批 → 两条 IN 查询")
        for sql, params in calls:
            self.assertIn(" IN (", sql)
            self.assertLessEqual(len(params), 400)
        self.assertEqual(await store.contains_many([]), set())
        self.assertEqual(await store.contains_many(["bad", None]), set())
        calls.clear()
        found_small = await store.contains_many(candidates, chunk_size=2)
        self.assertEqual(found_small, set(present))
        self.assertGreater(len(calls), 2, "显式 chunk_size 生效")


class _CountingDiskPlugin:
    """真实临时文件读写，并记录 _load_json 读取了哪些文件。"""

    def __init__(self):
        self.config = {}
        self.loads = []
        self.saves = []

    def _load_json(self, path, default=None):
        self.loads.append(os.path.basename(str(path)))
        try:
            with open(path, encoding="utf-8") as fp:
                return json.load(fp)
        except Exception:
            return [] if default is None else default

    def _save_json(self, path, data):
        self.saves.append(os.path.basename(str(path)))
        os.makedirs(os.path.dirname(str(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False)

    def archive_loads(self):
        return [name for name in self.loads if name != "watch_log.json"]

    def reset_counts(self):
        self.loads = []
        self.saves = []


def _watch_entry(month, index, *, hour=10, watch_id=None):
    year, mon = month.split("-")
    day = 1 + (index % 28)
    minute = index % 60
    return {
        "time": f"{year}-{mon}-{day:02d} {hour:02d}:{minute:02d}",
        "bvid": f"BV{mon}{day:02d}{index:07d}",
        "title": f"{month} 第{index}条",
        "up_name": "UP", "score": 7.5, "mood": "平静",
        "watch_id": watch_id or f"w-{month}-{index:04d}",
        "actions": [],
    }


class HistoryCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-b5-history-")
        self.root = Path(self._tmp.name)
        self.active = str(self.root / "watch_log.json")
        self.archive = self.root / "watch_log_archive"
        self._patches = [
            patch.object(watch_log, "WATCH_LOG_FILE", self.active),
            patch.object(watch_log, "archive_dir", lambda: str(self.archive)),
        ]
        for item in self._patches:
            item.start()
        self.months = [f"{year}-{month:02d}" for year in (2025, 2026) for month in range(1, 13)]

    async def asyncTearDown(self):
        for item in reversed(self._patches):
            item.stop()
        self._tmp.cleanup()

    def _write_json(self, path, data):
        os.makedirs(os.path.dirname(str(path)), exist_ok=True)
        Path(path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def _seed_full_history(self, per_month=417, active_count=200):
        os.makedirs(self.archive, exist_ok=True)
        for month_index, month in enumerate(self.months):
            rows = [_watch_entry(month, i, hour=10) for i in range(per_month)]
            self._write_json(self.archive / f"{month}.json", rows)
        last_month = self.months[-1]
        active_rows = [
            _watch_entry(last_month, 1000 + i, hour=20, watch_id=f"w-active-{i:04d}")
            for i in range(active_count)
        ]
        self._write_json(self.active, active_rows)
        return per_month * len(self.months) + active_count

    async def test_二十四个月一万条_首次全读_翻页与追加与归档更新只读变化文件(self):
        total = self._seed_full_history()
        self.assertGreater(total, 10000)
        plugin = _CountingDiskPlugin()
        rows = watch_log.load_watch_entries(plugin)
        self.assertEqual(len(rows), total)
        self.assertEqual(len(plugin.archive_loads()), 24)
        self.assertEqual(plugin.loads.count("watch_log.json"), 1)
        # 升序、跨月、去重口径与旧实现一致：用全新无缓存实例作参照。
        reference_plugin = _CountingDiskPlugin()
        self.assertEqual(rows, watch_log.load_watch_entries(reference_plugin))

        # 翻页（列表/详情反复调用）：未变化时不再读任何月档，甚至不再读主文件。
        plugin.reset_counts()
        for offset in (0, 24, 48, 240, 4800):
            again = watch_log.load_watch_entries(plugin)
            self.assertEqual(len(again), total)
            self.assertEqual(again[offset]["bvid"], rows[offset]["bvid"])
        self.assertEqual(plugin.loads, [], "翻页只做 stat：24 个月档与主文件都不重读")

        # 主文件追加新观看：只重读 watch_log.json，24 个月档全部命中缓存。
        new_entry = _watch_entry(self.months[-1], 9999, hour=23, watch_id="w-new-active")
        watch_log.append_watch_entry(plugin, new_entry, cap=500)
        plugin.reset_counts()
        rows2 = watch_log.load_watch_entries(plugin)
        self.assertEqual(len(rows2), total + 1)
        self.assertIn("w-new-active", [row["watch_id"] for row in rows2])
        self.assertEqual(plugin.archive_loads(), [])
        self.assertEqual(plugin.loads, ["watch_log.json"])
        self.assertEqual(rows2, watch_log.load_watch_entries(_CountingDiskPlugin()))

        # 只更新一个月档：只重读该月，主文件与其它 23 个月都不重读。
        changed_month = "2025-03"
        changed_path = self.archive / f"{changed_month}.json"
        changed_rows = json.loads(changed_path.read_text(encoding="utf-8"))
        changed_rows.append(_watch_entry(changed_month, 5000, hour=23, watch_id="w-changed-month"))
        self._write_json(changed_path, changed_rows)
        plugin.reset_counts()
        rows3 = watch_log.load_watch_entries(plugin)
        self.assertEqual(len(rows3), total + 2)
        self.assertEqual(plugin.loads, [f"{changed_month}.json"])
        self.assertIn("w-changed-month", [row["watch_id"] for row in rows3])
        self.assertEqual(rows3, watch_log.load_watch_entries(_CountingDiskPlugin()))

        # 新增一个月份档：只读新文件。
        new_month_path = self.archive / "2027-01.json"
        self._write_json(new_month_path, [_watch_entry("2027-01", 1, hour=9, watch_id="w-new-month")])
        plugin.reset_counts()
        rows4 = watch_log.load_watch_entries(plugin)
        self.assertEqual(plugin.loads, ["2027-01.json"])
        self.assertIn("w-new-month", [row["watch_id"] for row in rows4])
        self.assertEqual(len(rows4), total + 3)

        # 删除一个月档：缓存随之剔除，无需重新读盘，结果与无缓存参照一致。
        os.remove(new_month_path)
        plugin.reset_counts()
        rows5 = watch_log.load_watch_entries(plugin)
        self.assertEqual(plugin.loads, [])
        self.assertNotIn("w-new-month", [row["watch_id"] for row in rows5])
        self.assertEqual(len(rows5), total + 2)
        self.assertEqual(rows5, watch_log.load_watch_entries(_CountingDiskPlugin()))

        # 指定 months：只合并该月 + 主文件，结果与独立参照一致（且全部命中缓存）。
        plugin.reset_counts()
        month_rows = watch_log.load_watch_entries(plugin, months={changed_month})
        self.assertEqual(plugin.loads, [])
        expected_month = _old_load_reference(
            plugin, months=[changed_month]
        )
        self.assertEqual(month_rows, expected_month)
        self.assertEqual(len(month_rows), len(changed_rows) + 201)
        self.assertTrue(all(
            row["watch_id"].startswith(f"w-{changed_month}-")
            or row["watch_id"].startswith("w-changed-month")
            or row["watch_id"].startswith("w-active-")
            or row["watch_id"] == "w-new-active"
            for row in month_rows
        ))
        # 指定月份下修改该月：只重读这个月，主文件仍命中缓存。
        self._write_json(changed_path, changed_rows[:-1])
        plugin.reset_counts()
        month_rows2 = watch_log.load_watch_entries(plugin, months={changed_month})
        self.assertEqual(plugin.loads, [f"{changed_month}.json"])
        self.assertNotIn("w-changed-month", [row["watch_id"] for row in month_rows2])
        self.assertEqual(month_rows2, _old_load_reference(plugin, months=[changed_month]))

    async def test_更新归档或主文件后缓存失效_只重读被更新的文件(self):
        os.makedirs(self.archive, exist_ok=True)
        self._write_json(self.archive / "2025-01.json", [_watch_entry("2025-01", 1, watch_id="w-arc-1")])
        self._write_json(self.archive / "2025-02.json", [_watch_entry("2025-02", 1, watch_id="w-arc-2")])
        self._write_json(self.active, [_watch_entry("2026-12", 1, hour=20, watch_id="w-main-1")])
        plugin = _CountingDiskPlugin()
        rows = watch_log.load_watch_entries(plugin)
        self.assertEqual([r["watch_id"] for r in rows], ["w-arc-1", "w-arc-2", "w-main-1"])
        plugin.reset_counts()
        # 归档内条目按 watch_id 原地更新：mtime/ctime/size 变化 → 只重读该月。
        self.assertTrue(watch_log.update_watch_entry(
            plugin, rows[0]["bvid"], {"actions": ["👍点赞"], "posted_comment": "不错"}, watch_id="w-arc-1"
        ))
        plugin.reset_counts()
        rows2 = watch_log.load_watch_entries(plugin)
        self.assertEqual(plugin.loads, ["2025-01.json"])
        self.assertEqual(rows2[0]["actions"], ["👍点赞"])
        self.assertEqual(rows2[0]["watch_id"], "w-arc-1")
        self.assertEqual(rows2, _old_load_reference(plugin))
        # 主文件内条目更新：只重读主文件。
        self.assertTrue(watch_log.update_watch_entry(
            plugin, rows2[2]["bvid"], {"score": 9.1}, watch_id="w-main-1"
        ))
        plugin.reset_counts()
        rows3 = watch_log.load_watch_entries(plugin)
        self.assertEqual(plugin.loads, ["watch_log.json"])
        self.assertEqual(rows3[2]["score"], 9.1)
        self.assertEqual(rows3, _old_load_reference(plugin))

    async def test_webui历史列表与详情复用缓存_接口返回与旧口径一致(self):
        from core import webui_bridge

        os.makedirs(self.archive, exist_ok=True)
        self._write_json(self.archive / "2025-11.json", [
            _watch_entry("2025-11", i, watch_id=f"w-old-{i}") for i in range(30)
        ])
        self._write_json(self.archive / "2025-12.json", [
            _watch_entry("2025-12", i, watch_id=f"w-old2-{i}") for i in range(30)
        ])
        active_rows = [
            _watch_entry("2026-12", i, hour=20, watch_id=f"w-active-{i}") for i in range(30)
        ]
        for i, row in enumerate(active_rows):
            row["time"] = f"2026-12-01 20:{i:02d}"
        active_rows[-1]["score"] = 9.6
        active_rows[-1]["posted_comment"] = "主文件最新一条评论"
        self._write_json(self.active, active_rows)
        plugin = _CountingDiskPlugin()

        def fake_request(query):
            return types.SimpleNamespace(query=query, method="GET", headers={})

        with patch.object(webui_bridge, "request", fake_request({"offset": "0", "limit": "10"})):
            response1 = await webui_bridge.handle_get_history(plugin)
        self.assertEqual(response1["status"], "ok", response1)
        page1 = response1["data"]
        self.assertEqual(page1["total"], 90)
        self.assertEqual(len(page1["items"]), 10)
        self.assertEqual(page1["items"][0]["watch_id"], "w-active-29")
        self.assertEqual(len(plugin.archive_loads()), 2)
        plugin.reset_counts()
        # 翻页：第二次列表请求不再读归档。
        with patch.object(webui_bridge, "request", fake_request({"offset": "10", "limit": "10"})):
            response2 = await webui_bridge.handle_get_history(plugin)
        page2 = response2["data"]
        self.assertEqual(len(page2["items"]), 10)
        self.assertEqual(page2["items"][0]["watch_id"], "w-active-19")
        self.assertEqual(plugin.archive_loads(), [])
        self.assertEqual(plugin.loads, [])
        # 详情（默认不传 months）：同样命中缓存；旧月档条目可查。
        with patch.object(webui_bridge, "request", fake_request({"bvid": page2["items"][0]["bvid"], "watch_id": "w-active-19"})):
            detail = await webui_bridge.handle_get_history_detail(plugin)
        self.assertEqual(detail["status"], "ok")
        self.assertEqual(detail["data"]["watch_id"], "w-active-19")
        self.assertEqual(plugin.archive_loads(), [])
        with patch.object(webui_bridge, "request", fake_request({"watch_id": "w-old-5"})):
            old_detail = await webui_bridge.handle_get_history_detail(plugin)
        self.assertEqual(old_detail["status"], "ok")
        self.assertEqual(old_detail["data"]["watch_id"], "w-old-5")
        self.assertEqual(plugin.archive_loads(), [])
        # 新增主文件观看后列表 total 即时增长，只重读主文件。
        watch_log.append_watch_entry(plugin, _watch_entry("2026-12", 99, hour=23, watch_id="w-appended"), cap=500)
        plugin.reset_counts()
        with patch.object(webui_bridge, "request", fake_request({"offset": "0", "limit": "5"})):
            response3 = await webui_bridge.handle_get_history(plugin)
        self.assertEqual(response3["data"]["total"], 91)
        self.assertEqual(response3["data"]["items"][0]["watch_id"], "w-appended")
        self.assertEqual(plugin.archive_loads(), [])
        self.assertEqual(plugin.loads, ["watch_log.json"])


def _old_load_reference(plugin, months=None):
    """旧 load_watch_entries 的独立参考实现（不用任何缓存）。"""
    rows = []
    directory = watch_log.archive_dir()
    if os.path.isdir(directory):
        for name in sorted(os.listdir(directory)):
            if not name.endswith(".json"):
                continue
            if months and name[:-5] not in months:
                continue
            data = plugin._load_json(os.path.join(directory, name), [])
            if isinstance(data, list):
                rows.extend(item for item in data if isinstance(item, dict))
    active = plugin._load_json(watch_log.WATCH_LOG_FILE, [])
    if isinstance(active, list):
        rows.extend(item for item in active if isinstance(item, dict))
    buckets = {}
    seq = 0
    for item in rows:
        key = watch_log._entry_key(item)
        previous = buckets.get(key)
        buckets[key] = (previous[0] if previous else seq, item)
        seq += 1
    ordered = sorted(
        buckets.values(), key=lambda pair: (str(pair[1].get("time") or ""), pair[0])
    )
    return [item for _, item in ordered]


if __name__ == "__main__":
    unittest.main()
