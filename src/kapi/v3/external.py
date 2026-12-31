"""Bound desktop handoffs and recovery of existing T3 threads.

The worktree and the external service can only supply candidates. SQLite owns
the deadline and the reservation. Promotion always runs through reconcile_goal.
"""

from __future__ import annotations

import argparse
import hashlib
import secrets
import subprocess
import time
from pathlib import Path

from .. import _io
from .. import _legacy
from . import contracts, daemon, oracle, router
from .store import BudgetExceededError, ConflictError, KapiStore


def session_path(store: KapiStore, attempt_id: str) -> Path:
    """Durable per-attempt request intent outside all candidate worktrees."""
    return store.db_path.resolve().parent / "threads" / f"{attempt_id}.json"


def _profile(goal, profiles):
    # Hosts using --db can be outside the project or in a different checkout.
    if profiles is None:
        profiles = router.load_goal_profiles(goal["repo_root"])
    gen, reviewer = router.assert_cross_vendor(
        goal["generator_profile"],
        goal["verifier_profile"],
        profiles=profiles,
    )
    from . import readonly_review as _ro_review

    rev_ok = True
    if goal["verifier_review_mode"] != "off":
        rev_ok, _ = _ro_review.is_reviewer_eligible(goal, reviewer)
    if (
        gen.name != "zcode"
        or gen.adapter != "handoff"
        or goal["budget_policy"] not in ("soft", "observe")
        or not router.check_profile_readiness(
            gen, role="handoff", budget_policy=goal["budget_policy"]
        )["ready"]
        or not rev_ok
    ):
        raise ValueError(
            "requires a soft-budget ZCode handoff and an independent verifier"
        )
    if goal["profile_hash"] and not router.profile_matches_fingerprint(gen, goal["profile_hash"]):
        raise ConflictError("generator profile changed")
    return gen, profiles


def _check_task(store, goal, task_id):
    task = next(
        (
            t
            for t in store.list_ready_tasks(goal["goal_id"])
            if task_id is None or t["task_id"] == task_id
        ),
        None,
    )
    if not task or task["kind"] != "code":
        raise ConflictError("a ready coding task is required for handoff")
    contracts.validate_scopes(goal["contract"], task["write_scopes"])
    return task


