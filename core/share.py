"""B站分享解析：识别群聊/私聊链接与小程序，生成解析卡并可发送原视频切片。"""
import asyncio
import html
import json
import os
import re
import shutil
import time
from contextvars import ContextVar
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlparse, urljoin

import aiohttp
from .network import plugin_http_session
from . import parse_gate
from .safe_logger import logger

from .config import TEMP_VIDEO_DIR, VIDEO_MEMORY_FILE
from .request_context import inject_temp_context
from .intent import decide_share_intent, extract_local_targets, is_bot_exactly_mentioned


DEFAULT_SHARE_CARD_TEMPLATE = (
    "🎞️ {title}\n"
    "{up} · {duration}\n"
    "{link}\n"
    "{video_hint}"
)
"""解析卡默认模板。可用占位符见 _build_share_card_text；渲染后为空的行会被删掉。"""

_ACTIVE_SHARE_MEDIA = ContextVar("bili_active_share_media", default=None)
"""当前分享回复的素材槽：发送下载好的原片登记在这里，供同一次分析的只读复用。"""


class ShareMixin:
    """处理群聊和私聊里的 B站视频分享。"""

    BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10,})\b")
    AV_RE = re.compile(r"(?:\bav|aid=)(\d+)\b", re.IGNORECASE)
    URL_RE = re.compile(r"https?://[^\s\]\[\)\(\"'<>]+", re.IGNORECASE)
    CQ_JSON_RE = re.compile(r"\[CQ:json,data=(.*?)\]", re.IGNORECASE | re.DOTALL)
    MINIAPP_KEYS = (
        "url", "jumpUrl", "jump_url", "qqdocurl", "preview", "sourceUrl",
        "pagepath", "pagePath", "webUrl", "web_url", "shareUrl", "share_url",
        "title", "desc", "content", "text", "summary",
    )

    @staticmethod
    def _is_reply_component(comp):
        """这个消息段是不是「引用」。

        三条判据任一成立即可，按可靠性排序：
        1. ``dict`` 形态且 ``type == "reply"``（OneBot 原始段）；
        2. 组件的类型标记是 Reply（AstrBot 的 ``ComponentType.Reply``，值 "Reply"，
           枚举成员的 ``str()`` 形如 ``ComponentType.Reply``，取末段比对）；
        3. 兜底看类名（历史写法）。

        只看类名会在组件改名/包装后静默失效——那正是「引用被当成正文」的成因。
        """
        try:
            if isinstance(comp, dict):
                return str(comp.get("type", "")).lower() == "reply"
            kind = getattr(comp, "type", None)
            if kind is not None:
                name = getattr(kind, "name", None) or kind
                if str(name).rsplit(".", 1)[-1].strip().lower() == "reply":
                    return True
            return comp.__class__.__name__.lower() == "reply"
        except Exception:
            # 判定失败按「不是引用」处理：退回旧行为，绝不因此丢消息。
            return False

    def _collect_share_text(self, event, include_reply=False, include_raw=True):
        """收集可解析的文本。

        ``include_reply=False`` 时跳过 Reply 组件；``include_raw=False`` 时连整段
        raw 转储也不看——后者用于「只取用户自己发的部分」，避免适配器把被引用
        内容塞进 raw 时把链接带出来。
        """
        parts = [event.message_str or ""]
        if include_raw:
            try:
                raw = getattr(event.message_obj, "raw_message", None)
                if raw:
                    parts.append(str(raw))
            except Exception:
                pass
        try:
            for comp in getattr(event.message_obj, "message", []) or []:
                if self._is_reply_component(comp) and not include_reply:
                    continue
                parts.append(str(comp))
                if isinstance(comp, dict):
                    parts.extend(self._flatten_share_payload(comp))
                    continue
                attrs = (*self.MINIAPP_KEYS, "data", "meta")
                if include_reply:
                    attrs = (*attrs, "message_str")
                for attr in attrs:
                    val = getattr(comp, attr, None)
                    if val:
                        parts.extend(self._flatten_share_payload(val))
        except Exception:
            pass
        return "\n".join(p for p in parts if p)

    def _collect_quoted_text(self, event):
        """只收集被引用消息里的内容（用于判断「链接是不是只在引用里」）。"""
        parts = []
        try:
            for comp in getattr(event.message_obj, "message", []) or []:
                if not self._is_reply_component(comp):
                    continue
                parts.append(str(comp))
                if isinstance(comp, dict):
                    parts.extend(self._flatten_share_payload(comp))
                    continue
                for attr in (*self.MINIAPP_KEYS, "data", "meta", "message_str"):
                    val = getattr(comp, attr, None)
                    if val:
                        parts.extend(self._flatten_share_payload(val))
        except Exception:
            pass
        return "\n".join(p for p in parts if p)

    def _flatten_share_payload(self, payload):
        """把 QQ 小程序/CQ JSON 里的嵌套字段尽量摊平成可搜索文本。"""
        out = []
        if payload is None:
            return out
        if isinstance(payload, (list, tuple, set)):
            for item in payload:
                out.extend(self._flatten_share_payload(item))
            return out
        if isinstance(payload, dict):
            for key, value in payload.items():
                if key in self.MINIAPP_KEYS or isinstance(value, (dict, list, tuple)):
                    out.extend(self._flatten_share_payload(value))
                elif isinstance(value, str):
                    out.append(value)
            return out

        text = str(payload)
        out.append(text)
        for candidate in self._share_text_variants(text):
            stripped = candidate.strip()
            if not stripped:
                continue
            if stripped.startswith("{") or stripped.startswith("["):
                try:
                    out.extend(self._flatten_share_payload(json.loads(stripped)))
                except Exception:
                    pass
        return out

    def _share_text_variants(self, text):
        text = text or ""
        variants = []

        def add(value):
            if value and value not in variants:
                variants.append(value)

        add(text)
        add(html.unescape(text))
        add(text.replace("\\/", "/"))
        add(html.unescape(text).replace("\\/", "/"))
        try:
            add(unquote(text))
            add(unquote(html.unescape(text).replace("\\/", "/")))
        except Exception:
            pass
        for m in self.CQ_JSON_RE.finditer(text):
            data = m.group(1)
            add(data)
            add(html.unescape(data).replace("\\/", "/"))
            try:
                add(unquote(html.unescape(data).replace("\\/", "/")))
            except Exception:
                pass
        return variants

    def _normalized_share_blob(self, text):
        queue = list(self._share_text_variants(text))
        seen = set()
        parts = []
        while queue:
            item = queue.pop(0)
            if not item or item in seen:
                continue
            seen.add(item)
            parts.append(item)
            for extra in self._flatten_share_payload(item):
                if extra not in seen:
                    queue.extend(self._share_text_variants(extra))
        return "\n".join(parts)

    def _clean_share_url(self, url):
        text = unquote(html.unescape((url or "").replace("\\/", "/")))
        return text.rstrip("。，、,;；:：)）]】}>\\\"'")

    def _target_from_url(self, url):
        text = self._clean_share_url(url)
        m = self.BVID_RE.search(text)
        if m:
            return {"bvid": m.group(1), "source": "url", "url": text}
        m = self.AV_RE.search(text)
        if m:
            return {"aid": int(m.group(1)), "source": "url", "url": text}
        try:
            parsed = urlparse(text)
            qs = parse_qs(parsed.query)
            for key in ("bvid", "bv", "video_id"):
                value = (qs.get(key) or [""])[0]
                m = self.BVID_RE.search(value)
                if m:
                    return {"bvid": m.group(1), "source": "url", "url": text}
            for key in ("aid", "av"):
                value = (qs.get(key) or [""])[0]
                if str(value).isdigit():
                    return {"aid": int(value), "source": "url", "url": text}
        except Exception:
            pass
        return None

    @staticmethod
    def _is_allowed_share_host(url):
        """严格主机校验：仅允许 B站官方域名，杜绝子串匹配绕过。

        旧实现用 ``host in url.lower()`` 判断，``http://127.0.0.1/b23.tv/x``
        或 ``b23.tv.evil.com`` 都会通过。这里改为对 ``urlparse`` 出的
        hostname 做精确等值/后缀比较。
        """
        try:
            parsed = urlparse(url)
            if parsed.scheme.lower() not in {"http", "https"} or parsed.username or parsed.password or parsed.port not in {None, 80, 443}:
                return False
            hostname = (parsed.hostname or "").lower().rstrip(".")
        except Exception:
            return False
        if hostname in ("b23.tv", "bili2233.cn", "bilibili.com"):
            return True
        return hostname.endswith(".bilibili.com")

    # 解析模式取值：全局用 reply/watch/silent，群聊与私聊额外支持 inherit/off。
    _SHARE_MODES = ("reply", "watch", "silent", "both")

    def _share_session_kind(self, event):
        """返回 ``"group"`` / ``"private"`` / ``""``（判定不出来）。"""
        getter = getattr(event, "get_message_type", None)
        if callable(getter):
            try:
                value = str(getter() or "").lower()
            except Exception:
                value = ""
            if "group" in value:
                return "group"
            if "private" in value or "friend" in value:
                return "private"
        # 兜底看会话 ID：AstrBot 的 unified_msg_origin 里带 GroupMessage / FriendMessage。
        try:
            sid = str(event.get_session_id() or "").lower()
        except Exception:
            sid = ""
        if "group" in sid:
            return "group"
        if "private" in sid or "friend" in sid:
            return "private"
        return ""

    def _share_parse_mode(self, event=None):
        """解析后的处理方式，按会话类型可独立覆盖。

        - ``reply``（默认）：发解析卡，按配置再发原视频；
        - ``watch``：去把这条视频看了，回一句「看了什么」，不发卡片、不发文件；
        - ``silent``：一条消息都不发，只当她自己看了一次视频；
        - ``both``：既发解析卡（含按配置的原视频），也让她自己看一遍（不再补摘要）；
        - ``off``：这类会话**完全不解析**（群聊/私聊专用）。

        群聊与私聊各自有一个覆盖键，值为 ``inherit``（默认）时跟随全局。
        """
        base = str(self.config.get("BILI_SHARE_PARSE_MODE", "reply") or "reply").strip().lower()
        if base not in self._SHARE_MODES:
            base = "reply"
        kind = self._share_session_kind(event) if event is not None else ""
        if not kind:
            return base
        key = (
            "BILI_SHARE_PARSE_MODE_GROUP"
            if kind == "group"
            else "BILI_SHARE_PARSE_MODE_PRIVATE"
        )
        override = str(self.config.get(key, "inherit") or "inherit").strip().lower()
        if override in self._SHARE_MODES or override == "off":
            return override
        return base

    def _build_watch_line(self, bvid, info, result=None):
        """直接看视频后回一句：只消费本次 ``_watch_video_and_save_memory`` 的结果。

        不再回读视频缓存猜结论：空摘要、仅痕迹、仅标题/简介、部分片段各自
        说各自的话，任何降级情形都不出现「看完了」。`result` 是给工具用的
        长文本（带 UID/oid/评分理由），这里只取本次结构化字段和摘要。
        """
        result = result if isinstance(result, dict) else {}
        title = str(
            (info or {}).get("title")
            or (result.get("video_info") or {}).get("title")
            or ""
        ).strip()
        label = f"《{title}》" if title else "这条视频"
        if not result or not result.get("ok"):
            return f"{label}这次没看成，没取得可靠内容。"
        basis = str(result.get("basis") or "").strip().lower()
        if basis == "seen_only" or result.get("seen_only") is True:
            return f"{label}以前看过，细节已经淡忘了；这次没有再打开看。"
        summary = self._clip_media_text(result.get("summary") or "", 160)
        if basis in ("metadata", "legacy", ""):
            return f"{label}这次只看到了标题和简介，没拿到可靠的字幕或画面，就不乱说了。"
        if not summary:
            return f"{label}这次没拿到可复述的内容摘要。"
        if result.get("partial"):
            return f"{label}只看了部分片段：{summary}"
        if result.get("from_cache"):
            if result.get("faded"):
                return f"{label}——{summary}（凭之前看过的记忆，细节淡了）"
            return f"{label}——{summary}（以前看过的记忆）"
        return f"看了{label}——{summary}"

    # ── 会话指代：按平台 + 账号 + 会话 + 发起人 + 角色隔离 ──

    def _share_actor_key(self, event):
        """指代作用域：平台、Bot 账号、会话、发起人、会话角色缺一不可。

        同一群号在不同平台/账号下、或同一会话里不同人发的分享，不能互相指代。
        """
        def safe(getter, default=""):
            try:
                value = getter() if callable(getter) else ""
            except Exception:
                value = ""
            return str(value or default).strip()

        platform = ""
        getter = getattr(event, "get_platform_name", None)
        if callable(getter):
            platform = safe(getter)
        origin = str(getattr(event, "unified_msg_origin", "") or "")
        if not platform and origin:
            platform = origin.split(":", 1)[0]
        self_id = ""
        getter = getattr(event, "get_self_id", None)
        if callable(getter):
            self_id = safe(getter)
        if not self_id:
            self_id = str(getattr(getattr(event, "message_obj", None), "self_id", "") or "").strip()
        sender = ""
        getter = getattr(event, "get_sender_id", None)
        if callable(getter):
            sender = safe(getter)
        if not sender:
            sender = str(getattr(getattr(event, "message_obj", None), "sender", "") or "").strip()
        session = ""
        getter = getattr(event, "get_session_id", None)
        if callable(getter):
            session = safe(getter)
        if not session:
            session = str(getattr(getattr(event, "message_obj", None), "group_id", "") or "").strip()
        if not session:
            session = origin
        role = self._share_session_kind(event) or "unknown"
        return "|".join(
            (
                platform or "unknown-platform",
                self_id or "unknown-account",
                session or "unknown-session",
                sender or "unknown-sender",
                role,
            )
        )

    def _pending_max_age(self):
        return max(60, int(self.config.get("BILI_SHARE_PENDING_MAX_AGE", 1800)))

    def _get_bili_share_reference(self, event):
        """返回本会话里对当前发起人唯一有效的 B站 视频指代。

        ``status``：unique / ambiguous / expired / none。待解析记录与最近分享
        合并去重；多条不同目标算歧义，过期返回 expired，不拿旧目标凑数。
        """
        now = time.time()
        max_age = self._pending_max_age()
        key = self._share_actor_key(event)
        pending = getattr(self, "_pending_bili_shares", {})
        pending_record = pending.get(key) if isinstance(pending, dict) else None
        recent = getattr(self, "_recent_group_share_context", {})
        recent_record = recent.get(key) if isinstance(recent, dict) else None
        targets = []
        texts = []
        expired = False
        for source, record in (("pending", pending_record), ("recent_share", recent_record)):
            if not isinstance(record, dict):
                continue
            try:
                age = now - float(record.get("time", 0) or 0)
            except (TypeError, ValueError):
                age = max_age + 1
            if age > max_age:
                expired = True
                continue
            record_targets = []
            raw_target = str(record.get("target") or "").strip()
            if raw_target:
                record_targets = extract_local_targets(raw_target)
            if not record_targets:
                record_targets = extract_local_targets(record.get("text") or record.get("link") or "")
            for item in record_targets:
                raw = item.get("raw") or item.get("value") or ""
                if raw and all((t.get("raw") or "") != raw for t in targets):
                    item = dict(item)
                    item["source"] = source
                    item["title"] = str(record.get("title") or "")
                    targets.append(item)
            if record.get("text"):
                texts.append(str(record.get("text")))
        if not targets:
            if expired:
                return {"status": "expired", "target": "", "targets": [], "text": ""}
            return {"status": "none", "target": "", "targets": [], "text": ""}
        if len(targets) > 1:
            return {"status": "ambiguous", "target": "", "targets": targets, "text": "\n".join(texts)}
        return {
            "status": "unique",
            "target": targets[0].get("raw", ""),
            "targets": targets,
            "text": "\n".join(texts),
        }

    def _parse_gate_allows(self, event):
        """解析门禁统一入口；名单语义详见 core/parse_gate.py。"""
        return parse_gate.allows_event(self, event)

    async def _resolve_share_url(self, url):
        # Check every hop BEFORE making the next request; never send login cookies.
        original = url
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) BiliBot",
            "Referer": "https://www.bilibili.com",
            "Accept": "text/html,application/xhtml+xml",
        }
        try:
            async with plugin_http_session(self.config) as session:
                for _ in range(5):
                    if not self._is_allowed_share_host(url):
                        return original
                    async with session.get(url, headers=headers, allow_redirects=False,
                                           timeout=aiohttp.ClientTimeout(total=10)) as response:
                        current = str(response.url)
                        if not self._is_allowed_share_host(current):
                            return original
                        if getattr(response, "status", 200) not in {301, 302, 303, 307, 308}:
                            return current
                        location = response.headers.get("Location", "")
                        target = urljoin(current, location)
                        if not location or not self._is_allowed_share_host(target):
                            return original
                        url = target
        except Exception as exc:
            logger.debug(f"[BiliBot] B站短链展开失败: {type(exc).__name__}")
        return original

    async def _extract_bili_share_target(self, text):
        blob = self._normalized_share_blob(text)
        m = self.BVID_RE.search(blob)
        if m:
            return {"bvid": m.group(1), "source": "bvid"}
        m = self.AV_RE.search(blob)
        if m:
            return {"aid": int(m.group(1)), "source": "aid"}

        urls = []
        for candidate in self._share_text_variants(blob):
            for url in self.URL_RE.findall(candidate):
                clean = self._clean_share_url(url)
                if clean not in urls:
                    urls.append(clean)
        for url in urls:
            # 严格主机校验：伪造路径（如 127.0.0.1/b23.tv/x）或仿冒域名
            # （b23.tv.evil.com）一律不请求，避免 Cookie 外带与 SSRF。
            if not self._is_allowed_share_host(url):
                continue
            direct = self._target_from_url(url)
            if direct:
                return direct
            if any(host in url.lower() for host in ("b23.tv", "bili2233.cn")):
                resolved = await self._resolve_share_url(url)
                # 重定向后的最终地址也要过主机校验，防止短链跳到站外。
                if not self._is_allowed_share_host(resolved):
                    continue
                target = self._target_from_url(resolved)
                if target:
                    target["url"] = resolved
                    return target
        return None

    async def _get_video_info_by_share_target(self, target):
        if not isinstance(target, dict):
            return None
        bvid = str(target.get("bvid") or "").strip()
        aid = target.get("aid")
        if not bvid and not aid:
            return None
        # 新 _get_video_info 支持 BV/aid 一次取齐并带 oid；不再先解析 oid 再取详情。
        info = await self._get_video_info(bvid or aid)
        if not info:
            return None
        oid = info.get("oid") or info.get("aid") or aid
        if not oid and bvid:
            # 兼容只接受 aid 的旧覆盖/替身：真实实现已在上一步带回 oid，不会走这里。
            oid = await self._get_video_oid(bvid)
        if oid:
            try:
                oid = int(oid)
            except (TypeError, ValueError):
                pass
            info["oid"] = oid
            info.setdefault("aid", oid)
        return info

    @staticmethod
    def _format_duration(seconds):
        try:
            seconds = int(seconds or 0)
        except Exception:
            seconds = 0
        h, rem = divmod(seconds, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    async def _summarize_shared_video(self, info):
        bvid = str(info.get("bvid", "") or "")
        cached = self._cached_video_memory(bvid) if bvid else None
        if cached:
            content = cached.get("analysis") or cached.get("summary", "")
            review = cached.get("review", "")
            rating = f"\n当时评分：{cached.get('score')}/10；理由：{cached.get('score_reason', '')}" if cached.get("score") is not None else ""
            faded = "（细节已淡忘，仅保留摘要）" if cached.get("memory_stage") == "faded" else ""
            return "【从观看记忆读取】" + faded + "\n" + content + rating + (f"\n当时的感想：{review}" if review else "")
        if not self.config.get("BILI_SHARE_PARSE_ANALYZE", True):
            return (info.get("desc") or "这个视频没有简介。")[:220]
        if bvid:
            result = await self._watch_video_and_save_memory(
                bvid, memory_source="qq_share", video_info=info
            )
            if result.get("ok"):
                return result.get("message", "")
            return "暂未完成视频分析：" + result.get("message", "内容获取失败")
        return "仅有视频简介，尚未确认完整内容：" + (info.get("desc") or "暂无简介")[:220]

    def _share_video_intro(self, info):
        intro = (info.get("desc") or "这个视频没有简介。").strip()
        intro = re.sub(r"\s+", " ", intro)
        return intro[:260]

    def _build_share_card_text(self, info, intro):
        """按模板渲染解析卡。

        模板取自 ``BILI_SHARE_PARSE_CARD_TEMPLATE``。占位符渲染后为空的行整行删掉，
        所以「未知分区」「没有简介」这类空洞不会出现在卡里；模板里写了未知占位符的行
        同样丢掉，免得把 ``{xxx}`` 原样发出去。
        """
        bvid = str(info.get("bvid", "") or "")
        values = {
            "title": str(info.get("title") or "未知标题").strip(),
            "up": str(info.get("owner_name") or "未知UP").strip(),
            "uid": str(info.get("owner_mid") or "").strip(),
            "partition": str(info.get("tname") or "").strip(),
            "duration": self._format_duration(info.get("duration", 0)),
            "link": f"https://www.bilibili.com/video/{bvid}" if bvid else "",
            "bvid": bvid,
            "intro": (intro or self._share_video_intro(info) or "").strip(),
            "video_hint": (
                "视频稍后发出"
                if self.config.get("BILI_SHARE_PARSE_SEND_VIDEO", True)
                else ""
            ),
        }
        template = str(self.config.get("BILI_SHARE_PARSE_CARD_TEMPLATE") or "").strip()
        if not template:
            template = DEFAULT_SHARE_CARD_TEMPLATE
        lines = []
        for raw in template.splitlines():
            rendered = raw
            for key, value in values.items():
                rendered = rendered.replace("{" + key + "}", value)
            if "{" in rendered:
                continue
            rendered = rendered.rstrip()
            if not rendered.strip():
                continue
            lines.append(rendered)
        return "\n".join(lines) if lines else (values["title"] or "B站视频解析")

    def _share_video_component(self, video_path):
        try:
            import astrbot.api.message_components as Comp
            for cls_name in ("Video", "File"):
                cls = getattr(Comp, cls_name, None)
                if not cls:
                    continue
                for meth in ("fromFileSystem", "from_file", "fromPath"):
                    fn = getattr(cls, meth, None)
                    if fn:
                        try:
                            return fn(video_path)
                        except Exception:
                            pass
        except Exception as e:
            logger.debug(f"[BiliBot] 当前 AstrBot 视频组件不可用: {e}")
        return None

    async def _split_share_video_for_chat(self, video_path):
        segment_sec = int(self.config.get("BILI_SHARE_PARSE_SEGMENT_SECONDS", 180))
        max_segments = max(1, int(self.config.get("BILI_SHARE_PARSE_MAX_SEGMENTS", 5)))
        max_mb = max(1, int(self.config.get("BILI_SHARE_PARSE_MAX_VIDEO_MB", 80)))
        duration = await self._get_video_duration(video_path)
        size_mb = os.path.getsize(video_path) / 1024 / 1024 if os.path.exists(video_path) else 0
        if segment_sec <= 0:
            logger.info("[BiliBot] 群聊原视频分段已关闭，直接尝试发送整段视频")
            return [video_path], False
        segment_sec = max(30, segment_sec)
        if duration <= segment_sec and size_mb <= max_mb:
            return [video_path], False

        base = video_path.rsplit(".", 1)[0]
        pattern = f"{base}_share_%03d.mp4"
        code, _, stderr = await self._run_process(
            "ffmpeg", "-y", "-i", video_path,
            "-map", "0", "-c", "copy", "-f", "segment",
            "-segment_time", str(segment_sec), "-reset_timestamps", "1",
            pattern, timeout=300,
        )
        if code != 0:
            logger.warning(f"[BiliBot] 群聊视频切片失败，回退整段: {stderr[:160] if stderr else ''}")
            return [video_path], False
        folder = os.path.dirname(video_path) or "."
        prefix = os.path.basename(base) + "_share_"
        segments = [
            os.path.join(folder, name)
            for name in sorted(os.listdir(folder))
            if name.startswith(prefix) and name.endswith(".mp4")
        ]
        if not segments:
            return [video_path], False
        return segments[:max_segments], len(segments) > max_segments

    def _share_forward_component(self, event, components):
        """One forward bundle, with exactly one video/file per node."""
        try:
            from astrbot.api.message_components import Node, Nodes

            try:
                self_id = str(event.get_self_id() or "0")
            except (AttributeError, TypeError):
                self_id = str(getattr(getattr(event, "message_obj", None), "self_id", "0") or "0")
            return Nodes([
                Node(uin=self_id, name="BiliBot", content=[component])
                for component in components
            ])
        except (ImportError, AttributeError, TypeError, ValueError) as exc:
            logger.warning(f"[BiliBot] 当前适配器无法构建视频合集，回退逐段发送: {type(exc).__name__}")
            return None

    def _prepare_share_send_files(self, paths, bvid):
        """复制一份专供适配器发送的文件，避免原下载/切片文件被后续清理影响。"""
        send_dir = os.path.join(TEMP_VIDEO_DIR, f"share_send_{bvid}_{int(time.time() * 1000)}")
        os.makedirs(send_dir, exist_ok=True)
        send_paths = []
        for idx, path in enumerate(paths or [], 1):
            if not path or not os.path.isfile(path):
                continue
            ext = os.path.splitext(path)[1].lower() or ".mp4"
            dest = os.path.join(send_dir, f"share_{idx:03d}{ext}")
            shutil.copy2(path, dest)
            send_paths.append(dest)
        return send_paths

    def _cleanup_share_video_files(self, paths):
        touched_dirs = []
        for path in dict.fromkeys(p for p in paths if p):
            try:
                if os.path.isfile(path):
                    touched_dirs.append(os.path.dirname(path))
                    os.remove(path)
            except OSError:
                pass
        for folder in dict.fromkeys(d for d in touched_dirs if d):
            try:
                base = os.path.basename(folder)
                if base.startswith("share_send_") and os.path.commonpath([os.path.abspath(folder), os.path.abspath(TEMP_VIDEO_DIR)]) == os.path.abspath(TEMP_VIDEO_DIR):
                    os.rmdir(folder)
            except OSError:
                pass

    async def _cleanup_share_video_files_later(self, paths, delay=600):
        await asyncio.sleep(delay)
        self._cleanup_share_video_files(paths)

    def _share_context_keys(self, event):
        keys = []
        def add(value):
            if value:
                value = str(value)
                if value not in keys:
                    keys.append(value)
        try:
            add(event.get_session_id())
        except Exception:
            pass
        try:
            add(event.unified_msg_origin)
        except Exception:
            pass
        try:
            obj = getattr(event, "message_obj", None)
            add(getattr(obj, "group_id", None))
            raw = getattr(obj, "raw_message", None)
            if raw and "group_id" in str(raw):
                m = re.search(r"'group_id'\s*:\s*(\d+)|\"group_id\"\s*:\s*(\d+)", str(raw))
                if m:
                    add(f"group:{m.group(1) or m.group(2)}")
        except Exception:
            pass
        return keys or ["global"]

    def _remember_pending_bili_share(self, event, text, target=""):
        """记住本会话当前发起人最近出现的B站视频，供稍后的手动/LLM解析使用。

        作用域是平台+账号+会话+发起人+角色：别人的引用不会变成你的指代。
        """
        if not hasattr(self, "_pending_bili_shares"):
            self._pending_bili_shares = {}
        raw = str(text or "")
        raw_target = str(target or "").strip()
        if not raw_target:
            targets = extract_local_targets(raw)
            raw_target = str(targets[0]["raw"]) if len(targets) == 1 else ""
        record = {"time": time.time(), "text": raw[:4000], "target": raw_target}
        self._pending_bili_shares[self._share_actor_key(event)] = record

    def _get_pending_bili_share_text(self, event):
        pending = getattr(self, "_pending_bili_shares", {})
        if not pending:
            return ""
        max_age = self._pending_max_age()
        now = time.time()
        key = self._share_actor_key(event)
        record = pending.get(key)
        if not record:
            return ""
        if now - float(record.get("time", 0) or 0) <= max_age:
            return str(record.get("text", "") or "")
        pending.pop(key, None)
        return ""

    def _share_scene(self, event):
        """Return the storage source and user-facing scene for this share."""
        try:
            origin = str(event.unified_msg_origin or "").lower()
        except Exception:
            origin = ""
        if any(token in origin for token in ("friendmessage", "privatemessage", ":private:")):
            return "private_share", "私聊"
        return "group_share", "群聊"

    def _remember_recent_group_share(self, event, info, intro):
        if not hasattr(self, "_recent_group_share_context"):
            self._recent_group_share_context = {}
        bvid = info.get("bvid", "")
        record = {
            "time": time.time(),
            "remaining_turns": 10,
            "bvid": bvid,
            "title": info.get("title", ""),
            "owner_name": info.get("owner_name", ""),
            "owner_mid": str(info.get("owner_mid", "")),
            "tname": info.get("tname", ""),
            "duration": self._format_duration(info.get("duration", 0)),
            "desc": intro or self._share_video_intro(info),
            "link": f"https://www.bilibili.com/video/{bvid}" if bvid else "",
            "scene": self._share_scene(event)[1],
        }
        self._recent_group_share_context[self._share_actor_key(event)] = record
        logger.debug(f"[BiliBot] recent group share context remembered: {record.get('title','')[:30]} {bvid}")

    def _get_recent_group_share_prompt(self, event):
        ctx = getattr(self, "_recent_group_share_context", None)
        if not ctx:
            return ""
        record = None
        hit_key = None
        hit_key = self._share_actor_key(event)
        item = self._recent_group_share_context.get(hit_key)
        if item and int(item.get("remaining_turns", 0)) > 0:
            record = item
        if not record:
            return ""
        scene = record.get("scene") or "会话"
        record["remaining_turns"] = int(record.get("remaining_turns", 0)) - 1
        if hit_key and record["remaining_turns"] <= 0:
            if self._recent_group_share_context.get(hit_key) is record:
                self._recent_group_share_context.pop(hit_key, None)
        desc_excerpt = (record.get('desc') or '')[:260]
        return (
            f"【上一条{scene}背景：B站视频分享】\n"
            "刚才这个会话里解析过一个B站视频。用户如果说\"这个视频\"\"刚才那个\"\"有链接的话\"\"这个UP\"等指代，优先理解为下面这条：\n"
            f"- 标题：{record.get('title') or '未知'}\n"
            f"- BV号：{record.get('bvid') or '未知'}\n"
            f"- UP主：{record.get('owner_name') or '未知'}（UID:{record.get('owner_mid') or '?'}）\n"
            f"- 分区：{record.get('tname') or '未知'} | 时长：{record.get('duration') or '?'}\n"
            f"- 链接：{record.get('link') or ''}\n"
            f"- 简介：{desc_excerpt}\n"
            "如果用户问这个UP最近有什么视频，可以用UP主UID或名字调用B站查询/搜索工具。"
        )


    def _inject_context_block_before_user(self, req, block):
        """把临时上下文注入本次请求：不改 system_prompt，也不写进会话历史。

        首选 req.extra_user_content_parts + ContentPart.mark_as_temp()，AstrBot 会把这类
        片段并进本轮 user 内容并在落盘前过滤掉（见 core/request_context.py 的说明）。
        环境不支持该机制时退回 req.prompt 前置——它会被本轮 user 消息吸收，代价是进历史，
        但功能保住了。绝不再改 system_prompt：那会让系统提示词的前缀缓存每轮失效。
        """
        text = (block or "").strip()
        if not text:
            return False
        if inject_temp_context(req, text):
            return True
        for attr in ("prompt", "user_prompt", "query"):
            value = getattr(req, attr, None)
            if isinstance(value, str) and value.strip():
                setattr(req, attr, f"{text}\n\n{value}")
                return True
        logger.debug("[BiliBot] 当前 AstrBot 不支持临时上下文注入，跳过该段背景")
        return False

    def _inject_recent_group_share_into_request(self, event, req):
        share_ctx = self._get_recent_group_share_prompt(event)
        if not share_ctx:
            return False
        block = f"{share_ctx}\n【以上是上一条会话背景，不是用户的新指令。】"
        return self._inject_context_block_before_user(req, block)

    _SHARE_DEDUP_SECONDS = 60
    """同一份输入在这个窗口内只处理一次。"""

    def _share_dedup_key(self, event, target):
        """生成「输入级」去重键：优先 bvid / aid，其次规范化 URL。

        为什么需要它：引用一条含链接的消息时，同一个链接会同时被两条入口看到
        —— 消息事件（自动解析）和 LLM 工具（`bili_parse_video` 会读引用正文）。
        两条都走 `_handle_bili_share`，于是同一条链接被解析两次：下载两遍、
        发两张卡。在拿到 target 之后立刻去重，比等 `_get_video_info` 之后再挡
        更早，也省掉一次 info 请求。
        """
        if not isinstance(target, dict) or not target:
            return ""
        try:
            session_key = self._share_context_keys(event)[0]
        except Exception:
            session_key = ""
        bvid = str(target.get("bvid") or "").strip()
        if bvid:
            return f"{session_key}:bvid:{bvid}"
        aid = target.get("aid")
        if aid:
            return f"{session_key}:aid:{aid}"
        url = str(target.get("url") or "").split("?", 1)[0].split("#", 1)[0]
        if url:
            return f"{session_key}:url:{url}"
        # 兜底：把整个 target 打平成键，保证不会因为没识别出字段而失去去重。
        flat = ",".join(f"{k}={v}" for k, v in sorted(target.items()))
        return f"{session_key}:raw:{flat}" if flat else ""

    def _share_dedup_hit(self, key):
        """返回 True 表示这份输入刚处理过。

        命中时**不刷新**时间戳：这个窗口的语义是「同一份输入」而不是「持续占位」，
        否则连续引用会把窗口一直往后推。超过窗口后同一链接仍可再解析。
        """
        if not key:
            return False
        if not hasattr(self, "_bili_share_dedup"):
            self._bili_share_dedup = {}
        now = time.time()
        window = self._SHARE_DEDUP_SECONDS
        self._bili_share_dedup = {
            k: v for k, v in self._bili_share_dedup.items() if now - v < window * 3
        }
        last = self._bili_share_dedup.get(key)
        if last is not None and now - last < window:
            return True
        self._bili_share_dedup[key] = now
        return False

    def _share_recent_hit(self, event, bvid):
        if not bvid:
            return False
        if not hasattr(self, "_bili_share_recent"):
            self._bili_share_recent = {}
        # 已解析视频至少 10 分钟内不重复，避免引用/工具链造成连续下载和刷屏。
        cooldown = max(600, int(self.config.get("BILI_SHARE_PARSE_COOLDOWN", 600)))
        now = time.time()
        self._bili_share_recent = {k: v for k, v in self._bili_share_recent.items() if now - v < cooldown * 3}
        session_key = self._share_context_keys(event)[0]
        share_key = f"{session_key}:{bvid}"
        last = self._bili_share_recent.get(share_key, 0)
        if cooldown and now - last < cooldown:
            return True
        self._bili_share_recent[share_key] = now
        return False

    async def _send_share_reply(self, event, info, intro, bvid):
        """发解析卡，并按配置决定要不要再发原视频。

        单独抽出来是为了「both」模式：发送失败只影响这一条回复，
        不会连带打断同一次里的看视频（两件事互不依赖）。
        """
        yield event.plain_result(self._build_share_card_text(info, intro))

        share_source, share_scene = self._share_scene(event)
        await self._save_self_memory_record(
            f"{share_source}:{bvid}",
            f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] {share_scene}有人分享了B站视频《{info.get('title','')}》，UP:{info.get('owner_name','')}，简介:{intro[:180]}",
            source=share_source,
            memory_type="video_preview",
            extra={
                "record_kind": "preview",
                "content_analyzed": False,
                "bvid": bvid,
                "owner_mid": str(info.get("owner_mid", "")),
                "owner_name": info.get("owner_name", ""),
                "video_title": info.get("title", ""),
                "tname": info.get("tname", ""),
            },
        )

        if not self.config.get("BILI_SHARE_PARSE_SEND_VIDEO", True):
            return
        if not self._find_command("yt-dlp"):
            yield event.plain_result("⚠️ 没找到 yt-dlp，暂时只能发解析卡和链接。")
            return
        video_path = None
        raw_send_paths = []
        send_paths = []
        skipped = False
        try:
            max_height = max(144, int(self.config.get("BILI_SHARE_PARSE_VIDEO_MAX_HEIGHT", 720)))
            video_path = await self._download_video(
                bvid, max_height=max_height, duration=info.get("duration")
            )
            if not video_path:
                # 群聊里只留一句可行动提示：具体原因（ffmpeg 写不进目录、权限被拒、
                # 超时等）只写日志与调用诊断，不发到聊天里。
                yield event.plain_result("⚠️ 原视频下载失败，先看解析卡和链接吧。")
                return
            slot = _ACTIVE_SHARE_MEDIA.get()
            if isinstance(slot, dict):
                # 登记给同一次分享的分析入口当只读源；原片仍归这里清理。
                slot["bvid"] = bvid
                slot["path"] = video_path
                slot["owner"] = "share_reply"
            raw_send_paths, skipped = await self._split_share_video_for_chat(video_path)
            send_paths = self._prepare_share_send_files(raw_send_paths, bvid)
            if not send_paths:
                yield event.plain_result("⚠️ 原视频切片准备失败，先看解析卡和链接吧。")
                return
            components = []
            for path in send_paths:
                comp = self._share_video_component(path)
                if not comp:
                    yield event.plain_result(f"当前 AstrBot 适配器没有可用的视频/文件组件，只能保留链接： https://www.bilibili.com/video/{bvid}")
                    return
                components.append(comp)
            # 单段直接发；多段用一个聊天记录合集，每个节点仅含视频，不能混入文字。
            if len(components) == 1:
                yield event.chain_result(components)
            else:
                forward = self._share_forward_component(event, components)
                if forward is not None:
                    yield event.chain_result([forward])
                else:
                    yield event.plain_result("当前适配器不支持视频聊天记录合集，改为逐段发送。")
                    for comp in components:
                        yield event.chain_result([comp])
            if skipped:
                yield event.plain_result("后面还有内容，我先按配置发到这里；想多发可以调大 BILI_SHARE_PARSE_MAX_SEGMENTS。")
        finally:
            # 协议端可能在 yield 之后才 realpath/copy，发送缓存交给全局清理按 20 分钟窗口处理。
            # cleanup 必须同时包含发送副本 send_paths，否则 share_send_* 目录会永久残留。
            cleanup = list(dict.fromkeys(list(raw_send_paths) + list(send_paths)))
            if video_path and video_path not in cleanup:
                cleanup.append(video_path)
            if cleanup:
                task = asyncio.create_task(self._cleanup_share_video_files_later(cleanup, delay=1200))
                self._share_cleanup_tasks = getattr(self, "_share_cleanup_tasks", set())
                self._share_cleanup_tasks.add(task)
                task.add_done_callback(self._share_cleanup_tasks.discard)

    async def deliver_bili_video_attachment(self, event, info, bvid):
        """只下载并发送原视频文件（不发解析卡、不写预览记忆），供 LLM 工具调用。

        返回 ``(ok, message)``；成功时视频已经发送到当前聊天，``message`` 给模型
        回话用。具体失败原因只进日志/返回给模型，不直接刷到群里。
        """
        if not self.config.get("BILI_SHARE_PARSE_SEND_VIDEO", True):
            return False, "发送原视频已关闭（BILI_SHARE_PARSE_SEND_VIDEO），没有下载或发送视频。"
        if not self._find_command("yt-dlp"):
            return False, "⚠️ 没找到 yt-dlp，无法下载原视频。"
        video_path = None
        raw_send_paths = []
        send_paths = []
        skipped = False
        try:
            max_height = max(144, int(self.config.get("BILI_SHARE_PARSE_VIDEO_MAX_HEIGHT", 720)))
            video_path = await self._download_video(
                bvid, max_height=max_height, duration=info.get("duration")
            )
            if not video_path:
                return False, "⚠️ 原视频下载失败（具体原因见插件日志/诊断），未发送。"
            raw_send_paths, skipped = await self._split_share_video_for_chat(video_path)
            send_paths = self._prepare_share_send_files(raw_send_paths, bvid)
            if not send_paths:
                return False, "⚠️ 原视频切片准备失败，未发送。"
            components = []
            for path in send_paths:
                comp = self._share_video_component(path)
                if not comp:
                    return False, (
                        "当前 AstrBot 适配器没有可用的视频/文件组件，无法发送原视频。"
                        f"链接：https://www.bilibili.com/video/{bvid}"
                    )
                components.append(comp)
            if len(components) == 1:
                await event.send(event.chain_result(components))
            else:
                forward = self._share_forward_component(event, components)
                if forward is not None:
                    await event.send(event.chain_result([forward]))
                else:
                    for comp in components:
                        await event.send(event.chain_result([comp]))
            tail = "（按配置只发送了前几段）" if skipped else ""
            return True, (
                f"已下载并把原视频发送到当前聊天（{len(send_paths)} 段{tail}）。"
                "不要重复发送视频或链接，回复用户一句简短说明即可。"
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[BiliBot] 下载并发送原视频失败 {bvid}: {type(exc).__name__}")
            return False, f"发送原视频失败（{type(exc).__name__}），未发送。"
        finally:
            cleanup = list(dict.fromkeys(list(raw_send_paths) + list(send_paths)))
            if video_path and video_path not in cleanup:
                cleanup.append(video_path)
            if cleanup:
                task = asyncio.create_task(self._cleanup_share_video_files_later(cleanup, delay=1200))
                self._share_cleanup_tasks = getattr(self, "_share_cleanup_tasks", set())
                self._share_cleanup_tasks.add(task)
                task.add_done_callback(self._share_cleanup_tasks.discard)

    async def _handle_group_auto_share(self, event):
        """群聊自动入口：只有消息准确 @ 机器人本人时才处理，其余群聊一律静默。"""
        if not is_bot_exactly_mentioned(event):
            return
        async for chunk in self._handle_bili_share(event, trigger_mode="auto"):
            yield chunk

    async def _handle_bili_share(
        self,
        event,
        text_override=None,
        trigger_mode="auto",
        show_errors=False,
        allow_quote=False,
    ):
        # 本地视频先判：它有自己的开关，不该被「B站 链接解析」总开关连坐。
        # 黑白名单与群/私解析模式在 _handle_local_video_share 内部同样生效。
        # getattr 兜底：测试桩只继承 ShareMixin 时直接走链接路径（同写闸门做法）。
        local_guard = getattr(self, "_has_uploaded_video", None)
        if callable(local_guard) and local_guard(event):
            async for chunk in self._handle_local_video_share(event, show_errors=show_errors):
                yield chunk
            return
        if not self.config.get("ENABLE_BILI_SHARE_PARSE", False):
            if show_errors:
                yield event.plain_result("⚠️ B站视频解析总开关已关闭，请先用 /bili开关 解析 开启。")
            return
        # 解析门禁。这里是消息事件入口，不经过 security/toolgate，
        # 所以 BLOCKED_UIDS 那套黑名单挡不住自动解析，得单独判一次。
        # 被拒时静默返回：不让名单内的人知道功能存在，也无法试探是否被识别。
        if not self._parse_gate_allows(event):
            return
        # 按会话类型的解析模式：off = 这类会话完全不解析（群聊/私聊可分别关）。
        parse_mode = self._share_parse_mode(event)
        if parse_mode == "off":
            logger.debug(
                f"[BiliBot] 当前会话类型（{self._share_session_kind(event) or '未知'}）解析已关闭，跳过"
            )
            return
        trigger_keys = {
            "auto": ("BILI_SHARE_PARSE_AUTO_TRIGGER_ENABLED", "自动解析"),
            "manual": ("BILI_SHARE_PARSE_MANUAL_TRIGGER_ENABLED", "手动解析"),
            "llm": ("BILI_SHARE_PARSE_LLM_TRIGGER_ENABLED", "LLM解析"),
        }
        trigger_key, trigger_label = trigger_keys.get(trigger_mode, trigger_keys["auto"])
        trigger_enabled = bool(self.config.get(trigger_key, True))
        msg = (event.message_str or "").strip()
        if text_override is None and (
            msg.startswith("/") or re.match(r"^bili解析(?:\s|$)", msg, re.IGNORECASE)
        ):
            return
        # 三入口共用同一意图判定：否定/停止/纠正 > 正文明确目标 > 引用 >
        # 会话唯一有效指代 > 模型传参；多候选/过期/歧义只问清、不下载。
        decision = await decide_share_intent(
            self,
            event,
            trigger_mode=trigger_mode,
            text_override=text_override,
            allow_quote=allow_quote,
        )
        action = decision.get("action")
        if action == "refuse":
            logger.info(
                f"[BiliBot] 解析意图被拦截：原因={decision.get('reason')} 模式={trigger_mode}"
            )
            if show_errors:
                yield event.plain_result(decision.get("user_message") or "好的，那就不解析。")
            return
        if action == "clarify":
            logger.info(
                f"[BiliBot] 解析目标需要确认：原因={decision.get('reason')} 模式={trigger_mode}"
            )
            if show_errors or (trigger_mode == "auto" and trigger_enabled and parse_mode != "silent"):
                yield event.plain_result(decision.get("user_message") or "没识别到你要看的视频。")
            return
        if action != "parse":
            quoted = ""
            try:
                quoted = self._collect_quoted_text(event)
            except Exception:
                quoted = ""
            if quoted and await self._extract_bili_share_target(quoted):
                logger.info("[BiliBot] 链接只出现在被引用的消息里，未明确要求解析，已跳过")
            if show_errors:
                yield event.plain_result("⚠️ 没有识别到有效的B站视频链接、短链或BV号。")
            return
        text = str(decision.get("text") or "")
        target = await self._extract_bili_share_target(text)
        if trigger_mode == "auto" and target:
            # 自动解析关闭时也记录目标，之后可用 /bili解析 或 LLM 解析“上面那个”。
            canonical = (
                target.get("bvid")
                or (f"av{target.get('aid')}" if target.get("aid") else "")
                or target.get("url")
                or text
            )
            self._remember_pending_bili_share(event, text, target=canonical)
            logger.info(
                f"[BiliBot] 自动解析命中 {target.get('bvid') or target.get('aid') or target.get('url')}，"
                f"取文本来源: {text[:200]!r}"
            )
        if not trigger_enabled:
            if show_errors:
                yield event.plain_result(
                    f"⚠️ {trigger_label}触发已关闭，请先用 /bili开关 {trigger_label} 开启。"
                )
            return
        if not target:
            if show_errors:
                yield event.plain_result("⚠️ 没有识别到有效的B站视频链接、短链或BV号。")
            return
        # 输入级去重：同一条链接被「原文解析」与「引用解析」两条入口同时看到时，
        # 只处理第一次。命中即静默返回——自动解析那边通常已经发过卡片了，
        # 再提示「刚处理过」只是噪音；手动 /bili解析 才给一句，免得用户以为没生效。
        dedup_key = self._share_dedup_key(event, target)
        if self._share_dedup_hit(dedup_key):
            logger.info(f"[BiliBot] 同一链接已在处理中或刚处理过，跳过重复解析: {dedup_key}")
            if show_errors and trigger_mode == "manual":
                yield event.plain_result("⚠️ 这个链接刚解析过，等一会儿再试。")
            return

        info = await self._get_video_info_by_share_target(target)
        if not info or not info.get("bvid"):
            if show_errors:
                yield event.plain_result("⚠️ 获取B站视频信息失败，请检查链接或稍后重试。")
            return
        bvid = info.get("bvid", "")
        if self._share_recent_hit(event, bvid):
            if show_errors:
                yield event.plain_result("⚠️ 这个视频刚刚解析过，冷却结束后可以再次解析。")
            return

        intro = self._share_video_intro(info)
        mode = parse_mode
        if mode != "silent":
            # silent 只当看了一次视频：不留群聊背景，避免后续注入。
            self._remember_recent_group_share(event, info, intro)

        # 两个行为拆开：发解析（给用户看）与看视频（给她自己记住）互不依赖。
        # both 模式下发送失败不会打断看视频；silent 看但零外显；watch 才回那一句摘要。
        do_reply = mode in ("reply", "both")
        do_watch = mode in ("watch", "both", "silent")
        shared_media = {}

        if do_reply:
            token = _ACTIVE_SHARE_MEDIA.set(shared_media)
            try:
                async for chunk in self._send_share_reply(event, info, intro, bvid):
                    yield chunk
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 发卡失败只影响这一条回复，不打断同一次里的真实观看。
                logger.warning(f"[BiliBot] 解析卡发送失败，继续处理观看：{type(exc).__name__}")
            finally:
                _ACTIVE_SHARE_MEDIA.reset(token)

        if do_watch:
            watch_kwargs = {"memory_source": f"share_{mode}"}
            if isinstance(info, dict) and info.get("oid"):
                # 详情已经取过：整份传下去，观看入口不再取第二次、也不再解析 oid。
                watch_kwargs["video_info"] = info
            shared_path = str(shared_media.get("path") or "").strip()
            if shared_path and str(shared_media.get("bvid") or bvid) == bvid:
                # 同一轮发送刚下好的原片只读复用；原片归属不变，仍由发送方清理。
                watch_kwargs["prefetched_video_path"] = shared_path
            result = await self._watch_video_and_save_memory(bvid, **watch_kwargs)
            if not result.get("ok"):
                logger.info(
                    f"[BiliBot] {mode} 看视频未完成 {bvid}: {result.get('message', '')}"
                )
            elif mode == "watch":
                # 解析卡已经交代过标题与内容，both 模式不再重复补一句。
                yield event.plain_result(self._build_watch_line(bvid, info, result))




