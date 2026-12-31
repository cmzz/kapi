"""Orca async external runtime backend for Kapi v3.

Kapi remains the sole authority for Goals, DAG dependencies, budget reservations,
worktree integrity, candidate sealing, independent verification, and branch
promotion. Orca supervises heterogeneous Harness workers (Claude Code, Codex,
MiMo Code, Antigravity, OpenCode, etc.), routes structured inter-agent messages,
and projects human decision gates.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .. import _legacy
from . import contracts, external, merge_queue_v3, router
from .orca_client import (AGENTS_SUPPORTING_MODEL, CoordinatorDisconnectedError, OrcaClient, OrcaError, format_worker_display_name, resolve_orca_agent_id)
from .store import BudgetExceededError, ConflictError, KapiStore, NotFoundError


# Positive whitelist of Orca `worker-stop` processAction/status values proving exit.
CONFIRMED_STOP_ACTIONS = frozenset({"closed_agent_terminal", "stopped", "already_stopped", "exited", "terminated"})
# Single-source-of-truth active dispatch states eligible for live steering (soft-deny, etc.).
ACTIVE_DISPATCH_STATES = frozenset({"starting", "running", "waiting_human"})

# Single-vendor Orca agents that omit `--model` on `worker-start`, pinned to their real upstream vendor.
FIXED_AGENT_CANONICAL_VENDOR: dict[str, str] = {"mimo-code": "xiaomi", "zcode": "zhipu"}


def assert_fixed_agent_vendor_consistency(agent_id: str, gen: router.ModelProfile, ver: router.ModelProfile) -> None:
    """Reject fixed-model Orca agents whose profile model drifted from their real upstream vendor."""
    if agent_id in AGENTS_SUPPORTING_MODEL:
        return
    expected_vendor = FIXED_AGENT_CANONICAL_VENDOR.get(agent_id)
    if not expected_vendor:
        raise ValueError(f"Orca agent {agent_id!r} cannot pin model/vendor identity for profile {gen.name!r}")
    actual_gen_vendor = router.infer_underlying_vendor(gen)
    if actual_gen_vendor != expected_vendor:
        raise router.CrossVendorViolationError(
            f"Fixed Orca agent {agent_id!r} always uses upstream vendor {expected_vendor!r}, "
            f"incompatible with profile {gen.name!r} resolving to {actual_gen_vendor!r}"
        )
    actual_ver_vendor = router.infer_underlying_vendor(ver)
    if actual_ver_vendor == expected_vendor:
        raise router.CrossVendorViolationError(f"Fixed Orca agent {agent_id!r} ({expected_vendor}) conflicts with verifier {ver.name!r} ({actual_ver_vendor})")

ALLOWED_MESSAGE_TYPES = frozenset({"status", "dispatch", "handoff", "question", "escalation", "merge_ready"})


@dataclass(frozen=True)
class ResolvedOrcaSpec:
    """Single canonical identity used for cross-vendor check, ledger, and Orca CLI launch."""

    profile: router.ModelProfile
    verifier: router.ModelProfile
    agent_id: str
    model: str
    vendor_identity: str
    fingerprint: str
    effort: str = ""


def _det_request_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256(":".join(parts).encode("utf-8")).hexdigest()[:20]
    return f"kapi-{prefix}-{digest}"


def resolve_effective_task_profile(goal: dict[str, Any], task: dict[str, Any], profiles: dict[str, router.ModelProfile]) -> ResolvedOrcaSpec:
    """Single canonical resolution of Transport ⊥ Vendor, model, cost tier, and soft budget."""
    gen_name = (task.get("generator_profile") or goal["generator_profile"]).strip()
    ver_name = goal["verifier_profile"].strip()
    gen, ver = router.assert_cross_vendor(gen_name, ver_name, profiles=profiles)

    # Constitution Invariant 4: cheap tier / mimo can never act as verifier.
    if ver.tier == "cheap" or router.infer_underlying_vendor(ver) == "xiaomi":
        raise router.CrossVendorViolationError(f"Verifier profile ({ver.name}) violates cost-tier invariant (cheap/mimo forbidden for verification)")

    if goal.get("budget_policy", "hard") not in ("soft", "observe"):
        raise ValueError("Orca runtime requires --budget-policy observe or --budget-policy soft authorization")

    if goal.get("verifier_review_mode", "off") != "off":
        from . import readonly_review as _ro_review

        eligible, _ = _ro_review.is_reviewer_eligible(goal, ver)
        if not eligible:
            raise ValueError(f"verifier profile {ver.name!r} cannot run independent evidence review")

    role = "handoff" if gen.adapter == "handoff" else "worker"
    issue = router.profile_issue(gen, role)
    if issue:
        raise ValueError(f"generator profile {gen.name!r}: {issue}")

    agent_id = resolve_orca_agent_id(gen.name, cli_bin=gen.cli_bin)
    canonical_model = router._model(gen)
    assert_fixed_agent_vendor_consistency(agent_id, gen, ver)

    return ResolvedOrcaSpec(
        profile=gen,
        verifier=ver,
        agent_id=agent_id,
        model=canonical_model,
        vendor_identity=router.canonical_profile_identity(gen),
        fingerprint=router.effective_sealed_profile_hash(
            gen, task.get("generator_profile_hash"), goal.get("profile_hash")
        ),
    )


def _pause_awaiting_coordinator(
    store: KapiStore,
    goal_id: str,
    message: str,
    *,
    expected_revision: int | None = None,
    expected_handle: str | None = None,
    expected_run_id: str | None = None,
    require_unbound: bool = False,
) -> dict[str, Any]:
    goal = store.get_goal(goal_id)
    rev = int(goal["revision"]) if expected_revision is None else int(expected_revision)
    if goal["phase"] == "active":
        paused = store.mark_orca_disconnected(
            goal_id,
            expected_revision=rev,
            message=message,
            expected_handle=expected_handle,
            expected_run_id=expected_run_id,
            require_unbound=require_unbound,
        )
        if not paused:
            return {"ok": True, "goal_id": goal_id, "action": "stale_coordinator_disconnect_ignored", "reason": message}
    return {"ok": True, "goal_id": goal_id, "action": "awaiting_coordinator", "reason": message}


def _quarantine_fenced_unknown(
    store: KapiStore,
    goal_id: str,
    attempt_id: str,
    *,
    reason: str,
    stop_evidence: str,
    timed_out: bool = False,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Delegate to single-transaction idempotent fail-closed quarantine on KapiStore."""
    return store.quarantine_external_attempt(goal_id=goal_id, attempt_id=attempt_id, reason=reason, stop_evidence=stop_evidence, timed_out=timed_out, details=details)


# ── Coordinator Binding & Takeover (`attach`) ────────────────────────────


def ensure_orca_binding(store: KapiStore, goal: dict[str, Any], *, client: OrcaClient) -> dict[str, Any]:
    """Return existing Orca Run binding or create one using the live coordinator handle."""
    gid = goal["goal_id"]
    binding = store.get_orca_binding(gid)
    if binding is not None:
        return binding
    handle = (client.coordinator_handle or "").strip()
    if not handle:
        raise CoordinatorDisconnectedError("No live Orca coordinator handle available; run inside an Orca terminal or pass --orca-handle", code="no_active_sender_terminal")
    req_id = _det_request_id("run", gid)
    created = client.run_create(f"[Kapi] {goal['title']} ({gid})", retry_request=req_id, handle=handle)
    run_id = _extract_id(created, ("run", "id"), ("runId",), ("id",))
    if not run_id:
        raise OrcaError("Orca run-create returned no run id", code="invalid_run_receipt", payload=created)
    return store.upsert_orca_binding(goal_id=gid, run_id=run_id, coordinator_handle=handle, max_concurrency=int(goal.get("max_concurrency") or 1))


