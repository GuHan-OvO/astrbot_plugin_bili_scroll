"""P1-B12：缓存命中只读不重写、不重读；统一记忆启动不二次加载/覆写。"""

import asyncio
import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import config, memory as memory_module  # noqa: E402
from core.layered_runtime import LayeredRuntime  # noqa: E402
from core.memory import MemoryMixin  # noqa: E402
from core.video import VideoMixin  # noqa: E402

BV = "BV1CACHE00001"


class CacheBot(VideoMixin, MemoryMixin):
    """内存文件替身：记录每次读写路径，便于断言命中不写盘、不重读。"""

    def __init__(self, cache=None, memory=None):
        self.config = {
            "VIDEO_MEMORY_DETAIL_DAYS": 15,
            "VIDEO_MEMORY_FADE_DAYS": 90,
            "ENABLE_VIDEO_LONG_TERM_MEMORY": False,
            "DEDE_USER_ID": "42",
        }
        self.files = {
            config.VIDEO_MEMORY_FILE: copy.deepcopy(cache or {}),
            config.EXTERNAL_MEMORY_FILE: {},
            config.WATCH_LOG_FILE: [],
            config.SEEN_VIDEOS_FILE: {},
        }
        self._memory = list(memory or [])
        self.loads = []
        self.saves = []
        self.analysis_calls = 0
        self.eval_calls = 0
        self.mark_seen_calls = []

    def _load_json(self, path, default=None):
        key = str(path)
        self.loads.append(key)
        return copy.deepcopy(self.files.get(key, default))

    def _save_json(self, path, value):
        key = str(path)
        self.saves.append(key)
        self.files[key] = copy.deepcopy(value)

    def reset_stats(self):
        self.loads.clear()
        self.saves.clear()

    async def _mark_video_seen(self, actual_bvid, info=None, source="watch", *, increment=True, watch_id=None):
        self.mark_seen_calls.append({
            "bvid": actual_bvid, "increment": increment, "watch_id": watch_id, "source": source,
        })
        return True

    async def _seen_video_record(self, bvid):
        return None

    async def _oid_to_bvid(self, _oid):
        return BV

    async def _get_video_oid(self, _bvid):
        return 123

    async def _get_video_info(self, _oid):
        return {
            "bvid": BV, "title": "木工抽屉", "desc": "制作抽屉",
            "owner_name": "工匠", "owner_mid": "42", "tname": "手工",
            "duration": 90, "pic": "", "cid": 2,
        }

    async def _get_video_tags(self, _bvid):
        return []

    async def _get_hot_comments(self, _oid):
        return []

    async def _analyze_video_with_vision_inner(self, info):
        self.analysis_calls += 1
        info["analysis_basis"] = "video_media"
        return "先切木料，再做榫卯。"

    async def _evaluate_video(self, info, description):
        self.eval_calls += 1
        return {"score": 8.0, "score_reason": "理由", "mood": "平静", "review": "感想", "comment": ""}


