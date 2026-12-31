"""Bounded async local scheduler eliminating intra-goal serialization & cross-goal HOL blocking (Kapi v1.5.0).

Pure Python stdlib (`concurrent.futures`, `threading`, `time`, `hashlib`, `tempfile`).
Zero-Trust invariants preserved:
- Every local task executes inside an isolated Git worktree with an ephemeral `$KAPI_SCRATCH_DIR`.
- `$KAPI_SCRATCH_DIR` is destroyed Fail-Closed strictly BEFORE Git sealing or Oracle verification.
- Candidate sealing runs under `daemon._goal_git_lock` via `daemon._seal_uncommitted_worktree_candidate`.
- Verification & promotion pass serially through `merge_queue_v3.verify_and_promote_rebased_candidate`
  (hermetic rebase + independent detached Oracle + ff-only CAS promote).
- An independent Outbox notification pump thread drains alerts without waiting on slow workers.
"""

from __future__ import annotations

import hashlib
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Callable

from .. import _legacy
from . import contracts as _contracts
from . import daemon as _daemon
from . import merge_queue_v3 as _mq
from . import notifications as _notifications
from . import oracle as _oracle
from . import router as _router
from .store import (BudgetExceededError, ConflictError, KapiStore, NotFoundError)


_PROGRESS_ACTIONS: frozenset[str] = frozenset({"promoted", "verified", "replanned", "rejected", "worker_failed", "goal_verified", "dispatched"})

_RETRY_ACTIONS: frozenset[str] = frozenset({"verification_deferred", "branch_reconcile_retry", "git_lookup_retry", "baseline_retry"})

_BLOCKED_PHASES: frozenset[str] = frozenset({"needs_human", "paused", "paused_budget", "blocked", "awaiting_coordinator"})


def _create_scratch_dir(attempt_id: str) -> Path:
    """Create an ephemeral per-attempt scratch directory destroyed Fail-Closed before Oracle."""
    daemon_helper = getattr(_daemon, "_create_scratch_dir", None)
    if callable(daemon_helper):
        return Path(daemon_helper(attempt_id)).resolve()
    return Path(tempfile.mkdtemp(prefix=f"kapi-scratch-{attempt_id}-")).resolve()


def _safe_invoke(callback: Callable[[dict[str, Any]], None] | None, payload: dict[str, Any]) -> None:
    if callback is None:
        return
    try:
        callback(payload)
    except Exception:
        pass


def _resolve_task_generator_profile(
    goal: dict[str, Any],
    task: dict[str, Any],
    default_profile: _router.ModelProfile,
    profiles: dict[str, _router.ModelProfile],
) -> _router.ModelProfile:
    task_prof_name = str(task.get("generator_profile") or "").strip()
    if task_prof_name and task_prof_name != default_profile.name:
        return _router.resolve_profile(task_prof_name, profiles)
    return default_profile


