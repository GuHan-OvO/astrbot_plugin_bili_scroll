"""BiliBot LLM 工具定义（FunctionTool 模式）。
工具返回的字符串会回到 LLM，由 LLM 用人设风格重新生成回复。
"""
from datetime import datetime
import asyncio
import hashlib
import random
import time
from pydantic import Field
from pydantic.dataclasses import dataclass
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.agent.run_context import ContextWrapper
from .safe_logger import logger
from .config import USER_PROFILE_FILE, AFFECTION_FILE, LEVEL_NAMES, DATA_DIR
from .runtime import ActionRequest, EventPriority

# AstrBot 给每次工具调用限时（默认 120 秒，见 astrbot/core/agent/run_context.py），
# 而一次看视频要下载 + 切片 + 多模态分析，长视频必然超过；超时是把整条协程取消，
# 下载白做、记忆也不写。所以先同步等一小会儿，没看完就把任务留在后台继续跑完。
WATCH_INLINE_WAIT = 30
WATCH_MAX_JOBS = 3
WATCH_PENDING_MESSAGE = (
    "[还在看] 这个视频比较长，已转到后台继续，看完会写入视频记忆并在原会话回一句话。"
    "现在还不知道视频内容，不要编造；告诉对方你正在看、看完会说一声就好，不要重复调用这个工具。"
)


def _gate_is_strict(plugin) -> bool:
    """安全层是否处于 strict 模式：strict 下 BILI_WRITE_TOOL_PERMISSION 的 anyone/follow_host 不能跳过闸门（R9-5）。"""
    gate = getattr(getattr(plugin, "layered_runtime", None), "tool_gate", None)
    checker = getattr(gate, "_enforcement_mode", None)
    if not callable(checker):
        return False
    try:
        return checker() == "strict"
    except Exception:
        return False


def _caller_from_event(event, plugin=None):
    """把宿主事件折成 Caller；拿不到事件时返回 None。

    None 在 _authorize_write_tool 里表示「不改既有判定」（不是放行）——只有管理员校验已通过、
    且事件确实存在时才会走到那一层，所以 None 分支实际不可达（R9-3 记录）。
    """
    if event is None:
        return None
    from .security.identity import Caller, Role
    from .security.scopes import Scope

    try:
        admin = bool(event.is_admin())
    except Exception:
        admin = False
    if not admin and plugin is not None:
        try:
            ids = plugin.config.get("ADMIN_QQ_IDS", []) or []
            if isinstance(ids, str):
                ids = [x.strip() for x in ids.replace("，", ",").split(",") if x.strip()]
            sender = str(event.get_sender_id() or "")
            if sender and sender in {str(x).strip() for x in ids}:
                admin = True
        except Exception:
            pass
    try:
        kind = str(event.get_message_type() or "").lower()
    except Exception:
        kind = ""
    if "group" in kind:
        scope = Scope.QQ_GROUP
    elif "friend" in kind or "private" in kind:
        scope = Scope.QQ_PRIVATE
    else:
        # 读不到消息类型（异常/None/OtherMessage）时归到最严的通道（R9-4）
        scope = Scope.COMMENT
    try:
        actor = str(event.get_sender_id() or "")
    except Exception:
        actor = ""
    return Caller(actor_id=actor, role=Role.ADMIN if admin else Role.STRANGER, scope=scope)


def _authorize_write_tool(plugin, context, tool_name):
    """按调用者问一次 ToolGate。拿不到 gate / spec / caller 时返回 None（保持既有判定）。"""
    layered = getattr(plugin, "layered_runtime", None)
    gate = getattr(layered, "tool_gate", None)
    if gate is None or not tool_name:
        return None
    spec = gate.get(tool_name)
    if spec is None:
        return None
    try:
        event = context.context.event
    except AttributeError:
        event = None
    caller = _caller_from_event(event, plugin)
    if caller is None:
        return None
    decision = gate.authorize(spec, caller)
    if not decision.allowed:
        # 被安全层拒绝时补一条审计（R9-7：此前全仓没有调用 gate.audit）
        try:
            asyncio.get_running_loop().create_task(
                gate.audit(
                    kind="tool_denied", caller=caller, tool=tool_name,
                    decision="denied", detail=decision.reason,
                )
            )
        except Exception:
            pass
    return decision