def fresh_cache_entry():
    return {
        "bvid": BV,
        "title": "木工抽屉",
        "summary": "先切木料再做榫卯。",
        "analysis": "先切木料，再做榫卯，最后演示抽屉合拢。",
        "analysis_basis": "video_media",
        "content_analyzed": True,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


class CacheHitReadOnlyTests(unittest.TestCase):
    def test_缓存命中只读不重写且只读一次文件(self):
        for with_stage, label in ((False, "旧缓存无stage"), (True, "新缓存带detail")):
            with self.subTest(case=label):
                entry = fresh_cache_entry()
                if with_stage:
                    entry["memory_stage"] = "detail"
                bot = CacheBot(cache={BV: entry})
                bot.reset_stats()
                item = bot._cached_video_memory(BV)
                self.assertIsNotNone(item)
                self.assertEqual(item["analysis"], entry["analysis"])
                self.assertEqual(item["summary"], entry["summary"])
                self.assertIn(BV, bot.files[config.VIDEO_MEMORY_FILE])
                self.assertEqual(
                    [path for path in bot.saves if path == config.VIDEO_MEMORY_FILE],
                    [],
                    "缓存命中不得重写整份 video_memory.json",
                )
                self.assertEqual(
                    bot.loads.count(config.VIDEO_MEMORY_FILE), 1,
                    "一次读取足够，不应命中后再读整文件",
                )

    def test_生命周期修复有变化才写且第二次命中不写(self):
        entry = fresh_cache_entry()
        entry["time"] = (datetime.now() - timedelta(days=20)).strftime("%Y-%m-%d %H:%M")
        entry["analysis"] = "很长的完整分析内容" * 40
        bot = CacheBot(cache={BV: entry})
        bot.reset_stats()

        first = bot._cached_video_memory(BV)
        self.assertIsNotNone(first)
        self.assertEqual(first.get("memory_stage"), "long_term")
        self.assertNotIn("analysis", first)
        self.assertEqual(bot.saves.count(config.VIDEO_MEMORY_FILE), 1, "确有生命周期修复时允许写一次")

        bot.reset_stats()
        second = bot._cached_video_memory(BV)
        self.assertEqual(second.get("memory_stage"), "long_term")
        self.assertEqual(
            [path for path in bot.saves if path == config.VIDEO_MEMORY_FILE], [],
            "修复完成后再次命中不得重复写盘",
        )

    def test_语义回填只写一次且后续命中只读(self):
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        bot = CacheBot(
            cache={},
            memory=[{
                "bvid": BV, "memory_type": "video", "source": "bilibili",
                "text": f"[{now}] Bot看了视频《木工抽屉》",
                "video_summary": "先切木料再做榫卯",
                "video_title": "木工抽屉", "owner_name": "工匠", "owner_mid": "42",
                "analysis_basis": "video_media", "content_analyzed": True,
                "time": now,
            }],
        )
        bot.reset_stats()
        first = bot._cached_video_memory(BV)
        self.assertIsNotNone(first)
        self.assertEqual(first["source"], "semantic_memory")
        self.assertEqual(bot.saves.count(config.VIDEO_MEMORY_FILE), 1, "回填是必要修复，只写一次")

        bot.reset_stats()
        second = bot._cached_video_memory(BV)
        self.assertIsNotNone(second)
        self.assertEqual(second["source"], "semantic_memory")
        self.assertEqual(
            bot.saves, [],
            "回填后再命中已经是普通缓存命中，不得继续写盘",
        )


class WatchCacheHitTests(unittest.IsolatedAsyncioTestCase):
    async def test_观看命中缓存不重写不重读不分析不评价(self):
        entry = fresh_cache_entry()
        entry["memory_stage"] = "detail"
        bot = CacheBot(cache={BV: entry})
        bot.reset_stats()

        result = await bot._watch_video_and_save_memory(BV)

        self.assertTrue(result["ok"])
        self.assertTrue(result["from_cache"])
        self.assertFalse(result["evaluated"])
        self.assertEqual(bot.analysis_calls, 0)
        self.assertEqual(bot.eval_calls, 0)
        self.assertEqual(
            [path for path in bot.saves if path == config.VIDEO_MEMORY_FILE], [],
            "缓存命中观看不得重写 video_memory.json",
        )
        self.assertEqual(
            bot.loads.count(config.VIDEO_MEMORY_FILE), 1,
            "命中后不得在 :322 再重读整份缓存",
        )
        self.assertEqual(len(bot.mark_seen_calls), 1)
        self.assertFalse(bot.mark_seen_calls[0]["increment"])

    async def test_评论上下文命中缓存不重写不重读(self):
        entry = fresh_cache_entry()
        entry["memory_stage"] = "detail"
        bot = CacheBot(cache={BV: entry})
        bot.reset_stats()

        context, cached = await bot._get_video_context(123, 1)

        self.assertIn("先切木料", context)
        self.assertIsNotNone(cached)
        self.assertEqual(
            [path for path in bot.saves if path == config.VIDEO_MEMORY_FILE], [],
            "评论上下文读取缓存不得重写整文件",
        )
        self.assertEqual(
            bot.loads.count(config.VIDEO_MEMORY_FILE), 1,
            "评论上下文不得先调用缓存读取又整文件重读",
        )


class _CountingMemories:
    def __init__(self, inner, calls):
        self.inner = inner
        self.calls = calls

    async def replace_legacy(self, *args, **kwargs):
        self.calls.append("replace_legacy")
        return await self.inner.replace_legacy(*args, **kwargs)

    async def upsert_legacy(self, *args, **kwargs):
        self.calls.append("upsert_legacy")
        return await self.inner.upsert_legacy(*args, **kwargs)

    async def load_legacy(self):
        self.calls.append("load_legacy")
        return await self.inner.load_legacy()

    async def legacy_count(self):
        self.calls.append("legacy_count")
        return await self.inner.legacy_count()

    def __getattr__(self, name):
        return getattr(self.inner, name)


class StartupBot(MemoryMixin):
    def __init__(self, layered, root, records=None):
        self.config = {}
        self.layered_runtime = layered
        self._memory = list(records or [])
        self._memory_write_lock = asyncio.Lock()
        self.root = Path(root)
        self.read_log = []
        self.save_log = []

    def _load_json(self, path, default=None):
        key = str(path)
        self.read_log.append(key)
        try:
            with open(key, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return {} if default is None else default
        except (OSError, ValueError):
            return {} if default is None else default

    def _save_json(self, path, data):
        key = str(path)
        self.save_log.append((key, copy.deepcopy(data)))
        target = Path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + f".tmp-{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)


class UnifiedStartupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-p1-b12-")
        self.root = Path(self._tmp.name)
        self.memory_file = str(self.root / "memory.json")
        self.state_file = str(self.root / "memory_sync_state.json")
        self._patch_memory = patch.object(memory_module, "MEMORY_FILE", self.memory_file)
        self._patch_state = patch.object(memory_module, "MEMORY_SYNC_STATE_FILE", self.state_file)
        self._patch_memory.start()
        self._patch_state.start()
        self.layered = LayeredRuntime({}, self.root / "bilitest.sqlite3")
        await self.layered.open()
        self.memcalls = []
        self.layered.memories = _CountingMemories(self.layered.memories, self.memcalls)

    async def asyncTearDown(self):
        await self.layered.close()
        self._patch_memory.stop()
        self._patch_state.stop()
        self._tmp.cleanup()

    def bot(self, records=None):
        return StartupBot(self.layered, self.root, records)

    def disk_json(self):
        return json.loads(Path(self.memory_file).read_text(encoding="utf-8"))

    def disk_state(self):
        return json.loads(Path(self.state_file).read_text(encoding="utf-8"))

    def write_legacy(self, records):
        Path(self.memory_file).write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")

    async def db_records(self):
        return await self.layered.memories.load_legacy()

    async def db_generation(self):
        return int(await self.layered.db.kv_get("unified_memory_generation", 0) or 0)

    @staticmethod
    def legacy_records():
        return [
            {
                "rpid": "legacy-1", "text": "旧记忆一",
                "time": "2026-12-29 10:00", "source": "bilibili",
                "user_id": "u1", "memory_type": "chat", "Embedding": None,
                "embedding": [0.1, 0.2],
            },
            {
                "rpid": "legacy-2", "text": "旧记忆二",
                "time": "2026-12-29 11:00", "source": "bilibili_private",
                "user_id": "u2", "memory_type": "chat",
            },
        ]

    async def test_首次迁移不先整库重建再load_legacy覆写(self):
        raw = self.legacy_records()
        self.write_legacy(raw)
        bot = self.bot(records=[])  # 模拟统一启动：__init__ 不再预读 memory.json
        self.assertTrue(await bot._initialize_unified_memory())

        self.assertEqual(self.memcalls.count("replace_legacy"), 1, "首次只做一次原子迁移")
        self.assertEqual(self.memcalls.count("load_legacy"), 0, "迁移后不得再 load_legacy 全表重建并覆写内存")
        self.assertEqual({r["rpid"] for r in await self.db_records()}, {"legacy-1", "legacy-2"})
        self.assertEqual({r["rpid"] for r in bot._memory}, {"legacy-1", "legacy-2"})
        self.assertEqual(bot.read_log.count(self.memory_file), 1, "旧 JSON 只读一次")
        self.assertEqual({r["rpid"] for r in self.disk_json()}, {"legacy-1", "legacy-2"})
        state = self.disk_state()
        self.assertFalse(state.get("pending"))
        self.assertGreater(await self.db_generation(), 0)
        self.assertEqual(int(state.get("generation", 0)), await self.db_generation())

    async def test_规范库启动只加载DB一次且备份一致时不重写(self):
        self.write_legacy(self.legacy_records())
        first = self.bot(records=[])
        await first._initialize_unified_memory()
        gen = await self.db_generation()
        self.assertGreater(gen, 0)

        second = self.bot(records=[])
        self.memcalls.clear()
        second.read_log.clear()
        second.save_log.clear()
        self.assertTrue(await second._initialize_unified_memory())

        self.assertEqual(self.memcalls.count("replace_legacy"), 0)
        self.assertEqual(self.memcalls.count("upsert_legacy"), 0)
        self.assertEqual(self.memcalls.count("load_legacy"), 1, "规范库启动只从 SQLite 加载一次")
        self.assertEqual(second.read_log.count(self.memory_file), 0, "SQLite 规范库启动不得先读旧 JSON")
        self.assertEqual(
            [path for path, _ in second.save_log if path == self.memory_file], [],
            "备份与规范库同代次且内容一致时不得重写 memory.json",
        )
        self.assertEqual(
            [path for path, _ in second.save_log if path == self.state_file], [],
            "状态一致时不得重复写入同步状态",
        )
        self.assertEqual({r["rpid"] for r in second._memory}, {"legacy-1", "legacy-2"})
        self.assertEqual({r["rpid"] for r in self.disk_json()}, {"legacy-1", "legacy-2"})
        self.assertEqual(await self.db_generation(), gen)
        self.assertFalse(self.disk_state().get("pending"))

    async def test_较新待同步JSON替换旧DB且不再load_legacy(self):
        self.write_legacy([{
            "rpid": "old-a", "text": "旧库记录",
            "time": "2026-12-29 10:00", "source": "bilibili",
            "user_id": "u1", "memory_type": "chat", "level": "recent",
        }])
        first = self.bot(records=[])
        await first._initialize_unified_memory()
        old_gen = await self.db_generation()

        newer = [{
            "rpid": "new-b", "text": "恢复基线里的较新记录",
            "time": "2026-12-30 10:00", "source": "bilibili_private",
            "user_id": "u2", "memory_type": "chat", "level": "recent",
        }]
        self.write_legacy(newer)
        pending_gen = old_gen + 3
        Path(self.state_file).write_text(json.dumps({
            "pending": True,
            "reason": "单条写失败后退出",
            "updated_at": "2026-12-30 10:01:00",
            "generation": pending_gen,
            "committed_generation": old_gen,
        }, ensure_ascii=False), encoding="utf-8")

        second = self.bot(records=[])
        self.memcalls.clear()
        second.read_log.clear()
        second.save_log.clear()
        await second._initialize_unified_memory()

        self.assertEqual(self.memcalls.count("replace_legacy"), 1, "较新恢复基线必须原子替换旧 DB")
        self.assertEqual(self.memcalls.count("load_legacy"), 0, "替换后直接采用已准备的记录，不二次加载覆写")
        self.assertEqual({r["rpid"] for r in await self.db_records()}, {"new-b"})
        self.assertEqual({r["rpid"] for r in second._memory}, {"new-b"})
        self.assertEqual({r["rpid"] for r in self.disk_json()}, {"new-b"})
        self.assertGreaterEqual(await self.db_generation(), pending_gen)
        state = self.disk_state()
        self.assertFalse(state.get("pending"))
        self.assertEqual(int(state.get("generation", 0)), await self.db_generation())

    async def test_过期pending旧JSON不能覆盖较新DB(self):
        self.write_legacy([{
            "rpid": "old-a", "text": "旧记录",
            "time": "2026-12-29 10:00", "source": "bilibili",
            "user_id": "u1", "memory_type": "chat", "level": "recent",
        }])
        first = self.bot(records=[])
        await first._initialize_unified_memory()
        old_gen = await self.db_generation()
        await first._save_memory_entry({
            "rpid": "newer-b", "text": "DB里较新的记录",
            "time": "2026-12-30 10:00", "source": "bilibili",
            "user_id": "u1", "memory_type": "chat", "level": "recent",
        })
        new_gen = await self.db_generation()
        self.assertGreater(new_gen, old_gen)

        # 旧 pending 状态 + 旧 JSON 快照（代次落后于已提交 DB）模拟恢复代次错乱。
        self.write_legacy([{
            "rpid": "old-a", "text": "旧记录",
            "time": "2026-12-29 10:00", "source": "bilibili",
            "user_id": "u1", "memory_type": "chat", "level": "recent",
        }])
        Path(self.state_file).write_text(json.dumps({
            "pending": True,
            "reason": "旧版本留下的 pending",
            "updated_at": "2026-12-29 10:05:00",
            "generation": old_gen,
            "committed_generation": old_gen,
        }), encoding="utf-8")

        stale_loaded = self.disk_json()
        second = self.bot(records=stale_loaded)
        self.memcalls.clear()
        second.read_log.clear()
        second.save_log.clear()
        await second._initialize_unified_memory()

        self.assertEqual(self.memcalls.count("replace_legacy"), 0, "旧 JSON 不得覆盖代次更新的 SQLite")
        self.assertEqual(self.memcalls.count("load_legacy"), 1)
        self.assertEqual({r["rpid"] for r in await self.db_records()}, {"old-a", "newer-b"})
        self.assertEqual({r["rpid"] for r in second._memory}, {"old-a", "newer-b"})
        self.assertEqual(
            {r["rpid"] for r in self.disk_json()}, {"old-a", "newer-b"},
            "启动后必须按较新的 DB 修复旧 JSON 备份",
        )
        state = self.disk_state()
        self.assertFalse(state.get("pending"))
        self.assertEqual(int(state.get("generation", 0)), new_gen)


class MainDeferredMemoryTests(unittest.TestCase):
    def test_主实例构造不再先读memory_json(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        init_block = source.split("async def initialize(self):", 1)[0]
        self.assertNotIn(
            "_load_json(MEMORY_FILE",
            init_block,
            "统一记忆启动前不得在 __init__ 先加载旧 memory.json",
        )
        self.assertIn("self._load_legacy_memory_json()", source)
        self.assertIn("await self._initialize_unified_memory()", source)


if __name__ == "__main__":
    unittest.main()
