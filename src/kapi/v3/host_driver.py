"""Host-Native Subagent / Swarm Driver for Kapi v1.3.0.

Inverts control cleanly for interactive AI coding hosts (Antigravity `invoke_subagent`/`swarm`,
Codex native subagents, Claude Code `Agent`/Teams, Orca) so the host's native UI renders
first-class subagent cards, live token usage, and parallel worker progress — while Kapi
retains 100% Zero-Trust authority over:
- Task DAG & disjoint write-scope parallelism (`select_parallel_ready_tasks`)
- Budget reservation, `lease_token`, and `goal_revision` fencing
- Isolated Git worktree creation, `.git` integrity verification, and `.kapi-spec/` snapshot exposure
- Ephemeral `$KAPI_SCRATCH_DIR` provisioning & Fail-Closed destruction BEFORE Oracle
- Candidate commit sealing, `write_scopes` / `protected_paths` enforcement (`external._seal_external`)
- Independent Oracle verification, `Kapi-Test-Refactor:` semantic adjudication, cross-vendor
  read-only review, and serial Merge Queue CAS promotion (`merge_queue_v3`).
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from . import contracts
from . import daemon as _daemon
from . import digest as _digest
from . import external as _external
from . import host as _host
from . import merge_queue_v3 as _mq
from . import oracle as _oracle
from . import router as _router
from .store import BudgetExceededError, ConflictError, KapiStore, NotFoundError


def _scratch_sidecar_path(db_path: str | Path, attempt_id: str) -> Path:
    """Kapi-owned sidecar under the DB directory (strictly outside worker worktrees)."""
    safe_aid = "".join(c for c in str(attempt_id) if c.isalnum() or c in ("-", "_")) or "attempt"
    return Path(db_path).resolve().parent / ".host-scratch" / f"{safe_aid}.json"


def _write_scratch_sidecar(db_path: str | Path, attempt_id: str, scratch_dir: Path) -> None:
    sc_path = _scratch_sidecar_path(db_path, attempt_id)
    sc_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"scratch_dir": str(scratch_dir.resolve()), "created_at": time.time()}
    sc_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _destroy_tracked_scratch(
    db_path: str | Path,
    attempt_id: str,
    *,
    require_tracked: bool = True,
) -> bool:
    """Destroy the Kapi-provisioned scratch_dir recorded in Kapi's DB-dir sidecar (Fail-Closed).

    When `require_tracked=True` (submit path), a missing or unreadable sidecar returns False
    so an attempt can never silently bypass scratch cleanup before Oracle verification.
    """
    sc_file = _scratch_sidecar_path(db_path, attempt_id)
    if not sc_file.is_file():
        return not require_tracked
    try:
        data = json.loads(sc_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    raw_dir = data.get("scratch_dir")
    ok = True
    if isinstance(raw_dir, str) and raw_dir.strip():
        cand = Path(raw_dir)
        tmp_root = Path(tempfile.gettempdir()).resolve()
        if cand.is_symlink():
            ok = _daemon._destroy_scratch_dir(cand)
        else:
            try:
                cand_res = cand.resolve()
            except OSError:
                return False
            if cand_res.is_relative_to(tmp_root) and cand_res.name.startswith("kapi-host-scratch-"):
                ok = _daemon._destroy_scratch_dir(cand_res)
            elif cand.exists():
                return False
    else:
        return not require_tracked
    if ok:
        try:
            sc_file.unlink(missing_ok=True)
        except OSError:
            pass
    return ok


_MAX_ARCHIVED_PATCH_BYTES = 2 * 1024 * 1024
DEFAULT_REPORT_SUMMARY_MAX_CHARS = 4000
_MAX_RECEIPT_TAIL_CHARS = 1200


def _truncate_head_tail(text: str, max_chars: int) -> str:
    """Truncate text strictly to <= max_chars preserving head + tail."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    total = len(text)
    marker_est = f"\n...[truncated {total} chars]...\n"
    if len(marker_est) >= max_chars:
        return text[:max_chars]
    budget = max_chars - len(marker_est)
    head_len = int(budget * 0.6)
    tail_len = budget - head_len
    omitted = total - head_len - tail_len
    marker = f"\n...[truncated {omitted} chars]...\n"
    excess = head_len + len(marker) + tail_len - max_chars
    if excess > 0:
        trim_t = min(tail_len, excess)
        tail_len -= trim_t
        excess -= trim_t
        head_len = max(0, head_len - excess)
        omitted = total - head_len - tail_len
        marker = f"\n...[truncated {omitted} chars]...\n"
    head = text[:head_len] if head_len > 0 else ""
    tail = text[-tail_len:] if tail_len > 0 else ""
    out = f"{head}{marker}{tail}"
    return out[:max_chars] if len(out) > max_chars else out


def _bound_oracle_receipt_copy(
    receipt: dict[str, Any] | None,
    *,
    max_tail_chars: int = _MAX_RECEIPT_TAIL_CHARS,
) -> dict[str, Any] | None:
    """Return a shallow copy of oracle_receipt with oversized stdout/stderr tails safely bounded."""
    if not isinstance(receipt, dict):
        return receipt
    out = dict(receipt)
    for key in ("stdout_tail", "stderr_tail", "stdout", "stderr", "output"):
        val = out.get(key)
        if isinstance(val, str) and len(val) > max_tail_chars:
            out[key] = _truncate_head_tail(val, max_tail_chars)
    return out


