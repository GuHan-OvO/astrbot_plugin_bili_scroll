"""统一动作门槛纯规则（A7）与公开写额度判断（A8）。

普通主动、特别关注、番剧、预演都调用这里，输入是评分、意愿信号（want_follow /
番剧的 want_continue）、各总开关/分项开关、每日/专项额度、目标限制与动作类型；
本模块不读写文件、不调用运行时、不产生任何副作用。

零语义分开：
- ``PROACTIVE_COMMENT_DAILY_LIMIT == 0`` 表示**禁止**公开评论（公开写额度为 0）；
- ``RECOMMEND_OWNER_DAILY_LIMIT == 0`` 表示**不限**给主人推荐（不设推荐额度桶）。
两者不共用同一个「0 即不限制」的判断。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

ACTION_LABELS = {
    "like": "点赞",
    "coin": "投币",
    "favorite": "收藏",
    "comment": "评论",
    "follow": "关注",
}

# 与 _conf_schema.json 的默认值保持一致；配置缺失或非法时回退到这里。
THRESHOLD_DEFAULTS = {
    "like": ("PROACTIVE_LIKE_MIN_SCORE", 6),
    "coin": ("PROACTIVE_COIN_MIN_SCORE", 8),
    "favorite": ("PROACTIVE_FAV_MIN_SCORE", 8),
    "comment": ("PROACTIVE_COMMENT_MIN_SCORE", 7),
    "follow": ("PROACTIVE_FOLLOW_MIN_SCORE", 9),
}

SWITCH_DEFAULTS = {
    "like": ("PROACTIVE_LIKE", True),
    "coin": ("PROACTIVE_COIN", False),
    "favorite": ("PROACTIVE_FAV", True),
    "comment": ("PROACTIVE_COMMENT", True),
    "follow": ("PROACTIVE_FOLLOW", True),
}

# 番剧额外保留自己的分项开关；启用时仍要同时满足统一门槛与对应的 PROACTIVE_* 开关。
BANGUMI_SWITCH_DEFAULTS = {
    "comment": ("BANGUMI_COMMENT", True),
    "follow": ("BANGUMI_AUTO_FOLLOW", True),
}

_ALIASES = {
    "fav": "favorite",
    "favourite": "favorite",
    "favorite": "favorite",
    "follow_bangumi": "follow",
    "bangumi_follow": "follow",
}


def _config_get(config, key, default):
    if config is None:
        return default
    getter = getattr(config, "get", None)
    if not callable(getter):
        return default
    try:
        value = getter(key, default)
    except Exception:
        return default
    return default if value is None else value


def _to_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def normalize_action(action) -> str:
    raw = str(action or "").strip().lower()
    raw = _ALIASES.get(raw, raw)
    return raw if raw in THRESHOLD_DEFAULTS else ""


def _score_value(score):
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return None
    value = float(score)
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def action_threshold(action, config=None) -> int:
    """返回该动作当前生效的评分门槛（0-10 的整数）。"""
    key = normalize_action(action)
    if not key:
        return 10
    config_key, default = THRESHOLD_DEFAULTS[key]
    raw = _to_int(_config_get(config, config_key, default), default)
    return max(0, min(10, raw))


def action_enabled(action, config=None, *, scope="proactive") -> bool:
    """该动作的开关是否打开；scope="bangumi" 时还要求番剧分项开关打开。"""
    key = normalize_action(action)
    if not key:
        return False
    config_key, default = SWITCH_DEFAULTS[key]
    enabled = bool(_config_get(config, config_key, default))
    if scope == "bangumi" and key in BANGUMI_SWITCH_DEFAULTS:
        bkey, bdefault = BANGUMI_SWITCH_DEFAULTS[key]
        enabled = enabled and bool(_config_get(config, bkey, bdefault))
    return enabled


def public_comment_limit(config=None, override=None) -> int:
    """公开写（主动评论 / 评论区公开 @）的每日上限；0 表示禁止。"""
    if override is not None:
        return max(0, _to_int(override, 0))
    return max(0, _to_int(_config_get(config, "PROACTIVE_COMMENT_DAILY_LIMIT", 2), 2))


def public_write_allowed(config=None, daily_used=0, *, daily_limit=None) -> bool:
    """公开写额度是否还有余量。上限 0 = 禁止（与推荐日限 0 = 不限不同）。"""
    limit = public_comment_limit(config, daily_limit)
    if limit <= 0:
        return False
    try:
        used = max(0, int(daily_used or 0))
    except (TypeError, ValueError):
        used = 0
    return used < limit


def per_video_comment_limit(config=None, override=None) -> int:
    """单次观看最多公开评论条数：只有 0 或 1 两档，0 表示不评论。"""
    if override is not None:
        value = _to_int(override, 0)
    else:
        value = _to_int(_config_get(config, "PROACTIVE_COMMENT_COUNT", 1), 1)
    return 1 if value > 0 else 0


@dataclass(frozen=True)
class ActionDecision:
    """一次动作门槛判定的结果（纯数据）。"""

    action: str
    allowed: bool
    reason: str
    threshold: int | None = None
    score: float | None = None
    dry_run: bool = False
    scope: str = "proactive"

    def __bool__(self) -> bool:
        return self.allowed

    @property
    def execute(self) -> bool:
        """真正可以提交动作：预演（dry_run）只算不执行。"""
        return bool(self.allowed and not self.dry_run)


def decide_action(
    action,
    *,
    score,
    config=None,
    want_follow=None,
    daily_used: int = 0,
    per_video_used: int = 0,
    daily_limit=None,
    per_video_limit=None,
    target_id="",
    owner_mid="",
    scope="proactive",
    dry_run=False,
) -> ActionDecision:
    """统一的动作门槛判定（普通 / 特关 / 番剧 / 预演共用）。

    - 开关关闭、评分缺失/非法/低于门槛 → 不允许；
    - 关注还要求意愿信号为真（``want_follow`` 为假或缺失不关注）且目标不是主人自己；
    - 评论要求单次观看条数未超、公开写日额度未满（``daily_limit=0`` 禁止）；
    - ``dry_run=True`` 只标记预演：``allowed`` 反映「若执行会不会做」，但
      ``execute`` 恒为 False，调用方不得执行、不得扣额或写成功计数。
    """
    key = normalize_action(action)
    if not key:
        return ActionDecision(str(action or ""), False, "unknown_action", dry_run=dry_run, scope=scope)
    threshold = action_threshold(key, config)
    value = _score_value(score)

    def deny(reason):
        return ActionDecision(key, False, reason, threshold=threshold, score=value, dry_run=dry_run, scope=scope)

    def allow():
        return ActionDecision(key, True, "ok", threshold=threshold, score=value, dry_run=dry_run, scope=scope)

    if not action_enabled(key, config, scope=scope):
        return deny("switch_off")
    if value is None:
        return deny("invalid_score")
    if value < threshold:
        return deny("below_threshold")
    if key == "follow":
        if owner_mid and str(target_id or "").strip() == str(owner_mid).strip():
            return deny("target_is_owner")
        if want_follow is not True:
            return deny("no_follow_intent")
    if key == "comment":
        if per_video_comment_limit(config, per_video_limit) <= 0 or int(per_video_used or 0) >= per_video_comment_limit(config, per_video_limit):
            return deny("per_video_comment_limit")
        limit = public_comment_limit(config, daily_limit)
        if limit <= 0:
            return deny("public_comment_disabled")
        if int(daily_used or 0) >= limit:
            return deny("daily_comment_limit")
    if dry_run:
        return ActionDecision(key, True, "dry_run_would_execute", threshold=threshold, score=value, dry_run=True, scope=scope)
    return allow()


def action_plan(config=None, *, scope="proactive") -> list[dict[str, Any]]:
    """预演/自检用：列出各动作的开关与门槛（纯读，不执行、不扣额）。"""
    items = []
    for key in ("like", "coin", "favorite", "comment", "follow"):
        config_key, default = THRESHOLD_DEFAULTS[key]
        items.append(
            {
                "action": ACTION_LABELS[key],
                "key": key,
                "enabled": action_enabled(key, config, scope=scope),
                "threshold": action_threshold(key, config),
                "config_key": config_key,
                "default_threshold": default,
            }
        )
    return items
