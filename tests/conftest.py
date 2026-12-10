"""pytest 兜底：保证仓库根在 sys.path 上。

项目的测试大多自己 `sys.path.insert` 并把仓库根拼进路径，但 `tests/` 里还有
`from test_autonomous_ranges import _install_astrbot_stub` 这类兄弟模块复用，
依赖 pytest 默认的 prepend 导入模式。这里只补一条，让从任意 cwd 启动都能跑。
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
