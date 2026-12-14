"""记忆推送外发件箱（P1）。

``core/mc_bridge.py`` 的降级原则是「失败即放弃、不缓冲不重试」——对「别把一轮
看视频搞挂」是对的，对「她记得看过什么」是错的：记忆插件那次不在 / 超时 / 抛异常，
这条观看就**永久缺失**，而 ``watch_log.json`` 里只剩一条没有记忆的空壳。
更麻烦的是 ``proactive.py`` 与 ``mc_bridge`` 是双写，谁成功谁失败没有账。

这里补的是**投递记账**，不是第二个真源：记忆插件仍是权威，outbox 只把
「本该送到但没送到」的条目补投一次，并在放弃时留下可查的痕迹。

状态（照 MaiBot 插件 cateye 的 ``video_watch/integrations/video_completion.py:13-74``
与陪伴插件的 ``bot_personal_outbox.py:23``）：

    pending      待投递
    retry        上次失败，等下次
    sent         已送达
    deduplicated 记忆插件侧已有同 id（幂等命中，等同送达）
    dead_letter  超过重试上限，放弃；原文保留供人工查
    invalid      本地就判定无效（缺必填），不投

硬上限：条目 400 条、单条重试 5 次。dead_letter 不自动清，由人看。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Callable

from .config import MEMORY_OUTBOX_FILE
from .safe_logger import logger

MAX_ENTRIES = 400
MAX_ATTEMPTS = 5
MAX_DEAD_LETTERS = 120
"""超过这个数就把最老的 dead_letter 丢掉——它们是证据，不是档案。"""

PENDING_STATES = ("pending", "retry")
"""flush 只碰这两种。"""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class MemoryOutbox:
    """一个朴素的 JSON 落盘队列。单进程单线程写，不做锁。"""

    def __init__(self, path: str = MEMORY_OUTBOX_FILE):
        self.path = path
        # R-3-2：uid 落盘失败时，下一次 _load 仍要发出同一个 uid（否则每次 load 都换号，
        # flush 按 uid 合并的结果就对不上）。缓存键取条目自身的稳定字段。
        self._uid_cache: dict = {}

    # ── 读 ──
    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return {"entries": []}
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            return {"entries": []}
        # 老数据没有稳定身份：按条目补一次 uid 并落盘。flush 之后只按 uid 合并，
        # 否则重复 key（尤其 key=""）会互相覆盖（见复查 B2B3 R-1）。
        missing = [
            item for item in data["entries"]
            if isinstance(item, dict) and not item.get("uid")
        ]
        seen: dict = {}
        for item in missing:
            base = self._uid_ident(item)
            # 同形条目（key/kind/payload 全同）用出现序号区分，避免共用同一个 uid（R13-5）
            seen[base] = seen.get(base, 0) + 1
            ident = (base, seen[base])
            uid = self._uid_cache.get(ident)
            if not uid:
                uid = uuid.uuid4().hex
            self._uid_cache[ident] = uid
            item["uid"] = uid
        if missing:
            if not self._save(data):
                logger.warning(
                    f"[BiliBot] outbox 的 uid 落盘失败，暂用内存 uid（共 {len(missing)} 条）"
                )
        return data

    def _save(self, data: dict) -> bool:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
            return True
        except OSError as exc:
            logger.debug(f"[BiliBot] 记忆外发件箱写盘失败: {exc}")
            return False

    def _uid_ident(self, item: dict) -> tuple:
        """条目的稳定身份（没有 uid 时用来复用内存里的那个 uid）。"""
        try:
            payload = json.dumps(item.get("payload") or {}, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            payload = str(item.get("payload"))
        return (str(item.get("key") or ""), str(item.get("kind") or ""), payload)

    # ── 写 ──
    def enqueue(self, kind: str, payload: dict, *, key: str = "", error: str = "") -> bool:
        """把一条没送到的记忆记下来。同 key 已在队列里就只更新错误信息。"""
        if not isinstance(payload, dict) or not payload.get("content"):
            return False
        data = self._load()
        entries = data["entries"]
        key = str(key or payload.get("memory_id") or "").strip()
        for item in entries:
            if key and str(item.get("key") or "") == key and item.get("state") in PENDING_STATES:
                item["state"] = "retry"
                item["attempts"] = int(item.get("attempts") or 0) + 1
                item["last_error"] = str(error)[:200]
                item["updated"] = _now()
                self._save(data)
                return True
        entries.append({
            "key": key,
            "kind": str(kind or "persona_life"),
            "payload": payload,
            "state": "pending",
            "attempts": 0,
            "last_error": str(error)[:200],
            "uid": uuid.uuid4().hex,
            "created": _now(),
            "updated": _now(),
        })
        self._trim(data)
        self._save(data)
        return True

    def _trim(self, data: dict) -> None:
        entries = data["entries"]
        live = [item for item in entries if item.get("state") in PENDING_STATES]
        dead = [item for item in entries if item.get("state") not in PENDING_STATES]
        if len(live) > MAX_ENTRIES:
            live = live[-MAX_ENTRIES:]
        if len(dead) > MAX_DEAD_LETTERS:
            dead = dead[-MAX_DEAD_LETTERS:]
        data["entries"] = live + dead

    def stats(self) -> dict:
        counts: dict[str, int] = {}
        for item in self._load()["entries"]:
            state = str(item.get("state") or "unknown")
            counts[state] = counts.get(state, 0) + 1
        return counts

    def pending(self) -> list[dict]:
        return [item for item in self._load()["entries"] if item.get("state") in PENDING_STATES]

    def mark(self, key: str, state: str, error: str = "") -> None:
        """按 uid 标记（与 flush 的合并口径一致）；老数据（或按旧 key 调用）退回 key（R-3-3）。

        R13-4 观察过「有 uid 时 key 回退仍生效」，但 _load 会给老条目补 uid，关掉回退反而让
        旧 key 调用失效，故保留原语义。"""
        target = str(key or "")
        data = self._load()
        for item in data["entries"]:
            ident = str(item.get("uid") or item.get("key") or "")
            if ident != target and str(item.get("key") or "") != target:
                continue
            item["state"] = state
            item["updated"] = _now()
            if error:
                item["last_error"] = str(error)[:200]
        self._save(data)

    async def flush(self, sender: Callable[[str, dict], Any], *, limit: int = 20) -> dict:
        """把待投的条目逐条补送一次。``sender(kind, payload)`` 返回是否送到。

        投递期间会 ``await``，而 ``enqueue`` 是同步写盘的：因此结尾必须重新读一次文件、
        只把本次处理过的 key 合并回去，否则起始快照会把这段时间新入队的条目整条覆盖掉
        （见审计 A3-02 / A7-04）。
        """
        data = self._load()
        targets = [i for i in data["entries"] if i.get("state") in PENDING_STATES][:limit]
        result = {"tried": 0, "sent": 0, "failed": 0, "dead": 0}
        if not targets:
            return result
        outcomes: dict[str, tuple[bool, str]] = {}
        for item in targets:
            key = str(item.get("uid") or item.get("key") or "")
            result["tried"] += 1
            error = ""
            try:
                ok = await sender(str(item.get("kind") or "persona_life"), dict(item.get("payload") or {}))
            except Exception as exc:
                ok = False
                error = str(exc)[:200]
            outcomes[key] = (bool(ok), error)

        # 合并进「投递结束后」的最新磁盘状态：期间新入队的条目不在 outcomes 里，原样保留。
        fresh = self._load()
        for item in fresh["entries"]:
            key = str(item.get("uid") or item.get("key") or "")
            if key not in outcomes:
                continue
            ok, error = outcomes[key]
            item["attempts"] = int(item.get("attempts") or 0) + 1
            item["updated"] = _now()
            if error:
                item["last_error"] = error
            if ok:
                item["state"] = "sent"
                result["sent"] += 1
            elif item["attempts"] >= MAX_ATTEMPTS:
                item["state"] = "dead_letter"
                result["dead"] += 1
                logger.info(f"[BiliBot] 记忆补投放弃（{item['attempts']} 次）: {key or '无 id'}")
            else:
                item["state"] = "retry"
                result["failed"] += 1
        self._trim(fresh)
        self._save(fresh)
        return result


OUTBOX = MemoryOutbox()
"""模块级单例：mc_bridge 的失败点直接往里丢，main.py 的循环负责补投。"""
