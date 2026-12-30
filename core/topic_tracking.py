"""话题追踪与续集提案（C1 行为与体验 08）。

看完一个有强系列线索的视频后，记下「原视频 / 同一 UP / 尚未看完的话题」；
后续在现有候选池（关注动态、关注更新、搜索、视频池、收藏夹）里发现同一 UP
的下一集时，只给候选附加内部标注，让正常选片流程照常决定要不要看：

- ``_sequel_of``：原视频 BV；
- ``_sequel_track_id``：追踪条目 id；
- ``_sequel_hook``：只在有历史依据时生成的联系句/要点，内容只复述追踪条目里
  真实记录过的标题、系列线索和候选标题，不声称候选视频里发生了未验证的事。

本模块只做确定性规则，不调用模型。它不写 ``seen_videos``、不占观看额度、
不绕过任何过滤/作息/额度/分享偏好门；候选最终是否观看仍由原有选片流程决定。
所有对外分享仍走原有 ``_can_recommend_owner`` / owner 偏好门，本模块不会修改
评价结果里的 ``recommend_owner``。

持久化：``<DATA_DIR>/topic_tracking.json``（见 ``config.TOPIC_TRACKING_FILE``），
读写走插件的 ``_load_json/_save_json``（原子写；坏 JSON 由插件层留档并回退默认值）。
文件结构 ``{"version": 1, "tracks": [...]}``，读取时也兼容裸列表。

生命周期规则（明确约定）：
- 状态：``active``（主动追踪）/ ``paused``（用户暂停，不返回关联、不主动追踪）/
  ``ended``（目标达成、过期或用户结束）/ ``archived``（长期无更新自动归档或用户归档）。
- 结束条件 ``end_condition``：默认 ``{"mode": "finale"}``。看完新续集时，若该集带
  「下集/下篇/后篇/大结局/最终回/完结篇/终章…」等收尾线索则自动结束；若原视频是
  「预告/先导」则看到正片/下一集时自动结束。带期数/集数的连续系列看完一集默认
  保留，继续等下集。调用方显式传入 ``end_after=N`` 时为
  ``{"mode": "count", "remaining": N}``，记录 N 个新续集后自动结束。
- 过期：``expires_at`` 不晚于当前时间即自动 ``ended``（``end_reason="expired"``）。
- 长期无更新：``active`` 条目距上次进展（创建、暂停后恢复、或看完新续集）达到
  ``TOPIC_TRACKING_STALE_DAYS``（常量默认 30，可用插件配置覆盖；<=0 关闭）即自动
  ``archived``（``archive_reason="stale"``）。仅更新 ``last_checked_at`` 不续命。
- 暂停后恢复会重置长期无更新计时；已结束/已归档的条目不能被恢复。
- 同一原视频 BV、或同一 UP + 同一系列主题不重复建档；已结束/归档的同主题也不重建。

与主人反馈的边界：
- 候选自带 ``_owner_rejected`` / ``owner_rejected``（或评价带同名字段）时，视为
  主人拒收：``match_sequel`` 不返回关联，也不生成内部联系句。
- 预留插件钩子：``plugin.is_owner_rejected(candidate)``（也接受
  ``_is_owner_rejected`` / ``_is_topic_owner_rejected`` / ``is_topic_owner_rejected``
  / ``_is_topic_owner_rejected_candidate``，均传候选一个参数），返回真值表示主人
  拒收该题材/UP。若后续合入 owner_feedback 分支，在钩子里接入即可；
  主动流程的对外推荐门同样会调用它，且失败时对外推荐按「拒收」保守处理。
"""

from __future__ import annotations

import copy
import json
import os
import re
import unicodedata
import uuid
from datetime import datetime, timedelta

from .config import TOPIC_TRACKING_FILE
from .identity import normalize_bvid
from .safe_logger import logger

SCHEMA_VERSION = 1
STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_ENDED = "ended"
STATUS_ARCHIVED = "archived"
VALID_STATUSES = (STATUS_ACTIVE, STATUS_PAUSED, STATUS_ENDED, STATUS_ARCHIVED)

STALE_ARCHIVE_DAYS = 30
"""长期无新进展自动归档的天数默认值；插件配置 TOPIC_TRACKING_STALE_DAYS 可覆盖。"""
MAX_TRACKS = 200
"""最多保留的追踪条目数；超出时先淘汰已归档/已结束的最旧条目。"""
TOPIC_TRACKING_STALE_CONFIG_KEY = "TOPIC_TRACKING_STALE_DAYS"

OWNER_REJECTED_HOOK_NAMES = (
    "_is_topic_owner_rejected",
    "is_topic_owner_rejected",
    "_is_topic_owner_rejected_candidate",
    "is_owner_rejected",
    "_is_owner_rejected",
)

# ── 标题线索 ────────────────────────────────────────────────────────────
# 阶段秩：上=1、中=2、下=3、结局=4、续作=5。数值越大越靠后。
STAGE_UPPER = 1
STAGE_MIDDLE = 2
STAGE_LOWER = 3
STAGE_FINALE = 4
STAGE_CONTINUATION = 5

_NUM = r"(?:\d{1,4}|[零〇一二两三四五六七八九十百]{1,4})"
_RE_NUMBER_CN = re.compile(rf"第\s*({_NUM})\s*(?:集|期|话|回|课|讲|弹|节|部|篇|季|章)")
_RE_NUMBER_LATIN = re.compile(
    r"(?<![a-z0-9])(?:episode|part|lesson|vol|ep|p|e)\s*[.\-_]?\s*(\d{1,4})(?![0-9])"
)
_RE_NUMBER_PAREN = re.compile(rf"[\(\[【]\s*({_NUM})\s*[\)\]】]")

_RE_TEASER = re.compile(r"预告片|预告|先导片|先导|抢先看|预热|前瞻")
_RE_TEASER_REVIEW = re.compile(r"解析|解说|吐槽|复盘|盘点|评价|锐评|观后感|影评")

_STAGE_PATTERNS = (
    (
        STAGE_FINALE,
        "finale",
        True,
        re.compile(
            r"大结局|最终话|最终回|最终集|最终章|最终篇|终章|完结篇|(?<!未)完结|全剧终|尾声|终局|finale|the\s+end|\bfinal\b"
        ),
    ),
    (
        STAGE_CONTINUATION,
        "continuation",
        False,
        re.compile(r"续集|续篇|续作|后续|下一集|下一期|下一话|下一回|新篇章|新篇"),
    ),
    (
        STAGE_LOWER,
        "lower",
        True,
        re.compile(r"下集|下篇|下期|下回|下卷|下辑|后篇|后编"),
    ),
    (STAGE_MIDDLE, "middle", False, re.compile(r"中集|中篇|中卷|中辑")),
    (STAGE_UPPER, "upper", False, re.compile(r"上集|上篇|上期|上回|上卷|上辑|前篇|前编")),
)
_RE_BRACKET_STAGE = re.compile(r"[\(\[【]\s*([上中下])\s*[\)\]】]")
_RE_STANDALONE_STAGE = re.compile(r"(?:^|[\s:\-—–_|｜·/、,，])([上中下])(?=$|[\s:\-—–_|｜·/、,，])")
_RE_SERIES_WORD = re.compile(r"系列|合集|专辑|专题|连载")

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

