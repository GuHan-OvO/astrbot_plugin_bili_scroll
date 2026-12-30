"""候选排序：把「今天这几十个候选先看谁」从随机改成按命中度排。

只用本地的三样数据，不联网、不依赖陪伴插件：

- 口味分区：最近一周平均分够高的分区（``_get_taste_tids``）
- 兴趣画像：画像里「多留意」的题材、「少看或不看」的条目（--只有开关打开才读）
- 负向信号：偏好生命周期里 dislike / fatigue 的具体对象

``fav``（收藏夹投喂池）不参与排序——那是用户主动指定的，顺序就是优先级。

负向信号按类型、对象与时间分别保留，打分时不再从主题名猜类型：

- 手动画像 dislike（``profile_dislikes``）与生命周期信号分开，模型评价写入
  生命周期不会改写画像，手动不喜欢始终按 dislike 扣分；
- 明确 dislike（``dislikes``）扣 ``PENALTY_DISLIKE``；
- 暂时 fatigue（``fatigues`` 带到期时间）未过期才扣 ``PENALTY_FATIGUE``，
  已过期不扣分也不出现在理由里。

多项命中固定按「手动不喜欢 > 明确不喜欢 > 疲劳」只取最高优先级一档、只扣一次；
同档多项命中时理由引用 casefold 字典序最小的对象，不依赖集合迭代顺序。
``negative`` 仅为旧调用方保留，是显式不喜欢的兼容视图，不含疲劳。

设计取向：**只调整顺序，不做过滤**。低分候选仍留在队列里，只是排在后面；
这样即使画像写错，最坏结果也只是这一轮挑得偏，而不是某个题材彻底看不到。
"""

from __future__ import annotations

import hashlib
import math
import time
from typing import Any

# 各项权重。写死在这里而不是做成配置：这些数字决定了排序手感，
# 先跑对照实验定下来再考虑暴露给用户。
WEIGHT_PARTITION = 0.35
"""分区命中「口味分区」。"""

WEIGHT_INTEREST = 0.25
"""标题命中画像里的「多留意」。"""

WEIGHT_UP_LIKE = 0.30
"""UP 主命中偏好的具体对象。"""

PENALTY_DISLIKE = 0.50
"""命中「少看或不看」，以及 dislike 信号。"""

PENALTY_FATIGUE = 0.30
"""命中 fatigue 信号。"""

EXPLORATION_FLOOR = 0.15
"""探索候选的分数下限，避免被负分候选反超。"""

_FATIGUE_FALLBACK_TTL = {
    "candidate": 7 * 86400,
    "recent": 21 * 86400,
    "stable": 90 * 86400,
}
"""缺少 ``expires_at`` 时按阶段回退的疲劳有效期，与 ``PreferenceStore.refresh`` 一致。"""

_DEFAULT_FATIGUE_TTL = _FATIGUE_FALLBACK_TTL["candidate"]


def _exploration_slot(bvid: str, ratio: float) -> bool:
    """与 ``_should_watch_video_before_download`` 里同一套抽签，保证两处判断一致。"""
    slot = int(hashlib.sha256(str(bvid or "").encode()).hexdigest()[:8], 16) / 0x100000000
    return slot < ratio


