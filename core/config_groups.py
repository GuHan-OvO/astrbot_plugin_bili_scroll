"""配置分组真源。

分组只在这里定义一次，由 ``GET config/groups`` 下发给前端；``pages/bilibot`` 只按
``of_key`` 渲染。此前同一份 schema 被三套口径解释（独立配置页按前缀分 50 组、
``ALL_CONFIG_GROUPS`` 20 组、``BASIC_GROUP_ORDER`` 13 组），三处漂移已收敛：
独立配置页已删除，前端两张手写表也已移除。

分组规则：取 ``description`` 的 ``【…】`` 前缀，在 ``GROUP_DEFINITIONS`` 的
``prefixes`` 中做**最长前缀匹配**（例如 ``主动看视频·来源`` 命中 ``主动看视频``）；
未命中任何前缀的配置项归入 ``other``，无前缀者亦归入 ``other``。
"""
from __future__ import annotations

import re
from typing import Any

from .model_options import MODEL_CONFIG_KEYS

_GROUP_RE = re.compile(r"^【([^】]+)】")

# 模型选择项在 schema 中的前缀并不统一（LLM_PROVIDER_ID 位于【人设】、
# SCHEDULE_PLAN_PROVIDER_ID 位于【自主安排】、其余分散于【高级·视觉】【联网搜索】），
# 仅按前缀分组会让模型分组缺项。故这些键显式归入「人设与模型」，优先级高于前缀。
# 必须靠键名分辨的还有两类：
#   * 【高级·视觉】同一前缀下既有视频直读（VIDEO_VISION_*）、又有评论图片识别（IMAGE_VISION_*）；
#   * 【高级·向量】要跟模型配置放一起，而不是落进「高级能力」。
KEY_OVERRIDES: dict[str, str] = {
    **{key: "persona" for key in MODEL_CONFIG_KEYS},
    **{key: "video" for key in ("VIDEO_VISION_PROVIDER_ID", "VIDEO_VISION_API_KEY", "VIDEO_VISION_API_BASE",
                                "VIDEO_VISION_MODEL", "VIDEO_VISION_FORMAT", "VIDEO_VISION_FPS")},
    **{key: "vision" for key in ("IMAGE_VISION_PROVIDER_ID", "IMAGE_VISION_API_KEY", "IMAGE_VISION_API_BASE",
                                 "IMAGE_VISION_MODEL")},
    **{key: "persona" for key in ("EMBED_PROVIDER_ID", "EMBED_API_KEY", "EMBED_API_BASE",
                                  "EMBED_MODEL", "EMBED_TIMEOUT_SECONDS")},
}

