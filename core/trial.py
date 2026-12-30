"""试运行（干跑）：只做「取视频 + 预演」，不做任何写操作。

和正式跑一轮的区别：

- **不点赞、不投币、不收藏、不关注、不发评论**（连一次写请求都没有）
- **不写 watch_log**，跑多少次都不影响历史
- **不调模型**去评视频内容（那要下载和分析，又慢又花钱）

它回答的问题是：「现在它能取到什么视频？正式跑的话会动哪些手？」

所以安全、可重复，适合在改完配置之后点一下看看链路通不通。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from .safe_logger import logger
from .evidence import has_watchable_evidence
from .identity import (
    is_watch_id, new_attempt_id, new_request_id, watch_account_from_plugin,
)
from .write_result import WriteResult, is_ok, receipt_rpid

MAX_CANDIDATES = 5
"""只回前几条，够看口味就行。"""

# 正式跑时会读的动作阈值（默认值与上游一致）
ACTION_THRESHOLDS = (
    ("PROACTIVE_LIKE_MIN_SCORE", 6, "点赞"),
    ("PROACTIVE_COIN_MIN_SCORE", 8, "投币"),
)


def _int_config(plugin, key: str, default: int) -> int:
    try:
        return int(plugin.config.get(key, default))
    except Exception:
        return default


def _bool_config(plugin, key: str, default: bool = True) -> bool:
    try:
        value = plugin.config.get(key, default)
    except Exception:
        return default
    return bool(value)


def _candidate(video: dict) -> dict:
    """把候选裁成展示需要的字段，避免把内部标记（`_source` 等）漏给前端。"""
    return {
        "bvid": video.get("bvid", ""),
        "title": video.get("title", ""),
        "up_name": video.get("up_name", ""),
        "play": video.get("play", video.get("view", "")),
        "duration": video.get("duration", ""),
        "tname": video.get("tname", ""),
        "source": video.get("_source", ""),
        "pic": video.get("pic", ""),
    }


def _plan(plugin) -> dict:
    """按当前配置推演「正式跑会做什么」，只是文字，不执行。"""
    items = []
    for key, default, label in ACTION_THRESHOLDS:
        enabled = _bool_config(plugin, key.replace("_MIN_SCORE", ""), True)
        items.append(
            {
                "action": label,
                "enabled": enabled,
                "threshold": _int_config(plugin, key, default),
                "config_key": key,
            }
        )
    return {
        "actions": items,
        "proactive_enabled": _bool_config(plugin, "ENABLE_PROACTIVE", False),
        "note": "试运行不会执行任何写操作；分数达到阈值才动手，且受每日上限约束。",
    }


async def run_trial(plugin) -> dict:
    """跑一次干跑。任何一步失败都只记录，不抛给调用方。"""
    started = time.monotonic()
    result: dict[str, Any] = {
        "ok": True,
        "request_id": new_request_id("trial"),
        "cookie": {},
        "candidates": [],
        "candidate_total": 0,
        "plan": _plan(plugin),
        "errors": [],
        "elapsed_ms": 0,
    }

    # 1. 登录态
    try:
        ok, detail = await plugin.check_cookie()
        result["cookie"] = {"ok": bool(ok), "detail": str(detail)}
    except Exception as exc:
        result["cookie"] = {"ok": False, "detail": f"检查失败：{exc}"}
        result["errors"].append(f"cookie: {exc}")

    # 2. 取视频（只取，不评价、不互动）
    try:
        videos = await plugin._get_pool_videos()
        if not isinstance(videos, list):
            videos = []
        result["candidate_total"] = len(videos)
        result["candidates"] = [_candidate(v) for v in videos[:MAX_CANDIDATES] if isinstance(v, dict)]
    except Exception as exc:
        logger.warning(f"[BiliBot] 试运行取视频失败：{exc}")
        result["errors"].append(f"取视频失败：{exc}")

    result["ok"] = not result["errors"]
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


# ---------------------------------------------------------------- 真跑一条

_STATE_ATTR = "_trial_live_state"

LIVE_COOLDOWN_SECONDS = 30
"""两次真刷之间的最小间隔。300 秒实测太钝（一轮本身就要一两分钟，等于跑完再罚站五分钟后才能继续），30 秒足够挡住连点。

