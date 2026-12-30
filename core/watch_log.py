"""watch_log 的长期存储：主文件留最近窗口，溢出的按月归档。

写入侧不再「只留 200 条」：

- ``watch_log.json`` 保留最近 ``WATCH_LOG_ACTIVE_CAP``（默认 500）条，供高频读取直接消费；
- 溢出的条目按月写进 ``data/watch_log_archive/YYYY-MM.json``（结构同样是 list，条目原样保留）；
- 需要长期数据的地方（卡片墙、自检计数）用 ``load_watch_entries()`` 合并归档 + 主文件。

为什么不是 SQLite：见进度文档 T44 的实测对比 —— 月归档把单次追加压到 9~35 ms，
SQLite 的体积约 1.8 倍且要改全部消费点。SQLite 留作预选项。

归档失败时**不裁剪主文件**：宁可文件大一点，也不丢记录。
"""

from __future__ import annotations

import os

from .safe_logger import logger

from .config import DATA_DIR, WATCH_LOG_FILE

WATCH_LOG_ACTIVE_CAP = 500
"""主文件保留的条数；超出部分按月进归档。"""

ARCHIVE_DIRNAME = "watch_log_archive"


def archive_dir() -> str:
    return os.path.join(DATA_DIR, ARCHIVE_DIRNAME)


def entry_month(entry) -> str:
    """按条目自己的 time 决定归档月份；时间格式异常时归到 unknown。"""
    text = str((entry or {}).get("time") or "")
    month = text[:7]
    if len(month) == 7 and month[4] == "-" and month[:4].isdigit():
        return month
    return "unknown"


def _entry_key(entry) -> tuple[str, str]:
    """去重键：有 watch_id 的一次真实观看各成一条，不再只按 (time, bvid) 合并。

    旧记录没有 watch_id 时保留原口径 (time, bvid) 作为兼容回退，不崩也不猜。
    """
    watch_id = str(entry.get("watch_id") or "").strip()
    if watch_id:
        return ("watch_id", watch_id)
    return ("legacy", str(entry.get("time") or "") + "\x1f" + str(entry.get("bvid") or ""))


def _archive_entries(plugin, entries):
    grouped = {}
    for item in entries:
        if isinstance(item, dict):
            grouped.setdefault(entry_month(item), []).append(item)
    if not grouped:
        return
    directory = archive_dir()
    os.makedirs(directory, exist_ok=True)
    for month, items in grouped.items():
        path = os.path.join(directory, f"{month}.json")
        existing = plugin._load_json(path, [])
        if not isinstance(existing, list):
            existing = []
        # 归档是冷数据，写入必须幂等：同一 (time, bvid) 不重复落盘，
        # 异常重试或手工恢复都不会让归档越攒越大。
        seen = {_entry_key(row) for row in existing if isinstance(row, dict)}
        fresh = []
        for item in items:
            key = _entry_key(item)
            if key in seen:
                continue
            seen.add(key)
            fresh.append(item)
        if not fresh:
            continue
        existing.extend(fresh)
        plugin._save_json(path, existing)


def _active_cap(plugin) -> int:
    """主文件保留条数：配置优先，配置缺失或非法时用默认值。"""
    try:
        return max(1, int(plugin.config.get("WATCH_LOG_ACTIVE_CAP", WATCH_LOG_ACTIVE_CAP)))
    except (AttributeError, TypeError, ValueError):
        return WATCH_LOG_ACTIVE_CAP


def append_watch_entry(plugin, entry, *, cap=None):
    """追加一条观看记录，并把溢出部分按月归档。返回主文件当前内容。"""
    limit = max(1, int(cap)) if cap is not None else _active_cap(plugin)
    rows = plugin._load_json(WATCH_LOG_FILE, [])
    if not isinstance(rows, list):
        rows = []
    rows.append(entry)
    overflow = rows[:-limit] if len(rows) > limit else []
    active = rows[-limit:]
    if overflow:
        try:
            _archive_entries(plugin, overflow)
        except Exception as exc:
            logger.warning(f"[BiliBot] 归档 watch_log 失败，暂不裁剪主文件：{exc}")
            active = rows
    plugin._save_json(WATCH_LOG_FILE, active)
    return active


_CACHE_ATTR = "_watch_log_read_cache"


def _file_signature(path):
    """文件版本签名：mtime/ctime/大小/inode 任一变化都视为需要重读。"""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)


def _read_cache(plugin):
    cache = getattr(plugin, _CACHE_ATTR, None)
    if not isinstance(cache, dict):
        cache = {"archives": {}, "main": None, "merged": {}}
        try:
            setattr(plugin, _CACHE_ATTR, cache)
        except Exception:
            return None
    if not isinstance(cache.get("archives"), dict):
        cache["archives"] = {}
    if not isinstance(cache.get("merged"), dict):
        cache["merged"] = {}
    return cache


def _load_rows(plugin, path):
    data = plugin._load_json(path, [])
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


def _merge_rows(rows):
    buckets = {}
    seq = 0
    for item in rows:
        key = _entry_key(item)
        # 主文件排在最后，覆盖归档里的同名旧条目；保留最早的出现顺序做稳定排序。
        previous = buckets.get(key)
        buckets[key] = (previous[0] if previous else seq, item)
        seq += 1
    ordered = sorted(
        buckets.values(),
        key=lambda pair: (str(pair[1].get("time") or ""), pair[0]),
    )
    return [item for _, item in ordered]


