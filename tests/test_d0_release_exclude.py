"""D0③ 发布物排除：pages/bilibot 的本地备份（*.bak*）与草稿不进仓库、不进发布归档。

仓库没有独立的发布/打包脚本，发布物走 Git（克隆或 git archive）。这里锁定两层可执行机制：

* `.gitignore`：本地历史 `.bak` / `.draft` 等文件不会被 `git add` 收进提交；
* `.gitattributes` 的 `export-ignore`：即使有人强制把备份/草稿提交了，`git archive`
  生成的发布归档也会剔除它们。

测试只对合成路径与临时仓库做操作，不读取、不修改、不删除任何真实 `.bak` 文件。
"""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 与 .gitignore / .gitattributes 的同名段对应：备份、草稿、临时改写本与备份目录。
EXCLUDED_PATHS = [
    # 备份（含历史命名 *.bak-*、*.bak.*、*.bak2 与备份目录）
    "pages/bilibot/app.js.bak",
    "pages/bilibot/app.js.bak-20261106_220933",
    "pages/bilibot/app.js.bak-20261108_132957",
    "pages/bilibot/app.js.bak-taste-20261106_224630",
    "pages/bilibot/design/studio.css.bak",
    "pages/bilibot/design/studio.css.bak-1",
    "pages/bilibot/design/studio.css.bak.1",
    "pages/bilibot/design/studio.css.bak2",
    "pages/bilibot/design/base.css.bak-flow-20261107_023516",
    "pages/bilibot/design.bak-glass-20261107_021125/studio.css",
    "pages/bilibot/design.bak-glass-20261107_021125/nested/tokens.css",
    # 草稿与工作副本（英文后缀 / draft- 前缀 / 中文「草稿」）
    "pages/bilibot/design/studio.css.draft",
    "pages/bilibot/design/studio.draft.css",
    "pages/bilibot/design/studio.css.draft-2",
    "pages/bilibot/design/studio.css.wip",
    "pages/bilibot/design/studio.css.wip.2",
    "pages/bilibot/draft-index.html",
    "pages/bilibot/草稿-新首页.html",
    "pages/bilibot/新首页草稿.html",
    "pages/bilibot/design/草稿/studio.css",
    # 临时改写本 / 编辑器残留
    "pages/bilibot/index.html.orig",
    "pages/bilibot/design/tokens.css.tmp",
    "pages/bilibot/design/tokens.css~",
]

# 正常源码与资源必须保留：排除规则不能误伤发布所需文件。
KEPT_PATHS = [
    "pages/bilibot/index.html",
    "pages/bilibot/app.js",
    "pages/bilibot/icons.js",
    "pages/bilibot/DESIGN.md",
    "pages/bilibot/assets/logo.png",
    "pages/bilibot/design/tokens.css",
    "pages/bilibot/design/base.css",
    "pages/bilibot/design/shell.css",
    "pages/bilibot/design/components.css",
    "pages/bilibot/design/pages.css",
    "pages/bilibot/design/studio.css",
    "pages/bilibot/design/motion.css",
    "pages/bilibot/design/motion-pro.css",
    "pages/bilibot/views/history.js",
    "pages/bilibot/views/selftest.js",
    ".astrbot-plugin/i18n/zh-CN.json",
    "metadata.yaml",
]