def format_bounded_report_summary(
    att: dict[str, Any],
    archived_patch: str | None = None,
    *,
    max_chars: int = DEFAULT_REPORT_SUMMARY_MAX_CHARS,
) -> str:
    """Build a bounded <= max_chars (default 4000) head+tail completion summary with archived_patch pointer."""
    aid = str(att.get("attempt_id") or "")
    tid = str(att.get("task_id") or "")
    status = str(att.get("status") or "")
    cand = str(att.get("candidate_commit") or "-")[:12]
    rej = str(att.get("rejection_reason") or "").strip()

    lines = [f"attempt={aid} task={tid} status={status} commit={cand}"]
    if rej:
        lines.append(f"rejection_reason: {rej}")
    if archived_patch:
        lines.append(f"archived_patch: {archived_patch}")

    receipt = att.get("oracle_receipt")
    if isinstance(receipt, dict):
        passed = receipt.get("passed")
        rc = receipt.get("exit_code")
        dur = receipt.get("duration_ms")
        metric = receipt.get("metric_value")
        lines.append(
            f"oracle: passed={passed} exit_code={rc} duration_ms={dur}"
            + (f" metric={metric}" if metric is not None else "")
        )
        stdout_t = str(receipt.get("stdout_tail") or receipt.get("stdout") or "").strip()
        stderr_t = str(receipt.get("stderr_tail") or receipt.get("stderr") or "").strip()
        if stdout_t:
            lines.append("stdout_tail:\n" + stdout_t)
        if stderr_t:
            lines.append("stderr_tail:\n" + stderr_t)
        for chk in (receipt.get("checks") or [])[:4]:
            if isinstance(chk, dict) and not chk.get("passed", chk.get("ok", True)):
                content = str(chk.get("content") or chk.get("output") or "").strip()
                if content:
                    lines.append(f"failed_check[{chk.get('id') or chk.get('name') or 'check'}]:\n" + _truncate_head_tail(content, 1200))

    ev_proj = _digest.format_evidence_review_projection(att.get("evidence_review"))
    if ev_proj:
        lines.append(
            f"evidence_review: status={ev_proj.get('status')} "
            f"verifier={ev_proj.get('verifier_profile') or '-'} "
            f"rejection_reason={ev_proj.get('rejection_reason') or '-'}"
        )
        if ev_proj.get("reason"):
            lines.append(f"review_summary: {str(ev_proj['reason'])[:500]}")
        for f in (ev_proj.get("blocking_findings") or [])[:8]:
            loc = f"{f.get('file') or '?'}:{f.get('line') or '?'}"
            fix_txt = f" | fix: {f['fix']}" if f.get("fix") else ""
            lines.append(
                f"  - [{f.get('severity', 'high')}/{f.get('defect_type', 'bug')}] {loc}: "
                f"{f.get('issue', '')}{fix_txt}"
            )
        for f in (ev_proj.get("escalation_findings") or [])[:4]:
            loc = f"{f.get('file') or '?'}:{f.get('line') or '?'}"
            lines.append(f"  - [escalation] {loc}: {f.get('issue', '')}")

    raw = "\n".join(lines)
    if len(raw) <= max_chars:
        return raw

    # Ensure archived_patch pointer always survives truncation by pinning footer if present
    footer = f"\narchived_patch: {archived_patch}" if archived_patch else ""
    if footer and len(footer) < max_chars:
        body = _truncate_head_tail(raw, max_chars - len(footer))
        if archived_patch not in body:
            return (body + footer)[:max_chars]
        return body[:max_chars]
    return _truncate_head_tail(raw, max_chars)


def _archive_rejected_patch(
    db_path: str | Path,
    goal_id: str,
    attempt_id: str,
    wt_path: Path | None,
    *,
    base_commit: str | None = None,
    candidate_commit: str | None = None,
    reason: str = "",
) -> str | None:
    """Best-effort atomic archival of a rejected/failed worktree diff before cleanup.

    Saves a unified diff (`0o600`) under `<db_dir>/rejected-patches/` so retries can
    inspect or `git apply` prior work instead of rewriting from scratch. Never raises
    and never mutates the worktree.
    """
    if wt_path is None or not wt_path.is_dir():
        return None
    try:
        chunks: list[str] = []
        if candidate_commit:
            p = _daemon._git_hermetic_worktree(["format-patch", "-1", "--stdout", candidate_commit], wt_path)
            if p.returncode == 0 and p.stdout:
                chunks.append(p.stdout)
        elif base_commit:
            p = _daemon._git_hermetic_worktree(["diff", "--binary", base_commit, "--"], wt_path)
            if p.returncode == 0 and p.stdout:
                chunks.append(p.stdout)
        else:
            p = _daemon._git_hermetic_worktree(["diff", "--binary", "HEAD", "--"], wt_path)
            if p.returncode == 0 and p.stdout:
                chunks.append(p.stdout)

        # Also record untracked files (excluding Kapi's .kapi-spec snapshot) as unified diffs
        untracked = _daemon._git_hermetic_worktree(
            ["ls-files", "--others", "--exclude-standard"], wt_path
        )
        if untracked.returncode == 0 and untracked.stdout.strip():
            for rel in sorted(untracked.stdout.splitlines()):
                rel = rel.strip()
                if not rel or rel.startswith(".kapi-spec/"):
                    continue
                target = wt_path / rel
                if target.is_file() and not target.is_symlink():
                    nd = _daemon._git_hermetic_worktree(
                        ["diff", "--no-index", "--binary", "--", "/dev/null", str(target)],
                        wt_path,
                    )
                    if nd.stdout:
                        chunks.append(nd.stdout)

        body = "\n".join(c for c in chunks if c)
        if not body.strip():
            return None
        header = (
            f"# Kapi rejected attempt patch\n"
            f"# goal_id: {goal_id}\n"
            f"# attempt_id: {attempt_id}\n"
            f"# reason: {reason}\n\n"
        )
        raw = (header + body).encode("utf-8", errors="replace")
        if len(raw) > _MAX_ARCHIVED_PATCH_BYTES:
            raw = raw[:_MAX_ARCHIVED_PATCH_BYTES] + b"\n# [truncated at 2 MiB]\n"

        safe_gid = "".join(c for c in str(goal_id) if c.isalnum() or c in ("-", "_")) or "goal"
        safe_aid = "".join(c for c in str(attempt_id) if c.isalnum() or c in ("-", "_")) or "attempt"
        patch_dir = Path(db_path).resolve().parent / "rejected-patches"
        patch_dir.mkdir(parents=True, exist_ok=True)
        out_path = patch_dir / f"{safe_gid}_{safe_aid}.patch"
        fd, tmp_name = tempfile.mkstemp(prefix=".patch-", suffix=".tmp", dir=str(patch_dir))
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, out_path)
            os.chmod(out_path, 0o600)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            return None
        return str(out_path)
    except Exception:
        return None


