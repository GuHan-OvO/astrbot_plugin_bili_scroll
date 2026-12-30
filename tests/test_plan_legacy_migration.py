"""A1/A5 遗留数据离线迁移：只读 plan、强制备份的可逆 watch_id 回填、回滚与 CLI。"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import config, evidence, identity, legacy_migration as lm, watch_log  # noqa: E402


MODERN_WID = "w_existing_main_0001"
ARCH_WID = "w_existing_arch_0001"

# 以下全部是虚构测试数据，字段形状按实例实际 JSON 结构构造。
MAIN_WATCH = [
    {
        "time": "2026-10-01 10:00:00", "bvid": "BVlegacy000001", "title": "旧记录甲",
        "up_name": "测试UP", "score": 7, "mood": "平静", "comment": "旧评论",
        "review": "旧感想", "actions": [], "source": "recommend",
        "analysis_basis": "subtitles", "content_analyzed": True,
        "content_summary": "真实字幕摘要甲",
    },
    {
        "time": "2026-10-02 11:00:00", "bvid": "BVmodern000001", "title": "新记录乙",
        "up_name": "测试UP", "score": 8, "mood": "开心", "comment": "新评论",
        "review": "新感想", "actions": ["like"], "source": "proactive",
        "analysis_basis": "video_media", "content_analyzed": True,
        "content_summary": "真实画面摘要乙", "watch_id": MODERN_WID,
    },
    {
        "time": "2026-10-03 12:00:00", "bvid": "BVambig0000001", "title": "重复旧记录一",
        "score": 6, "source": "recommend",
    },
    {
        "time": "2026-10-03 12:00:00", "bvid": "bvambig0000001", "title": "重复旧记录二",
        "score": 4, "source": "search",
    },
    {
        "time": "2026-10-04 13:00:00", "bvid": "BVpreview000001", "title": "仅预览旧记录",
        "score": 3, "source": "group_share", "analysis_basis": "metadata",
        "content_analyzed": False, "record_kind": "preview",
    },
    {
        "time": "2026-10-05 14:00:00", "bvid": "BVuntagged00001", "title": "无标签旧记录",
        "score": 5, "source": "recommend", "analysis": "无标签旧摘要",
    },
    {
        "time": "2026-10-06 15:00:00", "bvid": "BVempty00000001", "title": "空摘要旧记录",
        "score": 6, "source": "recommend", "analysis_basis": "video_media",
        "content_analyzed": True,
    },
]

ARCHIVE_AUG = [
    {
        "time": "2026-08-10 09:00:00", "bvid": "BVarchived00001", "title": "归档旧记录丙",
        "up_name": "归档UP", "score": 9, "mood": "开心", "comment": "好用",
        "source": "recommend", "analysis_basis": "video_media",
        "content_summary": "真实归档摘要丙",
    },
    {
        "time": "2026-08-11 09:00:00", "bvid": "BVarchived00002", "title": "归档新记录丁",
        "score": 7, "source": "proactive", "analysis_basis": "subtitles",
        "content_analyzed": True, "content_summary": "真实归档摘要丁",
        "watch_id": ARCH_WID,
    },
    {
        "time": "2026-08-12 09:00:00", "bvid": "BVarchpreview001", "title": "归档预览记录",
        "score": 2, "source": "group_share", "analysis_basis": "metadata",
        "content_analyzed": False, "record_kind": "preview",
    },
]

VIDEO_MEMORY = {
    "BVvideoValid0001": {
        "bvid": "BVvideoValid0001", "title": "有效视频记忆", "analysis": "真实画面摘要",
        "summary": "有效摘要", "time": "2026-10-01 10:00:00",
        "analysis_basis": "video_media", "content_analyzed": True,
        "content_summary": "真实画面摘要", "source": "video_analysis",
    },
    "BVvideoPreview01": {
        "bvid": "BVvideoPreview01", "title": "预览记忆", "analysis": "根据标题猜测",
        "record_kind": "preview", "source": "group_share",
    },
    "BVvideoMeta00001": {
        "bvid": "BVvideoMeta00001", "title": "旧元数据记忆", "analysis": "按标题生成",
        "analysis_basis": "metadata", "content_analyzed": False, "source": "video_analysis",
    },
    "BVvideoUntag0001": {
        "bvid": "BVvideoUntag0001", "title": "无标签旧视频记忆",
        "analysis": "无标签旧摘要", "summary": "旧摘要", "time": "2026-09-01 10:00:00",
    },
    "BVvideoTrace001": {
        "bvid": "BVvideoTrace001", "title": "痕迹占位摘要",
        "analysis": "曾经看过该视频，细节已经淡忘", "analysis_basis": "video_media",
        "content_analyzed": True,
    },
    "BVvideoTrivial01": {"bvid": "BVvideoTrivial01", "title": "只有标题的空记录"},
    "not_a_dict_key": "ignored-non-dict",
}

EXTERNAL_MEMORY = {
    "BVexternal00001": {
        "title": "外部无标签摘要", "up_name": "外部UP", "description": "无标签外部描述",
        "score": 7, "watched_at": "2026-09-10 10:00:00",
    },
    "BVexternal00002": {
        "title": "外部有效摘要", "description": "真实画面描述",
        "analysis_basis": "video_media", "content_analyzed": True,
        "watched_at": "2026-09-11 10:00:00",
    },
    "BVexternalEmpty1": {"title": "外部空记录", "description": ""},
}

MEMORY = [
    {
        "rpid": "r1", "thread_id": "proactive_watch:1", "time": "2026-10-01 10:00:00",
        "source": "bilibili", "memory_type": "video", "bvid": "BVsemanticValid1",
        "video_summary": "真实语义摘要", "analysis_basis": "subtitles",
        "content_analyzed": True, "text": "[视频]真实语义摘要",
    },
    {
        "rpid": "r2", "thread_id": "proactive_watch:2", "time": "2026-10-02 10:00:00",
        "source": "bilibili", "memory_type": "video", "bvid": "BVsemanticUntag1",
        "video_summary": "无标签语义摘要", "text": "[视频]无标签语义摘要",
    },
    {
        "rpid": "r3", "thread_id": "group_share:3", "time": "2026-10-03 10:00:00",
        "source": "bilibili", "memory_type": "video", "bvid": "BVsemanticPrev01",
        "text": "群聊预览摘要", "record_kind": "preview", "content_analyzed": False,
    },
    {
        "rpid": "r4", "thread_id": "group_share:4", "time": "2026-10-04 10:00:00",
        "source": "bilibili", "memory_type": "chat", "bvid": "BVchatIgnored001",
        "text": "聊天记忆",
    },
    {
        "rpid": "r5", "thread_id": "dynamic:5", "time": "2026-10-05 10:00:00",
        "source": "bilibili", "memory_type": "dynamic", "text": "动态记忆",
    },
    "non-dict-entry",
]

SEEN_VIDEOS = {
    "BVseen000000001": {
        "bvid": "BVseen000000001", "first_seen_at": "2026-08-01 10:00:00",
        "last_related_at": "2026-08-02 10:00:00", "watch_count": 2,
        "title": "去重甲", "owner_mid": "1", "tname": "测试", "source": "recommend",
    },
    "BVseen000000002": {
        "bvid": "BVseen000000002", "first_seen_at": "2026-08-03 10:00:00",
        "last_related_at": "2026-08-04 10:00:00", "watch_count": 1,
        "title": "去重乙", "source": "proactive",
    },
}


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)


def build_fixture(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(root / "watch_log.json", copy.deepcopy(MAIN_WATCH))
    archive = root / "watch_log_archive"
    _write_json(archive / "2026-08.json", copy.deepcopy(ARCHIVE_AUG))
    (archive / "notes.txt").write_text("不是月档，必须忽略", encoding="utf-8")
    _write_json(root / "video_memory.json", copy.deepcopy(VIDEO_MEMORY))
    _write_json(root / "external_memory.json", copy.deepcopy(EXTERNAL_MEMORY))
    _write_json(root / "seen_videos.json", copy.deepcopy(SEEN_VIDEOS))
    _write_json(root / "memory.json", copy.deepcopy(MEMORY))
    _write_json(root / "preference_state.json", {
        "updated_at": "2026-10-01", "current": [{"preference_key": "测试偏好"}], "changes": [],
    })
    (root / "unrelated.json").write_text('{"keep": true}\n', encoding="utf-8")


def snapshot_tree(root: Path) -> dict:
    result = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_file():
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        elif path.is_dir():
            result[rel + "/"] = "<dir>"
    return result


def read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def same_path(left, right) -> bool:
    """Windows 临时目录可能拿到 8.3 短路径；按真实路径比较。"""
    def norm(value):
        return os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(value))))

    return norm(left) == norm(right)


class _FakePlugin:
    """给现有 evidence.audit_polluted_watch_records 用的只读替身。"""

    def __init__(self, files, memory):
        self.files = files
        self._memory = memory

    def _load_json(self, path, default=None):
        name = os.path.basename(str(path))
        return copy.deepcopy(self.files.get(name, default))


class FileLayoutTests(unittest.TestCase):
    def test_文件布局常量与config一致(self):
        pairs = [
            (lm.WATCH_LOG_REL, config.WATCH_LOG_FILE),
            (lm.VIDEO_MEMORY_REL, config.VIDEO_MEMORY_FILE),
            (lm.EXTERNAL_MEMORY_REL, config.EXTERNAL_MEMORY_FILE),
            (lm.SEEN_VIDEOS_REL, config.SEEN_VIDEOS_FILE),
            (lm.SEMANTIC_MEMORY_REL, config.MEMORY_FILE),
        ]
        for rel, absolute in pairs:
            with self.subTest(rel=rel):
                expected = os.path.relpath(absolute, config.DATA_DIR).replace(os.sep, "/")
                self.assertEqual(rel, expected)
        self.assertEqual(lm.WATCH_LOG_ARCHIVE_REL, watch_log.ARCHIVE_DIRNAME)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "data"
        build_fixture(self.root)
        self.before = snapshot_tree(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_默认plan只读且计数与建议编号正确(self):
        report = lm.plan(self.root)
        self.assertEqual(snapshot_tree(self.root), self.before, "plan 不能写任何文件")
        self.assertTrue(report["ok"])
        self.assertTrue(report["read_only"])
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["mode"], "plan")
        self.assertEqual(report["tool"], "bili-legacy-migration")
        self.assertEqual(report["schema_version"], 1)

        wl = report["watch_log"]
        self.assertEqual(wl["total"], 10)
        self.assertEqual(wl["with_watch_id"], 2)
        self.assertEqual(wl["missing_watch_id"], 8)
        self.assertEqual(wl["deterministic"], 6)
        self.assertEqual(wl["ambiguous"], 2)
        self.assertEqual(wl["ambiguous_reasons"], {"same_time_bvid": 2})
        self.assertEqual(wl["non_dict_entries"], 0)
        self.assertTrue(wl["archive_dir_exists"])

        files = {entry["path"]: entry for entry in wl["files"]}
        self.assertEqual(set(files), {"watch_log.json", "watch_log_archive/2026-08.json"})
        raw_main = read_bytes(self.root / "watch_log.json")
        raw_arch = read_bytes(self.root / "watch_log_archive" / "2026-08.json")
        self.assertEqual(files["watch_log.json"]["sha256"], sha256_bytes(raw_main))
        self.assertEqual(files["watch_log.json"]["bytes"], len(raw_main))
        self.assertEqual(files["watch_log.json"]["entries"], 7)
        self.assertEqual(files["watch_log.json"]["deterministic"], 4)
        self.assertEqual(files["watch_log.json"]["ambiguous"], 2)
        self.assertEqual(files["watch_log.json"]["with_watch_id"], 1)
        self.assertEqual(files["watch_log_archive/2026-08.json"]["sha256"], sha256_bytes(raw_arch))
        self.assertEqual(files["watch_log_archive/2026-08.json"]["entries"], 3)
        self.assertEqual(files["watch_log_archive/2026-08.json"]["deterministic"], 2)
        self.assertEqual(files["watch_log_archive/2026-08.json"]["ambiguous"], 0)

        items = {(item["file"], item["index"]): item for item in wl["items"]}
        self.assertEqual(len(items), 10)
        for index in (0, 4, 5, 6):
            item = items[("watch_log.json", index)]
            self.assertTrue(item["legacy"])
            self.assertFalse(item["ambiguous"])
            self.assertEqual(item["watch_id"], "")
            self.assertEqual(item["proposed_watch_id"], identity.legacy_watch_id(MAIN_WATCH[index]))
            self.assertTrue(item["proposed_watch_id"].startswith("legacy:"))
        for index in (2, 3):
            item = items[("watch_log.json", index)]
            self.assertTrue(item["legacy"])
            self.assertTrue(item["ambiguous"])
            self.assertEqual(item["proposed_watch_id"], "")
            self.assertEqual(item["watch_id"], "")
            self.assertEqual(item["ambiguous_reason"], "same_time_bvid")
        existing = items[("watch_log.json", 1)]
        self.assertFalse(existing["legacy"])
        self.assertFalse(existing["ambiguous"])
        self.assertEqual(existing["watch_id"], MODERN_WID)
        self.assertEqual(existing["proposed_watch_id"], "")
        self.assertEqual(existing["reason"], "已有 watch_id")
        for index, source in ((0, ARCHIVE_AUG[0]), (2, ARCHIVE_AUG[2])):
            item = items[("watch_log_archive/2026-08.json", index)]
            self.assertTrue(item["legacy"])
            self.assertFalse(item["ambiguous"])
            self.assertEqual(item["proposed_watch_id"], identity.legacy_watch_id(source))
        arch_existing = items[("watch_log_archive/2026-08.json", 1)]
        self.assertFalse(arch_existing["legacy"])
        self.assertEqual(arch_existing["watch_id"], ARCH_WID)

    def test_污染清单按来源计数与明细(self):
        report = lm.plan(self.root)
        p = report["pollution"]
        self.assertTrue(p["read_only"])
        self.assertEqual(p["total"], 15)
        self.assertEqual(p["suspected_total"], 13)
        self.assertEqual(p["manual_review"], {"seen_videos": 2})
        self.assertEqual(p["by_source"], {
            "watch_log": 6, "video_memory": 4, "external_memory": 1,
            "semantic_memory": 2, "seen_videos": 2,
        })
        self.assertEqual(p["by_reason"], {
            "preview_record": 5,
            "no_positive_basis:untagged": 6,
            "empty_content": 1,
            "trace_only_or_placeholder": 1,
            "manual_review_only": 2,
        })
        self.assertEqual(sum(p["by_source"].values()), p["total"])
        self.assertEqual(sum(p["by_reason"].values()), p["total"])
        self.assertEqual(len(p["records"]), p["total"])
        for row in p["records"]:
            for key in ("source", "bvid", "time", "watch_id", "reason", "reason_code", "status", "detail"):
                self.assertIn(key, row)

        listed = {(row["source"], row["bvid"]) for row in p["records"]}
        for source, bvid in (
            ("watch_log", MAIN_WATCH[0]["bvid"]),
            ("watch_log", MAIN_WATCH[1]["bvid"]),
            ("watch_log", ARCHIVE_AUG[0]["bvid"]),
            ("watch_log", ARCHIVE_AUG[1]["bvid"]),
            ("video_memory", "BVvideoValid0001"),
            ("external_memory", "BVexternal00002"),
            ("semantic_memory", "BVsemanticValid1"),
            ("video_memory", "BVvideoTrivial01"),
            ("external_memory", "BVexternalEmpty1"),
        ):
            self.assertNotIn((source, bvid), listed)

        watch_rows = [row for row in p["records"] if row["source"] == "watch_log"]
        self.assertEqual(len(watch_rows), 6)
        archived_preview = [row for row in watch_rows if row["bvid"] == "BVarchpreview001"]
        self.assertEqual(len(archived_preview), 1)
        self.assertEqual(archived_preview[0]["file"], "watch_log_archive/2026-08.json")
        self.assertEqual(archived_preview[0]["reason"], "preview_record")
        self.assertEqual(archived_preview[0]["index"], 2)

        by_src_bvid = {(row["source"], row["bvid"]): row for row in p["records"]}
        preview = by_src_bvid[("watch_log", "BVpreview000001")]
        self.assertEqual(preview["reason"], "preview_record")
        self.assertEqual(preview["reason_code"], "preview_record")
        self.assertEqual(preview["detail"], "仅预览旧记录")
        self.assertEqual(preview["file"], "watch_log.json")
        empty = by_src_bvid[("watch_log", "BVempty00000001")]
        self.assertEqual(empty["reason"], "无正向内容证据(analysis_basis=video_media)")
        self.assertEqual(empty["reason_code"], "empty_content")
        untagged = by_src_bvid[("watch_log", "BVuntagged00001")]
        self.assertEqual(untagged["reason"], "无正向内容证据(analysis_basis=untagged)")
        self.assertEqual(untagged["reason_code"], "no_positive_basis:untagged")
        meta = by_src_bvid[("video_memory", "BVvideoMeta00001")]
        self.assertEqual(meta["reason"], "preview_record")
        self.assertEqual(meta["status"], "video_analysis")
        trace = by_src_bvid[("video_memory", "BVvideoTrace001")]
        self.assertEqual(trace["reason"], "无正向内容证据(analysis_basis=video_media)")
        self.assertEqual(trace["reason_code"], "trace_only_or_placeholder")
        ext = by_src_bvid[("external_memory", "BVexternal00001")]
        self.assertEqual(ext["reason"], "无正向内容证据(analysis_basis=untagged)")
        self.assertEqual(ext["time"], "2026-09-10 10:00:00")
        sem_untag = by_src_bvid[("semantic_memory", "BVsemanticUntag1")]
        self.assertEqual(sem_untag["reason_code"], "no_positive_basis:untagged")
        self.assertEqual(sem_untag["detail"], "[视频]无标签语义摘要")
        sem_prev = by_src_bvid[("semantic_memory", "BVsemanticPrev01")]
        self.assertEqual(sem_prev["reason"], "preview_record")
        self.assertEqual(sem_prev["reason_code"], "preview_record")
        seen = [row for row in p["records"] if row["source"] == "seen_videos"]
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(row["reason_code"] == "manual_review_only" for row in seen))
        self.assertTrue(all("去重账本仅有观看痕迹" in row["reason"] for row in seen))
        self.assertNotIn(("semantic_memory", "BVchatIgnored001"), listed)

    def test_与现有只读审计同口径(self):
        plugin = _FakePlugin({
            "watch_log.json": copy.deepcopy(MAIN_WATCH),
            "video_memory.json": copy.deepcopy(VIDEO_MEMORY),
            "external_memory.json": copy.deepcopy(EXTERNAL_MEMORY),
            "seen_videos.json": copy.deepcopy(SEEN_VIDEOS),
        }, copy.deepcopy(MEMORY))
        old = evidence.audit_polluted_watch_records(plugin)
        new = lm.audit_pollution(self.root)
        self.assertTrue(old["read_only"])
        self.assertTrue(new["read_only"])

        def sig(row):
            return (
                row["source"], row["bvid"], row["time"], row["watch_id"],
                row["reason"], row["status"], row["detail"],
            )

        # 现有审计只看主档；离线工具额外覆盖月档，这里主档部分逐项对齐。
        offline_main = [
            row for row in new["records"]
            if row["source"] != "watch_log" or row.get("file") == "watch_log.json"
        ]
        self.assertEqual(sorted(map(sig, offline_main)), sorted(map(sig, old["records"])))
        self.assertEqual(len(offline_main), old["total"])
        self.assertEqual(dict(Counter(row["source"] for row in offline_main)), old["by_source"])
        self.assertEqual(len(new["records"]) - len(offline_main), 1, "月档里的污染记录也要列出")
        self.assertEqual(snapshot_tree(self.root), self.before)

    def test_空目录与缺文件(self):
        empty = self.base / "empty"
        empty.mkdir()
        report = lm.plan(empty)
        self.assertTrue(report["ok"])
        wl = report["watch_log"]
        self.assertEqual(
            (wl["total"], wl["with_watch_id"], wl["missing_watch_id"], wl["deterministic"], wl["ambiguous"]),
            (0, 0, 0, 0, 0),
        )
        self.assertFalse(wl["archive_dir_exists"])
        self.assertEqual(len(wl["files"]), 1)
        self.assertFalse(wl["files"][0]["exists"])
        self.assertEqual(wl["items"], [])
        self.assertEqual(report["pollution"]["total"], 0)
        self.assertEqual(report["pollution"]["records"], [])
        self.assertEqual(set(report["pollution"]["by_source"].values()), {0})
        self.assertEqual(list(empty.iterdir()), [], "空目录不能被写入任何东西")

        missing = self.base / "does-not-exist"
        with self.assertRaises(lm.DataDirError) as ctx:
            lm.plan(missing)
        self.assertEqual(ctx.exception.code, "data_dir_unavailable")
        self.assertFalse(missing.exists())

        partial = self.base / "partial"
        partial.mkdir()
        _write_json(partial / "video_memory.json", copy.deepcopy(VIDEO_MEMORY))
        report = lm.plan(partial)
        self.assertEqual(report["watch_log"]["total"], 0)
        self.assertEqual(report["pollution"]["by_source"], {
            "watch_log": 0, "video_memory": 4, "external_memory": 0,
            "semantic_memory": 0, "seen_videos": 0,
        })
        self.assertEqual(set(path.name for path in partial.iterdir()), {"video_memory.json"})

    def test_坏JSON与错误顶层类型报错且不写(self):
        cases = [
            ("bad_watch.json", "watch_log.json", b'[{"time": "2026-10-01"', "watch_log.json"),
            ("wrong_watch_type", "watch_log.json", b"{}", "watch_log.json"),
            ("bad_video", "video_memory.json", b"{not json", "video_memory.json"),
            ("wrong_memory_type", "memory.json", b"{}", "memory.json"),
            ("bad_archive", "watch_log_archive/2026-08.json", b"oops", "watch_log_archive/2026-08.json"),
            ("wrong_seen_type", "seen_videos.json", b"[]", "seen_videos.json"),
            ("wrong_external_type", "external_memory.json", b"[]", "external_memory.json"),
            ("bad_utf8", "memory.json", b"\xff\xfe\x00", "memory.json"),
        ]
        for name, rel, raw, expected_path in cases:
            with self.subTest(case=name):
                case_dir = self.base / name
                case_dir.mkdir()
                target = case_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
                before = snapshot_tree(case_dir)
                with self.assertRaises(lm.DataFormatError) as ctx:
                    lm.plan(case_dir)
                self.assertEqual(ctx.exception.code, "invalid_json_or_shape")
                self.assertEqual(ctx.exception.path, expected_path)
                self.assertEqual(snapshot_tree(case_dir), before)
                if rel.endswith("watch.json") and raw.startswith(b"[{"):
                    self.assertIn("line", ctx.exception.to_dict())
                    self.assertIn("column", ctx.exception.to_dict())

    def test_跨主档月档同time_bvid重复标ambiguous(self):
        case_dir = self.base / "cross_dup"
        case_dir.mkdir()
        main = [{"time": "2026-10-01 10:00:00", "bvid": "BVcrossdup00001", "title": "主档旧记录"}]
        arch = [{"time": "2026-10-01 10:00:00", "bvid": "bvcrossdup00001", "title": "月档旧记录"}]
        unique = [{"time": "2026-10-02 10:00:00", "bvid": "BVunique0000001", "title": "唯一旧记录"}]
        _write_json(case_dir / "watch_log.json", main + unique)
        _write_json(case_dir / "watch_log_archive" / "2026-09.json", arch)
        report = lm.plan(case_dir)
        wl = report["watch_log"]
        self.assertEqual((wl["total"], wl["missing_watch_id"], wl["deterministic"], wl["ambiguous"]), (3, 3, 1, 2))
        self.assertEqual(wl["ambiguous_reasons"], {"same_time_bvid": 2})
        items = {(item["file"], item["index"]): item for item in wl["items"]}
        self.assertTrue(items[("watch_log.json", 0)]["ambiguous"])
        self.assertTrue(items[("watch_log_archive/2026-09.json", 0)]["ambiguous"])
        self.assertEqual(items[("watch_log.json", 0)]["proposed_watch_id"], "")
        self.assertFalse(items[("watch_log.json", 1)]["ambiguous"])
        self.assertTrue(items[("watch_log.json", 1)]["proposed_watch_id"].startswith("legacy:"))

    def test_legacy编号与已有watch_id冲突标ambiguous不写(self):
        case_dir = self.base / "id_conflict"
        case_dir.mkdir()
        candidate = {
            "time": "2026-11-01 10:00:00", "bvid": "BVconflict00001",
            "title": "待回填冲突", "source": "recommend",
        }
        proposed = identity.legacy_watch_id(candidate)
        existing = {
            "time": "2026-11-02 10:00:00", "bvid": "BVother00000001", "title": "已有编号记录",
            "watch_id": proposed, "analysis_basis": "subtitles", "content_analyzed": True,
            "content_summary": "有效摘要",
        }
        _write_json(case_dir / "watch_log.json", [existing, candidate])
        before = snapshot_tree(case_dir)
        report = lm.plan(case_dir)
        wl = report["watch_log"]
        self.assertEqual((wl["total"], wl["with_watch_id"], wl["missing_watch_id"]), (2, 1, 1))
        self.assertEqual((wl["deterministic"], wl["ambiguous"]), (0, 1))
        self.assertEqual(wl["ambiguous_reasons"], {"legacy_id_conflict": 1})
        item = next(it for it in wl["items"] if it["index"] == 1)
        self.assertTrue(item["ambiguous"])
        self.assertEqual(item["ambiguous_reason"], "legacy_id_conflict")
        self.assertEqual(item["proposed_watch_id"], "")
        self.assertIn("冲突", item["reason"])
        backup_parent = self.base / "id_conflict_backups"
        applied = lm.apply_watch_ids(case_dir, backup_root=backup_parent)
        self.assertEqual(applied["status"], "no_changes")
        self.assertEqual(applied["applied"], 0)
        self.assertEqual(applied["backup_dir"], None)
        self.assertFalse(backup_parent.exists())
        self.assertEqual(len(applied["skipped_ambiguous"]), 1)
        self.assertEqual(applied["skipped_ambiguous"][0]["ambiguous_reason"], "legacy_id_conflict")
        self.assertEqual(snapshot_tree(case_dir), before)

    def test_两个候选同legacy编号冲突也标ambiguous(self):
        case_dir = self.base / "dup_legacy"
        case_dir.mkdir()
        _write_json(case_dir / "watch_log.json", [
            {"time": "2026-11-01 10:00:00", "bvid": "BVdup00000000001", "title": "候选一"},
            {"time": "2026-11-02 10:00:00", "bvid": "BVdup00000000002", "title": "候选二"},
        ])
        with patch.object(identity, "legacy_watch_id", return_value="legacy:forcedcollision0"):
            report = lm.plan(case_dir)
        wl = report["watch_log"]
        self.assertEqual((wl["deterministic"], wl["ambiguous"]), (0, 2))
        self.assertEqual(wl["ambiguous_reasons"], {"legacy_id_duplicate": 2})
        self.assertTrue(all(item["ambiguous"] for item in wl["items"]))
        self.assertTrue(all(item["proposed_watch_id"] == "" for item in wl["items"]))


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "data"
        build_fixture(self.root)
        self.before = snapshot_tree(self.root)
        self.raw_before = {
            rel: read_bytes(self.root / rel)
            for rel in ("watch_log.json", "watch_log_archive/2026-08.json")
        }

    def tearDown(self):
        self._tmp.cleanup()

    def test_apply缺备份参数或备份在数据目录内一律拒绝且不写(self):
        with self.assertRaises(lm.BackupRequiredError) as ctx:
            lm.apply_watch_ids(self.root)
        self.assertEqual(ctx.exception.code, "backup_required")
        self.assertEqual(ctx.exception.exit_code, 2)
        with self.assertRaises(lm.BackupRequiredError):
            lm.apply_watch_ids(self.root, backup_root="   ")
        with self.assertRaises(lm.UsageError):
            lm.apply_watch_ids(self.root, backup_root=self.base / "b1", backup_dir=self.base / "b2")
        inner = self.root / "inner_backups"
        with self.assertRaises(lm.BackupError) as ctx:
            lm.apply_watch_ids(self.root, backup_root=inner)
        self.assertEqual(ctx.exception.code, "backup_failed")
        self.assertFalse(inner.exists(), "拒绝前不能先在 data_dir 里建目录")
        self.assertEqual(snapshot_tree(self.root), self.before)
        self.assertFalse((self.base / "b1").exists())
        self.assertFalse((self.base / "b2").exists())

    def test_apply仅补确定性id并保留字段顺序内容(self):
        backups = self.base / "backups"
        report = lm.apply_watch_ids(self.root, backup_root=backups)
        self.assertTrue(report["ok"])
        self.assertEqual(report["operation"], "apply-watch-ids")
        self.assertEqual(report["status"], "applied")
        self.assertEqual(report["applied"], 6)
        self.assertEqual(report["before"]["total"], 10)
        self.assertEqual(report["before"]["with_watch_id"], 2)
        self.assertEqual(report["before"]["missing_watch_id"], 8)
        self.assertEqual(report["before"]["deterministic"], 6)
        self.assertEqual(report["before"]["ambiguous"], 2)
        self.assertEqual(report["after"]["total"], 10)
        self.assertEqual(report["after"]["with_watch_id"], 8)
        self.assertEqual(report["after"]["missing_watch_id"], 2)
        self.assertEqual(report["after"]["deterministic"], 0)
        self.assertEqual(report["after"]["ambiguous"], 2)
        self.assertEqual(report["after"]["ambiguous_reasons"], {"same_time_bvid": 2})
        self.assertEqual(len(report["applied_items"]), 6)
        self.assertEqual(len(report["skipped_ambiguous"]), 2)
        self.assertEqual(
            {(row["file"], row["index"]) for row in report["skipped_ambiguous"]},
            {("watch_log.json", 2), ("watch_log.json", 3)},
        )
        self.assertTrue(all(row["ambiguous_reason"] == "same_time_bvid" for row in report["skipped_ambiguous"]))

        changed = {entry["path"]: entry for entry in report["changed_files"]}
        self.assertEqual(set(changed), {"watch_log.json", "watch_log_archive/2026-08.json"})
        self.assertEqual(changed["watch_log.json"]["applied"], 4)
        self.assertEqual(changed["watch_log_archive/2026-08.json"]["applied"], 2)
        self.assertEqual(changed["watch_log.json"]["entries"], 7)
        self.assertEqual(changed["watch_log_archive/2026-08.json"]["entries"], 3)
        self.assertEqual(report["unchanged_files"], [])

        for rel, original in (
            ("watch_log.json", MAIN_WATCH),
            ("watch_log_archive/2026-08.json", ARCHIVE_AUG),
        ):
            now_raw = read_bytes(self.root / rel)
            now = json.loads(now_raw.decode("utf-8"))
            self.assertEqual(len(now), len(original))
            self.assertEqual(
                [(entry.get("time"), entry.get("bvid"), entry.get("title")) for entry in now],
                [(entry.get("time"), entry.get("bvid"), entry.get("title")) for entry in original],
            )
            self.assertEqual(changed[rel]["before_sha256"], sha256_bytes(self.raw_before[rel]))
            self.assertEqual(changed[rel]["after_sha256"], sha256_bytes(now_raw))
            self.assertEqual(changed[rel]["before_bytes"], len(self.raw_before[rel]))
            self.assertEqual(changed[rel]["after_bytes"], len(now_raw))
            for idx, (new_entry, old_entry) in enumerate(zip(now, original)):
                old_id = str(old_entry.get("watch_id") or "").strip()
                if old_id:
                    self.assertEqual(new_entry, old_entry, f"{rel}#{idx} 已有编号不能动")
                    self.assertEqual(list(new_entry.keys()), list(old_entry.keys()))
                elif (rel, idx) in (("watch_log.json", 2), ("watch_log.json", 3)):
                    self.assertEqual(new_entry, old_entry, f"{rel}#{idx} ambiguous 必须原样保留")
                    self.assertNotIn("watch_id", new_entry)
                    self.assertEqual(list(new_entry.keys()), list(old_entry.keys()))
                else:
                    expected_id = identity.legacy_watch_id(old_entry)
                    self.assertEqual(new_entry["watch_id"], expected_id)
                    self.assertTrue(expected_id.startswith("legacy:"))
                    self.assertEqual(list(new_entry.keys()), list(old_entry.keys()) + ["watch_id"])
                    for key, value in old_entry.items():
                        self.assertEqual(new_entry[key], value, f"{rel}#{idx}.{key} 不能被改")
                    self.assertEqual(new_entry["score"], old_entry.get("score"))
                    if "content_summary" in old_entry:
                        self.assertEqual(new_entry["content_summary"], old_entry["content_summary"])
                    if "analysis" in old_entry:
                        self.assertEqual(new_entry["analysis"], old_entry["analysis"])
                    if "content_analyzed" in old_entry:
                        self.assertEqual(new_entry["content_analyzed"], old_entry["content_analyzed"])

        # 只动 watch_log 主档/月档；其他数据文件与非 JSON 文件字节不变，也不新增文件。
        after = snapshot_tree(self.root)
        self.assertEqual(set(after), set(self.before))
        changed_snapshot = {rel for rel in after if after[rel] != self.before[rel]}
        self.assertEqual(changed_snapshot, {"watch_log.json", "watch_log_archive/2026-08.json"})
        for rel in ("video_memory.json", "external_memory.json", "seen_videos.json",
                    "memory.json", "preference_state.json", "unrelated.json",
                    "watch_log_archive/notes.txt"):
            self.assertEqual(after[rel], self.before[rel], rel)
        # 预览记录只补编号，不删除、不改标注。
        main_after = json.loads(read_bytes(self.root / "watch_log.json").decode("utf-8"))
        self.assertEqual(main_after[4]["record_kind"], "preview")
        self.assertFalse(main_after[4]["content_analyzed"])
        self.assertNotIn("evidence_status", main_after[4])

    def test_apply备份清单与报告落盘且哈希可核(self):
        backups = self.base / "backups"
        current = datetime(2026, 12, 30, 16, 5, 7, tzinfo=timezone(timedelta(hours=8)))
        report = lm.apply_watch_ids(self.root, backup_root=backups, now=current)
        backup_dir = Path(report["backup_dir"])
        self.assertTrue(same_path(backup_dir.parent, backups))
        self.assertEqual(backup_dir.name, "bili-legacy-migration-20261230_160507")
        self.assertTrue(backup_dir.is_dir())
        self.assertTrue(report["generated_at"].startswith("2026-12-30T16:05:07+08:00"))

        manifest_path = backup_dir / "manifest.json"
        self.assertEqual(report["manifest"], str(manifest_path))
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["tool"], "bili-legacy-migration")
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["operation"], "apply-watch-ids")
        self.assertEqual(manifest["method"], "copy")
        self.assertTrue(manifest["created_at"].startswith("2026-12-30T16:05:07+08:00"))
        self.assertTrue(same_path(manifest["data_dir"], self.root))
        self.assertTrue(same_path(manifest["backup_dir"], backup_dir))
        self.assertEqual(manifest["file_count"], 2)
        self.assertEqual(manifest["total_bytes"], sum(len(raw) for raw in self.raw_before.values()))
        self.assertEqual(len(manifest["files"]), 2)
        entries = {entry["relative_path"]: entry for entry in manifest["files"]}
        self.assertEqual(set(entries), set(self.raw_before))
        for rel, entry in entries.items():
            original = self.raw_before[rel]
            self.assertTrue(same_path(entry["source"], self.root / rel))
            self.assertEqual(entry["backup"], rel)
            self.assertEqual(entry["bytes"], len(original))
            self.assertEqual(entry["sha256"], sha256_bytes(original))
            copied = read_bytes(backup_dir / rel)
            self.assertEqual(copied, original, "备份必须与原始字节完全一致")
            self.assertEqual(sha256_bytes(copied), entry["sha256"])

        report_path = backup_dir / "apply-report.json"
        self.assertEqual(report["apply_report"], str(report_path))
        self.assertTrue(report_path.is_file())
        self.assertEqual(json.loads(report_path.read_text(encoding="utf-8")), report)
        for entry in report["changed_files"]:
            self.assertEqual(entry["after_sha256"], sha256_bytes(read_bytes(self.root / entry["path"])))
            self.assertNotEqual(entry["before_sha256"], entry["after_sha256"])

    def test_第二次执行幂等0变更不再备份(self):
        first = lm.apply_watch_ids(self.root, backup_root=self.base / "backups1")
        self.assertEqual(first["status"], "applied")
        after_first = snapshot_tree(self.root)
        backups2 = self.base / "backups2"
        second = lm.apply_watch_ids(self.root, backup_root=backups2)
        self.assertTrue(second["ok"])
        self.assertEqual(second["status"], "no_changes")
        self.assertEqual(second["applied"], 0)
        self.assertEqual(second["applied_items"], [])
        self.assertEqual(second["changed_files"], [])
        self.assertEqual(second["before"], second["after"])
        self.assertEqual(second["before"]["with_watch_id"], 8)
        self.assertEqual(second["before"]["missing_watch_id"], 2)
        self.assertEqual(second["before"]["deterministic"], 0)
        self.assertEqual(second["before"]["ambiguous"], 2)
        self.assertEqual(second["backup_dir"], None)
        self.assertEqual(second["manifest"], None)
        self.assertFalse(backups2.exists(), "0 变更不应创建备份目录")
        self.assertEqual(snapshot_tree(self.root), after_first, "第二次执行不能改任何字节")
        self.assertEqual(len(second["skipped_ambiguous"]), 2)
        # 同一备份根再跑也不会多出目录
        third = lm.apply_watch_ids(self.root, backup_root=self.base / "backups1")
        self.assertEqual(third["status"], "no_changes")
        self.assertEqual(len(list((self.base / "backups1").glob("bili-legacy-migration-*"))), 1)

        plan = lm.plan(self.root)
        self.assertEqual(plan["watch_log"]["with_watch_id"], 8)
        self.assertEqual(plan["watch_log"]["deterministic"], 0)
        self.assertEqual(plan["watch_log"]["ambiguous"], 2)

    def test_全部ambiguous时0变更不写不备份(self):
        case_dir = self.base / "all_ambiguous"
        case_dir.mkdir()
        _write_json(case_dir / "watch_log.json", [
            {"time": "2026-10-01 10:00:00", "bvid": "BVsame000000001", "title": "甲"},
            {"time": "2026-10-01 10:00:00", "bvid": "BVsame000000001", "title": "乙"},
        ])
        before = read_bytes(case_dir / "watch_log.json")
        backups = self.base / "all_ambiguous_backups"
        report = lm.apply_watch_ids(case_dir, backup_root=backups)
        self.assertEqual(report["status"], "no_changes")
        self.assertEqual(report["applied"], 0)
        self.assertEqual(report["before"]["ambiguous"], 2)
        self.assertEqual(report["before"]["deterministic"], 0)
        self.assertEqual(read_bytes(case_dir / "watch_log.json"), before)
        self.assertFalse(backups.exists())

    def test_备份位置非法或已存在不写数据(self):
        bad_root = self.base / "backup_root_is_file"
        bad_root.write_text("sentinel", encoding="utf-8")
        with self.assertRaises(lm.BackupError) as ctx:
            lm.apply_watch_ids(self.root, backup_root=bad_root)
        self.assertEqual(ctx.exception.code, "backup_failed")
        self.assertEqual(bad_root.read_text(encoding="utf-8"), "sentinel")
        self.assertEqual(snapshot_tree(self.root), self.before)

        existing_dir = self.base / "already_there"
        existing_dir.mkdir()
        (existing_dir / "keep.txt").write_text("不要覆盖", encoding="utf-8")
        with self.assertRaises(lm.BackupError):
            lm.apply_watch_ids(self.root, backup_dir=existing_dir)
        self.assertEqual((existing_dir / "keep.txt").read_text(encoding="utf-8"), "不要覆盖")
        self.assertEqual(sorted(p.name for p in existing_dir.iterdir()), ["keep.txt"])
        self.assertEqual(snapshot_tree(self.root), self.before)

    def test_备份SHA校验失败不写数据(self):
        backups = self.base / "bad_hash_backups"
        real_sha = lm._sha256_file
        backup_root_str = os.path.normcase(os.path.realpath(os.path.abspath(str(backups)))) + os.sep

        def corrupted(path):
            value = real_sha(path)
            if os.path.normcase(os.path.realpath(os.path.abspath(path))).startswith(backup_root_str):
                return "0" * 64
            return value

        with patch.object(lm, "_sha256_file", side_effect=corrupted):
            with self.assertRaises(lm.BackupError) as ctx:
                lm.apply_watch_ids(self.root, backup_root=backups)
        self.assertEqual(ctx.exception.code, "backup_failed")
        self.assertIn("备份哈希校验失败", str(ctx.exception))
        self.assertEqual(snapshot_tree(self.root), self.before, "备份未通过 SHA 校验绝不能写数据")
        backup_dirs = list(backups.glob("bili-legacy-migration-*"))
        self.assertEqual(len(backup_dirs), 1)
        self.assertFalse((backup_dirs[0] / "apply-report.json").exists())

    def test_manifest写入失败不写数据(self):
        backups = self.base / "manifest_fail_backups"
        real_atomic = lm._atomic_write_bytes

        def fail_manifest(path, data):
            if os.path.basename(str(path)) == "manifest.json":
                raise OSError("模拟 manifest 无法落盘")
            return real_atomic(path, data)

        with patch.object(lm, "_atomic_write_bytes", side_effect=fail_manifest):
            with self.assertRaises(lm.BackupError) as ctx:
                lm.apply_watch_ids(self.root, backup_root=backups)
        self.assertIn("manifest.json", str(ctx.exception))
        self.assertEqual(ctx.exception.code, "backup_failed")
        self.assertEqual(snapshot_tree(self.root), self.before)

    def test_写入中途失败回滚已写文件且可重试(self):
        backups = self.base / "write_fail_backups"
        archive_abs = os.path.abspath(self.root / "watch_log_archive" / "2026-08.json")
        real_atomic = lm._atomic_write_bytes
        state = {"failed": False}

        def flaky(path, data):
            if (
                not state["failed"]
                and os.path.normcase(os.path.abspath(path)) == os.path.normcase(archive_abs)
            ):
                state["failed"] = True
                raise OSError("模拟磁盘写入失败")
            return real_atomic(path, data)

        current = datetime(2026, 12, 30, 18, 0, 0)
        with patch.object(lm, "_atomic_write_bytes", side_effect=flaky):
            with self.assertRaises(lm.ApplyError) as ctx:
                lm.apply_watch_ids(self.root, backup_root=backups, now=current)
        self.assertTrue(state["failed"])
        self.assertIn("模拟磁盘写入失败", str(ctx.exception))
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertTrue(same_path(
            ctx.exception.details["backup_dir"], backups / "bili-legacy-migration-20261230_180000"
        ))
        self.assertEqual(ctx.exception.details["restored_from_backup"], ["watch_log.json"])
        self.assertEqual(snapshot_tree(self.root), self.before, "第一个已写文件必须从备份恢复")
        first_backup = backups / "bili-legacy-migration-20261230_180000"
        self.assertTrue((first_backup / "manifest.json").is_file())
        self.assertFalse((first_backup / "apply-report.json").exists())
        self.assertEqual(read_bytes(first_backup / "watch_log.json"), self.raw_before["watch_log.json"])

        # 故障排除后可直接重试；旧备份不覆盖，新备份用下一秒时间戳。
        retry = lm.apply_watch_ids(self.root, backup_root=backups, now=current)
        self.assertEqual(retry["status"], "applied")
        self.assertEqual(retry["applied"], 6)
        self.assertEqual(Path(retry["backup_dir"]).name, "bili-legacy-migration-20261230_180001")
        self.assertEqual(read_bytes(first_backup / "watch_log.json"), self.raw_before["watch_log.json"])

    def test_保留非dict条目与空白watch_id(self):
        case_dir = self.base / "mixed_entries"
        case_dir.mkdir()
        raw_entries = [
            "非字典占位",
            {"time": "2026-11-01 10:00:00", "bvid": "BVwhitespace001", "title": "空白编号",
             "watch_id": "   ", "score": 7},
            {"time": "2026-11-02 10:00:00", "bvid": "BVnullid0000001", "title": "空编号",
             "watch_id": None, "score": 8},
            {"time": "2026-11-03 10:00:00", "bvid": "BVnormal0000001", "title": "正常旧记录", "score": 9},
            123,
            None,
        ]
        _write_json(case_dir / "watch_log.json", raw_entries)
        report = lm.plan(case_dir)
        wl = report["watch_log"]
        self.assertEqual(wl["non_dict_entries"], 3)
        self.assertEqual((wl["total"], wl["missing_watch_id"], wl["deterministic"], wl["ambiguous"]), (3, 3, 3, 0))
        self.assertEqual([(it["index"], it["bvid"]) for it in wl["items"]], [
            (1, "BVwhitespace001"), (2, "BVnullid0000001"), (3, "BVnormal0000001"),
        ])
        applied = lm.apply_watch_ids(case_dir, backup_root=self.base / "mixed_backups")
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["applied"], 3)
        self.assertEqual([it["index"] for it in applied["applied_items"]], [1, 2, 3])
        new_entries = json.loads(read_bytes(case_dir / "watch_log.json").decode("utf-8"))
        self.assertEqual(len(new_entries), len(raw_entries))
        self.assertEqual(new_entries[0], "非字典占位")
        self.assertEqual(new_entries[4], 123)
        self.assertIsNone(new_entries[5])
        for idx, original in ((1, raw_entries[1]), (2, raw_entries[2]), (3, raw_entries[3])):
            self.assertEqual(new_entries[idx]["watch_id"], identity.legacy_watch_id(original))
            self.assertEqual(new_entries[idx]["title"], original["title"])
            self.assertEqual(new_entries[idx]["time"], original["time"])
            self.assertEqual(new_entries[idx]["score"], original["score"])
        second = lm.apply_watch_ids(case_dir, backup_root=self.base / "mixed_backups2")
        self.assertEqual(second["status"], "no_changes")
        self.assertEqual(second["applied"], 0)

    def test_显式backup_dir与时间戳冲突顺延不覆盖(self):
        explicit = self.base / "my-specific-backup"
        report = lm.apply_watch_ids(self.root, backup_dir=explicit, now=datetime(2026, 12, 30, 17, 0, 0))
        self.assertTrue(same_path(report["backup_dir"], explicit))
        self.assertTrue((explicit / "manifest.json").is_file())
        self.assertTrue((explicit / "apply-report.json").is_file())

        other = self.base / "data_collision"
        build_fixture(other)
        other_before = snapshot_tree(other)
        with self.assertRaises(lm.BackupError):
            lm.apply_watch_ids(other, backup_dir=explicit)
        self.assertEqual(snapshot_tree(other), other_before, "备份目录已存在时应拒绝且不写")

        root_backups = self.base / "collision_backups"
        existing = root_backups / "bili-legacy-migration-20261230_170000"
        existing.mkdir(parents=True)
        (existing / "sentinel.txt").write_text("旧备份不可覆盖", encoding="utf-8")
        # 已占用同秒目录时顺延到下一秒，旧目录与旧备份内容原样保留。
        collision_report = lm.apply_watch_ids(other, backup_root=root_backups, now=datetime(2026, 12, 30, 17, 0, 0))
        self.assertEqual(Path(collision_report["backup_dir"]).name, "bili-legacy-migration-20261230_170001")
        self.assertEqual((existing / "sentinel.txt").read_text(encoding="utf-8"), "旧备份不可覆盖")
        self.assertFalse((existing / "manifest.json").exists())


class RollbackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "data"
        build_fixture(self.root)
        self.before = snapshot_tree(self.root)
        self.raw_before = {
            rel: read_bytes(self.root / rel)
            for rel in ("watch_log.json", "watch_log_archive/2026-08.json")
        }
        self.apply_report = lm.apply_watch_ids(
            self.root, backup_root=self.base / "backups",
            now=datetime(2026, 12, 30, 19, 0, 0),
        )
        self.backup_dir = Path(self.apply_report["backup_dir"])
        self.after_apply = snapshot_tree(self.root)
        self.assertNotEqual(self.after_apply, self.before)

    def tearDown(self):
        self._tmp.cleanup()

    def test_rollback默认只校验不写数据(self):
        report = lm.rollback(self.backup_dir)
        self.assertTrue(report["ok"])
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["status"], "dry_run")
        self.assertEqual(report["file_count"], 2)
        self.assertEqual(report["would_restore"], 2)
        self.assertEqual(report["restored"], 0)
        self.assertEqual(report["already_matches"], 0)
        rows = {row["path"]: row for row in report["files"]}
        for rel, original in self.raw_before.items():
            row = rows[rel]
            self.assertTrue(row["changed"])
            self.assertFalse(row["restored"])
            self.assertFalse(row["already_matches"])
            self.assertEqual(row["expected_sha256"], sha256_bytes(original))
            self.assertEqual(row["target"], str(self.root / rel))
            self.assertTrue(row["current_sha256"] and row["current_sha256"] != row["expected_sha256"])
        self.assertEqual(snapshot_tree(self.root), self.after_apply)

    def test_rollback_apply还原原始字节且幂等(self):
        report = lm.rollback(self.backup_dir, apply=True)
        self.assertFalse(report["dry_run"])
        self.assertEqual(report["status"], "restored")
        self.assertEqual(report["restored"], 2)
        self.assertEqual(report["would_restore"], 2)
        self.assertEqual(snapshot_tree(self.root), self.before, "回滚后数据文件必须逐字节回到回填前")
        for rel, original in self.raw_before.items():
            self.assertEqual(read_bytes(self.root / rel), original)
        plan_after = lm.plan(self.root)
        self.assertEqual(plan_after["watch_log"]["deterministic"], 6)
        self.assertEqual(plan_after["watch_log"]["missing_watch_id"], 8)
        self.assertEqual(plan_after["watch_log"]["ambiguous"], 2)

        backup_before = snapshot_tree(self.backup_dir)
        again = lm.rollback(self.backup_dir, apply=True)
        self.assertEqual(again["status"], "already_matches")
        self.assertEqual(again["restored"], 0)
        self.assertEqual(again["already_matches"], 2)
        self.assertEqual(again["would_restore"], 0)
        self.assertEqual(snapshot_tree(self.root), self.before)
        self.assertEqual(snapshot_tree(self.backup_dir), backup_before, "回滚不能改动备份目录")

    def test_rollback拒绝被篡改备份与越界路径(self):
        after_apply = snapshot_tree(self.root)

        tampered = self.base / "tampered"
        shutil.copytree(self.backup_dir, tampered)
        (tampered / "watch_log.json").write_bytes(b"[]")
        with self.assertRaises(lm.RollbackError) as ctx:
            lm.rollback(tampered, apply=True)
        self.assertIn("SHA-256", str(ctx.exception))
        self.assertEqual(snapshot_tree(self.root), after_apply)

        bad_manifest_dir = self.base / "evil_manifest"
        shutil.copytree(self.backup_dir, bad_manifest_dir)
        manifest_path = bad_manifest_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"][0]["relative_path"] = "../outside.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(lm.RollbackError) as ctx:
            lm.rollback(bad_manifest_dir, apply=True)
        self.assertIn("不安全", str(ctx.exception))
        self.assertEqual(snapshot_tree(self.root), after_apply)
        self.assertFalse((self.base / "outside.json").exists())

        wrong_tool_dir = self.base / "wrong_tool"
        shutil.copytree(self.backup_dir, wrong_tool_dir)
        manifest = json.loads((wrong_tool_dir / "manifest.json").read_text(encoding="utf-8"))
        manifest["tool"] = "something-else"
        (wrong_tool_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(lm.RollbackError):
            lm.rollback(wrong_tool_dir, apply=True)
        self.assertEqual(snapshot_tree(self.root), after_apply)

        no_manifest = self.base / "no_manifest"
        no_manifest.mkdir()
        with self.assertRaises(lm.RollbackError) as ctx:
            lm.rollback(no_manifest)
        self.assertIn("manifest.json", str(ctx.exception))
        with self.assertRaises(lm.RollbackError):
            lm.rollback("")
        self.assertEqual(snapshot_tree(self.root), after_apply)

    def test_rollback可指定另一数据目录且不碰其他文件(self):
        # 用 manifest 里记录的原始数据目录作为默认目标；显式 data_dir 时只写该目录下的相对路径。
        clone = self.base / "clone"
        shutil.copytree(self.root, clone)
        clone_after = snapshot_tree(clone)
        report = lm.rollback(self.backup_dir, data_dir=clone, apply=True)
        self.assertEqual(report["restored"], 2)
        self.assertEqual(snapshot_tree(clone), self.before)
        self.assertEqual(snapshot_tree(self.root), self.after_apply, "指定 data_dir 时不能动原目录")
        self.assertNotEqual(snapshot_tree(clone), clone_after)


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "data"
        build_fixture(self.root)
        self.cwd = self.base / "empty-cwd"
        self.cwd.mkdir()
        self.before = snapshot_tree(self.root)
        self.raw_before = {
            rel: read_bytes(self.root / rel)
            for rel in ("watch_log.json", "watch_log_archive/2026-08.json")
        }

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, *args):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return subprocess.run(
            [sys.executable, "-m", "core.legacy_migration", *[str(arg) for arg in args]],
            cwd=str(self.cwd), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120,
        )

    def test_cli默认dryrun输出JSON可解析且不写数据(self):
        out = self.base / "reports" / "plan.json"
        proc = self._run("--data-dir", self.root, "--output", out)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        result = json.loads(proc.stdout)
        self.assertTrue(result["ok"])
        self.assertTrue(result["read_only"])
        self.assertEqual(result["mode"], "plan")
        self.assertEqual(result["watch_log"]["total"], 10)
        self.assertEqual(result["watch_log"]["deterministic"], 6)
        self.assertEqual(result["pollution"]["by_source"]["watch_log"], 6)
        self.assertTrue(out.is_file())
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), result)
        self.assertEqual(snapshot_tree(self.root), self.before)
        self.assertFalse((self.cwd / "watch_log.json").exists())

    def test_cli_apply必须显式且备份必填(self):
        cases = [
            (["--data-dir", self.root, "--apply-watch-ids"], 2, "invalid_arguments"),
            (["--data-dir", self.root, "--apply"], 2, "invalid_arguments"),
            (["--data-dir", self.root, "--apply", "--apply-watch-ids"], 2, "backup_required"),
            (["--data-dir", self.root, "--apply-watch-ids", "--backup-root", self.base / "b1"], 2, "invalid_arguments"),
            (["--data-dir", self.root, "--backup-root", self.base / "b1"], 2, "invalid_arguments"),
            (["--data-dir", self.root, "--apply", "--apply-watch-ids",
              "--backup-root", self.base / "b1", "--backup-dir", self.base / "b2"], 2, "invalid_arguments"),
            (["--apply", "--rollback", self.base / "x", "--apply-watch-ids"], 2, "invalid_arguments"),
            ([], 2, "invalid_arguments"),
        ]
        for argv, expected_rc, expected_code in cases:
            with self.subTest(argv=[str(item).replace(str(self.base), "<base>") for item in argv]):
                proc = self._run(*argv)
                self.assertEqual(proc.returncode, expected_rc, proc.stdout + proc.stderr)
                result = json.loads(proc.stdout)
                self.assertFalse(result["ok"])
                self.assertEqual(result["tool"], "bili-legacy-migration")
                self.assertEqual(result["error"]["code"], expected_code)
                self.assertEqual(snapshot_tree(self.root), self.before)
                self.assertFalse((self.base / "b1").exists())
                self.assertFalse((self.base / "b2").exists())

    def test_cli_apply成功写报告且第二次幂等(self):
        backups = self.base / "cli-backups"
        copy_path = self.base / "cli-reports" / "apply.json"
        argv = ("--data-dir", self.root, "--apply", "--apply-watch-ids",
                "--backup-root", backups, "--output", copy_path)
        proc = self._run(*argv)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["applied"], 6)
        self.assertEqual(result["after"]["with_watch_id"], 8)
        self.assertEqual(result["after"]["missing_watch_id"], 2)
        self.assertEqual(result["after"]["deterministic"], 0)
        self.assertEqual(result["after"]["ambiguous"], 2)
        backup_dir = Path(result["backup_dir"])
        self.assertTrue(same_path(backup_dir.parent, backups))
        self.assertTrue((backup_dir / "manifest.json").is_file())
        self.assertTrue((backup_dir / "apply-report.json").is_file())
        self.assertEqual(json.loads((backup_dir / "apply-report.json").read_text(encoding="utf-8")), result)
        self.assertEqual(json.loads(copy_path.read_text(encoding="utf-8")), result)
        self.assertEqual(read_bytes(backup_dir / "watch_log.json"), self.raw_before["watch_log.json"])
        self.assertEqual(read_bytes(backup_dir / "watch_log_archive" / "2026-08.json"),
                         self.raw_before["watch_log_archive/2026-08.json"])
        after_first = snapshot_tree(self.root)
        self.assertNotEqual(after_first, self.before)

        second = self._run(*argv)
        self.assertEqual(second.returncode, 0, second.stderr)
        result2 = json.loads(second.stdout)
        self.assertTrue(result2["ok"])
        self.assertEqual(result2["status"], "no_changes")
        self.assertEqual(result2["applied"], 0)
        self.assertIsNone(result2["backup_dir"])
        self.assertEqual(result2["before"]["deterministic"], 0)
        self.assertEqual(snapshot_tree(self.root), after_first)
        self.assertEqual(len(list(backups.glob("bili-legacy-migration-*"))), 1)
        self.assertEqual(json.loads(copy_path.read_text(encoding="utf-8")), result2)

    def test_cli坏JSON与缺目录退出码2且输出可解析JSON(self):
        bad = self.base / "cli_bad"
        bad.mkdir()
        (bad / "watch_log.json").write_bytes(b'[{"time": "2026-10-01"')
        before = snapshot_tree(bad)
        proc = self._run("--data-dir", bad)
        self.assertEqual(proc.returncode, 2)
        result = json.loads(proc.stdout)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "DataFormatError")
        self.assertEqual(result["error"]["code"], "invalid_json_or_shape")
        self.assertEqual(result["error"]["path"], "watch_log.json")
        self.assertIn("line", result["error"])
        self.assertEqual(snapshot_tree(bad), before)

        missing = self.base / "never_existed"
        proc = self._run("--data-dir", missing)
        self.assertEqual(proc.returncode, 2)
        result = json.loads(proc.stdout)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "data_dir_unavailable")
        self.assertFalse(missing.exists())

    def test_cli备份失败退出码3且不写数据(self):
        bad_root = self.base / "cli_backup_is_file"
        bad_root.write_text("not a directory", encoding="utf-8")
        proc = self._run("--data-dir", self.root, "--apply", "--apply-watch-ids", "--backup-root", bad_root)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "BackupError")
        self.assertEqual(result["error"]["code"], "backup_failed")
        self.assertEqual(snapshot_tree(self.root), self.before)
        self.assertEqual(bad_root.read_text(encoding="utf-8"), "not a directory")

    def test_cli_rollback默认只读与apply还原(self):
        backups = self.base / "cli_rb_backups"
        applied = lm.apply_watch_ids(self.root, backup_root=backups)
        backup_dir = Path(applied["backup_dir"])
        after_apply = snapshot_tree(self.root)
        proc = self._run("--rollback", backup_dir)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        dry = json.loads(proc.stdout)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(dry["would_restore"], 2)
        self.assertEqual(snapshot_tree(self.root), after_apply)

        proc = self._run("--rollback", backup_dir, "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        restored = json.loads(proc.stdout)
        self.assertTrue(restored["ok"])
        self.assertFalse(restored["dry_run"])
        self.assertEqual(restored["status"], "restored")
        self.assertEqual(restored["restored"], 2)
        self.assertEqual(snapshot_tree(self.root), self.before)


if __name__ == "__main__":
    unittest.main()
