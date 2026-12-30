"""统一记忆备份协调器：把对 MEMORY_FILE 的全部写入收口到一处，并携带恢复代次。

设计约束（P1-B2）：
- 所有 ``memory.json`` 写入都经 ``MemoryBackupCoordinator``；它不获取、也不重入
  ``_memory_write_lock``，由异步外层（持有写锁的调用方）串行调用。
- 同步辅助（日终清算内部）只调用同步方法 ``checkpoint``/``begin_pending_sync``，
  不在同步函数里 ``await``；耗时的备份写盘在异步路径里仍交给 ``asyncio.to_thread``。
- 代次：每次逻辑记忆变更分配严格递增的 generation。SQLite 在更新 legacy 记忆的同一
  事务里写入 ``kv.unified_memory_generation``；JSON 备份与同步状态记录同一代次。
- 提交顺序：
  1. DB 成功：以 DB 为准 -> 写 JSON（失败只告警，不把旧 JSON 标成待恢复）-> 清 pending。
  2. DB 失败：先写 JSON 恢复基线并核对落地 -> 再写 pending 标记其代次与摘要；
     JSON 未落盘时绝不把旧 JSON 标成新代次的恢复基线。
  3. 日终置 pending 前：先确保 JSON 基线不早于已提交 DB 代次，再标 pending。
  4. 旧代次快照（generation 小于已写入备份代次）被拒绝，不能覆盖较新直写。
- 启动恢复：pending 且其代次高于已提交 DB 代次时才用 JSON 恢复；DB 代次不早于
  pending 时代次，说明 DB 已提交，旧 JSON/pending 不得覆盖较新 DB。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
from datetime import datetime

from .safe_logger import logger


DB_GENERATION_KEY = "unified_memory_generation"


class MemoryBackupError(RuntimeError):
    """记忆备份恢复基线无法可靠落盘/标记时抛出，不静默吞掉双重失败。"""


class MemoryBackupStaleError(MemoryBackupError):
    """尝试提交代次更旧的快照。"""


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return int(default)


def payload_digest(records):
    """对备份载荷做稳定摘要，用于核对 JSON 是否与记录的代次一致。"""
    try:
        serialized = json.dumps(
            records,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        serialized = json.dumps(records, ensure_ascii=False, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class MemoryBackupCoordinator:
    """单实例记忆备份协调器（由 MemoryMixin 懒创建并持有）。"""

    def __init__(self, bot, memory_file, state_file):
        self.bot = bot
        self.memory_file = str(memory_file)
        self.state_file = str(state_file)
        self._guard = threading.RLock()
        self._loaded = False
        self._generation = 0
        self._committed = 0
        self._db_generation = 0
        self._backup = 0
        self._pending = False
        self._digest = ""
        self._backup_size = None
        self._backup_mtime_ns = None
        self._state = {}
        self._last_error = None
        # 诊断/可观测计数（测试与日志用）。
        self.backup_writes = 0
        self.state_writes = 0
        self.stale_rejections = 0

    # ── 只读属性 ────────────────────────────────────────────────────────────
    @property
    def loaded(self):
        return self._loaded

    @property
    def pending(self):
        return bool(self._pending)

    @property
    def generation(self):
        return self._generation

    @property
    def committed_generation(self):
        return self._committed

    @property
    def db_generation(self):
        return self._db_generation

    @property
    def backup_generation(self):
        return self._backup

    @property
    def state_generation(self):
        state = self._state if isinstance(self._state, dict) else {}
        return _as_int(state.get("generation", state.get("backup_generation", 0)))

    @property
    def last_error(self):
        return self._last_error

    def state_snapshot(self):
        return dict(self._state) if isinstance(self._state, dict) else {}

    # ── 状态读取与初始化 ────────────────────────────────────────────────────
    def _read_state_sync(self):
        try:
            data = self.bot._load_json(self.state_file, {})
        except Exception as exc:  # 读取状态失败不阻断 DB 规范库
            self._last_error = exc
            logger.warning(f"[BiliBot] 读取记忆同步状态失败: {exc}")
            return {}
        return dict(data) if isinstance(data, dict) else {}

    def _absorb(self, state, db_generation):
        state = dict(state) if isinstance(state, dict) else {}
        state_gen = _as_int(state.get("generation", state.get("backup_generation", 0)))
        committed = _as_int(state.get("committed_generation", 0))
        with self._guard:
            self._state = state
            self._pending = bool(state.get("pending"))
            self._backup = max(0, state_gen)
            self._generation = max(self._generation, state_gen, int(db_generation or 0), committed)
            self._db_generation = max(0, int(db_generation or 0))
            self._committed = self._db_generation
            self._digest = str(state.get("digest") or "")
            self._backup_size = state.get("backup_size")
            self._backup_mtime_ns = state.get("backup_mtime_ns")
            self._loaded = True

    def load_sync(self):
        """不访问异步 DB 的兜底加载（仅用于无法 await 的降级标记路径）。"""
        if self._loaded:
            return self
        state = self._read_state_sync()
        committed = _as_int(state.get("committed_generation", 0))
        self._absorb(state, committed)
        return self

    async def aload(self, layered=None):
        if self._loaded:
            return self
        state = self._read_state_sync()
        layered = layered or getattr(self.bot, "layered_runtime", None)
        db_generation = 0
        if layered is not None and getattr(layered, "is_open", False):
            try:
                db_generation = _as_int(
                    await layered.db.kv_get(DB_GENERATION_KEY, 0)
                )
            except Exception as exc:
                self._last_error = exc
                logger.warning(f"[BiliBot] 读取记忆已提交代次失败: {exc}")
        self._absorb(state, db_generation)
        return self

    # ── 代次 ────────────────────────────────────────────────────────────────
    def next_generation(self):
        with self._guard:
            generation = max(1, self._generation + 1, self._committed + 1, self._backup + 1)
            self._generation = generation
            return generation

    def ensure_generation_at_least(self, generation):
        """恢复已有代次时保证后续分配不回退。"""
        with self._guard:
            self._generation = max(self._generation, _as_int(generation))

    # ── 备份/状态写盘原语（同步） ───────────────────────────────────────────
    def _write_backup_sync(self, records, generation):
        generation = _as_int(generation)
        with self._guard:
            if generation < self._backup:
                error = MemoryBackupStaleError(
                    f"拒绝旧代次快照 {generation} < 已写入代次 {self._backup}"
                )
                self.stale_rejections += 1
                self._last_error = error
                logger.warning(f"[BiliBot] {error}")
                return False, error
            self.backup_writes += 1
            try:
                self.bot._save_json(self.memory_file, records)
            except Exception as exc:
                self._last_error = exc
                logger.warning(f"[BiliBot] memory.json 备份写入失败（代次 {generation}）: {exc}")
                return False, exc
            digest = payload_digest(records)
            size = None
            mtime_ns = None
            try:
                stat = os.stat(self.memory_file)
                size = int(stat.st_size)
                mtime_ns = int(stat.st_mtime_ns)
            except OSError:
                # 测试替身可能只记录到内存/字典；真实文件写成功后总能取得 stat。
                pass
            self._backup = generation
            self._digest = digest
            self._backup_size = size
            self._backup_mtime_ns = mtime_ns
            self._generation = max(self._generation, generation)
            self._last_error = None
            return True, None

    async def awrite_backup(self, records, generation):
        """代次保护下的纯备份写入；旧快照返回 False 且不改动磁盘。"""
        ok, _error = await asyncio.to_thread(self._write_backup_sync, records, generation)
        return bool(ok)

    def _write_state_sync(self, payload):
        with self._guard:
            self.state_writes += 1
            try:
                self.bot._save_json(self.state_file, payload)
            except Exception as exc:
                self._last_error = exc
                logger.warning(f"[BiliBot] 同步记忆状态写入失败: {exc}")
                return False
            self._state = dict(payload)
            return True

    def _build_state(
        self,
        *,
        pending,
        generation,
        reason="",
        committed=None,
        digest=None,
        size="__current__",
        mtime="__current__",
    ):
        return {
            "pending": bool(pending),
            "reason": str(reason or "")[:300],
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "generation": int(generation),
            "committed_generation": int(
                self._committed if committed is None else committed
            ),
            "digest": self._digest if digest is None else digest,
            "backup_size": self._backup_size if size == "__current__" else size,
            "backup_mtime_ns": (
                self._backup_mtime_ns if mtime == "__current__" else mtime
            ),
        }

    def backup_matches(self, records, generation, allow_pending=False):
        """JSON 备份是否正是 records 且处于 generation（文件未被外部改动）。"""
        generation = _as_int(generation)
        if not allow_pending and self._pending:
            return False
        with self._guard:
            if self._backup != generation:
                return False
            if self._digest != payload_digest(records):
                return False
            has_stat = self._backup_size is not None or self._backup_mtime_ns is not None
            if has_stat:
                try:
                    stat = os.stat(self.memory_file)
                except OSError:
                    return False
                if self._backup_size is not None and int(stat.st_size) != int(self._backup_size):
                    return False
                if (
                    self._backup_mtime_ns is not None
                    and int(stat.st_mtime_ns) != int(self._backup_mtime_ns)
                ):
                    return False
            return True

    # ------------------------------------------------------------------
    #  DB 成功后的提交（异步外层设检查点）
    # ------------------------------------------------------------------
    async def acommit_success(self, records, generation):
        """SQLite 已在 generation 上原子提交；同步 JSON 备份并清 pending。

        JSON 写盘失败不回退 DB 提交，也不把旧 JSON 标为待恢复：DB 的已提交代次
        更高，下次写入或重启会按 DB 修复备份。返回备份是否写成。
        """
        generation = _as_int(generation)
        with self._guard:
            self._committed = max(self._committed, generation)
            self._generation = max(self._generation, generation)
            self._pending = False
        ok, error = await asyncio.to_thread(self._write_backup_sync, records, generation)
        if ok:
            payload = self._build_state(pending=False, generation=generation, reason="")
            state_ok = await asyncio.to_thread(self._write_state_sync, payload)
            if not state_ok:
                logger.warning(
                    "[BiliBot] 记忆备份已写成但同步状态写失败；DB 已提交代次仍为权威"
                )
            return True
        if error is not None and not isinstance(error, MemoryBackupStaleError):
            # DB 已提交，状态保留旧 backup 代次但标 pending=False、committed=新代次。
            payload = self._build_state(
                pending=False,
                generation=self._backup,
                reason=f"backup write failed: {error}",
                committed=generation,
            )
            await asyncio.to_thread(self._write_state_sync, payload)
        return False

    # ------------------------------------------------------------------
    #  DB 失败后的补偿：先 JSON，后 pending（异步外层）
    # ------------------------------------------------------------------
    async def afail_and_mark_pending(self, records, generation, db_error):
        """SQLite 写失败：先把待恢复快照落到 JSON，落地后再标记 pending 代次。

        任一环节落盘失败都会抛 MemoryBackupError（不把旧 JSON 标成新代次基线）。
        """
        generation = _as_int(generation)
        with self._guard:
            self._generation = max(self._generation, generation)
        ok, backup_error = await asyncio.to_thread(
            self._write_backup_sync, records, generation
        )
        if not ok:
            raise MemoryBackupError(
                "SQLite 写入失败且 memory.json 恢复基线落盘失败："
                f"db={type(db_error).__name__}: {db_error}; "
                f"backup={backup_error}"
            ) from backup_error
        with self._guard:
            self._pending = True
        payload = self._build_state(
            pending=True,
            generation=generation,
            reason=f"{type(db_error).__name__}: {db_error}",
        )
        state_ok = await asyncio.to_thread(self._write_state_sync, payload)
        if not state_ok:
            raise MemoryBackupError(
                "记忆 JSON 已落盘，但待同步恢复标记写入失败："
                f"{self._last_error}"
            ) from self._last_error
        return True

    # ------------------------------------------------------------------
    #  日终/同步辅助：只做同步文件写，不在同步函数里 await
    # ------------------------------------------------------------------
    def checkpoint(self, records, reason=""):
        """白天终/手工迁移的同步检查点：分配新代次，先写 JSON，再标 pending。"""
        generation = self._generation + 1
        generation = max(generation, self._committed + 1, self._backup + 1, 1)
        with self._guard:
            self._generation = generation
        ok, error = self._write_backup_sync(records, generation)
        if not ok:
            raise MemoryBackupError(
                f"记忆检查点 JSON 落盘失败（代次 {generation}）: {error}"
            ) from error
        with self._guard:
            self._pending = True
        payload = self._build_state(
            pending=True,
            generation=generation,
            reason=reason or "pending memory backup",
        )
        state_ok = self._write_state_sync(payload)
        if not state_ok:
            raise MemoryBackupError(
                f"记忆检查点待同步标记写入失败（代次 {generation}）: {self._last_error}"
            ) from self._last_error
        return generation

    def begin_pending_sync(self, records, reason=""):
        """日终开始：先保证 JSON 恢复基线不早于已提交 DB 代次，再置 pending。"""
        with self._guard:
            base = max(self._committed, self._backup)
        if base <= 0:
            base = self._generation + 1
            with self._guard:
                self._generation = max(self._generation, base)
        if not self.backup_matches(records, base, allow_pending=True):
            ok, error = self._write_backup_sync(records, base)
            if not ok:
                raise MemoryBackupError(
                    f"日终开始前刷新恢复基线失败（代次 {base}）: {error}"
                ) from error
        with self._guard:
            self._pending = True
        payload = self._build_state(
            pending=True, generation=base, reason=reason or "pending memory backup"
        )
        state_ok = self._write_state_sync(payload)
        if not state_ok:
            raise MemoryBackupError(
                f"日终 pending 标记写入失败（代次 {base}）: {self._last_error}"
            ) from self._last_error
        return base

    def mark_pending_sync(self, records, reason=""):
        """显式降级标记：先写当前快照 JSON 再标 pending。"""
        self.load_sync()
        with self._guard:
            committed = self._committed
            backup = self._backup
            already_pending = self._pending
        if already_pending:
            # 已有待恢复基线（例如待同步 JSON 替换 DB 失败后降级）：保留其代次与
            # 摘要，仅更新原因；不能把较新的恢复代次降回旧 DB 代次而丢待恢复数据。
            generation = backup if backup > 0 else self.state_generation
            with self._guard:
                self._pending = True
            payload = self._build_state(
                pending=True,
                generation=generation,
                reason=reason or "memory sync pending",
            )
            if not self._write_state_sync(payload):
                raise MemoryBackupError(
                    f"记忆降级 pending 标记写入失败: {self._last_error}"
                ) from self._last_error
            return generation
        if committed > 0:
            # DB 已有已提交代次：启动失败后的降级标记只能停在不超过 DB 的旧代次，
            # 不能再为回退用的旧 JSON 分配更高代次反过来覆盖较新的规范库。
            generation = min(backup, committed) if backup > 0 else committed
            with self._guard:
                self._pending = True
            payload = self._build_state(
                pending=True,
                generation=generation,
                reason=reason or "memory sync pending",
            )
            if not self._write_state_sync(payload):
                raise MemoryBackupError(
                    f"记忆降级 pending 标记写入失败: {self._last_error}"
                ) from self._last_error
            return generation
        return self.checkpoint(records, reason or "memory sync pending")

    def clear_pending_sync(self, reason=""):
        self.load_sync()
        with self._guard:
            self._pending = False
        payload = self._build_state(
            pending=False, generation=self._backup, reason=reason or ""
        )
        return self._write_state_sync(payload)

    async def aclear_pending(self, generation=None, reason=""):
        """规范库已同步时仅清 pending（不重写已验证一致的 JSON）。"""
        with self._guard:
            self._pending = False
            if generation is not None:
                gen = _as_int(generation)
                self._committed = max(self._committed, gen)
                self._db_generation = max(self._db_generation, gen)
        payload = self._build_state(
            pending=False, generation=self._backup, reason=reason or ""
        )
        return await asyncio.to_thread(self._write_state_sync, payload)