def _active_inflight_code_tasks(store: KapiStore, goal_id: str) -> list[dict[str, Any]]:
    tasks_by_id = {t["task_id"]: t for t in store.list_tasks(goal_id)}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for att in store.list_attempts(goal_id):
        if att.get("status") in ("reserved", "running", "committed", "verifying"):
            tid = att.get("task_id")
            if tid and tid not in seen and tid in tasks_by_id:
                t = tasks_by_id[tid]
                if t.get("kind") == "code":
                    seen.add(tid)
                    out.append(t)
    return out


def recover_expired_verifying_attempts(
    store: KapiStore,
    goal_id: str,
    *,
    now_ts: float | None = None,
    max_infra_retries: int = 3,
) -> list[dict[str, Any]]:
    """Bounded CAS recovery for expired receipt-less ``verifying`` zombie attempts in host-native mode.

    Never drops a persisted Oracle receipt (receipt-bearing zombies are handled by reconcile Fault Point 3).
    """
    now = now_ts if now_ts is not None else time.time()
    recovered: list[dict[str, Any]] = []
    goal = store.get_goal(goal_id)
    repo_root = Path(goal["repo_root"])
    for att in store.list_attempts(goal_id):
        if att.get("status") != "verifying":
            continue
        if att.get("oracle_receipt") is not None:
            continue
        if float(att.get("lease_expires_at") or 0.0) > now:
            continue
        aid = att["attempt_id"]
        prior_reclaims = store.count_verifying_reclaims(goal_id, aid)
        next_count = prior_reclaims + 1
        if next_count >= max_infra_retries:
            failed = store.fail_exhausted_verification(
                aid, reason="verifying_timeout_exhausted", now_ts=now
            )
            if failed is not None and failed.get("status") == "failed":
                if att.get("worktree_path") and not store.is_worktree_locked(aid):
                    _daemon._cleanup_worktree(repo_root, Path(att["worktree_path"]), att.get("attempt_branch"))
                recovered.append({"attempt_id": aid, "action": "failed_verifying_timeout_exhausted"})
            continue
        if not store.reclaim_expired_verification(aid, now_ts=now):
            continue
        with store._tx() as conn:
            store._append_event(
                conn,
                goal_id,
                "attempt.verifying_reclaimed",
                {"attempt_id": aid, "task_id": att["task_id"], "reclaim_count": next_count},
            )
        recovered.append({"attempt_id": aid, "action": "reclaimed_to_committed", "reclaim_count": next_count})
    return recovered


def extract_remediation_guidance(store: KapiStore, goal_id: str) -> dict[str, Any] | None:
    """Return structured remediation guidance for an unremediated rejected final/review attempt."""
    events = store.list_events(goal_id)
    remediated_aids = {
        str((ev.get("payload") or {}).get("source_attempt_id") or "")
        for ev in events
        if ev.get("kind") == "remediation.added"
    }
    tasks_by_id = {t["task_id"]: t for t in store.list_tasks(goal_id)}
    rejected = None
    for a in reversed(store.list_attempts(goal_id)):
        if a["attempt_id"] in remediated_aids:
            continue
        if a.get("status") not in ("rejected", "failed"):
            continue
        task = tasks_by_id.get(a.get("task_id"), {})
        if task.get("status") == "obsolete":
            continue
        is_review_rej = (
            (a.get("evidence_review") or {}).get("status") == "reject"
            or a.get("rejection_reason") == "readonly_review_blocking_findings"
        )
        if is_review_rej or task.get("kind") == "final":
            rejected = a
            break
    if rejected is None:
        return None
    proj = _digest.format_evidence_review_projection(rejected.get("evidence_review"))
    rem_count = sum(1 for ev in events if ev.get("kind") == "remediation.added")
    aid = rejected["attempt_id"]
    summary = (proj or {}).get("reason") or str(rejected.get("rejection_reason") or "")
    return {
        "source_attempt_id": aid,
        "task_id": rejected.get("task_id"),
        "rejection_reason": rejected.get("rejection_reason"),
        "summary": summary,
        "blocking_findings": (proj or {}).get("blocking_findings") or [],
        "remediation_count": rem_count,
        "remediation_command": (
            f"kapi task add-remediation --goal-id {goal_id} --from-attempt {aid} "
            f"--subject '<fix summary>' --description '<exact fix plan>'"
        ),
    }


