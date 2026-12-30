"""记忆系统：存储、检索、压缩、上下文构建。

上下文优先级（评论回复场景）：
  第一层（主上下文）：永久记忆 + 视频/动态内容 + 本评论区所有对话(oid) + 当前评论线(thread)
  第二层（认识这人）：用户画像/印象（不拉聊天记录）
  第三层（相关调取）：全局语义搜索（高阈值，不相关不注入）
"""
import asyncio
import hashlib
import heapq
import re
import json
import math
import os
from array import array
from datetime import datetime
from .safe_logger import logger
from .security import readable_scopes
from .evidence import has_watchable_evidence, is_preview_record
from .memory_backup import (
    DB_GENERATION_KEY,
    MemoryBackupCoordinator,
)
from .config import (
    MAX_SEMANTIC_RESULTS, MEMORY_FILE, MEMORY_SYNC_STATE_FILE, PERMANENT_MEMORY_FILE,
    THREAD_COMPRESS_THRESHOLD,
    OID_COMPRESS_THRESHOLD, OID_KEEP_RECENT,
    USER_MEMORY_COMPRESS_THRESHOLD, USER_MEMORY_KEEP_RECENT,
    USER_PROFILE_FILE,
    WATCH_LOG_FILE, COMMENTED_FILE, VIDEO_MEMORY_FILE, EXTERNAL_MEMORY_FILE,
    SEEN_VIDEOS_FILE,
)

def _dot(left, right):
    """Python 3.10/3.11 的点积回退（3.12+ 用 math.sumprod）。"""
    return sum(x * y for x, y in zip(left, right))


try:  # Python 3.12+ 的 C 级点积
    from math import sumprod as _sumprod
except ImportError:  # Python 3.10/3.11 兼容回退（仓库 requires-python >=3.10）
    _sumprod = _dot