def _clean_value(value: Any) -> str:
    """把信号对象名规整成去首尾空白的字符串；容器、布尔等坏值一律丢弃。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value).strip()
    return ""


def _finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _fatigue_expires_at(item: dict[str, Any]) -> float | None:
    """疲劳到期时刻：优先 ``expires_at``，其次 ``last_seen`` + 阶段有效期；坏数据返回 None。"""
    expires_at = _finite_number(item.get("expires_at"))
    if expires_at is not None:
        return expires_at
    last_seen = _finite_number(item.get("last_seen"))
    if last_seen is None:
        return None
    stage = str(item.get("stage") or "").strip().lower()
    return last_seen + _FATIGUE_FALLBACK_TTL.get(stage, _DEFAULT_FATIGUE_TTL)


def _preference_value(item: Any) -> str:
    if isinstance(item, dict):
        return _clean_value(item.get("value")) or _clean_value(item.get("topic"))
    return _clean_value(item)


def _matched_values(entries: Any, haystack: str) -> dict[str, str]:
    """返回命中的 ``{casefold 对象名: 展示名}``，同名对象只留字典序最小的展示写法。"""
    matched: dict[str, str] = {}
    if not isinstance(entries, (list, tuple, set, frozenset)):
        return matched
    for entry in entries:
        value = _preference_value(entry)
        if not value:
            continue
        key = value.casefold()
        if key not in haystack:
            continue
        current = matched.get(key)
        if current is None or value < current:
            matched[key] = value
    return matched


def _matched_active_fatigues(entries: Any, haystack: str, now: float) -> dict[str, str]:
    """返回未过期且命中的疲劳对象；``now >= expires_at``（含边界）视为已过期。"""
    matched: dict[str, str] = {}
    if not isinstance(entries, (list, tuple, set, frozenset)):
        return matched
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        value = _clean_value(entry.get("value"))
        if not value:
            continue
        expires_at = _fatigue_expires_at(entry)
        if expires_at is None or now >= expires_at:
            continue
        key = value.casefold()
        if key not in haystack:
            continue
        current = matched.get(key)
        if current is None or value < current:
            matched[key] = value
    return matched


def _first_matched(matched: dict[str, str]) -> str:
    return matched[min(matched)] if matched else ""


def build_index(plugin: Any) -> dict[str, Any]:
    """汇总排序需要的数据；任何一项读失败都退化成空集合，不影响刷视频。"""
    index: dict[str, Any] = {
        "tids": set(),
        "tname_to_tid": {},
        "interests": [],
        "profile_dislikes": [],
        "dislikes": [],
        "fatigues": [],
        # 兼容旧调用方的显式不喜欢视图（小写，不含疲劳）；新代码用上面三个字段。
        "negative": set(),
        "owner_downweights": [],
    }
    try:
        index["tids"] = set(plugin._get_taste_tids() or [])
    except Exception:
        index["tids"] = set()
    try:
        index["tname_to_tid"] = dict(plugin._build_tname_to_tid_map() or {})
    except Exception:
        index["tname_to_tid"] = {}

    # 画像里的正/负向题材，只有开关打开才读——关掉时排序退化成「只看口味分区」。
    try:
        if plugin.config.get("TASTE_PROFILE_ENABLE", False):
            from .taste_profile import load_profile

            profile = load_profile(plugin)
            index["interests"] = [
                str(item.get("topic") or "").strip()
                for item in (profile.get("interests") or [])
                if isinstance(item, dict) and str(item.get("topic") or "").strip()
            ]
            manual: dict[str, str] = {}
            for item in profile.get("dislikes") or []:
                topic = _preference_value(item)
                key = topic.casefold()
                if topic:
                    manual[key] = min(manual[key], topic) if key in manual else topic
            index["profile_dislikes"] = sorted(manual.values(), key=str.casefold)
    except Exception:
        pass

    # 生命周期里的负向偏好按类型分别纳入：dislike 留对象名，fatigue 额外保留到期时间。
    try:
        dislikes: dict[str, str] = {}
        fatigues: dict[str, dict[str, Any]] = {}
        for item in plugin._lifecycle_preference_items() or []:
            if not isinstance(item, dict):
                continue
            polarity = str(item.get("polarity") or "").strip().lower()
            if polarity not in {"dislike", "fatigue"}:
                continue
            value = _clean_value(item.get("value"))
            if not value:
                continue
            key = value.casefold()
            if polarity == "dislike":
                dislikes[key] = min(dislikes[key], value) if key in dislikes else value
                continue
            expires_at = _fatigue_expires_at(item)
            if expires_at is None:
                continue
            record = {
                "value": value,
                "signal_type": str(item.get("signal_type") or "").strip(),
                "stage": str(item.get("stage") or "").strip().lower(),
                "expires_at": expires_at,
                "last_seen": _finite_number(item.get("last_seen")),
            }
            old = fatigues.get(key)
            # 同一对象多条疲劳合并为一条并取最晚到期时间，理由与扣分都不重复。
            if old is None:
                fatigues[key] = record
                continue
            keep_value = min(old["value"], value)
            if expires_at > old["expires_at"]:
                fatigues[key] = record
            fatigues[key]["value"] = keep_value
        index["dislikes"] = sorted(dislikes.values(), key=str.casefold)
        index["fatigues"] = sorted(fatigues.values(), key=lambda record: record["value"].casefold())
    except Exception:
        pass

    # 旧字段只摊平显式不喜欢（手动画像 + 生命周期 dislike），不再混入疲劳。
    index["negative"] = {
        value.casefold() for value in (*index["profile_dislikes"], *index["dislikes"])
    }

    # 主人明确要求“最近少刷点这个”时，只在到期前临时降权（不写入她的口味画像）。
    try:
        from .owner_feedback import owner_rank_downweights

        index["owner_downweights"] = owner_rank_downweights(plugin)
    except Exception:
        index["owner_downweights"] = []
    return index


def score_video(
    video: dict[str, Any],
    index: dict[str, Any],
    now: float | None = None,
) -> tuple[float, str]:
    """给单个候选打分；返回 ``(分数, 一句理由)``，理由只用于日志。

    ``now`` 是判定疲劳是否到期的时刻（epoch 秒），缺省取当前时间；到期边界
    ``now >= expires_at`` 视为已过期。负向信号只取最高优先级一档并只扣一次：
    手动画像不喜欢 > 显式 dislike > 未过期 fatigue。
    """
    score = 0.0
    reasons: list[str] = []

    tname = str(video.get("tname") or "").strip()
    if tname and index.get("tids"):
        tid = index.get("tname_to_tid", {}).get(tname)
        if tid and tid in index["tids"]:
            score += WEIGHT_PARTITION
            reasons.append(f"分区:{tname}")

    title = str(video.get("title") or "")
    up_name = str(video.get("up_name") or "")
    haystack = f"{title} {up_name}".casefold()

    for topic in index.get("interests") or []:
        if topic and str(topic).casefold() in haystack:
            score += WEIGHT_INTEREST
            reasons.append(f"画像:{topic}")
            break

    now_value = time.time() if now is None else float(now)

    manual = _matched_values(index.get("profile_dislikes"), haystack)
    if manual:
        score -= PENALTY_DISLIKE
        reasons.append(f"避开:{_first_matched(manual)}")
    else:
        # 旧索引只给 negative 时按显式不喜欢处理；typed dislike 与旧字段合并去重。
        dislike = _matched_values(index.get("dislikes"), haystack)
        for key, value in _matched_values(index.get("negative"), haystack).items():
            current = dislike.get(key)
            if current is None or value < current:
                dislike[key] = value
        if dislike:
            score -= PENALTY_DISLIKE
            reasons.append(f"避开:{_first_matched(dislike)}")
        else:
            fatigues = _matched_active_fatigues(index.get("fatigues"), haystack, now_value)
            if fatigues:
                score -= PENALTY_FATIGUE
                reasons.append(f"疲劳:{_first_matched(fatigues)}")

    for item in index.get("owner_downweights") or []:
        try:
            from .owner_feedback import owner_downweight_matches

            if owner_downweight_matches(video, item):
                score -= float(item.get("penalty") or 0.40)
                reasons.append(f"少刷:{str(item.get('label') or '').strip()}")
                break
        except Exception:
            continue

    if not reasons:
        return score, ""
    return score, "、".join(reasons)


def rank_candidates(
    candidates: dict[str, list[dict[str, Any]]],
    index: dict[str, Any],
    exploration_ratio: float = 0.3,
    now: float | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """按分数重排各来源的候选；``fav`` 保持原顺序。

    排序是稳定的：分数相同就维持原来的相对顺序，避免每轮结果抖动。
    ``now`` 透传给 ``score_video``，用于同一轮内一致地判定疲劳是否到期。
    """
    ranked: dict[str, list[dict[str, Any]]] = {}
    now_value = time.time() if now is None else float(now)
    for source, items in (candidates or {}).items():
        items = list(items or [])
        if source == "fav" or not items:
            ranked[source] = items
            continue
        decorated = []
        for position, video in enumerate(items):
            score, reason = score_video(video, index, now=now_value)
            if _exploration_slot(str(video.get("bvid") or ""), exploration_ratio):
                video = dict(video)
                video["_exploration"] = True
                score = max(score, EXPLORATION_FLOOR)
                reason = f"{reason}、探索位" if reason else "探索位"
            decorated.append((score, position, video, reason))
        decorated.sort(key=lambda item: (-item[0], item[1]))
        for _score, _position, video, reason in decorated:
            if reason:
                video["_rank_reason"] = reason
        ranked[source] = [item[2] for item in decorated]
    return ranked
