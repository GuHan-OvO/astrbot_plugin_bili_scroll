"""P1-B2：记忆备份统一提交顺序与恢复代次。

覆盖：单条写失败、整库替换失败、磁盘写失败、日终取消/代次、退出（取消备份写入）、
后台写入与删除竞争、旧快照不能覆盖较新直写、重启后 DB/JSON/内存逐条一致。
"""

import asyncio
import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import config, memory as memory_module, consolidation as consolidation_module  # noqa: E402
from core.layered_runtime import LayeredRuntime  # noqa: E402
from core.memory import MemoryMixin  # noqa: E402
from core.consolidation import ConsolidationEngine  # noqa: E402
from fakes.storage import FaultyDatabase  # noqa: E402

DB_GEN_KEY = "unified_memory_generation"


class BackupBot(MemoryMixin):
    """真实读写临时文件的记忆宿主；可注入磁盘写失败并记录读写顺序。"""

    def __init__(self, layered, root, records=None):
        self.config = {"ENABLE_VIDEO_LONG_TERM_MEMORY": False}
        self.layered_runtime = layered
        self._memory = list(records or [])
        self._memory_write_lock = asyncio.Lock()
        self.root = Path(root)
        self.read_log = []
        self.write_attempts = []
        self.fail_writes = {}
        self.llm_block = None
        self.llm_answer = "[]"
        self._consolidation = ConsolidationEngine(self)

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
        self.write_attempts.append((key, copy.deepcopy(data)))
        remaining = self.fail_writes.get(key, 0)
        if remaining:
            if remaining > 0:
                self.fail_writes[key] = remaining - 1
            raise OSError("disk full (injected by BackupBot)")
        target = Path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp-test")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)

    async def _llm_call(self, prompt, max_tokens=600):
        if self.llm_block is not None:
            entered, release = self.llm_block
            entered.set()
            await release.wait()
        return self.llm_answer

    @staticmethod
    def _repair_llm_json(text):
        return text


def _rpids(records):
    return {str(item.get("rpid")) for item in records if isinstance(item, dict)}


def _comparable(records):
    fields = ("rpid", "text", "scope", "memory_type", "level", "importance", "user_id", "source")
    return [
        {key: item.get(key) for key in fields}
        for item in sorted(records, key=lambda row: str(row.get("rpid")))
        if isinstance(item, dict)
    ]


class MemoryBackupOrderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bili-p1-b2-")
        self.root = Path(self._tmp.name)
        self.memory_file = str(self.root / "memory.json")
        self.state_file = str(self.root / "memory_sync_state.json")
        self.consolidation_state = str(self.root / "consolidation.json")
        self._patches = [
            patch.object(memory_module, "MEMORY_FILE", self.memory_file),
            patch.object(memory_module, "MEMORY_SYNC_STATE_FILE", self.state_file),
            patch.object(consolidation_module, "MEMORY_FILE", self.memory_file),
            patch.object(consolidation_module, "CONSOLIDATION_STATE_FILE", self.consolidation_state),
        ]
        for item in self._patches:
            item.start()
        self.layered = LayeredRuntime({}, self.root / "bilitest.sqlite3")
        await self.layered.open()
        self.faulty = None

    async def asyncTearDown(self):
        for item in reversed(self._patches):
            item.stop()
        await self.layered.close()
        self._tmp.cleanup()

    def install_faults(self):
        self.faulty = FaultyDatabase(self.layered.db)
        self.layered.db = self.faulty
        self.layered.memories._db = self.faulty
        return self.faulty

    def new_bot(self, records=None):
        return BackupBot(self.layered, self.root, records)

    def disk_json(self):
        return json.loads(Path(self.memory_file).read_text(encoding="utf-8"))

    def disk_state(self):
        return json.loads(Path(self.state_file).read_text(encoding="utf-8"))

    async def db_records(self):
        return await self.layered.memories.load_legacy()

    async def db_generation(self):
        return int(await self.layered.db.kv_get(DB_GEN_KEY, 0) or 0)

    async def fresh_bot(self, records):
        bot = self.new_bot(records)
        self.assertTrue(await bot._initialize_unified_memory())
        return bot

    def restart_from_disk(self):
        return self.new_bot(json.loads(Path(self.memory_file).read_text(encoding="utf-8")))

    @staticmethod
    def base_records():
        return [
            {
                "rpid": "old-1",
                "text": "旧记忆一",
                "time": "2026-12-29 10:00",
                "source": "bilibili",
                "user_id": "42",
                "memory_type": "chat",
                "level": "recent",
                "importance": 6,
            },
            {
                "rpid": "old-2",
                "text": "旧记忆二",
                "time": "2026-12-29 11:00",
                "source": "bilibili",
                "user_id": "42",
                "memory_type": "chat",
                "level": "recent",
                "importance": 6,
            },
        ]

    # ── 单条失败：先落 JSON，再标 pending；重启恢复逐条一致 ──
    async def test_单条写失败先写JSON再标pending且重启恢复致一致(self):
        bot = await self.fresh_bot(self.base_records())
        old_gen = await self.db_generation()
        self.assertGreater(old_gen, 0)
        faulty = self.install_faults()
        faulty.add_rule("INSERT INTO legacy_memory_map", action="raise")
        bot.write_attempts.clear()

        await bot._save_memory_entry({
            "rpid": "new-1",
            "text": "新增记忆一",
            "time": "2026-12-30 09:00",
            "source": "bilibili",
            "user_id": "42",
            "memory_type": "chat",
            "level": "recent",
            "importance": 8,
        })

        order = [path for path, _ in bot.write_attempts if path in (self.memory_file, self.state_file)]
        self.assertEqual(order, [self.memory_file, self.state_file], "单条失败必须先落 JSON 恢复基线，再写 pending 标记")
        state = self.disk_state()
        self.assertTrue(state.get("pending"))
        self.assertGreater(int(state.get("generation", 0)), old_gen)
        self.assertTrue(state.get("digest"))
        self.assertEqual(_rpids(self.disk_json()), {"old-1", "old-2", "new-1"})
        self.assertEqual(_rpids(await self.db_records()), {"old-1", "old-2"}, "DB 写入失败必须整体回滚")
        self.assertEqual(await self.db_generation(), old_gen, "失败写入不得推进 DB 已提交代次")

        faulty.clear_rules()
        restarted = self.restart_from_disk()
        await restarted._initialize_unified_memory()

        db_rows = await self.db_records()
        self.assertEqual(_rpids(db_rows), {"old-1", "old-2", "new-1"})
        self.assertEqual(_rpids(restarted._memory), {"old-1", "old-2", "new-1"})
        self.assertEqual(_rpids(self.disk_json()), {"old-1", "old-2", "new-1"})
        self.assertEqual(_comparable(db_rows), _comparable(self.disk_json()))
        self.assertEqual(_comparable(db_rows), _comparable(restarted._memory))
        state = self.disk_state()
        self.assertFalse(state.get("pending"))
        self.assertEqual(int(state.get("generation", 0)), await self.db_generation())
        self.assertEqual(int(state.get("committed_generation", 0)), await self.db_generation())

    # ── 整库替换失败：删除不复活，JSON 先于 pending ──
    async def test_整库替换失败先写JSON再标pending且删除不复活(self):
        bot = await self.fresh_bot(self.base_records())
        old_gen = await self.db_generation()
        faulty = self.install_faults()
        faulty.add_rule("DELETE FROM memories", action="raise")
        bot.write_attempts.clear()

        report = await bot._delete_memory_by_rpid("old-1")
        self.assertTrue(report["found"])
        self.assertEqual(report["deleted_count"], 1)
        order = [path for path, _ in bot.write_attempts if path in (self.memory_file, self.state_file)]
        self.assertEqual(order, [self.memory_file, self.state_file], "整库替换失败也必须先落 JSON 再标 pending")
        state = self.disk_state()
        self.assertTrue(state.get("pending"))
        self.assertGreater(int(state.get("generation", 0)), old_gen)
        self.assertEqual(_rpids(self.disk_json()), {"old-2"})
        self.assertEqual(_rpids(await self.db_records()), {"old-1", "old-2"}, "替换失败 DB 保持不变")

        faulty.clear_rules()
        restarted = self.restart_from_disk()
        await restarted._initialize_unified_memory()

        db_rows = await self.db_records()
        self.assertEqual(_rpids(db_rows), {"old-2"}, "已删除记录不得在重启后复活")
        self.assertEqual(_rpids(restarted._memory), {"old-2"})
        self.assertEqual(_rpids(self.disk_json()), {"old-2"})
        self.assertEqual(_comparable(db_rows), _comparable(self.disk_json()))
        self.assertEqual(_comparable(db_rows), _comparable(restarted._memory))
        self.assertFalse(self.disk_state().get("pending"))

    # ── 磁盘写失败：备份失败不标 pending；双失败不污染恢复基线 ──
    async def test_磁盘失败时旧JSON不得标成待恢复且不得覆盖已提交新DB(self):
        bot = await self.fresh_bot([self.base_records()[0]])
        bot.fail_writes[self.memory_file] = 1
        # DB 提交成功、JSON 备份写失败：DB 是权威副本，不应把旧 JSON 标成待恢复。
        await bot._save_memory_entry({
            "rpid": "committed-1",
            "text": "已提交到DB的新记忆",
            "time": "2026-12-30 09:10",
            "source": "bilibili",
            "user_id": "42",
            "memory_type": "chat",
            "level": "recent",
            "importance": 7,
        })
        self.assertEqual(_rpids(await self.db_records()), {"old-1", "committed-1"})
        self.assertEqual(_rpids(self.disk_json()), {"old-1"}, "备份写失败时旧 JSON 原样保留")
        state = self.disk_state()
        self.assertFalse(state.get("pending"), "DB 已提交时不得把旧 JSON 标成待恢复")
        committed_gen = await self.db_generation()
        self.assertGreater(committed_gen, int(state.get("generation", 0)))

        # DB 失败 + JSON 也写失败：必须显式报错，且状态保持原样（不标 pending）。
        faulty = self.install_faults()
        faulty.add_rule("INSERT INTO legacy_memory_map", action="raise")
        bot.fail_writes[self.memory_file] = 1
        with self.assertRaises(Exception):
            await bot._save_memory_entry({
                "rpid": "lost-2",
                "text": "两次落盘都失败的新记忆",
                "time": "2026-12-30 09:20",
                "source": "bilibili",
                "user_id": "42",
                "memory_type": "chat",
            })
        self.assertFalse(self.disk_state().get("pending"), "JSON 未落盘时不得把旧 JSON 标成新代次的恢复基线")
        self.assertEqual(_rpids(self.disk_json()), {"old-1"})

        faulty.clear_rules()
        bot.fail_writes.clear()
        restarted = self.new_bot(json.loads(Path(self.memory_file).read_text(encoding="utf-8")))
        await restarted._initialize_unified_memory()
        db_rows = await self.db_records()
        self.assertEqual(_rpids(db_rows), {"old-1", "committed-1"}, "已提交 DB 的新记录不得被旧 JSON 覆盖")
        self.assertEqual(_rpids(restarted._memory), {"old-1", "committed-1"})
        self.assertEqual(_rpids(self.disk_json()), {"old-1", "committed-1"}, "重启后必须按 DB 修复旧 JSON 备份")
        self.assertEqual(_comparable(db_rows), _comparable(self.disk_json()))
        self.assertEqual(_comparable(db_rows), _comparable(restarted._memory))

    # ── 日终取消：置 pending 前恢复基线不早于 DB 已提交代次 ──
    async def test_日终置pending前刷新恢复基线且取消后重启不丢新数据(self):
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        Path(self.consolidation_state).write_text(
            json.dumps({"bootstrap_all_longterm": True}), encoding="utf-8"
        )
        bot = await self.fresh_bot([{
            "rpid": "today-1",
            "text": "今天聊过的内容",
            "time": now,
            "source": "bilibili",
            "user_id": "42",
            "memory_type": "chat",
            "level": "today",
            "importance": 5,
        }])
        # 先制造「DB 已提交较新记录，但 JSON 备份仍停在旧代次」的窗口。
        bot.fail_writes[self.memory_file] = 1
        await bot._save_memory_entry({
            "rpid": "recent-2",
            "text": "刚提交到DB的新记录",
            "time": now,
            "source": "bilibili",
            "user_id": "42",
            "memory_type": "chat",
            "level": "recent",
            "importance": 7,
        })
        bot.fail_writes.clear()
        self.assertNotIn("recent-2", _rpids(self.disk_json()))
        committed_gen = await self.db_generation()

        entered = asyncio.Event()
        release = asyncio.Event()
        bot.llm_block = (entered, release)
        task = asyncio.create_task(bot._consolidation.run_daily())
        await asyncio.wait_for(entered.wait(), timeout=5)

        state = self.disk_state()
        backup = self.disk_json()
        self.assertTrue(state.get("pending"))
        self.assertIn("recent-2", _rpids(backup), "日终置 pending 前必须先把不早于已提交 DB 代次的 JSON 基线落盘")
        self.assertGreaterEqual(int(state.get("generation", -1)), committed_gen)
        self.assertEqual(int(state.get("generation", -1)), int(state.get("committed_generation", -2)))
        self.assertGreaterEqual(
            [path for path, _ in bot.write_attempts].count(self.memory_file), 1
        )

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        restarted = self.restart_from_disk()
        await restarted._initialize_unified_memory()
        db_rows = await self.db_records()
        self.assertEqual(_rpids(db_rows), {"today-1", "recent-2"}, "取消日终后重启不得丢失已提交记录")
        self.assertEqual(_rpids(restarted._memory), {"today-1", "recent-2"})
        self.assertEqual(_rpids(self.disk_json()), {"today-1", "recent-2"})
        self.assertEqual(_comparable(db_rows), _comparable(self.disk_json()))
        self.assertEqual(_comparable(db_rows), _comparable(restarted._memory))
        self.assertFalse(self.disk_state().get("pending"))

    # ── 日终成功：全部 JSON 写经协调器并提交同一代次 ──
    async def test_日终成功提交后DB与JSON同代次且清pending(self):
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        Path(self.consolidation_state).write_text(
            json.dumps({"bootstrap_all_longterm": True}), encoding="utf-8"
        )
        bot = await self.fresh_bot([{
            "rpid": "today-1",
            "text": "今天聊过的内容",
            "time": now,
            "source": "bilibili",
            "user_id": "42",
            "memory_type": "chat",
            "level": "today",
            "importance": 5,
        }])
        bot.llm_answer = json.dumps([
            {"rpid": "today-1", "importance": 8, "summary": "值得记住"}
        ], ensure_ascii=False)
        coordinator = bot._memory_backup_coordinator()
        before_writes = coordinator.backup_writes

        summary = await bot._consolidation.run_daily()
        self.assertIn("today-1", json.dumps(await self.db_records(), ensure_ascii=False))
        db_rows = await self.db_records()
        self.assertEqual(db_rows[0]["level"], "recent")
        self.assertEqual(int(db_rows[0]["importance"]), 8)
        self.assertGreater(coordinator.backup_writes, before_writes, "日终期间的备份写入必须经过协调器")
        state = self.disk_state()
        self.assertFalse(state.get("pending"))
        gen = await self.db_generation()
        self.assertGreater(gen, 0)
        self.assertEqual(int(state.get("generation", 0)), gen)
        self.assertEqual(int(state.get("committed_generation", 0)), gen)
        self.assertEqual(_comparable(db_rows), _comparable(self.disk_json()))
        self.assertTrue(summary)

    # ── 退出/取消：备份写入被取消后重启仍以已提交 DB 为准并修复 JSON ──
    async def test_取消备份写入后重启逐条一致(self):
        bot = await self.fresh_bot([self.base_records()[0]])
        import threading

        entered = threading.Event()
        release = threading.Event()
        original_save = bot._save_json

        def blocking_save(path, data):
            if str(path) == self.memory_file and not entered.is_set():
                entered.set()
                release.wait(timeout=5)
            return original_save(path, data)

        bot._save_json = blocking_save
        task = asyncio.create_task(bot._save_memory_entry({
            "rpid": "exit-1",
            "text": "退出窗口内已提交DB的记忆",
            "time": "2026-12-30 09:30",
            "source": "bilibili",
            "user_id": "42",
            "memory_type": "chat",
            "level": "recent",
            "importance": 7,
        }))
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.005)
        self.assertTrue(entered.is_set(), "应当进入后台备份写入")
        task.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)

        restarted = self.new_bot(json.loads(Path(self.memory_file).read_text(encoding="utf-8")))
        await restarted._initialize_unified_memory()
        db_rows = await self.db_records()
        self.assertIn("exit-1", _rpids(db_rows))
        self.assertEqual(_rpids(db_rows), {"old-1", "exit-1"})
        self.assertEqual(_rpids(restarted._memory), {"old-1", "exit-1"})
        self.assertEqual(_rpids(self.disk_json()), {"old-1", "exit-1"})
        self.assertEqual(_comparable(db_rows), _comparable(self.disk_json()))
        self.assertEqual(_comparable(db_rows), _comparable(restarted._memory))

    # ── 后台写入与删除竞争：不复活已删、不丢新增 ──
    async def test_后台写入与删除竞争最终一致(self):
        bot = await self.fresh_bot(self.base_records())

        async def add(rpid, text):
            await bot._save_memory_entry({
                "rpid": rpid,
                "text": text,
                "time": "2026-12-30 09:40",
                "source": "bilibili",
                "user_id": "42",
                "memory_type": "chat",
                "level": "recent",
                "importance": 7,
            })

        await asyncio.gather(
            add("new-a", "后台新增A"),
            bot._delete_memory_by_rpid("old-1"),
            add("new-b", "后台新增B"),
            bot._delete_memory_by_rpid("old-2"),
            add("new-c", "后台新增C"),
        )
        expected = {"new-a", "new-b", "new-c"}
        db_rows = await self.db_records()
        self.assertEqual(_rpids(db_rows), expected)
        self.assertEqual(_rpids(bot._memory), expected)
        self.assertEqual(_rpids(self.disk_json()), expected)
        self.assertEqual(_comparable(db_rows), _comparable(self.disk_json()))

        restarted = self.restart_from_disk()
        await restarted._initialize_unified_memory()
        self.assertEqual(_rpids(await self.db_records()), expected, "重启后已删除记录不得复活")
        self.assertEqual(_rpids(restarted._memory), expected)
        self.assertEqual(_rpids(self.disk_json()), expected)

    # ── 旧快照不能覆盖较新直写 ──
    async def test_旧快照晚提交不能覆盖较新直写(self):
        bot = await self.fresh_bot([self.base_records()[0]])
        coordinator = bot._memory_backup_coordinator()
        old_snapshot = copy.deepcopy(bot._memory_backup_records(bot._memory))
        old_generation = coordinator.next_generation()

        await bot._save_memory_entry({
            "rpid": "newer-1",
            "text": "较新的直写内容",
            "time": "2026-12-30 09:50",
            "source": "bilibili",
            "user_id": "42",
            "memory_type": "chat",
            "level": "recent",
            "importance": 7,
        })
        self.assertEqual(_rpids(self.disk_json()), {"old-1", "newer-1"})
        rejected = await coordinator.awrite_backup(old_snapshot, old_generation)
        self.assertFalse(rejected, "代次更旧的快照必须被拒绝")
        self.assertEqual(_rpids(self.disk_json()), {"old-1", "newer-1"}, "旧快照不得覆盖较新的已提交内容")
        self.assertGreaterEqual(coordinator.stale_rejections, 1)

    # ── 初始化降级标记：旧 JSON 不得因 pending 分配更高代次反过来覆盖较新 DB ──
    async def test_初始化失败降级标记不能把旧JSON抬到新DB代次之上(self):
        bot = await self.fresh_bot([self.base_records()[0]])
        await bot._save_memory_entry({
            "rpid": "newer-1",
            "text": "已提交到DB的新记录",
            "time": "2026-12-30 10:10",
            "source": "bilibili",
            "user_id": "u1",
            "memory_type": "chat",
            "level": "recent",
            "importance": 7,
        })
        committed_gen = await self.db_generation()
        self.assertEqual(_rpids(self.disk_json()), {"old-1", "newer-1"})

        # 模拟启动迁移异常后的降级路径：内存与磁盘旧 JSON 缺少 newer-1。
        old_raw = [self.base_records()[0]]
        Path(self.memory_file).write_text(json.dumps(old_raw, ensure_ascii=False), encoding="utf-8")
        bot._memory = [bot._normalize_memory_entry(item) for item in old_raw]
        bot._mark_memory_sync_pending("simulated init failure")
        state = self.disk_state()
        self.assertTrue(state.get("pending"))
        self.assertLessEqual(int(state.get("generation", committed_gen)), committed_gen)

        restarted = self.new_bot([dict(item) for item in bot._memory])
        await restarted._initialize_unified_memory()
        db_rows = await self.db_records()
        self.assertEqual(_rpids(db_rows), {"old-1", "newer-1"}, "降级 pending 不得用旧 JSON 覆盖较新 DB")
        self.assertEqual(_rpids(restarted._memory), {"old-1", "newer-1"})
        self.assertEqual(_rpids(self.disk_json()), {"old-1", "newer-1"})
        self.assertFalse(self.disk_state().get("pending"))

    # ── 待恢复 JSON 替换 DB 失败后的降级：保留较新 pending 代次，恢复数据不丢 ──
    async def test_待恢复JSON替换DB失败后降级仍保留较新pending代次(self):
        bot0 = await self.fresh_bot([self.base_records()[0]])
        old_gen = await self.db_generation()
        newer = [{
            "rpid": "new-b",
            "text": "待恢复基线里的较新记录",
            "time": "2026-12-30 10:20",
            "source": "bilibili",
            "user_id": "u1",
            "memory_type": "chat",
            "level": "recent",
            "importance": 7,
        }]
        Path(self.memory_file).write_text(json.dumps(newer, ensure_ascii=False), encoding="utf-8")
        pending_gen = old_gen + 3
        Path(self.state_file).write_text(json.dumps({
            "pending": True,
            "reason": "先前单条写失败",
            "updated_at": "2026-12-30 10:21:00",
            "generation": pending_gen,
            "committed_generation": old_gen,
        }, ensure_ascii=False), encoding="utf-8")

        faulty = self.install_faults()
        faulty.add_rule("INSERT INTO legacy_memory_map", action="raise")
        boot = self.new_bot(records=[])
        with self.assertRaises(Exception):
            await boot._initialize_unified_memory()
        self.assertEqual(_rpids(await self.db_records()), {"old-1"}, "恢复替换失败时 DB 保持不变")
        self.assertEqual(await self.db_generation(), old_gen)

        # 模拟 main 的降级路径：回退读旧 JSON，并标记 pending 供下次启动重试。
        boot._load_legacy_memory_json()
        boot._mark_memory_sync_pending("simulated migration failure")
        state = self.disk_state()
        self.assertTrue(state.get("pending"))
        self.assertEqual(int(state.get("generation", 0)), pending_gen, "降级不得把较新 pending 代次降回旧 DB 代次")

        faulty.clear_rules()
        restarted = self.new_bot(json.loads(Path(self.memory_file).read_text(encoding="utf-8")))
        await restarted._initialize_unified_memory()
        db_rows = await self.db_records()
        self.assertEqual(_rpids(db_rows), {"new-b"}, "下次启动必须继续按较新恢复基线替换旧 DB")
        self.assertEqual(_rpids(restarted._memory), {"new-b"})
        self.assertEqual(_rpids(self.disk_json()), {"new-b"})
        self.assertFalse(self.disk_state().get("pending"))


if __name__ == "__main__":
    unittest.main()
