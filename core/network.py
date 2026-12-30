"""Plugin-local proxy settings; never modify process-wide proxy variables."""
import asyncio
from contextlib import asynccontextmanager
import inspect
import logging
import re
from urllib.parse import unquote, urlsplit, urlunsplit
import weakref

import aiohttp

logger = logging.getLogger(__name__)

# 退出时为在途请求预留的有界等待；超时后强制关闭会话，避免无限期卡住插件卸载。
PLUGIN_HTTP_POOL_CLOSE_TIMEOUT = 5.0


class PluginHttpPoolClosedError(RuntimeError):
    """插件 HTTP 会话池已关闭，拒绝新的借用。"""


def normalize_proxy_url(value):
    """Validate administrator configuration without echoing credentials."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ValueError("插件代理地址必须是字符串")
    value = value.strip()
    if not value:
        return ""
    try:
        if len(value) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in value):
            raise ValueError
        url = urlsplit(value)
        if url.scheme.lower() not in {"http", "https", "socks5", "socks5h"}:
            raise ValueError
        if not url.hostname or url.path not in {"", "/"} or url.query or url.fragment:
            raise ValueError
        if url.port is not None and not 1 <= url.port <= 65535:
            raise ValueError
        # Both SOCKS clients below use proxy-side DNS; accept the familiar h alias.
        scheme = "socks5" if url.scheme.lower() == "socks5h" else url.scheme.lower()
        netloc = url.netloc
        if scheme == "socks5" and url.port is None:
            netloc += ":1080"
        return urlunsplit((scheme, netloc, "", "", ""))
    except (TypeError, ValueError):
        raise ValueError("插件代理地址无效：请填写 http://、https:// 或 socks5://主机:端口，不要填写路径或订阅链接") from None


def configured_proxy(config):
    return normalize_proxy_url(config.get("PROXY_URL", ""))


def redact_proxy_error(text, config):
    """Remove proxy URLs and decoded passwords before errors enter logs."""
    text = str(text or "")
    raw = str(config.get("PROXY_URL", "") or "").strip()
    if raw:
        text = text.replace(raw, "[插件代理]")
        try:
            text = text.replace(normalize_proxy_url(raw), "[插件代理]")
            password = urlsplit(raw).password
            if password:
                for secret in {password, unquote(password)}:
                    text = text.replace(secret, "[代理密码已隐藏]")
        except ValueError:
            pass
    return re.sub(r"(?i)((?:https?|socks5h?)://)[^/\s@]+@", r"\1[凭据已隐藏]@", text)


class _ProxySession:
    """Facade for aiohttp 3.9+, which lacks a session-level proxy option."""

    def __init__(self, session, proxy):
        self._session = session
        self._proxy = proxy

    def get(self, *args, **kwargs):
        return self._session.get(*args, **{**kwargs, "proxy": self._proxy})

    def post(self, *args, **kwargs):
        return self._session.post(*args, **{**kwargs, "proxy": self._proxy})


class _PooledSession:
    """一次代理配置对应的共享会话及其借用计数。"""

    def __init__(self, proxy, raw, facade):
        self.proxy = proxy
        self.raw = raw
        self.facade = facade
        self.users = 0
        self.retired = False
        self.closed = False
        self.idle = asyncio.Event()
        self.idle.set()


async def _close_raw_session(raw):
    close = getattr(raw, "close", None)
    if callable(close):
        result = close()
        if inspect.isawaitable(result):
            await result
            return
    exit_ = getattr(raw, "__aexit__", None)
    if callable(exit_):
        result = exit_(None, None, None)
        if inspect.isawaitable(result):
            await result


class _SessionLease:
    """一次请求对会话的借用；释放只减计数，由池决定何时真正关闭。"""

    def __init__(self, pool, pooled):
        self._pool = pool
        self._pooled = pooled
        self._released = False

    @property
    def session(self):
        return self._pooled.facade

    async def release(self):
        if self._released:
            return
        self._released = True
        await self._pool._release(self._pooled)


class PluginHttpPool:
    """单个事件循环内的插件级 HTTP 会话池。

    同一时刻只保留一份当前代理配置的会话；配置（代理）变化时旧会话退役，
    已借出的请求照常完成，最后一个借用者释放后才关闭旧会话。
    """

    def __init__(self, loop=None):
        self._loop = loop or asyncio.get_running_loop()
        self._lock = asyncio.Lock()
        self._current = None
        self._draining = set()
        self._closed = False
        self._forced_close = False

    @property
    def closed(self):
        return self._closed

    def _open(self, proxy):
        options = {}
        if proxy.startswith("socks5://"):
            try:
                from aiohttp_socks import ProxyConnector
            except ImportError:
                raise ValueError("SOCKS5 代理缺少依赖，请重装插件依赖 aiohttp-socks") from None
            options["connector"] = ProxyConnector.from_url(proxy, rdns=True)
        # 复用连接但不保存响应 Cookie：登录/匿名身份只由每次请求显式携带的请求头决定，
        # 与原先每次新建会话一致，避免一次登录响应把 Cookie 带给后续匿名请求。
        raw = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar(), **options)
        facade = _ProxySession(raw, proxy) if proxy.startswith(("http://", "https://")) else raw
        return _PooledSession(proxy, raw, facade)

    async def borrow(self, proxy):
        async with self._lock:
            if self._closed:
                raise PluginHttpPoolClosedError("插件 HTTP 会话池已关闭，拒绝新的请求")
            current = self._current
            if current is not None and current.proxy != proxy:
                self._current = None
                current.retired = True
                self._draining.add(current)
                if current.users == 0:
                    await self._close_locked(current)
                current = None
            if current is None:
                current = self._open(proxy)
                self._current = current
            current.users += 1
            current.idle.clear()
            return _SessionLease(self, current)

    async def _release(self, pooled):
        async with self._lock:
            if pooled.users > 0:
                pooled.users -= 1
            if pooled.users == 0:
                pooled.idle.set()
                if pooled.retired and not pooled.closed:
                    await self._close_locked(pooled)

    async def _close_locked(self, pooled):
        if pooled.closed:
            self._draining.discard(pooled)
            return
        pooled.closed = True
        pooled.idle.set()
        try:
            await _close_raw_session(pooled.raw)
        except Exception as exc:
            logger.warning("[BiliBot] 关闭插件 HTTP 会话异常: %s", type(exc).__name__)
        finally:
            self._draining.discard(pooled)

    async def close(self, timeout=PLUGIN_HTTP_POOL_CLOSE_TIMEOUT):
        """拒绝新借用，有界等待在途借用者退出后关闭全部会话。

        ``timeout=None`` 表示一直等到在途请求结束；超时后强制关闭仍在使用的
        会话（在途请求会收到 aiohttp 的连接错误）。返回是否没有触发强制关闭。
        """
        async with self._lock:
            self._closed = True
            if self._current is not None:
                self._current.retired = True
                self._draining.add(self._current)
                self._current = None
            for pooled in list(self._draining):
                if pooled.users == 0:
                    await self._close_locked(pooled)

        deadline = None if timeout is None else self._loop.time() + max(0.0, float(timeout))
        while True:
            async with self._lock:
                pending = [p for p in self._draining if p.users > 0 and not p.closed]
                if not pending:
                    break
            remaining = None if deadline is None else deadline - self._loop.time()
            if remaining is not None and remaining <= 0:
                break
            waiters = [asyncio.create_task(p.idle.wait()) for p in pending]
            try:
                await asyncio.wait(waiters, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    if not waiter.done():
                        waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)

        forced = False
        async with self._lock:
            stuck = [p for p in self._draining if p.users > 0 and not p.closed]
            if stuck:
                forced = True
                self._forced_close = True
                logger.warning(
                    "[BiliBot] 插件 HTTP 会话池关闭等待超时，仍有 %d 个在途请求，强制关闭会话",
                    len(stuck),
                )
            for pooled in stuck:
                await self._close_locked(pooled)
        return not forced


_POOLS = weakref.WeakKeyDictionary()


def _current_pool():
    loop = asyncio.get_running_loop()
    pool = _POOLS.get(loop)
    if pool is None:
        pool = PluginHttpPool(loop)
        _POOLS[loop] = pool
    return pool


@asynccontextmanager
async def plugin_http_session(config):
    proxy = configured_proxy(config)
    lease = None
    try:
        lease = await _current_pool().borrow(proxy)
        yield lease.session
    except (aiohttp.ClientError, OSError) as exc:
        if not proxy:
            raise
        # Never silently fall back to direct access when a configured proxy fails.
        raise aiohttp.ClientError(
            f"插件代理请求失败（{type(exc).__name__}）: {redact_proxy_error(exc, config)}"
        ) from None
    finally:
        if lease is not None:
            await lease.release()


async def close_plugin_http_pools(timeout=PLUGIN_HTTP_POOL_CLOSE_TIMEOUT):
    """停止接收新的借用，有界等待后关闭当前事件循环的插件会话池。"""
    loop = asyncio.get_running_loop()
    pool = _POOLS.get(loop)
    if pool is None:
        pool = PluginHttpPool(loop)
        _POOLS[loop] = pool
    return await pool.close(timeout=timeout)


def reset_plugin_http_pools():
    """插件重新初始化时丢弃上一代已关闭的会话池，允许重新借用。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    pool = _POOLS.get(loop)
    if pool is not None and pool.closed:
        del _POOLS[loop]


def openai_proxy_kwargs(config):
    proxy = configured_proxy(config)
    if not proxy:
        return {}  # Preserve the SDK's original environment/default behavior.
    from openai import DefaultAsyncHttpxClient
    return {"http_client": DefaultAsyncHttpxClient(proxy=proxy, trust_env=False)}


def download_proxy_args(config):
    proxy = configured_proxy(config)
    return ["--proxy", proxy] if proxy else []


async def close_plugin_clients(plugin, *, timeout=PLUGIN_HTTP_POOL_CLOSE_TIMEOUT):
    """Close only SDK clients owned by this plugin, never AstrBot providers."""
    for name in ("_embed_client", "_video_vision_client", "_image_vision_client", "_web_search_client"):
        client = getattr(plugin, name, None)
        setattr(plugin, name, None)
        if client is not None:
            try:
                await client.close()
            except Exception:
                pass
    return await close_plugin_http_pools(timeout=timeout)
