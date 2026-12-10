"""Gateway built-in LLM streaming metering proxy and quota governance (Layer 11).

The per-container token this proxy verifies is minted and verified in
``app.auth.llm_tokens``; the runtime reads it there too, so neither package
imports the other for it.
"""

from app.config import LLM_TOKEN_ENV
from app.llm_proxy.service import LlmProxyService, LlmUpstreamConfig, UpstreamConfigError
from app.llm_proxy.store import (
    UNMETERED_CLIENT_STATUS,
    UNMETERED_STATUS_CODES,
    UNMETERED_UPSTREAM_STATUS,
    VALID_QUOTA_SCOPES,
    VALID_SORT_FIELDS,
    EffectiveQuota,
    GroupedUsage,
    LlmUsageStore,
    QuotaCheckResult,
    QuotaPolicy,
    UsageEventRow,
    UsageQueryResult,
    UsageRecord,
    UsageSummary,
)
from app.llm_proxy.usage import (
    JsonUsageTap,
    SseUsageTap,
    UsageSnapshot,
    extract_usage,
    is_completion_path,
    prepare_llm_request_body,
)

__all__ = [
    "EffectiveQuota",
    "GroupedUsage",
    "JsonUsageTap",
    "LLM_TOKEN_ENV",
    "LlmProxyService",
    "LlmUpstreamConfig",
    "LlmUsageStore",
    "QuotaCheckResult",
    "QuotaPolicy",
    "SseUsageTap",
    "UNMETERED_CLIENT_STATUS",
    "UNMETERED_STATUS_CODES",
    "UNMETERED_UPSTREAM_STATUS",
    "UpstreamConfigError",
    "UsageEventRow",
    "UsageQueryResult",
    "UsageRecord",
    "UsageSnapshot",
    "UsageSummary",
    "VALID_QUOTA_SCOPES",
    "VALID_SORT_FIELDS",
    "extract_usage",
    "is_completion_path",
    "prepare_llm_request_body",
]