def _run_local_attempt_worker(
    *,
    store: KapiStore,
    goal_id: str,
    goal_snapshot: dict[str, Any],
    task: dict[str, Any],
    attempt: dict[str, Any],
    gen_profile: _router.ModelProfile,
    profiles: dict[str, _router.ModelProfile],
    repo_root: Path,
    wt_path: Path,
    attempt_branch: str,
    base_sha: str,
    scratch_dir: Path,
    est_usd: float,
    max_concurrency: int,
    dispatch_fn: Callable[..., _router.ExecutionResult],
    oracle_fn: Callable[..., _oracle.OracleReceipt],
    on_complete: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any]:
    """Execute one isolated local attempt, seal its candidate, verify/promote via Merge Queue, and clean up."""
    aid = str(attempt["attempt_id"])
    lease = str(attempt["lease_token"])
    task_id = str(task["task_id"])
    snapshot_exposed = False
    event: dict[str, Any] = {"ok": False, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed"}

    try:
        falsified = store.list_evidence(goal_id, kind="falsified_route", limit=8)
        prior_attempts = store.list_task_attempts(task_id, limit=5)
        if goal_snapshot.get("contract"):
            _contracts.expose_snapshot(goal_snapshot["contract"], wt_path)
            snapshot_exposed = True

        prompt = _daemon._build_worker_prompt(
            goal_snapshot,
            task,
            falsified,
            prior_attempts=prior_attempts,
            adapter=gen_profile.adapter,
            scratch_dir=scratch_dir,
            constraints_tail=_daemon._load_constraints_tail(store, goal_id),
        )

        if _daemon._has_wrapped_cycle(dispatch_fn):
            store.fail_attempt(attempt_id=aid, reason="cyclic_dispatch_wrapper", actual_usd=0.0)
            event = {"ok": False, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": "cyclic_dispatch_wrapper"}
            return event

        is_observe_goal = goal_snapshot.get("budget_policy") == "observe"
        warm_strategy, warm_parent, warm_sid, wt_id = _daemon._eval_warm_retry(
            store, goal_snapshot, task, prior_attempts, gen_profile, str(base_sha), wt_path, current_attempt_id=aid
        )
        exec_strategy = "cold_control" if warm_strategy == "cold_control" else "cold_forced"
        dispatch_kwargs: dict[str, Any] = {"prompt": prompt, "cwd": wt_path}
        if _daemon._dispatch_accepts_kw(dispatch_fn, "scratch_dir"):
            dispatch_kwargs["scratch_dir"] = scratch_dir
        if warm_sid and _daemon._dispatch_accepts_kw(dispatch_fn, "resume_session_id"):
            if (gen_profile.adapter == "cli" and _router._protocol(gen_profile) in ("claude", "codex", "agy", "cursor", "t3", "mcode")) or getattr(dispatch_fn, "func", dispatch_fn) is not _router.dispatch_profile:
                dispatch_kwargs["resume_session_id"] = warm_sid
                exec_strategy = warm_strategy
        if _daemon._dispatch_accepts_kw(dispatch_fn, "retry_strategy"):
            dispatch_kwargs["retry_strategy"] = exec_strategy

        caller_cap = _daemon._extract_bound_kw(dispatch_fn, "max_budget_usd")
        eff_attempt_cap = max(0.0, min(float(caller_cap), est_usd)) if caller_cap is not None else est_usd

        if _daemon._dispatch_accepts_kw(dispatch_fn, "max_budget_usd") or _daemon._dispatch_accepts_kw(dispatch_fn, "timeout_sec"):
            remaining_lease = float(attempt["lease_expires_at"]) - time.time()
            if remaining_lease <= 2.0:
                store.fail_attempt(attempt_id=aid, reason="lease_expired_before_dispatch", actual_usd=0.0, timed_out=True)
                event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": "lease_expired_before_dispatch"}
                return event
            if _daemon._dispatch_accepts_kw(dispatch_fn, "max_budget_usd"):
                dispatch_kwargs["max_budget_usd"] = None if is_observe_goal else eff_attempt_cap
            if is_observe_goal and _daemon._dispatch_accepts_kw(dispatch_fn, "enforce_budget_cap"):
                dispatch_kwargs["enforce_budget_cap"] = False
            if _daemon._dispatch_accepts_kw(dispatch_fn, "timeout_sec"):
                lease_timeout = max(1, int(attempt["dispatch_deadline"] - time.time()) - 5)
                caller_timeout = _daemon._extract_bound_kw(dispatch_fn, "timeout_sec")
                dispatch_kwargs["timeout_sec"] = (max(1, min(int(caller_timeout), lease_timeout)) if caller_timeout is not None else lease_timeout)

        thread = _router._protocol(gen_profile) == "t3"
        if thread:
            from . import external as _external
            dispatch_kwargs.update(attempt_id=aid, session_path=_external.session_path(store, aid))

        if not thread and _daemon._dispatch_accepts_kw(dispatch_fn, "progress_callback"):
            from . import lease_policy as _lease_policy

            _eff_dl = float(attempt.get("dispatch_deadline") or 0.0)
            _eff_exp = float(attempt.get("lease_expires_at") or 0.0)
            _created = float(attempt.get("created_at") or time.time())
            _win = max(30.0, _eff_exp - _created) if (_eff_exp > _created and _eff_dl > _eff_exp) else 1200.0
            dispatch_kwargs["progress_callback"] = _lease_policy.make_local_progress_callback(
                store, attempt, wt_path, str(base_sha), _win
            )

        with store._tx() as conn:
            conn.execute(
                "UPDATE attempts SET external_kind = ?, profile_hash = ? WHERE attempt_id = ?",
                ("t3" if thread else None, _router.profile_fingerprint(gen_profile), aid),
            )

        try:
            store.mark_attempt_running(aid, lease)
        except ConflictError:
            try:
                store.fail_attempt(
                    attempt_id=aid,
                    reason="lease_expired_before_dispatch",
                    actual_usd=0.0,
                    timed_out=False,
                    consume_retry=False,
                    usage_source="",
                )
            except ConflictError:
                pass
            event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "lease_expired_before_dispatch"}
            return event

        if not store.dispatch_owned(aid, lease):
            store.fail_attempt(
                attempt_id=aid,
                reason="lease_expired_before_dispatch",
                actual_usd=0.0,
                timed_out=True,
                consume_retry=False,
                usage_source="",
            )
            event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "lease_expired_before_dispatch"}
            return event

        scratch_cleaned = True
        try:
            exec_res = dispatch_fn(gen_profile, **dispatch_kwargs)
        finally:
            # Zero-Trust invariant: ALWAYS destroy $KAPI_SCRATCH_DIR Fail-Closed BEFORE Git sealing or Oracle.
            scratch_cleaned = _daemon._destroy_scratch_dir(scratch_dir)

        err_lower = (exec_res.error or "").lower()
        is_budget_violation = False if is_observe_goal else (
            "budget cap exceeded" in err_lower
            or "budget cap reached" in err_lower
            or "exceeded max_budget_usd" in err_lower
            or (exec_res.actual_usd is not None and exec_res.actual_usd > eff_attempt_cap + 1e-9)
        )
        was_preflight_skip = not exec_res.dispatched
        settle_actual = exec_res.actual_usd
        exec_usage_src = _router.resolve_exec_usage_source_for_store(exec_res, actual_usd=0.0 if was_preflight_skip else settle_actual)

        if is_budget_violation:
            fail_reason = exec_res.error or f"budget cap exceeded ({settle_actual} > {eff_attempt_cap})"
            store.fail_attempt(
                attempt_id=aid,
                reason=fail_reason,
                actual_usd=settle_actual,
                budget_violation=True,
                input_tokens=exec_res.input_tokens if not was_preflight_skip else 0,
                output_tokens=exec_res.output_tokens if not was_preflight_skip else 0,
                usage_source=exec_usage_src,
            )
            event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": fail_reason}
            return event

        if exec_res.error == "model_identity_drift":
            store.fail_attempt(
                attempt_id=aid,
                reason=exec_res.error,
                actual_usd=settle_actual,
                input_tokens=exec_res.input_tokens,
                output_tokens=exec_res.output_tokens,
                usage_source=exec_usage_src,
            )
            event = {"ok": False, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": exec_res.error}
            return event

        if exec_res.dispatched and (getattr(exec_res, "uncertain", False) or not store.dispatch_owned(aid, lease)):
            unknown = bool(getattr(exec_res, "uncertain", False))
            # If a parallel sibling already paused the goal on an auth failure storm (bumping revision),
            # settle this sibling's proven zero-token pre-inference auth failure cleanly ($0, 0 retries)
            # instead of misclassifying it as worker_lease_lost with reserved spend.
            if (
                not unknown
                and not exec_res.ok
                and getattr(exec_res, "pre_inference_auth_failure", False)
                and wt_path is not None
                and wt_path.is_dir()
            ):
                _clean_auth_sibling = False
                with _daemon._goal_git_lock(store, goal_id):
                    _snap_ok = True
                    if snapshot_exposed and goal_snapshot.get("contract"):
                        snapshot_exposed = False
                        try:
                            _contracts.verify_and_remove_exposed_snapshot(goal_snapshot["contract"], wt_path)
                        except (_contracts.SnapshotCleanupError, ValueError, OSError):
                            _snap_ok = False
                    if _snap_ok:
                        _td = _daemon._has_real_tree_diff(wt_path, base_sha, "HEAD")
                        _st_p = _daemon._git_hermetic_worktree(["status", "--porcelain=v1", "-uall"], wt_path)
                        _clean_auth_sibling = (
                            _td is False
                            and _st_p.returncode == 0
                            and not (_st_p.stdout or "").strip()
                        )
                if _clean_auth_sibling:
                    from . import attempt_disposition as _attempt_disposition

                    event = _attempt_disposition.apply_no_diff_worker_failure(
                        store,
                        goal_id=goal_id,
                        task_id=task_id,
                        attempt_id=aid,
                        gen_profile=gen_profile,
                        exec_res=exec_res,
                        est_usd=est_usd,
                        settle_actual=settle_actual,
                        exec_usage_src=exec_usage_src,
                        include_task_id=True,
                    )
                    return event
            reason = "external_result_unknown" if unknown else "worker_lease_lost"
            store.fail_attempt(
                attempt_id=aid,
                reason=reason,
                actual_usd=settle_actual,
                outcome_unknown=unknown,
                timed_out=not unknown,
                input_tokens=exec_res.input_tokens,
                output_tokens=exec_res.output_tokens,
                usage_source=exec_usage_src,
            )
            event = {
                "ok": True,
                "goal_id": goal_id,
                "task_id": task_id,
                "attempt_id": aid,
                "action": "needs_human" if unknown else "lease_expired_deferred",
                "reason": reason,
            }
            return event

        if not scratch_cleaned:
            store.fail_attempt(
                attempt_id=aid,
                reason="scratch_cleanup_failed",
                actual_usd=settle_actual,
                input_tokens=exec_res.input_tokens if not was_preflight_skip else 0,
                output_tokens=exec_res.output_tokens if not was_preflight_skip else 0,
                usage_source=exec_usage_src,
            )
            event = {"ok": False, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": "scratch_cleanup_failed"}
            return event

        # A T3 run needs a confirmed successful reply. A commit made before failure cannot substitute for it.
        if was_preflight_skip or (thread and not exec_res.ok):
            if thread and not was_preflight_skip:
                _daemon._record_warm_session(store, goal_snapshot, task, aid, gen_profile, str(base_sha), wt_id, warm_parent, getattr(exec_res, "actual_retry_strategy", "") or exec_strategy, exec_res, "failed")
            reason_tag = "preflight_skipped" if was_preflight_skip else "thread_failed"
            fail_reason_str = (
                f"preflight_skipped:{exec_res.error}"
                if (was_preflight_skip and exec_res.error and not str(exec_res.error).startswith("preflight_skipped"))
                else (exec_res.error or f"{reason_tag}:rc={exec_res.exit_code}")
            )
            store.fail_attempt(
                attempt_id=aid,
                reason=fail_reason_str,
                actual_usd=0.0 if was_preflight_skip else settle_actual,
                budget_violation=False,
                usage_source="" if was_preflight_skip else exec_usage_src,
            )
            event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": fail_reason_str}
            return event

        store.record_attempt_usage(
            aid,
            actual_usd=settle_actual,
            usage_source=exec_usage_src,
            cached_input_tokens=getattr(exec_res, "cached_input_tokens", 0),
            input_tokens=exec_res.input_tokens,
            output_tokens=exec_res.output_tokens,
        )

        # Verify worktree integrity & seal uncommitted edits under per-goal Git lock.
        with _daemon._goal_git_lock(store, goal_id):
            wt_ok, wt_err = _daemon._verify_isolated_worktree_gitdir(repo_root, wt_path, attempt_branch)
            if not wt_ok:
                tamper_reason = f"worktree_gitdir_tampered:{wt_err}"
                store.fail_attempt(attempt_id=aid, reason=tamper_reason, actual_usd=settle_actual, usage_source=exec_usage_src)
                event = {"ok": False, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": tamper_reason}
                return event

            if snapshot_exposed and goal_snapshot.get("contract"):
                snapshot_exposed = False
                try:
                    _contracts.verify_and_remove_exposed_snapshot(goal_snapshot["contract"], wt_path)
                except (_contracts.SnapshotCleanupError, ValueError, OSError) as exc:
                    store.fail_attempt(attempt_id=aid, reason=str(exc), actual_usd=settle_actual, usage_source=exec_usage_src)
                    event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": str(exc)}
                    return event

            if goal_snapshot.get("contract") or task.get("write_scopes") or goal_snapshot.get("protected_paths"):
                try:
                    if goal_snapshot.get("contract"):
                        changed = _daemon._git(["diff", "--no-renames", "--name-only", "-z", base_sha, "--"], wt_path)
                        new = _daemon._git(["ls-files", "--others", "--exclude-standard", "-z"], wt_path)
                        if changed.returncode or new.returncode:
                            raise ValueError("scope_check_failed")
                        paths = [p for p in (changed.stdout + new.stdout).split("\0") if p]
                        _contracts.check_paths(goal_snapshot["contract"], paths, task["write_scopes"])
                    else:
                        _mq.check_worktree_write_scopes(
                            wt_path,
                            base_commit=base_sha,
                            write_scopes=task.get("write_scopes"),
                            protected_paths=goal_snapshot.get("protected_paths"),
                        )
                except (ValueError, RuntimeError, OSError) as exc:
                    store.fail_attempt(attempt_id=aid, reason=str(exc), actual_usd=settle_actual, usage_source=exec_usage_src)
                    event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": str(exc)}
                    return event

            head_proc = _daemon._git_hermetic_worktree(["rev-parse", "HEAD"], wt_path)
            raw_head = head_proc.stdout.strip() if (head_proc.returncode == 0 and head_proc.stdout.strip()) else None

            if exec_res.ok and base_sha:
                sealed_sha, seal_err, seal_git_err = _daemon._seal_uncommitted_worktree_candidate(
                    repo_root,
                    wt_path,
                    attempt_branch,
                    aid,
                    protected_paths=goal_snapshot["protected_paths"],
                    protected_hashes=goal_snapshot["protected_hashes"],
                    allow_kapi_source_edits=bool((goal_snapshot.get("contract") or {}).get("allow_kapi_source_edits")),
                )
                if seal_err:
                    store.fail_attempt(attempt_id=aid, reason=seal_err, actual_usd=settle_actual, usage_source=exec_usage_src)
                    event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": seal_err}
                    return event
                if seal_git_err:
                    event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "git_lookup_retry", "error": seal_git_err}
                    return event
                if sealed_sha:
                    raw_head = sealed_sha

            cand_commit = raw_head or (base_sha or "no-git-commit")
            has_new_commit = bool(base_sha and raw_head and raw_head != base_sha and raw_head != "no-git-commit")
            tree_diff: bool | None = (_daemon._has_real_tree_diff(wt_path, base_sha, raw_head) if (has_new_commit and base_sha and raw_head) else has_new_commit)
            has_tree_change = tree_diff is True
            if base_sha and (raw_head is None or tree_diff is None):
                event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "git_lookup_retry"}
                return event

            _daemon._record_warm_session(
                store, goal_snapshot, task, aid, gen_profile, str(base_sha), wt_id,
                warm_parent, getattr(exec_res, "actual_retry_strategy", "") or exec_strategy, exec_res, "completed" if exec_res.ok else "failed",
            )
            if wt_path is not None and wt_path.exists() and (has_tree_change or not exec_res.ok):
                try:
                    from . import providers as _providers
                    _providers.create_attempt_checkpoint(
                        wt_path, goal_id=goal_id, attempt_id=aid, message=f"kapi attempt checkpoint {aid}",
                        commit_sha=cand_commit if (exec_res.ok and has_tree_change and cand_commit != "no-git-commit") else None,
                    )
                except Exception:
                    pass

            if not exec_res.ok and not has_tree_change:
                from . import attempt_disposition as _attempt_disposition

                event = _attempt_disposition.apply_no_diff_worker_failure(
                    store,
                    goal_id=goal_id,
                    task_id=task_id,
                    attempt_id=aid,
                    gen_profile=gen_profile,
                    exec_res=exec_res,
                    est_usd=est_usd,
                    settle_actual=settle_actual,
                    exec_usage_src=exec_usage_src,
                    include_task_id=True,
                )
                return event

            no_change = bool(goal_snapshot.get("contract") and task.get("scenario_ids") and exec_res.ok and raw_head == base_sha)
            if no_change:
                with store._tx() as conn:
                    conn.execute("UPDATE attempts SET no_change = 1 WHERE attempt_id = ?", (aid,))
            if base_sha and not has_tree_change and not no_change:
                fail_reason = "no_code_commit_produced" if cand_commit == base_sha else "no_code_diff_produced"
                store.fail_attempt(attempt_id=aid, reason=fail_reason, actual_usd=settle_actual, usage_source=exec_usage_src)
                event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_failed", "error": fail_reason}
                return event

            art_hash = hashlib.sha256(f"{cand_commit}:{exec_res.output}".encode("utf-8", errors="replace")).hexdigest()[:16]

            try:
                store.record_attempt_committed(
                    attempt_id=aid,
                    lease_token=lease,
                    candidate_commit=cand_commit,
                    artifact_hash=art_hash,
                    actual_usd=settle_actual if settle_actual is not None else est_usd,
                    usage_source="reserved" if settle_actual is None else exec_usage_src,
                    input_tokens=exec_res.input_tokens,
                    output_tokens=exec_res.output_tokens,
                )
            except ConflictError:
                event = {"ok": True, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "lease_expired_deferred"}
                return event

        # Serial Merge Queue: rebase onto current goal_branch, run independent detached Oracle,
        # and promote via ff-only CAS (retries cleanly if a sibling advances goal_branch mid-Oracle).
        committed_att = store.get_attempt(aid)
        fresh_goal = store.get_goal(goal_id)
        final_att, synced = _mq.verify_and_promote_rebased_candidate(
            store=store,
            goal=fresh_goal,
            attempt=committed_att,
            task=task,
            oracle_fn=oracle_fn,
            promote_fn=_daemon._promote_and_finalize,
            profiles=profiles,
            dispatch_fn=dispatch_fn,
            max_rebase_retries=max(4, int(max_concurrency) + 2),
        )

        updated_goal = store.get_goal(goal_id)
        if updated_goal["phase"] == "verified":
            action = "goal_verified"
        elif final_att.get("promoted"):
            action = "promoted"
        elif final_att.get("status") == "verified":
            action = "verified"
        elif final_att.get("status") == "verifying" and not synced:
            action = "branch_reconcile_retry"
        else:
            action = "rejected"

        event = {
            "ok": True,
            "goal_id": goal_id,
            "task_id": task_id,
            "attempt_id": aid,
            "action": action,
            "goal_phase": updated_goal["phase"],
            "goal_branch_synced": synced,
            "rejection_reason": final_att.get("rejection_reason"),
        }
        return event

    except Exception as exc:
        err_msg = f"worker_exception:{type(exc).__name__}:{exc}"
        try:
            att_cur = store.get_attempt(aid)
            if att_cur.get("status") in ("reserved", "running"):
                store.fail_attempt(attempt_id=aid, reason=err_msg, actual_usd=None)
        except Exception:
            pass
        event = {"ok": False, "goal_id": goal_id, "task_id": task_id, "attempt_id": aid, "action": "worker_exception", "error": err_msg}
        return event
    finally:
        # Always clean scratch dir & worktree (zero leaked directories!).
        _daemon._destroy_scratch_dir(scratch_dir)
        should_cleanup_wt = False
        try:
            att_now = store.get_attempt(aid)
            if att_now.get("status") in ("verified", "rejected", "failed", "timed_out"):
                should_cleanup_wt = True
        except Exception:
            should_cleanup_wt = True
        if should_cleanup_wt:
            try:
                with _daemon._goal_git_lock(store, goal_id):
                    _daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)
            except Exception:
                pass
        _safe_invoke(on_complete, event)


