"""陪伴 CEP v2 客户端（P-02 方案 A）：独立包，旧 ``core/pc_bridge.py`` 保留不动。"""
from __future__ import annotations

from .client import (
    API_VERSION,
    CEP_VERSION,
    CepClient,
    PC_PLUGIN_NAME,
    PLUGIN_ID,
    ROUTINE_ID,
    ROUTINE_TITLE,
    SOURCE_PLUGIN,
    config_bool,
    discover_companion,
)
from .glue import (
    after_watch,
    build_companion_status,
    build_watch_candidate,
    build_watch_fact,
    cep_f1_claims_legacy_memory,
    cep_owns_owner_recommend,
    companion_diagnostics,
    get_cep_client,
    watch_recommendable,
)
from .status import (
    CATALOG,
    CATALOG_IDS,
    CONFIG_KEY_PUSH,
    CONFIG_KEY_ROLE_ACTIVITY_WRITE,
    CONFIG_KEY_ROUTINE,
    HOST_ACK_TTL,
    HOST_PRODUCT_ID,
    ProjectionState,
    TokenBucketLimiter,
    build_status_dto,
)

__all__ = [
    "API_VERSION", "CEP_VERSION", "CepClient", "PC_PLUGIN_NAME", "PLUGIN_ID",
    "ROUTINE_ID", "ROUTINE_TITLE", "SOURCE_PLUGIN", "config_bool", "discover_companion",
    "after_watch", "build_companion_status", "build_watch_candidate", "build_watch_fact",
    "cep_f1_claims_legacy_memory", "cep_owns_owner_recommend", "companion_diagnostics",
    "get_cep_client", "watch_recommendable",
    "CATALOG", "CATALOG_IDS", "CONFIG_KEY_PUSH", "CONFIG_KEY_ROLE_ACTIVITY_WRITE",
    "CONFIG_KEY_ROUTINE", "HOST_ACK_TTL", "HOST_PRODUCT_ID", "ProjectionState",
    "TokenBucketLimiter", "build_status_dto",
]
