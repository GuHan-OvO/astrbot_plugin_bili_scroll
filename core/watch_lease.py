"""一次观看只有一个执行者（A3）：按「账号 + 稿件 + 分P」条件领取观看租约。

- 领取与行为预算（``behavior:proactive_watch:day``）预占在同一个 SQLite 事务里完成；
  持久化开启时以数据库为准，同进程并发由内存事件协调后到者等待。
- 领取成功者才做分析、评价、已看标记、观看日志与互动；后到者等待并复用结果，
  ``duplicate=True`` 或「历史成功」都不给执行权。
- 释放语义：
    * ``done``：看完并完成评价/落账，保留消耗；
    * ``pending_evaluation``：已取得有效内容但评价失败 —— 「看过待补评」，保留消耗，
      补评沿用原 watch_id，不追补互动/分享；
    * ``released``：未取得有效内容 / 明确未执行 —— 退回这一次占额并释放领取，可重试；
    * ``unknown``：取消、超时或进程中断 —— 保留占额，重启对账，不自动重跑外发。
- 持久化未开启（没有打开的 layered runtime）时降级为进程内租约：只做本进程互斥与
  同进程重试判断，不写 SQLite 预算表，也不提供跨重启保证。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

from .behavior_budget import BudgetReservationError
from .identity import new_attempt_id, new_watch_id, normalize_part, watch_scope_key
from .runtime import ActionAdmissionError, ActionRequest

ACTIVE = "active"
DONE = "done"
PENDING_EVALUATION = "pending_evaluation"
RELEASED = "released"
UNKNOWN = "unknown"
TERMINAL_STATES = frozenset({DONE, PENDING_EVALUATION, RELEASED, UNKNOWN})
#: 这些终态仍占着当日观看额，同一观看不得自动重开。
CONSUMING_STATES = frozenset({DONE, PENDING_EVALUATION, UNKNOWN})


@dataclass
class LeaseClaim:
    """一次领取尝试的结果。``success`` 只在真正拿到执行权时为真。"""

    acquired: bool
    state: str = ""
    watch_id: str = ""
    attempt_id: str = ""
    scope_key: str = ""
    account: str = ""
    bvid: str = ""
    part: int = 1
    reused: bool = False
    waited: bool = False
    reason: str = ""
    budget: list = field(default_factory=list)

    @property
    def success(self) -> bool:
        return bool(self.acquired)


@dataclass
class LeasePreview:
    """只读预检结果：只回答「现在去领取会不会成功」，不占额、不写任何行。"""

    claimable: bool
    state: str = ""
    reason: str = ""


def _empty_claim(state, reason="", **extra):
    return LeaseClaim(False, state, reason=reason, **extra)


class WatchLeaseManager:
    def __init__(self):
        self._active: dict[str, dict] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._results: dict[str, dict] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def layered_for(plugin):
        layered = getattr(plugin, "layered_runtime", None)
        if layered is None or not getattr(layered, "is_open", False):
            return None
        return layered

    async def preview(
        self,
        plugin,
        *,
        account,
        bvid,
        part=1,
        source="proactive",
        force_rewatch=False,
    ) -> LeasePreview:
        """只读预检（B4）：等待冷却前先确认这一个候选值得等。

        与 :meth:`acquire` 用同一套判据（同进程执行者、已有租约终态、行为预算余量），
        但只做 SELECT，不开启写事务、不预占预算、不记任何成功。等待结束后调用方
        必须重查并以 ``acquire`` 的原子结果为准：两次预检之间状态可能已被别的入口改变。
        """
        account_text = str(account or "").strip() or "default"
        bvid_text = str(bvid or "").strip()
        part_no = normalize_part(part)
        scope = watch_scope_key(account_text, bvid_text, part_no)
        if scope in self._active:
            return LeasePreview(False, ACTIVE, "owner_active")
        layered = self.layered_for(plugin)
        if layered is None:
            previous = self._results.get(scope)
            if previous is not None and not force_rewatch:
                state = str(previous.get("state") or "")
                if state in {DONE, PENDING_EVALUATION}:
                    return LeasePreview(False, state, "already_watched")
                if state == UNKNOWN:
                    return LeasePreview(False, UNKNOWN, "send_state_unknown")
            return LeasePreview(True)

        from .storage.db import now

        at = now()
        row = await layered.db.fetch_one(
            "SELECT state FROM watch_leases WHERE scope_key=?", (scope,)
        )
        if row is not None:
            state = str(row["state"] or "")
            if state == ACTIVE:
                return LeasePreview(False, ACTIVE, "owner_active")
            if state in {DONE, PENDING_EVALUATION} and not force_rewatch:
                return LeasePreview(False, state, "already_watched")
            if state == UNKNOWN:
                return LeasePreview(False, UNKNOWN, "send_state_unknown")
        request = ActionRequest(
            key="proactive_watch:preview",
            kind="proactive_watch",
            target_id=bvid_text,
            metadata={
                "source": source, "watch_id": "", "watch_scope": scope,
                "reservation_only": True,
            },
        )
        for bucket, window_key, limit in layered.behavior_budget.rules_for(request, at):
            used_value = await layered.db.fetch_value(
                "SELECT count FROM counters WHERE bucket=? AND window_key=?",
                (bucket, window_key),
                0.0,
            )
            try:
                used = float(used_value or 0.0)
            except (TypeError, ValueError):
                used = 0.0
            if used + 1 > limit:
                return LeasePreview(
                    False, "budget_exhausted",
                    f"budget_exhausted:{bucket}:{int(used)}/{limit}",
                )
        return LeasePreview(True)

    async def acquire(
        self,
        plugin,
        *,
        account,
        bvid,
        part=1,
        source="proactive",
        force_rewatch=False,
        watch_id="",
        attempt_id="",
        request_id="",
    ) -> LeaseClaim:
        account_text = str(account or "").strip() or "default"
        bvid_text = str(bvid or "").strip()
        part_no = normalize_part(part)
        scope = watch_scope_key(account_text, bvid_text, part_no)
        layered = self.layered_for(plugin)
        while True:
            async with self._lock:
                active = self._active.get(scope)
                event = self._events.get(scope) if active is not None else None
                if active is None:
                    new_watch = str(watch_id or "").strip() or new_watch_id(
                        account=account_text, bvid=bvid_text, part=part_no
                    )
                    new_attempt = str(attempt_id or "").strip() or new_attempt_id(new_watch, "watch")
                    if layered is None:
                        previous = self._results.get(scope)
                        if previous is not None and not force_rewatch:
                            state = previous.get("state", "")
                            if state in {DONE, PENDING_EVALUATION}:
                                return _empty_claim(
                                    state, "already_watched", watch_id=previous.get("watch_id", ""),
                                    attempt_id=previous.get("attempt_id", ""), scope_key=scope,
                                    account=account_text, bvid=bvid_text, part=part_no, reused=True,
                                )
                            if state == UNKNOWN:
                                return _empty_claim(
                                    UNKNOWN, "send_state_unknown", watch_id=previous.get("watch_id", ""),
                                    attempt_id=previous.get("attempt_id", ""), scope_key=scope,
                                    account=account_text, bvid=bvid_text, part=part_no,
                                )
                        self._active[scope] = {
                            "watch_id": new_watch, "attempt_id": new_attempt, "account": account_text,
                            "bvid": bvid_text, "part": part_no, "source": source, "budget": [],
                        }
                        self._events[scope] = asyncio.Event()
                        self._results.pop(scope, None)
                        return LeaseClaim(
                            True, ACTIVE, new_watch, new_attempt, scope, account_text,
                            bvid_text, part_no, budget=[],
                        )
                    result = await self._claim_in_db(
                        layered, scope, account_text, bvid_text, part_no, source,
                        new_watch, new_attempt, bool(force_rewatch),
                    )
                    if result.get("acquired"):
                        self._active[scope] = {
                            "watch_id": new_watch, "attempt_id": new_attempt, "account": account_text,
                            "bvid": bvid_text, "part": part_no, "source": source,
                            "budget": list(result.get("budget") or []),
                        }
                        self._events[scope] = asyncio.Event()
                        self._results.pop(scope, None)
                        return LeaseClaim(
                            True, ACTIVE, new_watch, new_attempt, scope, account_text,
                            bvid_text, part_no, budget=list(result.get("budget") or []),
                        )
                    state = str(result.get("state") or "")
                    if state == ACTIVE:
                        # 数据库里还有活跃行但本进程没有持有者：上一次进程崩溃留下的，
                        # 没有可等待的执行者，按未知处理（不抢执行权、不重复扣额）。
                        return _empty_claim(
                            UNKNOWN, "stale_active_lease", watch_id=result.get("watch_id", ""),
                            scope_key=scope, account=account_text, bvid=bvid_text, part=part_no,
                        )
                    if state in {DONE, PENDING_EVALUATION}:
                        return _empty_claim(
                            state, "already_watched", watch_id=result.get("watch_id", ""),
                            attempt_id=result.get("attempt_id", ""), scope_key=scope,
                            account=account_text, bvid=bvid_text, part=part_no, reused=True,
                        )
                    if state == UNKNOWN:
                        return _empty_claim(
                            UNKNOWN, "send_state_unknown", watch_id=result.get("watch_id", ""),
                            scope_key=scope, account=account_text, bvid=bvid_text, part=part_no,
                        )
                    return _empty_claim(
                        state or "refused", result.get("reason", ""), scope_key=scope,
                        account=account_text, bvid=bvid_text, part=part_no,
                    )
            # 同进程已有执行者：等待它完成，再复用结果（自己绝不成为第二个执行者）。
            assert event is not None
            await event.wait()
            async with self._lock:
                outcome = dict(self._results.get(scope) or {})
            state = str(outcome.get("state") or UNKNOWN)
            return _empty_claim(
                state, "waited_for_owner", watch_id=outcome.get("watch_id", ""),
                attempt_id=outcome.get("attempt_id", ""), scope_key=scope,
                account=account_text, bvid=bvid_text, part=part_no,
                reused=state in {DONE, PENDING_EVALUATION}, waited=True,
            )

    async def _claim_in_db(
        self, layered, scope, account, bvid, part, source, watch_id, attempt_id, force_rewatch,
    ) -> dict:
        behavior_budget = layered.behavior_budget

        def _claim(conn):
            from .storage.db import now

            at = now()
            row = conn.execute(
                "SELECT * FROM watch_leases WHERE scope_key=?", (scope,)
            ).fetchone()
            previous_state = ""
            if row is not None:
                previous_state = str(row["state"] or "")
                if previous_state == ACTIVE:
                    return {"acquired": False, "state": ACTIVE, "watch_id": row["watch_id"]}
                if previous_state in {DONE, PENDING_EVALUATION} and not force_rewatch:
                    return {
                        "acquired": False, "state": previous_state,
                        "watch_id": row["watch_id"], "attempt_id": row["attempt_id"],
                    }
                if previous_state == UNKNOWN:
                    return {"acquired": False, "state": UNKNOWN, "watch_id": row["watch_id"]}
            request = ActionRequest(
                key=f"proactive_watch:{watch_id}",
                kind="proactive_watch",
                target_id=bvid,
                metadata={"source": source, "watch_id": watch_id, "watch_scope": scope, "reservation_only": True},
            )
            allowed, reason, reservations = behavior_budget.reserve_in_transaction(conn, request, at)
            if not allowed:
                return {"acquired": False, "state": "budget_exhausted", "reason": reason}
            budget_json = json.dumps(
                [reservation.as_dict() for reservation in reservations], ensure_ascii=False
            )
            if row is None:
                cursor = conn.execute(
                    "INSERT INTO watch_leases(scope_key,watch_id,attempt_id,account,bvid,part,source,"
                    "state,budget,detail,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (scope, watch_id, attempt_id, account, bvid, int(part), str(source or ""),
                     ACTIVE, budget_json, "", at, at),
                )
            else:
                cursor = conn.execute(
                    "UPDATE watch_leases SET watch_id=?,attempt_id=?,account=?,bvid=?,part=?,source=?,"
                    "state=?,budget=?,detail='',created_at=?,updated_at=?,finished_at=NULL "
                    "WHERE scope_key=? AND state IN (?,?,?)",
                    (watch_id, attempt_id, account, bvid, int(part), str(source or ""), ACTIVE,
                     budget_json, at, at, scope, RELEASED, DONE, PENDING_EVALUATION),
                )
            if int(cursor.rowcount or 0) != 1:
                raise ActionAdmissionError(
                    f"watch_lease_persist_failed:{scope}:rows={cursor.rowcount}"
                )
            return {"acquired": True, "watch_id": watch_id, "budget": json.loads(budget_json)}

        try:
            return await layered.db.run(_claim)
        except (ActionAdmissionError, BudgetReservationError):
            raise

    async def finish(self, plugin, watch_id, state, reason="", detail="") -> bool:
        """落定一次观看。只有仍处于 active 的租约能被落定一次（重复调用无副作用、不重复退额）。"""
        watch = str(watch_id or "").strip()
        if not watch or state not in TERMINAL_STATES:
            return False
        layered = self.layered_for(plugin)
        transitioned = False
        scope = ""
        active = None
        for key, info in list(self._active.items()):
            if info.get("watch_id") == watch:
                scope = key
                active = info
                break
        if layered is not None:
            transitioned = await self._finish_in_db(layered, watch, state, str(reason or "")[:200])
            if transitioned and not scope:
                try:
                    row = await layered.db.fetch_one(
                        "SELECT scope_key FROM watch_leases WHERE watch_id=?", (watch,)
                    )
                    if row is not None:
                        scope = str(row["scope_key"])
                except Exception:
                    scope = ""
        elif active is not None:
            transitioned = True
        if active is not None:
            attempt_id = active.get("attempt_id", "")
            bvid = active.get("bvid", "")
            account = active.get("account", "")
            part = active.get("part", 1)
        else:
            attempt_id, bvid, account, part = "", "", "", 1
        if transitioned and scope:
            self._active.pop(scope, None)
            self._results[scope] = {
                "state": state, "watch_id": watch, "attempt_id": attempt_id,
                "reason": str(reason or ""), "bvid": bvid, "account": account, "part": part,
            }
            event = self._events.pop(scope, None)
            if event is not None:
                event.set()
        return transitioned

    async def _finish_in_db(self, layered, watch_id, state, detail) -> bool:
        behavior_budget = layered.behavior_budget

        def _finish(conn):
            from .storage.db import now

            at = now()
            row = conn.execute(
                "SELECT scope_key,budget FROM watch_leases WHERE watch_id=? AND state=?",
                (watch_id, ACTIVE),
            ).fetchone()
            if row is None:
                return False
            try:
                reservations = json.loads(row["budget"] or "[]")
            except (TypeError, ValueError):
                reservations = []
            budget_json = row["budget"] or "[]"
            if state == RELEASED:
                behavior_budget.refund_in_transaction(conn, reservations, at)
                budget_json = "[]"
            cursor = conn.execute(
                "UPDATE watch_leases SET state=?,budget=?,detail=?,updated_at=?,finished_at=? "
                "WHERE watch_id=? AND state=?",
                (state, budget_json, str(detail or "")[:200], at, at, watch_id, ACTIVE),
            )
            if int(cursor.rowcount or 0) != 1:
                raise ActionAdmissionError(f"watch_lease_finish_failed:{watch_id}:rows={cursor.rowcount}")
            return True

        return bool(await layered.db.run(_finish))

    async def refund_reason(self, plugin, bvid, reason, watch_id=""):
        """旧接口兼容：按 watch_id（优先）或仍活跃的同稿件租约退回一次。"""
        if watch_id:
            return await self.finish(plugin, watch_id, RELEASED, reason=reason)
        for scope, info in list(self._active.items()):
            if str(info.get("bvid") or "") == str(bvid or "").strip():
                return await self.finish(plugin, info.get("watch_id", ""), RELEASED, reason=reason)
        return False


def get_watch_lease_manager(plugin) -> WatchLeaseManager:
    manager = getattr(plugin, "_watch_lease_manager", None)
    if manager is None:
        manager = WatchLeaseManager()
        try:
            setattr(plugin, "_watch_lease_manager", manager)
        except Exception:
            pass
    return manager


async def recover_watch_leases(layered) -> int:
    """重启对账：上次进程留下的 active 租约转为 unknown，保留占额，不自动重跑。"""
    if layered is None or not getattr(layered, "is_open", False):
        return 0

    def _recover(conn):
        from .storage.db import now

        at = now()
        cursor = conn.execute(
            "UPDATE watch_leases SET state=?,detail=?,updated_at=?,finished_at=? WHERE state=?",
            (UNKNOWN, "restart_during_watch", at, at, ACTIVE),
        )
        return int(cursor.rowcount or 0)

    return int(await layered.db.run(_recover) or 0)