def dispatch_local_parallel_batch(
    store: KapiStore,
    goal_id: str,
    *,
    executor: ThreadPoolExecutor,
    inflight_futures: dict[str, Future],
    dispatch_fn: Callable | None = None,
    oracle_fn: Callable | None = None,
    profiles: dict | None = None,
    worktree_base: Path | None = None,
    on_complete: Callable[[dict[str, Any]], None] | None = None,
    lease_ttl_sec: float = 1800.0,
    max_dispatch: int | None = None,
    allow_inline_baseline: bool = True,
) -> list[dict[str, Any]]:
    """Select and concurrently dispatch eligible local code tasks up to `goal.max_concurrency`.

    Prepares isolated worktrees + ephemeral scratch directories and submits each worker onto
    ``executor``, recording active futures in ``inflight_futures``. Returns dispatch descriptors.
    """
    try:
        goal = store.get_goal(goal_id)
    except NotFoundError:
        return []

    if goal["phase"] != "active":
        return []
    if goal.get("wait_kind"):
        return []
    if (goal.get("execution_runtime") or "local") != "local":
        return []
    if store.has_blocking_approval(goal_id):
        # Goal-wide approval blocks all; task-local approvals only block their own task (already filtered by list_ready_tasks)
        ready_check = store.list_ready_tasks(goal_id)
        if not ready_check or all(store.has_blocking_approval(goal_id, task_id=t["task_id"]) for t in ready_check):
            return []
    if goal.get("contract") and not goal.get("start_key"):
        return []
    if (goal.get("contract") or {}).get("allow_kapi_source_edits"):
        _contracts.assert_external_kapi_install(goal["repo_root"])

    eff_dispatch_fn = dispatch_fn if dispatch_fn is not None else _router.dispatch_profile
    eff_oracle_fn = oracle_fn if oracle_fn is not None else _oracle.run_oracle

    if _daemon._has_wrapped_cycle(eff_dispatch_fn):
        return []

    repo_root = Path(goal["repo_root"])
    eff_profiles = profiles if profiles is not None else _router.load_goal_profiles(repo_root)
    try:
        gen_profile, ver_profile = _router.assert_cross_vendor(goal["generator_profile"], goal["verifier_profile"], profiles=eff_profiles)
    except _router.RouterError:
        return []

    if gen_profile.adapter == "handoff":
        return []
    if _daemon._role_changed(goal, "reviewer", ver_profile):
        return []
    if goal.get("profile_hash") and not _router.profile_matches_fingerprint(gen_profile, goal["profile_hash"]):
        return []
    if not _router.profile_allowed_for_budget_policy(gen_profile, goal.get("budget_policy", "hard")):
        return []
    if _router.profile_is_paid(gen_profile) and not _daemon._dispatch_accepts_kw(eff_dispatch_fn, "max_budget_usd"):
        return []

    ready = store.list_ready_tasks(goal_id)
    if not ready:
        return []
    # Exclusive verification/final tasks are handled by daemon.run_tick once inflight code completes.
    if ready[0].get("kind", "code") != "code":
        return []

    all_tasks = store.list_tasks(goal_id)
    inflight_code = [t for t in all_tasks if t["status"] == "in_progress" and t.get("kind", "code") == "code"]
    max_conc = max(1, int(goal.get("max_concurrency") or 1))
    selected = _mq.select_parallel_ready_tasks(ready, inflight_code, max_concurrency=max_conc)
    code_selected = [t for t in selected if t.get("kind", "code") == "code"]
    if max_dispatch is not None:
        slot_cap = int(max_dispatch)
        if slot_cap <= 0:
            return []
        code_selected = code_selected[:slot_cap]
    if not code_selected:
        try:
            store.record_event(
                goal_id,
                "scheduler.funnel",
                {
                    "ready_count": len(ready),
                    "inflight_count": len(inflight_code),
                    "selected_count": 0,
                    "max_concurrency": max_conc,
                    "blocked_reason": "capacity_or_scope_conflict",
                },
            )
        except Exception:
            pass
        return []
    try:
        store.record_event(
            goal_id,
            "scheduler.funnel",
            {
                "ready_count": len(ready),
                "inflight_count": len(inflight_code),
                "selected_count": len(code_selected),
                "max_concurrency": max_conc,
                "blocked_reason": "",
            },
        )
    except Exception:
        pass

    # Measure baseline once (if configured) before fanning out workers.
    if not goal.get("baseline") and goal.get("target_metric") is not None and goal.get("base_sha"):
        if not allow_inline_baseline:
            return []
        bl = _daemon._measure_baseline(store, goal, eff_oracle_fn)
        if bl is not None:
            return []
        goal = store.get_goal(goal_id)
        if goal["phase"] != "active":
            return []

    with _daemon._goal_git_lock(store, goal_id):
        _daemon._ensure_goal_branch(repo_root, goal.get("base_sha") or goal["base_branch"], goal["goal_branch"])

    dispatched: list[dict[str, Any]] = []
    for task in code_selected:
        task_gen = _resolve_task_generator_profile(goal, task, gen_profile, eff_profiles)
        if task_gen.adapter == "handoff":
            continue
        if eff_dispatch_fn is _router.dispatch_profile and task_gen.adapter == "openai_compat":
            continue
        if task_gen.name != gen_profile.name:
            try:
                _router.assert_cross_vendor(task_gen.name, goal["verifier_profile"], profiles=eff_profiles)
            except _router.RouterError:
                continue
            if not _router.profile_allowed_for_budget_policy(task_gen, goal.get("budget_policy", "hard")):
                continue
            if _router.profile_is_paid(task_gen) and not _daemon._dispatch_accepts_kw(eff_dispatch_fn, "max_budget_usd"):
                continue
        est_usd = _router.estimate_max_reservation_usd(task_gen)
        exp_hash = (
            _router.effective_sealed_profile_hash(
                task_gen, task.get("generator_profile_hash"), goal.get("profile_hash")
            )
            if (goal.get("profile_hash") or task.get("generator_profile_hash"))
            else None
        )
        from . import lease_policy as _lease_policy

        _can_obs = (
            task_gen.adapter in ("cli", "openai_compat")
            and _router._protocol(task_gen) != "t3"
            and _daemon._dispatch_accepts_kw(eff_dispatch_fn, "progress_callback")
            and lease_ttl_sec >= 30
        )
        _init_win = _lease_policy.compute_local_initial_window(lease_ttl_sec, can_observe=_can_obs)
        try:
            attempt = store.reserve_attempt(
                goal_id=goal_id,
                task_id=task["task_id"],
                provider=task_gen.name,
                model=task_gen.model,
                estimated_max_usd=est_usd,
                lease_ttl_sec=lease_ttl_sec,
                initial_lease_sec=_init_win,
                generator_vendor=_router.canonical_profile_identity(task_gen),
                expected_revision=goal["revision"],
                expected_profile_hash=exp_hash,
            )
        except BudgetExceededError:
            store.handle_budget_block(goal_id=goal_id, expected_revision=goal["revision"], estimated_needed_usd=est_usd, action_key=f"worker:{task['task_id']}")
            break
        except ConflictError:
            continue

        aid = str(attempt["attempt_id"])
        wt_path: Path | None = None
        attempt_branch: str | None = None
        scratch_dir: Path | None = None
        try:
            base_dir = worktree_base or (_legacy.home_dir() / "v3-worktrees")
            planned_branch = f"kapi-v3-att/{goal_id}/{aid}"
            with _daemon._goal_git_lock(store, goal_id):
                planned_wt = _daemon._plan_attempt_worktree(base_dir, goal_id, aid, task_id=task["task_id"])
                base_sha = _daemon._git(["rev-parse", goal["goal_branch"]], repo_root).stdout.strip()
                with store._tx() as conn:
                    conn.execute(
                        "UPDATE attempts SET worktree_path = ?, attempt_branch = ?, base_commit = ? WHERE attempt_id = ?",
                        (str(planned_wt), planned_branch, base_sha, aid),
                    )
                wt_path, attempt_branch, actual_base_sha = _daemon._create_attempt_worktree(
                    repo_root, goal_id, aid, goal["goal_branch"], worktree_base=worktree_base,
                    task_id=task["task_id"], planned_wt=planned_wt,
                )
                if actual_base_sha and actual_base_sha != base_sha:
                    base_sha = actual_base_sha
                    with store._tx() as conn:
                        conn.execute("UPDATE attempts SET base_commit = ? WHERE attempt_id = ?", (base_sha, aid))
            scratch_dir = _create_scratch_dir(aid)
        except Exception as setup_exc:
            if scratch_dir is not None:
                _daemon._destroy_scratch_dir(scratch_dir)
            if wt_path is not None:
                try:
                    with _daemon._goal_git_lock(store, goal_id):
                        _daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)
                except Exception:
                    pass
            try:
                store.fail_attempt(attempt_id=aid, reason=f"worktree_setup_failed:{type(setup_exc).__name__}:{setup_exc}", actual_usd=0.0)
            except Exception:
                pass
            continue

        future_key = f"task:{goal_id}:{aid}"
        fut = executor.submit(
            _run_local_attempt_worker,
            store=store,
            goal_id=goal_id,
            goal_snapshot=dict(goal),
            task=dict(task),
            attempt=dict(attempt),
            gen_profile=task_gen,
            profiles=eff_profiles,
            repo_root=repo_root,
            wt_path=wt_path,
            attempt_branch=attempt_branch,
            base_sha=base_sha,
            scratch_dir=scratch_dir,
            est_usd=est_usd,
            max_concurrency=max_conc,
            dispatch_fn=eff_dispatch_fn,
            oracle_fn=eff_oracle_fn,
            on_complete=on_complete,
        )
        inflight_futures[future_key] = fut
        dispatched.append({"ok": True, "goal_id": goal_id, "task_id": task["task_id"], "attempt_id": aid, "action": "dispatched", "future_key": future_key})

    return dispatched