# 泛词：只靠这些词重合不算同主题。按长度降序替换，避免短词先拆坏长词。
_GENERIC_WORDS = tuple(sorted({
    "保姆级", "零基础", "从零开始", "完整版", "大结局", "最终话", "最终回",
    "最终集", "最终章", "最终篇", "完结篇", "全剧终", "下一集", "下一期",
    "下一话", "下一回", "新篇章", "先导片", "抢先看", "观后感", "从零",
    "新手向", "新手", "入门", "进阶", "教学", "教程", "测评", "评测",
    "开箱", "实测", "体验", "分享", "记录", "日常", "vlog", "挑战",
    "推荐", "盘点", "合集", "系列", "专题", "专辑", "连载", "高清",
    "超清", "全集", "更新", "番外", "花絮", "幕后", "彩蛋", "预告片",
    "预告", "先导", "预热", "前瞻", "上集", "下集", "中集", "上篇",
    "下篇", "中篇", "上期", "下期", "上回", "下回", "续集", "续篇",
    "续作", "后续", "终章", "完结", "尾声", "终局", "制作", "手工",
    "自制", "打造", "安装", "使用", "指南", "攻略", "方法", "技巧",
    "怎么", "如何", "为什么", "什么", "一个", "这个", "那个", "我的",
    "我们", "今天", "这次", "这回", "终于", "竟然", "居然", "真的",
    "非常", "超级", "到底", "来了", "来看", "看看", "视频", "的",
}, key=len, reverse=True))

_CJK_ALNUM = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_FOLD = lambda value: unicodedata.normalize("NFKC", str(value or "")).lower()  # noqa: E731

_TIDY_CHARS = " \t\r\n-—–_|｜·/、,，:：;；.!?~～()（）[]【】《》<>「」『』\"'“”‘’"
_KEYWORD_SEP = "\x1f"


