"""脚本化 HTTP 替身（测试用，不联网）。

在 ``plugin_http_session`` 这一层替换 aiohttp，让测试能看到「一次写请求
到底创建了几次请求对象、其中几次真的派发到了传输层」。

用法::

    server = FakeHttp(HttpOutcome.json({"code": 0}), HttpOutcome.timeout())
    with install_fake_http(server):
        payload, response = await plugin._http_post(url, headers={}, data={})
    assert len(server.attempts) == 3       # 当前实现默认重试 2 次 → 3 次尝试
    assert len(server.dispatched) == 3     # 三次都真的进入了传输层

语义（后续 A2 三态判定的基础）::

    kind            attempts  dispatched  表现
    ok               +1        +1         返回 response（status / json / text）
    http_412         +1        +1         status=412 的响应（html）
    corrupt          +1        +1         200 响应，.json() 抛 JSONDecodeError
    timeout          +1        +1         进入传输层后抛 asyncio.TimeoutError
    disconnect       +1        +1         进入传输层后抛 ConnectionResetError
    not_dispatched   +1        +0         未到传输层就抛 ClientConnectionError

- ``attempts``：调用 ``s.post`` / ``s.get`` 创建请求对象即记一条；
- ``dispatched``：请求进入 ``async with``（真正发出）才记一条；
- 脚本按调用顺序消费；没有脚本时用 ``default``（默认 None → 抛 AssertionError，
  避免测试没写清期望却悄悄通过）。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
from dataclasses import dataclass, field
import importlib
import json
from typing import Any
from unittest import mock

import aiohttp


@dataclass
class HttpOutcome:
    """一次请求的脚本化结果。用类方法构造，不用直接实例化。"""

    kind: str
    payload: Any = None
    text: str | None = None
    status: int = 200
    headers: dict = field(default_factory=dict)
    cookies: dict = field(default_factory=dict)

    @classmethod
    def json(cls, payload: Any, *, status: int = 200, headers: dict | None = None,
             cookies: dict | None = None) -> "HttpOutcome":
        """正常 JSON 响应（status 默认 200）。"""
        return cls(kind="ok", payload=payload, status=status,
                   headers=dict(headers or {}), cookies=dict(cookies or {}))

    @classmethod
    def raw_text(cls, text: str, *, status: int = 200, headers: dict | None = None,
                 cookies: dict | None = None) -> "HttpOutcome":
        """正常文本响应（.json() 会尝试解析这段文本，解析不了就抛）。"""
        return cls(kind="ok", text=text, status=status,
                   headers=dict(headers or {}), cookies=dict(cookies or {}))

    @classmethod
    def http_412(cls, text: str = "<html><body>412 Precondition Failed</body></html>") -> "HttpOutcome":
        """B 站风控页：HTTP 412 + HTML 正文（不是 JSON）。"""
        return cls(kind="ok", text=text, status=412, headers={"Content-Type": "text/html"})

    @classmethod
    def corrupt(cls, text: str = "{not valid json") -> "HttpOutcome":
        """响应 200 但正文不是合法 JSON：.json() 抛 json.JSONDecodeError。"""
        return cls(kind="ok", text=text, status=200,
                   headers={"Content-Type": "application/json"})

    @classmethod
    def timeout(cls, message: str = "timed out waiting for response") -> "HttpOutcome":
        """请求已派发，等待回执超时（传输层抛 asyncio.TimeoutError）。"""
        return cls(kind="timeout", text=message)

    @classmethod
    def disconnect(cls, message: str = "connection reset by peer") -> "HttpOutcome":
        """请求已派发，连接被重置（抛 ConnectionResetError）。"""
        return cls(kind="disconnect", text=message)

    @classmethod
    def not_dispatched(cls, message: str = "connection refused before dispatch") -> "HttpOutcome":
        """连不上 / 未派发：抛 aiohttp.ClientConnectionError，不计入 dispatched。"""
        return cls(kind="not_dispatched", text=message)


@dataclass
class RequestRecord:
    """记录一次 ``s.post`` / ``s.get`` 调用。"""

    method: str
    url: str
    kwargs: dict = field(default_factory=dict)
    outcome: HttpOutcome | None = None


class FakeHttpResponse:
    """够用的 aiohttp 响应形状：status / headers / cookies / json() / text() / read()。"""

    def __init__(self, outcome: HttpOutcome):
        self._outcome = outcome
        self.status = int(outcome.status)
        self.headers = dict(outcome.headers)
        self.cookies = dict(outcome.cookies)
        self.url = ""
        self.reason = "OK" if self.status == 200 else "Precondition Failed"

    async def json(self, *args, **kwargs):
        if self._outcome.payload is not None:
            return copy.deepcopy(self._outcome.payload)
        if self._outcome.text is not None:
            return json.loads(self._outcome.text)
        raise json.JSONDecodeError("Expecting value", "", 0)

    async def text(self, *args, **kwargs) -> str:
        if self._outcome.text is not None:
            return self._outcome.text
        return json.dumps(self._outcome.payload, ensure_ascii=False)

    async def read(self) -> bytes:
        return (await self.text()).encode("utf-8")

    def release(self) -> None:
        return None

    def close(self) -> None:
        return None

    async def __aenter__(self) -> "FakeHttpResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _PendingRequest:
    """对应 aiohttp 的 ``_RequestContextManager``：进入 async with 时才真正派发。"""

    def __init__(self, server: "FakeHttp", record: RequestRecord):
        self._server = server
        self._record = record

    async def __aenter__(self) -> FakeHttpResponse:
        outcome = self._server._take_outcome(self._record)
        self._record.outcome = outcome
        if outcome.kind == "not_dispatched":
            raise aiohttp.ClientConnectionError(outcome.text or "connection refused before dispatch")
        self._server.dispatched.append(self._record)
        if outcome.kind == "timeout":
            raise asyncio.TimeoutError(outcome.text or "timed out waiting for response")
        if outcome.kind == "disconnect":
            raise ConnectionResetError(outcome.text or "connection reset by peer")
        if outcome.kind != "ok":
            raise AssertionError(f"FakeHttp: 未知 outcome kind={outcome.kind!r}")
        return FakeHttpResponse(outcome)

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class FakeHttp:
    """可当 ``plugin_http_session`` 用的脚本化 HTTP 替身。

    ``FakeHttp(...)`` 本身既是 ``plugin_http_session`` 的替代函数，也是
    ``async with`` 会话对象：``fake(config)`` 返回自己；``async with fake(...) as s`` 的
    ``s`` 也是自己，提供 ``post`` / ``get``。
    """

    def __init__(self, *outcomes: HttpOutcome, default: HttpOutcome | None = None):
        self._script: list[HttpOutcome] = list(outcomes)
        self.default = default
        self.attempts: list[RequestRecord] = []
        self.dispatched: list[RequestRecord] = []

    # -- plugin_http_session(config) 与会话上下文 ---------------------------
    def __call__(self, config: Any = None) -> "FakeHttp":
        return self

    async def __aenter__(self) -> "FakeHttp":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    # -- 脚本管理 -----------------------------------------------------------
    def add(self, *outcomes: HttpOutcome) -> "FakeHttp":
        self._script.extend(outcomes)
        return self

    def _take_outcome(self, record: RequestRecord) -> HttpOutcome:
        if self._script:
            return self._script.pop(0)
        if self.default is not None:
            return self.default
        raise AssertionError(
            f"FakeHttp: 未预期的请求 {record.method} {record.url}（脚本已耗尽，请 add() 或设置 default）"
        )

    # -- 请求方法 -----------------------------------------------------------
    def _request(self, method: str, url: str, kwargs: dict) -> _PendingRequest:
        record = RequestRecord(method=method.upper(), url=str(url), kwargs=dict(kwargs))
        self.attempts.append(record)
        return _PendingRequest(self, record)

    def post(self, url: str, **kwargs) -> _PendingRequest:
        return self._request("POST", url, kwargs)

    def get(self, url: str, **kwargs) -> _PendingRequest:
        return self._request("GET", url, kwargs)

    # -- 观察辅助 -----------------------------------------------------------
    def count(self, method: str | None = None, *, dispatched_only: bool = False) -> int:
        records = self.dispatched if dispatched_only else self.attempts
        if method is None:
            return len(records)
        wanted = method.upper()
        return sum(1 for record in records if record.method == wanted)

    @property
    def posted(self) -> list[RequestRecord]:
        return [record for record in self.attempts if record.method == "POST"]

    @property
    def dispatched_posts(self) -> list[RequestRecord]:
        return [record for record in self.dispatched if record.method == "POST"]


#: 这些模块在导入时把 ``plugin_http_session`` 绑到了自己的命名空间；
#: 只 patch ``core.network`` 不够，必须逐个替换模块级引用。
DEFAULT_HTTP_MODULES = (
    "core.network",
    "core.utils",
    "core.bilibili",
    "core.dynamic",
    "core.search",
    "core.share",
    "core.vision",
    "core.lm_bridge",
)


@contextlib.contextmanager
def install_fake_http(server: FakeHttp, *, modules=DEFAULT_HTTP_MODULES):
    """把 ``plugin_http_session`` 换成 *server*，退出上下文自动还原。

    ``modules`` 里每个已导入（或可导入）的模块，若其命名空间里有
    ``plugin_http_session``，就 patch 成同一个 *server*。默认覆盖所有在导入时
    拷贝了该函数的 core 模块。导入失败会抛出（不静默跳过），以免替身没装上。
    """
    patchers = []
    try:
        for name in modules:
            module = importlib.import_module(name)
            if not hasattr(module, "plugin_http_session"):
                continue
            patcher = mock.patch.object(module, "plugin_http_session", server)
            patcher.start()
            patchers.append(patcher)
        yield server
    finally:
        for patcher in reversed(patchers):
            patcher.stop()