def list_ready_tasks(
    store: KapiStore,
    goal_id: str,
    *,
    max_count: int | None = None,
) -> dict[str, Any]:
    """Return DAG-ready tasks respecting max_concurrency and disjoint write_scopes."""
    goal = store.get_goal(goal_id)
    if goal.get("contract"):
        contracts.validate_contract(goal["contract"])
        if goal["contract"].get("allow_kapi_source_edits"):
            contracts.assert_external_kapi_install(goal["repo_root"])

    ready = store.list_ready_tasks(goal_id)
    inflight_code = _active_inflight_code_tasks(store, goal_id)
    cap = int(max_count) if max_count is not None else max(1, int(goal.get("max_concurrency") or 1))
    selectable, blocked_ready = _mq.explain_parallel_selection(
        ready, inflight_code, max_concurrency=cap
    )
    final_ready = (not inflight_code) and store.is_final_pending(goal_id)
    if final_ready and selectable:
        for t in selectable:
            if t.get("kind", "code") != "final":
                blocked_ready.append({
                    "task_id": t["task_id"],
                    "task_key": t.get("task_key") or t.get("item_key"),
                    "subject": t["subject"],
                    "reason": "final_acceptance_takes_priority",
                })
        selectable = []
    now = time.time()
    stale_verifying = [
        {
            "attempt_id": a["attempt_id"],
            "task_id": a["task_id"],
            "has_receipt": a.get("oracle_receipt") is not None,
            "lease_expired_sec": round(now - float(a.get("lease_expires_at") or 0.0), 1),
        }
        for a in store.list_attempts(goal_id)
        if a.get("status") == "verifying" and float(a.get("lease_expires_at") or 0.0) <= now
    ]
    out: dict[str, Any] = {
        "ok": True,
        "goal_id": goal_id,
        "phase": goal["phase"],
        "revision": goal["revision"],
        "max_concurrency": int(goal.get("max_concurrency") or 1),
        "optimistic_wildcards": True,
        "inflight_count": len(inflight_code),
        "ready_count": len(ready),
        "selectable_tasks": [
            {
                "task_id": t["task_id"],
                "task_key": t.get("task_key") or t.get("item_key"),
                "subject": t["subject"],
                "kind": t.get("kind", "code"),
                "write_scopes": t.get("write_scopes") or (goal.get("contract") or {}).get("write_scopes") or ["."],
                "generator_profile": t.get("generator_profile") or goal["generator_profile"],
            }
            for t in selectable
        ],
        "blocked_ready_tasks": blocked_ready,
        "stale_verifying_attempts": stale_verifying,
    }
    if stale_verifying:
        out["recover_command"] = f"kapi daemon reconcile --goal-id {goal_id}"
    rem = extract_remediation_guidance(store, goal_id)
    if not final_ready and rem is not None and goal["phase"] in ("needs_human", "active", "paused") and not selectable:
        out["remediation_guidance"] = rem
    if final_ready:
        out["ready_for_final"] = True
        out["next_action"] = "run_final"
        out["finalize_command"] = f"kapi task finalize --goal-id {goal_id}"
    open_advs = [
        a for a in store.list_advisories(goal_id, open_only=True)
        if a.get("severity") in ("warning", "critical")
    ]
    if open_advs:
        out["advisories"] = open_advs
    return out


def finalize_goal(
    store: KapiStore,
    goal_id: str,
    *,
    profiles: dict[str, _router.ModelProfile] | None = None,
    oracle_fn: Callable[..., _oracle.OracleReceipt] = _oracle.run_oracle,
    dispatch_fn: Callable[..., _router.ExecutionResult] = _router.dispatch_profile,
) -> dict[str, Any]:
    """Run final clean-checkout Oracle + cross-vendor review for a host-native goal (final_only)."""
    goal = store.get_goal(goal_id)
    if not store.is_final_pending(goal_id):
        rem = extract_remediation_guidance(store, goal_id)
        return {
            "ok": False,
            "goal_id": goal_id,
            "phase": goal["phase"],
            "blocked_code": goal.get("blocked_code"),
            "revision": goal["revision"],
            "error": "not_ready_for_final",
            **({"remediation_guidance": rem} if rem is not None else {}),
        }
    res = _daemon.run_tick(
        store,
        goal_id,
        profiles=profiles,
        oracle_fn=oracle_fn,
        dispatch_fn=dispatch_fn,
        replan_fn=None,
        max_replans=0,
        final_only=True,
    )
    goal = store.get_goal(goal_id)
    out: dict[str, Any] = {
        "ok": goal["phase"] == "verified",
        "goal_id": goal_id,
        "phase": goal["phase"],
        "blocked_code": goal.get("blocked_code"),
        "revision": goal["revision"],
        "daemon_result": res,
    }
    if goal["phase"] != "verified":
        rem = extract_remediation_guidance(store, goal_id)
        if rem is not None:
            out["remediation_guidance"] = rem
    return out


