"""分享解析的意图与目标判定（A4）。

自动触发、/bili解析 命令、bili_parse_video 工具三个入口都走这里，避免
一处放行一处拦截。规则：

1. 否定 / 停止 / 纠正先于正向关键词和链接解析；
2. 目标优先级：用户本轮正文里明确的链接/引用 > 本会话唯一有效指代 > 模型传参；
3. 多候选、过期、歧义只问清，不下载；
4. 模型传参只作线索，不能单独构成解析授权。

本模块是纯函数（不写文件、不改状态），插件对象只通过既有方法提供文本与指代。
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

RECENT_WORDS = (
    "上面那个", "上一个", "上一条", "刚才那个", "最近那个", "前面那个",
    "刚才发的", "之前那个", "刚才分享的", "上一个视频", "上面的那个", "刚才那条",
)
VIEW_WORDS = (
    "看看这个", "看下这个", "看这个视频", "看这个", "看一下这个", "看看那个",
    "发我", "发出来", "发一下", "发过来", "放出来", "发这个", "发这条",
    "解析这个", "解析这条", "解析上面那个", "解析一下这个", "帮我解析", "给我解析",
    "下载", "发视频", "把视频发出来", "把视频发我", "把视频发一下",
)
REFERENCE_MARKERS = frozenset({
    "recent", "last", "previous", "上一个", "上一条", "上面那个", "刚才那个",
    "最近那个", "上一个视频", "above",
})

_NEGATION_RE = re.compile(
    r"(?:别|不要|不用|甭|勿|无需|不需要|不必|不许|不准|禁止|停止|停下|停|取消|终止|打住)"
    r"(?:再|继续|老是|总是|一直|给我|跟我|帮我|替我|偷偷|乱|瞎)?"
    r"(?:发|看|解析|放|推|转|下载|分享|刷|打开|查|传|给)"
    r"|(?:没让你|谁让你|不是让你|不要你|别给我|不用给我)\s*(?:发|看|解析|放|下载|分享)"
    r"|只(?:讲|说|聊|要)(?:内容|文字|简介|知识点)?[^，,。.!！?？]*?(?:不要|别|不用)\s*(?:发|看|视频|链接)"
    r"|^(?:算了|不用了|不必了|不需要了|不要了|停|停下|停止)[。.!！~～\s]*$"
    r"|^(?:算了|不用了|不必了|不需要了|不要了)[，,。.!\s]+"
)

_CORRECTION_RE = re.compile(
    r"(?:不是|并非)\s*(?:这个|这条|那个|那条|它|这一个|那一个|刚才那个|上面那个|这一条|那一条|这一集|这一期)"
    r"|(?:发|看|解析|弄|搞|找|选|点)\s*错了"
    r"|搞错了|弄错了|看错了|发错了|认错了|选错了"
    r"|不是让你\s*(?:发|看|解析)"
    r"|我说的是\s*(?:另一个|别的|上一个|刚才|前面|另外)"
    r"|不对[，,、\s]+(?:是|我要|应该|我指)"
)

_BVID_RE = re.compile(r"(?<![0-9A-Za-z])(BV[0-9A-Za-z]{10,})(?![0-9A-Za-z])", re.IGNORECASE)
_AV_RE = re.compile(r"(?:(?<![0-9A-Za-z])av|(?<![0-9A-Za-z])aid=)(\d+)(?![0-9A-Za-z])", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\]\[\)\(\"'<>]+", re.IGNORECASE)

_TRAILING = "。，、,;；:：)）]】}>\\\"'"


def _clean_url(url: str) -> str:
    return str(url or "").strip().rstrip(_TRAILING)


def _is_allowed_share_host(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in {"http", "https"} or parsed.username or parsed.password:
            return False
        if parsed.port not in {None, 80, 443}:
            return False
        hostname = (parsed.hostname or "").lower().rstrip(".")
    except Exception:
        return False
    if hostname in ("b23.tv", "bili2233.cn", "bilibili.com"):
        return True
    return hostname.endswith(".bilibili.com")


def extract_local_targets(text) -> list[dict]:
    """本地正则抽出文本里所有不同的 B站 目标（不发起网络请求）。

    同一目标重复出现只算一个；已被 BV/av 覆盖的完整链接不再重复计为候选；
    非 B站 域名的链接直接忽略。
    """
    raw_text = str(text or "")
    targets: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, value: str, raw: str):
        key = (kind, value)
        if key in seen:
            return
        seen.add(key)
        targets.append({"kind": kind, "value": value, "raw": raw})

    for match in _BVID_RE.finditer(raw_text):
        raw = match.group(1)
        add("bvid", "BV" + raw[2:], raw)
    for match in _AV_RE.finditer(raw_text):
        full = match.group(0)
        digits = match.group(1)
        raw = full if full.lower().startswith("av") else f"av{digits}"
        add("aid", digits, raw)
    for match in _URL_RE.finditer(raw_text):
        url = _clean_url(match.group(0))
        if not _is_allowed_share_host(url):
            continue
        lowered = url.lower()
        if any(value.lower() in lowered for _, value in
               [(k, v) for (k, v) in seen if k in ("bvid", "aid")]):
            continue
        add("url", url.split("#", 1)[0], url)
    return targets


def detect_refusal(text) -> str:
    """返回拦截原因（negative/stop/correction）；没有命中返回空串。"""
    content = str(text or "")
    if _NEGATION_RE.search(content):
        return "negative"
    if _CORRECTION_RE.search(content):
        return "correction"
    return ""


def _correction_tail(text) -> str:
    content = str(text or "")
    match = _CORRECTION_RE.search(content)
    if not match:
        return ""
    return content[match.end():]


def has_deictic(text) -> bool:
    content = str(text or "")
    return any(word in content for word in (*RECENT_WORDS, *VIEW_WORDS))


def _at_target_of(comp) -> str:
    """从一个消息组件取 At 目标；不是 At 或 AtAll 时返回空串。"""
    if isinstance(comp, dict):
        kind = str(comp.get("type") or "").strip().lower()
        if kind in ("atall", "at_all"):
            return ""
        if kind != "at":
            return ""
        data = comp.get("data") if isinstance(comp.get("data"), dict) else comp
        target = data.get("qq", data.get("user_id", data.get("target", "")))
        if target is None or str(target).strip().lower() == "all":
            return ""
        return str(target).strip()
    cls_name = type(comp).__name__.lower()
    if cls_name in ("atall", "at_all"):
        return ""
    kind = getattr(comp, "type", None)
    kind_name = str(getattr(kind, "name", None) or kind or type(comp).__name__).rsplit(".", 1)[-1].lower()
    if kind_name in ("atall", "at_all"):
        return ""
    if cls_name != "at" and kind_name != "at":
        return ""
    target = getattr(comp, "qq", None)
    if target is None:
        target = getattr(comp, "target", None)
    if target is None:
        target = getattr(comp, "user_id", None)
    if isinstance(target, dict):
        target = target.get("qq", target.get("user_id", ""))
    if target is None or str(target).strip().lower() in ("", "all", "*"):
        return ""
    return str(target).strip()


def is_bot_exactly_mentioned(event) -> bool:
    """群聊自动入口的唯一触发条件：消息组件里必须有指向机器人本人的 At。

    只认真实的 At 组件且目标严格等于 self_id：
    - @全体（AtAll）不算；@其他成员不算；
    - 纯文本「@昵称」、引用机器人旧消息都不算；
    - self_id 读不到时 fail-closed（返回 False）。
    """
    if event is None:
        return False
    bot_id = ""
    try:
        getter = getattr(event, "get_self_id", None)
        if callable(getter):
            bot_id = str(getter() or "").strip()
    except Exception:
        bot_id = ""
    if not bot_id:
        try:
            bot_id = str(getattr(getattr(event, "message_obj", None), "self_id", "") or "").strip()
        except Exception:
            bot_id = ""
    if not bot_id or bot_id.lower() in ("all", "*"):
        return False
    try:
        components = list(getattr(getattr(event, "message_obj", None), "message", None) or [])
    except Exception:
        return False
    for comp in components:
        target = _at_target_of(comp)
        if target and target == bot_id:
            return True
    return False


def is_reference_marker(value) -> bool:
    text = str(value or "").strip().lower()
    return not text or text in REFERENCE_MARKERS


async def _collect_quoted_text(plugin, event) -> str:
    getter = getattr(plugin, "_collect_quoted_text", None)
    if callable(getter):
        try:
            return str(getter(event) or "")
        except Exception:
            return ""
    collector = getattr(plugin, "_collect_share_text", None)
    if not callable(collector):
        return ""
    try:
        return str(collector(event, include_reply=True, include_raw=False) or "")
    except TypeError:
        try:
            return str(collector(event, include_reply=True) or "")
        except Exception:
            return ""
    except Exception:
        return ""


def _reference_from_plugin(plugin, event) -> dict:
    getter = getattr(plugin, "_get_bili_share_reference", None)
    if callable(getter):
        try:
            result = getter(event)
            if isinstance(result, dict):
                return result
        except Exception:
            pass
    pending_getter = getattr(plugin, "_get_pending_bili_share_text", None)
    if callable(pending_getter):
        try:
            pending = str(pending_getter(event) or "").strip()
        except Exception:
            pending = ""
        if pending:
            targets = extract_local_targets(pending)
            if len(targets) == 1:
                return {"status": "unique", "target": targets[0]["raw"], "targets": targets, "text": pending}
            if len(targets) > 1:
                return {"status": "ambiguous", "targets": targets, "text": pending}
    return {"status": "none"}


def _decision(action, *, allow=False, text="", source="", reason="", targets=None, user_message=""):
    return {
        "allow": bool(allow),
        "action": action,
        "text": str(text or ""),
        "source": source,
        "reason": reason,
        "targets": list(targets or []),
        "user_message": str(user_message or ""),
    }


CLARIFY_MULTIPLE = "看到不止一条视频，我不确定你指的是哪一条——直接把要解析的那条链接或 BV 号发我吧。"
CLARIFY_AMBIGUOUS = "这个会话里有不止一条可能的视频，我不确定你说的是哪一条——直接发链接或 BV 号吧。"
CLARIFY_EXPIRED = "上一条分享已经过期了，再说一次要解析的是哪条吧。"
CLARIFY_MISSING = "没识别到你要看的视频，直接发链接或 BV 号吧。"
REFUSE_NEGATIVE = "好的，那这条就不发了，也不解析。"
REFUSE_CORRECTION = "好的，这条先不处理。要解析哪一条，直接把链接或 BV 号发我。"


async def decide_share_intent(
    plugin,
    event,
    *,
    trigger_mode="auto",
    text_override=None,
    allow_quote=False,
    model_target="",
) -> dict:
    """统一意图判定。返回 decision 字典，不产生任何下载/外发/观看副作用。"""
    mode = str(trigger_mode or "auto").strip().lower()
    if text_override is not None:
        own_text = str(text_override or "")
    else:
        collector = getattr(plugin, "_collect_share_text", None)
        try:
            own_text = str(collector(event, include_reply=False, include_raw=False) or "") if callable(collector) else ""
        except Exception:
            own_text = ""

    refusal = detect_refusal(own_text)
    if refusal == "negative":
        return _decision("refuse", reason="negative", user_message=REFUSE_NEGATIVE)
    if refusal == "correction":
        # 纠正后若紧跟一个明确的新目标，按纠正后的目标走；否则只问清、不下载。
        tail_targets = extract_local_targets(_correction_tail(own_text))
        if len(tail_targets) == 1:
            return _decision(
                "parse", allow=True, text=tail_targets[0]["raw"], source="correction",
                reason="corrected_target", targets=tail_targets,
            )
        return _decision(
            "clarify", reason="correction", targets=tail_targets,
            user_message=REFUSE_CORRECTION if not tail_targets else CLARIFY_MULTIPLE,
        )

    own_targets = extract_local_targets(own_text)
    if len(own_targets) > 1:
        return _decision(
            "clarify", reason="multiple_targets", targets=own_targets,
            user_message=CLARIFY_MULTIPLE,
        )
    if len(own_targets) == 1:
        return _decision(
            "parse", allow=True, text=own_targets[0]["raw"], source="own_text",
            reason="explicit_target", targets=own_targets,
        )

    requested = has_deictic(own_text) or mode == "manual"
    if not requested:
        return _decision("none", reason="no_user_request")

    quoted_text = await _collect_quoted_text(plugin, event)
    quoted_targets = extract_local_targets(quoted_text)
    if len(quoted_targets) > 1:
        return _decision(
            "clarify", reason="multiple_quoted", targets=quoted_targets,
            user_message=CLARIFY_MULTIPLE,
        )
    if len(quoted_targets) == 1:
        return _decision(
            "parse", allow=True, text=quoted_targets[0]["raw"], source="quoted",
            reason="explicit_quote", targets=quoted_targets,
        )

    reference = _reference_from_plugin(plugin, event)
    status = str((reference or {}).get("status") or "none")
    if status == "ambiguous":
        return _decision(
            "clarify", reason="ambiguous_reference",
            targets=list(reference.get("targets") or []),
            user_message=CLARIFY_AMBIGUOUS,
        )
    if status == "expired":
        return _decision("clarify", reason="expired_reference", user_message=CLARIFY_EXPIRED)
    if status == "unique":
        target = str(reference.get("target") or "").strip()
        if not target:
            targets = list(reference.get("targets") or extract_local_targets(reference.get("text")))
            target = str(targets[0].get("raw") or "") if len(targets) == 1 else ""
        if target:
            return _decision(
                "parse", allow=True, text=target, source="session_reference",
                reason="unique_reference", targets=list(reference.get("targets") or []),
            )
        return _decision("clarify", reason="ambiguous_reference", user_message=CLARIFY_AMBIGUOUS)

    marker = str(model_target or "").strip()
    if marker and not is_reference_marker(marker):
        model_targets = extract_local_targets(marker)
        if len(model_targets) > 1:
            return _decision(
                "clarify", reason="multiple_model_targets", targets=model_targets,
                user_message=CLARIFY_MULTIPLE,
            )
        if len(model_targets) == 1:
            return _decision(
                "parse", allow=True, text=model_targets[0]["raw"], source="model_target",
                reason="model_hint_with_user_request", targets=model_targets,
            )

    if marker and is_reference_marker(marker):
        return _decision("clarify", reason="missing_reference", user_message=CLARIFY_MISSING)
    return _decision("clarify", reason="missing_target", user_message=CLARIFY_MISSING)
