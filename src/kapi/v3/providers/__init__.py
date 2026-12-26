"""Kapi v2.0.0 NativeWorker provider suite and Meta-Harness patterns."""

from __future__ import annotations

from typing import Any

from .clients import (
    AntigravityWorker,
    ClaudeWorker,
    CodexWorker,
    CursorWorker,
    MiniMaxCodeWorker,
    OrcaWorkerAdapter,
    T3WorkerAdapter,
)
from .contracts import (
    NativeRunHandle,
    NativeRunRequest,
    NativeWorker,
    ProviderCapabilities,
    ProviderSnapshot,
    RunawaySignal,
    UsageLimitInfo,
)
from .patterns import (
    CHECKPOINT_REF_PREFIX,
    MAX_AUTO_QUOTA_WAIT_SEC,
    OUTBOX_LANE_PRIORITY,
    VALID_TURN_STATES,
    WARM_RETRY_REQUIRED_FIELDS,
    RunawayGuard,
    TurnLifecycle,
    WarmRetryDecision,
    classify_usage_limit,
    create_attempt_checkpoint,
    ensure_provider_sessions_table,
    evaluate_warm_retry_eligibility,
    latest_provider_session,
    list_attempt_checkpoints,
    prioritize_outbox_messages,
    probe_cli_snapshot,
    record_provider_session,
    warm_retry_telemetry_summary,
)
from .transports import (
    AcpStdioClient,
    CodexAppServerClient,
    JsonRpcTransportError,
)

_PROVIDER_MAP = {
    "antigravity": AntigravityWorker,
    "agy": AntigravityWorker,
    "codex": CodexWorker,
    "claude": ClaudeWorker,
    "claude-code": ClaudeWorker,
    "cc": ClaudeWorker,
    "cursor": CursorWorker,
    "cursor-agent": CursorWorker,
    "orca": OrcaWorkerAdapter,
    "t3": T3WorkerAdapter,
    "t3code": T3WorkerAdapter,
    "mcode": MiniMaxCodeWorker,
    "minimax-code": MiniMaxCodeWorker,
}

FIRST_CLASS_PROVIDERS = ("antigravity", "codex", "claude", "cursor", "orca", "t3", "mcode")


def get_native_worker(name: str) -> NativeWorker:
    key = (name or "").strip().lower()
    cls = _PROVIDER_MAP.get(key)
    if cls is None:
        raise KeyError(f"unknown native worker provider: {name!r}")
    return cls()


def probe_all_providers(*, ttl_sec: float = 300.0) -> dict[str, dict[str, Any]]:
    return {
        pname: get_native_worker(pname).probe(ttl_sec=ttl_sec).to_dict()
        for pname in FIRST_CLASS_PROVIDERS
    }


__all__ = [
    "AcpStdioClient",
    "AntigravityWorker",
    "CHECKPOINT_REF_PREFIX",
    "ClaudeWorker",
    "CodexAppServerClient",
    "CodexWorker",
    "CursorWorker",
    "FIRST_CLASS_PROVIDERS",
    "JsonRpcTransportError",
    "MAX_AUTO_QUOTA_WAIT_SEC",
    "MiniMaxCodeWorker",
    "NativeRunHandle",
    "NativeRunRequest",
    "NativeWorker",
    "OUTBOX_LANE_PRIORITY",
    "OrcaWorkerAdapter",
    "ProviderCapabilities",
    "ProviderSnapshot",
    "RunawayGuard",
    "RunawaySignal",
    "T3WorkerAdapter",
    "TurnLifecycle",
    "UsageLimitInfo",
    "VALID_TURN_STATES",
    "WARM_RETRY_REQUIRED_FIELDS",
    "WarmRetryDecision",
    "classify_usage_limit",
    "create_attempt_checkpoint",
    "ensure_provider_sessions_table",
    "evaluate_warm_retry_eligibility",
    "get_native_worker",
    "latest_provider_session",
    "list_attempt_checkpoints",
    "prioritize_outbox_messages",
    "probe_all_providers",
    "probe_cli_snapshot",
    "record_provider_session",
    "warm_retry_telemetry_summary",
]