def _resolve_worker_and_verifier(
    goal: dict[str, Any],
    task: dict[str, Any],
    *,
    worker_profile: str | None = None,
    profiles: dict[str, _router.ModelProfile] | None = None,
) -> tuple[_router.ModelProfile, _router.ModelProfile]:
    repo_root = Path(goal["repo_root"])
    eff_profiles = profiles if profiles is not None else _router.load_goal_profiles(repo_root)
    bpol = str(goal.get("budget_policy") or "hard")
    if bpol not in ("soft", "observe"):
        raise ValueError(
            "host_native subagent checkout cannot enforce hard provider limits; "
            "explicitly authorize --budget-policy observe or --budget-policy soft on the goal"
        )
    gen_name = (worker_profile or task.get("generator_profile") or goal["generator_profile"]).strip()
    gen_p = _router.resolve_profile(gen_name, eff_profiles)
    ver_p = _router.resolve_profile(goal["verifier_profile"], eff_profiles)
    _router.assert_cross_vendor(gen_p.name, ver_p.name, eff_profiles)
    issue = _router.profile_issue(gen_p, "worker")
    if issue:
        raise ValueError(f"worker profile {gen_p.name!r} invalid: {issue}")
    if not _router.profile_allowed_for_budget_policy(gen_p, bpol):
        raise ValueError(
            f"worker profile {gen_p.name!r} is incompatible with budget_policy={bpol!r}"
        )
    # Prevent silent worker substitution when a goal/task profile_hash is sealed
    task_sealed_hash = task.get("generator_profile_hash")
    goal_sealed_hash = goal.get("profile_hash")
    if task_sealed_hash and not _router.profile_matches_fingerprint(gen_p, task_sealed_hash):
        raise ValueError(
            f"worker profile {gen_p.name!r} does not match task sealed generator_profile_hash"
        )
    if not task_sealed_hash and goal_sealed_hash and not _router.profile_matches_fingerprint(gen_p, goal_sealed_hash):
        raise ValueError(
            f"worker profile {gen_p.name!r} does not match goal sealed profile_hash; "
            "use `kapi goal set-worker` to authorize switching workers"
        )
    return gen_p, ver_p


