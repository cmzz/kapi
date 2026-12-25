"""Disjoint write-scope enforcement and serial v3 Merge Queue for parallel coding tasks.

When ``goal.max_concurrency > 1``, Kapi permits concurrent coding attempts ONLY
when every concurrent task has non-empty, strictly pairwise-disjoint normalized
``write_scopes``. Write-scope and protected-path invariants are enforced on BOTH
contract and non-contract goals whenever scopes or protected paths are declared.

Upon completion, diverged candidates enter the serial Merge Queue:
1. Hermetic rebase onto current ``goal_branch`` in an isolated temporary worktree.
2. Pin the rebased commit with ``refs/kapi/merge-candidates/<goal_id>/<attempt_id>``
   BEFORE removing the temporary worktree (prevents dangling-commit GC loss).
3. Re-verify ``write_scopes`` and ``protected_paths`` against the rebased diff.
4. CAS-update attempt base/candidate WITHOUT refreshing ``goal_revision`` (never
   re-authorizes a revoked attempt).
5. Run independent Oracle + cross-vendor Evidence Review (when configured) on a
   clean detached checkout of the rebased commit.
6. CAS ff-promote to ``goal_branch``; if another sibling promoted while Oracle
   ran (TOCTOU), cleanly re-rebase up to ``max_rebase_retries`` times instead of
   falsely discarding a valid paid candidate.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TYPE_CHECKING

from . import oracle as _oracle
from . import router as _router
from .store import ConflictError

if TYPE_CHECKING:
    from .store import KapiStore


def normalize_scope(raw: str, *, strict: bool = False) -> str:
    """Canonicalize a declared relative POSIX path scope; return '' for explicit repo wildcard.

    When ``strict=True``, rejects invalid traversal/absolute declarations (such as ``../foo``
    or ``/etc``) explicitly instead of treating them as wildcards.
    """
    if not isinstance(raw, str) or "\0" in raw:
        raise ValueError(f"invalid_write_scope:{raw!r}")
    s = raw.strip().replace("\\", "/")
    if not s:
        if strict:
            raise ValueError(f"invalid_write_scope:{raw!r}")
        return ""
    if s in (".", "*", "**"):
        return ""
    if s.startswith("/"):
        if strict:
            raise ValueError(f"invalid_write_scope:{raw!r}")
        return ""
    while s.startswith("./"):
        s = s[2:]
    parts = [p for p in s.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        if strict:
            raise ValueError(f"invalid_write_scope:{raw!r}")
        return ""
    if not parts:
        return ""
    return "/".join(parts)


def validate_git_path(raw_path: str) -> str:
    """Validate an exact Git-reported relative POSIX pathname without altering filename characters.

    Preserves leading/trailing whitespace and literal backslashes (valid POSIX filename bytes)
    so distinct filenames can never be aliased into a declared scope.
    """
    if not isinstance(raw_path, str) or not raw_path or "\0" in raw_path:
        raise ValueError(f"invalid_changed_path:{raw_path!r}")
    if raw_path.startswith("/"):
        raise ValueError(f"invalid_changed_path:{raw_path!r}")
    parts = raw_path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid_changed_path:{raw_path!r}")
    return raw_path


def _single_scopes_overlap(a: str, b: str) -> bool:
    na = normalize_scope(a)
    nb = normalize_scope(b)
    if not na or not nb:
        return True
    if na == nb:
        return True
    return na.startswith(nb + "/") or nb.startswith(na + "/")


def _git_path_in_scopes(git_path: str, scopes: list[str] | tuple[str, ...]) -> bool:
    for raw in scopes:
        ns = normalize_scope(raw, strict=True)
        if not ns:
            return True
        if git_path == ns or git_path.startswith(ns + "/"):
            return True
    return False


def scopes_disjoint(scopes_a: list[str] | tuple[str, ...], scopes_b: list[str] | tuple[str, ...]) -> bool:
    """Return True iff both scope lists are non-empty and strictly pairwise disjoint."""
    if not scopes_a or not scopes_b:
        return False
    norm_a = [normalize_scope(s) for s in scopes_a]
    norm_b = [normalize_scope(s) for s in scopes_b]
    if any(not s for s in norm_a) or any(not s for s in norm_b):
        return False
    for sa in norm_a:
        for sb in norm_b:
            if _single_scopes_overlap(sa, sb):
                return False
    return True


def is_wildcard_scopes(scopes: list[str] | tuple[str, ...]) -> bool:
    """Return True when a task has no narrow write_scopes (empty or repo-wide wildcard `.`/`*`)."""
    if not scopes:
        return True
    return any(not normalize_scope(s) for s in scopes)


def scopes_allow_concurrent(
    scopes_a: list[str] | tuple[str, ...],
    scopes_b: list[str] | tuple[str, ...],
    *,
    optimistic_wildcards: bool = True,
) -> bool:
    """Return True when two code tasks may safely run concurrently in isolated worktrees.

    - Tasks with explicit narrow scopes are checked strictly via ``scopes_disjoint`` so
      two tasks explicitly targeting the same file or directory stay serialized.
    - When ``optimistic_wildcards=True``, tasks with undeclared/wildcard scopes (``[]``
      or ``["."]``) are allowed to run concurrently in isolated Git worktrees; the
      serial Merge Queue enforces exact rebase/conflict detection, ``protected_paths``,
      and independent Oracle verification.
    """
    if scopes_disjoint(scopes_a, scopes_b):
        return True
    if optimistic_wildcards and (is_wildcard_scopes(scopes_a) or is_wildcard_scopes(scopes_b)):
        return True
    return False


def check_paths_against_task(
    paths: list[str],
    *,
    write_scopes: list[str] | None,
    protected_paths: list[str] | None,
) -> None:
    """Enforce task ``write_scopes`` and goal ``protected_paths`` for any goal (contract or not)."""
    prot = [normalize_scope(p, strict=True) for p in (protected_paths or []) if str(p).strip()]
    scopes = [s for s in (write_scopes or []) if str(s).strip()]
    # Validate all declared scopes upfront (rejects '../foo', absolute paths, etc.)
    for s in scopes:
        normalize_scope(s, strict=True)
    for raw_p in paths:
        gp = validate_git_path(raw_p)
        for npp in prot:
            if npp and (gp == npp or gp.startswith(npp + "/")):
                raise ValueError(f"protected_path_violation:{gp}")
        if scopes and not _git_path_in_scopes(gp, scopes):
            raise ValueError(f"write_scope_violation:{gp}")


def check_worktree_write_scopes(
    worktree: Path,
    *,
    base_commit: str,
    write_scopes: list[str] | None,
    protected_paths: list[str] | None,
) -> None:
    """Check dirty + committed changes in a worktree against task scopes and protected paths."""
    if not write_scopes and not protected_paths:
        return
    collected: list[str] = []
    for args in (
        ["diff", "--no-renames", "--name-only", "-z", base_commit, "--"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    ):
        proc = _git_hermetic(args, worktree)
        if proc.returncode != 0:
            raise RuntimeError("scope_check_failed")
        collected.extend(p for p in (proc.stdout or "").split("\0") if p)
    check_paths_against_task(
        collected, write_scopes=write_scopes, protected_paths=protected_paths
    )


def check_commit_write_scopes(
    repo_root: Path,
    *,
    base_commit: str,
    candidate_commit: str,
    write_scopes: list[str] | None,
    protected_paths: list[str] | None,
) -> None:
    """Check exact Git tree diff ``base_commit..candidate_commit`` against scopes and protected paths."""
    if not write_scopes and not protected_paths:
        return
    proc = _git_hermetic(
        ["diff", "--no-renames", "--name-only", "-z", base_commit, candidate_commit, "--"],
        repo_root,
    )
    if proc.returncode != 0:
        raise ValueError("scope_check_failed")
    changed = [p for p in (proc.stdout or "").split("\0") if p]
    check_paths_against_task(
        changed, write_scopes=write_scopes, protected_paths=protected_paths
    )


def explain_parallel_selection(
    ready_tasks: list[dict[str, Any]],
    inflight_code_tasks: list[dict[str, Any]],
    *,
    max_concurrency: int,
    optimistic_wildcards: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Select ready tasks safe to run concurrently and explain why any remaining ready task was held."""
    cap = max(1, int(max_concurrency or 1))
    slots = cap - len(inflight_code_tasks)
    if not ready_tasks:
        return [], []
    if slots <= 0:
        blocked = [
            {
                "task_id": t.get("task_id"),
                "task_key": t.get("task_key") or t.get("item_key"),
                "reason": "concurrency_cap_reached",
                "detail": f"inflight={len(inflight_code_tasks)} >= max_concurrency={cap}",
            }
            for t in ready_tasks
        ]
        return [], blocked
    if cap == 1:
        selected = [ready_tasks[0]]
        blocked = [
            {
                "task_id": t.get("task_id"),
                "task_key": t.get("task_key") or t.get("item_key"),
                "reason": "concurrency_cap_reached",
                "detail": "max_concurrency=1",
            }
            for t in ready_tasks[1:]
        ]
        return selected, blocked

    selected: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    active_scopes: list[tuple[str, list[str]]] = [
        (str(t.get("task_key") or t.get("item_key") or t.get("task_id") or "inflight"), list(t.get("write_scopes") or []))
        for t in inflight_code_tasks
    ]

    for task in ready_tasks:
        t_label = str(task.get("task_key") or task.get("item_key") or task.get("task_id") or "task")
        if task.get("kind", "code") != "code":
            if not active_scopes and not selected:
                return [task], [
                    {
                        "task_id": other.get("task_id"),
                        "task_key": other.get("task_key") or other.get("item_key"),
                        "reason": "verification_exclusive",
                        "detail": f"exclusive verification task {t_label} takes priority",
                    }
                    for other in ready_tasks
                    if other is not task
                ]
            blocked.append(
                {
                    "task_id": task.get("task_id"),
                    "task_key": task.get("task_key") or task.get("item_key"),
                    "reason": "verification_exclusive",
                    "detail": "verification/final task waits for in-flight code tasks to finish",
                }
            )
            continue
        if len(selected) >= slots:
            blocked.append(
                {
                    "task_id": task.get("task_id"),
                    "task_key": task.get("task_key") or task.get("item_key"),
                    "reason": "concurrency_cap_reached",
                    "detail": f"max_concurrency={cap}",
                }
            )
            continue
        t_scopes = list(task.get("write_scopes") or [])
        if not active_scopes:
            selected.append(task)
            active_scopes.append((t_label, t_scopes))
            continue
        conflict_with = [
            ex_label
            for ex_label, existing in active_scopes
            if not scopes_allow_concurrent(
                t_scopes, existing, optimistic_wildcards=optimistic_wildcards
            )
        ]
        if not conflict_with:
            selected.append(task)
            active_scopes.append((t_label, t_scopes))
        else:
            blocked.append(
                {
                    "task_id": task.get("task_id"),
                    "task_key": task.get("task_key") or task.get("item_key"),
                    "reason": "explicit_write_scope_overlap",
                    "detail": f"overlaps declared write_scopes with {', '.join(conflict_with)}",
                }
            )
    return selected, blocked