def attach_goal(store: KapiStore, goal_id: str, *, coordinator_handle: str, run_id: str | None = None, resume: bool = True, client: OrcaClient | None = None) -> dict[str, Any]:
    """Attach or rebind a live Orca coordinator terminal to a Kapi goal via ``run-use``."""
    handle = (coordinator_handle or "").strip()
    if not handle:
        raise CoordinatorDisconnectedError("A live Orca terminal handle (--orca-handle or ORCA_TERMINAL_HANDLE) is required", code="no_active_sender_terminal")
    goal = store.get_goal(goal_id)
    cli = (client or OrcaClient(coordinator_handle=handle)).with_handle(handle)
    existing = store.get_orca_binding(goal_id)
    target_run = (run_id or (existing["run_id"] if existing else "") or "").strip()

    if target_run:
        cli.run_use(target_run, handle=handle)
    else:
        req_id = _det_request_id("run", goal_id)
        created = cli.run_create(f"[Kapi] {goal['title']} ({goal_id})", retry_request=req_id, handle=handle)
        target_run = _extract_id(created, ("run", "id"), ("runId",), ("id",))
        if not target_run:
            raise OrcaError("Orca run-create returned no run id", code="invalid_run_receipt", payload=created)

    binding = store.upsert_orca_binding(goal_id=goal_id, run_id=target_run, coordinator_handle=handle, max_concurrency=int(goal.get("max_concurrency") or 1))

    resumed = False
    resume_reason = ""
    if resume and goal["phase"] == "paused" and goal.get("blocked_code") == "awaiting_coordinator":
        resumed, resume_reason = store.resume_from_coordinator_wait(goal_id, expected_revision=int(goal["revision"]), run_id=target_run)

    return {
        "ok": True,
        "action": "orca_attached",
        "goal_id": goal_id,
        "run_id": target_run,
        "coordinator_handle": handle,
        "resumed": resumed,
        "resume_reason": resume_reason,
        "binding": binding,
    }


# ── Receipt Field Extractors ─────────────────────────────────────────────


def _extract_id(obj: Any, *paths: tuple[str, ...]) -> str:
    for path in paths:
        cur = obj
        for key in path:
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                cur = None
                break
        if isinstance(cur, str) and cur.strip():
            return cur.strip()
    return ""


def _extract_worker_state(show: dict[str, Any]) -> tuple[str, str, str, bool]:
    """Normalize Orca ``worker-show`` JSON into ``(state, liveness, stop_reason, waiting_human)``."""
    raw_dispatch = show.get("dispatch")
    dispatch: dict[str, Any] = raw_dispatch if isinstance(raw_dispatch, dict) else show
    raw_obs = show.get("observation")
    obs: dict[str, Any] = raw_obs if isinstance(raw_obs, dict) else {}
    raw_task = show.get("task")
    task: dict[str, Any] = raw_task if isinstance(raw_task, dict) else {}

    agent_wait = obs.get("agentWait")
    waiting_human = agent_wait is not None and bool(agent_wait)

    liveness = str(obs.get("liveness") or dispatch.get("liveness") or show.get("liveness") or "").strip().lower()

    stop_reason = str(dispatch.get("stopReason") or obs.get("stopReason") or show.get("stopReason") or "").strip().lower()

    raw_outcome = str(dispatch.get("outcome") or show.get("outcome") or "").strip().lower()

    raw_status = str(dispatch.get("status") or show.get("status") or task.get("status") or "").strip().lower()

    if liveness == "unverifiable" or stop_reason == "lost" or raw_status in ("lost", "unverifiable", "fenced", "abandoned"):
        return "lost", liveness or "unverifiable", stop_reason or raw_status, False
    if raw_outcome == "succeeded" or raw_status in ("succeeded", "completed", "done", "worker_done"):
        if raw_outcome == "failed":
            return "failed", liveness, stop_reason, False
        return "succeeded", liveness, stop_reason, False
    if raw_outcome == "failed" or raw_status in ("failed", "circuit_broken", "stopped", "cancelled", "canceled") or stop_reason == "exited":
        return "failed", liveness, stop_reason or raw_status, False
    if raw_status in ("running", "dispatched", "active", "starting", "in_progress", "ready", "waiting"):
        return "running", liveness or "live", stop_reason, waiting_human
    return "unknown", liveness, stop_reason, waiting_human


# ── Dispatch Path (Atomic Persist-Before-Mutate) ─────────────────────────


def _upstream_commits_context(store: KapiStore, task: dict[str, Any]) -> list[dict[str, str]]:
    deps = task.get("depends_on") or []
    if not deps:
        return []
    out: list[dict[str, str]] = []
    for dep_id in deps:
        atts = store.list_task_attempts(dep_id, limit=5)
        verified = next((a for a in atts if a["status"] == "verified"), None)
        if verified:
            out.append({"task_id": dep_id, "commit_sha": str(verified.get("candidate_commit") or ""), "provider": str(verified.get("provider") or "")})
    return out


def _build_orca_spec(store: KapiStore, goal: dict[str, Any], task: dict[str, Any], attempt_id: str, base_sha: str, worktree_path: Path, snapshot_rel: str | None) -> str:
    from . import daemon

    falsified = store.list_evidence(goal["goal_id"], kind="falsified_route", limit=8)
    prior_attempts = store.list_task_attempts(task["task_id"], limit=5)
    prompt = daemon._build_worker_prompt(
        goal,
        task,
        falsified,
        prior_attempts=prior_attempts,
        adapter="cli",
        constraints_tail=daemon._load_constraints_tail(store, goal["goal_id"]),
    )
    upstream = _upstream_commits_context(store, task)
    lines = [
        prompt,
        "",
        "## Kapi Orca Execution Contract",
        f"- Goal ID: `{goal['goal_id']}`",
        f"- Task ID: `{task['task_id']}`",
        f"- Attempt ID: `{attempt_id}`",
        f"- Worktree: `{worktree_path}`",
        f"- Base Commit: `{base_sha}`",
        f"- Allowed Write Scopes: `{json.dumps(task.get('write_scopes') or [], ensure_ascii=False)}`",
        f"- Protected Paths (DO NOT MODIFY): `{json.dumps(goal.get('protected_paths') or [], ensure_ascii=False)}`",
    ]
    if snapshot_rel:
        lines.append(f"- Public OpenSpec Snapshot: `{snapshot_rel}/manifest.json` (read-only)")
    if upstream:
        lines.append(f"- Verified Upstream Commits: `{json.dumps(upstream, ensure_ascii=False)}`")
    lines.append(
        "- Completion Rule: Commit or leave clean edits inside Allowed Write Scopes and report "
        "`worker_done` with structured summary (files modified & evidence path). Kapi runs independent verification."
    )
    return "\n".join(lines) + "\n"