def _clean_spaces(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _compact(text):
    """只保留中文/字母/数字并小写：用于系列名与关键词的全等比较。"""
    return _CJK_ALNUM.sub("", _FOLD(text))


def _tidy(text):
    return str(text or "").strip(_TIDY_CHARS).strip()


def _meaningful(text):
    return len(_compact(text)) >= 2


def _cn_to_int(text):
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    total = 0
    current = 0
    for ch in raw:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch == "十":
            if current == 0:
                current = 1
            total += current * 10
            current = 0
        elif ch == "百":
            if current == 0:
                current = 1
            total += current * 100
            current = 0
        else:
            return None
    return total + current


def _paren_number_ok(value):
    if value is None:
        return False
    # 括号里的年份/高清规格不是集数。
    if value > 300 or 1900 <= value <= 2100:
        return False
    return value >= 1


def _split_top_level_colon(text):
    """按第一个不在括号里的冒号拆成「系列/标题头」和「副标题」。"""
    depth = 0
    pairs = {"(": ")", "[": "]", "【": "】"}
    for index, ch in enumerate(text):
        if ch in pairs:
            depth += 1
        elif ch in (")", "]", "】"):
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0:
            return text[:index], text[index + 1:]
    return text, ""


def _merge_spans(spans):
    ordered = sorted((int(a), int(b)) for a, b in spans if b > a)
    merged = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _remove_spans(text, spans):
    result = text
    for start, end in sorted(spans, reverse=True):
        result = result[:start] + " " + result[end:]
    return result


def _find_markers(segment):
    """在一个片段中找期数/阶段记号，返回数字、阶段秩与匹配位置。"""
    text = str(segment or "")
    result = {
        "number": None,
        "number_label": "",
        "number_span": None,
        "stage_rank": None,
        "stage_kind": None,
        "stage_label": "",
        "stage_closing": False,
        "spans": [],
    }
    if not text:
        return result
    spans = []
    # 期数：第N期/集… 优先，其次 EP/P/Part N，最后括号数字。
    matched = None
    for regex in (_RE_NUMBER_CN, _RE_NUMBER_LATIN):
        found = regex.search(text)
        if found:
            value = _cn_to_int(found.group(1))
            if value is not None and value >= 1:
                matched = (found, value)
                break
    if matched is None:
        for found in _RE_NUMBER_PAREN.finditer(text):
            value = _cn_to_int(found.group(1))
            if _paren_number_ok(value):
                matched = (found, value)
                break
    if matched is not None:
        found, value = matched
        result["number"] = value
        result["number_label"] = found.group(0).strip()
        result["number_span"] = found.span()
        spans.append(found.span())

    stages = {}
    for rank, kind, closing, regex in _STAGE_PATTERNS:
        for found in regex.finditer(text):
            label = found.group(0).strip()
            if not label:
                continue
            spans.append(found.span())
            current = stages.get(rank)
            if current is None:
                stages[rank] = {"rank": rank, "kind": kind, "closing": closing, "label": label}
            else:
                current["closing"] = current["closing"] or closing
    for found in _RE_BRACKET_STAGE.finditer(text):
        char = found.group(1)
        rank, kind, closing = {
            "上": (STAGE_UPPER, "upper", False),
            "中": (STAGE_MIDDLE, "middle", False),
            "下": (STAGE_LOWER, "lower", True),
        }[char]
        spans.append(found.span())
        stages.setdefault(rank, {"rank": rank, "kind": kind, "closing": closing, "label": found.group(0).strip()})
    for found in _RE_STANDALONE_STAGE.finditer(text):
        char = found.group(1)
        rank, kind, closing = {
            "上": (STAGE_UPPER, "upper", False),
            "中": (STAGE_MIDDLE, "middle", False),
            "下": (STAGE_LOWER, "lower", True),
        }[char]
        spans.append(found.span())
        stages.setdefault(rank, {"rank": rank, "kind": kind, "closing": closing, "label": char})
    if stages:
        closing = any(item["closing"] for item in stages.values())
        top_rank = max(stages)
        top = stages[top_rank]
        result["stage_rank"] = top_rank
        result["stage_kind"] = top["kind"]
        result["stage_label"] = top["label"]
        result["stage_closing"] = closing
    result["spans"] = _merge_spans(spans)
    return result


def _all_marker_spans(segment):
    spans = [found.span() for found in _RE_TEASER.finditer(segment)]
    spans.extend(_find_markers(segment)["spans"])
    return _merge_spans(spans)


def _strip_all_markers(segment):
    return _tidy(_remove_spans(str(segment or ""), _all_marker_spans(str(segment or ""))))


def _keywords_from_text(text):
    compact = _compact(text)
    if not compact:
        return set()
    for word in _GENERIC_WORDS:
        compact = compact.replace(word, _KEYWORD_SEP)
    tokens = set()
    for chunk in compact.split(_KEYWORD_SEP):
        if not chunk:
            continue
        if len(chunk) == 1:
            tokens.add(chunk)
            continue
        for index in range(len(chunk) - 1):
            tokens.add(chunk[index:index + 2])
    return tokens


def parse_title_clues(raw_title):
    """确定性解析标题里的系列线索（纯函数，不读盘、不调用模型）。"""
    raw = _clean_spaces(str(raw_title or ""))
    text = _FOLD(raw)
    empty = {
        "title": raw,
        "marker_kind": "none",
        "marker_label": "",
        "number": None,
        "stage_rank": None,
        "stage_kind": None,
        "stage_closing": False,
        "series_key": "",
        "series_display": "",
        "keywords": set(),
        "detail": "",
        "has_series_word": False,
        "has_teaser": False,
    }
    if not text:
        return empty
    head, detail = _split_top_level_colon(text)
    has_series_word = bool(_RE_SERIES_WORD.search(text))
    teaser_match = _RE_TEASER.search(text)
    teaser = bool(teaser_match and not _RE_TEASER_REVIEW.search(text))

    if teaser:
        clean_head = _strip_all_markers(head)
        clean_detail = _strip_all_markers(detail)
        series_raw = clean_head if _meaningful(clean_head) else (clean_detail if _meaningful(clean_detail) else "")
        detail_hint = clean_detail
        if series_raw == clean_detail and clean_head and not _meaningful(clean_head):
            detail_hint = ""
        marker_kind = "teaser"
        marker_label = teaser_match.group(0).strip()
        number = None
        stage_rank = None
        stage_kind = None
        stage_closing = False
    else:
        head_markers = _find_markers(head)
        detail_markers = _find_markers(detail)
        spans = head_markers["spans"]
        if spans:
            first_start = spans[0][0]
            prefix = _tidy(head[:first_start])
            rest = _tidy(_remove_spans(head, spans))
            if _meaningful(prefix):
                series_raw = prefix
            elif _meaningful(rest):
                series_raw = rest
            elif _meaningful(_strip_all_markers(detail)):
                series_raw = _strip_all_markers(detail)
            else:
                series_raw = ""
            detail_hint = _strip_all_markers(detail)
            number = head_markers["number"]
            marker_label = head_markers["number_label"]
            stage_rank = head_markers["stage_rank"]
            stage_kind = head_markers["stage_kind"]
            stage_closing = head_markers["stage_closing"]
            if stage_rank is not None:
                marker_label = head_markers["stage_label"]
        elif detail_markers["spans"]:
            series_raw = _tidy(head) if _meaningful(head) else _strip_all_markers(detail)
            detail_hint = _strip_all_markers(detail)
            number = detail_markers["number"]
            marker_label = detail_markers["number_label"]
            stage_rank = detail_markers["stage_rank"]
            stage_kind = detail_markers["stage_kind"]
            stage_closing = detail_markers["stage_closing"]
            if stage_rank is not None:
                marker_label = detail_markers["stage_label"]
        else:
            series_raw = _tidy(head) if _meaningful(head) else _tidy(detail)
            detail_hint = _tidy(detail)
            number = None
            marker_label = ""
            stage_rank = None
            stage_kind = None
            stage_closing = False
        if number is not None and stage_rank is not None:
            marker_kind = "number+stage"
        elif number is not None:
            marker_kind = "number"
        elif stage_rank is not None:
            marker_kind = "stage"
        else:
            marker_kind = "none"

    series_display = _clean_spaces(re.sub(r"[\(\)\[\]【】《》<>「」『』]", "", series_raw))
    series_display = _tidy(series_display)
    series_key = _compact(series_raw)
    keywords = _keywords_from_text(series_raw)
    return {
        "title": raw,
        "marker_kind": marker_kind,
        "marker_label": marker_label,
        "number": number,
        "stage_rank": stage_rank,
        "stage_kind": stage_kind,
        "stage_closing": stage_closing,
        "series_key": series_key,
        "series_display": series_display,
        "keywords": keywords,
        "detail": detail_hint,
        "has_series_word": has_series_word,
        "has_teaser": teaser,
    }


def _default_open_question(clues, meta_series="", explicit=""):
    explicit = _clean_spaces(str(explicit or ""))
    if explicit:
        return explicit[:160]
    title = clues.get("title") or ""
    display = _clean_spaces(str(meta_series or "")) or clues.get("series_display") or title
    detail = clues.get("detail") or ""
    if clues.get("has_teaser"):
        return f"《{title}》提到的正片内容"
    if clues.get("number") is not None or clues.get("stage_rank") is not None:
        base = f"{display}接下来的内容"
        if detail:
            return f"{base}（上次留下：{detail}）"[:160]
        return base[:160]
    if meta_series or clues.get("has_series_word"):
        return f"《{title}》这个系列的后续更新"
    return f"《{title}》留下的未完成话题"


def _up_key(up_mid, up_name):
    mid = _norm_mid(up_mid)
    if mid:
        return f"mid:{mid}"
    name = _norm_up_name(up_name)
    if name:
        return f"name:{name}"
    return ""


def _norm_mid(value):
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    if not text or text.lower() in {"none", "null", "nan"}:
        return ""
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    return "" if text == "0" else text


def _norm_up_name(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())


def _candidate_view(candidate):
    """把不同候选来源的字段名归一成匹配用的视图。"""
    if not isinstance(candidate, dict):
        return None
    bvid = normalize_bvid(candidate.get("bvid") or candidate.get("video_bvid") or "")
    title = _clean_spaces(str(candidate.get("title") or candidate.get("video_title") or ""))
    up_mid = (
        candidate.get("up_mid")
        or candidate.get("owner_mid")
        or candidate.get("author_mid")
        or candidate.get("mid")
        or ""
    )
    up_name = (
        candidate.get("up_name")
        or candidate.get("owner_name")
        or candidate.get("author")
        or candidate.get("up")
        or ""
    )
    meta_series = ""
    for key in ("series", "series_name", "collection", "series_title"):
        value = candidate.get(key)
        if isinstance(value, str) and value.strip():
            meta_series = value.strip()
            break
    return {
        "bvid": bvid,
        "title": title,
        "up_mid": _norm_mid(up_mid),
        "up_name": str(up_name or ""),
        "meta_series": meta_series,
    }


def _seen_bvids(track):
    seen = set()
    for item in track.get("seen_sequels") or []:
        if isinstance(item, dict):
            value = normalize_bvid(item.get("bvid") or "")
        else:
            value = normalize_bvid(item or "")
        if value:
            seen.add(value)
    return seen


def _parse_time(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, bool):
        return None
    elif isinstance(value, (int, float)):
        try:
            dt = datetime.fromtimestamp(float(value))
        except (OSError, OverflowError, ValueError):
            return None
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
            if dt is None:
                return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def _fmt_time(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _coerce_expires(value):
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        parsed = _parse_time(value)
        return _fmt_time(parsed) if parsed is not None else ""
    parsed = _parse_time(value)
    return _fmt_time(parsed) if parsed is not None else ""


def _new_track_id():
    return f"tt_{uuid.uuid4().hex[:12]}"


def _default_state():
    return {"version": SCHEMA_VERSION, "tracks": []}


# ── 主人反馈边界 ────────────────────────────────────────────────────────
_REJECT_FLAG_KEYS = (
    "_owner_rejected", "owner_rejected", "_topic_owner_rejected", "topic_owner_rejected",
)


def _truthy_flag(value):
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def owner_rejected(plugin, candidate, evaluation=None, *, strict=False):
    """候选/评价是否被主人拒收。

    ``strict=True`` 用于对外分享门：钩子异常时按拒收处理（保守，不误发）。
    """
    for source in (candidate, evaluation):
        if not isinstance(source, dict):
            continue
        for key in _REJECT_FLAG_KEYS:
            if _truthy_flag(source.get(key)):
                return True
    if plugin is not None and isinstance(candidate, dict):
        for name in OWNER_REJECTED_HOOK_NAMES:
            hook = getattr(plugin, name, None)
            if not callable(hook):
                continue
            try:
                if _truthy_flag(hook(candidate)):
                    return True
            except Exception as exc:
                logger.debug(f"[BiliBot] 主人拒收钩子调用失败（{name}）：{type(exc).__name__}")
                if strict:
                    return True
    return False


def _clear_sequel_fields(candidate):
    if not isinstance(candidate, dict):
        return
    for key in ("_sequel_of", "_sequel_track_id", "_sequel_hook"):
        candidate.pop(key, None)


def _build_hook(track, candidate_clues):
    origin_title = _clean_spaces(str(track.get("title") or ""))
    open_question = _clean_spaces(str(track.get("open_question") or ""))
    cand_title = candidate_clues.get("title") or ""
    if not origin_title or not open_question or not cand_title:
        return ""
    lead = f"上次看《{origin_title}》时留下的线索：{open_question}"
    if not lead.endswith(("。", "！", "？", "?", "!")):
        lead += "。"
    sentence = f"{lead}这次是同一个UP的续集《{cand_title}》"
    detail = _clean_spaces(candidate_clues.get("detail") or "")
    if detail and detail not in open_question:
        sentence += f"，新标题里提到「{detail}」"
    sentence += "；看看这回有没有接上这条线，视频里没看到就不能当成已经解决。"
    return sentence[:300]


class TopicTracker:
    """话题追踪器：所有方法同步、可注入时钟、异常不外抛到观看主流程。"""

    def __init__(self, plugin, *, path=None, now=None, stale_days=None, max_tracks=MAX_TRACKS):
        self.plugin = plugin
        self.path = str(path or TOPIC_TRACKING_FILE)
        if now is None:
            self._now = datetime.now
        elif callable(now):
            self._now = now
        else:
            self._now = lambda: now
        if stale_days is None:
            stale_days = self._config_stale_days(plugin)
        try:
            self.stale_days = max(0.0, float(stale_days))
        except (TypeError, ValueError):
            self.stale_days = float(STALE_ARCHIVE_DAYS)
        try:
            self.max_tracks = max(1, int(max_tracks))
        except (TypeError, ValueError):
            self.max_tracks = MAX_TRACKS

    @staticmethod
    def _config_stale_days(plugin):
        try:
            config = getattr(plugin, "config", {}) or {}
            value = config.get(TOPIC_TRACKING_STALE_CONFIG_KEY, STALE_ARCHIVE_DAYS)
        except Exception:
            return STALE_ARCHIVE_DAYS
        if isinstance(value, bool):
            return STALE_ARCHIVE_DAYS
        try:
            return float(value)
        except (TypeError, ValueError):
            return STALE_ARCHIVE_DAYS

    # ── 时间 ──────────────────────────────────────────────────────────
    def _resolve_now(self, now=None):
        value = self._now() if now is None else now
        parsed = _parse_time(value)
        return parsed if parsed is not None else datetime.now()

    # ── 存取 ──────────────────────────────────────────────────────────
    def _load_raw(self):
        loader = getattr(self.plugin, "_load_json", None)
        if callable(loader):
            try:
                return loader(self.path, _default_state())
            except Exception as exc:
                logger.warning(f"[BiliBot] 话题追踪读取失败，按空数据处理：{type(exc).__name__}")
                return _default_state()
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8") as handle:
                    return json.load(handle)
        except Exception as exc:
            logger.warning(f"[BiliBot] 话题追踪读取失败，按空数据处理：{type(exc).__name__}")
        return _default_state()

    def _normalize_track(self, item):
        if not isinstance(item, dict):
            return None
        origin_bvid = normalize_bvid(item.get("origin_bvid") or item.get("bvid") or item.get("video_bvid") or "")
        if not origin_bvid:
            return None
        track = dict(item)
        track["id"] = str(item.get("id") or item.get("track_id") or "").strip() or _new_track_id()
        track["origin_bvid"] = origin_bvid
        track["origin_watch_id"] = str(item.get("origin_watch_id") or item.get("watch_id") or "")
        track["bvid"] = origin_bvid
        track["watch_id"] = track["origin_watch_id"]
        track["title"] = str(item.get("title") or "").strip()
        track["up_mid"] = str(item.get("up_mid") or "").strip()
        track["up_name"] = str(item.get("up_name") or "").strip()
        status = str(item.get("status") or STATUS_ACTIVE).strip().lower()
        track["status"] = status if status in VALID_STATUSES else STATUS_ACTIVE
        seen = []
        seen_bvids = set()
        raw_seen = item.get("seen_sequels")
        for entry in raw_seen if isinstance(raw_seen, list) else []:
            if isinstance(entry, str):
                bvid = normalize_bvid(entry)
                receipt = {"bvid": bvid, "title": "", "watch_id": "", "seen_at": str(item.get("updated_at") or "")}
            elif isinstance(entry, dict):
                bvid = normalize_bvid(entry.get("bvid") or "")
                if not bvid:
                    continue
                receipt = dict(entry)
                receipt["bvid"] = bvid
            else:
                continue
            if not bvid or bvid in seen_bvids:
                continue
            seen_bvids.add(bvid)
            seen.append(receipt)
        track["seen_sequels"] = seen
        raw_condition = item.get("end_condition")
        if isinstance(raw_condition, dict) and raw_condition.get("mode") in {"finale", "count"}:
            condition = dict(raw_condition)
            if condition.get("mode") == "count":
                try:
                    condition["remaining"] = max(0, int(condition.get("remaining", 1)))
                except (TypeError, ValueError):
                    condition["remaining"] = 1
        else:
            condition = {"mode": "finale"}
        track["end_condition"] = condition
        track["expires_at"] = str(item.get("expires_at") or "")
        track["open_question"] = str(item.get("open_question") or "").strip()
        track["series"] = str(item.get("series") or "").strip()
        track["series_key"] = _compact(item.get("series_key") or "")
        track["series_display"] = str(item.get("series_display") or "").strip()
        raw_keywords = item.get("keywords")
        if isinstance(raw_keywords, (list, tuple, set)):
            keywords = sorted({str(word) for word in raw_keywords if str(word)})
        else:
            keywords = []
        track["keywords"] = keywords
        for key in ("created_at", "last_checked_at", "last_progress_at", "updated_at"):
            track[key] = str(item.get(key) or "")
        for key in ("last_episode", "last_stage_rank"):
            value = item.get(key)
            if value is None or isinstance(value, bool):
                track[key] = None
            else:
                try:
                    track[key] = int(value)
                except (TypeError, ValueError):
                    track[key] = None
        track["awaiting_main"] = bool(item.get("awaiting_main"))
        track["origin_marker"] = str(item.get("origin_marker") or "open")
        if track["title"] and (
            not track["keywords"] or not track["series_key"] or not track["series_display"]
        ):
            clues = parse_title_clues(track["title"])
            if not track["keywords"]:
                track["keywords"] = sorted(clues["keywords"])
            if not track["series_key"]:
                track["series_key"] = clues["series_key"]
            if not track["series_display"]:
                track["series_display"] = clues["series_display"]
        if not track["open_question"] and track["title"]:
            clues = parse_title_clues(track["title"])
            track["open_question"] = _default_open_question(clues, track["series"])
        return track

    def _load_tracks(self):
        raw = self._load_raw()
        if isinstance(raw, dict):
            items = raw.get("tracks")
        elif isinstance(raw, list):
            items = raw
        else:
            items = None
        if not isinstance(items, list):
            return []
        tracks = []
        seen_ids = set()
        for item in items:
            track = self._normalize_track(item)
            if track is None:
                continue
            if track["id"] in seen_ids:
                track["id"] = _new_track_id()
            seen_ids.add(track["id"])
            tracks.append(track)
        return tracks

    def _save_tracks(self, tracks):
        payload = {"version": SCHEMA_VERSION, "tracks": tracks}
        saver = getattr(self.plugin, "_save_json", None)
        if not callable(saver):
            logger.warning("[BiliBot] 话题追踪保存失败：插件缺少 _save_json")
            return False
        try:
            saver(self.path, payload)
            return True
        except Exception as exc:
            logger.warning(f"[BiliBot] 话题追踪保存失败（不影响主流程）：{type(exc).__name__}")
            return False

    def _refresh(self, tracks, now):
        """过期/长期无更新归档；返回是否有改动。"""
        now_text = _fmt_time(now)
        changed = False
        for track in tracks:
            status = track.get("status")
            if status in (STATUS_ACTIVE, STATUS_PAUSED):
                expires = _parse_time(track.get("expires_at"))
                if expires is not None and now >= expires:
                    track["status"] = STATUS_ENDED
                    track["ended_at"] = now_text
                    track["end_reason"] = "expired"
                    track["updated_at"] = now_text
                    changed = True
                    continue
            if status == STATUS_ACTIVE and self.stale_days > 0:
                base = _parse_time(track.get("last_progress_at")) or _parse_time(track.get("created_at"))
                if base is not None and now - base >= timedelta(days=self.stale_days):
                    track["status"] = STATUS_ARCHIVED
                    track["archived_at"] = now_text
                    track["archive_reason"] = "stale"
                    track["updated_at"] = now_text
                    changed = True
        return changed

    # ── 匹配 ──────────────────────────────────────────────────────────
    @staticmethod
    def _same_up(track, candidate):
        t_mid = _norm_mid(track.get("up_mid"))
        c_mid = _norm_mid(candidate.get("up_mid"))
        if t_mid and c_mid:
            return t_mid == c_mid
        t_name = _norm_up_name(track.get("up_name"))
        c_name = _norm_up_name(candidate.get("up_name"))
        return bool(t_name and c_name and t_name == c_name)

    @staticmethod
    def _series_score(track, candidate_clues, meta_series):
        t_key = track.get("series_key") or ""
        t_meta = _compact(track.get("series")) if track.get("series") else ""
        c_key = candidate_clues.get("series_key") or ""
        c_meta = _compact(meta_series) if meta_series else ""
        if c_meta and (c_meta == t_meta or c_meta == t_key):
            return 1.0, "series_metadata"
        if c_key and (c_key == t_key or (t_meta and c_key == t_meta)):
            return 1.0, "series_key"
        origin_tokens = set(track.get("keywords") or [])
        cand_tokens = set(candidate_clues.get("keywords") or [])
        shared = origin_tokens & cand_tokens
        if not shared:
            return 0.0, ""
        union = origin_tokens | cand_tokens
        score = len(shared) / len(union) if union else 0.0
        if score >= 0.75:
            return score, "keywords"
        return 0.0, ""

    @staticmethod
    def _progression_ok(track, marker, meta_series):
        """候选是否相对追踪进度是「新的一集」，而不是同集/旧集/无关视频。"""
        if marker.get("has_teaser"):
            return False
        number = marker.get("number")
        stage_rank = marker.get("stage_rank")
        last_episode = track.get("last_episode")
        last_stage = track.get("last_stage_rank")
        origin_marker = track.get("origin_marker") or "open"
        meta_match = bool(
            track.get("series") and meta_series
            and _compact(track.get("series")) == _compact(meta_series)
        )
        if number is None and stage_rank is None:
            # 没有新集数记号：只有「预告→正片」或同一系列合集元数据能接续。
            if meta_match or meta_series and _compact(meta_series) == (track.get("series_key") or ""):
                return True
            return bool(origin_marker == "teaser" and track.get("awaiting_main"))
        if origin_marker == "teaser" and track.get("awaiting_main"):
            # 预告之后任何真正的正片/下一集都算进展。
            return True
        if number is not None and last_episode is not None:
            return number > last_episode
        if stage_rank is not None and last_stage is not None:
            return stage_rank > last_stage
        if number is not None:
            # 追踪只有阶段记号（上/中/下）或没有序号。
            if last_stage is None:
                return origin_marker in {"open", "series"} or origin_marker == "teaser"
            if origin_marker in {"stage", "teaser"} and last_stage is not None:
                return number >= 2 and last_stage <= STAGE_LOWER
            return False
        if stage_rank is not None:
            if last_episode is not None:
                # 期数制系列里出现「下集/大结局/续集/番外篇」等阶段记号：只收靠后的收尾/续作。
                return stage_rank >= STAGE_LOWER
            if origin_marker in {"open", "series"}:
                # 只有开放话题/系列元数据的原视频：候选至少得是「中/下/结局/续作」，上集不算后续。
                return stage_rank >= STAGE_MIDDLE
            return True
        return False

    def _find_best(self, tracks, candidate, now, *, allowed_statuses, skip_owner_rejected):
        view = _candidate_view(candidate)
        if view is None or not view["bvid"] or not view["title"]:
            return None
        if skip_owner_rejected and owner_rejected(self.plugin, candidate):
            return None
        bvid = view["bvid"]
        # 已经作为任何条目的续集被看过：同一 BV 不重复提醒。
        for track in tracks:
            if bvid in _seen_bvids(track):
                return None
        clues = parse_title_clues(view["title"])
        meta_series = view["meta_series"]
        now_dt = now
        best = None
        best_rank = None
        for track in tracks:
            if track.get("status") not in allowed_statuses:
                continue
            if not track.get("origin_bvid"):
                continue
            if bvid == track.get("origin_bvid"):
                continue
            if not self._same_up(track, view):
                continue
            score, reason = self._series_score(track, clues, meta_series)
            if score <= 0:
                continue
            if not self._progression_ok(track, clues, meta_series):
                continue
            progress = _parse_time(track.get("last_progress_at")) or _parse_time(track.get("created_at"))
            progress_rank = progress.timestamp() if progress is not None else 0.0
            rank = (score, reason in {"series_metadata", "series_key"}, progress_rank)
            if best_rank is None or rank > best_rank:
                best_rank = rank
                best = {
                    "track": track,
                    "score": round(score, 3),
                    "reason": reason,
                    "clues": clues,
                    "bvid": bvid,
                    "title": view["title"],
                }
        return best

    # ── 公开 API：生命周期 ────────────────────────────────────────────
    def list_tracks(self, status=None, *, now=None):
        now_dt = self._resolve_now(now)
        tracks = self._load_tracks()
        if self._refresh(tracks, now_dt):
            self._save_tracks(tracks)
        if status is not None:
            tracks = [track for track in tracks if track.get("status") == status]
        return copy.deepcopy(tracks)

    def get_track(self, track_id, *, now=None):
        target = str(track_id or "").strip()
        if not target:
            return None
        now_dt = self._resolve_now(now)
        tracks = self._load_tracks()
        if self._refresh(tracks, now_dt):
            self._save_tracks(tracks)
        for track in tracks:
            if track.get("id") == target:
                return copy.deepcopy(track)
        return None

    def _transition(self, track_id, action, now=None):
        target = str(track_id or "").strip()
        if not target:
            return None
        now_dt = self._resolve_now(now)
        now_text = _fmt_time(now_dt)
        tracks = self._load_tracks()
        changed = self._refresh(tracks, now_dt)
        track = next((item for item in tracks if item.get("id") == target), None)
        if track is None:
            if changed:
                self._save_tracks(tracks)
            return None
        status = track.get("status")
        if action == "pause" and status == STATUS_ACTIVE:
            track["status"] = STATUS_PAUSED
            track["paused_at"] = now_text
            track["updated_at"] = now_text
            changed = True
        elif action == "resume" and status == STATUS_PAUSED:
            track["status"] = STATUS_ACTIVE
            track["resumed_at"] = now_text
            track["last_progress_at"] = now_text
            track["last_checked_at"] = now_text
            track["updated_at"] = now_text
            changed = True
        elif action == "end" and status in (STATUS_ACTIVE, STATUS_PAUSED):
            track["status"] = STATUS_ENDED
            track["ended_at"] = now_text
            track["end_reason"] = "user"
            track["updated_at"] = now_text
            changed = True
        elif action == "archive" and status != STATUS_ARCHIVED:
            track["status"] = STATUS_ARCHIVED
            track["archived_at"] = now_text
            track["archive_reason"] = "user"
            track["updated_at"] = now_text
            changed = True
        if changed:
            self._save_tracks(tracks)
        return copy.deepcopy(track)

    def pause(self, track_id, *, now=None):
        """暂停追踪：暂停后不返回续集关联/联系句。幂等。"""
        return self._transition(track_id, "pause", now=now)

    def resume(self, track_id, *, now=None):
        """恢复暂停的追踪并重置长期无更新计时；已结束/已归档不可恢复。"""
        return self._transition(track_id, "resume", now=now)

    def end(self, track_id, *, now=None):
        """用户手动结束追踪；结束后不再匹配，也不可恢复。"""
        return self._transition(track_id, "end", now=now)

    def archive(self, track_id, *, now=None):
        """归档条目；归档后不再匹配，也不可恢复。"""
        return self._transition(track_id, "archive", now=now)

    # ── 公开 API：观察观看 ────────────────────────────────────────────
    def observe_watch(
        self,
        *,
        bvid="",
        title="",
        up_mid="",
        up_name="",
        watch_id="",
        part=1,
        series="",
        total_parts=0,
        open_question="",
        end_after=None,
        expires_at=None,
        evidence=True,
        evaluation_ok=True,
        from_cache=False,
        seen_only=False,
        now=None,
    ):
        """观看成功后观察一条视频：记续集进度，或在有强系列线索时创建追踪。

        仅用于真正看完且评价成功的观看：``evidence`` 为假（仅痕迹/元数据）、
        ``evaluation_ok`` 为假（评价失败）、``from_cache``（只读缓存/复看）或
        ``seen_only`` 时不创建、不更新。返回命中的追踪条目副本；未命中/不建档返回 None。
        """
        if not evidence or not evaluation_ok or from_cache or seen_only:
            return None
        bvid = normalize_bvid(bvid)
        title = _clean_spaces(str(title or ""))
        if not bvid or not title:
            return None
        now_dt = self._resolve_now(now)
        now_text = _fmt_time(now_dt)
        tracks = self._load_tracks()
        changed = self._refresh(tracks, now_dt)

        def finish():
            if changed:
                self._save_tracks(tracks)

        # 同一原视频重复观看：不重复建档，也不当作新续集。
        for track in tracks:
            if track.get("origin_bvid") == bvid:
                finish()
                return copy.deepcopy(track)

        candidate = {
            "bvid": bvid,
            "title": title,
            "up_mid": up_mid,
            "up_name": up_name,
            "series": series,
        }
        view = _candidate_view(candidate)
        meta_series = view["meta_series"] if view else str(series or "").strip()
        # 续集被真正观看：记录进对应追踪条目（暂停中的也记录已看事实，但不主动追踪）。
        best = self._find_best(
            tracks, candidate, now_dt,
            allowed_statuses=(STATUS_ACTIVE, STATUS_PAUSED),
            skip_owner_rejected=False,
        )
        if best is not None:
            track = best["track"]
            clues = best["clues"]
            track.setdefault("seen_sequels", [])
            if bvid not in _seen_bvids(track):
                receipt = {
                    "bvid": bvid,
                    "title": title,
                    "watch_id": str(watch_id or ""),
                    "seen_at": now_text,
                }
                if clues.get("number") is not None:
                    receipt["episode"] = clues["number"]
                if clues.get("stage_kind"):
                    receipt["stage"] = clues["stage_kind"]
                track["seen_sequels"].append(receipt)
            track["last_sequel_bvid"] = bvid
            track["last_sequel_title"] = title
            track["last_sequel_watch_id"] = str(watch_id or "")
            track["last_progress_at"] = now_text
            track["last_checked_at"] = now_text
            track["updated_at"] = now_text
            if clues.get("number") is not None:
                track["last_episode"] = max(int(track.get("last_episode") or 0), int(clues["number"]))
            if clues.get("stage_rank") is not None:
                track["last_stage_rank"] = max(int(track.get("last_stage_rank") or 0), int(clues["stage_rank"]))
            if track.get("awaiting_main"):
                track["awaiting_main"] = False
            if track.get("status") in (STATUS_ACTIVE, STATUS_PAUSED):
                ended = self._goal_reached(track, clues)
                if ended:
                    track["status"] = STATUS_ENDED
                    track["ended_at"] = now_text
                    track["end_reason"] = "goal_reached"
                    track["updated_at"] = now_text
            changed = True
            finish()
            return copy.deepcopy(track)

        # 不命中续集：看是否值得新建追踪。
        clues = parse_title_clues(title)
        explicit = _clean_spaces(str(open_question or ""))
        sanitized_meta = str(meta_series or "").strip()
        try:
            total_parts_num = int(total_parts or 0)
        except (TypeError, ValueError):
            total_parts_num = 0
        has_meta = bool(sanitized_meta) or total_parts_num >= 2
        marker = clues.get("marker_kind") or "none"
        origin_marker_eligible = (
            marker == "teaser"
            or (
                not clues.get("stage_closing")
                and clues.get("stage_kind") not in {"lower", "finale", "continuation"}
                and (clues.get("number") is not None or clues.get("stage_rank") in (STAGE_UPPER, STAGE_MIDDLE))
            )
        )
        eligible = bool(explicit) or origin_marker_eligible or has_meta or clues.get("has_series_word")
        if not eligible:
            finish()
            return None
        if not clues["keywords"] and not explicit and not has_meta:
            # 只有泛词/纯集数（如「上集」「第1期」）无法形成可核对的话题，不建档。
            finish()
            return None
        if sanitized_meta and not clues["keywords"]:
            clues["keywords"] = _keywords_from_text(sanitized_meta)

        # 同 UP + 同主题不重复建档（无论现有条目处于什么状态）。
        candidate_series_key = _compact(sanitized_meta) if sanitized_meta else (clues.get("series_key") or "")
        candidate_series_display = _clean_spaces(sanitized_meta) if sanitized_meta else (clues.get("series_display") or "")
        candidate_keywords = set(clues["keywords"])
        if sanitized_meta:
            candidate_keywords |= _keywords_from_text(sanitized_meta)
        candidate_up_key = _up_key(up_mid, up_name)
        for track in tracks:
            if not candidate_series_key:
                continue
            track_key = track.get("series_key") or _compact(track.get("series") or "")
            if not track_key or track_key != candidate_series_key:
                continue
            track_up_key = _up_key(track.get("up_mid"), track.get("up_name"))
            if candidate_up_key and track_up_key and candidate_up_key != track_up_key:
                continue
            if candidate_up_key and track_up_key and candidate_up_key == track_up_key:
                finish()
                return copy.deepcopy(track)
            if not candidate_up_key or not track_up_key:
                track_meta = _compact(track.get("series") or "")
                if track_key == candidate_series_key and (not candidate_up_key or not track_up_key):
                    # UP 信息缺失时保守按同主题去重。
                    finish()
                    return copy.deepcopy(track)

        if len(tracks) >= self.max_tracks:
            for status_to_evict in (STATUS_ARCHIVED, STATUS_ENDED):
                for index, item in enumerate(tracks):
                    if item.get("status") == status_to_evict:
                        tracks.pop(index)
                        break
                if len(tracks) < self.max_tracks:
                    break
        if len(tracks) >= self.max_tracks:
            finish()
            logger.info("[BiliBot] 话题追踪条目已达上限，本次不新建（已有追踪不受影响）")
            return None

        if marker == "teaser":
            origin_marker = "teaser"
            last_episode = None
            last_stage_rank = None
            awaiting_main = True
        else:
            if marker == "none":
                if sanitized_meta:
                    origin_marker = "series"
                elif clues.get("has_series_word"):
                    origin_marker = "series"
                else:
                    origin_marker = "open"
            else:
                origin_marker = marker
            last_episode = clues.get("number")
            last_stage_rank = clues.get("stage_rank") if clues.get("stage_kind") not in {"lower", "finale", "continuation"} else None
            awaiting_main = False
        if last_stage_rank is None and clues.get("stage_kind") in {"lower", "finale", "continuation"}:
            # 只有带收尾/续作记号的标题且调用方显式要求追踪时才会走到这里，阶段仍记录。
            last_stage_rank = clues.get("stage_rank")
        condition = {"mode": "finale"}
        if end_after is not None and not isinstance(end_after, bool):
            try:
                remaining = int(end_after)
            except (TypeError, ValueError):
                remaining = 0
            if remaining > 0:
                condition = {"mode": "count", "remaining": remaining}
        series_display_final = candidate_series_display or title
        question = _default_open_question(clues, sanitized_meta, explicit)
        track = {
            "id": _new_track_id(),
            "origin_bvid": bvid,
            "origin_watch_id": str(watch_id or ""),
            "bvid": bvid,
            "watch_id": str(watch_id or ""),
            "origin_part": int(part) if str(part or "").isdigit() else 1,
            "up_mid": _norm_mid(up_mid),
            "up_name": str(up_name or "").strip(),
            "title": title[:200],
            "series": sanitized_meta,
            "series_key": candidate_series_key,
            "series_display": series_display_final[:120],
            "keywords": sorted(candidate_keywords),
            "open_question": question,
            "created_at": now_text,
            "last_checked_at": now_text,
            "last_progress_at": now_text,
            "updated_at": now_text,
            "seen_sequels": [],
            "status": STATUS_ACTIVE,
            "origin_marker": origin_marker,
            "last_episode": last_episode,
            "last_stage_rank": last_stage_rank,
            "awaiting_main": awaiting_main,
            "end_condition": condition,
            "expires_at": _coerce_expires(expires_at),
        }
        tracks.append(track)
        # 新建即过期/立即陈旧（调用方显式给了过去时间）时保持规则一致。
        self._refresh(tracks, now_dt)
        changed = True
        finish()
        return copy.deepcopy(track)

    def _goal_reached(self, track, clues):
        """看完一条新续集后判断结束条件是否达成；会就地递减 count 剩余数。"""
        origin_marker = track.get("origin_marker") or "open"
        if origin_marker == "teaser":
            return True
        condition = track.get("end_condition")
        if not isinstance(condition, dict):
            condition = {"mode": "finale"}
        if condition.get("mode") == "count":
            try:
                remaining = int(condition.get("remaining", 1))
            except (TypeError, ValueError):
                remaining = 1
            remaining = max(0, remaining - 1)
            condition = dict(condition)
            condition["remaining"] = remaining
            track["end_condition"] = condition
            if remaining <= 0:
                return True
        if clues.get("stage_closing"):
            return True
        return False

    # ── 公开 API：发现/标注 ──────────────────────────────────────────
    def match_sequel(self, candidate, *, now=None):
        """给单个候选找最可信的追踪条目；命中时原地附上 ``_sequel_*`` 字段。

        返回关联信息 dict（``track_id/origin_bvid/origin_title/open_question/hook/score``），
        未命中返回 None 并清除候选上旧的续集标注。只读匹配：不写 seen、不占额度。
        """
        if not isinstance(candidate, dict):
            return None
        _clear_sequel_fields(candidate)
        now_dt = self._resolve_now(now)
        tracks = self._load_tracks()
        if self._refresh(tracks, now_dt):
            self._save_tracks(tracks)
        best = self._find_best(
            tracks, candidate, now_dt,
            allowed_statuses=(STATUS_ACTIVE,),
            skip_owner_rejected=True,
        )
        if best is None:
            return None
        track = best["track"]
        hook = _build_hook(track, best["clues"])
        candidate["_sequel_of"] = track.get("origin_bvid") or ""
        candidate["_sequel_track_id"] = track.get("id") or ""
        if hook:
            candidate["_sequel_hook"] = hook
        return {
            "track_id": track.get("id") or "",
            "origin_bvid": track.get("origin_bvid") or "",
            "origin_title": track.get("title") or "",
            "open_question": track.get("open_question") or "",
            "hook": hook,
            "score": best["score"],
            "reason": best["reason"],
        }

    def annotate_candidates(self, entries, *, now=None):
        """给一批候选附续集标注；原地修改 dict 候选并返回同一列表。

        暂停/结束/归档的条目不返回关联；同一候选只关联最可信的一个追踪条目；
        同一批中重复 BV 只标注一次；已作为续集看过的 BV 不再提醒。
        标注层不写 ``seen_videos``、不消耗观看额度，也不改变候选顺序/来源。
        """
        if entries is None:
            return []
        if isinstance(entries, dict):
            items = [entries]
        else:
            items = list(entries)
        now_dt = self._resolve_now(now)
        tracks = self._load_tracks()
        changed = self._refresh(tracks, now_dt)
        active_tracks = [track for track in tracks if track.get("status") == STATUS_ACTIVE]
        claimed_bvids = set()
        for candidate in items:
            if not isinstance(candidate, dict):
                continue
            raw_view = _candidate_view(candidate)
            bvid = raw_view["bvid"] if raw_view else ""
            if bvid and bvid in claimed_bvids:
                # 同批重复候选不重复提醒；仍交给下游原有去重决定是否观看。
                continue
            _clear_sequel_fields(candidate)
            if bvid and any(bvid in _seen_bvids(track) for track in tracks):
                # 已作为续集看过的 BV 不再提醒（即使对应条目已暂停/结束）。
                continue
            best = self._find_best(
                active_tracks, candidate, now_dt,
                allowed_statuses=(STATUS_ACTIVE,),
                skip_owner_rejected=True,
            )
            if best is None:
                continue
            track = best["track"]
            hook = _build_hook(track, best["clues"])
            candidate["_sequel_of"] = track.get("origin_bvid") or ""
            candidate["_sequel_track_id"] = track.get("id") or ""
            if hook:
                candidate["_sequel_hook"] = hook
            if bvid:
                claimed_bvids.add(bvid)
        now_text = _fmt_time(now_dt)
        if active_tracks:
            for track in active_tracks:
                track["last_checked_at"] = now_text
            changed = True
        if changed:
            self._save_tracks(tracks)
        return items


# ── 接线用安全包装：任何存储/匹配异常都不外抛，不影响观看主流程 ──────────
def observe_watch_safe(plugin, **kwargs):
    try:
        return TopicTracker(plugin).observe_watch(**kwargs)
    except Exception as exc:
        logger.warning(f"[BiliBot] 话题追踪观察失败（不影响观看）：{type(exc).__name__}")
        return None


def annotate_candidates_safe(plugin, entries, **kwargs):
    try:
        items = list(entries) if entries is not None else []
    except Exception:
        return []
    try:
        return TopicTracker(plugin).annotate_candidates(items, **kwargs)
    except Exception as exc:
        logger.warning(f"[BiliBot] 话题追踪标注失败（不影响选片）：{type(exc).__name__}")
        return items


def is_owner_rejected(plugin, candidate, evaluation=None, *, strict=False):
    """接线用别名：主人拒收门（标记 + 插件钩子）。"""
    return owner_rejected(plugin, candidate, evaluation, strict=strict)
