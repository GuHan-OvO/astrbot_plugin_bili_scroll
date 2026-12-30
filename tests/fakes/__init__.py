"""BiliBot 测试替身层（2026-12-30 实施计划阶段 0）。

只被测试使用，不进入插件运行路径。

- ``.http``           脚本化 HTTP 替身：在 ``plugin_http_session`` 层替换 aiohttp，
                       能区分「未派发 / 已派发未回执 / 断连 / 412 / 响应体损坏」，
                       并记录 attempts 与 dispatched 两个计数。
- ``.storage``        ``FaultyDatabase``：包住真实 ``Database``，对匹配的 SQL 注入
                       「写失败」或「条件 UPDATE 影响 0 行」。
- ``.companion_host`` ``FakeCompanionHost``：陪伴端 CEP v2 扩展门面的内存替身
                       （协商、注册、窗口授权、撤销、重载）。
"""

from .companion_host import FakeCompanionHost, ForkCompanionHost
from .http import FakeHttp, HttpOutcome, install_fake_http
from .storage import FaultyDatabase, FaultyConnection

__all__ = [
    "FakeCompanionHost",
    "ForkCompanionHost",
    "FakeHttp",
    "FaultyConnection",
    "FaultyDatabase",
    "HttpOutcome",
    "install_fake_http",
]
