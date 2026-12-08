"""LivingMemory 适配：把看过的视频写进它的外部记忆 API。

LivingMemory（第三方，lxfight-s）默认关着外部 API；开启后在本机起一个 HTTP 监听
（默认 `127.0.0.1:7801`），用 Bearer 令牌调 `POST /page/external/memories` 写记忆，
`idempotency_key` 天然适合拿 BV 号做幂等。

设计取向与 mc_bridge 一致：
- 只用 HTTP，不 import 对方模块，避免版本耦合；
- 任何失败都静默降级（debug 日志），绝不影响本轮看视频；
- 开关独立于陪伴联动（`LINK_COMPANION_INJECT_WATCH`），因为它面向的是另一个记忆插件。
"""

from __future__ import annotations

from typing import Any

import aiohttp

from .mc_bridge import _clip, _importance_for_score, _watch_metadata, _watch_tags
from .mc_bridge import build_watch_memory_text
from .network import plugin_http_session
from .safe_logger import logger

LM_DEFAULT_API_BASE = "http://127.0.0.1:7801/page/external"
"""与 LivingMemory 文档里的默认监听地址一致。"""

LM_WRITE_TIMEOUT_SECONDS = 8
"""写入超时要短：看视频主流程不能被一个可选记忆落点卡住。"""


def _config_text(plugin: Any, key: str, default: str = "") -> str:
    try:
        return str(plugin.config.get(key, default) or "").strip()
    except Exception:
        return default


def _api_base(plugin: Any) -> str:
    base = _config_text(plugin, "BILI_LIVINGMEMORY_API_BASE", LM_DEFAULT_API_BASE)
    return base.rstrip("/")


def livingmemory_ready(plugin: Any) -> tuple[bool, str]:
    """返回 (是否可用, 不可用原因)。原因只写日志，不发到聊天。"""
    if not plugin.config.get("BILI_LIVINGMEMORY_ENABLE", False):
        return False, "开关未开启（BILI_LIVINGMEMORY_ENABLE）"
    if not _api_base(plugin):
        return False, "未配置 API 地址"
    if not _config_text(plugin, "BILI_LIVINGMEMORY_API_KEY"):
        return False, "未配置 API Key"
    return True, ""


def _payload(entry: dict, content: str) -> dict:
    bvid = _clip(entry.get("bvid"), 20)
    payload = {
        "content": content,
        "importance": _importance_for_score(entry.get("score")),
        "tags": _watch_tags(entry),
        "metadata": _watch_metadata(entry),
    }
    if bvid:
        payload["idempotency_key"] = f"bilibot_watch_{bvid}"
    return payload


async def remember_watch_entry(plugin: Any, entry: dict, *, generated_text: str = "") -> bool:
    """把一次观看写进 LivingMemory；成功返回 True，任何失败都返回 False。"""
    ready, reason = livingmemory_ready(plugin)
    if not ready:
        logger.debug(f"[BiliBot] LivingMemory 未启用：{reason}")
        return False

    entry = entry if isinstance(entry, dict) else {}
    content = _clip(generated_text, 400) or build_watch_memory_text(entry)
    if not content:
        logger.debug("[BiliBot] LivingMemory 正文为空，跳过写入")
        return False

    token = _config_text(plugin, "BILI_LIVINGMEMORY_API_KEY")
    url = f"{_api_base(plugin)}/memories"
    timeout = aiohttp.ClientTimeout(total=LM_WRITE_TIMEOUT_SECONDS)
    try:
        async with plugin_http_session(plugin.config) as session:
            async with session.post(
                url,
                json=_payload(entry, content),
                headers={"Authorization": f"Bearer {token}"},
                timeout=timeout,
            ) as response:
                if response.status != 200:
                    logger.debug(f"[BiliBot] LivingMemory 写入返回 {response.status}")
                    return False
                data = await response.json(content_type=None)
                if isinstance(data, dict) and str(data.get("status", "")) == "ok":
                    return True
                logger.debug("[BiliBot] LivingMemory 响应不是 ok，按未写入处理")
                return False
    except Exception as exc:
        logger.debug(f"[BiliBot] 写入 LivingMemory 失败（不影响本轮）：{exc}")
        return False


async def recall_watch_memory(plugin: Any, query: str, k: int = 5) -> list:
    """从 LivingMemory 召回与关键词相关的记忆；失败返回空列表。"""
    ready, _ = livingmemory_ready(plugin)
    if not ready or not str(query or "").strip():
        return []
    token = _config_text(plugin, "BILI_LIVINGMEMORY_API_KEY")
    timeout = aiohttp.ClientTimeout(total=LM_WRITE_TIMEOUT_SECONDS)
    try:
        async with plugin_http_session(plugin.config) as session:
            async with session.post(
                f"{_api_base(plugin)}/recall",
                json={"query": str(query)[:200], "k": max(1, min(20, int(k)))},
                headers={"Authorization": f"Bearer {token}"},
                timeout=timeout,
            ) as response:
                if response.status != 200:
                    return []
                data = await response.json(content_type=None)
    except Exception as exc:
        logger.debug(f"[BiliBot] LivingMemory 召回失败：{exc}")
        return []
    if not isinstance(data, dict):
        return []
    items = data.get("data") or data.get("memories") or []
    return items if isinstance(items, list) else []