def create_tools(plugin):
    """创建所有工具实例，通过闭包捕获 plugin 引用。"""

    # Bot 自身身份信息，供工具描述和调用使用
    bot_uid = plugin.config.get("DEDE_USER_ID", "未知")
    owner_uid = plugin.config.get("OWNER_MID", "未知")
    owner_name = plugin.config.get("OWNER_NAME", "未知")
    private_share_last_sent = {}
    private_share_lock = asyncio.Lock()
    # 后台看视频任务：同一个 BV 只跑一份，最多同时挂 3 个。
    plugin._tool_watch_jobs = {}
    plugin._tool_watch_followup_tasks = set()
    watch_followups = {}

    def _watch_followup_text(message, failed):
        """把工具结果整理成一句能直接发进会话的话。"""
        if failed:
            text = str(message or "").strip()
            return f"没看成：\n{text}" if text else "刚才那个视频没看完（分析流程出错），下次再试。"
        text = str(message or "").strip()
        cut = text.find("（如需互动")
        if cut > 0:
            text = text[:cut].strip()
        if not text:
            return "刚才那个视频看完了，内容已经写进记忆。"
        return f"看完啦：\n{text}"

    async def _send_watch_followup(umo, message, *, failed):
        try:
            from astrbot.api.event import MessageChain
            await plugin.context.send_message(
                umo, MessageChain().message(_watch_followup_text(message, failed))
            )
        except Exception as exc:
            logger.warning(f"[BiliBot] 后台看视频结果发送失败: {exc}")

    def _finish_watch_job(key, task):
        plugin._tool_watch_jobs.pop(key, None)
        waiting = watch_followups.pop(key, {})
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.warning(f"[BiliBot] 工具后台看视频失败({key}): {error}")
        message = ""
        failed = error is not None
        if error is None:
            value = task.result()
            if isinstance(value, dict):
                message = str(value.get("message") or "")
                basis = str(value.get("basis") or "").strip().lower()
                # 只有真正取得字幕/画面内容才算看成；仅痕迹/仅简介/无标签旧摘要不称看完。
                if not value.get("ok") or value.get("seen_only") or basis in {"seen_only", "metadata", "legacy"}:
                    failed = True
            else:
                message = str(value or "")
        for umo in waiting:
            followup = asyncio.create_task(
                _send_watch_followup(umo, message, failed=failed)
            )
            plugin._tool_watch_followup_tasks.add(followup)
            followup.add_done_callback(plugin._tool_watch_followup_tasks.discard)

    async def _run_watch_job(key, start_job, event):
        """同一个视频只跑一份：模型重复调用时等已有任务，不重新下载。"""
        task = plugin._tool_watch_jobs.get(key)
        if task is None:
            if len(plugin._tool_watch_jobs) >= WATCH_MAX_JOBS:
                return "⚠️ 手头还有几个视频没看完，先不接新的，晚点再试。"
            task = asyncio.create_task(start_job())
            plugin._tool_watch_jobs[key] = task
            task.add_done_callback(lambda done: _finish_watch_job(key, done))
        # asyncio.wait 超时或被取消都不会取消 task：工具调用结束后它照常跑完。
        await asyncio.wait({task}, timeout=WATCH_INLINE_WAIT)
        if not task.done():
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if umo:
                watch_followups.setdefault(key, {})[umo] = True
            return WATCH_PENDING_MESSAGE
        if task.cancelled():
            return "⚠️ 看视频被中断了。"
        value = task.result()
        if isinstance(value, dict):
            return str(value.get("message") or "")
        return value

    async def _watch_video_message(bvid, *, force_rewatch=False):
        # 返回结构化结果：后台跟进通知要靠 ok/basis 判断有没有真的看成（M1/M2）。
        return await _watch_video_for_tool(bvid, force_rewatch=force_rewatch)

    async def execute_write_action(key, kind, target_id, handler, *, metadata=None):
        """Put every LLM-triggered Bilibili write through the shared queue."""

        return await plugin.event_runtime.execute(
            ActionRequest(
                key=str(key),
                kind=str(kind),
                event_key="bilibili:tool:write",
                target_id=str(target_id),
                priority=EventPriority.DIRECT_MENTION,
                metadata={"tool_action": True, **dict(metadata or {})},
            ),
            handler,
        )

    def short_digest(value):
        return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:16]

    def write_failure(action_label, outcome, sink):
        """把写操作失败原因整理成一句可行动的话回给 LLM。

        优先级：B站 返回的 code 提示 > 运行期异常原因 > 通用兜底。原实现只回
        「失败」两个字，用户无法判断是 Cookie 过期、风控还是评论区关闭。
        结果未知（请求可能已到达平台）时明确说未知：不自动重试、不当作失败重发。
        """
        hint = str((sink or {}).get("hint") or "").strip()
        if not hint:
            reason = str(getattr(outcome, "reason", "") or "").strip()
            if reason and reason != "handler_returned_unsuccessful":
                hint = reason
        if str(getattr(outcome, "state", "") or "") == "unknown":
            detail = f"（{hint}）" if hint else ""
            return (
                f"{action_label}结果未知{detail}：请求可能已到达B站，不会自动重试，"
                "请先到B站确认是否已生效，不要当成失败重复操作。"
            )
        return f"{action_label}失败：{hint}" if hint else f"{action_label}失败（详情见日志）。"

    def _write_permission_denied(context, tool_name: str = "") -> str | None:
        """写操作调用者校验：返回 None 放行，否则返回给模型的拒绝文案。

        策略由 ``BILI_WRITE_TOOL_PERMISSION`` 决定：

        - ``admin_only``（默认）：插件自己判 ``event.is_admin()``；
        - ``follow_host``：不自查，交给 AstrBot 的 tool_permissions（面板可配成 admin）；
        - ``anyone``：不限制。

        拿不到会话（后台任务、测试）时按拒绝处理——写操作宁可不做，也不静默放开。
        """
        mode = str(
            plugin.config.get("BILI_WRITE_TOOL_PERMISSION", "admin_only") or ""
        ).strip().lower()
        if mode in ("anyone", "follow_host") and not _gate_is_strict(plugin):
            return None
        try:
            event = context.context.event
        except AttributeError:
            event = None
        if event is not None:
            try:
                if bool(event.is_admin()):
                    decision = _authorize_write_tool(plugin, context, tool_name)
                    if decision is not None and not decision.allowed:
                        # legacy 下 authorize 恒放行，只有 strict 会走到这里
                        return decision.reason or "这个操作没有被安全层允许。"
                    return None
            except Exception:
                pass
        return "这个操作只能由管理员发起。"

    # ── 记忆类工具 ──

    @dataclass
    class RecallUserTool(FunctionTool[AstrAgentContext]):
        name: str = "recall_user"
        description: str = f"Look up a Bilibili user's profile, impression and affection. Your UID={bot_uid}, owner={owner_name}(UID:{owner_uid}). Call once per user per conversation."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "UID or username keyword"},
            },
            "required": ["user_id"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            user_id = str(kwargs.get("user_id", ""))
            profiles = plugin._load_json(USER_PROFILE_FILE, {})
            if user_id in profiles or user_id in plugin._affection:
                p = profiles.get(user_id, {})
                sc = plugin._affection.get(user_id, 0)
                lv = plugin._get_level(sc, user_id)
                lines = [
                    f"[用户资料] UID:{user_id} 昵称:{p.get('username', '未知')}",
                    f"好感度:{sc}分 等级:{LEVEL_NAMES[lv]}",
                ]
                if p.get("impression"): lines.append(f"印象:{p['impression']}")
                if p.get("facts"): lines.append(f"已知信息:{'；'.join(p['facts'][-8:])}")
                user_mems = [m for m in plugin._memory if m.get("user_id") == user_id][-5:]
                if user_mems:
                    lines.append("最近交互:" + "；".join(m.get('text', '')[:80] for m in user_mems))
                return "\n".join(lines)
            matches = [(uid, p) for uid, p in profiles.items() if user_id.lower() in (p.get("username", "") or "").lower()]
            if matches:
                lines = [f"找到{len(matches)}个匹配:"]
                for uid, p in matches[:5]:
                    sc = plugin._affection.get(uid, 0)
                    lines.append(f"  UID:{uid} {p.get('username','')} {sc}分 {p.get('impression','')[:30]}")
                return "\n".join(lines)
            return f"没有找到用户「{user_id}」的记录。"

    @dataclass
    class RecallConversationTool(FunctionTool[AstrAgentContext]):
        name: str = "recall_conversation"
        description: str = "Search chat memories by keyword. Call once, don't retry if empty."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "search keyword"},
                "user_id": {"type": "string", "description": "optional, filter by UID", "default": ""},
            },
            "required": ["keyword"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            keyword = kwargs.get("keyword", "")
            user_id = kwargs.get("user_id", "") or None
            scope, caller_id = plugin._recall_caller_identity(getattr(getattr(context, "context", None), "event", None))
            if scope != "admin":
                # 非管理员只能看自己的对话记忆：模型给的 user_id 不可信，一律用真实发言人
                user_id = caller_id or ""
                if not user_id:
                    return f"没有找到与「{keyword}」相关的对话记忆。"
            results = await plugin._search_memories(keyword, limit=5, memory_types={"chat"}, user_id=user_id, score_threshold=0.5, reader_scope=scope)
            if not results:
                return f"没有找到与「{keyword}」相关的对话记忆。"
            return "对话记忆:\n" + "\n".join(f"{i}. {r}" for i, r in enumerate(results, 1))

    @dataclass
    class RecallTodayTool(FunctionTool[AstrAgentContext]):
        name: str = "recall_today"
        description: str = "查看今天/最近的所有活动记录（看视频、番剧、回复、动态），按时间列出。Use when user asks: 今天干了什么, 今天的记忆, 今天看了什么, 最近做了什么, what did you do today."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "日期YYYY-MM-DD, default today", "default": ""},
            },
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            target_date = kwargs.get("date", "") or datetime.now().strftime("%Y-%m-%d")
            return plugin.memory_api.activity_overview(target_date)

    @dataclass
    class RecallVideoTool(FunctionTool[AstrAgentContext]):
        name: str = "recall_video"
        description: str = "Search watched video memories. Call once, don't retry if empty."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "title, UP name, or topic"},
            },
            "required": ["keyword"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            keyword = kwargs.get("keyword", "")
            scope, _caller_id = plugin._recall_caller_identity(getattr(getattr(context, "context", None), "event", None))
            results = await plugin._search_memories(keyword, limit=5, memory_types={"video"}, score_threshold=0.5, reader_scope=scope)
            if not results:
                return f"没有找到与「{keyword}」相关的视频记忆。"
            return "视频记忆:\n" + "\n".join(f"{i}. {r}" for i, r in enumerate(results, 1))

    @dataclass
    class RecallDynamicTool(FunctionTool[AstrAgentContext]):
        name: str = "recall_dynamic"
        description: str = "Search dynamic/post memories. Call once, don't retry if empty."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "keyword"},
            },
            "required": ["keyword"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            keyword = kwargs.get("keyword", "")
            scope, _caller_id = plugin._recall_caller_identity(getattr(getattr(context, "context", None), "event", None))
            results = await plugin._search_memories(keyword, limit=5, memory_types={"dynamic"}, score_threshold=0.5, reader_scope=scope)
            if not results:
                return f"没有找到与「{keyword}」相关的动态记忆。"
            return "动态记忆:\n" + "\n".join(f"{i}. {r}" for i, r in enumerate(results, 1))

    @dataclass
    class RecallBangumiTool(FunctionTool[AstrAgentContext]):
        name: str = "recall_bangumi"
        description: str = "Search anime/bangumi watching memories and progress. Use when user asks about anime you've watched."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "anime title or topic"},
            },
            "required": ["keyword"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            keyword = kwargs.get("keyword", "")
            # 先查番剧专属记忆文件
            from .config import BANGUMI_MEMORY_FILE
            mem = plugin._load_json(BANGUMI_MEMORY_FILE, {})
            matched = []
            for sid, record in mem.items():
                if keyword.lower() in record.get("title", "").lower():
                    eps = record.get("episodes", [])
                    total = record.get("total_watched", 0)
                    last_ep = record.get("last_ep_index", "?")
                    last_score = record.get("last_score", "?")
                    lines = [f"《{record['title']}》已看{total}集 最新:第{last_ep}话 评分:{last_score}"]
                    for e in eps[-5:]:
                        lines.append(f"  第{e.get('ep_index', '?')}话 {e.get('mood', '')} {e.get('review', '')}")
                    matched.append("\n".join(lines))
            # 再查通用记忆
            results = await plugin._search_memories(keyword, limit=3, memory_types={"bangumi"}, score_threshold=0.5)
            parts = []
            if matched:
                parts.append("番剧追番记录:\n" + "\n---\n".join(matched[:3]))
            if results:
                parts.append("番剧记忆:\n" + "\n".join(f"{i}. {r}" for i, r in enumerate(results, 1)))
            if not parts:
                return f"没有找到与「{keyword}」相关的番剧记忆。"
            return "\n\n".join(parts)

    # ── B站查询工具 ──

    @dataclass
    class ParseBiliShareTool(FunctionTool[AstrAgentContext]):
        name: str = "bili_parse_video"
        description: str = (
            "Parse a Bilibili video link, short link, or BV ID and directly send the parse card "
            "and optional original video to the current chat. Use when the user wants to see, "
            "send or parse a Bilibili video — including when they quote a message that carries "
            "a Bilibili link and say '看看这个' / '看下这个' / '发我' / '发出来' "
            "(then pass the quoted link or BV as target). Do not call it merely because a quoted "
            "message contains a Bilibili link without a request from the user. When the user wants "
            "the video itself shown or sent, use this tool, NOT watch_video."
        )
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Bilibili URL/BV ID; use 'recent' when the user means the video above",
                },
            },
            "required": [],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            if not plugin.config.get("ENABLE_BILI_SHARE_PARSE", False):
                return "B站视频解析总开关已关闭，管理员可用 /bili开关 解析 开启。"
            if not plugin.config.get("BILI_SHARE_PARSE_LLM_TRIGGER_ENABLED", True):
                return "LLM解析触发已关闭，管理员可用 /bili开关 LLM解析 开启。"
            model_target = str(kwargs.get("target", "") or "").strip()
            event = getattr(getattr(context, "context", None), "event", None)
            if event is None:
                return "当前工具调用没有关联聊天事件，无法直接发送解析结果。"
            # 与自动触发、/bili解析 命令共用同一决策函数（A4）：
            # 否定/纠正优先；正文目标 > 引用 > 会话唯一指代 > 模型传参；
            # 模型传参只作线索，不能单独授权解析。
            from .intent import decide_share_intent

            decision = await decide_share_intent(
                plugin,
                event,
                trigger_mode="llm",
                model_target=model_target,
            )
            action = decision.get("action")
            if action in ("refuse", "clarify"):
                logger.info(
                    f"[BiliBot] LLM 解析请求未执行：动作={action} 原因={decision.get('reason')}"
                )
                return decision.get("user_message") or "这次不解析，请让用户直接发链接或说明是哪一条。"
            if action != "parse":
                logger.info(
                    "[BiliBot] LLM 想解析B站视频，但用户自己的话里没有链接、也没说要看看/发出来，已跳过（多半只是引用）"
                )
                return (
                    "用户这条消息看起来只是在引用或评论别人的视频，没有要求解析；不要解析被引用的视频。"
                    "若用户确实要解析，请让他直接发链接，或说「解析上面那个」/「看看这个」。"
                )
            text = str(decision.get("text") or "")

            sent_count = 0
            async for result in plugin._handle_bili_share(
                event,
                text_override=text,
                trigger_mode="llm",
                show_errors=True,
            ):
                await event.send(result)
                sent_count += 1
            if not sent_count:
                return "没有识别到可解析的B站视频，请让用户提供完整链接或BV号。"
            return "解析结果已直接发送到当前聊天；不要重复输出解析卡或视频链接。"

    @dataclass
    class DownloadBiliVideoTool(FunctionTool[AstrAgentContext]):
        name: str = "bili_download_video"
        description: str = (
            "Download the original Bilibili video from a link / short link / BV / av ID "
            "and send the actual video file into the current chat. Use when the user "
            "clearly asks to download, send or show the video itself, e.g. "
            "'下载这个视频' / '把视频发出来' / '发一下这个视频', including when they quote "
            "a Bilibili video and ask for it. Pass the Bilibili link/BV/av from the "
            "user's own message as target; when they mean the quoted or recent video, "
            "leave target empty. Do NOT call just because a message contains a Bilibili "
            "link without a request; do NOT call for summarizing, remembering or "
            "scoring a video (use watch_video instead); this tool sends the real video "
            "file, not just a text card."
        )
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Bilibili URL/BV/av from the user's own message; leave empty when the message/quoted card already carries it",
                },
            },
            "required": [],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            if not plugin.config.get("ENABLE_BILI_SHARE_PARSE", False):
                return "B站视频解析/下载总开关已关闭，管理员可用 /bili开关 解析 开启。"
            if not plugin.config.get("BILI_SHARE_PARSE_LLM_TRIGGER_ENABLED", True):
                return "LLM 触发已关闭，管理员可用 /bili开关 LLM解析 开启。"
            if not plugin.config.get("BILI_SHARE_PARSE_SEND_VIDEO", True):
                return "发送原视频已关闭（BILI_SHARE_PARSE_SEND_VIDEO），没有下载或发送视频。"
            event = getattr(getattr(context, "context", None), "event", None)
            if event is None:
                return "当前工具调用没有关联聊天事件，无法发送视频。"
            gate = getattr(plugin, "_parse_gate_allows", None)
            if callable(gate):
                try:
                    if not gate(event):
                        return "当前会话或发送者不允许解析/下载B站视频，未下载。"
                except Exception:
                    return "当前会话的解析门禁检查失败，未下载视频。"
            mode_getter = getattr(plugin, "_share_parse_mode", None)
            if callable(mode_getter):
                try:
                    if mode_getter(event) == "off":
                        return "当前会话的B站解析模式已关闭，未下载视频。"
                except Exception:
                    pass
            model_target = str(kwargs.get("target", "") or "").strip()
            from .intent import decide_share_intent

            decision = await decide_share_intent(
                plugin, event, trigger_mode="llm", model_target=model_target,
            )
            action = decision.get("action")
            if action == "refuse":
                logger.info(f"[BiliBot] 下载视频请求被拦截：原因={decision.get('reason')}")
                return decision.get("user_message") or "好的，那就不下载了。"
            if action == "clarify":
                logger.info(f"[BiliBot] 下载视频目标需要确认：原因={decision.get('reason')}")
                return decision.get("user_message") or "没识别到要下载的视频，请让用户发链接或 BV 号。"
            if action != "parse":
                logger.info(
                    "[BiliBot] LLM 想下载视频，但用户自己的话里没有链接/下载请求，已跳过"
                )
                return (
                    "用户这条消息没有明确要求下载或发送视频；不要自行下载。"
                    "若用户确实想要原视频，请让他直接发B站链接或 BV 号，"
                    "或引用视频后说「下载这个视频」「把视频发出来」。"
                )
            text = str(decision.get("text") or "")
            target = await plugin._extract_bili_share_target(text)
            if not target:
                return "没有识别到有效的B站视频链接、短链或BV号，未下载视频。"
            dedup_key = plugin._share_dedup_key(event, target)
            if plugin._share_dedup_hit(dedup_key):
                return "这个视频刚刚已经处理过，本次没有重复下载或发送。"
            info = await plugin._get_video_info_by_share_target(target)
            if not info or not info.get("bvid"):
                return "获取B站视频信息失败，未下载视频；请稍后再试、检查链接或稍后重发。"
            bvid = str(info.get("bvid") or "")
            if plugin._share_recent_hit(event, bvid):
                return "这个视频刚刚下载/解析过，冷却结束后可以再试。"
            ok, message = await plugin.deliver_bili_video_attachment(event, info, bvid)
            logger.info(f"[BiliBot] LLM 下载并发送原视频 {bvid}: ok={ok}")
            return message

    @dataclass
    class SearchBilibiliTool(FunctionTool[AstrAgentContext]):
        name: str = "search_bilibili"
        description: str = (
            "Search Bilibili videos, users, UP details, anime, followed-UP updates, "
            "or current live streams. Also use when the user wants content recommendations."
        )
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "search keyword"},
                "search_type": {
                    "type": "string",
                    "enum": [
                        "video", "user", "up_info", "bangumi",
                        "following_updates", "following_live",
                    ],
                    "description": "what to search; following_* types don't require a keyword",
                    "default": "video",
                },
            },
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            keyword = kwargs.get("keyword", "")
            search_type = kwargs.get("search_type", "video")
            if search_type == "following_updates":
                return await CheckFollowingUpdatesTool().call(context)
            if search_type == "following_live":
                return await CheckFollowingLiveTool().call(context)
            if not keyword:
                return "请提供搜索关键词。"
            if search_type == "up_info":
                return await GetUpInfoTool().call(context, query=keyword)
            if search_type == "user":
                results = await plugin.search_bilibili_users(keyword, ps=5)
                if not results:
                    return f"没搜到「{keyword}」相关的UP主。"
                lines = [f"UP主搜索「{keyword}」:"]
                for u in results:
                    lines.append(f"  {u['uname']}(UID:{u['mid']}) 粉丝:{u['fans']} 视频:{u['videos']}个 签名:{u['sign'][:40]}")
                return "\n".join(lines)
            elif search_type == "bangumi":
                results = await plugin.search_bilibili_bangumi(keyword, ps=5)
                if not results:
                    return f"没搜到「{keyword}」相关的番剧/动漫。"
                lines = [f"番剧搜索「{keyword}」:"]
                for b in results:
                    score_str = f" 评分:{b['score']}" if b['score'] else ""
                    ep_str = f" {b['ep_size']}话" if b['ep_size'] else ""
                    lines.append(f"  《{b['title']}》{b['season_type_name']}{ep_str}{score_str}")
                    if b['areas'] or b['styles']:
                        lines.append(f"    {b['areas']} {b['styles']}")
                    if b['desc']:
                        lines.append(f"    简介:{b['desc'][:80]}")
                    if b['url']:
                        lines.append(f"    {b['url']}")
                return "\n".join(lines)
            else:
                results = await plugin.search_bilibili_videos(keyword, ps=5)
                if not results:
                    return f"没搜到「{keyword}」相关的视频。"
                lines = [f"视频搜索「{keyword}」:"]
                for v in results:
                    lines.append(f"  《{v['title']}》by {v['author']} | {v['bvid']} | 播放:{v['play']} | {v['duration']} | https://www.bilibili.com/video/{v['bvid']}")
                return "\n".join(lines)

    @dataclass
    class GetUpInfoTool(FunctionTool[AstrAgentContext]):
        name: str = "get_up_info"
        description: str = f"Get UP's detailed info, recent uploads and dynamics. Your UID={bot_uid}, owner={owner_name}(UID:{owner_uid})."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "UID or name"},
            },
            "required": ["query"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            query = str(kwargs.get("query", ""))
            mid = query
            # 如果不是纯数字，先搜索UP主名字
            if not query.isdigit():
                users = await plugin.search_bilibili_users(query, ps=3)
                if not users:
                    return f"没有找到名为「{query}」的UP主。"
                if len(users) == 1:
                    mid = str(users[0]["mid"])
                else:
                    # 多个结果，先看有没有精确匹配
                    exact = [u for u in users if u["uname"] == query]
                    if exact:
                        mid = str(exact[0]["mid"])
                    else:
                        lines = [f"搜到多个UP主，你可以指定UID再查:"]
                        for u in users:
                            lines.append(f"  {u['uname']}(UID:{u['mid']}) 粉丝:{u['fans']}")
                        return "\n".join(lines)
            parts = []
            info = await plugin.get_up_info(mid)
            if info:
                parts.append(f"UP主: {info['name']}(UID:{info['mid']}) LV{info['level']} {info['official_title']} {info['vip_label']}\n签名:{info['sign']}")
            else:
                parts.append(f"UP主 UID:{mid} 获取失败")
            videos = await plugin.get_up_recent_videos(mid, ps=5)
            if videos:
                vlines = ["最近投稿:"]
                for v in videos:
                    ts = v.get("created", 0)
                    date_str = datetime.fromtimestamp(ts).strftime("%m-%d") if ts else "?"
                    vlines.append(f"  [{date_str}]《{v['title']}》{v['bvid']} 播放:{v['play']}")
                parts.append("\n".join(vlines))
            dynamics = await plugin.get_up_recent_dynamics(mid, limit=3)
            if dynamics:
                dlines = ["最近动态:"]
                for d in dynamics:
                    dlines.append(f"  [{d['pub_time']}] {d['text'][:60] or '(无文字)'}")
                parts.append("\n".join(dlines))
            parts.append(f"（UID={mid}，如需关注可调用 bili_action(action=follow)）")
            return "\n\n".join(parts)

    async def _watch_video_for_tool(bvid, *, force_rewatch=False):
        result = await plugin._watch_video_and_save_memory(
            bvid, memory_source="tool_watch", force_rewatch=force_rewatch
        )
        if result.get("ok"):
            result["message"] += (
                "\n（如需互动可调用 bili_action：点赞/投币/收藏/关注UP主/评论）"
            )
        return result

    @dataclass
    class WatchVideoTool(FunctionTool[AstrAgentContext]):
        name: str = "watch_video"
        description: str = "Read watched video memories first; analyze and save a new Bilibili video once. Rewatch only on an explicit administrator request. Can then use interaction tools. Use only when the user wants you to watch / summarize / talk about the content; if they ask to show or send the video itself (e.g. '看看这个', '发出来', '发我'), use bili_parse_video."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "bvid": {"type": "string", "description": "BV ID, e.g. BV1xx411x7xx"},
                "force_rewatch": {"type": "boolean", "default": False, "description": "Only true when administrator explicitly says to rewatch. Repeated links/questions use memories."},
            },
            "required": ["bvid"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            event = getattr(getattr(context, "context", None), "event", None)
            # 门禁兜底：测试桩没有这个方法时放行，与写闸门的 _screen_write_call 同款做法。
            gate = getattr(plugin, "_parse_gate_allows", None)
            if event is not None and callable(gate) and not gate(event):
                return "当前调用方没有看视频权限。"
            from .intent import detect_refusal

            if event is not None and detect_refusal(str(getattr(event, "message_str", "") or "")):
                # 用户明确说「别发我 / 别看了 / 只讲内容不要发」：不下载、不分析。
                return "用户明确表示不要发/不要看这条，没有执行观看；需要的话可以直接讲讲已知内容。"
            force = False
            if kwargs.get("force_rewatch") is True and event is not None:
                import re
                try:
                    text = str(getattr(event, "message_str", "") or "")
                    force = bool(event.is_admin()) and bool(re.search(r"重新\s*看|重看", text))
                except Exception:
                    force = False
            bvid = str(kwargs.get("bvid", "") or "").strip()
            return await _run_watch_job(
                f"watch:{bvid.lower()}",
                lambda: _watch_video_message(bvid, force_rewatch=force),
                event,
            )

    @dataclass
    class WatchAndShareVideoPrivateTool(FunctionTool[AstrAgentContext]):
        name: str = "watch_and_share_video_private"
        description: str = (
            "Watch a Bilibili video completely, save the video memory, then send its native "
            "Bilibili share card to the owner's Bilibili UID. Only call when the user "
            "explicitly asks to watch and privately share a video with the owner."
        )
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "bvid": {"type": "string", "description": "BV ID, e.g. BV1xx411x7xx"},
            },
            "required": ["bvid"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            denied = _write_permission_denied(context, self.name)  # watch_and_share_video_private 是写工具
            if denied:
                return denied
            if not plugin.config.get("BILI_PRIVATE_SHARE_TOOL_ENABLED", False):
                return "⚠️ 看完后私信给主人功能未开启，请管理员先在插件配置中开启。"
            receiver_mid = str(
                plugin.config.get("OWNER_MID", "") or ""
            ).strip()
            if not receiver_mid.isdigit():
                return "⚠️ 主人的B站 UID（OWNER_MID）未配置或格式错误。"
            if receiver_mid == str(plugin.config.get("DEDE_USER_ID", "") or "").strip():
                return "⚠️ 主人的B站 UID 不能与当前 Bot 的B站 UID 相同，否则无法给自己发私信。"

            requested_bvid = str(kwargs.get("bvid", "") or "").strip()
            if not requested_bvid:
                return "请提供要观看并私信分享的视频 BV 号。"
            try:
                cooldown = max(
                    0,
                    int(plugin.config.get("BILI_PRIVATE_SHARE_COOLDOWN", 60) or 0),
                )
            except (TypeError, ValueError):
                cooldown = 60
            key = f"{receiver_mid}:{requested_bvid.lower()}"

            async def _watch_and_share():
                async with private_share_lock:
                    now = time.monotonic()
                    remaining = cooldown - (now - private_share_last_sent.get(key, 0))
                    if remaining > 0:
                        return f"⚠️ 该视频刚刚已分享，约 {int(remaining) + 1} 秒后才能再次测试。"

                    result = await _watch_video_for_tool(requested_bvid)
                    if not result["ok"]:
                        return result["message"]
                    share_bucket = int(time.time() // max(1, cooldown or 1))
                    share_outcome = await execute_write_action(
                        f"tool_private_share:{receiver_mid}:{result['bvid']}:{share_bucket}",
                        "private_video_share",
                        receiver_mid,
                        lambda: plugin._send_bili_private_video_share(
                            receiver_mid, result["video_info"]
                        ),
                    )
                    if not share_outcome.success:
                        if str(getattr(share_outcome, "state", "") or "") == "unknown":
                            return (
                                f"{result['message']}\n\n"
                                "⚠️ 视频已看完并写入记忆，但 B站原生视频卡片的发送结果未知；"
                                "不会自动重试，请先到B站私信里确认是否已收到，避免重复发送。"
                            )
                        return (
                            f"{result['message']}\n\n"
                            "⚠️ 视频已看完并写入记忆，但 B站原生视频卡片发送失败；请检查 Cookie、CSRF、接收 UID 和风控日志。"
                        )
                    actual_key = f"{receiver_mid}:{result['bvid'].lower()}"
                    sent_at = time.monotonic()
                    private_share_last_sent[key] = sent_at
                    private_share_last_sent[actual_key] = sent_at
                    try:
                        from .owner_feedback import remember_owner_share

                        info = result.get("video_info") or {}
                        remember_owner_share(plugin, {
                            "share_id": result.get("watch_id") or f"bvid:{result['bvid']}",
                            "watch_id": result.get("watch_id") or "",
                            "bvid": result["bvid"],
                            "title": info.get("title") or "",
                            "up_mid": info.get("owner_mid") or info.get("up_mid") or "",
                            "up_name": info.get("owner_name") or info.get("up_name") or "",
                            "tname": info.get("tname") or "",
                        })
                    except Exception as exc:
                        logger.debug(f"[BiliBot] 记录私信分享上下文失败（不影响分享）：{type(exc).__name__}")
                    return (
                        f"[已看完并私信分享给主人]\n"
                        f"视频：{result['video_info'].get('title', result['bvid'])}\n"
                        f"BV号：{result['bvid']}\n"
                        f"接收 UID：{receiver_mid}\n"
                        "已先完成视频分析和记忆写入，再发送 B站原生视频卡片。"
                    )

            event = getattr(getattr(context, "context", None), "event", None)
            return await _run_watch_job(key=f"share:{key}", start_job=_watch_and_share, event=event)

    # ── B站操作工具 ──

    @dataclass
    class PostDynamicTool(FunctionTool[AstrAgentContext]):
        name: str = "bili_post_dynamic"
        description: str = (
            "在B站发一条动态——B站版的微博/朋友圈，发在她自己的B站主页上，粉丝可见。"
            "用户给出了具体要发的内容时，放进 text 参数原样发布；"
            "用户只说「发条动态」而没给内容时，text 留空，由插件按她的近期活动和人格自己写。"
            "用户要求「发条动态」「发个动态」「去B站发动态」「发动态吧」时调用；"
            "只是聊天里提到「动态」两个字不算。"
        )
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": (
                        "要发布的内容。用户明确给出原文并要求发布时传；"
                        "用户没给内容就不要传，让她自己写。上限 2000 字。"
                    ),
                },
            },
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            denied = _write_permission_denied(context, self.name)
            if denied:
                return denied
            given_text = str(kwargs.get("text", "") or "").strip()
            try:
                status, detail = await asyncio.wait_for(
                    plugin._run_dynamic(
                        human_initiated=True, ignore_limits=True, text=given_text
                    ),
                    timeout=90,
                )
            except asyncio.TimeoutError:
                # 生成一条动态要几十秒，超时不算失败：说明已经开始，结果写日志。
                return "动态发布已经开始，写完会记录到日志。"
            except Exception as exc:
                logger.warning(f"[BiliBot] bili_post_dynamic 工具异常: {exc}")
                return "发动态失败（详情见日志）。"
            if status == "posted":
                preview = str(detail or "")[:30]
                return f"已发动态：{preview}…" if preview else "已发动态。"
            if status == "skipped_busy":
                return "已经有一条动态在发布，这次先不重复发。"
            if status == "skipped_no_motivation":
                return "她这次没有想发的，跳过了。"
            if status == "unknown":
                return "动态发送结果未知：请求可能已到达B站，不会自动重试，请先到B站主页确认是否已发出。"
            return "发动态失败（详情见日志）。"

    @dataclass
    class PostCommentTool(FunctionTool[AstrAgentContext]):
        name: str = "post_comment"
        description: str = "Post a comment on a Bilibili video. Only when user agrees or asks."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "oid": {"type": "string", "description": "video aid (digits), BV id, or bilibili video URL"},
                "comment_text": {"type": "string", "description": "comment content"},
            },
            "required": ["oid", "comment_text"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            denied = _write_permission_denied(context, self.name)
            if denied:
                return denied
            try:
                raw_oid = kwargs.get("oid", "")
                comment_text = kwargs.get("comment_text", "")
                aid, error = await plugin._resolve_video_aid(raw_oid)
                if not aid:
                    return f"评论未发送：{error}。"
                sink = {}
                outcome = await execute_write_action(
                    f"tool_comment:{aid}:{short_digest(comment_text)}",
                    "tool_comment",
                    aid,
                    lambda: plugin._send_comment(aid, comment_text, error_sink=sink),
                )
                return f"评论成功：{comment_text}" if outcome.success else write_failure("评论发送", outcome, sink)
            except Exception as e:
                logger.warning(f"[BiliBot] 评论工具异常: {type(e).__name__}: {e}")
                return "评论出错，稍后再试。"

    @dataclass
    class LikeVideoTool(FunctionTool[AstrAgentContext]):
        name: str = "like_video"
        description: str = "Like a Bilibili video. Only when user agrees or asks."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "oid": {"type": "string", "description": "video aid (digits), BV id, or bilibili video URL"},
            },
            "required": ["oid"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            denied = _write_permission_denied(context, self.name)
            if denied:
                return denied
            aid, error = await plugin._resolve_video_aid(kwargs.get("oid", ""))
            if not aid:
                return f"点赞未执行：{error}。"
            await asyncio.sleep(random.uniform(2, 5))
            sink = {}
            outcome = await execute_write_action(
                f"tool_like:{aid}",
                "like",
                aid,
                lambda: plugin._like_video(aid, error_sink=sink),
            )
            return "点赞成功。" if outcome.success else write_failure("点赞", outcome, sink)

    @dataclass
    class CoinVideoTool(FunctionTool[AstrAgentContext]):
        name: str = "coin_video"
        description: str = "Give coins to a Bilibili video. Only when user agrees or asks."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "oid": {"type": "string", "description": "video aid (digits), BV id, or bilibili video URL"},
                "num": {"type": "string", "description": "1 or 2", "default": "1"},
            },
            "required": ["oid"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            denied = _write_permission_denied(context, self.name)
            if denied:
                return denied
            aid, error = await plugin._resolve_video_aid(kwargs.get("oid", ""))
            if not aid:
                return f"投币未执行：{error}。"
            await asyncio.sleep(random.uniform(2, 5))
            try:
                num = int(str(kwargs.get("num", "1")).strip())
            except ValueError:
                num = 1
            num = 1 if num < 2 else 2
            sink = {}
            outcome = await execute_write_action(
                f"tool_coin:{aid}:{num}",
                "coin",
                aid,
                lambda: plugin._coin_video(aid, num=num, error_sink=sink),
            )
            return f"投了{num}个币。" if outcome.success else write_failure("投币", outcome, sink)

    @dataclass
    class FavVideoTool(FunctionTool[AstrAgentContext]):
        name: str = "fav_video"
        description: str = "Favorite a Bilibili video. Only when user agrees or asks."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "oid": {"type": "string", "description": "video aid (digits), BV id, or bilibili video URL"},
            },
            "required": ["oid"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            denied = _write_permission_denied(context, self.name)
            if denied:
                return denied
            aid, error = await plugin._resolve_video_aid(kwargs.get("oid", ""))
            if not aid:
                return f"收藏未执行：{error}。"
            await asyncio.sleep(random.uniform(2, 5))
            sink = {}
            outcome = await execute_write_action(
                f"tool_favorite:{aid}",
                "favorite",
                aid,
                lambda: plugin._fav_video(aid, error_sink=sink),
            )
            return "收藏成功。" if outcome.success else write_failure("收藏", outcome, sink)

    @dataclass
    class FollowUpTool(FunctionTool[AstrAgentContext]):
        name: str = "follow_up"
        description: str = "Follow a Bilibili UP. Only when user agrees or asks."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "UID or name"},
            },
            "required": ["query"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            query = kwargs.get("query", "0")
            mid = query
            if not query.isdigit():
                users = await plugin.search_bilibili_users(query, ps=1)
                if not users:
                    return f"没有找到名为「{query}」的UP主，无法关注。"
                mid = str(users[0]["mid"])
            outcome = await execute_write_action(
                f"tool_follow:{mid}",
                "follow",
                mid,
                lambda: plugin._follow_user(int(mid)),
            )
            return f"已关注UP主(UID:{mid})。" if outcome.success else "关注失败。"

    @dataclass
    class CheckFollowingUpdatesTool(FunctionTool[AstrAgentContext]):
        name: str = "check_following_updates"
        description: str = "Check today's updates from followed UPs. Call once per conversation."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {},
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            results = await plugin.get_following_updates(limit=20)
            if not results:
                return "今天关注的UP主都没有更新。"
            lines = [f"今天关注列表有 {len(results)} 条更新:"]
            for r in results:
                if r["video_title"]:
                    lines.append(f"  {r['up_name']} 投稿了视频《{r['video_title']}》{r['video_bvid']} ({r['pub_time']})")
                elif r.get("live_title"):
                    lines.append(f"  {r['up_name']} 在直播：{r['live_title']} ({r['pub_time']})")
                elif r["text"]:
                    lines.append(f"  {r['up_name']} 发了动态：{r['text'][:60]} ({r['pub_time']})")
                else:
                    lines.append(f"  {r['up_name']} 有新动态 ({r['pub_time']})")
            return "\n".join(lines)

    @dataclass
    class CheckFollowingLiveTool(FunctionTool[AstrAgentContext]):
        name: str = "check_following_live"
        description: str = "Check which followed UPs are currently live streaming."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {},
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            results = await plugin.get_following_live()
            if not results:
                return "关注的人现在都没有在直播。"
            lines = [f"有 {len(results)} 个关注的人在直播:"]
            for r in results:
                lines.append(f"  {r['uname']} 在播：{r['title']} | 分区:{r['area_name']} | 人气:{r['online']} | {r['link']}")
            return "\n".join(lines)

    @dataclass
    class WatchVideosTool(FunctionTool[AstrAgentContext]):
        name: str = "bili_watch_videos"
        description: str = "Trigger proactive video browsing on Bilibili. Use when user asks to watch/browse videos."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {},
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            denied = _write_permission_denied(context, self.name)
            if denied:
                return denied
            return await plugin._tool_bili_watch_videos_result()

    @dataclass
    class GetBangumiInfoTool(FunctionTool[AstrAgentContext]):
        name: str = "get_bangumi_info"
        description: str = "Get detailed info about a Bilibili anime/bangumi by season_id. Use after search_bilibili(search_type=bangumi) to get full details."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "season_id": {"type": "integer", "description": "season_id from search result"},
            },
            "required": ["season_id"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            season_id = kwargs.get("season_id", 0)
            if not season_id:
                return "需要提供 season_id。"
            detail = await plugin.get_bangumi_detail(season_id=season_id)
            if not detail:
                return f"获取番剧详情失败（season_id={season_id}）。"
            lines = [
                f"《{detail['title']}》",
                f"评分:{detail['score']}（{detail['count']}人评） 地区:{detail['areas']} 类型:{detail['styles']}",
                f"集数:{detail['total_ep']} {detail['new_ep_desc']}",
                f"播放:{detail['stat_views']} 弹幕:{detail['stat_danmakus']} 追番:{detail['stat_favorites']}",
            ]
            if detail['evaluate']:
                lines.append(f"简评:{detail['evaluate'][:150]}")
            if detail['episodes']:
                recent = detail['episodes'][-5:]
                ep_list = " / ".join(ep['title'][:25] for ep in recent)
                lines.append(f"最近剧集: {ep_list}")
            if detail['link']:
                lines.append(detail['link'])
            return "\n".join(lines)

    @dataclass
    class GetBangumiTrendingTool(FunctionTool[AstrAgentContext]):
        name: str = "get_bangumi_trending"
        description: str = "Get trending/top anime rankings on Bilibili. season_type: 1=番剧(anime) 4=国创(chinese anime)."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "season_type": {"type": "integer", "description": "1=番剧 4=国创", "default": 1},
            },
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            season_type = kwargs.get("season_type", 1)
            type_name = {1: "番剧", 2: "电影", 3: "纪录片", 4: "国创"}.get(season_type, "番剧")
            results = await plugin.get_bangumi_trending(season_type=season_type)
            if not results:
                return f"获取{type_name}排行失败。"
            lines = [f"🏆 B站{type_name}热度排行:"]
            for i, b in enumerate(results[:10], 1):
                score_str = f" ⭐{b['score']}" if b['score'] else ""
                lines.append(f"  {i}. 《{b['title']}》{score_str} {b['new_ep_desc']}")
            return "\n".join(lines)

    @dataclass
    class GetBangumiTimelineTool(FunctionTool[AstrAgentContext]):
        name: str = "get_bangumi_timeline"
        description: str = "查看当季新番/新番时间表/本周更新的番剧。Use when user asks: 新番, 本季番剧, 最近有什么新番, 番剧时间表, new anime this season."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {},
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            results = await plugin.get_bangumi_timeline(day_before=2, day_after=3)
            if not results:
                return "获取新番时间表失败。"
            from collections import OrderedDict
            days = OrderedDict()
            weekday_names = {1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日", 0: "周日"}
            for item in results:
                date = item.get("date", "")
                dow = weekday_names.get(item.get("day_of_week", 0), "")
                key = f"{date}({dow})"
                if key not in days:
                    days[key] = []
                status = "✅" if item.get("published") else "🔜"
                ep_str = f"第{item['ep_index']}话" if item.get("ep_index") else ""
                days[key].append(f"  {status} 《{item['title']}》{ep_str}")
            lines = ["📅 新番时间表:"]
            for day_key, eps in days.items():
                lines.append(f"\n{day_key}:")
                lines.extend(eps[:10])
            return "\n".join(lines)

    @dataclass
    class GetBangumiUpdatesTool(FunctionTool[AstrAgentContext]):
        name: str = "get_bangumi_updates"
        description: str = "查看追番更新/最近番剧更新。Use when user asks: 追番更新了吗, 最近番剧更新, 我追的番有更新吗, bangumi updates."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {},
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            followed = await plugin._get_followed_bangumi(follow_status=2)
            if not followed:
                return "没有在追的番剧，或者获取追番列表失败。"
            mem = plugin._load_bangumi_memory()
            lines = [f"📺 追番列表（{len(followed)}部）:"]
            for f in followed:
                sid = str(f["season_id"])
                record = mem.get(sid)
                watched = len(record.get("episodes", [])) if record else 0
                watched_str = f" 已看{watched}集" if watched else " 未看"
                lines.append(f"  《{f['title']}》{f.get('new_ep_index', '')}{watched_str}")
            return "\n".join(lines)

    @dataclass
    class WatchBangumiTool(FunctionTool[AstrAgentContext]):
        name: str = "bili_watch_bangumi"
        description: str = "看番/追番/看动漫。当用户要求看番剧、追番、看动漫、看动画时调用此工具。Trigger watching anime/bangumi on Bilibili. Use when user mentions: 看番, 追番, 看动漫, 看动画, watch anime, watch bangumi."
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "season_id": {"type": "integer", "description": "Optional: specific season_id. Omit to auto-pick.", "default": 0},
                "ep_id": {"type": "integer", "description": "Optional: specific ep_id to start from (a specific episode).", "default": 0},
            },
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            season_id = kwargs.get("season_id", 0) or None
            ep_id = kwargs.get("ep_id", 0) or None
            return await plugin._tool_bili_watch_bangumi_result(season_id=season_id, ep_id=ep_id)

    # ── B站用户拉黑 ──

    @dataclass
    class BlockBiliUserTool(FunctionTool[AstrAgentContext]):
        name: str = "bili_block_user"
        description: str = (
            "拉黑一个B站用户。当主人同意/要求拉黑某个B站用户时调用。"
            "Block a Bilibili user by UID. Use when the owner confirms blocking someone."
        )
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "uid": {"type": "string", "description": "要拉黑的B站用户 UID"},
                "reason": {"type": "string", "description": "拉黑原因（简短描述）", "default": "恶意评论"},
            },
            "required": ["uid"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            denied = _write_permission_denied(context, self.name)
            if denied:
                return denied
            uid = str(kwargs.get("uid", "")).strip()
            reason = kwargs.get("reason", "恶意评论") or "恶意评论"
            if not uid or not uid.isdigit():
                return "UID 无效，请提供纯数字的B站UID。"

            # 检查是否是主人
            if plugin._is_owner(uid):
                return "不能拉黑主人！"

            import os, json
            from datetime import datetime as dt

            # 调用B站API拉黑
            block_outcome = await execute_write_action(
                f"tool_block:{uid}",
                "block_user",
                uid,
                lambda: plugin._block_user(int(uid)),
                metadata={"budget_exempt": True, "safety_action": True},
            )
            api_ok = block_outcome.success

            # 写入本地黑名单
            bl_path = os.path.join(DATA_DIR, "block_log.json")
            bl = plugin._load_json(bl_path, {})
            profiles = plugin._load_json(USER_PROFILE_FILE, {})
            bl[uid] = {
                "username": (profiles.get(uid) or {}).get("username", ""),
                "reason": reason,
                "time": dt.now().strftime("%Y-%m-%d %H:%M"),
            }
            plugin._save_json(bl_path, bl)

            if api_ok:
                logger.info(f"[BiliBot] 🚫 工具拉黑 UID:{uid}（{reason}）")
                return f"已拉黑 UID:{uid}，B站API调用成功。"
            else:
                logger.warning(f"[BiliBot] ⚠️ 工具拉黑 UID:{uid} B站API失败，已加本地黑名单")
                return f"UID:{uid} 已加入本地黑名单，但B站API调用失败（可能需要重新登录）。"

    # ── 精简后的组合工具 ──

    @dataclass
    class RecallBiliTool(FunctionTool[AstrAgentContext]):
        name: str = "bili_recall"
        description: str = (
            "Recall BiliBot memory. Select user profile, conversation, today's activity, "
            "watched video, dynamic/post, or bangumi memory. Call once per topic."
        )
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "memory_type": {
                    "type": "string",
                    "enum": ["user", "conversation", "today", "video", "dynamic", "bangumi"],
                    "description": "memory category",
                },
                "query": {
                    "type": "string",
                    "description": "UID/name for user, keyword for other memory types, or YYYY-MM-DD for today",
                    "default": "",
                },
                "user_id": {
                    "type": "string",
                    "description": "optional UID filter for conversation memory",
                    "default": "",
                },
            },
            "required": ["memory_type"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            memory_type = str(kwargs.get("memory_type", "") or "").strip().lower()
            query = str(kwargs.get("query", "") or "").strip()
            if memory_type == "user":
                if not query:
                    return "请提供要查询的用户 UID 或昵称。"
                return await RecallUserTool().call(context, user_id=query)
            if memory_type == "conversation":
                if not query:
                    return "请提供对话记忆关键词。"
                return await RecallConversationTool().call(
                    context,
                    keyword=query,
                    user_id=str(kwargs.get("user_id", "") or ""),
                )
            if memory_type == "today":
                return await RecallTodayTool().call(context, date=query)
            if memory_type == "video":
                if not query:
                    return "请提供视频记忆关键词。"
                return await RecallVideoTool().call(context, keyword=query)
            if memory_type == "dynamic":
                if not query:
                    return "请提供动态记忆关键词。"
                return await RecallDynamicTool().call(context, keyword=query)
            if memory_type == "bangumi":
                if not query:
                    return "请提供番剧记忆关键词。"
                return await RecallBangumiTool().call(context, keyword=query)
            return "不支持的记忆类型。"

    @dataclass
    class BiliActionTool(FunctionTool[AstrAgentContext]):
        name: str = "bili_action"
        description: str = (
            "Perform one explicit Bilibili interaction: comment, like, coin, favorite, or follow. "
            "Only call when the user has agreed or directly requested the action."
        )
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["comment", "like", "coin", "favorite", "follow"],
                },
                "target": {
                    "type": "string",
                    "description": "video aid (digits), BV id or video URL for comment/like/coin/favorite; UP UID or name for follow",
                },
                "text": {
                    "type": "string",
                    "description": "comment text; only used by comment",
                    "default": "",
                },
                "num": {
                    "type": "integer",
                    "description": "coin count, 1 or 2",
                    "default": 1,
                },
            },
            "required": ["action", "target"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            denied = _write_permission_denied(context, self.name)
            if denied:
                return denied
            action = str(kwargs.get("action", "") or "").strip().lower()
            target = str(kwargs.get("target", "") or "").strip()
            if not target:
                return "请提供操作目标。"
            if action == "comment":
                text = str(kwargs.get("text", "") or "").strip()
                if not text:
                    return "评论内容不能为空。"
                return await PostCommentTool().call(context, oid=target, comment_text=text)
            if action == "like":
                return await LikeVideoTool().call(context, oid=target)
            if action == "coin":
                return await CoinVideoTool().call(context, oid=target, num=str(kwargs.get("num", 1)))
            if action == "favorite":
                return await FavVideoTool().call(context, oid=target)
            if action == "follow":
                return await FollowUpTool().call(context, query=target)
            return "不支持的互动操作。"

    @dataclass
    class BiliBangumiTool(FunctionTool[AstrAgentContext]):
        name: str = "bili_bangumi"
        description: str = (
            "Search or inspect anime, view trending/timeline/followed updates, or watch an episode. "
            "Use the matching action instead of choosing among several bangumi tools."
        )
        parameters: dict = Field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["search", "info", "trending", "timeline", "updates", "watch"],
                },
                "keyword": {"type": "string", "description": "title keyword for search", "default": ""},
                "season_id": {"type": "integer", "description": "season ID for info/watch", "default": 0},
                "ep_id": {"type": "integer", "description": "optional episode ID for watch", "default": 0},
                "season_type": {"type": "integer", "description": "1=番剧, 4=国创 for trending", "default": 1},
            },
            "required": ["action"],
        })

        async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
            action = str(kwargs.get("action", "") or "").strip().lower()
            if action == "search":
                keyword = str(kwargs.get("keyword", "") or "").strip()
                if not keyword:
                    return "请提供番剧搜索关键词。"
                return await SearchBilibiliTool().call(context, keyword=keyword, search_type="bangumi")
            if action == "info":
                return await GetBangumiInfoTool().call(context, season_id=kwargs.get("season_id", 0))
            if action == "trending":
                return await GetBangumiTrendingTool().call(context, season_type=kwargs.get("season_type", 1))
            if action == "timeline":
                return await GetBangumiTimelineTool().call(context)
            if action == "updates":
                return await GetBangumiUpdatesTool().call(context)
            if action == "watch":
                return await WatchBangumiTool().call(
                    context,
                    season_id=kwargs.get("season_id", 0),
                    ep_id=kwargs.get("ep_id", 0),
                )
            return "不支持的番剧操作。"

    # ── 工具注册表 ──
    # 所有工具的开关都在这一处声明，别处不再散落 if。
    # 每项是 (工具类, 需要同时为真的配置键, 缺省值)；键为空表示始终注册。
    tool_specs = (
        (RecallBiliTool, (), None),
        (ParseBiliShareTool, (), None),
        (DownloadBiliVideoTool, (), None),
        (SearchBilibiliTool, (), None),
        (WatchVideoTool, (), None),
        (BiliBangumiTool, (), None),
        (BiliActionTool, (), None),
        (WatchVideosTool, (), None),
        # 拉黑具有更高风险，保留独立工具名和独立确认语义。
        (BlockBiliUserTool, (), None),
        # 私信分享与发动态会把内容真的发到 B站，默认不注册给模型。
        (WatchAndShareVideoPrivateTool, ("BILI_PRIVATE_SHARE_TOOL_ENABLED",), False),
        (PostDynamicTool, ("BILI_DYNAMIC_TOOL_ENABLED",), False),
    )

    if not plugin.config.get("ENABLE_LLM_TOOLS", True):
        # 总开关关闭时一个都不注册：模型看不到入口，也就不会调完再收到「已关闭」。
        logger.info("[BiliBot] LLM 工具总开关已关闭，本次不注册任何工具")
        return []

    enabled = [
        tool_cls()
        for tool_cls, keys, default in tool_specs
        if all(bool(plugin.config.get(key, default)) for key in keys)
    ]
    logger.info(
        "[BiliBot] LLM 工具注册 %d 个：%s",
        len(enabled),
        ", ".join(tool.name for tool in enabled),
    )
    return enabled