def dispatch_task(
    store: KapiStore,
    goal: dict[str, Any],
    task: dict[str, Any],
    *,
    profiles: dict[str, router.ModelProfile],
    client: OrcaClient,
    worktree_base: Path | None = None,
    lease_ttl_sec: float = 1800.0,
) -> dict[str, Any]:
    """Reserve, prepare Kapi worktree, atomically mark starting, and launch one Orca worker."""
    from . import daemon

    gid = goal["goal_id"]
    tid = task["task_id"]
    repo_root = Path(goal["repo_root"])

    try:
        spec = resolve_effective_task_profile(goal, task, profiles)
    except (router.RouterError, ValueError, OrcaError) as exc:
        return {"ok": False, "goal_id": gid, "task_id": tid, "action": "config_error", "error": str(exc)}

    prev_binding = store.get_orca_binding(gid)
    try:
        binding = ensure_orca_binding(store, goal, client=client)
    except CoordinatorDisconnectedError as exc:
        return _pause_awaiting_coordinator(
            store,
            gid,
            str(exc),
            expected_revision=int(goal["revision"]),
            expected_handle=prev_binding["coordinator_handle"] if prev_binding else None,
            expected_run_id=prev_binding["run_id"] if prev_binding else None,
            require_unbound=(prev_binding is None),
        )

    cli = client.with_handle(binding["coordinator_handle"])
    est_usd = router.estimate_max_reservation_usd(spec.profile)

    with daemon._goal_git_lock(store, gid):
        goal = store.get_goal(gid)
        latest = store.get_latest_checkpoint(gid)
        base_sha = latest["commit_sha"] if latest else (goal.get("base_sha") or daemon._git_head(repo_root) or "")
        branch_sha = daemon._ensure_goal_branch(repo_root, base_sha or goal["base_branch"], goal["goal_branch"])
        if base_sha and branch_sha and branch_sha != base_sha:
            return {"ok": True, "goal_id": gid, "task_id": tid, "action": "branch_reconcile_retry"}
        if not base_sha:
            base_sha = branch_sha

        try:
            attempt = store.reserve_attempt(
                goal_id=gid,
                task_id=tid,
                provider=spec.profile.name,
                model=spec.model,
                estimated_max_usd=est_usd,
                lease_ttl_sec=lease_ttl_sec,
                base_commit=base_sha,
                generator_vendor=spec.vendor_identity,
                expected_revision=int(goal["revision"]),
                expected_profile_hash=spec.fingerprint,
            )
        except BudgetExceededError:
            return store.handle_budget_block(goal_id=gid, expected_revision=int(goal["revision"]), estimated_needed_usd=est_usd, action_key=f"worker:{tid}")
        except ConflictError as exc:
            return {"ok": True, "goal_id": gid, "task_id": tid, "action": "conflict", "reason": str(exc)}

        aid = attempt["attempt_id"]
        lease = attempt["lease_token"]
        wt_path: Path | None = None
        attempt_branch: str | None = None
        try:
            wt_root = worktree_base or (_legacy.home_dir() / "v3-worktrees")
            planned_wt = wt_root / gid / aid
            planned_branch = f"kapi-v3-att/{gid}/{aid}"
            with store._tx() as conn:
                conn.execute(
                    """UPDATE attempts
                       SET external_kind='orca', profile_hash=?, worktree_path=?, attempt_branch=?, base_commit=?
                       WHERE attempt_id=?""",
                    (spec.fingerprint, str(planned_wt), planned_branch, base_sha, aid),
                )
            wt_path, attempt_branch, actual_base = daemon._create_attempt_worktree(repo_root, gid, aid, goal["goal_branch"], worktree_base=wt_root)
            if actual_base and base_sha and actual_base != base_sha:
                raise ConflictError("worktree base diverged from authoritative checkpoint")

            snapshot_rel: str | None = None
            if goal.get("contract"):
                snap = contracts.expose_snapshot(goal["contract"], wt_path)
                snapshot_rel = str(snap.relative_to(wt_path))

            cli.ensure_workspace(repo_root, wt_path)

            orca_deps: list[str] = []
            for dep_tid in task.get("depends_on") or []:
                dep_disp = store.get_latest_external_dispatch_for_task(gid, dep_tid)
                if dep_disp and dep_disp.get("external_task_id"):
                    orca_deps.append(dep_disp["external_task_id"])

            task_label = task.get("item_key") or tid
            display_name = format_worker_display_name(task_label, task["subject"], spec.agent_id)
            spec_text = _build_orca_spec(store, goal, task, aid, base_sha, wt_path, snapshot_rel)

            task_req_id = _det_request_id("task", gid, tid, aid)
            start_req_id = _det_request_id("start", gid, tid, aid)

            store.create_external_dispatch(
                attempt_id=aid,
                goal_id=gid,
                backend="orca",
                server_id="local",
                run_id=binding["run_id"],
                request_id=start_req_id,
                coordinator_handle=binding["coordinator_handle"],
                workspace_path=str(wt_path.resolve()),
                agent_id=spec.agent_id,
                model_id=spec.model,
                profile_hash=spec.fingerprint,
                lifecycle_state="intent",
                meta={"task_request_id": task_req_id, "display_name": display_name},
            )
        except CoordinatorDisconnectedError as exc:
            store.fail_attempt(attempt_id=aid, reason="coordinator_disconnected_pre_dispatch", actual_usd=0.0)
            if wt_path is not None:
                daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)
            return _pause_awaiting_coordinator(
                store,
                gid,
                str(exc),
                expected_revision=int(goal["revision"]),
                expected_handle=binding["coordinator_handle"],
                expected_run_id=binding["run_id"],
            )
        except Exception as exc:
            store.fail_attempt(attempt_id=aid, reason=f"orca_setup_failed:{exc}", actual_usd=0.0)
            if wt_path is not None:
                daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)
            return {"ok": False, "goal_id": gid, "task_id": tid, "attempt_id": aid, "action": "worker_failed", "error": str(exc)}

    # Release _goal_git_lock before Orca CLI calls.
    try:
        orca_task_rec = cli.task_create(
            run_id=binding["run_id"],
            spec_text=spec_text,
            task_title=task["subject"],
            display_name=display_name,
            deps=orca_deps or None,
            retry_request=task_req_id,
        )
        orca_task_id = _extract_id(orca_task_rec, ("task", "id"), ("taskId",), ("id",))
        if not orca_task_id:
            raise OrcaError("Orca task-create returned no task id", code="invalid_task_receipt", payload=orca_task_rec)

        # Single atomic transaction: verify lease/goal ownership + reserved->running + intent->starting + dispatch_sent_at!
        store.begin_external_dispatch(attempt_id=aid, lease_token=lease, external_task_id=orca_task_id)

        started = cli.worker_start(
            run_id=binding["run_id"],
            orca_task_id=orca_task_id,
            worktree_path=wt_path,
            agent_id=spec.agent_id,
            model=spec.model or None,
            effort=spec.effort or os.environ.get("KAPI_WORKER_EFFORT", "").strip() or None,
            retry_request=start_req_id,
        )
        dispatch_id = _extract_id(started, ("dispatch", "id"), ("dispatchId",), ("id",))
        if not dispatch_id:
            raise OrcaError("Orca worker-start returned no dispatch id", code="outcome_unknown", payload=started)
        try:
            store.update_external_dispatch(aid, dispatch_id=dispatch_id, lifecycle_state="running", meta_patch={"start_receipt": started})
        except ConflictError:
            cur_disp = store.get_external_dispatch(aid)
            if cur_disp and cur_disp.get("lifecycle_state") == "fenced_unknown":
                # Preserve immutable fence + worktree lock: persist intent BEFORE abandon RPC, then record honest outcome!
                store.update_external_dispatch(
                    aid,
                    dispatch_id=dispatch_id,
                    lifecycle_state=None,
                    meta_patch={"late_start_receipt": started, "late_abandon_requested_at": time.time()},
                )
                abandon_ok, abandon_err = _call_worker_abandon(cli, dispatch_id, retry_request=_det_request_id("late-abandon", gid, aid))
                stop_ev = "abandoned" if abandon_ok else "abandon_uncertain"
                store.update_external_dispatch(
                    aid,
                    lifecycle_state=None,
                    stop_evidence=stop_ev,
                    meta_patch={"late_abandoned": abandon_ok, **({"late_abandon_error": abandon_err} if abandon_err else {})},
                )
                return {
                    "ok": False,
                    "goal_id": gid,
                    "task_id": tid,
                    "attempt_id": aid,
                    "action": "fenced_unknown",
                    "dispatch_id": dispatch_id,
                    "late_abandoned": abandon_ok,
                    "stop_evidence": stop_ev,
                    **({"late_abandon_error": abandon_err} if abandon_err else {}),
                }
            raise
        return {
            "ok": True,
            "goal_id": gid,
            "task_id": tid,
            "attempt_id": aid,
            "action": "orca_dispatched",
            "run_id": binding["run_id"],
            "orca_task_id": orca_task_id,
            "dispatch_id": dispatch_id,
            "agent_id": spec.agent_id,
            "model": spec.model,
            "provider": spec.profile.name,
        }
    except CoordinatorDisconnectedError as exc:
        disp = store.get_external_dispatch(aid)
        if not (disp and disp.get("dispatch_sent_at")):
            cur_att = store.get_attempt(aid)
            if cur_att["status"] == "reserved":
                store.fail_attempt(attempt_id=aid, reason="coordinator_disconnected_pre_dispatch", actual_usd=0.0)
            if wt_path is not None and not store.is_worktree_locked(aid):
                daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)
        return _pause_awaiting_coordinator(
            store,
            gid,
            str(exc),
            expected_revision=int(goal["revision"]),
            expected_handle=binding["coordinator_handle"],
            expected_run_id=binding["run_id"],
        )
    except ConflictError as exc:
        # Lease expired or goal revoked before dispatch_sent_at -> safe $0 abort!
        disp = store.get_external_dispatch(aid)
        if not (disp and disp.get("dispatch_sent_at")):
            cur_att = store.get_attempt(aid)
            if cur_att["status"] == "reserved":
                store.fail_attempt(attempt_id=aid, reason=f"orca_revoked_before_send:{exc}", actual_usd=0.0)
            if wt_path is not None and not store.is_worktree_locked(aid):
                daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)
        return {"ok": True, "goal_id": gid, "task_id": tid, "attempt_id": aid, "action": "conflict", "reason": str(exc)}
    except OrcaError as exc:
        disp = store.get_external_dispatch(aid)
        sent = bool(disp and disp.get("dispatch_sent_at"))
        if not sent:
            store.fail_attempt(attempt_id=aid, reason=f"orca_pre_start_failed:{exc.code}", actual_usd=0.0)
            if wt_path is not None:
                daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)
            return {"ok": False, "goal_id": gid, "task_id": tid, "attempt_id": aid, "action": "worker_failed", "error": str(exc)}
        store.update_external_dispatch(aid, meta_patch={"last_start_error": {"code": exc.code, "message": str(exc)}})
        return {"ok": True, "goal_id": gid, "task_id": tid, "attempt_id": aid, "action": "orca_start_uncertain", "error": str(exc)}