def checkout_task(
    store: KapiStore,
    goal_id: str,
    *,
    task_id: str | None = None,
    caller_host: str = "cli",
    worker_profile: str | None = None,
    lease_sec: float = 1800.0,
    profiles: dict[str, _router.ModelProfile] | None = None,
    worktree_base: Path | None = None,
) -> dict[str, Any]:
    """Atomically claim a ready task, prepare an isolated worktree + scratch_dir, and emit subagent prompt."""
    goal = store.get_goal(goal_id)
    if goal["phase"] != "active":
        raise ConflictError(f"goal {goal_id} is not active (phase={goal['phase']})")
    recover_expired_verifying_attempts(store, goal_id)
    if goal.get("wait_kind"):
        raise ConflictError(f"goal {goal_id} is in wait state ({goal['wait_kind']})")
    if task_id is not None and store.has_blocking_approval(goal_id, task_id=task_id):
        raise ConflictError(f"goal {goal_id} has pending human approvals for task {task_id}")
    if task_id is None and store.has_blocking_approval(goal_id):
        if not [t for t in store.list_ready_tasks(goal_id) if not store.has_blocking_approval(goal_id, task_id=t["task_id"])]:
            raise ConflictError(f"goal {goal_id} has pending human approvals")

    if goal.get("contract"):
        contracts.validate_contract(goal["contract"])
        if goal["contract"].get("allow_kapi_source_edits"):
            contracts.assert_external_kapi_install(goal["repo_root"])

    ready = store.list_ready_tasks(goal_id)
    if not ready:
        raise ConflictError(f"no ready tasks available for goal {goal_id}")

    inflight_code = _active_inflight_code_tasks(store, goal_id)
    max_conc = max(1, int(goal.get("max_concurrency") or 1))

    if task_id:
        ready_matches = [t for t in ready if t["task_id"] == task_id]
        if not ready_matches:
            raise ConflictError(f"task {task_id} is not ready in goal {goal_id}")
        target_task = ready_matches[0]
        # When a specific task_id is requested, validate concurrency & write_scopes against
        # ACTUAL inflight tasks (not other idle pending tasks).
        if not _mq.select_parallel_ready_tasks([target_task], inflight_code, max_concurrency=max_conc):
            raise ConflictError(
                f"task {task_id} cannot run concurrently with active attempts (overlapping write_scopes or max_concurrency={max_conc})"
            )
        task = target_task
    else:
        selectable = _mq.select_parallel_ready_tasks(ready, inflight_code, max_concurrency=max_conc)
        if not selectable:
            raise ConflictError(
                f"concurrency cap ({max_conc}) or overlapping write_scopes blocks checkout for goal {goal_id}"
            )
        task = selectable[0]

    gen_p, _ver_p = _resolve_worker_and_verifier(
        goal, task, worker_profile=worker_profile, profiles=profiles
    )
    repo_root = Path(goal["repo_root"])
    base_sha = _daemon._ensure_goal_branch(repo_root, goal["base_branch"], goal["goal_branch"])
    est_usd = _router.estimate_max_reservation_usd(gen_p)
    gen_ident = _router.canonical_profile_identity(gen_p)
    prof_hash = _router.profile_fingerprint(gen_p)

    # Enforce sealed profile hash whenever the goal/task carries one (never bypassed by --worker)
    exp_hash = (
        _router.effective_sealed_profile_hash(
            gen_p, task.get("generator_profile_hash"), goal.get("profile_hash")
        )
        if (task.get("generator_profile_hash") or goal.get("profile_hash"))
        else None
    )
    eff_initial_sec = max(120.0, float(lease_sec))
    eff_deadline_sec = max(eff_initial_sec * 2.0, eff_initial_sec + 600.0)
    att = store.reserve_attempt(
        goal_id=goal_id,
        task_id=task["task_id"],
        provider=gen_p.name,
        model=gen_p.model,
        estimated_max_usd=est_usd,
        lease_ttl_sec=eff_deadline_sec,
        initial_lease_sec=eff_initial_sec,
        base_commit=base_sha,
        generator_vendor=gen_ident,
        expected_revision=int(goal["revision"]),
        expected_profile_hash=exp_hash,
    )
    aid = att["attempt_id"]
    lease_token = att["lease_token"]

    wt_path: Path | None = None
    attempt_branch: str | None = None
    scratch_dir: Path | None = None
    try:
        wt_path, attempt_branch, wt_base = _daemon._create_attempt_worktree(
            repo_root,
            goal_id,
            aid,
            goal["goal_branch"],
            worktree_base=worktree_base,
        )
        ok_wt, why_wt = _daemon._verify_isolated_worktree_gitdir(
            repo_root, wt_path, expected_branch=attempt_branch
        )
        if not ok_wt:
            raise RuntimeError(f"worktree_gitdir_invalid:{why_wt}")
        if goal.get("contract"):
            contracts.expose_snapshot(goal["contract"], wt_path)
        scratch_dir = Path(tempfile.mkdtemp(prefix=f"kapi-host-scratch-{aid}-")).resolve()
        _write_scratch_sidecar(store.db_path, aid, scratch_dir)

        with store._tx() as conn:
            cur = conn.execute(
                """
                UPDATE attempts
                SET external_kind = 'host_native',
                    profile_hash = ?,
                    worktree_path = ?,
                    attempt_branch = ?,
                    base_commit = ?
                WHERE attempt_id = ? AND lease_token = ? AND status = 'reserved'
                """,
                (prof_hash, str(wt_path), attempt_branch, wt_base, aid, lease_token),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"lost attempt reservation before start: {aid}")
        store.mark_attempt_running(aid, lease_token)
    except Exception as exc:
        if scratch_dir is not None:
            _daemon._destroy_scratch_dir(scratch_dir)
        _destroy_tracked_scratch(store.db_path, aid, require_tracked=False)
        if wt_path is not None:
            _daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)
        try:
            store.fail_attempt(
                attempt_id=aid,
                reason=f"host_checkout_setup_failed:{type(exc).__name__}",
                actual_usd=0.0,
                usage_source="pre_dispatch_abort",
                consume_retry=False,
            )
        except Exception:
            pass
        raise

    falsified = store.list_evidence(goal_id, kind="falsified_route")
    prior = [a for a in store.list_task_attempts(task["task_id"]) if a["attempt_id"] != aid]
    base_prompt = _daemon._build_worker_prompt(
        goal, task, falsified, prior_attempts=prior, adapter="cli", scratch_dir=scratch_dir,
        constraints_tail=_daemon._load_constraints_tail(store, goal_id),
    )
    subagent_prompt = (
        f"{base_prompt}\n"
        "## Host-Native Subagent Workspace Instructions\n"
        f"- Your isolated Git worktree is: `{wt_path}` (branch `{attempt_branch}`).\n"
        "- Perform ALL code edits and tests strictly inside this worktree (and temporary probes in `$KAPI_SCRATCH_DIR`).\n"
        "- Do NOT edit the main workspace checkout or modify `.kapi-spec/` or any protected paths.\n"
        "- When finished, leave clean committed or unstaged edits inside this worktree and report back to the coordinator; "
        "the coordinator will run `kapi task submit` for independent Oracle + cross-vendor verification.\n"
    )

    allowed_scopes = task.get("write_scopes") or (goal.get("contract") or {}).get("write_scopes") or ["."]
    submit_cmd = (
        f"kapi task submit --goal-id {shlex.quote(goal_id)} "
        f"--attempt-id {shlex.quote(aid)} --lease-token {shlex.quote(lease_token)}"
    )
    abort_cmd = (
        f"kapi task abort --goal-id {shlex.quote(goal_id)} "
        f"--attempt-id {shlex.quote(aid)} --lease-token {shlex.quote(lease_token)} --reason <reason>"
    )
    return {
        "ok": True,
        "mode": "host_native",
        "host": caller_host,
        "goal_id": goal_id,
        "goal_revision": int(goal["revision"]),
        "task_id": task["task_id"],
        "task_key": task.get("task_key"),
        "subject": task["subject"],
        "attempt_id": aid,
        "lease_token": lease_token,
        "worker_profile": gen_p.name,
        "worker_vendor": gen_ident,
        "base_commit": wt_base,
        "attempt_branch": attempt_branch,
        "worktree_path": str(wt_path),
        "scratch_dir": str(scratch_dir),
        "allowed_write_scopes": list(allowed_scopes),
        "protected_paths": list(goal.get("protected_paths") or []),
        "subagent_prompt": subagent_prompt,
        "submit_command": submit_cmd,
        "abort_command": abort_cmd,
    }


def heartbeat_attempt(
    store: KapiStore,
    goal_id: str,
    attempt_id: str,
    lease_token: str,
    *,
    lease_sec: float = 1800.0,
    reclaim: bool = True,
) -> dict[str, Any]:
    """Renew an active host-native attempt lease (reclaiming ONLY when the lease actually expired)."""
    from . import lease_policy as _lease_policy

    att = store.get_attempt(attempt_id)
    if att["goal_id"] != goal_id or att.get("external_kind") != "host_native":
        raise ConflictError(f"attempt {attempt_id} is not a host_native attempt for goal {goal_id}")
    wt = Path(att["worktree_path"]) if att.get("worktree_path") else None
    digest = _lease_policy.compute_worktree_content_digest(
        wt, att.get("base_commit"), attempt_id=att["attempt_id"]
    )
    if not digest:
        raise ConflictError(f"worktree_progress_unavailable: {attempt_id}")
    now_ts = time.time()
    eff_extend = max(60.0, float(lease_sec))
    cur_exp = float(att.get("lease_expires_at") or 0.0)
    if now_ts + eff_extend <= cur_exp + 1.0:
        eff_extend = (cur_exp - now_ts) + 60.0
    reclaimed = False
    try:
        renewed = store.renew_lease(
            attempt_id,
            lease_token,
            extend_sec=eff_extend,
            progress_digest=digest,
        )
    except ConflictError as exc:
        if not reclaim or not str(exc).startswith("lease_expired:"):
            raise
        renewed = store.reclaim_host_native_lease(
            attempt_id,
            lease_token,
            extend_sec=eff_extend,
            require_expired=True,
        )
        reclaimed = True
    return {
        "ok": True,
        "attempt_id": attempt_id,
        "renewed": bool(renewed),
        "reclaimed": reclaimed,
        "lease_expires_at": renewed.get("lease_expires_at") if isinstance(renewed, dict) else None,
        "progress_digest": digest,
    }


