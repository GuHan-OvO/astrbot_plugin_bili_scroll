"""插件侧接线：高分判定、候选构造、F1 观看事实构造、状态投影入口。

只被 ``core/proactive.py`` / ``core/video.py`` / ``core/webui_bridge.py`` 调用；
所有失败都在这里吞成固定码日志，绝不影响观看主流程或旧桥。
"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from typing import Any, Mapping

from ..config import OWNER_RECOMMEND_LOG_FILE
from ..safe_logger import logger
from .client import (
    CepClient,
    config_bool,
)
from .status import (
    CONFIG_KEY_PUSH,
    CONFIG_KEY_ROLE_ACTIVITY_WRITE,
    CONFIG_KEY_ROUTINE,
    build_status_dto,
)

_BVID_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def get_cep_client(plugin: Any) -> CepClient:
    """取插件实例上的 CEP 客户端；没有就建一个（仅内存，不启动后台循环）。"""
    client = getattr(plugin, "_cep_client", None)
    if isinstance(client, CepClient):
        return client
    client = CepClient(plugin)
    try:
        plugin._cep_client = client
    except Exception:
        pass
    return client


def _plain_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        value = str(value or "")
    cleaned = _CONTROL_RE.sub(" ", value).replace("\t", " ")
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit].strip()


def _score_value(score: Any) -> float | None:
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return None
    value = float(score)
    if value != value or value < 1.0 or value > 10.0:
        return None
    return value


def _min_score(plugin: Any) -> int:
    try:
        config = getattr(plugin, "config", {})
        value = int(config.get("RECOMMEND_OWNER_MIN_SCORE", 7))
    except Exception:
        value = 7
    return max(1, min(10, value))


def watch_recommendable(plugin: Any, evaluation: Any, score: Any) -> bool:
    """高分判定（与 ``_can_recommend_owner`` 同口径的静态部分，不含旧渠道开关/账本）。"""
    if not config_bool(plugin, CONFIG_KEY_PUSH):
        return False
    if not isinstance(evaluation, Mapping):
        return False
    if evaluation.get("recommend_owner") is not True:
        return False
    if not str(evaluation.get("recommend_reason") or "").strip():
        return False
    value = _score_value(score)
    if value is None:
        return False
    return _min_score(plugin) <= value <= 10.0


def cep_owns_owner_recommend(plugin: Any, evaluation: Any, score: Any, bvid: str = "") -> bool:
    """CEP 总闸开且高分候选成立 → 该候选的自动推荐路由只归 CEP，旧桥不再直发。

    只看静态高分条件（不含 CEP 台账状态）：即使本轮已提交/被拒/待授权，也不能
    在同一轮再走旧推荐通道，避免重复触达。
    """
    return watch_recommendable(plugin, evaluation, score)


def _legacy_recommended(plugin: Any, bvid: str) -> bool:
    if not bvid:
        return False
    known = getattr(plugin, "_owner_recommended_bvids", None)
    try:
        if known is not None and bvid in known:
            return True
    except Exception:
        pass
    loader = getattr(plugin, "_load_json", None)
    if callable(loader):
        try:
            ledger = loader(OWNER_RECOMMEND_LOG_FILE, {})
        except Exception:
            ledger = {}
        if isinstance(ledger, Mapping) and bvid in ledger:
            return True
    return False


def build_watch_candidate(plugin: Any, *, bvid: str, title: Any, score: Any, review: Any,
                          content_summary: Any, now: float) -> dict[str, Any] | None:
    """把一次高分观看折成客观主动候选；summary ≤500，facts 小且有界。"""
    clean_bvid = str(bvid or "").strip()
    if not _BVID_RE.fullmatch(clean_bvid):
        return None
    value = _score_value(score)
    if value is None:
        return None
    day = datetime.fromtimestamp(float(now)).strftime("%Y%m%d")
    clean_title = _plain_text(title, 100) or clean_bvid
    clean_review = _plain_text(review, 180)
    clean_content = _plain_text(content_summary, 360)
    score_text = f"{value:g}"
    parts = [f"看完《{clean_title}》（{clean_bvid}），我打了{score_text}分。"]
    if clean_review:
        parts.append(f"感受：{clean_review}")
    if clean_content:
        parts.append(f"内容：{clean_content}")
    summary = _plain_text(" ".join(parts), 500)
    if not summary:
        return None
    # 小而有界：3 个客观键；不含 UID/账号/凭据/user_explicit。
    facts = {"kind": "bili_video", "bvid": clean_bvid, "score": round(value, 1)}
    return {
        "signal_id": f"bili-{clean_bvid}-{day}",
        "idempotency_key": f"bili:{clean_bvid}:{day}",
        "bvid": clean_bvid,
        "day": day,
        "summary": summary,
        "facts": facts,
        "urgency": "ambient",
        "ttl_seconds": 1800,
        "purpose": "chat",
    }


def build_watch_fact(*, watch_item: Mapping[str, Any], bvid: str, title: Any, review: Any,
                     content_summary: Any, basis: Any, partial: Any) -> dict[str, Any] | None:
    """把观看记录折成 F1 ``record_video_watch`` 的受限事实（只含已完成观看）。"""
    watch_id = str((watch_item or {}).get("watch_id") or "").strip()
    if not watch_id or len(watch_id) > 120:
        return None
    clean_bvid = str(bvid or "").strip()
    if not _BVID_RE.fullmatch(clean_bvid):
        return None
    basis_text = str(basis or "").strip().lower()
    if partial is True or bool((watch_item or {}).get("partial")):
        evidence = "partial"
    elif basis_text == "subtitles":
        evidence = "subtitles"
    elif basis_text == "video_media":
        evidence = "full"
    else:
        evidence = "full"
    clean_title = _plain_text(title, 80)
    clean_summary = _plain_text(content_summary, 160) or _plain_text(review, 160)
    clean_reflection = _plain_text(review, 80)
    if not (clean_title or clean_summary):
        return None
    return {
        "watch_id": watch_id,
        "video_ref": clean_bvid,
        "evidence": evidence,
        "title": clean_title,
        "summary": clean_summary,
        "reflection": clean_reflection,
    }


async def after_watch(plugin: Any, *, watch_item: Mapping[str, Any], evaluation: Any, score: Any,
                      review: Any, content_summary: Any, title: Any, bvid: str, basis: Any,
                      partial: Any = False) -> None:
    """观看完成后的统一出口（主动链与工具链共用）。任何失败都不外抛。"""
    try:
        if not config_bool(plugin, CONFIG_KEY_PUSH):
            return
    except Exception:
        return
    client = get_cep_client(plugin)
    # ① C-3 push：只在本地高分判定成立、且旧账本没推荐过时才形成候选。
    try:
        # 主人已明确暂停这类分享时，不把候选交给陪伴插件；不影响 F1 观看事实。
        owner_veto = False
        gate = getattr(plugin, "_owner_share_gate", None)
        if callable(gate):
            try:
                item = watch_item if isinstance(watch_item, Mapping) else {}
                evaluation_map = evaluation if isinstance(evaluation, Mapping) else {}
                decision = gate(
                    {
                        "bvid": bvid,
                        "title": title,
                        "up_mid": str(item.get("up_mid") or ""),
                        "up_name": item.get("up_name") or "",
                        "tname": evaluation_map.get("partition") or item.get("tname") or "",
                    },
                    evaluation=evaluation_map,
                    watch_id=str(item.get("watch_id") or ""),
                )
                owner_veto = bool((decision or {}).get("veto"))
            except Exception:
                owner_veto = False
        if watch_recommendable(plugin, evaluation, score) and not _legacy_recommended(plugin, bvid) and not owner_veto:
            now = float(client._clock())
            candidate = build_watch_candidate(
                plugin, bvid=bvid, title=title, score=score, review=review,
                content_summary=content_summary, now=now,
            )
            if candidate is not None:
                await client.publish_watch_recommendation(candidate)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("[BiliBot] CEP 候选提交异常，已忽略（不影响观看）")
    # ② C-4 F1：单独开关 + 宿主声明 + 窗口显式授权都满足才写长期经历。
    try:
        if client.f1_enabled():
            fact = build_watch_fact(
                watch_item=watch_item, bvid=bvid, title=title, review=review,
                content_summary=content_summary, basis=basis, partial=partial,
            )
            if fact is not None:
                await client.record_video_watch(fact)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("[BiliBot] CEP F1 记录异常，已忽略（不影响观看）")


def cep_f1_claims_legacy_memory(plugin: Any) -> bool:
    """F1 已启用且拿到窗口授权时，旧陪伴记忆写入让位，避免双写同一经历。"""
    try:
        if not config_bool(plugin, CONFIG_KEY_PUSH) or not config_bool(plugin, CONFIG_KEY_ROLE_ACTIVITY_WRITE):
            return False
        client = getattr(plugin, "_cep_client", None)
        if not isinstance(client, CepClient):
            return False
        return bool(client.f1_claims_legacy_memory())
    except Exception:
        return False


def build_companion_status(plugin: Any, *, now: float | None = None) -> dict[str, Any]:
    """GET /companion/status 的唯一数据入口：纯读内存快照，绝不调用宿主方法。"""
    client = getattr(plugin, "_cep_client", None)
    state = client.public_state() if isinstance(client, CepClient) else None
    enabled = config_bool(plugin, CONFIG_KEY_PUSH)
    if now is None:
        clock = getattr(client, "_clock", None) if isinstance(client, CepClient) else None
        now = float(clock()) if callable(clock) else time.time()
    return build_status_dto(state, now=float(now), local_enabled=enabled)


def companion_diagnostics(plugin: Any) -> dict[str, Any]:
    """内部诊断（F1/F2 真实状态）；不进入 P-03 HTTP DTO。"""
    client = getattr(plugin, "_cep_client", None)
    if isinstance(client, CepClient):
        return client.diagnostics()
    now = time.time()
    dto = build_status_dto(None, now=now, local_enabled=config_bool(plugin, CONFIG_KEY_PUSH))
    return {
        "host": {"state": dto["host"]["state"], "id": None, "version": None,
                 "cep_v2": False, "reason": "awaiting_host_ack"},
        "registered": False,
        "registration_error": "",
        "authorization": dto["authorization"],
        "proactive_signal": {**{k: dto["capabilities"][0][k] for k in ("state", "evidence", "reason")},
                             "last_status": "", "last_code": ""},
        "f1": {"state": "disabled", "evidence": "local_only", "reason": "local_switch_off",
               "config_key": CONFIG_KEY_ROLE_ACTIVITY_WRITE, "last_status": "", "last_code": "",
               "last_ingested": False},
        "f2": {"state": "disabled", "evidence": "local_only", "reason": "local_switch_off",
               "config_key": CONFIG_KEY_ROUTINE, "registered": False, "execution_authorized": False,
               "last_status": "", "last_code": ""},
    }
