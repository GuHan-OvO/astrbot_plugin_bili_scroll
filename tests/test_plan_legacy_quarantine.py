"""A1 证据最明确污染记录：显式隔离标注（只加字段，不删不移）+ 备份/幂等/回滚。"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_autonomous_ranges import _install_astrbot_stub  # noqa: E402

_install_astrbot_stub()

from core import legacy_migration as lm  # noqa: E402


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


class QuarantineLabelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bili-quarantine-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.backups = self.root / "Backup"
        self.watch = [
            {  # preview -> preview_record
                "time": "2026-10-01 10:00", "bvid": "BVpreview00001", "title": "预览卡",
                "record_kind": "preview", "content_analyzed": False, "source": "group_share",
                "watch_id": "w_preview",
            },
            {  # 有正向依据但摘要为空 -> empty_content
                "time": "2026-10-01 10:01", "bvid": "BVempty0000001", "title": "空摘要",
                "record_kind": "detail", "analysis_basis": "subtitles", "content_analyzed": True,
                "content_summary": "", "watch_id": "w_empty",
            },
            {  # untagged 旧摘要 -> 不标
                "time": "2026-10-01 10:02", "bvid": "BVuntagged0001", "title": "旧摘要",
                "analysis_basis": "", "analysis": "旧的无标签摘要", "watch_id": "w_untagged",
            },
            {  # 正常正向证据 -> 不标
                "time": "2026-10-01 10:03", "bvid": "BVclean0000001", "title": "正常",
                "analysis_basis": "subtitles", "content_analyzed": True,
                "content_summary": "真实字幕摘要", "watch_id": "w_clean",
            },
        ]
        self.video = {
            "BVpreview00001": {
                "bvid": "BVpreview00001", "title": "预览卡", "record_kind": "preview",
                "content_analyzed": False, "source": "group_share", "summary": "简介",
            },
            "BVvideoempty001": {
                "bvid": "BVvideoempty001", "title": "视频空摘要",
                "analysis_basis": "video_media", "analysis": "",
            },
            "BVvideountag001": {
                "bvid": "BVvideountag001", "title": "无标签摘要",
                "analysis": "旧的无标签摘要",
            },
            "BVvideoclean001": {
                "bvid": "BVvideoclean001", "title": "干净",
                "analysis_basis": "video_media", "analysis": "真实画面摘要",
            },
        }
        self.external = {
            "BVpreview00001": {
                "bvid": "BVpreview00001", "title": "外部预览", "record_kind": "preview",
                "description": "简介", "summary": "", "watched_at": "2026-10-02 08:00",
            },
            "BVexternalok001": {
                "bvid": "BVexternalok001", "title": "外部正常",
                "analysis_basis": "subtitles", "description": "真实字幕摘要",
            },
        }
        self.semantic = [
            {  # 预览型 semantic 记录
                "bvid": "BVpreview00001", "memory_type": "video", "record_kind": "preview",
                "text": "预览", "source": "group_share",
            },
            {  # 有正向依据但 text 为空 -> empty_content
                "bvid": "BVsemempty00001", "memory_type": "video",
                "analysis_basis": "subtitles", "text": "",
            },
            {  # untagged 视频旧摘要 -> 不标
                "bvid": "BVsemuntag00001", "memory_type": "video",
                "text": "旧摘要", "analysis_basis": "",
            },
            {  # 非 video 记忆 -> 不参与
                "bvid": "BVchat00000001", "memory_type": "chat", "text": "普通对话",
            },
            {  # 正常正向 -> 不标
                "bvid": "BVsemclean00001", "memory_type": "video",
                "analysis_basis": "video_media", "text": "真实画面摘要",
            },
        ]
        self.seen = {
            "BVpreview00001": {"bvid": "BVpreview00001", "title": "预览卡", "first_seen_at": 1},
            "BVlegacy000001": {"bvid": "BVlegacy000001", "title": "旧已看", "first_seen_at": 2},
        }
        _write(self.data / "watch_log.json", self.watch)
        _write(self.data / "video_memory.json", self.video)
        _write(self.data / "external_memory.json", self.external)
        _write(self.data / "memory.json", self.semantic)
        _write(self.data / "seen_videos.json", self.seen)
        self.paths = {
            "watch": self.data / "watch_log.json",
            "video": self.data / "video_memory.json",
            "external": self.data / "external_memory.json",
            "memory": self.data / "memory.json",
            "seen": self.data / "seen_videos.json",
        }
        self.before = {k: _sha(p) for k, p in self.paths.items()}

    def _read(self, key):
        return json.loads(self.paths[key].read_text(encoding="utf-8"))

    def test_plan_is_read_only_and_counts_high_confidence(self):
        result = lm.plan(self.data)
        self.assertEqual(result["pollution"]["by_reason"].get("preview_record"), 4)
        self.assertEqual(result["pollution"]["by_reason"].get("empty_content"), 3)
        for k, p in self.paths.items():
            self.assertEqual(_sha(p), self.before[k], k)
        self.assertFalse(self.backups.exists())

    def test_backup_required_before_write(self):
        with self.assertRaises(lm.BackupRequiredError):
            lm.apply_quarantine_labels(self.data)
        for k, p in self.paths.items():
            self.assertEqual(_sha(p), self.before[k], k)

    def test_apply_labels_only_selected_records_and_preserves_everything_else(self):
        result = lm.apply_quarantine_labels(self.data, backup_root=str(self.backups))
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["applied"], 7)
        self.assertEqual(result["reasons"], ["preview_record", "empty_content"])
        backup = Path(result["backup_dir"])
        self.assertTrue((backup / "manifest.json").is_file())
        self.assertTrue((backup / "apply-report.json").is_file())
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["operation"], "apply-quarantine-labels")
        self.assertEqual({e["relative_path"] for e in manifest["files"]}, {
            "watch_log.json", "video_memory.json", "external_memory.json", "memory.json",
        })
        for entry in manifest["files"]:
            self.assertEqual(_sha(backup / entry["relative_path"]), self.before[{
                "watch_log.json": "watch", "video_memory.json": "video",
                "external_memory.json": "external", "memory.json": "memory",
            }[entry["relative_path"]]])

        watch = self._read("watch")
        # preview + empty_content 被标注
        for idx in (0, 1):
            self.assertEqual(watch[idx]["evidence_status"], "insufficient_evidence")
            self.assertEqual(watch[idx]["evidence_quarantined_at"], result["generated_at"])
        self.assertEqual(watch[0]["evidence_quarantine_reason"], "preview_record")
        self.assertEqual(watch[1]["evidence_quarantine_reason"], "empty_content")
        # 未选中的 untagged / clean 原样
        self.assertEqual(watch[2], self.watch[2])
        self.assertEqual(watch[3], self.watch[3])
        # 原字段保留
        self.assertEqual(watch[0]["title"], "预览卡")
        self.assertEqual(watch[0]["watch_id"], "w_preview")
        self.assertEqual(watch[1]["content_summary"], "")

        video = self._read("video")
        self.assertEqual(video["BVpreview00001"]["evidence_quarantine_reason"], "preview_record")
        self.assertEqual(video["BVvideoempty001"]["evidence_quarantine_reason"], "empty_content")
        self.assertEqual(video["BVvideountag001"], self.video["BVvideountag001"])
        self.assertEqual(video["BVvideoclean001"], self.video["BVvideoclean001"])

        external = self._read("external")
        self.assertEqual(external["BVpreview00001"]["evidence_status"], "insufficient_evidence")
        self.assertEqual(external["BVexternalok001"], self.external["BVexternalok001"])

        semantic = self._read("memory")
        for idx in (0, 1):
            self.assertEqual(semantic[idx]["evidence_status"], "insufficient_evidence")
        self.assertEqual(semantic[0]["evidence_quarantine_reason"], "preview_record")
        self.assertEqual(semantic[1]["evidence_quarantine_reason"], "empty_content")
        self.assertEqual(semantic[2], self.semantic[2])
        self.assertEqual(semantic[3], self.semantic[3])
        self.assertEqual(semantic[4], self.semantic[4])

        # seen_videos 绝不被碰
        self.assertEqual(_sha(self.paths["seen"]), self.before["seen"])
        # 记录总数不变——没有删除、没有移动
        self.assertEqual(len(watch), len(self.watch))
        self.assertEqual(len(video), len(self.video))
        self.assertEqual(len(external), len(self.external))
        self.assertEqual(len(semantic), len(self.semantic))

    def test_second_apply_is_noop_and_creates_no_backup(self):
        first = lm.apply_quarantine_labels(self.data, backup_root=str(self.backups))
        self.assertEqual(first["applied"], 7)
        snaps = {k: _sha(p) for k, p in self.paths.items()}
        backups_before = sorted(p.name for p in self.backups.iterdir())
        second = lm.apply_quarantine_labels(self.data, backup_root=str(self.backups))
        self.assertEqual(second["status"], "no_changes")
        self.assertEqual(second["applied"], 0)
        self.assertIsNone(second["backup_dir"])
        self.assertEqual(second["before"]["already_labeled"], 7)
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()), backups_before)
        for k, p in self.paths.items():
            self.assertEqual(_sha(p), snaps[k], k)

    def test_rollback_restores_exact_original_bytes(self):
        result = lm.apply_quarantine_labels(self.data, backup_root=str(self.backups))
        backup = result["backup_dir"]
        # 回滚默认 dry_run 不写
        dry = lm.rollback(backup, data_dir=str(self.data), apply=False)
        self.assertEqual(dry["status"], "dry_run")
        # 实际还原
        restored = lm.rollback(backup, data_dir=str(self.data), apply=True)
        self.assertEqual(restored["status"], "restored")
        self.assertEqual(restored["restored"], 4)
        for k, p in self.paths.items():
            self.assertEqual(_sha(p), self.before[k], k)

    def test_unrelated_files_not_in_backup_or_modified(self):
        extra = self.data / "other.json"
        _write(extra, {"keep": True})
        before = _sha(extra)
        result = lm.apply_quarantine_labels(self.data, backup_root=str(self.backups))
        self.assertEqual(_sha(extra), before)
        manifest = json.loads((Path(result["backup_dir"]) / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("other.json", {e["relative_path"] for e in manifest["files"]})


if __name__ == "__main__":
    unittest.main()
