# -*- coding: utf-8 -*-
"""自主日程日上限：新键 ``*_DAILY_MAX`` 与旧键 ``*_DAILY_LIMIT`` 的兼容规则（A9-05）。

规则（三处实现曾各写一份，此处收口）：
新键优先；仅当新键等于 schema 默认值、且旧键不等于默认值时，才用旧键的值
（升级后新键还没被人改过时，不至于因为默认值把用户原来调小的限额放大）。
"""

AUTONOMOUS_DAILY_LIMITS = {
    "reply": ("AUTONOMOUS_REPLY_DAILY_MAX", "AUTONOMOUS_REPLY_DAILY_LIMIT", 80),
    "private": ("AUTONOMOUS_PRIVATE_DAILY_MAX", "AUTONOMOUS_PRIVATE_DAILY_LIMIT", 30),
    "dynamic": ("AUTONOMOUS_DYNAMIC_DAILY_MAX", "AUTONOMOUS_DYNAMIC_DAILY_LIMIT", 2),
    "proactive": ("AUTONOMOUS_PROACTIVE_DAILY_MAX", "AUTONOMOUS_PROACTIVE_DAILY_LIMIT", 4),
}

BY_MAX_KEY = {
    max_key: (legacy_key, default)
    for max_key, legacy_key, default in AUTONOMOUS_DAILY_LIMITS.values()
}


def _to_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def autonomous_daily_max(getter, max_key, default=None):
    """按别名规则取日上限。``getter(key, default)`` 与插件 config 同形。"""
    legacy_key, schema_default = BY_MAX_KEY[max_key]
    if default is None:
        default = schema_default
    max_value = _to_int(getter(max_key, schema_default), schema_default)
    legacy_value = _to_int(getter(legacy_key, default), default)
    if max_value != schema_default or legacy_value == default:
        return max_value
    return legacy_value
