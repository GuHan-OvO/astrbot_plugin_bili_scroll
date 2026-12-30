"""B14：Creator WebUI Extension API v1 的 `list_creator_signals` 契约测试。

覆盖 Python 侧输出与 `core/extensions/extension_api_v1.json` 的字段/类型一致、
watch_log/video_memory/bangumi/dynamic 合并与 source_ref 去重、actions 暴露、
非法/空数据兜底、A1/A5 记录结构演进不破坏输出，以及前端 signal-board 读取字段一致
与协议文件 LF 规范化 SHA-256 锁定。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "core" / "extensions" / "extension_api_v1.json"
APP_JS = ROOT / "pages" / "bilibot" / "app.js"

# 与 docs/extension-api-v1.md「list_creator_signals 返回什么」一致的字段顺序。
EXPECTED_SIGNAL_FIELDS = [
    "title",
    "summary",
    "source",
    "source_ref",
    "tags",
    "captured_at",
    "heat_score",
    "score",
    "mood",
    "review",
    "up_name",
    "up_mid",
    "tname",
    "pic",
    "actions",
]

# 协议文件统一按 LF 换行计算；改动协议文件时必须同步更新此摘要与 Creator 仓库副本。
EXPECTED_CONTRACT_SHA256_LF = "cffc2e35d54705592050c335b3ddf7e81fa60e2cbc284bd955e3577fe543291b"

_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "string[]": lambda v: isinstance(v, list) and all(isinstance(item, str) for item in v),
}


@pytest.fixture
def host_env(tmp_path, monkeypatch):
    import core
    from core.extensions.host_api import BiliBotExtensionHostAPI
    from core.extensions.permissions import ExtensionGrant

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    config = types.ModuleType("core.config")
    config.DATA_DIR = data_dir
    paths = {}
    for name, filename, initial in (
        ("WATCH_LOG_FILE", "watch_log.json", "[]"),
        ("VIDEO_MEMORY_FILE", "video_memory.json", "[]"),
        ("BANGUMI_WATCH_LOG_FILE", "bangumi_watch_log.json", "[]"),
        ("DYNAMIC_LOG_FILE", "dynamic_log.json", "[]"),
    ):
        path = data_dir / filename
        path.write_text(initial, encoding="utf-8")
        setattr(config, name, path)
        paths[name] = path
    monkeypatch.setitem(sys.modules, "core.config", config)
    monkeypatch.setattr(core, "config", config, raising=False)
    grant = ExtensionGrant.create("creator", ["memory.creator.read"])
    host = BiliBotExtensionHostAPI(grant, types.SimpleNamespace(), lambda **_kwargs: None)
    return types.SimpleNamespace(host=host, paths=paths, config=config, data_dir=data_dir)


def _write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _contract():
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def _assert_matches_contract(row, fields):
    assert list(row.keys()) == EXPECTED_SIGNAL_FIELDS, f"字段或顺序偏离契约: {list(row.keys())}"
    assert list(row.keys()) == list(fields.keys())
    for name, type_name in fields.items():
        value = row[name]
        assert _TYPE_CHECKS[type_name](value), f"{name}={value!r} 不符合契约类型 {type_name}"
        if type_name == "number":
            assert math.isfinite(value)
    assert row["source_ref"].strip(), "source_ref 必须是非空稳定标识"


def _sample_sources(paths):
    analysis_long = "用动画讲清了加噪和去噪两个方向，" * 24
    _write_json(paths["WATCH_LOG_FILE"], [
        {
            "time": "2026-08-20 10:30",
            "bvid": "BV1xx411c7mD",
            "watch_id": "w-20260820-001",
            "attempt_id": "a-1",
            "request_id": "r-1",
            "account": "10001",
            "part": 1,
            "title": "十分钟讲透扩散模型",
            "up_name": "某个UP",
            "up_mid": "123",
            "score": 8,
            "score_reason": "讲得清楚",
            "mood": "震撼",
            "review": "比公式推导好懂",
            "comment": "评论正文不该外泄",
            "preference_signals": [],
            "search_keywords": [],
            "pic": "https://i0.hdslb.com/c.jpg",
            "tname": "科技",
            "tags": ["AI", "模型"],
            "source": "proactive_watch",
            "source_detail": "recommend",
            "content_summary": "watch_log 里的旧摘要",
            "analysis_basis": "video_media",
            "content_analyzed": True,
            "actions": ["👍点赞", "🪙投币", "⭐收藏"],
            "cookie": "secret-cookie",
        },
        {
            "time": "2026-08-20 09:00",
            "bvid": "BV2xx411c7mD",
            "watch_id": "w-20260820-002",
            "title": "第二个视频",
            "score": 6,
            "actions": ["👍点赞"],
            "mood": "",
            "review": "",
        },
    ])
    _write_json(paths["VIDEO_MEMORY_FILE"], {
        "BV1xx411c7mD": {
            "bvid": "BV1xx411c7mD",
            "title": "十分钟讲透扩散模型",
            "owner_name": "某个UP",
            "owner_mid": "123",
            "tname": "科技",
            "analysis": analysis_long,
            "summary": "用动画讲清了加噪和去噪两个方向，" * 4,
            "score": 8,
            "mood": "震撼",
            "review": "比公式推导好懂",
            "time": "2026-08-20 10:31",
            "record_kind": "watch_content",
            "content_analyzed": True,
            "watch_id": "w-20260820-001",
            "evaluation_status": "ok",
        },
        "BV2xx411c7mD": {
            "title": "第二个视频（缓存标题）",
            "analysis": "第二个视频的详细分析，" * 18,
            "summary": "短摘要",
            "score": 6,
            "mood": "开心",
            "review": "缓存里的长评",
            "owner_name": "UP二号",
            "owner_mid": "456",
            "tname": "知识",
            "pic": "https://p2.example/x.jpg",
            "tags": ["科普", "动画"],
            "record_kind": "watch_content",
            "content_analyzed": True,
            "watch_id": "w-20260820-002",
        },
        "BVpreview": {
            "title": "只看了预览",
            "content_analyzed": False,
            "summary": "预览摘要",
        },
        "BVmetadata": {
            "title": "只有元数据",
            "record_kind": "metadata_only",
            "analysis": "不构成信号",
            "score": 5,
        },
        "BVlegacy": {
            "title": "旧标签预览",
            "record_kind": "legacy_untagged",
            "analysis": "不构成信号",
        },
    })
    _write_json(paths["BANGUMI_WATCH_LOG_FILE"], [
        {
            "time": "2026-08-21 20:00",
            "season_id": 12345,
            "title": "番剧甲",
            "ep_index": 1,
            "ep_title": "第一话",
            "score": 9,
            "mood": "感动",
            "review": "开局很稳",
            "comment": "番剧评论",
        },
        {
            "time": "2026-08-21 20:30",
            "season_id": 12345,
            "title": "番剧甲",
            "ep_index": 2,
            "ep_title": "第二话",
            "score": 8,
            "mood": "开心",
            "review": "渐入佳境",
        },
        {
            "time": "2026-08-21 21:00",
            "episode_id": "ep-legacy-9",
            "title": "带显式 episode_id 的番剧",
            "score": 7,
            "review": "",
        },
    ])
    _write_json(paths["DYNAMIC_LOG_FILE"], [
        {
            "time": "2026-08-22 12:00",
            "text": "夏天的第一支冰棍",
            "has_image": True,
            "image_prompt": "a cat",
        },
        {
            "time": "2026-08-22 12:00",
            "text": "夏天的第一支冰棍",
            "has_image": True,
            "image_prompt": "a cat",
        },
        {
            "time": "2026-08-22 12:10",
            "text": "另一条动态",
            "has_image": False,
            "image_prompt": "",
        },
        {
            "time": "2026-08-22 12:20",
            "dynamic_id": "dyn-explicit-42",
            "summary": "带显式编号的动态摘要",
            "text": "动态正文",
        },
    ])
    return analysis_long


def test_contract_declares_creator_signals_shape_and_python_output_matches(host_env):
    contract = _contract()
    assert "creator_signals" in contract, "extension_api_v1.json 缺少 creator_signals 契约"
    signals_contract = contract["creator_signals"]
    assert signals_contract["method"] == "list_creator_signals"
    assert signals_contract["result"] == "list"
    assert list(signals_contract["fields"]) == EXPECTED_SIGNAL_FIELDS
    assert signals_contract["sources"] == ["bilibot-watch", "bilibot-bangumi", "bilibot-dynamic"]
    assert signals_contract["merge_key"] == "source_ref"

    from core.extensions import contracts

    assert contracts.CONTRACT["creator_signals"] == signals_contract
    assert tuple(contracts.CREATOR_SIGNAL_FIELDS) == tuple(EXPECTED_SIGNAL_FIELDS)

    _sample_sources(host_env.paths)
    signals = host_env.host.list_creator_signals(limit=100)
    assert len(signals) == 8
    for row in signals:
        _assert_matches_contract(row, signals_contract["fields"])
        assert row["source"] in signals_contract["sources"]


def test_merges_watch_log_and_video_memory_by_source_ref(host_env):
    analysis_long = _sample_sources(host_env.paths)
    signals = host_env.host.list_creator_signals(limit=100)
    by_ref = {row["source_ref"]: row for row in signals}

    assert [row["source_ref"] for row in signals].count("BV1xx411c7mD") == 1
    bv1 = by_ref["BV1xx411c7mD"]
    assert bv1["source"] == "bilibot-watch"
    assert bv1["title"] == "十分钟讲透扩散模型"
    assert bv1["summary"].startswith("用动画讲清了加噪和去噪两个方向")
    assert len(bv1["summary"]) > 220, "video_memory 同时有 summary 与更长的 analysis 时应取最长的 analysis"
    assert bv1["summary"] == analysis_long[:600]
    assert bv1["score"] == 8.0
    assert bv1["heat_score"] == 8.0
    assert bv1["mood"] == "震撼"
    assert bv1["review"] == "比公式推导好懂"
    assert bv1["up_name"] == "某个UP"
    assert bv1["up_mid"] == "123"
    assert bv1["tname"] == "科技"
    assert bv1["pic"] == "https://i0.hdslb.com/c.jpg"
    assert bv1["captured_at"] == "2026-08-20 10:30"
    assert bv1["tags"] == ["AI", "模型"]
    assert bv1["actions"] == ["👍点赞", "🪙投币", "⭐收藏"]
    # 新记录结构字段、原始评论与凭据不能进入信号。
    for leaked in ("watch_id", "attempt_id", "request_id", "account", "part", "cookie", "comment", "content_summary", "analysis"):
        assert leaked not in bv1

    # watch_log 的空值不能覆盖 video_memory 中的有值字段。
    bv2 = by_ref["BV2xx411c7mD"]
    assert bv2["title"] == "第二个视频"
    assert bv2["summary"].startswith("第二个视频的详细分析")
    assert len(bv2["summary"]) > 100
    assert bv2["score"] == 6.0
    assert bv2["mood"] == "开心"
    assert bv2["review"] == "缓存里的长评"
    assert bv2["up_name"] == "UP二号"
    assert bv2["up_mid"] == "456"
    assert bv2["tname"] == "知识"
    assert bv2["pic"] == "https://p2.example/x.jpg"
    assert bv2["tags"] == ["科普", "动画"]
    assert bv2["actions"] == ["👍点赞"]

    # 预览 / 元数据 / 旧标签记录仍被过滤。
    assert not ({"BVpreview", "BVmetadata", "BVlegacy"} & set(by_ref))


def test_bangumi_and_dynamic_signals_have_stable_source_refs_and_dedupe(host_env):
    _sample_sources(host_env.paths)
    signals = host_env.host.list_creator_signals(limit=100)
    bangumi = [row for row in signals if row["source"] == "bilibot-bangumi"]
    dynamic = [row for row in signals if row["source"] == "bilibot-dynamic"]

    assert len(bangumi) == 3
    assert {row["source_ref"] for row in bangumi} == {"12345:1", "12345:2", "ep-legacy-9"}
    ep1 = next(row for row in bangumi if row["source_ref"] == "12345:1")
    assert ep1["title"] == "番剧甲"
    assert ep1["score"] == 9.0
    assert ep1["mood"] == "感动"
    assert ep1["summary"] == "开局很稳"
    assert ep1["actions"] == []
    assert ep1["tags"] == []
    legacy = next(row for row in bangumi if row["source_ref"] == "ep-legacy-9")
    assert legacy["title"] == "带显式 episode_id 的番剧"
    assert legacy["score"] == 7.0

    # 同一时间/正文的重复动态合并为一条；不同正文即使同一时间也不互吞。
    assert len(dynamic) == 3
    refs = [row["source_ref"] for row in dynamic]
    assert len(set(refs)) == 3
    assert "dyn-explicit-42" in refs
    explicit = next(row for row in dynamic if row["source_ref"] == "dyn-explicit-42")
    assert explicit["title"] == "带显式编号的动态摘要"
    assert explicit["summary"] == "带显式编号的动态摘要"
    texts = {row["title"] for row in dynamic if row["source_ref"] != "dyn-explicit-42"}
    assert texts == {"夏天的第一支冰棍", "另一条动态"}
    for row in dynamic:
        assert "has_image" not in row and "image_prompt" not in row


def test_malformed_and_empty_data_is_tolerated_and_normalized(host_env):
    paths = host_env.paths
    paths["VIDEO_MEMORY_FILE"].write_text("{broken json", encoding="utf-8")
    paths["BANGUMI_WATCH_LOG_FILE"].write_text(json.dumps("not-a-list"), encoding="utf-8")
    paths["DYNAMIC_LOG_FILE"].write_text(json.dumps({"not": "a record", "nested": {"title": "不应出现"}}), encoding="utf-8")
    _write_json(paths["WATCH_LOG_FILE"], [
        "junk",
        42,
        None,
        [],
        {"bvid": "BVnotitle", "title": "   ", "score": 9},
        {"bvid": "BVbadscore", "title": "  坏数据也能用  ", "time": "2026-08-23 10:00", "score": "高分",
         "heat_score": "Infinity", "tags": "AI工具", "actions": "👍点赞", "mood": {"x": 1},
         "up_name": ["bad"], "pic": 12345, "review": ["not", "text"], "tname": None},
        {"bvid": "BVnan", "title": "坏数值", "time": "2026-08-23 09:00", "score": "NaN",
         "tags": [1, "AI", "", None, {"x": 1}, "  trimmed  "], "actions": [1, None, "🪙投币"]},
        {"bvid": "BVbool", "title": "布尔分", "time": "2026-08-23 08:00", "score": True, "actions": {"a": "b"}},
    ])

    signals = host_env.host.list_creator_signals(limit=100)
    by_ref = {row["source_ref"]: row for row in signals}
    assert set(by_ref) == {"BVbadscore", "BVnan", "BVbool"}
    fields = _contract()["creator_signals"]["fields"]
    for row in signals:
        _assert_matches_contract(row, fields)

    bad = by_ref["BVbadscore"]
    assert bad["title"] == "坏数据也能用"
    assert bad["score"] == 0.0 and bad["heat_score"] == 0.0
    assert bad["tags"] == ["AI工具"]
    assert bad["actions"] == ["👍点赞"]
    assert bad["mood"] == "" and bad["up_name"] == "" and bad["review"] == ""
    assert bad["pic"] == "12345"
    assert bad["summary"] == ""

    nan = by_ref["BVnan"]
    assert nan["score"] == 0.0
    assert nan["tags"] == ["AI", "trimmed"]
    assert nan["actions"] == ["🪙投币"]
    assert by_ref["BVbool"]["score"] == 0.0
    assert by_ref["BVbool"]["actions"] == []

    # 空文件与缺失键一律返回空列表，不抛异常。
    for name in ("WATCH_LOG_FILE", "VIDEO_MEMORY_FILE", "BANGUMI_WATCH_LOG_FILE", "DYNAMIC_LOG_FILE"):
        paths[name].write_text("", encoding="utf-8")
    assert host_env.host.list_creator_signals() == []

    _write_json(paths["WATCH_LOG_FILE"], [
        {"bvid": "BVlimit", "title": "限流测试", "time": "2026-08-23 10:00"},
        {"bvid": "BVlimit2", "title": "第二条", "time": "2026-08-23 09:00"},
    ])
    assert len(host_env.host.list_creator_signals(limit=1)) == 1
    assert len(host_env.host.list_creator_signals(limit=0)) == 2
    assert len(host_env.host.list_creator_signals(limit="bad")) == 2


def test_record_structure_evolution_keeps_contract(host_env):
    """P0/A5 给 watch/video_memory 加 watch_id 等字段后，对外形状与语义不变。"""
    paths = host_env.paths
    legacy_watch = {
        "time": "2025-01-01 08:00",
        "bvid": "BVlegacywatch",
        "title": "旧版观看记录",
        "score": 7,
        "review": "旧版短评",
        "actions": ["👍点赞", "💬评论"],
    }
    modern_watch = {
        "time": "2026-08-24 08:00",
        "bvid": "BVmodernwatch",
        "watch_id": "watch-uuid-20260824-0001",
        "attempt_id": "attempt-uuid-1",
        "request_id": "request-uuid-1",
        "account": "10001",
        "part": 2,
        "title": "新版观看记录",
        "up_name": "UP新",
        "up_mid": "999",
        "score": 8.5,
        "score_reason": "详实",
        "mood": "开心",
        "review": "新版长评",
        "preference_signals": [{"polarity": "positive", "value": "科技"}],
        "search_keywords": ["科技"],
        "pic": "https://i0.hdslb.com/new.jpg",
        "tname": "科技",
        "source": "proactive_watch",
        "source_detail": "recommend",
        "manual": False,
        "discovery_mode": "explore",
        "recommend_reason": "",
        "content_summary": "内部摘要不入 signals",
        "analysis_basis": "video_media",
        "content_analyzed": True,
        "actions": ["👍点赞", "🪙投币"],
        "posted_comment": "评论正文",
        "comment_rpid": 123456,
        "comment_status": "ok",
    }
    _write_json(paths["WATCH_LOG_FILE"], [legacy_watch, modern_watch])
    _write_json(paths["VIDEO_MEMORY_FILE"], {
        "BVlegacywatch": {
            "title": "旧版观看记录",
            "analysis": "旧版长分析" * 20,
            "summary": "短摘要",
            "score": 7,
            "content_analyzed": True,
            "record_kind": "watch_content",
        },
        "BVmodernwatch": {
            "bvid": "BVmodernwatch",
            "title": "新版观看记录",
            "owner_name": "UP新",
            "owner_mid": "999",
            "tname": "科技",
            "analysis": "新版长分析" * 30,
            "summary": "新版短摘要",
            "score": 8.5,
            "mood": "开心",
            "review": "新版长评",
            "time": "2026-08-24 08:01",
            "analysis_basis": "video_media",
            "content_analyzed": True,
            "record_kind": "watch_content",
            "watch_id": "watch-uuid-20260824-0001",
            "last_attempt_id": "attempt-uuid-1",
            "evaluation_status": "ok",
        },
    })
    signals = host_env.host.list_creator_signals(limit=100)
    fields = _contract()["creator_signals"]["fields"]
    assert len(signals) == 2
    for row in signals:
        _assert_matches_contract(row, fields)
    by_ref = {row["source_ref"]: row for row in signals}
    # watch_id 不是 source_ref，也不得泄漏或顶掉 bvid 合并键。
    assert set(by_ref) == {"BVlegacywatch", "BVmodernwatch"}
    assert by_ref["BVlegacywatch"]["score"] == 7.0
    assert by_ref["BVlegacywatch"]["actions"] == ["👍点赞", "💬评论"]
    assert by_ref["BVmodernwatch"]["score"] == 8.5
    assert by_ref["BVmodernwatch"]["actions"] == ["👍点赞", "🪙投币"]
    assert by_ref["BVmodernwatch"]["summary"].startswith("新版长分析")
    assert by_ref["BVmodernwatch"]["up_name"] == "UP新"
    for row in signals:
        for leaked in ("watch_id", "attempt_id", "request_id", "account", "part", "posted_comment", "comment_rpid", "preference_signals", "search_keywords"):
            assert leaked not in row


def test_signal_board_frontend_reads_fields_declared_by_contract():
    contract = _contract()["creator_signals"]
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index("function renderCreatorSignals(")
    end = source.index("\n}", start)
    block = source[start:end]
    read_fields = set(re.findall(r"\bitem\.([A-Za-z_][A-Za-z0-9_]*)", block))
    host_fields = {"title", "summary", "source", "tags", "heat_score"}
    assert host_fields <= read_fields
    assert host_fields <= set(contract["fields"])
    # state / relevance_score 是 Creator 扩展页的可选展示字段：前端有默认值，Host 信号不提供也不报错。
    assert read_fields <= set(contract["fields"]) | {"state", "relevance_score"}
    assert 'item.state || "new"' in block
    assert "num(item.relevance_score)" in block
    # 组件类型契约、后端白名单与前端 renderer 注册保持一致。
    from core.extensions.contracts import ALLOWED_COMPONENT_TYPES
    assert "creator-signal-board" in ALLOWED_COMPONENT_TYPES
    assert '"creator-signal-board": renderCreatorSignals' in source


def test_contract_sha256_is_pinned_for_lf_normalized_protocol():
    raw = CONTRACT_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "协议文件不得带 BOM"
    normalized = raw.replace(b"\r\n", b"\n")
    assert b"\r" not in normalized, "协议文件统一按 LF 规范化后计算 SHA-256"
    digest = hashlib.sha256(normalized).hexdigest()
    assert digest == EXPECTED_CONTRACT_SHA256_LF, (
        "extension_api_v1.json 已变更：请同步 Creator 仓库 contracts/extension_api_v1.json，"
        "并更新两端测试中的规范化 SHA-256 锁定值与文档"
    )
    # 规范化哈希在 CRLF / LF 两种检出形态下必须一致。
    crlf = normalized.replace(b"\n", b"\r\n")
    assert hashlib.sha256(crlf.replace(b"\r\n", b"\n")).hexdigest() == EXPECTED_CONTRACT_SHA256_LF
