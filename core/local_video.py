"""用户直接发来的视频文件：当一次看视频处理（T194）。

和链接解析是两条独立的路：

- 链接走 ``core/share.py`` 的 ``_handle_bili_share``，最终落到 B站 API；
- 这里处理消息里带的视频/文件组件，落成本地路径后直接进分析链路。
  ``core/video.py`` 在 ``_media_path`` 存在时会跳过下载，也跳过字幕/热评/章节/
  弹幕那些 B站 专属抓取，所以整条路一个 B站 请求都不发。

几件框架不兜、必须自己兜的事：

- ``Video.convert_to_file_path()`` 对 ``file://`` 输入**不校验存在性**就直接返回
  解码路径；NapCat 存在「文件还没就绪」的竞态，而框架只在 Record 那条路上加了
  ``retry = 5``，视频这条没有。所以这里自己 stat + 短重试。
- 组件上没有体积字段（``Video`` 的多余键会被 pydantic 丢弃），体积只能落地后判。
  代价是超限时仍然先下载了一次。
- 派生物（切片、帧、``_compressed``）都写在源文件旁边，而源文件在 AstrBot 的
  temp 目录里，插件的 ``_cleanup_temp_files`` 够不着。所以先把文件收进
  ``TEMP_VIDEO_DIR``（同卷硬链接，零拷贝），之后的清理都归既有逻辑管。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil

from .config import TEMP_VIDEO_DIR
from .safe_logger import logger

#: 落地重试次数与间隔：NapCat 可能在消息事件派发时还没把文件写完整。
_RESOLVE_RETRIES = 2
_RESOLVE_RETRY_DELAY = 0.3

#: 认作视频的扩展名。``File`` 组件只有名字可判，只能靠这个。
_VIDEO_SUFFIXES = (
    ".mp4", ".mov", ".m4v", ".flv", ".mkv", ".webm",
    ".avi", ".ts", ".3gp", ".wmv", ".mpg", ".mpeg",
)

#: 失败时给聊天的那一句。具体原因只进日志（既有约定）。
_LOCAL_VIDEO_FAIL_LINE = "这个视频我这边看不了，换个格式或者短一点的试试。"


class _RawVideoRef:
    """``raw_message`` 里 video/file 段的轻量替身，字段名与 ``Comp.Video`` 对齐。

    只用于「组件层没拿到、但原始报文里有」的兜底。它没有 ``convert_to_file_path``，
    所以只能认已经是本地路径的情况——需要走 URL 下载时只能由组件那条路负责。
    """

    __slots__ = ("file", "url", "path", "name")

    def __init__(self, data):
        payload = data if isinstance(data, dict) else {}
        self.file = str(payload.get("file") or "")
        self.url = str(payload.get("url") or "")
        self.path = str(payload.get("path") or "")
        self.name = str(payload.get("name") or payload.get("file_name") or "")

    def __repr__(self):
        return f"_RawVideoRef(name={self.name!r}, file={self.file!r})"


class LocalVideoMixin:
    # ── 识别 ──
    @staticmethod
    def _local_component_kind(comp):
        """按类名判组件种类。用类名而不是 isinstance，测试桩才不需要真组件。"""
        name = comp.__class__.__name__.lower()
        if name == "video":
            return "video"
        if name == "file":
            return "file"
        return ""

    @staticmethod
    def _looks_like_video_name(name):
        text = str(name or "").strip().lower()
        if not text:
            return False
        return text.endswith(_VIDEO_SUFFIXES)

    def _iter_message_components(self, event):
        getter = getattr(event, "get_messages", None)
        if callable(getter):
            try:
                return list(getter() or [])
            except Exception:
                return []
        obj = getattr(event, "message_obj", None)
        return list(getattr(obj, "message", []) or [])

    @staticmethod
    def _raw_message_segments(event):
        obj = getattr(event, "message_obj", None)
        raw = getattr(obj, "raw_message", None)
        segments = getattr(raw, "message", None)
        if segments is None and isinstance(raw, dict):
            segments = raw.get("message")
        return segments if isinstance(segments, list) else []

    def _uploaded_video_component(self, event):
        """找这条消息里的视频：先看组件链，再兜原始报文。"""
        for comp in self._iter_message_components(event):
            kind = self._local_component_kind(comp)
            if kind == "video":
                return comp
            if kind == "file" and self._looks_like_video_name(getattr(comp, "name", "")):
                return comp
        for seg in self._raw_message_segments(event):
            if not isinstance(seg, dict):
                continue
            seg_type = str(seg.get("type") or "").lower()
            if seg_type == "video":
                return _RawVideoRef(seg.get("data"))
            if seg_type == "file":
                ref = _RawVideoRef(seg.get("data"))
                if self._looks_like_video_name(ref.name):
                    return ref
        return None

    def _has_uploaded_video(self, event):
        return self._uploaded_video_component(event) is not None

    # ── 落地 ──
    @staticmethod
    def _strip_file_uri(value):
        text = str(value or "").strip()
        if not text.startswith("file://"):
            return text
        try:
            from urllib.parse import unquote, urlparse

            path = unquote(urlparse(text).path)
        except Exception:
            return ""
        # Windows 的 file:///C:/x 解出来是 /C:/x
        if os.name == "nt" and len(path) > 2 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        return path

    def _raw_ref_to_local(self, ref):
        """替身对象只能认已经在本机的文件。"""
        for candidate in (ref.path, ref.file, ref.url):
            path = self._strip_file_uri(candidate)
            if not path:
                continue
            try:
                if os.path.isfile(path):
                    return os.path.abspath(path)
            except OSError:
                continue
        return ""

    async def _resolve_uploaded_video(self, comp):
        """把组件换成可读的本地绝对路径。"""
        converter = getattr(comp, "convert_to_file_path", None)
        getter = getattr(comp, "get_file", None)
        for attempt in range(_RESOLVE_RETRIES + 1):
            path = ""
            try:
                if callable(converter):
                    path = await converter()
                elif callable(getter):
                    path = await getter()
            except Exception as exc:
                logger.info(f"[BiliBot] 本地视频落地失败（第{attempt + 1}次）: {exc}")
                path = ""
            path = str(path or "").strip()
            if path and os.path.isfile(path):
                return path
            if attempt < _RESOLVE_RETRIES:
                await asyncio.sleep(_RESOLVE_RETRY_DELAY)
        return ""

    @staticmethod
    def _local_video_key(path, size):
        """去重键：体积 + 前 1 MB 摘要。不做全文件哈希，百 MB 文件不值得。"""
        head = b""
        try:
            with open(path, "rb") as handle:
                head = handle.read(1024 * 1024)
        except OSError:
            head = b""
        digest = hashlib.sha1(head + str(int(size or 0)).encode()).hexdigest()
        return digest[:16]

    async def _adopt_uploaded_video(self, path, key):
        """把文件收进插件自己的 temp 根，让派生物跟着既有清理逻辑走。"""
        suffix = os.path.splitext(path)[1].lower() or ".mp4"
        target = os.path.join(TEMP_VIDEO_DIR, f"upload_{key}{suffix}")
        try:
            os.makedirs(TEMP_VIDEO_DIR, exist_ok=True)
            if os.path.isfile(target):
                return target
            try:
                os.link(path, target)  # 同卷硬链接：零拷贝，且被删也不影响原件
            except OSError:
                shutil.copyfile(path, target)
            return target if os.path.isfile(target) else ""
        except Exception as exc:
            logger.warning(f"[BiliBot] 收编本地视频失败: {exc}")
            return ""

    # ── 闸门 ──
    def _local_video_int(self, key, default):
        try:
            value = int(self.config.get(key, default))
        except (TypeError, ValueError):
            return int(default)
        return max(0, value)

    # ── 回话 ──
    @staticmethod
    def _build_local_watch_line(title, summary):
        """只回一句：标题 + 一句内容摘要，不带任何标识字段。"""
        name = str(title or "").strip() or "这个视频"
        body = str(summary or "").strip()
        if not body:
            return f"看完了《{name}》"
        return f"看完了《{name}》——{body}"

    # ── 主流程 ──
    async def watch_local_video(self, media_path, *, title="", duration=0.0, local_key="", memory_source="local_upload"):
        """分析一个本地视频并写进记忆。返回 ``{"ok": bool, ...}``。"""
        analysis_info = {
            "_local_key": str(local_key or ""),
            "bvid": "",
            "title": str(title or os.path.basename(media_path) or "视频"),
            "desc": "",
            "up_name": "",
            "up_mid": "",
            "tname": "",
            "duration": float(duration or 0.0),
            "pic": "",
            "cid": 0,
            "oid": 0,
            # 这两个键是本地视频的全部接线点：_media_path 让 video.py 跳过下载
            # 与所有 B站 抓取；_depth_source 让档位走「本地视频」那一档。
            "_media_path": media_path,
            "_depth_source": "local",
        }
        from .analysis_depth import resolve as resolve_analysis_depth

        if resolve_analysis_depth(self._depth_config(analysis_info))["visual_policy"] == "never":
            logger.info("[BiliBot] 本地视频档位是「只看字幕」，本地视频没有字幕可看，跳过")
            return {"ok": False, "message": "当前档位不看画面，本地视频没有字幕可看"}
        try:
            description = self._clip_media_text(
                await self._analyze_video_with_vision(analysis_info), 1600
            )
        except Exception as exc:
            logger.warning(f"[BiliBot] 本地视频分析失败: {exc}")
            return {"ok": False, "message": "分析失败"}
        basis = str(analysis_info.get("analysis_basis") or "")
        if basis in {"metadata", "seen_only"} or not description:
            logger.info(f"[BiliBot] 本地视频未取得可靠画面内容（basis={basis or '空'}）")
            return {"ok": False, "message": "未取得可靠画面内容"}
        summary = self._clip_media_text(description, 160)

        evaluation = None
        try:
            # _evaluate_video_inner 只读 WATCH_LOG_FILE、不写台账，所以这里安全。
            evaluation = await self._evaluate_video(analysis_info, description)
        except Exception as exc:
            logger.debug(f"[BiliBot] 本地视频评价失败（不影响记忆）: {exc}")

        await self._save_local_video_memory(
            analysis_info, description, evaluation, memory_source=memory_source
        )
        return {
            "ok": True,
            "summary": summary,
            "message": description,
            "evaluation": evaluation or {},
            "title": analysis_info["title"],
        }

    async def _save_local_video_memory(self, analysis_info, description, evaluation, *, memory_source="local_upload"):
        """只写统一记忆 + 自我时间线：不写 VIDEO_MEMORY_FILE、不写 watch_log。

        本地视频没有 bvid / UP主 / 链接，塞进视频缓存会让「看过的视频」列表和
        缓存统计一起变脏；watch_log 是「B站 刷视频」的台账，虚拟 id 会污染每日计数。
        """
        if not self.config.get("ENABLE_VIDEO_LONG_TERM_MEMORY", True):
            return
        try:
            evaluation = evaluation or {}
            title = str(analysis_info.get("title") or "视频")
            score = evaluation.get("score")
            mood = str(evaluation.get("mood") or "")
            review = self._clip_media_text(evaluation.get("review", "") or "", 120)
            score_reason = self._clip_media_text(evaluation.get("score_reason", "") or "", 80)
            text = f"我看了主人发给我的一个视频文件《{title}》。内容：{description[:220]}"
            if score is not None:
                text += f" 我给的评分：{score}/10"
            if review:
                text += f" 感想：{review}"
            await self._save_self_memory_record(
                f"{memory_source}:{analysis_info.get('_local_key') or title}",
                self._clip_media_text(text, 520),
                memory_type="video",
                extra={
                    "bvid": "",
                    "video_title": title,
                    "source": "local_upload",
                    "score": score,
                    "score_reason": score_reason,
                    "mood": mood,
                    "review": review,
                    "analysis_basis": analysis_info.get("analysis_basis", ""),
                    "content_analyzed": True,
                    "frame_stats": analysis_info.get("_frame_stats") or {},
                    "timeline": self._clip_media_text(analysis_info.get("_timeline", "") or "", 600),
                },
            )
        except Exception as exc:
            logger.warning(f"[BiliBot] 本地视频写入记忆失败: {exc}")

    async def _handle_local_video_share(self, event, show_errors=False):
        """``_handle_bili_share`` 的本地视频支路。只在有视频组件时才被调用。"""
        if not self.config.get("BILI_LOCAL_VIDEO_ENABLE", False):
            return
        # 门禁与群/私解析模式同样生效：这条路径也是「用解析功能」。
        if not self._parse_gate_allows(event):
            return
        mode = self._share_parse_mode(event)
        if mode == "off":
            return
        verbose = mode != "silent"

        comp = self._uploaded_video_component(event)
        if comp is None:
            return
        if isinstance(comp, _RawVideoRef):
            path = self._raw_ref_to_local(comp)
        else:
            path = await self._resolve_uploaded_video(comp)
        if not path:
            logger.info("[BiliBot] 本地视频拿不到可读文件，跳过")
            if verbose:
                yield event.plain_result(_LOCAL_VIDEO_FAIL_LINE)
            return

        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        key = self._local_video_key(path, size)
        if self._share_dedup_hit(f"local:{key}"):
            logger.info(f"[BiliBot] 同一个本地视频刚处理过，跳过: {key}")
            return

        max_mb = self._local_video_int("BILI_LOCAL_VIDEO_MAX_MB", 100)
        if size and max_mb and size > max_mb * 1024 * 1024:
            logger.info(
                f"[BiliBot] 本地视频超过体积上限，跳过: {size} 字节 > {max_mb}MB"
            )
            if verbose:
                yield event.plain_result(_LOCAL_VIDEO_FAIL_LINE)
            return

        adopted = await self._adopt_uploaded_video(path, key)
        if not adopted:
            logger.info("[BiliBot] 本地视频收编失败（无法创建可清理的工作副本）")
            if verbose:
                yield event.plain_result(_LOCAL_VIDEO_FAIL_LINE)
            return

        duration = 0.0
        try:
            duration = float(await self._get_video_duration(adopted) or 0.0)
        except Exception:
            duration = 0.0
        max_minutes = self._local_video_int("BILI_LOCAL_VIDEO_MAX_MINUTES", 30)
        if duration and max_minutes and duration > max_minutes * 60:
            logger.info(
                f"[BiliBot] 本地视频超过时长上限，跳过: {duration:.0f} 秒 > {max_minutes} 分钟"
            )
            self._cleanup_local_media(adopted)
            if verbose:
                yield event.plain_result(_LOCAL_VIDEO_FAIL_LINE)
            return

        title = self._local_video_title(comp, adopted)
        logger.info(f"[BiliBot] 🎬 开始看主人发来的视频文件《{title}》（{duration:.0f} 秒）")
        try:
            result = await self.watch_local_video(
                adopted, title=title, duration=duration, local_key=key
            )
        finally:
            self._cleanup_local_media(adopted)

        if not result.get("ok"):
            logger.info(f"[BiliBot] 本地视频看视频未完成: {result.get('message', '')}")
            if verbose:
                yield event.plain_result(_LOCAL_VIDEO_FAIL_LINE)
            return
        if verbose:
            yield event.plain_result(
                self._build_local_watch_line(title, result.get("summary", ""))
            )

    @staticmethod
    def _local_video_title(comp, adopted):
        name = str(getattr(comp, "name", "") or "").strip()
        if not name:
            name = os.path.basename(adopted or "")
        return os.path.splitext(name)[0] or "视频"

    def _cleanup_local_media(self, path):
        """删掉我们自己的工作副本、压缩件与残留切片。

        原 AstrBot temp 里的原件不碰——那不是我创建的，框架有自己的回收。
        硬链接意味着删掉这里的名字不影响原件。
        """
        if not path:
            return
        stem = str(path).rsplit(".", 1)[0]
        for candidate in (
            path,
            f"{stem}_compressed.mp4",
        ):
            try:
                if os.path.isfile(candidate):
                    os.remove(candidate)
            except OSError:
                pass
        # 切片与帧目录由既有清理器按同一前缀处理
        try:
            self._cleanup_video_artifacts(path)
        except Exception:
            pass
        try:
            base = os.path.basename(stem)
            if base.startswith("upload_"):
                for name in os.listdir(TEMP_VIDEO_DIR):
                    if name.startswith(base) and "_seg" in name:
                        try:
                            os.remove(os.path.join(TEMP_VIDEO_DIR, name))
                        except OSError:
                            pass
        except OSError:
            pass