# 分组顺序即前端建议的展示顺序；组名与 pages/bilibot 的既有分组一致，
# 这样前端不必再维护组名清单。
GROUP_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {"id": "bridge", "label": "联动插件配置", "hint": "与陪伴插件、PC 端的联动开关。", "prefixes": ("联动",)},
    {"id": "account", "label": "账号与连接", "hint": "B站 登录态、主人身份、网络代理与写入限额。", "prefixes": ("账号", "网络代理")},
    {"id": "persona", "label": "人设与模型", "hint": "人设来源、各功能所用模型，以及 Embedding 接口。", "prefixes": ("人设", "模型可靠性", "总结模型", "生成模型", "高级·记忆")},
    {"id": "reply", "label": "回复与互动", "hint": "评论区回复、筛选口径、评论复核与自主查询。", "prefixes": ("回复", "回复筛选", "自主查询", "评论复核")},
    {"id": "dm", "label": "私信", "hint": "B站私信的监听、自动回复与安全边界。", "prefixes": ("私信",)},
    {"id": "live", "label": "直播", "hint": "直播间弹幕互动。", "prefixes": ("直播",)},
    {"id": "share", "label": "分享解析", "hint": "分享链接的解析模式、触发方式与解析门禁。", "prefixes": ("分享解析", "解析", "门禁")},
    {"id": "relation", "label": "好感度与心情", "hint": "好感度分档提示词与心情开关。", "prefixes": ("好感度", "心情")},
    {"id": "bangumi", "label": "番剧与动态", "hint": "追番、动态发布与关注动态巡视。", "prefixes": ("番剧", "动态", "动态发布", "关注动态巡视", "动态巡视")},
    {"id": "video", "label": "视频观看", "hint": "看视频的详细程度、分段与帧预算、本地视频、评分标准与观影日志。", "prefixes": ("视频", "看视频详细程度", "本地视频", "视频分析", "观影日志")},
    {"id": "proactive", "label": "推荐与主动行为", "hint": "主动刷视频的来源与数量、点赞投币等行为、给主人推荐、特别关注。", "prefixes": ("主动看视频", "主动行为", "给主人推荐", "跨端活动与分享", "特别关注")},
    {"id": "summary", "label": "总结", "hint": "日总结、周总结的投递方式与提示词。", "prefixes": ("总结", "日总结", "周总结")},
    {"id": "autonomy", "label": "自主安排与作息", "hint": "每日计划的生成时机、额度上下限、作息与固定时间点。", "prefixes": ("自主安排", "作息", "固定计划")},
    {"id": "behavior", "label": "行为调度", "hint": "全局行为预算与单次动作超时。", "prefixes": ("行为调度",)},
    {"id": "evolution", "label": "性格演化", "hint": "性格与梗的自动演化。", "prefixes": ("演化", "性格演化")},
    {"id": "security", "label": "安全与记忆隔离", "hint": "工具白名单、跨平台记忆边界、恶意告警与自动拉黑。", "prefixes": ("安全与工具", "记忆隔离", "恶意告警", "拉黑")},
    {"id": "websearch", "label": "联网搜索", "hint": "联网搜索后端与额度。", "prefixes": ("联网搜索",)},
    {"id": "imggen", "label": "图片生成", "hint": "动态配图的生成后端与参数。", "prefixes": ("高级·图片生成",)},
    {"id": "vision", "label": "图片识别", "hint": "评论图片的多模态识别接口。", "prefixes": ("图片识别",)},
    {"id": "advanced", "label": "高级能力", "hint": "LivingMemory、动态工具、写操作权限等高级开关。", "prefixes": ("高级",)},
    {"id": "legacy", "label": "兼容与系统", "hint": "旧版兼容字段（多数已隐藏，仅供回读）。", "prefixes": ("兼容",)},
)

OTHER_GROUP = {
    "id": "other",
    "label": "其它",
    "hint": "没能归入上面任何一组的配置项（正常情况下应为空）。",
}


def group_prefix(field: dict) -> str:
    """取一条配置项 ``description`` 里的分组前缀，没有则返回空串。"""
    match = _GROUP_RE.match(str(field.get("description") or "").strip())
    return match.group(1).strip() if match else ""


def group_id_for(field: dict, key: str | None = None) -> str:
    """把一条配置项映射到分组 id。

    先看 ``KEY_OVERRIDES``（显式键归属），再按 ``【…】`` 前缀做最长匹配。
    """
    if key and key in KEY_OVERRIDES:
        return KEY_OVERRIDES[key]
    prefix = group_prefix(field)
    if not prefix:
        return OTHER_GROUP["id"]
    best_id = OTHER_GROUP["id"]
    best_length = 0
    for definition in GROUP_DEFINITIONS:
        for candidate in definition["prefixes"]:
            if prefix.startswith(candidate) and len(candidate) > best_length:
                best_id = definition["id"]
                best_length = len(candidate)
    return best_id


def build_groups(schema: dict[str, dict]) -> dict:
    """按分组真源给 schema 分桶。

    返回（前端契约，改动需同步 ``docs/frontend-spec-model-config.md``）::

        {
          "groups": [
            {"id": "base", "label": "基础与账号", "hint": "...",
             "keys": ["SESSDATA", ...], "prefixes": [...]}
          ],
          "of_key": {"SESSDATA": "base", ...}
        }

    ``of_key`` 让前端不必再自己解析 ``【…】`` 前缀；``groups`` 的顺序即
    建议的 tab 顺序。空分组不会出现在 ``groups`` 里。
    """
    buckets: dict[str, list[str]] = {definition["id"]: [] for definition in GROUP_DEFINITIONS}
    buckets[OTHER_GROUP["id"]] = []
    of_key: dict[str, str] = {}

    for key, field in schema.items():
        if not isinstance(field, dict):
            continue
        gid = group_id_for(field, key)
        of_key[key] = gid
        buckets.setdefault(gid, []).append(key)

    groups: list[dict] = []
    for definition in (*GROUP_DEFINITIONS, OTHER_GROUP):
        keys = buckets.get(definition["id"]) or []
        if not keys:
            continue
        groups.append(
            {
                "id": definition["id"],
                "label": definition["label"],
                "hint": definition["hint"],
                "keys": keys,
                "prefixes": list(definition.get("prefixes") or ()),
            }
        )
    return {"groups": groups, "of_key": of_key}