# ── 4-Fault-Point Crash Recovery & Polling ───────────────────────────────


def _try_adopt_dispatch_from_run(client: OrcaClient, *, run_id: str, orca_task_id: str | None, workspace_path: str | None, agent_id: str | None) -> tuple[str, bool, str]:
    """Safely look up a uniquely matching dispatch in ``worker-list``.

    Returns ``(dispatch_id_or_empty, ambiguous, retryable_error)``.
    Never swallows ``CoordinatorDisconnectedError``.
    """
    if not orca_task_id:
        return "", False, ""
    try:
        listing = client.worker_list(run_id=run_id)
    except CoordinatorDisconnectedError:
        raise
    except OrcaError as exc:
        return "", False, str(exc)

    workers = listing.get("workers") or listing.get("dispatches") or listing.get("items") or []
    if not isinstance(workers, list):
        return "", False, "invalid_worker_list_payload"

    norm_wt = str(Path(workspace_path).resolve()) if workspace_path else ""
    matches: list[str] = []
    for item in workers:
        if not isinstance(item, dict):
            continue
        tid = _extract_id(item, ("taskId",), ("task", "id"))
        if tid != orca_task_id:
            continue
        did = _extract_id(item, ("dispatchId",), ("dispatch", "id"), ("id",))
        if not did:
            continue
        # Verify agent and workspace when reported by worker-list.
        item_agent = str(item.get("agent") or item.get("agentId") or "").strip().lower()
        if agent_id and item_agent and item_agent != agent_id.lower():
            continue
        item_wt = str(item.get("worktree") or item.get("workspacePath") or "").strip()
        if item_wt.startswith("path:"):
            item_wt = item_wt[len("path:"):]
        if norm_wt and item_wt and str(Path(item_wt).resolve()) != norm_wt:
            continue
        matches.append(did)

    if len(matches) > 1:
        return "", True, ""
    if len(matches) == 1:
        return matches[0], False, ""
    return "", False, ""


def recover_orca_attempt(
    store: KapiStore,
    goal: dict[str, Any],
    attempt: dict[str, Any],
    *,
    profiles: dict[str, router.ModelProfile] | None = None,
    now_ts: float | None = None,
    client: OrcaClient | None = None,
) -> dict[str, Any] | None:
    """Reconcile an in-flight Orca attempt across all 4 crash fault points."""
    gid = goal["goal_id"]
    aid = attempt["attempt_id"]
    status = attempt["status"]
    if status not in ("reserved", "running"):
        return None

    now = now_ts if now_ts is not None else time.time()
    expired = float(attempt["lease_expires_at"]) <= now

    disp = store.get_external_dispatch(aid)
    if disp is None:
        if not expired:
            # Another process may still be finishing setup under a live lease!
            return {"attempt_id": aid, "reconciled": "orca_setup_inflight"}
        store.fail_attempt(attempt_id=aid, reason="orca_not_dispatched", actual_usd=0.0, timed_out=True)
        return {"attempt_id": aid, "reconciled": "orca_not_dispatched"}

    if disp["lifecycle_state"] == "fenced_unknown":
        # Complete idempotent quarantine if a prior crash interrupted mid-quarantine.
        return _quarantine_fenced_unknown(
            store,
            gid,
            aid,
            reason=str(disp["meta"].get("quarantine_reason") or "fenced_unknown"),
            stop_evidence=str(disp.get("stop_evidence") or "unknown"),
        )

    binding = store.get_orca_binding(gid)
    handle = ((binding["coordinator_handle"] if binding else "") or disp.get("coordinator_handle") or "")
    cli = (client or OrcaClient(coordinator_handle=handle)).with_handle(handle)

    # Fault Point 1: unsent intent (dispatch_sent_at is None).
    # NEVER reclaim while lease is still active (protects concurrent dispatch_task in flight!).
    if not disp.get("dispatch_id") and not disp.get("dispatch_sent_at"):
        if not expired:
            return {"attempt_id": aid, "reconciled": "orca_intent_inflight"}
        store.update_external_dispatch(aid, lifecycle_state="stopped", stop_evidence="not_sent")
        store.fail_attempt(attempt_id=aid, reason="orca_not_dispatched", actual_usd=0.0, timed_out=True)
        return {"attempt_id": aid, "reconciled": "orca_not_dispatched"}

    # Fault Point 2: crashed MID worker-start (dispatch_sent_at set, dispatch_id missing).
    dispatch_id = disp.get("dispatch_id") or ""
    if not dispatch_id:
        try:
            req_info = cli.request_show(disp["request_id"])
        except CoordinatorDisconnectedError as exc:
            _pause_awaiting_coordinator(store, gid, str(exc), expected_revision=int(goal["revision"]), expected_handle=handle or None, expected_run_id=disp.get("run_id"))
            return {"attempt_id": aid, "reconciled": "awaiting_coordinator"}
        except OrcaError as exc:
            if expired:
                return _quarantine_fenced_unknown(store, gid, aid, reason=f"orca_request_show_expired:{exc.code}", stop_evidence="request_show_timeout", timed_out=True)
            return {"attempt_id": aid, "reconciled": "orca_request_show_retry", "error": str(exc)}

        req_status = str(req_info.get("status") or req_info.get("state") or "").strip().lower()
        if req_status == "completed":
            receipt = req_info.get("result") or req_info.get("outcome") or req_info
            dispatch_id = _extract_id(receipt, ("dispatch", "id"), ("dispatchId",), ("id",))
            if dispatch_id:
                store.update_external_dispatch(aid, dispatch_id=dispatch_id, lifecycle_state="running", meta_patch={"recovered_via": "request_show"})
            else:
                return _quarantine_fenced_unknown(store, gid, aid, reason="orca_completed_without_dispatch_id", stop_evidence="unknown", details={"request_show": req_info})
        elif req_status == "pending":
            if expired:
                return _quarantine_fenced_unknown(
                    store,
                    gid,
                    aid,
                    reason="orca_start_pending_expired",
                    stop_evidence="pending_timeout",
                    timed_out=True,
                    details={"request_id": disp["request_id"]},
                )
            return {"attempt_id": aid, "reconciled": "orca_start_pending"}
        else:
            # Orca contract: 'absent' is NOT proof nothing happened. Check worker-list safely.
            try:
                adopted, ambiguous, list_err = _try_adopt_dispatch_from_run(
                    cli,
                    run_id=disp["run_id"] or "",
                    orca_task_id=disp.get("external_task_id"),
                    workspace_path=disp.get("workspace_path"),
                    agent_id=disp.get("agent_id"),
                )
            except CoordinatorDisconnectedError as exc:
                _pause_awaiting_coordinator(store, gid, str(exc), expected_revision=int(goal["revision"]), expected_handle=handle or None, expected_run_id=disp.get("run_id"))
                return {"attempt_id": aid, "reconciled": "awaiting_coordinator"}

            if list_err:
                if expired:
                    return _quarantine_fenced_unknown(store, gid, aid, reason=f"orca_worker_list_expired:{list_err}", stop_evidence="worker_list_timeout", timed_out=True)
                return {"attempt_id": aid, "reconciled": "orca_worker_list_retry", "error": list_err}
            if ambiguous:
                return _quarantine_fenced_unknown(
                    store,
                    gid,
                    aid,
                    reason="orca_ambiguous_dispatch_adoption",
                    stop_evidence="ambiguous_adoption",
                    details={"external_task_id": disp.get("external_task_id")},
                )
            if adopted:
                dispatch_id = adopted
                store.update_external_dispatch(aid, dispatch_id=dispatch_id, lifecycle_state="running", meta_patch={"recovered_via": "worker_list_adopt"})
            else:
                sent_at = float(disp.get("dispatch_sent_at") or 0.0)
                # Align with OrcaClient.worker_start's effective timeout: max(60.0, cli.timeout_sec) + 5.0
                start_grace = max(60.0, float(getattr(cli, "timeout_sec", 30.0))) + 5.0
                if (not expired and not disp.get("meta", {}).get("last_start_error") and sent_at > 0.0 and (now - sent_at) < start_grace):
                    return {"attempt_id": aid, "reconciled": "orca_start_inflight"}
                return _quarantine_fenced_unknown(
                    store,
                    gid,
                    aid,
                    reason="external_result_unknown",
                    stop_evidence="absent_request",
                    details={"request_id": disp["request_id"], "request_status": req_status or "absent"},
                )

    # Fault Point 3 & normal polling: inspect live Dispatch via worker-show.
    if expired:
        return expire_orca_attempt(store, goal, attempt, client=cli)

    try:
        show = cli.worker_show(dispatch_id)
    except CoordinatorDisconnectedError as exc:
        _pause_awaiting_coordinator(store, gid, str(exc), expected_revision=int(goal["revision"]), expected_handle=handle or None, expected_run_id=disp.get("run_id"))
        return {"attempt_id": aid, "reconciled": "awaiting_coordinator"}
    except OrcaError as exc:
        return {"attempt_id": aid, "reconciled": "orca_poll_retry", "error": str(exc)}

    state, liveness, stop_reason, waiting_human = _extract_worker_state(show)
    if state == "running":
        new_life = "waiting_human" if waiting_human else "running"
        store.update_external_dispatch(aid, lifecycle_state=new_life, meta_patch={"last_liveness": liveness, "waiting_human": waiting_human})
        return {"attempt_id": aid, "reconciled": f"orca_{new_life}", "dispatch_id": dispatch_id}

    if state == "lost":
        return _quarantine_fenced_unknown(
            store,
            gid,
            aid,
            reason=f"orca_worker_lost:{stop_reason or liveness}",
            stop_evidence="unverifiable",
            details={"dispatch_id": dispatch_id, "liveness": liveness, "stop_reason": stop_reason},
        )

    bounded_diag = ""
    try:
        read_res = cli.worker_read(dispatch_id, source="auto", limit=20)
        bounded_diag = json.dumps(read_res, ensure_ascii=False)[:2000]
    except OrcaError:
        pass

    if state == "failed":
        store.update_external_dispatch(aid, lifecycle_state="settled_failed", meta_patch={"stop_reason": stop_reason, "diag_tail": bounded_diag[:500]})
        store.fail_attempt(attempt_id=aid, reason=f"orca_worker_failed:{stop_reason or 'worker_reported_failed'}", actual_usd=None, outcome_unknown=False)
        try:
            cli.worker_keep_open(dispatch_id)
        except OrcaError:
            pass
        return {"attempt_id": aid, "reconciled": "orca_worker_failed", "dispatch_id": dispatch_id}

    if state == "succeeded":
        from . import daemon

        seal_err: str | None = None
        retry_err: str | None = None
        already_status: str | None = None
        with daemon._goal_git_lock(store, gid):
            current = store.get_attempt(aid)
            if current["status"] != "running":
                already_status = current["status"]
            else:
                try:
                    external._seal_external(store, store.get_goal(gid), current)
                except ValueError as exc:
                    seal_err = str(exc)
                except (ConflictError, RuntimeError, OSError) as exc:
                    retry_err = str(exc)

        if already_status is not None:
            return {"attempt_id": aid, "reconciled": f"already_{already_status}"}
        if seal_err is not None:
            store.update_external_dispatch(aid, lifecycle_state="settled_failed", meta_patch={"seal_rejection": seal_err})
            store.fail_attempt(attempt_id=aid, reason=seal_err, actual_usd=None)
            try:
                cli.worker_keep_open(dispatch_id)
            except OrcaError:
                pass
            return {"attempt_id": aid, "reconciled": "orca_seal_rejected", "reason": seal_err}
        if retry_err is not None:
            return {"attempt_id": aid, "reconciled": "orca_seal_retry", "error": retry_err}

        store.update_external_dispatch(aid, lifecycle_state="settled_ok", meta_patch={"diag_tail": bounded_diag[:500]})
        return {"attempt_id": aid, "reconciled": "orca_committed_for_verification", "dispatch_id": dispatch_id}

    return {"attempt_id": aid, "reconciled": "orca_state_unknown", "dispatch_id": dispatch_id}