def _git(cwd: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({result.returncode})\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


def _ignored(paths: list[str], cwd: Path = ROOT) -> list[str]:
    """返回被 .gitignore 命中的路径；--no-index 允许用不存在的合成路径做校验。"""
    result = _git(cwd, "check-ignore", "--no-index", "--", *paths)
    assert result.returncode in (0, 1), result.stderr
    return [line for line in result.stdout.splitlines() if line]


def _attr_export_ignore(paths: list[str], cwd: Path = ROOT) -> dict[str, str]:
    result = _git(cwd, "check-attr", "export-ignore", "--", *paths, check=True)
    attrs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        path, _, value = line.rpartition(": export-ignore: ")
        assert path, f"无法解析 check-attr 输出：{line!r}"
        attrs[path] = value
    return attrs


def test_gitignore_excludes_bilibot_backups_and_drafts():
    ignored = _ignored(EXCLUDED_PATHS)
    missing = [path for path in EXCLUDED_PATHS if path not in ignored]
    assert not missing, f".gitignore 未覆盖：{missing}"

    kept_ignored = _ignored(KEPT_PATHS)
    assert not kept_ignored, f".gitignore 误伤正常源码/资源：{kept_ignored}"


def test_gitattributes_export_ignore_excludes_backups_and_drafts():
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "export-ignore" in attributes
    attrs = _attr_export_ignore(EXCLUDED_PATHS + KEPT_PATHS + ["pages/bilibot/design.bak-glass-20261107_021125"])
    for path in EXCLUDED_PATHS:
        assert attrs.get(path) == "set", f".gitattributes 未对 {path} 设置 export-ignore：{attrs.get(path)!r}"
    assert attrs.get("pages/bilibot/design.bak-glass-20261107_021125") == "set"
    for path in KEPT_PATHS:
        assert attrs.get(path) == "unspecified", f".gitattributes 误伤 {path}：{attrs.get(path)!r}"


def test_repo_tracks_no_bilibot_backup_or_draft():
    result = _git(ROOT, "ls-files", "-z", "--", "pages/bilibot", check=True)
    tracked = [name for name in result.stdout.split("\0") if name]
    assert "pages/bilibot/app.js" in tracked and "pages/bilibot/index.html" in tracked
    suspicious = [
        name
        for name in tracked
        if any(marker in name for marker in (".bak", ".draft", ".wip", "草稿", ".orig", ".tmp", "~"))
    ]
    assert not suspicious, f"仓库不应跟踪 bilibot 备份/草稿：{suspicious}"


def _write(repo: Path, relative: str, content: str = "/* synthetic */\n") -> None:
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_git_add_and_git_archive_exclude_synthetic_backups(tmp_path):
    if shutil.which("git") is None:  # pragma: no cover - 开发机与外层任务都有 git
        raise AssertionError("需要 git 才能验证发布排除机制")
    repo = tmp_path / "plugin"
    repo.mkdir()
    shutil.copyfile(ROOT / ".gitignore", repo / ".gitignore")
    shutil.copyfile(ROOT / ".gitattributes", repo / ".gitattributes")

    for path in KEPT_PATHS:
        _write(repo, path)
    # 模拟真实但不应发布的本地文件（含主仓库实际出现过的设计备份目录）
    synthetic_excluded = EXCLUDED_PATHS + ["pages/bilibot/design.bak-glass-20261107_021125/whatever.css"]
    for path in synthetic_excluded:
        _write(repo, path)

    _git(repo, "init", "-q", check=True)
    _git(repo, "config", "user.name", "d0-release-exclude-test", check=True)
    _git(repo, "config", "user.email", "d0-release-exclude-test@example.invalid", check=True)

    # 第一层：普通 git add 就不会收进备份/草稿/临时文件
    _git(repo, "add", "-A", check=True)
    staged = [name for name in _git(repo, "diff", "--cached", "--name-only", "-z", check=True).stdout.split("\0") if name]
    for path in KEPT_PATHS:
        assert path in staged, f"正常文件未被 git add：{path}"
    for path in synthetic_excluded:
        assert path not in staged, f".gitignore 未拦住 git add：{path}"

    # 第二层：即使强制把备份/草稿提交进仓库，git archive 也按 .gitattributes 剔除
    _git(repo, "add", "-f", "-A", check=True)
    _git(repo, "commit", "-q", "-m", "test: synthetic release exclude", check=True)
    archive = tmp_path / "release.zip"
    _git(repo, "archive", "--format=zip", "-o", str(archive), "HEAD", check=True)

    with zipfile.ZipFile(archive) as bundle:
        names = set(bundle.namelist())
    missing_kept = [path for path in KEPT_PATHS if path not in names]
    assert not missing_kept, f"发布归档缺少正常文件：{missing_kept}"
    leaked = [path for path in synthetic_excluded if path in names]
    assert not leaked, f"发布归档泄漏备份/草稿：{leaked}"
    # 目录形式的备份（design.bak-*）不能整目录带出子文件
    assert not any("design.bak-" in name for name in names)