def submit_attempt(
    store: KapiStore,
    goal_id: str,
    attempt_id: str,
    lease_token: str,
    *,
    oracle_fn: Callable[..., _oracle.OracleReceipt] = _oracle.run_oracle,
    profiles: dict[str, _router.ModelProfile] | None = None,
    dispatch_fn: Callable[..., _router.ExecutionResult] = _router.dispatch_profile,
    notify_config: Any | None = None,
    auto_reclaim: bool = True,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    actual_usd: float | None = None,
) -> dict[str, Any]:
    """Seal, independently verify (Oracle + cross-vendor review), and promote a host-native subagent attempt."""
    goal = store.get_goal(goal_id)
    repo_root = Path(goal["repo_root"])
    if (goal.get("contract") or {}).get("allow_kapi_source_edits"):
        contracts.assert_external_kapi_install(repo_root)

    att = store.get_attempt(attempt_id)
    if att["goal_id"] != goal_id or att.get("external_kind") != "host_native":
        raise ConflictError(f"attempt {attempt_id} is not a host_native attempt for goal {goal_id}")

    wt_path = Path(att["worktree_path"]) if att.get("worktree_path") else None
    attempt_branch = att.get("attempt_branch")

    # 1. Verify active lease ownership INSIDE goal git lock BEFORE touching scratch or DB,
    #    losslessly reclaiming a locally expired host_native checkout when lease_token & goal_revision
    #    still match and no pending approvals/phase changes intervened!
    with _daemon._goal_git_lock(store, goal_id):
        fresh_att = store.get_attempt(attempt_id)
        if not store.dispatch_owned(attempt_id, lease_token):
            reclaimed_ok = False
            if auto_reclaim and wt_path is not None and wt_path.is_dir():
                try:
                    store.reclaim_host_native_lease(attempt_id, lease_token, extend_sec=1800.0)
                    reclaimed_ok = store.dispatch_owned(attempt_id, lease_token)
                except ConflictError:
                    reclaimed_ok = False
            if not reclaimed_ok:
                raise ConflictError(f"attempt lease expired or revoked for {attempt_id}")
        if not _destroy_tracked_scratch(store.db_path, attempt_id, require_tracked=True):
            archived_patch = _archive_rejected_patch(
                store.db_path,
                goal_id,
                attempt_id,
                wt_path,
                base_commit=fresh_att.get("base_commit"),
                reason="scratch_cleanup_failed",
            )
            store.fail_attempt(
                attempt_id=attempt_id,
                reason="scratch_cleanup_failed",
                actual_usd=fresh_att["reserved_usd"],
                usage_source="reserved",
            )
            _daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)
            failed_att = {
                **fresh_att,
                "status": "failed",
                "rejection_reason": "scratch_cleanup_failed",
            }
            return {
                "ok": False,
                "goal_id": goal_id,
                "attempt_id": attempt_id,
                "action": "worker_failed",
                "rejection_reason": "scratch_cleanup_failed",
                "archived_patch": archived_patch,
                "report_summary": format_bounded_report_summary(failed_att, archived_patch=archived_patch),
            }
        try:
            _external._seal_external(
                store,
                store.get_goal(goal_id),
                fresh_att,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                actual_usd=actual_usd,
            )
        except ValueError as exc:
            reason = str(exc) or "host_seal_rejected"
            archived_patch = _archive_rejected_patch(
                store.db_path,
                goal_id,
                attempt_id,
                wt_path,
                base_commit=fresh_att.get("base_commit"),
                reason=reason,
            )
            store.fail_attempt(
                attempt_id=attempt_id,
                reason=reason,
                actual_usd=fresh_att["reserved_usd"],
                usage_source="reserved",
            )
            _daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)
            failed_att = {
                **fresh_att,
                "status": "failed",
                "rejection_reason": reason,
            }
            return {
                "ok": False,
                "goal_id": goal_id,
                "attempt_id": attempt_id,
                "action": "worker_failed",
                "rejection_reason": reason,
                "archived_patch": archived_patch,
                "report_summary": format_bounded_report_summary(failed_att, archived_patch=archived_patch),
            }

    # 3. Verify & promote via battle-tested serial Merge Queue (handles rebase on sibling advance,
    #    independent detached Oracle, Kapi-Test-Refactor adjudication, cross-vendor readonly review,
    #    and atomic ff-only CAS promote!)
    committed_att = store.get_attempt(attempt_id)
    task = store.get_task(committed_att["task_id"])
    final_att, _done = _mq.verify_and_promote_rebased_candidate(
        store=store,
        goal=store.get_goal(goal_id),
        attempt=committed_att,
        task=task,
        oracle_fn=oracle_fn,
        promote_fn=_daemon._promote_and_finalize,
        profiles=profiles,
        dispatch_fn=dispatch_fn,
    )

    archived_patch: str | None = None
    if final_att["status"] in ("rejected", "failed", "timed_out"):
        archived_patch = _archive_rejected_patch(
            store.db_path,
            goal_id,
            attempt_id,
            wt_path,
            base_commit=committed_att.get("base_commit"),
            candidate_commit=final_att.get("candidate_commit") or committed_att.get("candidate_commit"),
            reason=str(final_att.get("rejection_reason") or final_att["status"]),
        )
    if final_att["status"] in ("verified", "rejected", "failed", "timed_out"):
        _daemon._cleanup_worktree(repo_root, wt_path, attempt_branch)

    if notify_config is not None:
        try:
            from . import notifications as _notifications

            if notify_config.has_channels():
                _notifications.drain_outbox(
                    store,
                    notify_config,
                    selective=bool(getattr(notify_config, "selective_interruption", True)),
                )
        except Exception:
            pass

    updated_goal = store.get_goal(goal_id)
    if updated_goal["phase"] in ("verified", "aborted"):
        try:
            from . import gc as _gc

            _gc.retire_goal_resources(store, goal_id, reason=f"goal_{updated_goal['phase']}")
        except Exception:
            pass
    ready_info = list_ready_tasks(store, goal_id)
    action = (
        "goal_verified"
        if updated_goal["phase"] == "verified"
        else ("promoted" if final_att["status"] == "verified" else final_att["status"])
    )
    bounded_receipt = _bound_oracle_receipt_copy(final_att.get("oracle_receipt"))
    review_projection = _digest.format_evidence_review_projection(final_att.get("evidence_review"))
    report_summary = format_bounded_report_summary(final_att, archived_patch=archived_patch)
    if ready_info.get("ready_for_final"):
        out_next_action = "run_final"
        finalize_cmd = ready_info.get("finalize_command")
    else:
        out_next_action = None
        finalize_cmd = None
    return {
        "ok": final_att["status"] == "verified",
        "goal_id": goal_id,
        "goal_phase": updated_goal["phase"],
        "goal_revision": updated_goal["revision"],
        "task_id": task["task_id"],
        "attempt_id": attempt_id,
        "attempt_status": final_att["status"],
        "action": action,
        "candidate_commit": final_att.get("candidate_commit"),
        "rejection_reason": final_att.get("rejection_reason"),
        "evidence_review": review_projection or None,
        "remediation_guidance": (
            extract_remediation_guidance(store, goal_id)
            if final_att["status"] in ("rejected", "failed")
            else None
        ),
        "archived_patch": archived_patch,
        "report_summary": report_summary,
        "oracle_receipt": bounded_receipt,
        "next_ready_tasks": ready_info["selectable_tasks"],
        "blocked_ready_tasks": ready_info["blocked_ready_tasks"],
        **({"ready_for_final": True, "next_action": out_next_action, "finalize_command": finalize_cmd} if out_next_action else {}),
    }