def expire_orca_attempt(store: KapiStore, goal: dict[str, Any], attempt: dict[str, Any], *, client: OrcaClient | None = None) -> dict[str, Any]:
    """Handle lease timeout with positive-whitelist stop confirmation and fail-closed quarantine."""
    gid = goal["goal_id"]
    aid = attempt["attempt_id"]
    disp = store.get_external_dispatch(aid)
    if disp is None or not disp.get("dispatch_id"):
        sent = bool(disp and disp.get("dispatch_sent_at"))
        if not sent:
            store.fail_attempt(attempt_id=aid, reason="orca_not_dispatched", actual_usd=0.0, timed_out=True)
            return {"attempt_id": aid, "reconciled": "orca_not_dispatched"}
        return _quarantine_fenced_unknown(store, gid, aid, reason="external_result_unknown", stop_evidence="timeout_before_dispatch_id", timed_out=True)

    dispatch_id = disp["dispatch_id"]
    handle = disp.get("coordinator_handle") or ""
    cli = (client or OrcaClient(coordinator_handle=handle)).with_handle(handle)
    stop_req = _det_request_id("stop", gid, aid)

    try:
        stop_res = cli.worker_stop(dispatch_id, retry_request=stop_req)
    except CoordinatorDisconnectedError as exc:
        _pause_awaiting_coordinator(store, gid, str(exc), expected_revision=int(goal["revision"]), expected_handle=handle or None, expected_run_id=disp.get("run_id"))
        return {"attempt_id": aid, "reconciled": "awaiting_coordinator"}
    except OrcaError as exc:
        return _quarantine_fenced_unknown(store, gid, aid, reason=f"orca_stop_error:{exc.code}", stop_evidence="stop_unknown", timed_out=True)

    inner = OrcaClient._result_dict(stop_res.data)
    proc_action = str(inner.get("processAction") or inner.get("status") or "").strip().lower()
    # Positive whitelist ONLY: empty, malformed, or unrecognized responses ALWAYS fail-closed!
    confirmed_stopped = (
        stop_res.ok
        and bool(stop_res.data)
        and stop_res.error_code != "stop_unknown"
        and inner.get("stopUnknown") is not True
        and proc_action in CONFIRMED_STOP_ACTIONS
    )
    if not confirmed_stopped:
        return _quarantine_fenced_unknown(
            store,
            gid,
            aid,
            reason="orca_stop_unknown",
            stop_evidence="stop_unknown",
            timed_out=True,
            details={"dispatch_id": dispatch_id, "stop_response": stop_res.data},
        )

    store.update_external_dispatch(aid, lifecycle_state="stopped", stop_evidence="stopped", meta_patch={"process_action": proc_action})
    store.fail_attempt(attempt_id=aid, reason="orca_lease_expired_stopped", actual_usd=None, timed_out=True, outcome_unknown=False)
    return {"attempt_id": aid, "reconciled": "orca_stopped", "dispatch_id": dispatch_id}


def _call_worker_abandon(cli: OrcaClient, dispatch_id: str, *, retry_request: str) -> tuple[bool, str | None]:
    """Invoke ``worker-abandon`` honestly: only ``OrcaCallResult.ok == True`` confirms abandonment."""
    try:
        res = cli.worker_abandon(dispatch_id, retry_request=retry_request)
        if res.ok:
            return True, None
        detail = (res.error_message or res.raw_stderr or res.raw_stdout or "worker_abandon_failed").strip()[:200]
        return False, f"rc={res.returncode}:{detail}"
    except OrcaError as exc:
        return False, f"{exc.code}:{exc}"


def abandon_orca_attempt(store: KapiStore, goal_id: str, attempt_id: str, *, client: OrcaClient | None = None) -> dict[str, Any]:
    """Explicit operator abandonment: fences Dispatch without claiming process exit."""
    disp = store.get_external_dispatch(attempt_id)
    if disp is None or disp.get("goal_id") != goal_id or not disp.get("dispatch_id"):
        raise ConflictError(f"no active Orca dispatch found for attempt {attempt_id} in goal {goal_id}")
    # Persist abandonment intent before external RPC so uncertain timeouts still fail closed.
    store.update_external_dispatch(attempt_id, meta_patch={"abandon_requested_at": time.time()})
    handle = disp.get("coordinator_handle") or ""
    cli = (client or OrcaClient(coordinator_handle=handle)).with_handle(handle)
    req_id = _det_request_id("abandon", goal_id, attempt_id)
    abandon_ok, abandon_err = _call_worker_abandon(cli, disp["dispatch_id"], retry_request=req_id)
    confirmed = bool(abandon_ok and abandon_err is None)
    return _quarantine_fenced_unknown(
        store,
        goal_id,
        attempt_id,
        reason="orca_worker_abandoned" if confirmed else "orca_worker_abandon_uncertain",
        stop_evidence="abandoned" if confirmed else "abandon_uncertain",
        details={"dispatch_id": disp["dispatch_id"], "abandon_ok": abandon_ok, **({"abandon_error": abandon_err} if abandon_err else {})},
    )


