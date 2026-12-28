"""Unified worker failure disposition & circuit-breaker settlement.

Single source of truth shared by synchronous (`daemon.py`) and parallel (`scheduler.py`)
execution paths so quota parking, zero-token auth circuit breaking, and conservative
fallback settlement behave identically across all schedulers.
"""

from __future__ import annotations

import math
from typing import Any

from . import oracle as _oracle
from . import providers as _providers
from .provider_outcome import AUTH_FAILURE_CODES


def apply_no_diff_worker_failure(
    store: Any,
    *,
    goal_id: str,
    task_id: str,
    attempt_id: str,
    gen_profile: Any,
    exec_res: Any,
    est_usd: float,
    settle_actual: float | None,
    exec_usage_src: str,
    include_task_id: bool = False,
) -> dict[str, Any]:
    """Classify and settle a worker failure that produced no worktree/tree changes.

    Precedence:
    1. Auto-resumable provider quota with valid future reset timestamp -> `park_goal_quota_wait`.
    2. Provider auth/permission/quota/model error -> `fail_attempt(..., consume_retry=False, pause_on_same_revision=...)`
       with `$0.00` settlement ONLY when strict pre-inference zero-token evidence holds.
       Because `pause_on_same_revision` fences on `goal.revision`, parallel sibling failures
       create at most ONE `switch_worker` approval while still settling cleanly without consuming retries.
    3. Ordinary worker failure -> redacted `fail_attempt` with conservative spend settlement.
    """
    fail_reason = exec_res.error or f"worker_failed:rc={exec_res.exit_code}"
    adapter_code = str(getattr(exec_res, "provider_failure_code", "") or "")
    classified_auth = (
        adapter_code
        if adapter_code in AUTH_FAILURE_CODES
        else (fail_reason if fail_reason in AUTH_FAILURE_CODES else "")
    )

    def _base_event(action: str, **extra: Any) -> dict[str, Any]:
        ev: dict[str, Any] = {"ok": True, "goal_id": goal_id, "attempt_id": attempt_id, "action": action}
        if include_task_id:
            ev["task_id"] = task_id
        ev.update(extra)
        return ev

    # 1. Structured provider_quota with valid future resetAt (<= 8d) parks goal without burning retry
    ul = _providers.classify_usage_limit(
        f"{fail_reason}\n{exec_res.output or ''}",
        payload=getattr(exec_res, "usage_limit_event", None),
    )
    if ul.auto_resumable and ul.reset_at is not None:
        store.park_goal_quota_wait(
            goal_id,
            attempt_id=attempt_id,
            reason=ul.reason,
            actual_usd=settle_actual,
            usage_source=exec_usage_src,
            reset_at=float(ul.reset_at),
            provider=gen_profile.name,
            wait_kind=ul.wait_kind or "quota",
        )
        return _base_event(
            "quota_parked",
            wait_kind="quota",
            wake_at=float(ul.reset_at),
            reason=ul.reason,
        )

    # 2. Provider auth / permission / quota / model failure circuit breaker
    if classified_auth in AUTH_FAILURE_CODES:
        known_usd_val = getattr(exec_res, "known_usd", None)
        known_usd_num: float | None = (
            float(known_usd_val)
            if (
                isinstance(known_usd_val, (int, float))
                and not isinstance(known_usd_val, bool)
                and math.isfinite(float(known_usd_val))
            )
            else None
        )
        known_usd_pos = known_usd_num is not None and known_usd_num > 0.0
        zero_known_spend = known_usd_val is None or (known_usd_num is not None and known_usd_num == 0.0)
        pre_inf_zero = bool(
            getattr(exec_res, "pre_inference_auth_failure", False)
            and int(exec_res.input_tokens or 0) == 0
            and int(exec_res.output_tokens or 0) == 0
            and int(getattr(exec_res, "cached_input_tokens", 0) or 0) == 0
            and zero_known_spend
            and (settle_actual is None or settle_actual == 0.0)
        )
        if pre_inf_zero:
            auth_settle_usd: float | None = 0.0
            auth_usage_src = "zero_token_auth_error"
        elif known_usd_pos and known_usd_num is not None and (
            (settle_actual is not None and float(settle_actual) < known_usd_num)
            or (settle_actual is None and known_usd_num > float(est_usd) + 1e-9)
        ):
            auth_settle_usd = known_usd_num
            auth_usage_src = exec_usage_src
        else:
            auth_settle_usd = settle_actual
            auth_usage_src = exec_usage_src

        redacted_err = _oracle._redact(fail_reason)
        att_res = store.fail_attempt(
            attempt_id=attempt_id,
            reason=f"infra_auth_error:{classified_auth}:{redacted_err}",
            actual_usd=auth_settle_usd,
            budget_violation=False,
            usage_source=auth_usage_src,
            consume_retry=False,
            pause_on_same_revision={
                "phase": "needs_human",
                "blocked_code": f"worker_{classified_auth}",
                "blocked_message": (
                    f"Worker {gen_profile.name!r} failed with {classified_auth} ({redacted_err}). "
                    "Switch workers via `kapi goal set-worker` then `kapi goal resume`, "
                    "or re-authenticate and run `kapi goal approve --approval-id <id> --decision approved --resume-goal`."
                ),
                "approval_kind": "switch_worker",
                "approval_title": f"Worker {gen_profile.name} blocked by {classified_auth}",
                "details": {
                    "attempt_id": attempt_id,
                    "provider": gen_profile.name,
                    "auth_code": classified_auth,
                    "error": redacted_err,
                },
            },
        )
        if att_res.get("goal_paused"):
            ev = _base_event(
                "needs_human",
                ok=False,
                blocked_code=f"worker_{classified_auth}",
                approval_id=att_res.get("approval_id"),
                error=redacted_err,
            )
            return ev
        return _base_event(
            "worker_failed",
            ok=False,
            goal_phase=att_res.get("goal_phase"),
            error=redacted_err,
        )

    # 3. Ordinary worker failure (with redacted diagnostic_tail & worker_failure evidence)
    redacted_fail = _oracle._redact(fail_reason)
    redacted_diag = _oracle._redact(str(getattr(exec_res, "diagnostic_tail", "") or ""))[:180]
    stored_fail = (
        f"{redacted_fail}: {redacted_diag}"
        if (redacted_diag and redacted_diag not in redacted_fail)
        else redacted_fail
    )
    redacted_out_tail = _oracle._redact(exec_res.output or "")[-300:]
    try:
        store.add_evidence(
            goal_id=goal_id,
            task_id=task_id,
            attempt_id=attempt_id,
            kind="worker_failure",
            summary=f"{gen_profile.name} exit={exec_res.exit_code}: {stored_fail[:240]}",
            payload={
                "provider": gen_profile.name,
                "exit_code": int(exec_res.exit_code or 0),
                "error": stored_fail[:400],
                "output_tail": redacted_out_tail,
            },
        )
    except (OSError, RuntimeError, ValueError):
        pass
    store.fail_attempt(
        attempt_id=attempt_id,
        reason=stored_fail[:400],
        actual_usd=settle_actual,
        budget_violation=False,
        usage_source=exec_usage_src,
    )
    return _base_event("worker_failed", error=exec_res.error or redacted_fail)