def _goal_eligible_for_local_parallel(store: KapiStore, goal: dict[str, Any]) -> bool:
    if goal["phase"] != "active":
        return False
    if goal.get("wait_kind"):
        return False
    if (goal.get("execution_runtime") or "local") != "local":
        return False
    if int(goal.get("max_concurrency") or 1) <= 1:
        return False
    if goal.get("contract") and not goal.get("start_key"):
        return False
    if not goal.get("baseline") and goal.get("target_metric") is not None and goal.get("base_sha"):
        return False
    ready = store.list_ready_tasks(goal["goal_id"])
    if not ready:
        return False
    if all(store.has_blocking_approval(goal["goal_id"], task_id=t["task_id"]) for t in ready):
        return False
    if ready[0].get("kind", "code") != "code":
        return False
    return True


def run_async_scheduler_loop(
    store: KapiStore,
    *,
    goal_id: str | None = None,
    max_goal_workers: int = 4,
    poll_sec: float = 5.0,
    max_ticks: int | None = None,
    exit_on_block: bool = False,
    notify_config: Any | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    on_failure: Callable[[dict[str, Any]], None] | None = None,
    tick_fn: Callable | None = None,
    dispatch_fn: Callable | None = None,
    oracle_fn: Callable | None = None,
    profiles: dict | None = None,
    worktree_base: Path | None = None,
    stop_event: threading.Event | None = None,
    notify_opener: Callable | None = None,
    outbox_poll_sec: float = 0.25,
) -> dict[str, Any]:
    """Run bounded async scheduler across local parallel tasks and independent Goals.

    - Eliminates intra-goal ``ready[0]`` serialization via ``dispatch_local_parallel_batch``.
    - Eliminates cross-goal head-of-line blocking by running distinct Goals concurrently on a
      bounded ``ThreadPoolExecutor(max_workers=max(1, int(max_goal_workers)))``.
    - Wakes immediately via ``threading.Condition`` whenever ANY worker future finishes (zero
      ``poll_sec`` idle lag between waves).
    - Runs an independent Outbox notification pump thread when ``notify_config`` has channels
      (or heartbeat URL), guaranteeing timely alert delivery even while workers run long tasks.
    """
    pool_size = max(1, int(max_goal_workers))
    eff_poll_sec = max(0.05, float(poll_sec))
    eff_dispatch_fn = dispatch_fn if dispatch_fn is not None else _router.dispatch_profile
    eff_oracle_fn = oracle_fn if oracle_fn is not None else _oracle.run_oracle

    results: list[dict[str, Any]] = []
    max_results_buffer = 200
    results_lock = threading.Lock()

    wake_cond = threading.Condition()
    wake_seq = 0

    outbox_cond = threading.Condition()
    outbox_stop = threading.Event()
    outbox_thread: threading.Thread | None = None

    def _signal_wake() -> None:
        nonlocal wake_seq
        with wake_cond:
            wake_seq += 1
            wake_cond.notify_all()

    def _signal_outbox() -> None:
        with outbox_cond:
            outbox_cond.notify_all()

    def _record_result(res: dict[str, Any]) -> None:
        normalized = {**res, "ok": False} if res.get("action") == "config_error" else dict(res)
        with results_lock:
            results.append(normalized)
            if len(results) > max_results_buffer:
                del results[:-max_results_buffer]
        _safe_invoke(on_progress, normalized)
        if normalized.get("ok") is False:
            _safe_invoke(on_failure, normalized)

    def _drain_outbox_once(hb_mon: _notifications.HeartbeatMonitor | None) -> None:
        if notify_config is None:
            return
        try:
            if notify_config.has_channels():
                kwargs: dict[str, Any] = {"limit": 100, "selective": bool(getattr(notify_config, "selective_interruption", True))}
                if notify_opener is not None:
                    kwargs["opener"] = notify_opener
                _notifications.drain_outbox(store, notify_config, **kwargs)
            if hb_mon is not None:
                hb_mon.maybe_ping()
        except Exception:
            pass

    hb_monitor: _notifications.HeartbeatMonitor | None = None
    if notify_config is not None and (notify_config.has_channels() or bool(getattr(notify_config, "heartbeat_url", ""))):
        if notify_opener is not None:
            hb_monitor = _notifications.HeartbeatMonitor(notify_config, opener=notify_opener)
        else:
            hb_monitor = _notifications.HeartbeatMonitor(notify_config)

        def _outbox_pump_loop() -> None:
            interval = max(0.05, float(outbox_poll_sec))
            while not outbox_stop.is_set():
                _drain_outbox_once(hb_monitor)
                with outbox_cond:
                    if outbox_stop.is_set():
                        break
                    outbox_cond.wait(timeout=interval)
            _drain_outbox_once(hb_monitor)

        outbox_thread = threading.Thread(target=_outbox_pump_loop, name="kapi-outbox-pump", daemon=True)
        outbox_thread.start()

    # Schedule crash-state reconciliation per-goal asynchronously on worker threads
    # (never block the orchestration thread or sibling goals with slow reconciliation/baseline).
    pending_reconcile: set[str] = set()
    if tick_fn is None:
        if goal_id is not None:
            pending_reconcile.add(goal_id)
        else:
            for g in store.list_goals():
                if g.get("phase") not in ("verified", "aborted"):
                    pending_reconcile.add(str(g["goal_id"]))

    inflight_futures: dict[str, Future] = {}
    future_meta: dict[str, dict[str, Any]] = {}
    goal_cooldown_until: dict[str, float] = {}
    terminal_goal_block: dict[str, Any] | None = None
    ticks = 0
    rr_cursor = 0

    def _attach_wake(fut: Future) -> None:
        def _on_done(_f: Future) -> None:
            _signal_wake()
            _signal_outbox()

        fut.add_done_callback(_on_done)

    def _inflight_goals_by_kind() -> tuple[set[str], set[str], dict[str, int]]:
        prep_goals: set[str] = set()
        tick_goals: set[str] = set()
        task_counts: dict[str, int] = {}
        for fkey in list(inflight_futures.keys()):
            meta = future_meta.get(fkey)
            if not meta:
                continue
            gid_m = str(meta["goal_id"])
            mkind = meta["kind"]
            if mkind == "prep":
                prep_goals.add(gid_m)
            elif mkind == "tick":
                tick_goals.add(gid_m)
            else:
                task_counts[gid_m] = task_counts.get(gid_m, 0) + 1
        return prep_goals, tick_goals, task_counts

    def _run_goal_prep(gid: str) -> dict[str, Any]:
        try:
            rec = _daemon.reconcile_goal(store, gid, oracle_runner=eff_oracle_fn, profiles=profiles, dispatch_fn=eff_dispatch_fn)
            return {"ok": True, "goal_id": gid, "action": "reconciled", "reconciled": rec.get("actions", []), "branch_clean": rec.get("branch_clean", True)}
        except Exception as exc:
            return {"ok": False, "goal_id": gid, "action": "reconcile_exception", "error": type(exc).__name__}

    def _reap_completed() -> tuple[int, bool, bool]:
        """Collect all finished futures. Returns (reaped_count, made_progress, has_retry)."""
        nonlocal terminal_goal_block
        reaped = 0
        made_progress = False
        has_retry = False
        for fkey in list(inflight_futures.keys()):
            fut = inflight_futures.get(fkey)
            if fut is None or not fut.done():
                continue
            inflight_futures.pop(fkey, None)
            meta = future_meta.pop(fkey, {"kind": "task", "goal_id": ""})
            gid_m = str(meta.get("goal_id") or "")
            mkind = str(meta.get("kind") or "task")
            reaped += 1
            try:
                res = fut.result()
                if not isinstance(res, dict):
                    res = {"ok": True, "goal_id": gid_m, "action": "completed"}
            except Exception as exc:
                res = {
                    "ok": False,
                    "goal_id": gid_m,
                    "action": ("reconcile_exception" if mkind == "prep" else ("tick_exception" if mkind == "tick" else "worker_exception")),
                    "error": type(exc).__name__,
                }
            if mkind == "prep":
                if not res.get("ok", True):
                    _record_result(res)
                    if gid_m:
                        goal_cooldown_until[gid_m] = time.monotonic() + eff_poll_sec
                else:
                    pending_reconcile.discard(gid_m)
                    goal_cooldown_until.pop(gid_m, None)
                    made_progress = True
                continue
            _record_result(res)
            act = str(res.get("action") or "")
            if act in _PROGRESS_ACTIONS:
                made_progress = True
                goal_cooldown_until.pop(gid_m, None)
                if goal_id is not None and gid_m == goal_id:
                    terminal_goal_block = None
            elif act in _RETRY_ACTIONS:
                has_retry = True
                goal_cooldown_until.pop(gid_m, None)
                if goal_id is not None and gid_m == goal_id:
                    terminal_goal_block = None
            else:
                if goal_id is not None and gid_m == goal_id and act in _daemon._TERMINAL_TICK_BLOCK_ACTIONS:
                    terminal_goal_block = res
                # Idle / blocked / non-progress tick -> back off this goal for poll_sec without blocking siblings.
                if gid_m:
                    goal_cooldown_until[gid_m] = time.monotonic() + eff_poll_sec
        return reaped, made_progress, has_retry

    def _run_goal_tick(gid: str) -> dict[str, Any]:
        if tick_fn is not None:
            return tick_fn(store, gid)
        return _daemon.run_tick(store, gid, profiles=profiles, worktree_base=worktree_base, dispatch_fn=eff_dispatch_fn, oracle_fn=eff_oracle_fn, use_worktree=True)

    def _wait_for_wake(timeout_sec: float, prev_seq: int) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return
            slice_sec = min(remaining, 0.05) if stop_event is not None else remaining
            with wake_cond:
                if wake_seq != prev_seq:
                    return
                wake_cond.wait(timeout=slice_sec)
                if wake_seq != prev_seq:
                    return

    blocked_result: dict[str, Any] | None = None

    try:
        with ThreadPoolExecutor(max_workers=pool_size, thread_name_prefix="kapi-sched") as executor:
            while True:
                reaped, made_progress, has_retry = _reap_completed()
                stopping = stop_event is not None and stop_event.is_set()

                # Check single-goal terminal / exit_on_block conditions once inflight futures & prep drain.
                if goal_id is not None and not inflight_futures and goal_id not in pending_reconcile:
                    try:
                        cur_goal = store.get_goal(goal_id)
                    except NotFoundError:
                        blocked_result = {
                            "ok": False,
                            "goal_id": goal_id,
                            "phase": "missing",
                            "blocked": False,
                            "exit_code": 1,
                            "ticks": ticks,
                            "results": list(results),
                        }
                        break
                    if cur_goal["phase"] == "verified":
                        blocked_result = {
                            "ok": True,
                            "goal_id": goal_id,
                            "phase": "verified",
                            "blocked": False,
                            "exit_code": 0,
                            "ticks": ticks,
                            "results": list(results),
                        }
                        break
                    if cur_goal["phase"] == "aborted":
                        blocked_result = {
                            "ok": False,
                            "goal_id": goal_id,
                            "phase": "aborted",
                            "blocked": False,
                            "exit_code": 1,
                            "ticks": ticks,
                            "results": list(results),
                        }
                        break
                    if (exit_on_block and cur_goal["phase"] in _BLOCKED_PHASES and not cur_goal.get("wake_at")):
                        blocked_result = {
                            "ok": False,
                            "goal_id": goal_id,
                            "phase": cur_goal["phase"],
                            "blocked": True,
                            "blocked_code": cur_goal.get("blocked_code"),
                            "exit_code": 3,
                            "ticks": ticks,
                            "results": list(results),
                        }
                        break
                    if exit_on_block and terminal_goal_block is not None:
                        blocked_code = str(
                            terminal_goal_block.get("error")
                            or terminal_goal_block.get("reason")
                            or terminal_goal_block.get("action")
                            or "config_error"
                        )
                        blocked_result = {
                            "ok": False,
                            "goal_id": goal_id,
                            "phase": cur_goal["phase"],
                            "blocked": True,
                            "blocked_code": blocked_code,
                            "exit_code": 3,
                            "ticks": ticks,
                            "results": list(results),
                        }
                        break

                if stopping:
                    if not inflight_futures:
                        break
                    wait(list(inflight_futures.values()), timeout=0.25, return_when=FIRST_COMPLETED)
                    continue

                if max_ticks is not None and ticks >= max_ticks:
                    if not inflight_futures:
                        break
                    wait(list(inflight_futures.values()), timeout=eff_poll_sec, return_when=FIRST_COMPLETED)
                    continue

                # Determine candidate active goals.
                now_wall = time.time()
                if goal_id is not None:
                    target_ids = [goal_id]
                else:
                    target_ids = [
                        g["goal_id"]
                        for g in store.list_goals(phase="active")
                        if g.get("wait_kind") not in ("daily", "quota") or float(g.get("wake_at") or 0.0) <= now_wall
                    ]

                if not target_ids and not inflight_futures and not pending_reconcile:
                    if max_ticks is not None:
                        break
                    with wake_cond:
                        snap_seq = wake_seq
                    _wait_for_wake(eff_poll_sec, snap_seq)
                    continue

                prep_goals, tick_goals, task_counts = _inflight_goals_by_kind()
                free_slots = max(0, pool_size - len(inflight_futures))
                now_mono = time.monotonic()
                admitted_any = False
                admitted_prep = False

                # 1. Submit per-goal async startup reconciliation futures bounded by free_slots.
                if pending_reconcile and free_slots > 0:
                    prep_order = [g for g in target_ids if g in pending_reconcile] + [g for g in sorted(pending_reconcile) if g not in target_ids]
                    for gid in prep_order:
                        if free_slots <= 0:
                            break
                        if gid in prep_goals or gid in tick_goals or task_counts.get(gid, 0) > 0:
                            continue
                        fkey = f"prep:{gid}"
                        fut = executor.submit(_run_goal_prep, gid)
                        inflight_futures[fkey] = fut
                        future_meta[fkey] = {"kind": "prep", "goal_id": gid}
                        prep_goals.add(gid)
                        _attach_wake(fut)
                        free_slots -= 1
                        admitted_prep = True

                # 2. Fair least-loaded + round-robin admission bounded strictly by remaining executor capacity (`free_slots`).
                if target_ids and free_slots > 0:
                    rot = rr_cursor % len(target_ids)
                    rotated_targets = target_ids[rot:] + target_ids[:rot]
                    rr_cursor = (rot + 1) % len(target_ids)
                    # Least-loaded goals (0 inflight tasks) always admit before busier siblings.
                    ordered_targets = sorted(rotated_targets, key=lambda g: task_counts.get(g, 0))
                    parallel_candidates: list[str] = []

                    # Pass 1: grant at most 1 slot per eligible goal so no sibling goal starves.
                    for gid in ordered_targets:
                        if free_slots <= 0:
                            break
                        if gid in pending_reconcile or gid in prep_goals or gid in tick_goals:
                            continue
                        cd_until = goal_cooldown_until.get(gid, 0.0)
                        if cd_until > now_mono and task_counts.get(gid, 0) == 0:
                            continue

                        if tick_fn is not None:
                            fkey = f"tick:{gid}"
                            fut = executor.submit(_run_goal_tick, gid)
                            inflight_futures[fkey] = fut
                            future_meta[fkey] = {"kind": "tick", "goal_id": gid}
                            tick_goals.add(gid)
                            _attach_wake(fut)
                            free_slots -= 1
                            admitted_any = True
                            continue

                        try:
                            g_obj = store.get_goal(gid)
                        except NotFoundError:
                            continue

                        if _goal_eligible_for_local_parallel(store, g_obj):
                            before_keys = set(inflight_futures.keys())
                            dispatched = dispatch_local_parallel_batch(
                                store,
                                gid,
                                executor=executor,
                                inflight_futures=inflight_futures,
                                dispatch_fn=eff_dispatch_fn,
                                oracle_fn=eff_oracle_fn,
                                profiles=profiles,
                                worktree_base=worktree_base,
                                max_dispatch=1,
                                allow_inline_baseline=False,
                            )
                            if dispatched:
                                for d_item in dispatched:
                                    fkey = str(d_item["future_key"])
                                    if fkey not in before_keys and fkey in inflight_futures:
                                        future_meta[fkey] = {"kind": "task", "goal_id": gid}
                                        _attach_wake(inflight_futures[fkey])
                                task_counts[gid] = task_counts.get(gid, 0) + len(dispatched)
                                free_slots -= len(dispatched)
                                goal_cooldown_until.pop(gid, None)
                                parallel_candidates.append(gid)
                                admitted_any = True
                                continue
                            if task_counts.get(gid, 0) > 0:
                                continue

                        # Non-parallel / baseline / final / verify / orca / escalation path:
                        # at most 1 tick per goal, only when no parallel code tasks are inflight.
                        if task_counts.get(gid, 0) > 0:
                            continue
                        fkey = f"tick:{gid}"
                        fut = executor.submit(_run_goal_tick, gid)
                        inflight_futures[fkey] = fut
                        future_meta[fkey] = {"kind": "tick", "goal_id": gid}
                        tick_goals.add(gid)
                        _attach_wake(fut)
                        free_slots -= 1
                        admitted_any = True

                    # Pass 2: fill any remaining executor capacity with intra-goal parallel code tasks.
                    if free_slots > 0 and tick_fn is None:
                        fill_order = parallel_candidates + [gid for gid in ordered_targets if gid not in parallel_candidates]
                        for gid in fill_order:
                            if free_slots <= 0:
                                break
                            if gid in pending_reconcile or gid in prep_goals or gid in tick_goals:
                                continue
                            cd_until = goal_cooldown_until.get(gid, 0.0)
                            if cd_until > now_mono and task_counts.get(gid, 0) == 0:
                                continue
                            try:
                                g_obj = store.get_goal(gid)
                            except NotFoundError:
                                continue
                            if not _goal_eligible_for_local_parallel(store, g_obj):
                                continue
                            before_keys = set(inflight_futures.keys())
                            dispatched = dispatch_local_parallel_batch(
                                store,
                                gid,
                                executor=executor,
                                inflight_futures=inflight_futures,
                                dispatch_fn=eff_dispatch_fn,
                                oracle_fn=eff_oracle_fn,
                                profiles=profiles,
                                worktree_base=worktree_base,
                                max_dispatch=free_slots,
                                allow_inline_baseline=False,
                            )
                            if dispatched:
                                for d_item in dispatched:
                                    fkey = str(d_item["future_key"])
                                    if fkey not in before_keys and fkey in inflight_futures:
                                        future_meta[fkey] = {"kind": "task", "goal_id": gid}
                                        _attach_wake(inflight_futures[fkey])
                                task_counts[gid] = task_counts.get(gid, 0) + len(dispatched)
                                free_slots -= len(dispatched)
                                goal_cooldown_until.pop(gid, None)
                                admitted_any = True

                if admitted_any:
                    ticks += 1
                    _signal_outbox()
                elif admitted_prep:
                    _signal_outbox()

                # If nothing was admitted and nothing is inflight:
                if not admitted_any and not inflight_futures:
                    if max_ticks is not None:
                        if not has_retry and not made_progress:
                            break
                        ticks += 1
                    # Compute shortest cooldown remaining before polling again.
                    active_cds = [t - time.monotonic() for t in goal_cooldown_until.values() if t > time.monotonic()]
                    wait_for = min(eff_poll_sec, min(active_cds)) if active_cds else eff_poll_sec
                    with wake_cond:
                        snap_seq = wake_seq
                    _wait_for_wake(wait_for, snap_seq)
                    continue

                # If any future already completed while we were admitting, loop immediately!
                if any(f.done() for f in inflight_futures.values()):
                    continue

                with wake_cond:
                    snap_seq = wake_seq
                # Re-check immediately after snapshotting wake_seq so no completion wakeup is missed.
                if any(f.done() for f in inflight_futures.values()):
                    continue

                # Sleep until ANY worker completes (immediate wake!) or earliest cooldown / poll_sec.
                active_cds = [t - time.monotonic() for t in goal_cooldown_until.values() if t > time.monotonic()]
                wait_for = min(eff_poll_sec, min(active_cds)) if active_cds else eff_poll_sec
                _wait_for_wake(wait_for, snap_seq)
    finally:
        outbox_stop.set()
        _signal_outbox()
        if outbox_thread is not None and outbox_thread.is_alive():
            outbox_thread.join(timeout=5.0)
        outbox_stopped = outbox_thread is None or not outbox_thread.is_alive()

    if blocked_result is not None:
        blocked_result["outbox_stopped"] = outbox_stopped
        return blocked_result

    final_phase = None
    if goal_id is not None:
        try:
            final_phase = store.get_goal(goal_id).get("phase")
        except NotFoundError:
            final_phase = "missing"
    return {
        "ok": True,
        "goal_id": goal_id,
        "phase": final_phase,
        "stopped": bool(stop_event is not None and stop_event.is_set()),
        "blocked": False,
        "exit_code": 0,
        "ticks": ticks,
        "results": list(results),
        "outbox_stopped": outbox_stopped,
    }