def export_handoff(
    store: KapiStore,
    goal_id: str,
    *,
    task_id=None,
    timeout_sec=3600,
    profiles=None,
    worktree_base: Path | None = None,
) -> dict:
    goal = store.get_goal(goal_id)
    if not (
        goal["contract"]
        and goal["start_key"]
        and goal["phase"] == "active"
        and not goal["wait_kind"]
    ):
        raise ConflictError("ZCode needs a started, active OpenSpec goal")
    contracts.validate_contract(goal["contract"])
    _profile(goal, profiles)
    task = _check_task(store, goal, task_id)
    if store.has_blocking_approval(goal_id, task_id=task["task_id"]):
        raise ConflictError("ZCode task blocked by pending human approval")
    baseline = daemon._measure_baseline(store, goal, oracle.run_oracle)
    if baseline:
        return baseline
    repo = Path(goal["repo_root"])
    with daemon._goal_git_lock(store, goal_id):
        goal = store.get_goal(goal_id)
        gen, _ = _profile(goal, profiles)
        cost = router.estimate_max_reservation_usd(gen)
        task = _check_task(store, goal, task["task_id"])
        latest = store.get_latest_checkpoint(goal_id)
        base = latest["commit_sha"] if latest else goal["base_sha"]
        if daemon._ensure_goal_branch(repo, base, goal["goal_branch"]) != base:
            raise ConflictError("goal branch differs from the accepted checkpoint")
        try:
            att = store.reserve_attempt(
                goal_id=goal_id,
                task_id=task["task_id"],
                provider=gen.name,
                model=gen.model,
                estimated_max_usd=cost,
                lease_ttl_sec=timeout_sec,
                base_commit=base,
                generator_vendor=router.canonical_profile_identity(gen),
                expected_revision=goal["revision"],
                expected_profile_hash=router.effective_sealed_profile_hash(
                    gen, task.get("generator_profile_hash"), goal.get("profile_hash")
                ),
            )
        except BudgetExceededError:
            return store.handle_budget_block(
                goal_id=goal_id,
                expected_revision=goal["revision"],
                estimated_needed_usd=cost,
                action_key=f"worker:{task['task_id']}",
            )
        aid = att["attempt_id"]
        tree = None
        handoff_id = secrets.token_hex(24)
        try:
            root = worktree_base or (_legacy.home_dir() / "v3-worktrees")
            branch = f"kapi-v3-att/{goal_id}/{aid}"
            with store._tx() as conn:
                conn.execute(
                    """UPDATE attempts SET external_kind='handoff',external_key=?,profile_hash=?,
                       worktree_path=?,attempt_branch=? WHERE attempt_id=? AND status='reserved'""",
                    (
                        hashlib.sha256(handoff_id.encode()).hexdigest(),
                        router.profile_fingerprint(gen),
                        str(root / goal_id / aid),
                        branch,
                        aid,
                    ),
                )
            tree, branch, actual_base = daemon._create_attempt_worktree(
                repo,
                goal_id,
                aid,
                goal["goal_branch"],
                worktree_base=root,
            )
            if actual_base != base:
                raise ConflictError("handoff base changed")
            snapshot = contracts.expose_snapshot(goal["contract"], tree)
            prompt = daemon._build_worker_prompt(
                goal, task, [], adapter="handoff",
                constraints_tail=daemon._load_constraints_tail(store, goal_id),
            )
            prompt += (
                f"\nUse the public OpenSpec snapshot at {snapshot.relative_to(tree)}/manifest.json."
                f"\nOnly edit these paths: {task['write_scopes']}. Leave edits here for Kapi."
            )
            # Keep the one-time import key out of the worker prompt and Git tree.
            ticket = {
                "ok": True,
                "action": "handoff_exported",
                "goal_id": goal_id,
                "task_id": task["task_id"],
                "attempt_id": aid,
                "handoff_id": handoff_id,
                "worktree": str(tree),
                "base_commit": base,
                "contract_digest": goal["contract"]["contract_digest"],
                "write_scopes": task["write_scopes"],
                "scenario_ids": task["scenario_ids"],
                "expires_at": att["lease_expires_at"],
                "reserved_usd": cost,
                "model": gen.model,
                "automatic": False,
                "command": {"name": "kapi-task", "prompt": prompt},
            }
            store.mark_attempt_running(aid, att["lease_token"])
            return ticket
        except Exception:
            store.fail_attempt(
                attempt_id=aid, reason="handoff_setup_failed", actual_usd=0
            )
            if tree is not None:
                daemon._cleanup_worktree(repo, tree, branch)
            raise


def _check_tree(goal, att):
    tree = Path(att["worktree_path"])
    ok, why = daemon._verify_isolated_worktree_gitdir(
        Path(goal["repo_root"]), tree, att["attempt_branch"]
    )
    if not ok:
        raise ValueError(f"worktree_gitdir_tampered:{why}")
    return tree


