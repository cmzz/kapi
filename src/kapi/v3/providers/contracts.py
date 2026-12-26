"""Minimal NativeWorker contracts and versioned ProviderSnapshot primitives.

Zero-Trust invariant: NativeWorker adapters execute, observe, resume, fork,
and interrupt coding sessions inside host CLIs/ACP servers. They MUST NEVER
sign OracleReceipt objects, mutate protected paths, or promote commits into
the MergeQueue.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ProviderCapabilities:
    """Declared native capabilities supported by a client adapter."""

    structured_stream: bool = True
    json_schema: bool = False
    effort_control: bool = False
    session_resume: bool = False
    session_fork: bool = False
    interruptible: bool = False
    acp_transport: bool = False
    app_server_transport: bool = False
    subagent_control: bool = False
    remote_environment: bool = False


@dataclass(frozen=True)
class ProviderSnapshot:
    """Versioned, passively-probed capability snapshot for a CLI/ACP provider."""

    provider: str
    binary_path: str
    binary_version: str
    instance_fingerprint: str
    capabilities: ProviderCapabilities
    auth_state: str = "unverified"  # ready | unverified | auth_required | missing
    quota_state: str = "unknown"  # ok | quota_exhausted | rate_limited | unknown
    observed_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    provenance: str = "passive_probe"

    def is_fresh(self, now: float | None = None) -> bool:
        t = time.time() if now is None else now
        return self.expires_at > t

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "binary_path": self.binary_path,
            "binary_version": self.binary_version,
            "instance_fingerprint": self.instance_fingerprint,
            "capabilities": asdict(self.capabilities),
            "auth_state": self.auth_state,
            "quota_state": self.quota_state,
            "observed_at": self.observed_at,
            "expires_at": self.expires_at,
            "provenance": self.provenance,
        }


@dataclass(frozen=True)
class NativeRunRequest:
    """Inputs for starting, resuming, or forking a NativeWorker turn."""

    prompt: str
    cwd: Path
    model: str = ""
    effort: str = ""  # low | medium | high | xhigh (normalized per provider)
    schema_path: Path | None = None
    json_schema: dict[str, Any] | None = None
    session_id: str = ""
    parent_session_id: str = ""
    fork_session: bool = False
    timeout_sec: int = 600
    permission_mode: str = "auto"
    max_steps: int | None = None
    subagents: bool | None = None
    environment: str = "local"
    settings_path: Path | None = None
    mcp_config_path: Path | None = None
    agents_config: dict[str, Any] | None = None
    retry_of: str = ""
    retry_request: str = ""
    scratch_dir: Path | None = None
    extra_env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class NativeRunHandle:
    """Opaque handle to an active or completed native session turn."""

    provider: str
    native_session_id: str = ""
    native_turn_id: str = ""
    pid: int | None = None
    transport: str = "cli"  # cli | acp | app_server | orca | t3
    argv: tuple[str, ...] = field(default_factory=tuple)
    started_at: float = field(default_factory=time.time)
    retry_strategy: str = "cold_forced"  # warm_resume | warm_fork | cold_control | cold_forced


@dataclass(frozen=True)
class RunawaySignal:
    """Deterministic inner-loop runaway detection signal for Host/Proposal adjudication."""

    kind: str  # exact_action_repeat | polling_repeat | exact_result_repeat | same_error_family
    count: int
    threshold: int
    signature: str
    detail: str
    recommended_action: str = "interrupt_and_replan"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class UsageLimitInfo:
    """Structured classification of provider quota vs bare rate-limit errors."""

    kind: str  # provider_quota | rate_limit_429 | none
    auto_resumable: bool
    reset_at: float | None = None
    wait_kind: str = ""  # "quota" when auto_resumable else ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class NativeWorker(Protocol):
    """Minimal first-class Meta-Harness client contract (7 core verbs)."""

    name: str
    binary: str

    def probe(self, *, ttl_sec: float = 300.0) -> ProviderSnapshot:
        """Passively probe binary version & capabilities without launching MCP/hooks."""
        ...

    def build_start_argv(self, req: NativeRunRequest) -> list[str]:
        """Build deterministic argv for a cold start."""
        ...

    def build_resume_argv(self, req: NativeRunRequest) -> list[str]:
        """Build deterministic argv for a warm resume (re-passing dropped options like effort)."""
        ...

    def build_fork_argv(self, req: NativeRunRequest) -> list[str]:
        """Build deterministic argv for a warm fork."""
        ...

    def observe(self, raw_output: str) -> dict[str, Any]:
        """Extract native_session_id, native_turn_id, output, errors, and runaway events."""
        ...

    def interrupt(self, handle: NativeRunHandle) -> dict[str, Any]:
        """Request graceful turn cancellation / process-group interruption."""
        ...

    def reconcile(self, handle: NativeRunHandle) -> dict[str, Any]:
        """Reconcile a persisted handle after crash/restart."""
        ...