def soft_deny_orca_attempt(
    store: KapiStore,
    goal_id: str,
    attempt_id: str,
    *,
    prompt_id: str,
    reason: str,
    client: OrcaClient | None = None,
) -> dict[str, Any]:
    """Soft-deny one worker permission prompt while keeping worker context alive (zero contract/budget expansion)."""
    clean_prompt = str(prompt_id or "").strip()
    clean_reason = str(reason or "").strip()[:500]
    if not clean_prompt:
        raise ValueError("prompt_id is required")
    if not clean_reason:
        raise ValueError("reason is required for soft-deny steering")
    disp = store.get_external_dispatch(attempt_id)
    if disp is None or disp.get("goal_id") != goal_id or not disp.get("dispatch_id"):
        raise ConflictError(f"no active Orca dispatch found for attempt {attempt_id} in goal {goal_id}")
    if disp.get("lifecycle_state") not in ACTIVE_DISPATCH_STATES:
        raise ConflictError(f"Orca dispatch for attempt {attempt_id} is not active ({disp.get('lifecycle_state')})")
    att = store.get_attempt(attempt_id)
    if att.get("status") not in ("reserved", "running"):
        raise ConflictError(f"attempt {attempt_id} is not active ({att.get('status')})")
    handle = disp.get("coordinator_handle") or ""
    cli = (client or OrcaClient(coordinator_handle=handle)).with_handle(handle)
    req_id = _det_request_id("deny", goal_id, attempt_id, clean_prompt, clean_reason)
    with store._tx() as conn:
        store._append_event(
            conn,
            goal_id,
            "orca.permission_soft_deny_requested",
            {"attempt_id": attempt_id, "dispatch_id": disp["dispatch_id"], "prompt_id": clean_prompt, "reason": clean_reason, "request_id": req_id},
        )
    try:
        res = cli.deny(disp["dispatch_id"], prompt_id=clean_prompt, reason=clean_reason, retry_request=req_id)
    except Exception as exc:
        with store._tx() as conn:
            store._append_event(
                conn,
                goal_id,
                "orca.permission_soft_deny_failed",
                {"attempt_id": attempt_id, "dispatch_id": disp["dispatch_id"], "prompt_id": clean_prompt, "reason": clean_reason, "ok": False, "error": str(exc)[:240]},
            )
        raise
    with store._tx() as conn:
        store._append_event(
            conn,
            goal_id,
            "orca.permission_soft_denied" if res.ok else "orca.permission_soft_deny_failed",
            {
                "attempt_id": attempt_id,
                "dispatch_id": disp["dispatch_id"],
                "prompt_id": clean_prompt,
                "reason": clean_reason,
                "ok": bool(res.ok),
                "returncode": int(res.returncode),
            },
        )
    return {
        "ok": bool(res.ok),
        "goal_id": goal_id,
        "attempt_id": attempt_id,
        "dispatch_id": disp["dispatch_id"],
        "prompt_id": clean_prompt,
        "reason": clean_reason,
        "worker_kept_alive": bool(res.ok),
        "request_id": req_id,
        "data": res.data if isinstance(res.data, dict) else {},
        **({"error": (res.error_message or res.raw_stderr or res.raw_stdout or "orca_deny_failed").strip()[:240]} if not res.ok else {}),
    }


def on_attempt_finalized(store: KapiStore, goal: dict[str, Any], attempt: dict[str, Any], *, client: OrcaClient | None = None) -> None:
    """Project final Kapi verification outcome back to Orca (release on pass, keep-open on fail)."""
    aid = attempt["attempt_id"]
    disp = store.get_external_dispatch(aid)
    if disp is None or not disp.get("dispatch_id") or disp.get("worktree_locked"):
        return
    handle = disp.get("coordinator_handle") or ""
    cli = (client or OrcaClient(coordinator_handle=handle)).with_handle(handle)
    dispatch_id = disp["dispatch_id"]
    run_id = disp.get("run_id") or ""
    orca_task_id = disp.get("external_task_id") or ""

    try:
        if attempt["status"] == "verified":
            if run_id and orca_task_id:
                cli.task_update(task_id=orca_task_id, run_id=run_id, status="completed", result=f"verified:{attempt.get('candidate_commit') or ''}")
            rel = cli.worker_release(dispatch_id, retry_request=_det_request_id("release", aid))
            store.update_external_dispatch(aid, lifecycle_state="released" if rel.ok else "settled_ok", stop_evidence="released" if rel.ok else "release_unknown")
        else:
            reason = str(attempt.get("rejection_reason") or attempt["status"])
            if run_id and orca_task_id:
                cli.task_update(task_id=orca_task_id, run_id=run_id, status="failed", result=f"rejected:{reason[:160]}")
            cli.worker_keep_open(dispatch_id)
    except OrcaError:
        pass


# ── Phase 2: Structured Messaging & Decision Gate Mirror ─────────────────


def send_structured_message(
    store: KapiStore,
    goal_id: str,
    *,
    to: str,
    subject: str,
    msg_type: str = "status",
    contract_ref: str | None = None,
    commit_sha: str | None = None,
    evidence_path: str | None = None,
    blocker: str | None = None,
    client: OrcaClient | None = None,
) -> dict[str, Any]:
    """Send structured Kapi metadata via Orca messaging (never untrusted prose commands)."""
    if msg_type not in ALLOWED_MESSAGE_TYPES:
        raise ValueError(f"unsupported message type {msg_type!r}; allowed: {sorted(ALLOWED_MESSAGE_TYPES)}")
    if not to.strip() or not subject.strip():
        raise ValueError("message recipient and subject are required")
    binding = store.get_orca_binding(goal_id)
    if binding is None:
        raise ConflictError(f"goal {goal_id} has no Orca Run binding")
    payload = {
        "schema": "kapi.orca.msg.v1",
        "goal_id": goal_id,
        "msg_type": msg_type,
        "contract_ref": contract_ref or "",
        "commit_sha": commit_sha or "",
        "evidence_path": evidence_path or "",
        "blocker": blocker or "",
    }
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    cli = (client or OrcaClient(coordinator_handle=binding["coordinator_handle"])).with_handle(binding["coordinator_handle"])
    req_id = _det_request_id("msg", goal_id, to, msg_type, subject, body)
    sent = cli.send(to=to, subject=subject, body=body, run_id=binding["run_id"], msg_type=msg_type, payload=payload, retry_request=req_id)
    with store._tx() as conn:
        store._append_event(conn, goal_id, "orca.message_sent", {"to": to, "subject": subject, "type": msg_type, "payload": payload})
    return {"ok": True, "goal_id": goal_id, "sent": sent, "payload": payload}


def poll_structured_messages(store: KapiStore, goal_id: str, *, peek: bool = True, types: list[str] | None = None, client: OrcaClient | None = None) -> dict[str, Any]:
    """Read structured messages from the goal's Orca Run inbox (non-destructive peek by default)."""
    binding = store.get_orca_binding(goal_id)
    if binding is None:
        raise ConflictError(f"goal {goal_id} has no Orca Run binding")
    cli = (client or OrcaClient(coordinator_handle=binding["coordinator_handle"])).with_handle(binding["coordinator_handle"])
    raw = cli.check(run_id=binding["run_id"], peek=peek, types=types)
    rows = raw.get("messages") or raw.get("items") or []
    normalized: list[dict[str, Any]] = []
    if isinstance(rows, list):
        for item in rows:
            if not isinstance(item, dict):
                continue
            normalized.append(
                {
                    "id": _extract_id(item, ("id",), ("messageId",)),
                    "from": str(item.get("from") or ""),
                    "type": str(item.get("type") or "status"),
                    "subject": str(item.get("subject") or ""),
                    "payload": item.get("payload") if isinstance(item.get("payload"), dict) else {},
                }
            )
    return {"ok": True, "goal_id": goal_id, "run_id": binding["run_id"], "messages": normalized}