def _seal_external(
    store,
    goal,
    att,
    *,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    actual_usd: float | None = None,
):
    """Caller holds the goal lock. Inspect dirty files and the exact sealed tree."""
    aid, base = att["attempt_id"], att["base_commit"]
    if not store.dispatch_owned(aid, att["lease_token"]):
        raise ConflictError("external ownership expired")
    task = store.get_task(att["task_id"])
    repo = Path(goal["repo_root"])
    tree = _check_tree(goal, att)
    if goal["contract"]:
        if goal["contract"].get("allow_kapi_source_edits"):
            contracts.assert_external_kapi_install(repo)
        contracts.remove_snapshot(goal["contract"], tree)
        for args in (
            ["diff", "--no-renames", "--name-only", "-z", base, "--"],
            ["ls-files", "--others", "--exclude-standard", "-z"],
        ):
            paths = daemon._git_hermetic_worktree(args, tree)
            if paths.returncode:
                raise RuntimeError("scope_check_failed")
            contracts.check_paths(
                goal["contract"],
                list(filter(None, paths.stdout.split("\0"))),
                task["write_scopes"],
            )
    elif task.get("write_scopes") or goal.get("protected_paths"):
        from . import merge_queue_v3

        merge_queue_v3.check_worktree_write_scopes(
            tree,
            base_commit=base,
            write_scopes=task.get("write_scopes"),
            protected_paths=goal.get("protected_paths"),
        )
    sealed, invalid, retry = daemon._seal_uncommitted_worktree_candidate(
        repo,
        tree,
        att["attempt_branch"],
        aid,
        protected_paths=goal["protected_paths"],
        protected_hashes=goal["protected_hashes"],
        allow_kapi_source_edits=bool((goal.get("contract") or {}).get("allow_kapi_source_edits")),
    )
    if retry:
        raise RuntimeError(retry)
    if invalid:
        raise ValueError(invalid)
    head = sealed or daemon._git_head(tree)
    if not head:
        raise RuntimeError("head_lookup_failed")
    if daemon._git_hermetic_worktree(
        ["merge-base", "--is-ancestor", base, head], tree
    ).returncode:
        raise ValueError("external_base_mismatch")
    daemon._check_changed_paths(repo, goal, task, base, head)
    if not goal["contract"] and (task.get("write_scopes") or goal.get("protected_paths")):
        from . import merge_queue_v3

        merge_queue_v3.check_commit_write_scopes(
            repo,
            base_commit=base,
            candidate_commit=head,
            write_scopes=task.get("write_scopes"),
            protected_paths=goal.get("protected_paths"),
        )
    if not daemon._has_real_tree_diff(tree, base, head):
        raise ValueError("no_code_diff_produced")
    has_tokens = (input_tokens is not None) or (output_tokens is not None)
    has_usd = actual_usd is not None
    if has_tokens or has_usd:
        for label, iv in (("input_tokens", input_tokens), ("output_tokens", output_tokens)):
            if iv is not None and (isinstance(iv, bool) or not isinstance(iv, int) or iv < 0):
                raise ValueError(f"{label} must be a non-negative integer")
        if actual_usd is not None and (
            isinstance(actual_usd, bool) or not isinstance(actual_usd, (int, float))
            or not (actual_usd >= 0 and actual_usd < 1e9)
        ):
            raise ValueError("actual_usd must be a finite non-negative number")
    eff_usd = float(actual_usd) if has_usd else float(att["reserved_usd"] or 0.0)
    if has_usd:
        usage_src = "host_reported"
    elif has_tokens:
        usage_src = "host_tokens_only"
    else:
        usage_src = "host_unreported"
    store.record_attempt_committed(
        attempt_id=aid,
        lease_token=att["lease_token"],
        candidate_commit=head,
        artifact_hash=hashlib.sha256(head.encode()).hexdigest(),
        actual_usd=eff_usd,
        input_tokens=int(input_tokens or 0) if (has_tokens or has_usd) else 0,
        output_tokens=int(output_tokens or 0) if (has_tokens or has_usd) else 0,
        usage_source=usage_src,
    )


def import_handoff(
    store, goal_id, attempt_id, handoff_id, *, profiles=None, cancel=False
):
    goal = store.get_goal(goal_id)
    with daemon._goal_git_lock(store, goal_id):
        att = store.get_attempt(attempt_id)
        if (
            att["goal_id"] != goal_id
            or att["external_kind"] != "handoff"
            or att["status"] != "running"
            or not secrets.compare_digest(
                att["external_key"] or "",
                hashlib.sha256(handoff_id.encode()).hexdigest(),
            )
        ):
            raise ConflictError("invalid or consumed handoff")
        if cancel or not store.dispatch_owned(attempt_id, att["lease_token"]):
            store.fail_attempt(
                attempt_id=attempt_id,
                actual_usd=None,
                outcome_unknown=True,
                timed_out=not cancel,
                reason="handoff_cancelled" if cancel else "handoff_expired",
            )
            if cancel:
                return {
                    "ok": True,
                    "action": "handoff_cancelled",
                    "attempt_id": attempt_id,
                }
            raise ConflictError("expired or revoked handoff")
        goal = store.get_goal(goal_id)
        gen, profiles = _profile(goal, profiles)
        if not router.profile_matches_fingerprint(gen, att["profile_hash"]):
            raise ConflictError("handoff profile changed")
        try:
            _seal_external(store, goal, att)
        except ValueError as exc:
            store.fail_attempt(attempt_id=attempt_id, reason=str(exc), actual_usd=None)
            raise
    daemon.reconcile_goal(store, goal_id, profiles=profiles)
    att = store.get_attempt(attempt_id)
    return {
        "ok": True,
        "action": "handoff_imported",
        "goal_id": goal_id,
        "attempt_id": attempt_id,
        "status": att["status"],
        "candidate_commit": att["candidate_commit"],
        "automatic": False,
        "usage_source": "reserved",
    }