def abort_attempt(
    store: KapiStore,
    goal_id: str,
    attempt_id: str,
    lease_token: str,
    *,
    reason: str = "host_subagent_aborted",
    force_expired: bool = True,
) -> dict[str, Any]:
    """Cleanly abort an active or locally expired host-native attempt, archiving WIP & releasing task."""
    goal = store.get_goal(goal_id)
    repo_root = Path(goal["repo_root"])
    att = store.get_attempt(attempt_id)
    if att["goal_id"] != goal_id or att.get("external_kind") != "host_native":
        raise ConflictError(f"attempt {attempt_id} is not a host_native attempt for goal {goal_id}")
    archived_patch: str | None = None
    with _daemon._goal_git_lock(store, goal_id):
        fresh = store.get_attempt(attempt_id)
        fresh_goal = store.get_goal(goal_id)
        fresh_task = store.get_task(fresh["task_id"])
        owned = store.dispatch_owned(attempt_id, lease_token)
        task_owned = (
            fresh_task["status"] == "in_progress"
            and fresh_task.get("owner_attempt_id") == attempt_id
        )
        expired_matching = (
            force_expired
            and fresh.get("external_kind") == "host_native"
            and fresh.get("status") in ("reserved", "running")
            and fresh.get("lease_token") == lease_token
            and fresh_goal["phase"] == "active"
            and fresh_goal.get("wait_id") is None
            and int(fresh_goal["revision"]) == int(fresh["goal_revision"])
            and not store.has_blocking_approval(goal_id, task_id=fresh["task_id"])
            and task_owned
        )
        if not (owned and task_owned) and not expired_matching:
            raise ConflictError(f"attempt lease expired or not owned for {attempt_id}")
        if store.is_worktree_locked(attempt_id):
            raise ConflictError(f"worktree is locked for {attempt_id}")
        wt_path = Path(fresh["worktree_path"]) if fresh.get("worktree_path") else None
        archived_patch = _archive_rejected_patch(
            store.db_path,
            goal_id,
            attempt_id,
            wt_path,
            base_commit=fresh.get("base_commit"),
            reason=(reason or "host_subagent_aborted")[:300],
        )
        _destroy_tracked_scratch(store.db_path, attempt_id, require_tracked=False)
        sent_running = fresh.get("status") == "running"
        store.fail_attempt(
            attempt_id=attempt_id,
            reason=(reason or "host_subagent_aborted")[:300],
            actual_usd=None if sent_running else 0.0,
            usage_source="reserved",
            consume_retry=False,
        )
        _daemon._cleanup_worktree(repo_root, wt_path, fresh.get("attempt_branch"))
    return {
        "ok": True,
        "goal_id": goal_id,
        "attempt_id": attempt_id,
        "action": "aborted",
        "aborted": True,
        "archived_patch": archived_patch,
        "reason": reason,
    }