def load_watch_entries(plugin, *, months=None):
    """合并归档与主文件，按 time 升序返回。

    新记录按 watch_id 去重（同分钟同 BV 的两次真实观看互不覆盖）；无 watch_id
    的旧记录仍按 (time, bvid) 回退合并。

    B5：按文件签名（mtime/ctime/大小/inode）缓存每个月档、主文件与合并结果。
    翻页/详情只做目录列举与 stat；只有新增或内容变化的月档会被 ``_load_json``
    重新读取，未变化的历史月份不再每次全量读盘。接口与返回语义不变。
    """
    directory = archive_dir()
    names = []
    if os.path.isdir(directory):
        names = sorted(name for name in os.listdir(directory) if name.endswith(".json"))
    month_set = {str(month) for month in months} if months else None
    if month_set is not None:
        names = [name for name in names if name[:-5] in month_set]
    archive_paths = [(name, os.path.join(directory, name)) for name in names]
    archive_sigs = [(name, _file_signature(path)) for name, path in archive_paths]
    main_path = WATCH_LOG_FILE
    main_sig = _file_signature(main_path)
    cache = _read_cache(plugin)
    months_key = tuple(sorted(month_set)) if month_set is not None else None
    cacheable = (
        cache is not None
        and main_sig is not None
        and all(sig is not None for _, sig in archive_sigs)
    )
    if cacheable:
        cached = cache["merged"].get(months_key)
        if (
            isinstance(cached, dict)
            and cached.get("directory") == directory
            and cached.get("main_path") == main_path
            and cached.get("archive_sigs") == archive_sigs
            and cached.get("main_sig") == main_sig
            and isinstance(cached.get("rows"), list)
        ):
            return list(cached["rows"])

    rows = []
    archives = cache["archives"] if cache is not None else None
    live_names = set()
    for (name, path), (_, sig) in zip(archive_paths, archive_sigs):
        live_names.add(name)
        cached_rows = None
        if archives is not None and sig is not None:
            slot = archives.get((directory, name))
            if (
                isinstance(slot, dict)
                and slot.get("sig") == sig
                and isinstance(slot.get("rows"), list)
            ):
                cached_rows = slot["rows"]
        if cached_rows is None:
            cached_rows = _load_rows(plugin, path)
            if archives is not None and sig is not None:
                archives[(directory, name)] = {"sig": sig, "rows": cached_rows}
        rows.extend(cached_rows)

    active_rows = None
    if cache is not None and main_sig is not None:
        slot = cache.get("main")
        if (
            isinstance(slot, dict)
            and slot.get("sig") == main_sig
            and slot.get("path") == main_path
            and isinstance(slot.get("rows"), list)
        ):
            active_rows = slot["rows"]
    if active_rows is None:
        active_rows = _load_rows(plugin, main_path)
        if cache is not None and main_sig is not None:
            cache["main"] = {"sig": main_sig, "path": main_path, "rows": active_rows}
    rows.extend(active_rows)
    merged = _merge_rows(rows)
    if cacheable:
        cache["merged"][months_key] = {
            "directory": directory,
            "main_path": main_path,
            "archive_sigs": archive_sigs,
            "main_sig": main_sig,
            "rows": merged,
        }
    if cache is not None and month_set is None and os.path.isdir(directory):
        # 未指定月份时顺手清掉已删除月档的缓存；指定月份时保留其它月份缓存。
        for key in list(archives.keys()):
            if isinstance(key, tuple) and len(key) == 2 and key[0] == directory and key[1] not in live_names:
                archives.pop(key, None)
    return list(merged)


def update_watch_entry(plugin, bvid, patch, *, watch_id=None, entry_time=None):
    """更新观看记录：给了 ``watch_id`` 只命中那一次观看，否则回退旧口径按 bvid 找最近一条。

    先主文件、再按月归档从新到旧；命中哪条就只改哪条。
    """
    target = str(bvid or "").strip()
    wanted_id = str(watch_id or "").strip()
    wanted_time = None if entry_time is None else str(entry_time or "")
    if (not target and not wanted_id) or not isinstance(patch, dict):
        return False

    def matches(item) -> bool:
        if not isinstance(item, dict):
            return False
        if wanted_id:
            return str(item.get("watch_id") or "").strip() == wanted_id
        if wanted_time is not None:
            # 旧数据口径：按 (bvid, time) 精确落到那一条无 watch_id 的旧记录；
            # 同 (time, bvid) 有多条时无法唯一判定，宁可不改。
            return (
                str(item.get("bvid") or "") == target
                and str(item.get("time") or "") == wanted_time
                and not str(item.get("watch_id") or "").strip()
            )
        return str(item.get("bvid") or "") == target

    def unique_legacy_match(rows) -> bool:
        if wanted_time is None or wanted_id:
            return True
        return sum(1 for row in rows if matches(row)) <= 1

    active = plugin._load_json(WATCH_LOG_FILE, [])
    if isinstance(active, list):
        if not unique_legacy_match(active):
            return False
        for item in reversed(active):
            if matches(item):
                item.update(patch)
                plugin._save_json(WATCH_LOG_FILE, active)
                return True

    directory = archive_dir()
    if os.path.isdir(directory):
        for name in sorted(os.listdir(directory), reverse=True):
            if not name.endswith(".json"):
                continue
            path = os.path.join(directory, name)
            data = plugin._load_json(path, [])
            if not isinstance(data, list):
                continue
            if not unique_legacy_match(data):
                return False
            for item in reversed(data):
                if matches(item):
                    item.update(patch)
                    plugin._save_json(path, data)
                    return True
    return False


def watch_entry_count(plugin):
    """总条数（归档 + 主文件）；读不到返回 None，交给自检页显示「文件损坏」。"""
    try:
        return len(load_watch_entries(plugin))
    except Exception:
        return None