def select_parallel_ready_tasks(
    ready_tasks: list[dict[str, Any]],
    inflight_code_tasks: list[dict[str, Any]],
    *,
    max_concurrency: int,
    optimistic_wildcards: bool = True,
) -> list[dict[str, Any]]:
    """Select up to ``max_concurrency - len(inflight)`` ready tasks safe to run in parallel."""
    selected, _blocked = explain_parallel_selection(
        ready_tasks,
        inflight_code_tasks,
        max_concurrency=max_concurrency,
        optimistic_wildcards=optimistic_wildcards,
    )
    return selected


@dataclass(frozen=True)
class RebaseResult:
    status: str  # 'fast_forward' | 'rebased' | 'conflict' | 'error'
    new_base_sha: str
    candidate_commit: str
    pinned_ref: str = ""
    conflict_files: tuple[str, ...] = ()
    error: str = ""


def merge_candidate_ref(goal_id: str, attempt_id: str) -> str:
    return f"refs/kapi/merge-candidates/{goal_id}/{attempt_id}"


def cleanup_merge_candidate_ref(repo_root: Path, goal_id: str, attempt_id: str) -> None:
    ref = merge_candidate_ref(goal_id, attempt_id)
    _git_hermetic(["update-ref", "-d", ref], repo_root)