def reply_structured_message(
    store: KapiStore,
    goal_id: str,
    *,
    message_id: str,
    contract_ref: str | None = None,
    commit_sha: str | None = None,
    evidence_path: str | None = None,
    blocker: str | None = None,
    client: OrcaClient | None = None,
) -> dict[str, Any]:
    """Reply to an Orca message with structured Kapi metadata."""
    if not message_id.strip():
        raise ValueError("message_id is required")
    binding = store.get_orca_binding(goal_id)
    if binding is None:
        raise ConflictError(f"goal {goal_id} has no Orca Run binding")
    payload = {
        "schema": "kapi.orca.msg.v1",
        "goal_id": goal_id,
        "reply_to": message_id,
        "contract_ref": contract_ref or "",
        "commit_sha": commit_sha or "",
        "evidence_path": evidence_path or "",
        "blocker": blocker or "",
    }
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    cli = (client or OrcaClient(coordinator_handle=binding["coordinator_handle"])).with_handle(binding["coordinator_handle"])
    req_id = _det_request_id("reply", goal_id, message_id, body)
    with store._tx() as conn:
        store._append_event(conn, goal_id, "orca.message_reply_intent", {"message_id": message_id, "request_id": req_id})
    try:
        replied = cli.reply(message_id=message_id, body=body, run_id=binding["run_id"], retry_request=req_id)
    except Exception as exc:
        with store._tx() as conn:
            store._append_event(conn, goal_id, "orca.message_reply_failed", {"message_id": message_id, "request_id": req_id, "error": str(exc)[:240]})
        raise
    with store._tx() as conn:
        store._append_event(conn, goal_id, "orca.message_replied", {"message_id": message_id, "request_id": req_id, "payload": payload})
    return {"ok": True, "goal_id": goal_id, "replied": replied, "payload": payload, "delivery_state": "answered_delivered"}


def reconcile_mirrored_gates(store: KapiStore, goal_id: str, *, client: OrcaClient | None = None) -> list[dict[str, Any]]:
    """Repair Orca Decision Gates whose Kapi approval is already committed (handles answered_not_delivered)."""
    proj_store = store if type(store) is KapiStore else KapiStore(store.db_path)
    repaired: list[dict[str, Any]] = []
    for gate in proj_store.list_orca_gates(goal_id):
        if gate.get("status") == "resolved":
            continue
        appr_id = str(gate["approval_id"])
        try:
            appr = proj_store.get_approval(appr_id)
        except NotFoundError:
            continue
        if appr.get("status") not in ("approved", "rejected"):
            continue
        try:
            res = resolve_mirrored_gate(proj_store, appr_id, client=client)
            if res is not None and res.get("status") == "resolved":
                repaired.append({**res, "delivery_state": "answered_delivered"})
            elif res is not None:
                repaired.append({**res, "resolved": False, "delivery_state": "answered_not_delivered"})
        except Exception as exc:
            repaired.append({"approval_id": appr_id, "gate_id": gate.get("gate_id"), "resolved": False, "delivery_state": "answered_not_delivered", "error": str(exc)[:240]})
    return repaired


def sync_approvals_to_gates(
    store: KapiStore,
    goal_id: str,
    *,
    client: OrcaClient | None = None,
    reconcile_first: bool = True,
) -> list[dict[str, Any]]:
    """Mirror pending Kapi ``human_approvals`` into Orca Decision Gates & repair resolved-but-undelivered gates."""
    import math

    binding = store.get_orca_binding(goal_id)
    if binding is None:
        return []
    if reconcile_first:
        reconcile_mirrored_gates(store, goal_id, client=client)
    goal = store.get_goal(goal_id)
    cli = (client or OrcaClient(coordinator_handle=binding["coordinator_handle"])).with_handle(binding["coordinator_handle"])
    dispatches = store.list_external_dispatches(goal_id)
    attempt_to_task = {
        str(a["attempt_id"]): str(a["task_id"])
        for a in store.list_attempts(goal_id)
        if a.get("attempt_id") and a.get("task_id")
    }
    task_by_attempt = {d["attempt_id"]: d["external_task_id"] for d in dispatches if d.get("external_task_id")}
    # dispatches are ordered created_at DESC -> setdefault keeps the latest external_task_id per Kapi task
    task_by_kapi_task: dict[str, str] = {}
    for d in dispatches:
        ext_tid = d.get("external_task_id")
        kapi_tid = d.get("task_id") or attempt_to_task.get(str(d.get("attempt_id") or ""))
        if kapi_tid and ext_tid:
            task_by_kapi_task.setdefault(str(kapi_tid), str(ext_tid))
    unique_orca_tasks = list(dict.fromkeys(v for v in task_by_attempt.values() if v))

    pending_approvals = store.list_approvals(goal_id, status="pending")
    created_gates: list[dict[str, Any]] = []
    for appr in pending_approvals:
        if store.get_orca_gate(appr["approval_id"]) is not None:
            continue
        raw_det = appr.get("details")
        det: dict[str, Any] = raw_det if isinstance(raw_det, dict) else {}
        appr_att = det.get("attempt_id")
        appr_task = appr.get("task_id") or det.get("task_id")
        target_orca_task = ""
        if appr_att and str(appr_att) in task_by_attempt:
            target_orca_task = task_by_attempt[str(appr_att)]
        elif appr_task and str(appr_task) in task_by_kapi_task:
            target_orca_task = task_by_kapi_task[str(appr_task)]
        elif not appr_att and not appr_task:
            # Goal-scoped approval: reuse single task if unambiguous, else create a dedicated goal gate task
            if len(unique_orca_tasks) == 1:
                target_orca_task = unique_orca_tasks[0]
            else:
                try:
                    trec = cli.task_create(
                        run_id=binding["run_id"],
                        spec_text=f"Dedicated goal-level decision gate anchor for {goal_id}",
                        task_title=f"Kapi Goal Decision ({goal_id})",
                        display_name=f"Goal Gate ({goal_id[:16]})",
                        retry_request=_det_request_id("goalgatetask", goal_id),
                    )
                    target_orca_task = _extract_id(trec, ("task", "id"), ("taskId",), ("id",))
                except OrcaError:
                    target_orca_task = ""
        if not target_orca_task:
            continue

        can_resume = len(pending_approvals) == 1 and not appr_task and not appr_att
        impact_bits = ["resume_goal=true" if can_resume else "resume_goal=false"]
        raw_usd = det.get("needed_usd")
        if isinstance(raw_usd, (int, float)) and not isinstance(raw_usd, bool) and math.isfinite(float(raw_usd)):
            impact_bits.append(f"needed_usd=${float(raw_usd):.2f}")
        if appr.get("kind") == "blocked_escalation" or det.get("retry_failed"):
            impact_bits.append("hint=--retry-failed")
        approve_cmd = (
            f"kapi goal approve --host orca --approval-id {appr['approval_id']} "
            f"--revision {goal['revision']}"
            + (" --resume-goal" if can_resume else "")
        )
        question = (
            f"[Kapi rev={goal['revision']}] {appr['title']} "
            f"(approval={appr['approval_id']}; impact: {', '.join(impact_bits)}; "
            f"approve via `{approve_cmd}`)"
        )
        options = ["Approve & Resume" if can_resume else "Approve", "Reject", "Inspect & Hold"]
        req_id = _det_request_id("gate", goal_id, appr["approval_id"])
        rec = cli.gate_create(orca_task_id=target_orca_task, question=question, options=options, retry_request=req_id)
        gate_id = _extract_id(rec, ("gate", "id"), ("gateId",), ("id",))
        if gate_id:
            row = store.record_orca_gate(approval_id=appr["approval_id"], goal_id=goal_id, gate_id=gate_id, orca_task_id=target_orca_task)
            created_gates.append(row)
    return created_gates


def resolve_mirrored_gate(store: KapiStore, approval_id: str, *, client: OrcaClient | None = None) -> dict[str, Any] | None:
    """Resolve an Orca Decision Gate ONLY AFTER Kapi has durably decided the approval."""
    # Use a plain projection store so HostStore's pending-approval tx guard never blocks post-commit sync.
    proj_store = store if type(store) is KapiStore else KapiStore(store.db_path)
    appr = proj_store.get_approval(approval_id)
    if appr["status"] not in ("approved", "rejected"):
        raise ConflictError(f"approval {approval_id} must be committed in Kapi before resolving Orca gate (status={appr['status']})")
    gate = proj_store.get_orca_gate(approval_id)
    if gate is None or gate["status"] == "resolved":
        return gate
    binding = proj_store.get_orca_binding(appr["goal_id"])
    if binding is None:
        updated = proj_store.mark_orca_gate_delivery_failed(approval_id, error="orca_binding_missing")
        return {**(updated or gate), "resolved": False, "delivery_state": "answered_not_delivered", "error": "orca_binding_missing"}
    cli = (client or OrcaClient(coordinator_handle=binding["coordinator_handle"])).with_handle(binding["coordinator_handle"])
    resolution = f"{appr['status']}: {appr.get('decision_note') or 'decided in Kapi'}"
    req_id = _det_request_id("gateres", appr["goal_id"], approval_id, appr["status"])
    try:
        cli.gate_resolve(gate_id=gate["gate_id"], resolution=resolution, retry_request=req_id)
    except Exception as exc:
        proj_store.mark_orca_gate_delivery_failed(approval_id, error=str(exc))
        raise
    return proj_store.mark_orca_gate_resolved(approval_id)