按钮 disabled 只挡得住「同一个页面没刷新」的情况；真正要防的是**连着刷两个视频**——
每刷一次都是一组真实的 B站 写操作，风控是累积的。所以冷却放在后端，刷新页面也拦得住。
"""


def _state(plugin) -> dict:
    state = getattr(plugin, _STATE_ATTR, None)
    if not isinstance(state, dict):
        state = {
            "running": False,
            "started_at": 0.0,
            "finished_at": 0.0,
            "watched": None,
            "error": "",
            "request_id": "",
        }
        setattr(plugin, _STATE_ATTR, state)
    return state


def _watch_entries(plugin) -> list:
    """读 watch_log。失败当空列表——状态展示不值得把任务搞挂。"""
    try:
        from .config import WATCH_LOG_FILE

        data = plugin._load_json(WATCH_LOG_FILE, [])
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _visibility_for_rpid(plugin, rpid) -> str:
    """读复核日志里该 rpid 的最新可见性状态（只读）。"""
    if not rpid:
        return ""
    from .config import VERIFY_LOG_FILE

    try:
        rows = plugin._load_json(VERIFY_LOG_FILE, [])
    except Exception:
        rows = []
    matched = [
        row for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and str(row.get("rpid") or "") == str(rpid)
    ]
    if not matched:
        return "pending"
    return str(matched[-1].get("state") or "")


def _watched_payload(plugin, entry: dict) -> dict:
    """把一条收据整理成自检/试跑展示用的字段（短评/实发原文/受理/可见性分列）。"""
    if not isinstance(entry, dict):
        return {}
    failed = str(entry.get("evaluation_status") or "") == "failed"
    comment_status = str(entry.get("comment_status") or "not_attempted")
    posted_comment = str(entry.get("posted_comment") or "")
    if comment_status == "not_attempted" and posted_comment:
        comment_status = "accepted"
    try:
        comment_rpid = int(entry.get("comment_rpid") or 0)
    except (TypeError, ValueError):
        comment_rpid = 0
    platform_accepted = {
        "accepted": True,
        "failed": False,
        "unknown": None,
    }.get(comment_status)
    return {
        "bvid": entry.get("bvid", ""),
        "watch_id": entry.get("watch_id", ""),
        "attempt_id": entry.get("attempt_id", ""),
        "request_id": entry.get("request_id", ""),
        "title": entry.get("title", ""),
        "up_name": entry.get("up_name", ""),
        "score": entry.get("score"),
        "mood": entry.get("mood"),
        "comment": entry.get("comment", ""),
        "review": entry.get("review", ""),
        "score_reason": entry.get("score_reason", ""),
        "actions": entry.get("actions", []),
        "time": entry.get("time", ""),
        "failed": failed,
        "analysis_basis": entry.get("analysis_basis", ""),
        "posted_comment": posted_comment,
        "comment_rpid": comment_rpid,
        "comment_status": comment_status,
        "platform_accepted": platform_accepted,
        "visibility": _visibility_for_rpid(plugin, comment_rpid) if comment_rpid else "",
    }


def _watched_for_request(plugin, request_id: str) -> dict | None:
    """只读本轮 request_id 关联的收据；不看列表长度、不取末行。"""
    rid = str(request_id or "").strip()
    if not rid:
        return None
    try:
        from .watch_log import load_watch_entries

        rows = load_watch_entries(plugin)
    except Exception:
        rows = _watch_entries(plugin)
    matches = [
        row for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and str(row.get("request_id") or "") == rid
        and str(row.get("record_kind") or "") != "preview"
    ]
    if not matches:
        return None
    return _watched_payload(plugin, matches[-1])


def _cooldown_remaining(plugin, now: float | None = None) -> int:
    """距离下次可以真刷还有多少秒。0 表示可以。"""
    state = _state(plugin)
    if state.get("running"):
        return 0
    last = float(state.get("finished_at") or 0) or float(state.get("started_at") or 0)
    if not last:
        return 0
    elapsed = (time.time() if now is None else now) - last
    remaining = LIVE_COOLDOWN_SECONDS - elapsed
    return int(remaining) if remaining > 0 else 0


def start_live(plugin) -> dict:
    """启动一次「真的刷一个」：后台跑一轮，最多 1 个视频。

    走的是主流程 ``_run_proactive``，所以会**真的取视频、分析、评价、按配置互动**，
    也会真的写 ``watch_log``。耗时可能 1~3 分钟，因此这里只负责启动，
    结果通过 ``live_status`` 轮询——不然一个 HTTP 请求要挂几分钟。

    三种情况会被拒：上一轮还在跑、距上次刷完不到冷却期、没有事件循环。
    前两种都带 ``retry_after``，前端可以据此倒计时。
    """
    state = _state(plugin)
    if state.get("running"):
        return {"started": False, "reason": "上一次还没跑完", "retry_after": 0}

    remaining = _cooldown_remaining(plugin)
    if remaining > 0:
        return {
            "started": False,
            "reason": f"冷却中，还要等 {remaining} 秒（两次真刷至少隔 {LIVE_COOLDOWN_SECONDS} 秒）",
            "retry_after": remaining,
        }

    request_id = new_request_id("trial_live")
    state.update(
        {
            "running": True,
            "started_at": time.time(),
            "finished_at": 0.0,
            "watched": None,
            "error": "",
            "request_id": request_id,
        }
    )

    async def runner() -> None:
        try:
            await plugin._run_proactive(max_watch=1, request_id=request_id)
        except Exception as exc:  # _run_proactive 自己会吞，这里是双保险
            state["error"] = str(exc)
        finally:
            state["watched"] = _watched_for_request(plugin, request_id)
            state["running"] = False
            state["finished_at"] = time.time()

    try:
        asyncio.get_running_loop().create_task(runner())
    except RuntimeError as exc:
        state["running"] = False
        state["finished_at"] = time.time()
        return {"started": False, "reason": f"没有事件循环：{exc}", "retry_after": 0}
    return {"started": True, "request_id": request_id}


def live_status(plugin) -> dict:
    """当前真跑状态。running 为假时 elapsed_ms 是本次总耗时。"""
    state = _state(plugin)
    started_at = float(state.get("started_at") or 0)
    finished_at = float(state.get("finished_at") or 0)
    running = bool(state.get("running"))
    end = time.time() if running else finished_at
    elapsed = max(0, int((end - started_at) * 1000)) if started_at else 0
    watched = state.get("watched")
    if running:
        status = "running"
    elif state.get("error"):
        status = "error"
    elif watched and watched.get("failed"):
        status = "evaluation_failed"
    elif watched:
        status = "ok"
    else:
        status = "no_watch"
    return {
        "running": running,
        "elapsed_ms": elapsed,
        "watched": watched,
        "error": state.get("error") or "",
        "status": status,
        "request_id": state.get("request_id") or "",
        "finished_at": finished_at,
        "cooldown_remaining": _cooldown_remaining(plugin),
        "cooldown_total": LIVE_COOLDOWN_SECONDS,
    }


# ---------------------------------------------------------------- 失败重试

_RETRY_ATTR = "_trial_retry_state"
RETRY_MAX_PARALLEL = 3
"""同时最多重试几条。重试是真的重新下载+多模态分析，不能无限并发。"""


def _fold_retry_result(
    plugin, bvid: str, *, watch_id: str = "", patch=None, entry_time=None
) -> bool:
    """把补评结果回写到原观看记录（优先按 watch_id 精确命中）。

    不改原观看时间、不新开一条记录；旧数据没有 watch_id 时回退按 bvid 找最近一条。
    """
    try:
        from .watch_log import update_watch_entry

        if patch is None:
            from .config import VIDEO_MEMORY_FILE

            cache = plugin._load_json(VIDEO_MEMORY_FILE, {}) or {}
            info = cache.get(bvid) or {} if isinstance(cache, dict) else {}
            if not info:
                return False
            patch_data = {
                "evaluation_status": "",
                "score": info.get("score"),
                "score_reason": info.get("score_reason", ""),
                "mood": info.get("mood", ""),
                "review": info.get("review", ""),
                "comment": info.get("comment") or "看过",
                "analysis_basis": info.get("analysis_basis", ""),
                "diagnostic": None,
            }
        else:
            patch_data = dict(patch)
        if watch_id:
            return bool(update_watch_entry(plugin, bvid, patch_data, watch_id=watch_id))
        if entry_time is not None:
            return bool(update_watch_entry(plugin, bvid, patch_data, entry_time=entry_time))
        return bool(update_watch_entry(plugin, bvid, patch_data))
    except Exception as exc:
        logger.warning(f"[BiliBot] 重试结果回写历史失败 {bvid}：{exc}")
        return False


def _all_watch_entries(plugin) -> list:
    """读主文件 + 归档的完整观看记录（补评查找原记录用）。"""
    try:
        from .watch_log import load_watch_entries

        rows = load_watch_entries(plugin)
        if isinstance(rows, list):
            return rows
    except Exception:
        pass
    return _watch_entries(plugin)


def _find_retry_target(plugin, key: str):
    rows = [row for row in _all_watch_entries(plugin) if isinstance(row, dict)]
    if is_watch_id(key):
        for row in reversed(rows):
            if str(row.get("watch_id") or "").strip() == key:
                return row
        return None
    # 旧数据口径：没有 watch_id 时按 bvid 找最近一条评价失败记录。
    candidates = [
        row for row in rows
        if str(row.get("bvid") or "").strip().lower() == key.lower()
    ]
    failed = [
        row for row in candidates
        if str(row.get("evaluation_status") or "") == "failed"
    ]
    pool = failed or candidates
    return pool[-1] if pool else None


async def _reevaluate_watch(plugin, key: str) -> dict:
    """补评：沿用原 watch_id / 原观看时间 / 原依据重新评价；不重下、不追补互动。

    返回 {ok, message, folded, watch_id, attempt_id, score, evaluation_status}。
    """
    target = _find_retry_target(plugin, key)
    if not isinstance(target, dict):
        return {
            "ok": False, "message": "没有找到对应的观看记录，未重新观看",
            "folded": False, "watch_id": "", "attempt_id": "",
        }
    bvid = str(target.get("bvid") or "").strip()
    watch_id = str(target.get("watch_id") or "").strip()
    attempt_id = new_attempt_id(watch_id or bvid or key, "reevaluate")
    from .config import VIDEO_MEMORY_FILE

    cache = plugin._load_json(VIDEO_MEMORY_FILE, {}) if hasattr(plugin, "_load_json") else {}
    cached = cache.get(bvid, {}) if isinstance(cache, dict) else {}
    if not isinstance(cached, dict):
        cached = {}
    # 原观看 entry 自己的依据优先；缓存只在与本次 watch 对应（或旧缓存无 watch_id）时复用。
    basis = str(target.get("analysis_basis") or "").strip().lower()
    cached_matches = bool(
        has_watchable_evidence(cached)
        and (not cached.get("watch_id") or not watch_id or str(cached.get("watch_id")) == watch_id)
    )
    if basis not in {"subtitles", "video_media"}:
        basis = str(cached.get("analysis_basis") or "").strip().lower() if cached_matches else ""
    description = ""
    if cached_matches:
        description = str(cached.get("analysis") or cached.get("summary") or "").strip()
    if not description and has_watchable_evidence(target):
        description = str(target.get("content_summary") or target.get("analysis") or "").strip()
    if basis not in {"subtitles", "video_media"} or not description:
        return {
            "ok": False,
            "message": "原观看没有可复用的字幕/画面内容依据，未重新下载，无法补评",
            "folded": False, "watch_id": watch_id, "attempt_id": attempt_id,
        }
    info = {
        "bvid": bvid,
        "title": target.get("title") or cached.get("title") or "",
        "up_name": target.get("up_name") or cached.get("owner_name") or "",
        "owner_name": target.get("up_name") or cached.get("owner_name") or "",
        "up_mid": str(target.get("up_mid") or cached.get("owner_mid") or ""),
        "owner_mid": str(target.get("up_mid") or cached.get("owner_mid") or ""),
        "tname": target.get("tname") or cached.get("tname") or "",
        "desc": target.get("desc") or cached.get("desc") or "",
        "analysis_basis": basis,
        "watch_id": watch_id,
        "part": target.get("part", 1),
        "account": target.get("account") or watch_account_from_plugin(plugin),
    }
    evaluate = getattr(plugin, "_evaluate_video", None)
    if not callable(evaluate):
        return {
            "ok": False, "message": "当前环境不支持重新评价",
            "folded": False, "watch_id": watch_id, "attempt_id": attempt_id,
        }
    evaluation = await evaluate(info, description)
    if not evaluation:
        return {
            "ok": False, "message": "重新评价仍未成功（未重下、未改动原记录）",
            "folded": False, "watch_id": watch_id, "attempt_id": attempt_id,
            "evaluation_status": "failed",
        }
    try:
        score = round(max(1.0, min(10.0, float(evaluation.get("score", 5)))), 1)
    except (TypeError, ValueError):
        score = 5.0
    now_text = time.strftime("%Y-%m-%d %H:%M")
    patch_data = {
        "evaluation_status": "",
        "score": score,
        "score_reason": str(evaluation.get("score_reason") or ""),
        "mood": evaluation.get("mood", "平静"),
        "review": str(evaluation.get("review") or ""),
        "comment": str(evaluation.get("comment") or target.get("comment") or "看过"),
        "analysis_basis": basis,
        "attempt_id": attempt_id,
        "last_attempt_id": attempt_id,
        "re_evaluated_at": now_text,
        "diagnostic": None,
    }
    folded = _fold_retry_result(
        plugin, bvid, watch_id=watch_id, patch=patch_data,
        entry_time=None if watch_id else target.get("time"),
    )
    # 同步更新视频缓存里的评分（只改评价字段，保留原观看时间与内容依据）。
    if cached_matches and isinstance(cache, dict):
        try:
            updated = dict(cached)
            updated.update({
                "score": score,
                "score_reason": patch_data["score_reason"],
                "mood": patch_data["mood"],
                "review": patch_data["review"],
                "evaluation_status": "ok",
                "last_attempt_id": attempt_id,
            })
            cache[bvid] = updated
            plugin._save_json(VIDEO_MEMORY_FILE, cache)
        except Exception as exc:
            logger.debug(f"[BiliBot] 补评更新视频缓存失败: {exc}")
    return {
        "ok": True,
        "message": "补评完成（沿用原观看记录，无重新下载、无追补互动）",
        "folded": bool(folded),
        "watch_id": watch_id,
        "attempt_id": attempt_id,
        "score": score,
        "evaluation_status": "",
    }


def _retry_state(plugin) -> dict:
    state = getattr(plugin, _RETRY_ATTR, None)
    if not isinstance(state, dict) or "running" not in state:
        state = {"running": {}, "results": {}}
        setattr(plugin, _RETRY_ATTR, state)
    return state


def start_retry(plugin, key: str) -> dict:
    """补评一条评价失败的记录：按 watch_id（或旧口径 bvid）定位那一次观看。

    沿用原 watch_id / 原观看时间 / 原消耗与依据；不重新下载、不追补互动。
    """
    raw = str(key or "").strip()
    if not raw or not (raw.upper().startswith("BV") or is_watch_id(raw)):
        return {"started": False, "reason": "bvid 无效"}

    state = _retry_state(plugin)
    running = state["running"]
    if raw in running:
        logger.info(f"[BiliBot] 🔁 拒绝补评 {raw}：这条正在补评中")
        return {"started": False, "reason": "这条正在重试中", "key": raw}
    if len(running) >= RETRY_MAX_PARALLEL:
        logger.info(f"[BiliBot] 🔁 拒绝补评 {raw}：并发已满 {len(running)}/{RETRY_MAX_PARALLEL}")
        return {
            "started": False,
            "reason": f"同时最多重试 {RETRY_MAX_PARALLEL} 条，先等前面的跑完",
            "key": raw,
        }

    async def runner() -> None:
        started = time.time()
        logger.info(f"[BiliBot] 🔁 开始补评：{raw}")
        try:
            outcome = await _reevaluate_watch(plugin, raw)
            ok = bool(outcome.get("ok"))
            result = {
                "ok": ok,
                "message": str(outcome.get("message", ""))[:200],
                "folded": bool(outcome.get("folded")),
                "watch_id": outcome.get("watch_id", ""),
                "attempt_id": outcome.get("attempt_id", ""),
                "score": outcome.get("score"),
                "elapsed_ms": int((time.time() - started) * 1000),
            }
            state["results"][raw] = result
            if result["watch_id"]:
                state["results"][result["watch_id"]] = result
            logger.info(
                f"[BiliBot] 🔁 补评结束 {raw}：ok={ok} 回写历史={result['folded']} "
                f"耗时 {int(time.time() - started)}s {result['message']}"
            )
        except Exception as exc:
            state["results"][raw] = {
                "ok": False,
                "message": str(exc)[:200],
                "folded": False,
                "elapsed_ms": int((time.time() - started) * 1000),
            }
            logger.warning(f"[BiliBot] 🔁 补评异常 {raw}：{exc}")
        finally:
            running.pop(raw, None)

    running[raw] = time.time()
    try:
        asyncio.get_running_loop().create_task(runner())
    except RuntimeError as exc:
        running.pop(raw, None)
        return {"started": False, "reason": f"没有事件循环：{exc}"}
    return {"started": True, "key": raw}


def retry_status(plugin) -> dict:
    state = _retry_state(plugin)
    return {"running": list(state["running"]), "results": dict(state["results"])}


# ---------------------------------------------------------------- 单独测私信 / @

_TEST_ATTR = "_trial_test_state"
TEST_COOLDOWN_SECONDS = 30
"""两个测试按钮共用的冷却。它们都是真实写操作，连点等于刷屏。"""


def _test_state(plugin) -> dict:
    state = getattr(plugin, _TEST_ATTR, None)
    if not isinstance(state, dict):
        state = {"last_at": 0.0, "last_kind": ""}
        setattr(plugin, _TEST_ATTR, state)
    return state


def test_cooldown_remaining(plugin) -> int:
    last = float(_test_state(plugin).get("last_at") or 0)
    if not last:
        return 0
    remaining = TEST_COOLDOWN_SECONDS - (time.time() - last)
    return int(remaining) if remaining > 0 else 0


def _owner(plugin) -> tuple[str, str]:
    """(昵称, mid)。昵称优先 OWNER_BILI_NAME，回退 OWNER_NAME。"""
    mid = str(plugin.config.get("OWNER_MID", "") or "").strip()
    name = str(plugin.config.get("OWNER_BILI_NAME", "") or "").strip()
    if not name:
        name = str(plugin.config.get("OWNER_NAME", "") or "").strip()
    return name, mid


async def send_test_private(plugin) -> dict:
    """给主人发一条测试私信。**真实写操作**。

    私信没有 @ 的复杂度，能直接验证「Cookie 能用 + 私信接口通」。
    """
    name, mid = _owner(plugin)
    if not mid.isdigit():
        return {"ok": False, "kind": "private", "error": "未配置 OWNER_MID（主人 B站 UID）"}

    # 先把最常见的两个前置条件分辨出来，别让用户对着「发送失败」猜方向
    try:
        cookie_ok, cookie_detail = await plugin.check_cookie()
    except Exception as exc:
        cookie_ok, cookie_detail = False, f"检查异常：{exc}"
    if not cookie_ok:
        return {"ok": False, "kind": "private", "error": f"Cookie 不可用：{cookie_detail}"}
    if not str(plugin.config.get("BILI_JCT", "") or "").strip():
        return {"ok": False, "kind": "private", "error": "未配置 BILI_JCT（CSRF），私信发不出去"}

    text = "（来自自检）私信通道正常，这条是测试消息。"
    try:
        ok = await plugin._send_bili_private_message(int(mid), text)
    except Exception as exc:
        return {"ok": False, "kind": "private", "error": f"发送异常：{exc}"}
    if isinstance(ok, WriteResult) and ok.unknown:
        return {
            "ok": False,
            "kind": "private",
            "state": "unknown",
            "target_mid": mid,
            "target_name": name,
            "text": text,
            "detail": "发送结果未知：请求可能已到达对方，不会自动重试，请先到B站私信核对是否已收到",
        }
    return {
        "ok": is_ok(ok),
        "kind": "private",
        "target_mid": mid,
        "target_name": name,
        "text": text,
        "detail": ""
        if ok
        else "发送失败：若 Cookie 与 CSRF 都正常，检查 DEDE_USER_ID（发送者 UID）是否与主人 UID 相同，或对方关闭了私信",
    }


async def send_test_mention(plugin) -> dict:
    """在最近看过的一个视频下，发一条带**真 @** 的测试评论。**真实写操作**。

    真 @ 依赖 ``at_name_to_mid`` 映射——只往正文里拼 ``@昵称`` 是纯文本，
    B站 不会解析成提及。这里复用 ``core/mention.py`` 的构造逻辑。
    """
    name, mid = _owner(plugin)
    if not name:
        return {
            "ok": False,
            "kind": "mention",
            "error": "未配置主人 B站昵称（OWNER_BILI_NAME / OWNER_NAME）",
        }

    bvid = ""
    for item in reversed(_watch_entries(plugin)):
        if isinstance(item, dict) and item.get("bvid"):
            bvid = str(item["bvid"])
            break
    if not bvid:
        return {"ok": False, "kind": "mention", "error": "还没有看过的视频，先刷一轮再来测"}

    try:
        oid = await plugin._get_video_oid(bvid)
    except Exception as exc:
        return {"ok": False, "kind": "mention", "error": f"取 oid 失败：{exc}"}
    if not oid:
        return {"ok": False, "kind": "mention", "bvid": bvid, "error": f"拿不到 {bvid} 的 oid"}

    from .mention import build_mention_map, compose_comment

    at_map = build_mention_map(name, mid)
    text = compose_comment("（来自自检）在，能看到这条吗？", name)
    try:
        result = await plugin._send_comment(oid, text, at_name_to_mid=at_map)
    except Exception as exc:
        return {"ok": False, "kind": "mention", "error": f"发送异常：{exc}"}
    if isinstance(result, WriteResult) and result.unknown:
        return {
            "ok": False,
            "kind": "mention",
            "state": "unknown",
            "bvid": bvid,
            "oid": oid,
            "text": text,
            "at_map": at_map,
            "rpid": 0,
            "detail": "发送结果未知：请求可能已到达B站，不会自动重试，请先到视频评论区确认是否已发出",
        }
    return {
        "ok": is_ok(result),
        "kind": "mention",
        "bvid": bvid,
        "oid": oid,
        "text": text,
        "at_map": at_map,
        "rpid": receipt_rpid(result),
        "detail": ""
        if is_ok(result)
        else "发送失败：Cookie 失效、评论区关闭、含敏感词，或被风控拦截（未降级重发，避免多一条评论）",
    }


async def run_test_action(plugin, kind: str) -> dict:
    """统一的测试入口：带冷却，跑完记录时间。

    ``kind`` 取 ``private`` 或 ``mention``；其他值原样报错，不猜。
    """
    if kind not in {"private", "mention"}:
        return {"ok": False, "kind": kind, "error": f"未知的测试类型：{kind}"}

    remaining = test_cooldown_remaining(plugin)
    if remaining > 0:
        return {
            "ok": False,
            "kind": kind,
            "error": f"冷却中，还要等 {remaining} 秒（两个测试共用 {TEST_COOLDOWN_SECONDS} 秒冷却）",
            "retry_after": remaining,
        }

    runner = send_test_private if kind == "private" else send_test_mention
    result = await runner(plugin)
    _test_state(plugin)["last_at"] = time.time()
    return result