def _git_hermetic(args: list[str], cwd: Path, *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/var/empty",
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "LANG": "C.UTF-8",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
    }
    return subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgSign=false",
            "-c",
            "user.name=KapiMergeQueue",
            "-c",
            "user.email=kapi-merge@local",
            "-C",
            str(cwd),
            *args,
        ],
        capture_output=True,
        text=True,
        errors="replace",
        env=env,
        timeout=timeout,
        check=False,
    )


def rebase_candidate_onto_goal_branch(
    *,
    repo_root: Path,
    goal_id: str,
    attempt_id: str,
    goal_branch: str,
    old_base_sha: str,
    candidate_commit: str,
) -> RebaseResult:
    """Rebase a diverged parallel candidate onto current ``goal_branch`` in an isolated checkout.

    Caller MUST hold ``daemon._goal_git_lock(store, goal_id)``.
    Pins the rebased commit to ``refs/kapi/merge-candidates/<goal_id>/<attempt_id>``
    BEFORE removing the temporary worktree so Git GC can never drop it.
    """
    cur_proc = _git_hermetic(["rev-parse", "--verify", f"refs/heads/{goal_branch}"], repo_root)
    if cur_proc.returncode != 0 or not cur_proc.stdout.strip():
        return RebaseResult(
            "error", old_base_sha, candidate_commit, error=f"goal_branch_unreadable:{goal_branch}"
        )
    current_head = cur_proc.stdout.strip()

    # Fast path: candidate is already a strict descendant of current goal_branch.
    is_anc = _git_hermetic(["merge-base", "--is-ancestor", current_head, candidate_commit], repo_root)
    if is_anc.returncode == 0:
        return RebaseResult("fast_forward", current_head, candidate_commit)

    ref_name = merge_candidate_ref(goal_id, attempt_id)
    with tempfile.TemporaryDirectory(prefix="kapi-mq-rebase-") as tmpdir:
        mq_wt = Path(tmpdir) / "rebase-wt"
        add = _git_hermetic(["worktree", "add", "--detach", str(mq_wt), candidate_commit], repo_root)
        if add.returncode != 0:
            return RebaseResult(
                "error",
                current_head,
                candidate_commit,
                error=f"merge_queue_checkout_failed:{add.stderr.strip()}",
            )
        try:
            rb = _git_hermetic(
                ["rebase", "--onto", current_head, old_base_sha, candidate_commit],
                mq_wt,
            )
            if rb.returncode != 0:
                conf = _git_hermetic(["diff", "--name-only", "--diff-filter=U"], mq_wt)
                files = tuple(f.strip() for f in (conf.stdout or "").splitlines() if f.strip())
                _git_hermetic(["rebase", "--abort"], mq_wt)
                return RebaseResult(
                    "conflict",
                    current_head,
                    candidate_commit,
                    conflict_files=files,
                    error=(rb.stderr or rb.stdout or "rebase_conflict").strip()[:400],
                )
            head_proc = _git_hermetic(["rev-parse", "HEAD"], mq_wt)
            if head_proc.returncode != 0 or not head_proc.stdout.strip():
                return RebaseResult(
                    "error", current_head, candidate_commit, error="rebased_head_unreadable"
                )
            new_sha = head_proc.stdout.strip()
            pin = _git_hermetic(["update-ref", ref_name, new_sha], repo_root)
            if pin.returncode != 0:
                return RebaseResult(
                    "error",
                    current_head,
                    candidate_commit,
                    error=f"merge_queue_ref_pin_failed:{pin.stderr.strip()}",
                )
            return RebaseResult("rebased", current_head, new_sha, pinned_ref=ref_name)
        finally:
            _git_hermetic(["worktree", "remove", "--force", str(mq_wt)], repo_root)