class MemoryMixin:
    """记忆的增删改查、语义搜索、压缩与上下文构建。"""

    # ══════════════════════════════════════
    #  归一化 & 基础
    # ══════════════════════════════════════
    def _normalize_memory_entry(self, record):
        rec = dict(record)
        if not rec.get("memory_type"):
            thread_id = str(rec.get("thread_id", ""))
            text = str(rec.get("text", ""))
            if thread_id == "dynamic" or "Bot发了一条动态" in text:
                rec["memory_type"] = "dynamic"
            elif thread_id.startswith("video:") or thread_id == "proactive_watch" or "Bot看了视频" in text or "视频分析记忆" in text:
                rec["memory_type"] = "video"
            elif text.startswith("[记忆压缩]") or text.startswith("[评论区总结]"):
                rec["memory_type"] = "user_summary"
            else:
                rec["memory_type"] = "chat"
        # level 归一化：无 level 的旧记忆保持不设（由 consolidation 迁移处理）
        # 注意：不要 setdefault("level", None)，那会导致迁移检测 key 存在而跳过
        return rec

    @staticmethod
    def _memory_timestamp(value):
        if isinstance(value, (int, float)):
            return float(value)
        raw = str(value or "").strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw[:19], fmt).timestamp()
            except ValueError:
                continue
        return datetime.now().timestamp()

    def _video_memory_windows(self):
        config = getattr(self, "config", {}) or {}
        try:
            detail_days = max(1, min(60, int(config.get("VIDEO_MEMORY_DETAIL_DAYS", 15) or 15)))
        except (TypeError, ValueError):
            detail_days = 15
        try:
            fade_days = max(30, min(730, int(config.get("VIDEO_MEMORY_FADE_DAYS", 90) or 90)))
        except (TypeError, ValueError):
            fade_days = 90
        return detail_days, max(detail_days, fade_days)

    def _video_memory_stage_at(self, record, now_ts=None):
        """Return detail/long_term/faded without mutating the memory."""
        explicit = str(record.get("video_memory_stage") or "").strip()
        if explicit == "faded":
            return "faded"
        created_at = self._memory_timestamp(
            record.get("created_at") or record.get("time")
        )
        detail_days, fade_days = self._video_memory_windows()
        current = float(now_ts if now_ts is not None else datetime.now().timestamp())
        try:
            detail_until = float(record.get("video_detail_until"))
        except (TypeError, ValueError, OverflowError):
            detail_until = created_at + detail_days * 86400
        try:
            fade_after = float(record.get("video_fade_after"))
        except (TypeError, ValueError, OverflowError):
            fade_after = created_at + fade_days * 86400
        fade_after = max(detail_until, fade_after)
        if current >= fade_after:
            return "faded"
        if current >= detail_until:
            return "long_term"
        return explicit if explicit in {"detail", "long_term"} else "detail"

    def _memory_recall_weight(self, record):
        """Reduce unsolicited recall of older video memories."""
        if self._normalize_memory_entry(record).get("memory_type") != "video":
            return 1.0
        return {
            "detail": 1.0,
            "long_term": 0.68,
            # 三个月后只在高度相关时偶尔浮现；永久 BV 去重由 seen_videos 独立负责。
            "faded": 0.52,
        }.get(self._video_memory_stage_at(record), 1.0)

    _EMBEDDING_NORM_CACHE_LIMIT = 4096

    def _semantic_cosine_scorer(self, query_embedding):
        """返回 ``cosine(embedding)``；沿用被替换的 ``_cosine_similarity``。

        向量快速路径（B5）：查询模长只算一次，候选模长按 embedding 对象身份缓存在
        实例上（只对仍指向同一列表对象的记录复用；候选被替换/删除时旧条目不再命中，
        缓存有上限并整体清空），打分用 ``math.sumprod``（旧解释器回退到 Python 求和）。
        若子类/测试改写了 ``_cosine_similarity``，仍然逐条调用替换后的实现。
        """
        current = getattr(self, "_cosine_similarity", None)
        stock = (
            current is not None
            and str(getattr(current, "__module__", "")).endswith("vision")
            and getattr(current, "__qualname__", "") == "VisionMixin._cosine_similarity"
        )
        if not stock:
            return lambda embedding: current(query_embedding, embedding)
        q_len = len(query_embedding)
        q_norm = math.sqrt(_sumprod(query_embedding, query_embedding)) if q_len else 0.0
        cache = getattr(self, "_embedding_norm_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._embedding_norm_cache = cache
        limit = self._EMBEDDING_NORM_CACHE_LIMIT

        def cosine(embedding):
            if not embedding or len(embedding) != q_len:
                return 0
            if not q_norm:
                return 0
            key = id(embedding)
            entry = cache.get(key)
            if entry is not None and entry[0] is embedding and entry[1] == len(embedding):
                norm = entry[2]
            else:
                norm = math.sqrt(_sumprod(embedding, embedding))
                if len(cache) >= limit:
                    cache.clear()
                cache[key] = (embedding, len(embedding), norm)
            if not norm:
                return 0
            return _sumprod(query_embedding, embedding) / (q_norm * norm)

        return cosine

    def _rank_semantic_candidates(self, query_embedding, candidates, limit):
        """按「余弦相似度 × 回忆权重」稳定取前 ``limit`` 条：[(score, record), ...]。

        与旧实现 ``sorted(scored, reverse=True)[:limit]`` 等价：分数相同按候选原顺序，
        零向量/维度不一致得 0 分；阈值过滤由调用方在结果上做，语义不变。
        """
        cosine = self._semantic_cosine_scorer(query_embedding)
        scored = [
            (cosine(m["embedding"]) * self._memory_recall_weight(m), m)
            for m in candidates
        ]
        # 只保留仍指向当前候选 embedding 的模长缓存：记忆被替换/删除后不再持有旧向量，
        # 常驻规模随当前候选数而不是历史写入量增长。
        cache = getattr(self, "_embedding_norm_cache", None)
        if isinstance(cache, dict) and len(cache) > max(64, 2 * len(candidates) + 32):
            keep = {}
            for m in candidates:
                embedding = m.get("embedding")
                if not isinstance(embedding, (list, tuple)):
                    continue
                entry = cache.get(id(embedding))
                if entry is not None and entry[0] is embedding and entry[1] == len(embedding):
                    keep[id(embedding)] = entry
            self._embedding_norm_cache = keep
        if not scored:
            return []
        if limit is None:
            top_n = len(scored)
        else:
            try:
                top_n = int(limit)
            except (TypeError, ValueError):
                top_n = len(scored)
            if top_n < 0:
                top_n = max(0, len(scored) + top_n)
        if top_n <= 0:
            return []
        return heapq.nlargest(top_n, scored, key=lambda pair: pair[0])

    def _prepare_memory_entry(self, record):
        rec = self._normalize_memory_entry(record)
        if not rec.get("rpid"):
            stable = {
                key: value
                for key, value in rec.items()
                if key not in {"embedding", "_sqlite_id", "created_at"}
            }
            digest = hashlib.sha256(
                json.dumps(stable, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:24]
            rec["rpid"] = f"legacy_{digest}"
        source = str(rec.get("source") or "").strip().lower()
        thread_id = str(rec.get("thread_id") or "").strip().lower()
        memory_type = str(rec.get("memory_type") or "chat").strip().lower()
        known_scopes = {
            "bili_comment", "bili_dm", "bili_live", "qq_group", "qq_private",
            "admin", "background", "proactive", "self", "analytics",
        }
        requested_scope = str(rec.get("scope") or "").strip()
        if requested_scope in known_scopes:
            scope = requested_scope
        elif "private" in source or thread_id.startswith("private:"):
            scope = "bili_dm"
        elif "live" in source or thread_id.startswith("live:"):
            scope = "bili_live"
        elif source.startswith("qq_private"):
            scope = "qq_private"
        elif source.startswith("qq"):
            scope = "qq_group"
        elif memory_type in {"video", "dynamic", "bangumi"} or source in {
            "proactive", "tool_watch", "private_share", "private_tool"
        }:
            scope = "proactive"
        elif str(rec.get("user_id") or "") == "self":
            scope = "self"
        else:
            scope = "bili_comment"
        rec["scope"] = scope
        uid = str(rec.get("user_id") or "").strip()
        if not rec.get("actor_id"):
            if uid == "self":
                rec["actor_id"] = "sys:self"
            elif uid:
                platform = "qq" if scope.startswith("qq_") else "bili"
                rec["actor_id"] = f"{platform}:{uid}"
        rec["created_at"] = self._memory_timestamp(rec.get("created_at") or rec.get("time"))
        if memory_type == "video":
            detail_days, fade_days = self._video_memory_windows()
            rec.setdefault("video_detail_until", rec["created_at"] + detail_days * 86400)
            rec.setdefault("video_fade_after", rec["created_at"] + fade_days * 86400)
            rec.setdefault("video_memory_stage", self._video_memory_stage_at(rec))
            trace = str(
                rec.get("video_summary")
                or rec.get("summary")
                or rec.get("review")
                or rec.get("text")
                or ""
            ).strip()
            if trace:
                rec.setdefault("video_summary", trace[:180].rstrip())
        promoted_at = rec.get("promoted_at")
        if promoted_at and not rec.get("promoted_at_ts"):
            rec["promoted_at_ts"] = self._memory_timestamp(promoted_at)
        return rec

    @staticmethod
    def _memory_backup_records(records):
        result = []
        for item in records:
            clean = dict(item)
            clean.pop("_sqlite_id", None)
            result.append(clean)
        return result

    def _memory_backup_coordinator(self):
        """返回本实例的唯一备份协调器（懒创建；路径变化时重建）。"""
        coordinator = getattr(self, "_memory_backup_state", None)
        if (
            coordinator is None
            or coordinator.memory_file != str(MEMORY_FILE)
            or coordinator.state_file != str(MEMORY_SYNC_STATE_FILE)
        ):
            coordinator = MemoryBackupCoordinator(
                self, MEMORY_FILE, MEMORY_SYNC_STATE_FILE
            )
            self._memory_backup_state = coordinator
        return coordinator

    def _checkpoint_memory_backup(self, reason=""):
        """同步检查点：已持有统一记忆写锁时直接复用，不重入异步锁、不做 await。"""
        return self._memory_backup_coordinator().checkpoint(
            self._memory_backup_records(self._memory), reason
        )

    def _begin_memory_backup_pending(self, reason=""):
        """日终开始：先确保 JSON 恢复基线不早于已提交 DB 代次，再置 pending。"""
        return self._memory_backup_coordinator().begin_pending_sync(
            self._memory_backup_records(self._memory), reason
        )

    def _load_legacy_memory_json(self):
        """SQLite 不可用时的兼容降级：从 memory.json 载入内存视图。"""
        self._memory = [
            self._normalize_memory_entry(item)
            for item in self._load_json(MEMORY_FILE, [])
            if isinstance(item, dict)
        ]
        return self._memory

    @staticmethod
    def _canonical_legacy_view(item):
        """按 SQLite load_legacy 的规范字段投影已准备记录（避免二次全表重建）。"""
        rec = dict(item)
        rec.pop("_sqlite_id", None)
        rec["rpid"] = str(rec.get("rpid") or "")
        rec["text"] = str(rec.get("text") or "").strip()
        rec["scope"] = str(rec.get("scope") or "bili_comment")
        rec["memory_type"] = str(rec.get("memory_type") or "chat")
        rec["level"] = str(rec.get("level") or "recent")
        try:
            importance = int(rec.get("importance", 5))
        except (TypeError, ValueError, OverflowError):
            importance = 5
        rec["importance"] = max(1, min(10, importance))
        try:
            rec["value_score"] = float(rec.get("value_score", 0.5))
        except (TypeError, ValueError, OverflowError):
            rec["value_score"] = 0.5
        try:
            rec["privacy"] = int(rec.get("privacy", 0))
        except (TypeError, ValueError, OverflowError):
            rec["privacy"] = 0
        try:
            rec["confidence"] = float(rec.get("confidence", 0.5))
        except (TypeError, ValueError, OverflowError):
            rec["confidence"] = 0.5
        try:
            rec["created_at"] = float(rec.get("created_at"))
        except (TypeError, ValueError, OverflowError):
            rec["created_at"] = MemoryMixin._memory_timestamp(rec.get("time"))
        embedding = rec.get("embedding")
        if isinstance(embedding, (list, tuple)) and embedding:
            try:
                values = array("f", (float(value) for value in embedding))
                rec["embedding"] = [float(value) for value in values]
                rec["embedding_model"] = str(rec.get("embedding_model") or "legacy")
            except (TypeError, ValueError, OverflowError):
                rec.pop("embedding", None)
        else:
            rec.pop("embedding", None)
        return rec

    def _mark_memory_sync_pending(self, reason=""):
        """降级标记：经协调器先落当前记忆 JSON 恢复基线，再写 pending。"""
        return self._memory_backup_coordinator().mark_pending_sync(
            self._memory_backup_records(self._memory), reason
        )

    def _clear_memory_sync_pending(self):
        return self._memory_backup_coordinator().clear_pending_sync()

    async def _initialize_unified_memory(self):
        """统一记忆启动：先判定权威来源，再只加载一次。

        - 首次/旧库映射为空：把 memory.json 作为旧数据源原子迁入 SQLite，随后直接
          使用已准备记录，不再 load_legacy 全表重建覆写；
        - pending 且其代次高于已提交 DB 代次：JSON 是较新恢复基线，原子替换旧 DB；
        - 其余正常启动：SQLite 为规范库，只加载一次，不先读 JSON；若 JSON 备份
          与 DB 同代次且内容/文件未变则不重写它。
        """
        layered = getattr(self, "layered_runtime", None)
        if layered is None or not layered.is_open:
            return False
        lock = getattr(self, "_memory_write_lock", None)
        if lock is None:
            lock = self._memory_write_lock = asyncio.Lock()
        async with lock:
            coordinator = self._memory_backup_coordinator()
            await coordinator.aload(layered)
            db_generation = coordinator.db_generation
            state_generation = coordinator.state_generation
            pending = coordinator.pending
            migrated = bool(await layered.db.kv_get("unified_memory_v2_ready", False))
            mapped_count = await layered.memories.legacy_count()
            replay_pending = bool(
                pending and (db_generation <= 0 or db_generation < state_generation)
            )
            # 旧版状态没有 generation：pending 且 DB 没有已提交代次时沿用旧恢复语义。
            needs_legacy_source = bool(
                replay_pending or (not migrated) or (migrated and mapped_count == 0)
            )
            prepared = []
            if needs_legacy_source:
                raw = self._memory if self._memory else self._load_json(MEMORY_FILE, [])
                if not isinstance(raw, list):
                    raw = []
                prepared = [
                    self._prepare_memory_entry(item)
                    for item in raw
                    if isinstance(item, dict) and str(item.get("text") or "").strip()
                ]
                prepared.sort(key=lambda item: item.get("created_at", 0.0))

            migrate_now = bool(
                replay_pending
                or (not migrated)
                or (migrated and mapped_count == 0 and prepared)
            )
            if migrate_now:
                if replay_pending and state_generation > db_generation:
                    generation = state_generation
                    coordinator.ensure_generation_at_least(generation)
                else:
                    generation = coordinator.next_generation()
                    if generation <= db_generation:
                        generation = db_generation + 1
                await layered.memories.replace_legacy(prepared, generation=generation)
                await layered.db.kv_set("unified_memory_v2_ready", True)
                self._memory = [
                    self._normalize_memory_entry(self._canonical_legacy_view(item))
                    for item in prepared
                ]
                backup_payload = self._memory_backup_records(self._memory)
                await coordinator.acommit_success(backup_payload, generation)
                logger.info(
                    f"[BiliBot] 统一记忆库已就绪: SQLite {len(self._memory)} 条；"
                    "memory.json 保留为兼容备份"
                )
                return True

            # SQLite 是规范库：只加载这一次。
            self._memory = [
                self._normalize_memory_entry(item)
                for item in await layered.memories.load_legacy()
            ]
            backup_payload = self._memory_backup_records(self._memory)
            target_generation = db_generation
            matches = bool(
                target_generation > 0
                and coordinator.backup_matches(
                    backup_payload, target_generation, allow_pending=True
                )
            )
            if matches:
                if pending:
                    await coordinator.aclear_pending(
                        target_generation, reason="pending already covered by db"
                    )
            else:
                if target_generation <= 0 or target_generation < coordinator.backup_generation:
                    target_generation = coordinator.next_generation()
                    if target_generation <= db_generation:
                        target_generation = db_generation + 1
                    try:
                        await layered.db.kv_set(DB_GENERATION_KEY, target_generation)
                    except Exception as exc:
                        logger.warning(
                            f"[BiliBot] 记录规范记忆代次失败，仍以 DB 内容修复备份: {exc}"
                        )
                await coordinator.acommit_success(backup_payload, target_generation)
        logger.info(
            f"[BiliBot] 统一记忆库已就绪: SQLite {len(self._memory)} 条；"
            "memory.json 保留为兼容备份"
        )
        return True

    # ── B5：seen_videos 独立同步状态与 JSON 回退账本 ──
    _SEEN_SYNC_FILENAME = "seen_videos_sync.json"

    def _seen_sync_state_path(self):
        # 独立文件放在已看 JSON 账本同目录；不新增 config 导入项（独立加载 memory 的测试
        # 只注入既有常量）。
        return os.path.join(os.path.dirname(str(SEEN_VIDEOS_FILE)), self._SEEN_SYNC_FILENAME)

    def _load_seen_sync_state(self):
        try:
            raw = self._load_json(self._seen_sync_state_path(), {})
        except Exception:
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        try:
            generation = max(0, int(raw.get("generation") or 0))
        except (TypeError, ValueError, OverflowError):
            generation = 0
        try:
            synced = max(0, int(raw.get("synced_generation") or 0))
        except (TypeError, ValueError, OverflowError):
            synced = 0
        return {
            "generation": generation,
            "synced_generation": synced,
            "pending": bool(raw.get("pending", False)),
            "updated_at": str(raw.get("updated_at") or ""),
        }

    def _save_seen_sync_state(self, state):
        try:
            self._save_json(self._seen_sync_state_path(), dict(state))
            return True
        except Exception as exc:
            # 账本本身已带 verified_seen 标记：状态文件写失败仍能靠 JSON 回退识别已看。
            logger.warning(f"[BiliBot] 记录已看同步状态失败（不影响 JSON 回退）: {exc}")
            return False

    def _verified_seen_backup_bvids(self):
        """JSON 已看账本里由 _mark_video_seen 写入并标记 verified 的 BV（独立回退）。"""
        backup = self._load_json(SEEN_VIDEOS_FILE, {})
        if not isinstance(backup, dict):
            return set()
        result = set()
        for raw_bvid, item in backup.items():
            if not isinstance(item, dict) or item.get("verified_seen") is not True:
                continue
            key = str(item.get("bvid") or raw_bvid or "").strip()
            if len(key) >= 4 and key[:2].lower() == "bv":
                result.add("BV" + key[2:])
        return result

    def _verified_seen_backup_records(self):
        """把已验证 JSON 账本条目转成 SeenVideoStore.import_many 可幂等补写的记录。"""
        backup = self._load_json(SEEN_VIDEOS_FILE, {})
        records = []
        if not isinstance(backup, dict):
            return records
        for raw_bvid, item in backup.items():
            if not isinstance(item, dict) or item.get("verified_seen") is not True:
                continue
            key = str(item.get("bvid") or raw_bvid or "").strip()
            if len(key) < 4 or key[:2].lower() != "bv":
                continue
            key = "BV" + key[2:]
            first_seen = self._memory_timestamp(item.get("first_seen_at"))
            last_related = self._memory_timestamp(
                item.get("last_related_at") or item.get("first_seen_at")
            )
            records.append({
                "bvid": key,
                "first_seen_at": min(first_seen, last_related),
                "last_related_at": max(first_seen, last_related),
                "seen_at": max(first_seen, last_related) or datetime.now().timestamp(),
                "title": item.get("title", ""),
                "owner_mid": str(item.get("owner_mid") or ""),
                "owner_name": str(item.get("owner_name") or ""),
                "tname": item.get("tname", ""),
                "source": item.get("source") or "seen_backup",
                "increment": False,
            })
        return records

    async def _flush_seen_video_pending(self, layered, state=None):
        """把 JSON 账本里已验证的条目幂等补写进 seen_videos；成功才清 pending。

        补写一律 ``increment=False``（import_many 内部固定）：只保证「看过」成员关系，
        不把重试当作再次观看去叠加 watch_count。
        """
        state = dict(state) if isinstance(state, dict) else self._load_seen_sync_state()
        records = self._verified_seen_backup_records()
        try:
            if records:
                await layered.seen_videos.import_many(records)
        except Exception as exc:
            logger.warning(f"[BiliBot] 永久视频去重账本补同步失败，继续以 JSON 回退: {exc}")
            return False
        state["pending"] = False
        state["synced_generation"] = max(
            int(state.get("synced_generation") or 0), int(state.get("generation") or 0)
        )
        state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._save_seen_sync_state(state)
        cache = getattr(self, "_seen_bvids_cache", None)
        if isinstance(cache, set):
            cache.update(record["bvid"] for record in records)
        return True

    def _legacy_seen_video_records(self):
        """Collect all old, possibly capped sources for one-time permanent import."""
        records = []

        def add(bvid, item=None, source="legacy", trusted=False):
            data = item if isinstance(item, dict) else {}
            # A1：旧数据导入只认正向内容证据（有效字幕/画面摘要）；预览卡、
            # 仅标题/简介、无标签 legacy 摘要和仅痕迹账本不再算看过。唯一例外是
            # 当前版本 _mark_video_seen 写入并标记 verified_seen 的已看账本条目：
            # 它只在真实取得内容证据后写入，是 DB 写失败时的独立回退来源。
            if not trusted and not has_watchable_evidence(data):
                return
            key = str(bvid or data.get("bvid") or "").strip()
            if len(key) < 4 or key[:2].lower() != "bv":
                return
            first_seen = self._memory_timestamp(
                data.get("first_seen_at")
                or data.get("time")
                or data.get("watched_at")
            )
            last_related = self._memory_timestamp(
                data.get("last_related_at")
                or data.get("time")
                or data.get("watched_at")
            )
            records.append(
                {
                    "bvid": "BV" + key[2:],
                    "first_seen_at": min(first_seen, last_related),
                    "last_related_at": max(first_seen, last_related),
                    "title": data.get("title", ""),
                    "owner_mid": data.get("owner_mid") or data.get("up_mid", ""),
                    "owner_name": data.get("owner_name") or data.get("up_name", ""),
                    "tname": data.get("tname", ""),
                    "source": data.get("source") or source,
                }
            )

        watch_log = self._load_json(WATCH_LOG_FILE, [])
        for item in (watch_log if isinstance(watch_log, list) else []):
            if isinstance(item, dict):
                add(item.get("bvid"), item, "watch_log")
        commented = self._load_json(COMMENTED_FILE, [])
        for item in (
            commented if isinstance(commented, (list, tuple, set)) else []
        ):
            if isinstance(item, dict):
                add(item.get("bvid"), item, "commented")
            else:
                add(item, source="commented")
        video_memory = self._load_json(VIDEO_MEMORY_FILE, {})
        for bvid, item in (
            video_memory.items() if isinstance(video_memory, dict) else []
        ):
            add(bvid, item, "video_memory")
        external_memory = self._load_json(EXTERNAL_MEMORY_FILE, {})
        for bvid, item in (
            external_memory.items() if isinstance(external_memory, dict) else []
        ):
            add(bvid, item, "external_memory")
        seen_backup = self._load_json(SEEN_VIDEOS_FILE, {})
        for bvid, item in (
            seen_backup.items() if isinstance(seen_backup, dict) else []
        ):
            trusted = isinstance(item, dict) and item.get("verified_seen") is True
            add(bvid, item, "seen_backup", trusted=trusted)
        for item in self._memory:
            if self._match_memory_type(item, {"video"}):
                add(item.get("bvid"), item, "semantic_memory")
        return records

    async def _initialize_seen_videos(self):
        """Idempotently migrate every legacy BV source into the permanent ledger."""
        layered = getattr(self, "layered_runtime", None)
        if layered is None or not layered.is_open:
            return 0
        records = self._legacy_seen_video_records()
        created = await layered.seen_videos.import_many(records)
        state = self._load_seen_sync_state()
        if state.get("pending"):
            # 上次进程 DB 写失败（或 DB 当时未打开）留下的已验证条目：开机幂等补写。
            await self._flush_seen_video_pending(layered, state)
        total = await layered.seen_videos.count()
        try:
            self._seen_bvids_cache = set(await layered.seen_videos.all_bvids())
        except Exception as exc:
            self._seen_bvids_cache = None
            logger.warning(f"[BiliBot] 读取永久视频去重账本失败，使用兼容记录: {exc}")
        # 迁移成功后才允许热路径退出旧五源扫描；有待补同步或读取失败仍走慢路径。
        self._seen_videos_ready = True
        logger.info(
            f"[BiliBot] 永久视频去重账本已就绪: {total} 条"
            f"（本次迁移新增 {created} 条）"
        )
        return total

    async def _seen_video_bvids(self):
        """Return permanent seen BVs, with legacy sources as a safe fallback.

        B5 热路径：账本已迁移且无待补同步时，只返回实例缓存的 DB 已看集合，再并入
        已验证 JSON 账本的 BV（DB 写失败/状态丢失时的独立回退），不再每轮读五份
        JSON、扫统一记忆；未迁移、pending、DB 不可用或读取失败时保留旧全量兼容读取。
        """
        layered = getattr(self, "layered_runtime", None)
        db_open = layered is not None and getattr(layered, "is_open", False)
        if db_open and getattr(self, "_seen_videos_ready", False):
            state = self._load_seen_sync_state()
            if not state.get("pending"):
                try:
                    cached = getattr(self, "_seen_bvids_cache", None)
                    if not isinstance(cached, set):
                        cached = set(await layered.seen_videos.all_bvids())
                        self._seen_bvids_cache = cached
                    result = set(cached)
                    result.update(self._verified_seen_backup_bvids())
                    return result
                except Exception as exc:
                    logger.warning(f"[BiliBot] 读取永久视频去重账本失败，使用兼容记录: {exc}")
        result = {
            str(item.get("bvid") or "")
            for item in self._legacy_seen_video_records()
            if item.get("bvid")
        }
        if db_open:
            try:
                result.update(await layered.seen_videos.all_bvids())
            except Exception as exc:
                logger.warning(f"[BiliBot] 读取永久视频去重账本失败，使用兼容记录: {exc}")
        return result

    async def _has_seen_video(self, bvid):
        key = str(bvid or "").strip()
        if len(key) < 4 or key[:2].lower() != "bv":
            return False
        normalized = "BV" + key[2:]
        layered = getattr(self, "layered_runtime", None)
        db_open = layered is not None and getattr(layered, "is_open", False)
        if db_open and getattr(self, "_seen_videos_ready", False):
            state = self._load_seen_sync_state()
            if not state.get("pending"):
                contains = getattr(layered.seen_videos, "contains", None)
                if callable(contains):
                    try:
                        if await contains(normalized):
                            cache = getattr(self, "_seen_bvids_cache", None)
                            if isinstance(cache, set):
                                cache.add(normalized)
                            return True
                        return normalized in self._verified_seen_backup_bvids()
                    except Exception as exc:
                        logger.warning(f"[BiliBot] 查询永久视频去重账本失败，使用兼容记录: {exc}")
        return normalized in (await self._seen_video_bvids())

    async def _seen_video_record(self, bvid):
        """Return the lightweight trace without pulling video content into the ledger."""
        key = str(bvid or "").strip()
        if len(key) < 4 or key[:2].lower() != "bv":
            return None
        key = "BV" + key[2:]
        ledger = self._load_json(SEEN_VIDEOS_FILE, {})
        if isinstance(ledger, dict) and isinstance(ledger.get(key), dict):
            return dict(ledger[key])
        layered = getattr(self, "layered_runtime", None)
        if layered is not None and layered.is_open:
            try:
                record = await layered.seen_videos.get(key)
                if record:
                    return record
            except Exception as exc:
                logger.warning(f"[BiliBot] 读取视频观看痕迹失败: {exc}")
        return next((item for item in reversed(self._legacy_seen_video_records())
                     if item.get("bvid") == key), None)

    async def _mark_video_seen(
        self, bvid, info=None, source="watch", *, increment=True, watch_id=None
    ):
        """Persist a watched BV before capped activity logs can forget it."""
        data = info if isinstance(info, dict) else {}
        key = str(bvid or data.get("bvid") or "").strip()
        if len(key) < 4 or key[:2].lower() != "bv":
            return False
        key = "BV" + key[2:]
        lock = getattr(self, "_seen_video_write_lock", None)
        if lock is None:
            import asyncio
            lock = self._seen_video_write_lock = asyncio.Lock()
        async with lock:
            layered = getattr(self, "layered_runtime", None)
            db_open = layered is not None and getattr(layered, "is_open", False)
            state = self._load_seen_sync_state()
            flush_failed = False
            if db_open and state.get("pending"):
                # 上次写 DB 失败：先幂等补写全部已验证条目，再处理本次新观看。
                flushed = await self._flush_seen_video_pending(layered, state)
                state = self._load_seen_sync_state()
                flush_failed = not flushed
            ledger = self._load_json(SEEN_VIDEOS_FILE, {})
            if not isinstance(ledger, dict):
                ledger = {}
            previous = ledger.get(key) if isinstance(ledger.get(key), dict) else {}
            now_text = datetime.now().strftime("%Y-%m-%d %H:%M")
            previous_count = int(previous.get("watch_count", 0) or 0)
            ledger[key] = {
                "bvid": key,
                "first_seen_at": previous.get("first_seen_at") or now_text,
                "last_related_at": now_text,
                "watch_count": max(1, previous_count + (1 if increment else 0)),
                "title": data.get("title") or previous.get("title", ""),
                "owner_mid": str(
                    data.get("owner_mid") or data.get("up_mid")
                    or previous.get("owner_mid", "")
                ),
                "owner_name": data.get("owner_name")
                or data.get("up_name")
                or previous.get("owner_name", ""),
                "tname": data.get("tname") or previous.get("tname", ""),
                "source": source or previous.get("source", ""),
                # 只在真实取得内容证据后才会调用 _mark_video_seen；打上标记后这条
                # JSON 账本记录成为可独立识别的回退依据（旧的无证据痕迹仍不算）。
                "verified_seen": True,
            }
            if watch_id:
                ledger[key]["last_watch_id"] = str(watch_id)
            # 1) 先落 JSON 账本（带 verified_seen），任何时刻断电都还能认出「已看」。
            self._save_json(SEEN_VIDEOS_FILE, ledger)
            # 2) 独立同步状态先记 pending 与代次，再尝试写 DB；成功后清 pending。
            generation = int(state.get("generation") or 0) + 1
            state["generation"] = generation
            state["pending"] = True
            state["updated_at"] = now_text
            self._save_seen_sync_state(state)
            if db_open:
                try:
                    await layered.seen_videos.mark_seen(
                        key,
                        seen_at=datetime.now().timestamp(),
                        title=ledger[key]["title"],
                        owner_mid=ledger[key]["owner_mid"],
                        owner_name=ledger[key]["owner_name"],
                        tname=ledger[key]["tname"],
                        source=source,
                        increment=increment,
                    )
                except Exception as exc:
                    logger.warning(
                        f"[BiliBot] 永久视频去重账本写入失败，已保留 JSON 并标记待补同步"
                        f"（generation={generation}）: {exc}"
                    )
                else:
                    cache = getattr(self, "_seen_bvids_cache", None)
                    if isinstance(cache, set):
                        cache.add(key)
                    if not flush_failed:
                        state["pending"] = False
                        state["synced_generation"] = generation
                        state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        self._save_seen_sync_state(state)
                    # 旧待补同步未清时保持 pending，下一次写入/启动继续幂等补写。
        return True

    async def _save_memory_entry(self, record):
        lock = getattr(self, "_memory_write_lock", None)
        if lock is None:
            import asyncio
            lock = self._memory_write_lock = asyncio.Lock()
        async with lock:
            await self._save_memory_entry_unlocked(record)

    async def _save_memory_entry_unlocked(self, record):
        rec = self._prepare_memory_entry(record)
        key = str(rec["rpid"])
        self._memory = [m for m in self._memory if str(m.get("rpid")) != key]
        self._memory.append(rec)
        layered = getattr(self, "layered_runtime", None)
        coordinator = self._memory_backup_coordinator()
        await coordinator.aload()
        generation = coordinator.next_generation()
        snapshot = self._memory_backup_records(self._memory)
        try:
            if layered is None or not layered.is_open:
                raise RuntimeError("SQLite memory store is unavailable")
            if coordinator.pending:
                await layered.memories.replace_legacy(
                    self._memory, generation=generation
                )
            else:
                await layered.memories.upsert_legacy(rec, generation=generation)
        except Exception as exc:
            # 统一提交顺序：先把待恢复快照落到 JSON，落地后再标 pending 及其代次；
            # JSON 未落盘时不标 pending，若两份都写失败则抛错显式暴露双重失败。
            logger.warning(f"[BiliBot] 统一记忆写入失败，准备落 JSON 恢复基线: {exc}")
            await coordinator.afail_and_mark_pending(snapshot, generation, exc)
            return
        await coordinator.acommit_success(snapshot, generation)

    async def _replace_memory_snapshot(self, assume_locked=False):
        lock = getattr(self, "_memory_write_lock", None)
        if not assume_locked:
            if lock is None:
                import asyncio
                lock = self._memory_write_lock = asyncio.Lock()
            async with lock:
                return await self._replace_memory_snapshot_unlocked()
        return await self._replace_memory_snapshot_unlocked()

    async def _replace_memory_snapshot_unlocked(self):
        prepared = [
            self._prepare_memory_entry(item)
            for item in self._memory
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ]
        # rpid 是兼容主键；保留最后一次更新，避免旧文件中的重复项继续扩散。
        unique = {str(item["rpid"]): item for item in prepared}
        self._memory = list(unique.values())
        layered = getattr(self, "layered_runtime", None)
        coordinator = self._memory_backup_coordinator()
        await coordinator.aload()
        generation = coordinator.next_generation()
        snapshot = self._memory_backup_records(self._memory)
        try:
            if layered is None or not layered.is_open:
                raise RuntimeError("SQLite memory store is unavailable")
            await layered.memories.replace_legacy(self._memory, generation=generation)
        except Exception as exc:
            # 整库替换失败与单条失败同序：先写 JSON 恢复基线，再标 pending 代次。
            logger.warning(f"[BiliBot] 统一记忆快照同步失败，准备落 JSON 恢复基线: {exc}")
            await coordinator.afail_and_mark_pending(snapshot, generation, exc)
            return
        await coordinator.acommit_success(snapshot, generation)

    @staticmethod
    def _is_derived_memory(record):
        """Return whether a memory is a generated summary of other memories."""
        rpid = str(record.get("rpid") or "")
        text = str(record.get("text") or "")
        return bool(
            record.get("derived_from_rpids")
            or record.get("summary_kind")
            or rpid.startswith(("oid_compressed_", "thread_compressed_", "compressed_"))
            or text.startswith(("[评论区总结]", "[评论线总结]", "[记忆压缩]"))
        )

    @staticmethod
    def _derived_memory_id(prefix, records):
        """Build a collision-free, reproducible ID from the source memory IDs."""
        source_ids = sorted(
            {str(item.get("rpid") or "") for item in records if item.get("rpid")}
        )
        digest = hashlib.sha256(
            json.dumps(source_ids, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:24]
        return f"{prefix}_{digest}"

    @staticmethod
    def _legacy_summary_depends_on(summary, target):
        """Conservatively infer dependencies for summaries created before provenance existed."""
        if not MemoryMixin._is_derived_memory(summary):
            return False
        if summary.get("derived_from_rpids"):
            return False

        summary_thread = str(summary.get("thread_id") or "")
        target_thread = str(target.get("thread_id") or "")
        if summary_thread and target_thread and summary_thread == target_thread:
            return True

        summary_oid = str(summary.get("oid") or "")
        target_oid = str(target.get("oid") or "")
        if summary_oid and target_oid and summary_oid == target_oid:
            return True

        # 用户压缩总结没有可靠的评论线/视频归属；旧数据只能按用户和 scope
        # 保守失效，防止删除的原文仍从旧摘要中被召回。评论线/评论区摘要
        # 不走此兜底，否则会误删同一用户在别处的独立摘要。
        summary_rpid = str(summary.get("rpid") or "")
        summary_text = str(summary.get("text") or "")
        is_user_summary = bool(
            summary.get("summary_kind") == "user"
            or summary_rpid.startswith("compressed_")
            or summary_text.startswith("[记忆压缩]")
        )
        if not is_user_summary:
            return False
        summary_uid = str(summary.get("user_id") or "")
        target_uid = str(target.get("user_id") or "")
        if summary_uid not in {"", "self", "summary"} and summary_uid == target_uid:
            summary_scope = str(summary.get("scope") or "")
            target_scope = str(target.get("scope") or "")
            return bool(summary_scope and summary_scope == target_scope)
        return False

    def _remove_profile_memory_refs(self, removed_rpids):
        """Prune lightweight live-memory references after their memories are deleted."""
        removed = {str(item) for item in removed_rpids if item}
        if not removed:
            return 0
        profiles = self._load_json(USER_PROFILE_FILE, {})
        if not isinstance(profiles, dict):
            return 0
        changed = 0
        for profile in profiles.values():
            if not isinstance(profile, dict):
                continue
            live = profile.get("live")
            if not isinstance(live, dict):
                continue
            refs = live.get("memory_refs")
            if not isinstance(refs, list):
                continue
            kept = [ref for ref in refs if str(ref) not in removed]
            changed += len(refs) - len(kept)
            if len(kept) != len(refs):
                live["memory_refs"] = kept
        if changed:
            self._save_json(USER_PROFILE_FILE, profiles)
        return changed

    async def _delete_memory_by_rpid(self, rpid):
        """Precisely delete one memory and invalidate summaries derived from it.

        This is the storage primitive for future Web management. It deliberately
        does not delete independent user-profile facts; clearing a profile has a
        different meaning and will use a separate operation.
        """
        key = str(rpid or "").strip()
        report = {
            "requested_rpid": key,
            "found": False,
            "deleted_count": 0,
            "invalidated_summary_count": 0,
            "profile_memory_refs_removed": 0,
            "removed_rpids": [],
        }
        if not key:
            return report

        lock = getattr(self, "_memory_write_lock", None)
        if lock is None:
            import asyncio
            lock = self._memory_write_lock = asyncio.Lock()
        async with lock:
            by_id = {
                str(item.get("rpid") or ""): item
                for item in self._memory
                if isinstance(item, dict) and item.get("rpid")
            }
            target = by_id.get(key)
            if target is None:
                return report

            removed = {key}
            targets = [target]
            changed = True
            while changed:
                changed = False
                for candidate_id, candidate in by_id.items():
                    if candidate_id in removed or not self._is_derived_memory(candidate):
                        continue
                    raw_sources = candidate.get("derived_from_rpids", [])
                    sources = {
                        str(item)
                        for item in raw_sources
                        if item
                    } if isinstance(raw_sources, (list, tuple, set)) else set()
                    depends = bool(sources & removed)
                    if not depends:
                        depends = any(
                            self._legacy_summary_depends_on(candidate, item)
                            for item in targets
                        )
                    if depends:
                        removed.add(candidate_id)
                        targets.append(candidate)
                        changed = True

            self._memory = [
                item for item in self._memory
                if str(item.get("rpid") or "") not in removed
            ]
            await self._replace_memory_snapshot(assume_locked=True)
            profile_refs_removed = self._remove_profile_memory_refs(removed)

        report.update(
            {
                "found": True,
                "deleted_count": len(removed),
                "invalidated_summary_count": max(0, len(removed) - 1),
                "profile_memory_refs_removed": profile_refs_removed,
                "removed_rpids": sorted(removed),
            }
        )
        return report

    @staticmethod
    def _memory_type_label(memory_type):
        return {"chat": "交流", "video": "视频", "dynamic": "动态", "live": "直播", "user_summary": "用户总结"}.get(memory_type, memory_type)

    def _match_memory_type(self, memory, memory_types=None):
        if not memory_types:
            return True
        return self._normalize_memory_entry(memory).get("memory_type") in set(memory_types)

    def _is_recallable_memory(self, memory):
        """语义召回只读得到有正向证据的内容：预览卡、仅简介/仅痕迹不参与。"""
        if not isinstance(memory, dict):
            return False
        rec = self._normalize_memory_entry(memory)
        if is_preview_record(rec):
            return False
        mtype = str(rec.get("memory_type") or "").strip().lower()
        if mtype in {"video_preview", "preview"}:
            return False
        if mtype == "video":
            return has_watchable_evidence(rec)
        return True

    @staticmethod
    def _reader_scope_for_channel(channel):
        return {
            "private": "bili_dm",
            "live": "bili_live",
            "qq_private": "qq_private",
            "qq_group": "qq_group",
        }.get(str(channel or "comment").strip().lower(), "bili_comment")

    def _recall_caller_identity(self, event):
        """LLM 工具读记忆时能用的身份边界：管理员不限，其余按发言人收窄。

        默认 ``reader_scope="admin"`` 只对管理员成立；群成员调用 ``recall_conversation``
        时必须带上自己的 UID，否则 ``_memory_visible_to`` 的跨用户护栏会被整段跳过
        （见审计 A13-02）。
        """
        if event is None:
            return "qq_group", ""
        try:
            if bool(event.is_admin()):
                return "admin", ""
        except Exception:
            pass
        scope = "qq_group"
        try:
            getter = getattr(event, "get_message_type", None)
            message_type = str(getter() or "").lower() if callable(getter) else ""
            if "private" in message_type or "friend" in message_type:
                scope = "qq_private"
        except Exception:
            scope = "qq_group"
        try:
            caller_id = str(event.get_sender_id() or "")
        except Exception:
            caller_id = ""
        return scope, caller_id

    def _memory_visible_to(self, memory, reader_scope, user_id=""):
        allowed = {scope.value for scope in readable_scopes(reader_scope)}
        memory_scope = str(memory.get("scope") or self._prepare_memory_entry(memory).get("scope"))
        if memory_scope not in allowed:
            return False
        # 全局联想不得把另一位用户的个人对话/总结套到当前用户身上。
        if user_id and self._match_memory_type(memory, {"chat", "live", "user_summary"}):
            remembered_uid = str(memory.get("user_id") or "")
            if remembered_uid not in {"", "self", "summary", str(user_id)}:
                return False
        return True

    # ══════════════════════════════════════
    #  写入记忆
    # ══════════════════════════════════════
    async def _save_memory_record(self, rpid, thread_id, user_id, username, content, reply_text, source="bilibili", oid=0, bvid="", video_title=""):
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        text = f"[{now}] 用户{user_id}({username})说：{content} | Bot回复：{reply_text}"
        emb = await self._get_embedding(text)
        rec = {
            "rpid": str(rpid), "thread_id": str(thread_id),
            "user_id": str(user_id), "username": username,
            "time": now, "text": text, "source": source,
            "memory_type": "chat",
            "level": "today", "importance": 5, "promoted_at": now,
        }
        if oid:
            rec["oid"] = str(oid)
        if bvid:
            rec["bvid"] = bvid
        if video_title:
            rec["video_title"] = video_title
        if emb:
            rec["embedding"] = emb
        await self._save_memory_entry(rec)

    async def _save_self_memory_record(self, thread_id, text, source="bilibili", memory_type="chat", user_id="self", extra=None):
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        # 视频/动态类记忆默认 importance 更高
        default_imp = 6 if memory_type in ("video", "dynamic", "live") else 5
        rec = {
            "rpid": f"{thread_id}_{int(datetime.now().timestamp())}",
            "thread_id": str(thread_id),
            "user_id": str(user_id),
            "time": now, "text": text,
            "source": source, "memory_type": memory_type,
            "level": "today", "importance": default_imp, "promoted_at": now,
        }
        if extra:
            rec.update(extra)
        emb = await self._get_embedding(text)
        if emb:
            rec["embedding"] = emb
        await self._save_memory_entry(rec)
        if memory_type == "video" and rec.get("owner_mid") and rec.get("bvid"):
            self._link_video_to_user_profile(
                rec.get("owner_mid"),
                rec.get("owner_name") or rec.get("up_name") or "",
                rec.get("bvid"),
                rec.get("video_title") or rec.get("title") or "",
                "uploaded_by",
            )

    # ══════════════════════════════════════
    #  检索
    # ══════════════════════════════════════
    def _get_thread_memories(self, thread_id):
        """当前评论线（reply chain）的对话，返回结构化记录"""
        docs = [m for m in self._memory if m.get("thread_id") == str(thread_id) and self._match_memory_type(m, {"chat"})]
        docs.sort(key=lambda x: x.get("time", ""))
        return docs

    def _get_oid_memories(self, oid, exclude_thread_id=None):
        """同一评论区（oid）下的所有对话记忆，不限用户。排除当前 thread 避免重复。"""
        oid_str = str(oid)
        docs = [
            m for m in self._memory
            if m.get("oid") == oid_str
            and self._match_memory_type(m, {"chat", "user_summary"})
            and (exclude_thread_id is None or m.get("thread_id") != str(exclude_thread_id))
        ]
        docs.sort(key=lambda x: x.get("time", ""))
        return docs

    @staticmethod
    def _format_conversation_turn(m):
        """将一条记忆格式化为清晰的对话轮次，标注uid、时间、视频来源"""
        uid = m.get("user_id", "?")
        name = m.get("username", "?")
        t = m.get("time", "?")
        text = m.get("text", "")
        # 视频来源标注
        video_tag = ""
        vt = m.get("video_title", "")
        bv = m.get("bvid", "")
        if vt and bv:
            video_tag = f" [视频《{vt}》({bv})]"
        elif bv:
            video_tag = f" [{bv}]"
        # 旧格式兼容：从text中提取内容
        import re
        match = re.search(r'说：(.+?)\s*\|\s*Bot回复：(.+)$', text)
        if match:
            user_said = match.group(1).strip()
            bot_said = match.group(2).strip()
            return f"[{t}]{video_tag} {name}(uid:{uid})：{user_said}\n[{t}] Bot：{bot_said}"
        return f"[{t}]{video_tag} {text}"

    @staticmethod
    def _format_oid_memories_grouped(docs):
        """将评论区记忆按用户分组格式化，防止窜台，标注视频来源"""
        from collections import OrderedDict
        import re
        groups = OrderedDict()
        # 提取这组记忆的视频来源（取第一条有信息的）
        video_label = ""
        for m in docs:
            vt = m.get("video_title", "")
            bv = m.get("bvid", "")
            if vt:
                video_label = f"《{vt}》({bv})" if bv else f"《{vt}》"
                break
            elif bv:
                video_label = bv
                break
        for m in docs:
            uid = m.get("user_id", "?")
            name = m.get("username", "?")
            key = f"{name}(uid:{uid})"
            if key not in groups:
                groups[key] = []
            t = m.get("time", "?")
            text = m.get("text", "")
            match = re.search(r'说：(.+?)\s*\|\s*Bot回复：(.+)$', text)
            if match:
                groups[key].append(f"  [{t}] {name}：{match.group(1).strip()}")
                groups[key].append(f"  [{t}] Bot：{match.group(2).strip()}")
            else:
                groups[key].append(f"  [{t}] {text}")
        lines = []
        header_suffix = f" （视频：{video_label}）" if video_label else ""
        for user_key, turns in groups.items():
            lines.append(f"── 与{user_key}的对话{header_suffix} ──")
            lines.extend(turns)
        return lines

    def _get_bvid_memories(self, bvid, exclude_oid=None, reader_scope="bili_comment", user_id=""):
        """按bvid调取所有与该视频相关的历史记忆（主动看视频、以前的评论区互动等）。
        排除当前oid避免和评论区记忆重复。"""
        exclude_oid_str = str(exclude_oid) if exclude_oid else ""
        docs = [
            m for m in self._memory
            if (m.get("bvid") == bvid or m.get("thread_id") == f"video:{bvid}")
            and (not exclude_oid_str or m.get("oid", "") != exclude_oid_str)
            and self._memory_visible_to(m, reader_scope, user_id)
        ]
        docs.sort(key=lambda x: x.get("time", ""))
        return [self._format_memory_with_meta(m) for m in docs]

    async def _get_user_semantic_memories(self, user_id, query_text, memory_types=None, reader_scope="bili_comment"):
        um = [
            m for m in self._memory
            if m.get("user_id") == str(user_id)
            and "embedding" in m
            and self._match_memory_type(m, memory_types or {"chat", "user_summary"})
            and self._is_recallable_memory(m)
            and self._memory_visible_to(m, reader_scope, user_id)
        ]
        if not um:
            return []
        qe = await self._get_embedding(query_text)
        if not qe:
            return []
        top = self._rank_semantic_candidates(qe, um, MAX_SEMANTIC_RESULTS)
        return [m["text"] for s, m in top if s > 0.6]

    async def _search_memories_raw(self, query_text, limit=5, source=None, memory_types=None, user_id=None, score_threshold=0.5, reader_scope="admin"):
        """底层语义搜索：返回 [(score, record), ...]"""
        cands = list(self._memory)
        if source:
            cands = [m for m in cands if m.get("source") == source]
        if user_id is not None:
            cands = [m for m in cands if m.get("user_id") == str(user_id)]
        cands = [
            m for m in cands
            if self._memory_visible_to(m, reader_scope, str(user_id or ""))
        ]
        cands = [
            self._normalize_memory_entry(m) for m in cands
            if self._match_memory_type(m, memory_types) and self._is_recallable_memory(m)
        ]
        cands = [m for m in cands if "embedding" in m]
        if not cands:
            return []
        qe = await self._get_embedding(query_text)
        if not qe:
            return []
        top = self._rank_semantic_candidates(qe, cands, limit)
        return [(s, m) for s, m in top if s > score_threshold]

    async def _search_memories(self, query_text, limit=5, source=None, memory_types=None, user_id=None, score_threshold=0.5, reader_scope="admin"):
        """语义搜索，返回格式化的文本列表"""
        raw = await self._search_memories_raw(query_text, limit=limit, source=source, memory_types=memory_types, user_id=user_id, score_threshold=score_threshold, reader_scope=reader_scope)
        results = []
        for s, m in raw:
            tag = f"[{m.get('source', '?')}]" if not source else ""
            type_tag = f"[{self._memory_type_label(m.get('memory_type', '?'))}]"
            results.append(f"{tag}{type_tag}{m['text']}")
        return results

    # ══════════════════════════════════════
    #  压缩
    # ══════════════════════════════════════
    async def _compress_oid_memory(self, oid):
        """同一评论区（oid）记忆太多时压缩旧记录"""
        oid_str = str(oid)
        oid_mems = [m for m in self._memory if m.get("oid") == oid_str and self._match_memory_type(m, {"chat"})]
        if len(oid_mems) <= OID_COMPRESS_THRESHOLD:
            return
        cooldowns = getattr(self, "_compress_cooldowns", {})
        import time as _time
        cooldown_key = f"oid_{oid_str}"
        if cooldown_key in cooldowns and _time.time() - cooldowns[cooldown_key] < 3600:
            return
        logger.info(f"[BiliBot] 🗜️ 评论区 {oid} 记忆达 {len(oid_mems)} 条，压缩...")
        oid_mems.sort(key=lambda x: x.get("time", ""))
        old = oid_mems[:-OID_KEEP_RECENT]
        old_texts = "\n".join([m["text"] for m in old])
        prompt = (
            f"请用150字以内总结以下同一视频评论区下的所有对话要点。\n"
            f"保留：关键话题、不同用户的观点、重要信息。\n"
            f"去掉：重复的寒暄、无意义的回复。\n\n"
            f"{old_texts[:4000]}\n\n直接输出总结，不加前缀。"
        )
        try:
            summary = await getattr(self, "_summary_llm_call", self._llm_call)(prompt, max_tokens=300)
            if not summary:
                cooldowns[cooldown_key] = _time.time()
                self._compress_cooldowns = cooldowns
                return
            now = datetime.now().strftime("%Y-%m-%d %H:%M")
            emb = await self._get_embedding(summary)
            comp = {
                "rpid": self._derived_memory_id("oid_compressed", old),
                "thread_id": f"oid_summary:{oid_str}",
                "oid": oid_str,
                "user_id": "summary",
                "time": now,
                "text": f"[评论区总结] {summary}",
                "source": "bilibili",
                "memory_type": "user_summary",
                "summary_kind": "oid",
                "derived_from_rpids": sorted({str(m["rpid"]) for m in old}),
                "level": "long_term", "importance": 7, "promoted_at": now,
            }
            # 保留视频元数据（从被压缩的记录中提取）
            for m in old:
                if m.get("bvid"):
                    comp["bvid"] = m["bvid"]
                    break
            for m in old:
                if m.get("video_title"):
                    comp["video_title"] = m["video_title"]
                    break
            if emb:
                comp["embedding"] = emb
            old_rpids = {m["rpid"] for m in old}
            self._memory = [m for m in self._memory if m.get("rpid") not in old_rpids]
            self._memory.append(self._prepare_memory_entry(comp))
            await self._replace_memory_snapshot()
            logger.info(f"[BiliBot] 🗜️ 评论区 {oid} 压缩：{len(old)} 条 → 1 条总结")
        except Exception as e:
            cooldowns[cooldown_key] = _time.time()
            self._compress_cooldowns = cooldowns
            logger.error(f"[BiliBot] 评论区压缩失败（1小时后重试）：{e}")

    async def _compress_thread_memory(self, thread_id):
        thread_mems = [m for m in self._memory if m.get("thread_id") == str(thread_id) and self._match_memory_type(m, {"chat"})]
        if len(thread_mems) <= THREAD_COMPRESS_THRESHOLD:
            return
        cooldowns = getattr(self, "_compress_cooldowns", {})
        import time as _time
        cooldown_key = f"thread_{thread_id}"
        if cooldown_key in cooldowns and _time.time() - cooldowns[cooldown_key] < 3600:
            return
        thread_mems.sort(key=lambda x: x.get("time", ""))
        keep_recent = 3
        old = thread_mems[:-keep_recent]
        old_texts = "\n".join([m["text"] for m in old])
        prompt = f"请用80字以内总结以下同一评论线下的对话要点，保留关键信息和话题走向：\n\n{old_texts[:3000]}\n\n直接输出总结，不加前缀。"
        try:
            summary = await getattr(self, "_summary_llm_call", self._llm_call)(prompt, max_tokens=200)
            if not summary:
                cooldowns[cooldown_key] = _time.time()
                self._compress_cooldowns = cooldowns
                return
            now = datetime.now().strftime("%Y-%m-%d %H:%M")
            emb = await self._get_embedding(summary)
            # 保留oid字段
            old_oid = old[0].get("oid", "")
            comp = {
                "rpid": self._derived_memory_id("thread_compressed", old),
                "thread_id": str(thread_id),
                "user_id": old[0].get("user_id", ""),
                "time": now,
                "text": f"[评论线总结] {summary}",
                "source": "bilibili",
                "memory_type": "chat",
                "summary_kind": "thread",
                "derived_from_rpids": sorted({str(m["rpid"]) for m in old}),
                "level": "long_term", "importance": 6, "promoted_at": now,
            }
            if old_oid:
                comp["oid"] = str(old_oid)
            # 保留视频元数据
            for m in old:
                if m.get("bvid"):
                    comp["bvid"] = m["bvid"]
                    break
            for m in old:
                if m.get("video_title"):
                    comp["video_title"] = m["video_title"]
                    break
            if emb:
                comp["embedding"] = emb
            old_rpids = {m["rpid"] for m in old}
            self._memory = [m for m in self._memory if m.get("rpid") not in old_rpids]
            self._memory.append(self._prepare_memory_entry(comp))
            await self._replace_memory_snapshot()
            logger.info(f"[BiliBot] 🗜️ 评论线 {thread_id} 压缩：{len(old)} 条 → 1 条总结")
        except Exception as e:
            cooldowns[cooldown_key] = _time.time()
            self._compress_cooldowns = cooldowns
            logger.error(f"[BiliBot] 评论线压缩失败（1小时后重试）：{e}")

    async def _compress_user_memory(self, user_id, username, memory_scope="bili_comment"):
        """按用户且按记忆域压缩，禁止把评论、私信和直播揉进同一份总结。"""
        um = [
            m for m in self._memory
            if m.get("user_id") == str(user_id)
            and self._match_memory_type(m, {"chat"})
            and str(m.get("scope") or self._prepare_memory_entry(m).get("scope"))
            == str(memory_scope)
        ]
        if len(um) <= USER_MEMORY_COMPRESS_THRESHOLD:
            return
        # 冷却机制：压缩失败后1小时内不重试，避免反复浪费 Token
        cooldowns = getattr(self, "_compress_cooldowns", {})
        import time as _time
        cooldown_key = f"user_{user_id}"
        if cooldown_key in cooldowns and _time.time() - cooldowns[cooldown_key] < 3600:
            return
        logger.info(f"[BiliBot] 🗜️ {username} 记忆达 {len(um)} 条，压缩...")
        um.sort(key=lambda x: x.get("time", ""))
        old = um[:-USER_MEMORY_KEEP_RECENT]
        old_texts = "\n".join([m["text"] for m in old])
        prompt = (
            f'请根据以下与用户"{username}"的历史互动，完成：\n'
            f"1. 总结（100字以内）\n2. 3-5个标签\n3. 提取用户个人信息\n\n"
            f'历史：\n{old_texts[:3000]}\n\nJSON格式：{{"summary":"","tags":[],"user_facts":[]}}'
        )
        try:
            text = await getattr(self, "_summary_llm_call", self._llm_call)(prompt, max_tokens=400)
            if not text:
                cooldowns[cooldown_key] = _time.time()
                self._compress_cooldowns = cooldowns
                return
            text = self._repair_llm_json(text)
            try:
                result = json.loads(text)
            except Exception:
                result = {"summary": text[:100], "tags": [], "user_facts": []}
            self._update_user_profile(
                user_id,
                impression=result.get("summary") or None,
                new_facts=result.get("user_facts") or None,
                new_tags=result.get("tags") or None,
                source_scope=memory_scope,
            )
            now = datetime.now().strftime("%Y-%m-%d %H:%M")
            emb = await self._get_embedding(result.get("summary", ""))
            comp = {
                "rpid": self._derived_memory_id("compressed", old),
                "thread_id": f"compressed:{memory_scope}", "user_id": str(user_id),
                "time": now, "text": f"[记忆压缩] {result.get('summary', '')}",
                "source": "bilibili", "memory_type": "user_summary",
                "scope": str(memory_scope),
                "summary_kind": "user",
                "derived_from_rpids": sorted({str(m["rpid"]) for m in old}),
                "level": "long_term", "importance": 7, "promoted_at": now,
            }
            # 保留元数据（用户可能在多个视频下互动，取最近的）
            for m in reversed(old):
                if m.get("oid"):
                    comp["oid"] = str(m["oid"])
                    break
            for m in reversed(old):
                if m.get("bvid"):
                    comp["bvid"] = m["bvid"]
                    break
            for m in reversed(old):
                if m.get("video_title"):
                    comp["video_title"] = m["video_title"]
                    break
            if emb:
                comp["embedding"] = emb
            old_rpids = {m["rpid"] for m in old}
            self._memory = [m for m in self._memory if m.get("rpid") not in old_rpids]
            self._memory.append(self._prepare_memory_entry(comp))
            await self._replace_memory_snapshot()
            logger.info(f"[BiliBot] 🗜️ 压缩完成：{len(old)} 条 → 1 条")
        except Exception as e:
            cooldowns[cooldown_key] = _time.time()
            self._compress_cooldowns = cooldowns
            logger.error(f"[BiliBot] 记忆压缩失败（{username}，1小时后重试）：{e}")

    # ══════════════════════════════════════
    #  上下文构建（分层优先级）
    # ══════════════════════════════════════
    async def _build_memory_context(self, thread_id, user_id, query_text, oid=0, comment_type=1, channel="comment"):
        """
        三层优先级：
        第一层（主上下文）：永久记忆 + 视频/动态内容 + 评论区对话(oid) + 当前评论线
        第二层（认人）：用户画像/印象
        第三层（联想）：全局相关记忆（高阈值）
        """
        parts = []
        bot_mid = self.config.get("DEDE_USER_ID", "")
        reader_scope = self._reader_scope_for_channel(channel)

        # ── 第一层：主上下文 ──

        # 1.1 永久记忆（自我认知）
        perm = self._load_json(PERMANENT_MEMORY_FILE, [])
        if perm:
            parts.append("【Bot的自我认知】\n" + "\n".join([f"[{p.get('time', '?')}] {p['text']}" for p in perm[-20:]]))

        # 1.2 视频/动态内容
        bvid = ""
        if comment_type == 1 and oid:
            if channel == "comment":
                vc, cache_entry = await self._get_comment_video_memory_context(oid)
            else:
                vc, cache_entry = await self._get_video_context(oid, comment_type)
            if vc:
                parts.append(vc)
            if cache_entry:
                bvid = cache_entry.get("bvid", "")
                # UP主画像（知道这个UP主是谁）
                up_mid = str(cache_entry.get("owner_mid", ""))
                if up_mid and up_mid != bot_mid:
                    up_profile = self._get_user_profile_context(up_mid, reader_scope)
                    if up_profile:
                        parts.append(up_profile.replace("【对该用户的了解】", "【该视频UP主的了解】"))
            # 1.2.1 调取与该视频相关的历史记忆（按bvid匹配，排除当前oid避免重复）
            if bvid:
                bvid_mems = self._get_bvid_memories(
                    bvid,
                    exclude_oid=oid,
                    reader_scope=reader_scope,
                    user_id=user_id,
                )
                if bvid_mems:
                    parts.append("【以前关于这个视频的记忆】\n" + "\n".join(bvid_mems[-10:]))
        elif comment_type in (11, 17) and oid:
            dc = await self._get_dynamic_context(oid, comment_type=comment_type)
            if dc:
                parts.append(dc)

        # 1.3 当前评论线（最直接的对话上下文）
        td = self._get_thread_memories(thread_id)
        if td:
            formatted = [self._format_conversation_turn(m) for m in td[-10:]]
            if str(thread_id).startswith("private:"):
                parts.append(
                    "【当前私信对话上下文】以下是你和这位用户此前的一对一私信，"
                    "按时间顺序排列：\n" + "\n".join(formatted)
                )
            else:
                parts.append(
                    "【当前评论线上下文】以下是你和这位用户在同一评论线里的历史对话，"
                    "按时间顺序排列：\n" + "\n".join(formatted)
                )

        # 1.4 本评论区其他对话（同oid，排除当前thread，不限用户）
        if oid:
            oid_mems = self._get_oid_memories(oid, exclude_thread_id=thread_id)
            if oid_mems:
                # 最多取最近15条，按用户分组避免窜台
                recent_oid = oid_mems[-15:]
                grouped = self._format_oid_memories_grouped(recent_oid)
                parts.append(
                    "【本评论区其他用户的对话】以下是同一评论区里你和其他用户的交流记录，"
                    "注意区分不同用户（各自标注了uid），不要把不同人的对话混淆：\n"
                    + "\n".join(grouped)
                )

        # ── 第二层：认人 ──

        # 2.1 当前用户画像（印象+标签+事实，不拉聊天记录）
        upc = self._get_user_profile_context(user_id, reader_scope)
        if upc:
            parts.append(upc)

        # ── 第三层：联想（让模型自行判断相关性） ──

        # 3.1 全局语义搜索（排除本oid的记忆，避免重复；带元数据让模型判断）
        global_mems = await self._search_global_relevant(
            query_text,
            current_oid=oid,
            limit=5,
            reader_scope=reader_scope,
            user_id=user_id,
        )
        if global_mems:
            parts.append(
                "【以下是从记忆中调取的可能相关内容，每条标注了时间和来源。\n"
                "这些是次要参考，不是当前对话的一部分。\n"
                "请自行判断是否与当前话题有关，无关的忽略即可。】\n"
                + "\n".join(global_mems)
            )

        return "\n\n".join(parts) if parts else ""

    async def _search_global_relevant(self, query_text, current_oid=0, limit=5, reader_scope="bili_comment", user_id=""):
        """全局语义搜索，排除当前 oid，返回带元数据的格式化结果。
        不做硬阈值截断，让模型根据上下文自行判断相关性。"""
        current_oid_str = str(current_oid) if current_oid else ""
        cands = [
            m for m in self._memory
            if "embedding" in m
            and (not current_oid_str or m.get("oid", "") != current_oid_str)
            and self._is_recallable_memory(m)
            and self._memory_visible_to(m, reader_scope, user_id)
        ]
        if not cands:
            return []
        qe = await self._get_embedding(query_text)
        if not qe:
            return []
        top = self._rank_semantic_candidates(qe, cands, limit)
        # 取 top N，但最低要有基本的语义相关（0.5 以下基本是噪声）
        results = []
        for s, m in top:
            if s < 0.5:
                break
            results.append(self._format_memory_with_meta(m))
        return results

    @staticmethod
    def _format_memory_with_meta(m):
        """给记忆条目附加元数据标签：类型、级别、时间、来源。"""
        parts = []
        # 类型
        mtype = m.get("memory_type", "chat")
        type_labels = {"chat": "交流", "video": "视频", "dynamic": "动态", "live": "直播", "user_summary": "总结"}
        parts.append(f"[{type_labels.get(mtype, mtype)}]")
        # 级别
        level = m.get("level")
        if level:
            level_labels = {"today": "今日", "recent": "近期", "long_term": "长期"}
            parts.append(f"[{level_labels.get(level, level)}]")
        # 来源
        source = m.get("source", "")
        if source and source != "bilibili":
            parts.append(f"[来源:{source}]")
        # 时间
        t = m.get("time", "")
        if t:
            parts.append(f"[{t}]")
        # 视频标题（如果有）
        vt = m.get("video_title", "")
        if vt:
            parts.append(f"[视频:《{vt}》]")
        # 分区（如果有）
        tn = m.get("tname", "")
        if tn:
            parts.append(f"[分区:{tn}]")
        # 链接（番剧用 ep 链接，普通视频用 bvid 链接）
        ep_id = m.get("ep_id", "")
        bvid = m.get("bvid", "")
        if ep_id:
            parts.append(f"[链接:https://www.bilibili.com/bangumi/play/ep{ep_id}]")
        elif bvid:
            parts.append(f"[链接:https://www.bilibili.com/video/{bvid}]")
        prefix = "".join(parts)
        return f"{prefix} {m.get('text', '')}"