# ── Non-Blocking Goal Tick (Phase 1 Single-Writer + Phase 2 Parallel) ────


def tick_goal(
    store: KapiStore,
    goal_id: str,
    *,
    profiles: dict[str, router.ModelProfile] | None = None,
    worktree_base: Path | None = None,
    lease_ttl_sec: float = 1800.0,
    oracle_fn: Callable[..., Any] | None = None,
    dispatch_fn: Callable[..., Any] | None = None,
    client: OrcaClient | None = None,
) -> dict[str, Any]:
    """Execute one non-blocking tick for an Orca-backed Kapi goal."""
    from . import daemon, oracle as _oracle

    eff_profiles = profiles if profiles is not None else router.load_goal_profiles(store.get_goal(goal_id)["repo_root"])
    eff_oracle = oracle_fn or _oracle.run_oracle
    eff_dispatch = dispatch_fn or router.dispatch_profile
    cli = client or OrcaClient()

    # 0. Explicit coordinator liveness check when an Orca binding exists (detects closed tab promptly).
    existing_binding = store.get_orca_binding(goal_id)
    observed_goal = store.get_goal(goal_id)
    if existing_binding is not None and observed_goal["phase"] == "active":
        obs_handle = existing_binding["coordinator_handle"]
        obs_run_id = existing_binding["run_id"]
        obs_rev = int(observed_goal["revision"])
        try:
            cli.with_handle(obs_handle).run_current(handle=obs_handle)
        except CoordinatorDisconnectedError as exc:
            res_disc = _pause_awaiting_coordinator(store, goal_id, str(exc), expected_revision=obs_rev, expected_handle=obs_handle, expected_run_id=obs_run_id)
            if res_disc.get("action") == "awaiting_coordinator":
                return res_disc
        except OrcaError:
            pass

    # 1. Reconcile in-flight Orca workers and verify committed candidates, plus repair any undelivered resolved gates.
    if existing_binding is not None:
        try:
            reconcile_mirrored_gates(store, goal_id, client=cli)
        except OrcaError:
            pass
    rec = daemon.reconcile_goal(store, goal_id, oracle_runner=eff_oracle, profiles=eff_profiles, dispatch_fn=eff_dispatch, orca_client=cli)
    if rec.get("branch_clean") is False:
        return {"ok": True, "goal_id": goal_id, "action": "branch_reconcile_retry", "reconciled": rec["actions"]}

    goal = store.get_goal(goal_id)
    if goal.get("wait_kind") == "daily":
        return {"ok": True, "action": "daily_wait", "goal_id": goal_id, "wake_at": goal["wake_at"], "action_key": goal["wait_action_key"]}
    if goal["phase"] != "active":
        if goal["phase"] == "needs_human":
            try:
                sync_approvals_to_gates(store, goal_id, client=cli, reconcile_first=False)
            except OrcaError:
                pass
        return {
            "ok": True,
            "goal_id": goal_id,
            "action": "awaiting_coordinator" if goal.get("blocked_code") == "awaiting_coordinator" else "idle",
            "phase": goal["phase"],
            "reconciled": rec["actions"],
        }

    if goal.get("contract") and not goal["start_key"]:
        return {"ok": True, "goal_id": goal_id, "action": "awaiting_start"}

    # Fail-fast cross-vendor / cost-tier / soft-budget validation before baseline or reservation.
    try:
        resolve_effective_task_profile(goal, {"generator_profile": None}, eff_profiles)
    except (router.RouterError, ValueError, OrcaError) as exc:
        return {"ok": False, "goal_id": goal_id, "action": "config_error", "error": str(exc)}

    baseline = daemon._measure_baseline(store, goal, eff_oracle)
    if baseline:
        return baseline

    goal = store.get_goal(goal_id)
    if goal.get("contract"):
        with daemon._goal_git_lock(store, goal_id):
            daemon._ensure_goal_branch(Path(goal["repo_root"]), goal["base_sha"], goal["goal_branch"])
        from . import policy
        policy.schedule_final(store, goal)

    ready = store.list_ready_tasks(goal_id)
    if goal.get("contract") and ready and ready[0]["kind"] in ("final", "verify"):
        if store.has_inflight_attempts(goal_id):
            return {"ok": True, "goal_id": goal_id, "action": "orca_waiting_inflight", "reconciled": rec["actions"]}
        return daemon._verify_existing(store, goal, ready[0], eff_dispatch, eff_profiles, eff_oracle)

    inflight_atts = [a for a in store.list_attempts(goal_id) if a["status"] in ("reserved", "running", "committed", "verifying")]
    inflight_code_tasks = [store.get_task(a["task_id"]) for a in inflight_atts if store.get_task(a["task_id"]).get("kind", "code") == "code"]

    max_conc = max(1, int(goal.get("max_concurrency") or 1))
    to_launch = merge_queue_v3.select_parallel_ready_tasks(ready, inflight_code_tasks, max_concurrency=max_conc)

    if not to_launch:
        if inflight_atts:
            return {"ok": True, "goal_id": goal_id, "action": "orca_running", "inflight": len(inflight_atts), "reconciled": rec["actions"]}
        tasks = [t for t in store.list_tasks(goal_id) if t["status"] != "obsolete"]
        if tasks and all(t["status"] == "verified" for t in tasks) and goal.get("contract"):
            return {"ok": True, "goal_id": goal_id, "action": "acceptance_pending", "reconciled": rec["actions"]}
        if tasks and any(t["status"] == "failed" for t in tasks):
            try:
                store.pause_with_approval(
                    goal_id=goal_id,
                    expected_revision=int(goal["revision"]),
                    phase="needs_human",
                    blocked_code="tasks_exhausted",
                    blocked_message="Remaining Orca tasks are failed or blocked by failed upstream dependencies.",
                    approval_kind="blocked_escalation",
                    approval_title="Orca tasks exhausted — retry or accept best checkpoint",
                    details={"best_metric": goal["best_metric"]},
                    require_no_ready_tasks=True,
                )
            except ConflictError:
                return {"ok": True, "goal_id": goal_id, "action": "replan_superseded"}
            try:
                sync_approvals_to_gates(store, goal_id, client=cli, reconcile_first=False)
            except OrcaError:
                pass
            return {"ok": True, "goal_id": goal_id, "action": "needs_human", "reason": "tasks_exhausted"}
        return {"ok": True, "goal_id": goal_id, "action": "no_ready_tasks", "reconciled": rec["actions"]}

    # Pre-validate ALL tasks in the batch before launching any worker (prevents partial batch errors).
    for task in to_launch:
        try:
            resolve_effective_task_profile(goal, task, eff_profiles)
        except (router.RouterError, ValueError, OrcaError) as exc:
            return {"ok": False, "goal_id": goal_id, "task_id": task["task_id"], "action": "config_error", "error": str(exc)}

    dispatched: list[dict[str, Any]] = []
    for task in to_launch:
        res = dispatch_task(store, store.get_goal(goal_id), task, profiles=eff_profiles, client=cli, worktree_base=worktree_base, lease_ttl_sec=lease_ttl_sec)
        dispatched.append(res)
        if res.get("action") in ("awaiting_coordinator", "config_error", "paused_budget", "daily_wait", "branch_reconcile_retry"):
            if len(dispatched) == 1:
                return res
            break

    return {"ok": all(d.get("ok", False) for d in dispatched), "goal_id": goal_id, "action": "orca_dispatched", "dispatched": dispatched, "reconciled": rec["actions"]}


class OrcaBackend:
    """ExternalBackend adapter registered under kind ``'orca'``."""

    kind = "orca"

    def recover_attempt(
        self,
        store: KapiStore,
        goal: dict[str, Any],
        attempt: dict[str, Any],
        *,
        profiles: dict[str, router.ModelProfile] | None = None,
        now_ts: float | None = None,
        client: OrcaClient | None = None,
    ) -> dict[str, Any] | None:
        return recover_orca_attempt(store, goal, attempt, profiles=profiles, now_ts=now_ts, client=client)