def recover_thread(store, goal, att, profiles=None) -> bool:
    """Resume only a durable launch. Never issue a new thread or adopt a late edit."""
    if att.get("external_kind") != "t3" or att["status"] != "running":
        return False
    aid = att["attempt_id"]
    path = session_path(store, aid)
    if not path.exists():
        # run_thread persists intent BEFORE sending the first coding request.
        if att["lease_expires_at"] <= time.time():
            store.fail_attempt(
                attempt_id=aid, reason="thread_not_sent", actual_usd=0, timed_out=True
            )
            return True
        return False
    if not store.dispatch_owned(aid, att["lease_token"]):
        return False
    try:
        profile, _ = router.assert_cross_vendor(
            goal["generator_profile"],
            goal["verifier_profile"],
            profiles=profiles,
        )
        if router._protocol(
            profile
        ) != "t3" or not router.profile_allowed_for_budget_policy(
            profile, goal["budget_policy"]
        ):
            raise ValueError("thread_profile_mismatch")
        cwd = _check_tree(goal, att)
        result = router.resume_t3(
            profile,
            cwd=cwd,
            attempt_id=aid,
            session_path=path,
            timeout_sec=max(0, att["lease_expires_at"] - time.time()),
            max_budget_usd=None if goal.get("budget_policy") == "observe" else att["reserved_usd"],
        )
    except (ValueError, router.RouterError, OSError, subprocess.SubprocessError):
        store.fail_attempt(
            attempt_id=aid,
            reason="thread_binding_lost",
            actual_usd=None,
            outcome_unknown=True,
        )
        return True
    if result.error == "thread_busy":
        return True
    with daemon._goal_git_lock(store, goal["goal_id"]):
        current = store.get_attempt(aid)
        if current["status"] != "running":
            return True
        if not store.dispatch_owned(aid, att["lease_token"]):
            store.fail_attempt(
                attempt_id=aid,
                reason="thread_expired",
                actual_usd=None,
                outcome_unknown=True,
                timed_out=True,
            )
        elif not result.ok:
            if not result.uncertain and current.get("worktree_path"):
                daemon._record_warm_session(store, goal, store.get_task(current["task_id"]), aid, profile, str(current.get("base_commit") or ""), str(Path(current["worktree_path"]).resolve()), "", result.actual_retry_strategy or "cold_forced", result, "failed")
            store.fail_attempt(
                attempt_id=aid,
                reason=result.error,
                actual_usd=None,
                outcome_unknown=result.uncertain,
            )
        else:
            try:
                _seal_external(store, goal, current)
            except ValueError as exc:
                store.fail_attempt(attempt_id=aid, reason=str(exc), actual_usd=None)
            except (RuntimeError, OSError, subprocess.SubprocessError):
                # Keep the original thread and reservation. Re-read its terminal state next tick.
                pass
    return True


def _handoff(args):
    from .cli_v3 import _store_from_args

    try:
        store = _store_from_args(args)
        if args.operation == "export":
            result = export_handoff(
                store, args.goal_id, task_id=args.task_id, timeout_sec=args.timeout_sec
            )
        else:
            result = import_handoff(
                store,
                args.goal_id,
                args.attempt_id,
                args.handoff_id,
                cancel=args.operation == "cancel",
            )
        _io.emit(result)
    except Exception as exc:
        _io.emit_error("handoff_failed", str(exc), exit_code=1)


def register(sub_goal: argparse._SubParsersAction):
    parser = sub_goal.add_parser("handoff", help="ZCode 桌面工作树交接")
    ops = parser.add_subparsers(dest="operation", required=True)
    for operation in ("export", "import", "cancel"):
        cmd = ops.add_parser(operation)
        cmd.set_defaults(handler=_handoff, _cmd_path=f"goal handoff {operation}")
        cmd.add_argument("--goal-id", required=True)
        if operation == "export":
            cmd.add_argument("--task-id")
            cmd.add_argument("--timeout-sec", type=int, default=3600)
        else:
            cmd.add_argument("--attempt-id", required=True)
            cmd.add_argument("--handoff-id", required=True)
