"""带故障注入的存储替身（测试用）。

``FaultyDatabase`` 包住一个真实的 ``core.storage.db.Database``（或任何同形对象），
在匹配的 SQL 上注入 A6 需要的两类故障：

1. **写失败**：``add_rule("INSERT INTO actions", action="raise")`` —— 匹配的
   ``execute`` / ``run`` / ``transaction`` 里的语句直接抛异常（默认
   ``sqlite3.OperationalError``），由调用方的事务回滚。
2. **条件 UPDATE 影响 0 行**：``add_rule("UPDATE actions SET state='running'",
   action="zero_rows")`` —— 该语句不真正执行，返回 ``rowcount=0``，用来模拟
   ``on_action_started`` 的 ``WHERE state='queued'`` 没命中（或写没落库）。

用法::

    db = FaultyDatabase(layered.db)
    db.add_rule("UPDATE actions SET state='running'", action="zero_rows")
    layered.db = db
    ...

规则默认永久生效；``times=N`` 只生效 N 次。``match`` 是大小写不敏感的子串匹配。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any


_DEFAULT_EXC_MESSAGE = "database is locked (injected by FaultyDatabase)"


class _ZeroCursor:
    """模拟「WHERE 没命中任何行」的游标：rowcount=0，读为空。"""

    lastrowid = None
    rowcount = 0

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def fetchmany(self, *args, **kwargs):
        return []

    def __iter__(self):
        return iter(())


@dataclass
class _FaultRule:
    match: str
    action: str  # "raise" | "zero_rows"
    exc: BaseException | None = None
    remaining: int | None = None  # None = 一直生效


class FaultyConnection:
    """包住 sqlite3 连接，只拦 ``execute``；其余属性透传。"""

    def __init__(self, conn: Any, owner: "FaultyDatabase"):
        self._conn = conn
        self._owner = owner

    def execute(self, sql: str, params: Any = ()):
        rule = self._owner._match(sql)
        if rule is not None:
            if rule.action == "raise":
                raise rule.exc
            return _ZeroCursor()
        return self._conn.execute(sql, params)

    def executemany(self, sql: str, rows: Any):
        rule = self._owner._match(sql)
        if rule is not None:
            if rule.action == "raise":
                raise rule.exc
            return _ZeroCursor()
        return self._conn.executemany(sql, rows)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


class FaultyDatabase:
    """``Database`` 的可注入故障代理；其余接口（fetch/kv/table_counts…）全部透传。"""

    def __init__(self, inner: Any):
        self.inner = inner
        self._rules: list[_FaultRule] = []
        #: 经过本代理的调用记录：(method, 摘要)；便于断言「有没有走到这里」。
        self.calls: list[tuple[str, str]] = []

    # -- 规则 ---------------------------------------------------------------
    def add_rule(self, match: str, *, action: str = "raise", exc: BaseException | None = None,
                 times: int | None = None) -> "FaultyDatabase":
        if action not in {"raise", "zero_rows"}:
            raise ValueError("action must be 'raise' or 'zero_rows'")
        if not match:
            raise ValueError("match must be a non-empty SQL substring")
        if exc is None and action == "raise":
            exc = sqlite3.OperationalError(_DEFAULT_EXC_MESSAGE)
        self._rules.append(_FaultRule(match=str(match), action=action, exc=exc, remaining=times))
        return self

    def clear_rules(self) -> None:
        self._rules.clear()

    def _match(self, sql: Any) -> _FaultRule | None:
        text = str(sql or "").lower()
        for rule in self._rules:
            if rule.match.lower() not in text:
                continue
            if rule.remaining is not None:
                if rule.remaining <= 0:
                    continue
                rule.remaining -= 1
            return rule
        return None

    # -- Database 接口 -------------------------------------------------------
    @property
    def is_open(self) -> bool:
        return bool(self.inner.is_open)

    async def open(self) -> None:
        await self.inner.open()

    async def close(self) -> None:
        await self.inner.close()

    async def execute(self, sql: str, params: Any = ()) -> int:
        self.calls.append(("execute", str(sql)))
        rule = self._match(sql)
        if rule is not None:
            if rule.action == "raise":
                raise rule.exc
            return 0
        return await self.inner.execute(sql, params)

    async def execute_many(self, sql: str, seq: Any) -> None:
        self.calls.append(("execute_many", str(sql)))
        rule = self._match(sql)
        if rule is not None:
            if rule.action == "raise":
                raise rule.exc
            return None
        return await self.inner.execute_many(sql, seq)

    async def run(self, fn, *args: Any) -> Any:
        self.calls.append(("run", getattr(fn, "__name__", "fn")))
        return await self.inner.run(
            lambda conn, *a: fn(FaultyConnection(conn, self), *a), *args
        )

    async def transaction(self, steps: Any) -> None:
        steps = list(steps)
        self.calls.append(("transaction", f"{len(steps)} steps"))

        def _steps(conn):
            wrapped = FaultyConnection(conn, self)
            for sql, params in steps:
                wrapped.execute(sql, params)

        await self.run(_steps)

    async def fetch_all(self, sql: str, params: Any = ()):
        return await self.inner.fetch_all(sql, params)

    async def fetch_one(self, sql: str, params: Any = ()):
        return await self.inner.fetch_one(sql, params)

    async def fetch_value(self, sql: str, params: Any = (), default: Any = None):
        return await self.inner.fetch_value(sql, params, default=default)

    def __getattr__(self, name: str):
        return getattr(self.inner, name)
