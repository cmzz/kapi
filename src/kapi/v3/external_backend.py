"""Unified external async execution backend protocol for Kapi v3.

Unifies ``t3``, ``handoff`` (ZCode), and ``orca`` behind a single registry so
``store.py`` and ``daemon.py`` never hardcode external-kind allowlists.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from . import oracle as _oracle
    from . import router as _router
    from .store import KapiStore


EXTERNAL_KINDS = frozenset({"t3", "handoff", "orca", "host_native"})


def is_external_kind(kind: str | None) -> bool:
    """Return True iff ``kind`` is a managed external execution backend."""
    return bool(kind and str(kind).strip().lower() in EXTERNAL_KINDS)


@dataclass(frozen=True)
class ExternalPollOutcome:
    """Normalized observation returned by an external backend poll/recovery step."""

    state: str  # 'running' | 'waiting_human' | 'committed' | 'failed' | 'fenced_unknown' | 'awaiting_coordinator' | 'deferred'
    reason: str = ""
    candidate_commit: str | None = None
    output: str = ""
    details: dict[str, Any] = field(default_factory=dict)


class ExternalBackend(Protocol):
    """Contract implemented by managed external execution runtimes."""

    kind: str

    def recover_attempt(
        self,
        store: KapiStore,
        goal: dict[str, Any],
        attempt: dict[str, Any],
        *,
        profiles: dict[str, _router.ModelProfile] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """Inspect/advance an in-flight external attempt. Return action dict if handled."""


_BACKENDS: dict[str, ExternalBackend] = {}


def register_backend(backend: ExternalBackend) -> None:
    _BACKENDS[backend.kind] = backend


def get_backend(kind: str | None) -> ExternalBackend | None:
    if not kind:
        return None
    _ensure_builtin_backends()
    return _BACKENDS.get(str(kind).strip().lower())


class _T3Backend:
    kind = "t3"

    def recover_attempt(
        self,
        store: KapiStore,
        goal: dict[str, Any],
        attempt: dict[str, Any],
        *,
        profiles: dict[str, _router.ModelProfile] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        if attempt["status"] != "running":
            return None
        from . import external

        if external.recover_thread(store, goal, attempt, profiles):
            return {"attempt_id": attempt["attempt_id"], "reconciled": "t3_recovered"}
        return None


class _HandoffBackend:
    kind = "handoff"

    def recover_attempt(
        self,
        store: KapiStore,
        goal: dict[str, Any],
        attempt: dict[str, Any],
        *,
        profiles: dict[str, _router.ModelProfile] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        # Handoff imports are explicit operator actions; expiry is handled uniformly below.
        return None


class _HostNativeBackend:
    kind = "host_native"

    def recover_attempt(
        self,
        store: KapiStore,
        goal: dict[str, Any],
        attempt: dict[str, Any],
        *,
        profiles: dict[str, _router.ModelProfile] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        # Host-native subagents submit explicitly via `kapi task submit`; expired leases
        # are cleaned up uniformly by reconcile_goal.
        return None


_BUILTINS_LOADED = False


def _ensure_builtin_backends() -> None:
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True
    register_backend(_T3Backend())
    register_backend(_HandoffBackend())
    register_backend(_HostNativeBackend())
    from . import orca_worker

    register_backend(orca_worker.OrcaBackend())


def reconcile_external_attempt(
    store: KapiStore,
    goal: dict[str, Any],
    attempt: dict[str, Any],
    *,
    profiles: dict[str, _router.ModelProfile] | None = None,
    now_ts: float | None = None,
    orca_client: Any = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Handle external-backend recovery for an in-flight attempt.

    Returns ``(handled, action_or_none)``. When ``handled`` is True, the caller
    (``daemon.reconcile_goal``) skips the local CLI lease-expiry path.
    """
    kind = attempt.get("external_kind")
    if not is_external_kind(kind):
        return False, None
    _ensure_builtin_backends()
    backend = _BACKENDS.get(str(kind).lower())
    if backend is None:
        return False, None
    if kind == "orca" and orca_client is not None:
        action = backend.recover_attempt(
            store, goal, attempt, profiles=profiles, now_ts=now_ts, client=orca_client
        )
    else:
        action = backend.recover_attempt(
            store, goal, attempt, profiles=profiles, now_ts=now_ts
        )
    if action is not None:
        return True, action
    return False, None


def handle_expired_external_attempt(
    store: KapiStore,
    goal: dict[str, Any],
    attempt: dict[str, Any],
    *,
    orca_client: Any = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Fail-closed expiration handling shared across all external backends."""
    aid = attempt["attempt_id"]
    kind = attempt.get("external_kind")
    if kind == "orca":
        from . import orca_worker

        return orca_worker.expire_orca_attempt(store, goal, attempt, client=orca_client)
    if kind == "host_native":
        import time as _time
        from . import daemon as _daemon
        from . import host_driver

        eff_now = float(now_ts) if now_ts is not None else _time.time()
        with _daemon._goal_git_lock(store, goal["goal_id"]):
            fresh = store.get_attempt(aid)
            if fresh.get("status") not in ("reserved", "running") or float(
                fresh.get("lease_expires_at") or 0.0
            ) > eff_now:
                return {"attempt_id": aid, "reconciled": "host_native_lease_reclaimed"}
            wt_path = Path(fresh["worktree_path"]) if fresh.get("worktree_path") else None
            archived_patch = host_driver._archive_rejected_patch(
                store.db_path,
                goal["goal_id"],
                aid,
                wt_path,
                base_commit=fresh.get("base_commit"),
                reason="host_native_lease_expired",
            )
            sent_hn = fresh.get("status") == "running"
            fail_res = store.fail_attempt(
                attempt_id=aid,
                reason="host_native_lease_expired",
                actual_usd=None if sent_hn else 0.0,
                usage_source="reserved",
                timed_out=True,
                outcome_unknown=False,
                consume_retry=False,
                require_expired_before=eff_now,
            )
            if fail_res.get("skipped_not_expired"):
                return {"attempt_id": aid, "reconciled": "host_native_lease_reclaimed"}
            host_driver._destroy_tracked_scratch(store.db_path, aid, require_tracked=False)
            return {
                "attempt_id": aid,
                "reconciled": "host_native_lease_expired",
                "archived_patch": archived_patch,
            }
    sent = attempt["status"] == "running"
    reason = "external_result_unknown" if sent else "external_not_dispatched"
    store.fail_attempt(
        attempt_id=aid,
        reason=reason,
        actual_usd=None if sent else 0.0,
        timed_out=True,
        outcome_unknown=sent,
    )
    return {"attempt_id": aid, "reconciled": reason}


def tick_orca_goal(
    store: KapiStore,
    goal_id: str,
    *,
    profiles: dict[str, _router.ModelProfile] | None = None,
    worktree_base: Path | None = None,
    lease_ttl_sec: float = 1800.0,
    oracle_fn: Callable[..., _oracle.OracleReceipt] | None = None,
    dispatch_fn: Callable[..., _router.ExecutionResult] | None = None,
    orca_client: Any = None,
) -> dict[str, Any]:
    """Delegate one non-blocking tick for an Orca-backed goal."""
    from . import orca_worker

    return orca_worker.tick_goal(
        store,
        goal_id,
        profiles=profiles,
        worktree_base=worktree_base,
        lease_ttl_sec=lease_ttl_sec,
        oracle_fn=oracle_fn,
        dispatch_fn=dispatch_fn,
        client=orca_client,
    )