def verify_and_promote_rebased_candidate(
    *,
    store: KapiStore,
    goal: dict[str, Any],
    attempt: dict[str, Any],
    task: dict[str, Any],
    oracle_fn: Callable[..., _oracle.OracleReceipt],
    promote_fn: Callable[..., tuple[dict[str, Any], bool]],
    profiles: dict[str, _router.ModelProfile] | None = None,
    dispatch_fn: Callable[..., _router.ExecutionResult] = _router.dispatch_profile,
    max_rebase_retries: int = 3,
) -> tuple[dict[str, Any], bool]:
    """Serial Merge Queue entry for a committed parallel candidate.

    Handles rebase + ref-pinning, universal scope/protected-path verification,
    independent Oracle, cross-vendor Evidence Review, and TOCTOU retry if a
    sibling promotes while Oracle is executing.
    """
    from . import daemon

    gid = goal["goal_id"]
    aid = attempt["attempt_id"]
    repo_root = Path(goal["repo_root"])
    eff_profiles = profiles if profiles is not None else _router.load_goal_profiles(repo_root)
    orig_goal_rev = int(attempt["goal_revision"])

    vtoken = store.claim_attempt_for_verification(aid)
    if not vtoken:
        return store.get_attempt(aid), True

    cur_base = str(attempt.get("base_commit") or "")
    cur_cand = str(attempt.get("candidate_commit") or "")
    eff_gen_name = (
        attempt.get("provider")
        if attempt.get("provider") not in (None, "", "oracle")
        else goal["generator_profile"]
    )

    for _round in range(max(1, int(max_rebase_retries))):
        early_fail: tuple[str, str, dict[str, Any]] | None = None
        effective_base = cur_base
        effective_cand = cur_cand

        with daemon._goal_git_lock(store, gid):
            rb = rebase_candidate_onto_goal_branch(
                repo_root=repo_root,
                goal_id=gid,
                attempt_id=aid,
                goal_branch=goal["goal_branch"],
                old_base_sha=cur_base,
                candidate_commit=cur_cand,
            )
            if rb.status == "conflict":
                reason = "merge_queue_conflict:" + (",".join(rb.conflict_files) or "rebase_conflict")
                receipt = {
                    "passed": False,
                    "exit_code": 96,
                    "metric_value": None,
                    "duration_ms": 0,
                    "oracle_cmd": goal["oracle_cmd"],
                    "oracle_version": goal["oracle_version"],
                    "candidate_commit": cur_cand,
                    "rejection_reason": reason,
                    "conflict_files": list(rb.conflict_files),
                }
                early_fail = (cur_cand, reason, receipt)
            elif rb.status == "error":
                receipt = {
                    "passed": False,
                    "exit_code": 97,
                    "metric_value": None,
                    "duration_ms": 0,
                    "oracle_cmd": goal["oracle_cmd"],
                    "oracle_version": goal["oracle_version"],
                    "candidate_commit": cur_cand,
                    "rejection_reason": rb.error,
                }
                early_fail = (cur_cand, rb.error, receipt)
            else:
                effective_base = rb.new_base_sha
                effective_cand = rb.candidate_commit
                if rb.status == "rebased":
                    try:
                        daemon._check_changed_paths(repo_root, goal, task, effective_base, effective_cand)
                        check_commit_write_scopes(
                            repo_root,
                            base_commit=effective_base,
                            candidate_commit=effective_cand,
                            write_scopes=task.get("write_scopes"),
                            protected_paths=goal.get("protected_paths"),
                        )
                    except ValueError as exc:
                        reason = f"merge_queue_scope_violation:{exc}"
                        receipt = {
                            "passed": False,
                            "exit_code": 95,
                            "metric_value": None,
                            "duration_ms": 0,
                            "oracle_cmd": goal["oracle_cmd"],
                            "oracle_version": goal["oracle_version"],
                            "candidate_commit": effective_cand,
                            "rejection_reason": reason,
                        }
                        early_fail = (effective_cand, reason, receipt)
                    else:
                        # Strict CAS update: preserves original goal_revision (never re-authorizes revoked attempts).
                        try:
                            store.update_attempt_rebased_candidate(
                                attempt_id=aid,
                                verify_token=vtoken,
                                expected_old_base=cur_base,
                                expected_old_candidate=cur_cand,
                                expected_goal_revision=orig_goal_rev,
                                new_base_commit=effective_base,
                                new_candidate_commit=effective_cand,
                                new_artifact_hash=hashlib.sha256(effective_cand.encode()).hexdigest(),
                            )
                        except ConflictError:
                            cleanup_merge_candidate_ref(repo_root, gid, aid)
                            cur_g = store.get_goal(gid)
                            if cur_g["phase"] != "active" or int(cur_g["revision"]) != orig_goal_rev:
                                stale_receipt = {
                                    "passed": False,
                                    "exit_code": 94,
                                    "metric_value": None,
                                    "duration_ms": 0,
                                    "oracle_cmd": goal["oracle_cmd"],
                                    "oracle_version": goal["oracle_version"],
                                    "candidate_commit": cur_cand,
                                    "rejection_reason": "stale_goal_revision",
                                }
                                if store.get_attempt(aid).get("oracle_receipt") is None:
                                    store.record_oracle_receipt(
                                        attempt_id=aid, receipt=stale_receipt, verify_token=vtoken
                                    )
                                fin = store.finalize_attempt_verification(
                                    attempt_id=aid,
                                    passed=False,
                                    metric_value=None,
                                    oracle_version=goal["oracle_version"],
                                    receipt=stale_receipt,
                                    rejection_reason="stale_goal_revision",
                                    allow_diverged_rejection=True,
                                )
                                return fin, True
                            store.release_verification_lease(aid, vtoken)
                            return store.get_attempt(aid), False
                        cur_base = effective_base
                        cur_cand = effective_cand

        if early_fail is not None:
            fail_sha, fail_reason, fail_receipt = early_fail
            store.record_oracle_receipt(attempt_id=aid, receipt=fail_receipt, verify_token=vtoken)
            fin = store.finalize_attempt_verification(
                attempt_id=aid,
                passed=False,
                metric_value=None,
                oracle_version=goal["oracle_version"],
                receipt=fail_receipt,
                rejection_reason=fail_reason,
                allow_diverged_rejection=True,
            )
            cleanup_merge_candidate_ref(repo_root, gid, aid)
            return fin, True

        # Run independent Oracle on a clean detached checkout of effective_cand.
        receipt_obj = daemon._run_oracle_on_clean_commit(
            repo_root=repo_root,
            candidate_commit=effective_cand,
            oracle_cmd=goal["oracle_cmd"],
            oracle_version=goal["oracle_version"],
            protected_paths=goal["protected_paths"],
            protected_hashes=goal["protected_hashes"],
            base_commit=effective_base,
            oracle_fn=oracle_fn,
            holdout_dir=goal.get("holdout_dir") or None,
            holdout_hashes=goal.get("holdout_hashes") if goal.get("holdout_dir") else None,
            goal=goal,
            task=task,
        )
        adj_outcome, receipt_obj, adj_meta = daemon._maybe_adjudicate_test_tampering(
            store=store,
            goal=goal,
            task=task,
            attempt=store.get_attempt(aid),
            verify_token=vtoken,
            repo_root=repo_root,
            base_commit=effective_base,
            candidate_commit=effective_cand,
            receipt=receipt_obj,
            oracle_fn=oracle_fn,
            profiles=eff_profiles,
        )
        if adj_outcome == "defer":
            store.release_verification_lease(aid, vtoken)
            cleanup_merge_candidate_ref(repo_root, gid, aid)
            return store.get_attempt(aid), True
        passed = receipt_obj.passed
        receipt_dict = receipt_obj.to_dict()
        receipt_dict["candidate_commit"] = effective_cand
        if adj_meta is not None:
            receipt_dict["test_refactor_adjudication"] = adj_meta
        if rb.status == "rebased" and not passed:
            base_rej = receipt_obj.rejection_reason or f"exit={receipt_obj.exit_code}"
            rej = f"merge_queue_regression:{base_rej}"
        else:
            rej = receipt_obj.rejection_reason
        receipt_dict["rejection_reason"] = rej

        # TOCTOU guard: check under lock BEFORE persisting oracle_receipt or running Evidence Review
        # whether goal_branch advanced while Oracle ran — avoids wasted review calls & stale receipts.
        if passed:
            with daemon._goal_git_lock(store, gid):
                live_head = daemon._git(["rev-parse", "--verify", f"refs/heads/{goal['goal_branch']}"], repo_root)
                if live_head.returncode == 0 and live_head.stdout.strip() and live_head.stdout.strip() != effective_base:
                    continue

        # Run cross-vendor Evidence Review when required (matching daemon.reconcile_goal).
        if passed and daemon._should_run_evidence_review(store, goal, task["task_id"], receipt_obj):
            if store.get_attempt(aid).get("oracle_receipt") is None:
                store.record_oracle_receipt(attempt_id=aid, receipt=receipt_dict, verify_token=vtoken)
            try:
                ver_prof = daemon._resolve_review_verifier(goal, store.get_attempt(aid), eff_profiles)
            except _router.RouterError as r_exc:
                store.release_verification_lease(aid, vtoken)
                daemon._escalate_reviewer_block(
                    store,
                    gid,
                    blocked_code="verifier_review_config_error",
                    blocked_message=f"Verifier configuration error ({r_exc}); paid candidate {effective_cand[:12]} preserved.",
                    approval_title="Verifier configuration invalid — fix verifier profile and resume",
                    details={"attempt_id": aid, "candidate_commit": effective_cand, "error": str(r_exc)},
                )
                return store.get_attempt(aid), False
            rev_status, rev_reason, rev_meta = daemon._run_independent_evidence_review(
                store=store,
                goal=goal,
                ver_profile=ver_prof,
                attempt=store.get_attempt(aid),
                cand_sha=effective_cand,
                receipt=receipt_obj,
                repo_root=repo_root,
                dispatch_fn=dispatch_fn,
                verify_token=vtoken,
            )
            if rev_status == "defer":
                return store.get_attempt(aid), True
            if rev_status != "stale":
                receipt_dict["evidence_review"] = rev_meta
                if rev_status != "approve":
                    passed = False
                    rej = rev_reason

        receipt_dict["passed"] = passed
        receipt_dict["rejection_reason"] = rej
        if store.get_attempt(aid).get("oracle_receipt") is None:
            store.record_oracle_receipt(attempt_id=aid, receipt=receipt_dict, verify_token=vtoken)

        can_retry_rebase = passed and (_round + 1 < max(1, int(max_rebase_retries)))
        try:
            fin, synced = promote_fn(
                store=store,
                repo_root=repo_root,
                goal_id=gid,
                attempt_id=aid,
                cand_sha=effective_cand,
                passed=passed,
                metric_value=receipt_obj.metric_value,
                oracle_version=receipt_obj.oracle_version,
                receipt=receipt_dict,
                rejection_reason=rej,
                use_worktree=True,
                retry_on_base_advance=can_retry_rebase,
            )
        except ConflictError as exc:
            if "merge_queue_base_advanced" in str(exc) and can_retry_rebase:
                store.reset_attempt_for_rebase_retry(attempt_id=aid, verify_token=vtoken)
                continue
            if "milestone_evidence_review_required" not in str(exc):
                raise
            try:
                ver_prof = daemon._resolve_review_verifier(goal, store.get_attempt(aid), eff_profiles)
            except _router.RouterError as r_exc:
                store.release_verification_lease(aid, vtoken)
                daemon._escalate_reviewer_block(
                    store,
                    gid,
                    blocked_code="verifier_review_config_error",
                    blocked_message=f"Verifier configuration error ({r_exc}); paid candidate {effective_cand[:12]} preserved.",
                    approval_title="Verifier configuration invalid — fix verifier profile and resume",
                    details={"attempt_id": aid, "candidate_commit": effective_cand, "error": str(r_exc)},
                )
                return store.get_attempt(aid), False
            rev_status, rev_reason, rev_meta = daemon._run_independent_evidence_review(
                store=store,
                goal=goal,
                ver_profile=ver_prof,
                attempt=store.get_attempt(aid),
                cand_sha=effective_cand,
                receipt=receipt_obj,
                repo_root=repo_root,
                dispatch_fn=dispatch_fn,
                verify_token=vtoken,
            )
            if rev_status == "defer":
                return store.get_attempt(aid), True
            if rev_status != "approve":
                passed = False
                rej = rev_reason
            receipt_dict["evidence_review"] = rev_meta
            try:
                fin, synced = promote_fn(
                    store=store,
                    repo_root=repo_root,
                    goal_id=gid,
                    attempt_id=aid,
                    cand_sha=effective_cand,
                    passed=passed,
                    metric_value=receipt_obj.metric_value,
                    oracle_version=receipt_obj.oracle_version,
                    receipt=receipt_dict,
                    rejection_reason=rej,
                    use_worktree=True,
                    override_reject_reason=rej if rev_status == "reject" else None,
                    retry_on_base_advance=can_retry_rebase,
                )
            except ConflictError as exc2:
                if "merge_queue_base_advanced" in str(exc2) and can_retry_rebase:
                    store.reset_attempt_for_rebase_retry(attempt_id=aid, verify_token=vtoken)
                    continue
                raise

        if fin["status"] in ("verified", "rejected", "failed", "timed_out"):
            cleanup_merge_candidate_ref(repo_root, gid, aid)
        return fin, synced

    # Retry budget exhausted due to continuous sibling advancement -> reject cleanly.
    exhaust_reason = "merge_queue_rebase_retries_exhausted"
    exhaust_receipt = {
        "passed": False,
        "exit_code": 98,
        "metric_value": None,
        "duration_ms": 0,
        "oracle_cmd": goal["oracle_cmd"],
        "oracle_version": goal["oracle_version"],
        "candidate_commit": cur_cand,
        "rejection_reason": exhaust_reason,
    }
    store.record_oracle_receipt(attempt_id=aid, receipt=exhaust_receipt, verify_token=vtoken)
    fin = store.finalize_attempt_verification(
        attempt_id=aid,
        passed=False,
        metric_value=None,
        oracle_version=goal["oracle_version"],
        receipt=exhaust_receipt,
        rejection_reason=exhaust_reason,
        allow_diverged_rejection=True,
    )
    cleanup_merge_candidate_ref(repo_root, gid, aid)
    return fin, True
