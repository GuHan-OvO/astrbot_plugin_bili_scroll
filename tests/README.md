# 跑测试

本目录有 80+ 个 `test_*.py`，全部是纯离线测试：不联网、不需要真装 B站 账号。
但 `core/` 会 `import astrbot` 与 `aiohttp`，所以要**用装了 AstrBot 的解释器**跑，
不能拿系统自带的 Python 直接跑（会 `ModuleNotFoundError: aiohttp`）。

## 一条命令

```pwsh
$repo = 'C:\Github\astrbot_plugin_bili_scroll'
$inst = '<AstrBot 实例根>'            # 例如 C:\Users\<你>\.astrbot_launcher\instances\<uuid>
$tmp  = New-Item -ItemType Directory -Path (Join-Path $env:TEMP "bili-test")
$env:PYTHONPATH = "$repo;$inst\core"  # 仓库根 + AstrBot 的 astrbot 包
$env:PYTHONDONTWRITEBYTECODE = '1'
Set-Location $tmp.FullName            # cwd 必须是空目录
& "$inst\venv\Scripts\python.exe" -m pytest "$repo\tests" -q *> "$tmp\pytest.log"
Get-Content "$tmp\pytest.log" -Tail 3
```

两个必须照做的点：

1. **cwd 用临时空目录**。`astrbot` 的 `get_astrbot_root()` 取 `os.getcwd()`，在仓库里跑会把
   `data/cmd_config.json`、`data/t2i_templates` 写进工作树。
2. **输出用 `*>` 重定向**，不要 `2>&1 |`。管道会让 PowerShell 把 `$LASTEXITCODE` 读成 1，假报失败。

## 期望输出

```
N passed, 6 failed, 1 skipped
```

那 6 条是**既有失败**（`test_p4p6.py` 4 条、`test_daily_diary_context.py` 2 条），在未改动的
`main` 上同样红，与任何改动无关。跑之前先拿干净 HEAD 跑一遍做对照，别把它当成回归。

## 不要做的事

- 不要加 `--import-mode=importlib`：`test_dedup.py`、`test_onboarding.py` 等靠
  `from test_xxx import 桩` 复用兄弟模块，换模式会整片 collection error。
- 不要在本目录 `pip install` 任何东西：依赖由 AstrBot 实例的 venv 提供。
