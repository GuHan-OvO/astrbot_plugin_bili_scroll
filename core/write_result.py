"""外发写请求的三态回执：ok / failed_definitely / unknown。

- ``ok``：平台明确受理（code=0），可带回执编号（rpid 等）。
- ``failed_definitely``：可证明没有派发（本地校验失败、连接都没建立）或平台明确拒绝
  （返回了非 0 的 code / 风控 412）。只有这一档允许按既有事务规则退一次预算、
  允许调用方重试或换允许的降级路径。
- ``unknown``：请求可能已经到达平台，但回执丢了（超时、断连、响应体损坏/解析不出）。
  不自动重试、不退额、不换渠道。

旧调用方按真假判断时，只有 ``ok`` 为真；新调用方应显式读 ``state`` / ``ok``。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from enum import Enum

import aiohttp


class WriteState(str, Enum):
    OK = "ok"
    FAILED_DEFINITELY = "failed_definitely"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class WriteResult:
    state: WriteState
    reason: str = ""
    code: int | None = None
    message: str = ""
    rpid: int = 0

    def __bool__(self) -> bool:
        return self.state is WriteState.OK

    @property
    def ok(self) -> bool:
        return self.state is WriteState.OK

    @property
    def failed_definitely(self) -> bool:
        return self.state is WriteState.FAILED_DEFINITELY

    @property
    def unknown(self) -> bool:
        return self.state is WriteState.UNKNOWN

    @property
    def value(self):
        """成功时的回执值：有 rpid 给 rpid，否则 True；非成功为 None。"""
        if not self.ok:
            return None
        return self.rpid or True

    @classmethod
    def success(cls, rpid: int = 0, code: int = 0, message: str = "") -> "WriteResult":
        return cls(WriteState.OK, code=code, message=message, rpid=int(rpid or 0))

    @classmethod
    def failed(cls, reason: str = "rejected", code: int | None = None, message: str = "") -> "WriteResult":
        return cls(WriteState.FAILED_DEFINITELY, reason=str(reason or "rejected"), code=code, message=str(message or ""))

    @classmethod
    def unknown_state(cls, reason: str = "send_state_unknown", message: str = "") -> "WriteResult":
        return cls(WriteState.UNKNOWN, reason=str(reason or "send_state_unknown"), message=str(message or ""))


def result_state(value) -> str:
    """取 tri-state；不是 WriteResult 的旧返回值返回空串（按旧布尔语义处理）。"""
    state = getattr(value, "state", None)
    if isinstance(state, WriteState):
        return state.value
    if isinstance(value, WriteResult):
        return value.state.value
    return ""


def is_ok(value) -> bool:
    """兼容旧调用方（bool/int）与新三态结果的成功判断。"""
    if isinstance(value, WriteResult):
        return value.ok
    return bool(value)


def receipt_rpid(value) -> int:
    """从三态结果或旧返回值里取平台回执编号；没有回执给 0。"""
    if isinstance(value, WriteResult):
        return int(value.rpid or 0) if value.ok else 0
    if isinstance(value, int) and not isinstance(value, bool):
        return int(value)
    return 0


def receipt_text(value) -> str:
    """失败/未知原因的可读文案（用于工具回给模型或日志）。"""
    if isinstance(value, WriteResult):
        return str(value.message or value.reason or "").strip()
    return ""


def classify_write_exception(exc: BaseException) -> WriteResult:
    """把写请求抛出的异常折成三态。

    只有能证明请求尚未离开本机（连接建立阶段的 ClientConnectionError，且不是
    服务器断连类）才归为 ``failed_definitely``；超时、连接被重置、服务器断连、
    响应体损坏/解析失败及无法归类的异常都可能是「已派发但回执不明」→ ``unknown``。
    """
    if isinstance(exc, asyncio.CancelledError):
        raise exc
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return WriteResult.unknown_state("timeout", f"请求超时：{exc}")
    if isinstance(exc, aiohttp.ServerConnectionError):
        return WriteResult.unknown_state("connection_lost", f"服务器断连：{exc}")
    if isinstance(exc, aiohttp.ClientConnectionError):
        # 连接建立阶段就失败（DNS/拒绝连接/未派发的传输层异常）：可证明没发出去。
        return WriteResult.failed("not_dispatched", message=f"请求未发出：{exc}")
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return WriteResult.unknown_state("corrupt_response", f"响应解析失败：{exc}")
    if isinstance(exc, (ConnectionError, OSError)):
        return WriteResult.unknown_state("connection_lost", f"连接异常：{exc}")
    if isinstance(exc, aiohttp.ClientError):
        return WriteResult.unknown_state("transport_error", f"传输异常：{exc}")
    return WriteResult.unknown_state("unexpected_error", f"请求异常：{exc}")
