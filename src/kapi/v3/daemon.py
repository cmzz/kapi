"""Crash-recoverable autonomous outer loop & Zero-Token Waiter for Kapi 3.0.

Decouples long-running multi-day/multi-week goal execution from any interactive
chat session. Handles:
1. 3-point startup crash reconciliation (post-dispatch lease expiry,
   post-commit/pre-receipt idempotency, post-oracle/pre-promotion atomicity).
2. Zero-Token Waiter (pure-Python polling of external commands/conditions).
3. Isolated per-attempt git worktrees + ff-merge promotion into ``goal_branch``
   (never touching ``main`` without explicit human sign-off).
4. Hard USD budget enforcement + cross-vendor isolation + Oracle verification.
"""

from __future__ import annotations

import fcntl
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from .. import _legacy
from . import cli_events, contracts, policy, learning
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple

_GOAL_THREAD_LOCKS: dict[str, threading.Lock] = {}
_GOAL_THREAD_LOCKS_GUARD = threading.Lock()
_MEM_PENDING_VIOLATIONS: dict[tuple[int, str], list[dict[str, Any]]] = {}


def self_evolution_hot_path_enabled() -> bool:
    """Return True ONLY when KAPI_ENABLE_SELF_EVOLUTION is explicitly opted in."""
    return os.environ.get("KAPI_ENABLE_SELF_EVOLUTION", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _should_drain_learning_hot_path(store: KapiStore, repo_root: str | None = None) -> bool:
    """Return True when self-evolution hot-path is opted in OR an active skill use awaits settlement."""
    if self_evolution_hot_path_enabled():
        return True
    connect = getattr(store, "_connect", None)
    if not callable(connect):
        return False
    try:
        conn = connect()
        try:
            tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='learn_uses'"
            ).fetchone()
            if tbl is None:
                return False
            if repo_root:
                proj = str(Path(repo_root).resolve())
                row = conn.execute(
                    "SELECT 1 FROM learn_uses WHERE project = ? AND outcome = 'unknown' LIMIT 1",
                    (proj,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM learn_uses WHERE outcome = 'unknown' LIMIT 1"
                ).fetchone()
            return row is not None
        finally:
            conn.close()
    except Exception:
        return False


def _finite_nonneg_usd(val: Any, fallback: float) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        if math.isfinite(f) and f >= 0:
            return f
    fb = float(fallback)
    return fb if (math.isfinite(fb) and fb >= 0) else 0.0


def _is_measured_nonneg_usd(val: Any) -> bool:
    return (
        val is not None
        and not isinstance(val, bool)
        and isinstance(val, (int, float))
        and math.isfinite(float(val))
        and float(val) >= 0.0
    )


class _PendingWorkerBudgetViolation(NamedTuple):
    reason: str
    actual_usd: float | None
    input_tokens: int
    output_tokens: int
    usage_source: str


def _pending_viol_path(store: KapiStore, goal_id: str) -> Path | None:
    if str(store.db_path) == ":memory:":
        return None
    return store.db_path.parent / f".{goal_id}.pending_violations.jsonl"


def _spool_pending_violation(store: KapiStore, goal_id: str, record: dict[str, Any]) -> None:
    """Durably record an unsettled budget violation under the per-goal lock before any commit/dispatch."""
    p = _pending_viol_path(store, goal_id)
    if p is None:
        with _GOAL_THREAD_LOCKS_GUARD:
            _MEM_PENDING_VIOLATIONS.setdefault((id(store), goal_id), []).append(record)
        return
    with _goal_git_lock(store, goal_id):
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            with _GOAL_THREAD_LOCKS_GUARD:
                _MEM_PENDING_VIOLATIONS.setdefault((id(store), goal_id), []).append(record)


def _replay_pending_violations(store: KapiStore, goal_id: str) -> tuple[bool, list[dict[str, Any]]]:
    """Replay any spooled budget violations into SQLite under the per-goal lock (fail-closed on I/O/parse error)."""
    p = _pending_viol_path(store, goal_id)
    mem_key = (id(store), goal_id)
    lock_ctx = _goal_git_lock(store, goal_id) if p is not None else None

    def _run() -> tuple[bool, list[dict[str, Any]]]:
        records: list[dict[str, Any]] = []
        raw_bad_lines: list[str] = []
        had_io_or_parse_error = False
        file_existed = False
        if p is not None:
            try:
                text = p.read_text(encoding="utf-8")
                file_existed = True
            except FileNotFoundError:
                text = ""
            except (OSError, UnicodeDecodeError):
                return False, []
            for line in cli_events.split_jsonl_lines(text):
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        records.append(obj)
                    else:
                        had_io_or_parse_error = True
                        raw_bad_lines.append(s)
                except (ValueError, RecursionError):
                    had_io_or_parse_error = True
                    raw_bad_lines.append(s)
        with _GOAL_THREAD_LOCKS_GUARD:
            if mem_key in _MEM_PENDING_VIOLATIONS:
                records.extend(_MEM_PENDING_VIOLATIONS.pop(mem_key))
        if not records and not had_io_or_parse_error:
            return True, []
        remaining: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        for rec in records:
            try:
                kind = rec.get("kind")
                if kind == "worker":
                    att_id = rec.get("attempt_id")
                    reason = rec.get("reason")
                    act_u = rec.get("actual_usd")
                    raw_ae = rec.get("actual_estimated")
                    raw_us = rec.get("usage_source")
                    act_estimated = raw_ae is True
                    has_measured_provenance = (
                        raw_ae is False
                        and isinstance(raw_us, str)
                        and raw_us.strip().lower() not in ("", "reserved", "estimated", "unknown", "unmeasured")
                    )
                    act_ok = (act_estimated and act_u is None) or _is_measured_nonneg_usd(act_u)
                    if (
                        not isinstance(att_id, str)
                        or not att_id.strip()
                        or not isinstance(reason, str)
                        or not reason.strip()
                        or not act_ok
                    ):
                        had_io_or_parse_error = True
                        remaining.append(rec)
                        continue
                    att_chk = store.get_attempt(att_id)
                    if att_chk.get("goal_id") != goal_id:
                        had_io_or_parse_error = True
                        remaining.append(rec)
                        continue
                    store.fail_attempt(
                        attempt_id=att_id,
                        reason=reason,
                        actual_usd=None if act_estimated else float(act_u),
                        budget_violation=True,
                        input_tokens=int(rec.get("input_tokens") or 0),
                        output_tokens=int(rec.get("output_tokens") or 0),
                        usage_source=raw_us.strip() if has_measured_provenance else "reserved",
                    )
                    actions.append({"attempt_id": att_id, "reconciled": "replayed_worker_budget_violation"})
                elif kind == "auxiliary":
                    res_id = rec.get("reservation_id")
                    prov = rec.get("provider")
                    mod = rec.get("model")
                    day = rec.get("reserve_utc_day")
                    res_usd = rec.get("reserved_usd")
                    act_u = rec.get("actual_usd")
                    raw_ae = rec.get("actual_estimated")
                    raw_us = rec.get("usage_source")
                    act_estimated = raw_ae is True
                    has_measured_provenance = (
                        raw_ae is False
                        and isinstance(raw_us, str)
                        and raw_us.strip().lower() not in ("", "reserved", "estimated", "unknown", "unmeasured")
                    )
                    act_ok = (act_estimated and act_u is None) or _is_measured_nonneg_usd(act_u)
                    if (
                        not isinstance(res_id, str)
                        or not res_id.strip()
                        or not isinstance(prov, str)
                        or not prov.strip()
                        or not isinstance(mod, str)
                        or not mod.strip()
                        or not isinstance(day, str)
                        or not day.strip()
                        or not isinstance(res_usd, (int, float))
                        or isinstance(res_usd, bool)
                        or not math.isfinite(float(res_usd))
                        or float(res_usd) < 0
                        or not act_ok
                    ):
                        had_io_or_parse_error = True
                        remaining.append(rec)
                        continue
                    if not store.has_auxiliary_reservation_entry(goal_id, res_id):
                        had_io_or_parse_error = True
                        remaining.append(rec)
                        continue
                    store.settle_auxiliary_budget(
                        goal_id=goal_id,
                        provider=prov,
                        model=mod,
                        reserved_usd=float(res_usd),
                        reserve_utc_day=day,
                        actual_usd=None if act_estimated else float(act_u),
                        reservation_id=res_id,
                        note=str(rec.get("note") or "auxiliary"),
                        budget_violation=True,
                        usage_source=raw_us.strip() if has_measured_provenance else "reserved",
                    )
                    actions.append({"reservation_id": res_id, "reconciled": "replayed_auxiliary_budget_violation"})
                else:
                    had_io_or_parse_error = True
                    remaining.append(rec)
            except Exception:
                remaining.append(rec)
        if remaining or had_io_or_parse_error:
            if p is not None:
                out_lines = [json.dumps(r, ensure_ascii=True) for r in remaining] + raw_bad_lines
                tmp_p = p.with_suffix(".jsonl.tmp")
                try:
                    with tmp_p.open("w", encoding="utf-8") as fh:
                        fh.write("\n".join(out_lines) + "\n")
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp_p, p)
                except OSError:
                    with _GOAL_THREAD_LOCKS_GUARD:
                        _MEM_PENDING_VIOLATIONS.setdefault(mem_key, []).extend(remaining)
            else:
                with _GOAL_THREAD_LOCKS_GUARD:
                    _MEM_PENDING_VIOLATIONS.setdefault(mem_key, []).extend(remaining)
            return False, actions
        if p is not None and file_existed:
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return False, actions
        return True, actions

    if lock_ctx is not None:
        with lock_ctx:
            return _run()
    return _run()


@contextmanager
def _goal_git_lock(store: KapiStore, goal_id: str) -> Iterator[None]:
    """Serialize Git ref promotion/compensation + SQLite finalize per goal (thread + process)."""
    lock_key = f"{store.db_path}:{goal_id}"
    with _GOAL_THREAD_LOCKS_GUARD:
        tlock = _GOAL_THREAD_LOCKS.setdefault(lock_key, threading.Lock())
    with tlock:
        lock_file = store.db_path.parent / f".{goal_id}.git.lock"
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        with lock_file.open("a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

from . import oracle as _oracle
from . import router as _router
from .store import (
    BudgetExceededError,
    CapabilityCommitRejectedError,
    ConflictError,
    KapiStore,
    NotFoundError,
    compute_receipt_fingerprint as _compute_receipt_fingerprint,
    review_matches_receipt as _review_matches_receipt,
    tail_utf8_bytes as _tail_utf8_bytes,
)


def _git(args: list[str], cwd: Path, *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/var/empty"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        errors="replace",
        env=env,
        timeout=timeout,
        check=False,
    )


def _git_hermetic_worktree(
    args: list[str], cwd: Path, *, timeout: int = 30, index_file: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git against a worker worktree with hooks, fsmonitor, GPG, and user/system filter configs disabled."""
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
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(index_file)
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


def _verify_isolated_worktree_gitdir(
    repo_root: Path, wt_path: Path, expected_branch: str | None = None
) -> tuple[bool, str]:
    """Pure-Python integrity check on ``wt_path/.git`` before running any host git command in ``wt_path``.

    Blocks workers that replace ``wt_path/.git`` with a symlink, directory, or ``gitdir: <repo_root>/.git``
    pointer to trick host candidate sealing into mutating the main repository checkout.
    """
    dot_git = wt_path / ".git"
    if dot_git.is_symlink():
        return False, "dot_git_symlink_forbidden"
    if not dot_git.is_file():
        return False, "dot_git_not_regular_file"
    try:
        raw_text = dot_git.read_text(encoding="utf-8", errors="strict").strip()
    except (OSError, UnicodeDecodeError):
        return False, "dot_git_unreadable"
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if len(lines) != 1 or not lines[0].startswith("gitdir:"):
        return False, "dot_git_malformed_gitdir"
    raw_target = lines[0][len("gitdir:") :].strip()
    if not raw_target:
        return False, "dot_git_empty_target"
    target_path = Path(raw_target)
    if not target_path.is_absolute():
        target_path = wt_path / target_path
    try:
        resolved_gitdir = target_path.resolve()
    except OSError:
        return False, "dot_git_unresolvable"

    common_proc = _git(["rev-parse", "--git-common-dir"], repo_root)
    if common_proc.returncode == 0 and common_proc.stdout.strip():
        raw_common = Path(common_proc.stdout.strip())
        common_git_dir = (raw_common if raw_common.is_absolute() else (repo_root / raw_common)).resolve()
    else:
        common_git_dir = (repo_root.resolve() / ".git").resolve()
    expected_worktrees_root = (common_git_dir / "worktrees").resolve()
    if resolved_gitdir.parent != expected_worktrees_root or not resolved_gitdir.is_dir():
        return False, "dot_git_outside_repo_worktrees"

    head_file = resolved_gitdir / "HEAD"
    if head_file.is_symlink() or not head_file.is_file():
        return False, "worktree_head_invalid"
    if expected_branch:
        try:
            head_content = head_file.read_text(encoding="utf-8", errors="strict").strip()
        except (OSError, UnicodeDecodeError):
            return False, "worktree_head_unreadable"
        if head_content != f"ref: refs/heads/{expected_branch}":
            return False, "worktree_head_branch_mismatch"
    return True, "ok"


def _goal_preserves_inflight_candidates(goal: dict[str, Any]) -> bool:
    """Return True when a paused/escalated goal must preserve paid committed/verifying candidates."""
    if goal["phase"] in ("paused", "paused_budget") or goal.get("wait_kind") == "daily":
        return True
    if goal["phase"] == "needs_human" and goal.get("blocked_code") in (
        "verifier_review_unavailable",
        "verifier_review_config_error",
    ):
        return True
    return False


def _escalate_reviewer_block(
    store: KapiStore,
    goal_id: str,
    *,
    blocked_code: str,
    blocked_message: str,
    approval_title: str,
    details: dict[str, Any],
) -> None:
    try:
        cur_g = store.get_goal(goal_id)
        if cur_g["phase"] == "active":
            store.pause_with_approval(
                goal_id=goal_id,
                expected_revision=int(cur_g["revision"]),
                phase="needs_human",
                blocked_code=blocked_code,
                blocked_message=blocked_message,
                approval_kind="blocked_escalation",
                approval_title=approval_title,
                details=details,
            )
    except ConflictError:
        pass


def _git_head(cwd: Path) -> str | None:
    proc = _git(["rev-parse", "HEAD"], cwd)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _has_real_tree_diff(cwd: Path, base_sha: str, cand_sha: str) -> bool | None:
    """Return True if trees differ, False if confirmed equal/empty, or None on transient git lookup failure."""
    if not base_sha or not cand_sha or cand_sha == base_sha or cand_sha == "no-git-commit":
        return False
    t_base = _git(["rev-parse", f"{base_sha}^{{tree}}"], cwd)
    t_cand = _git(["rev-parse", f"{cand_sha}^{{tree}}"], cwd)
    if t_base.returncode != 0 or t_cand.returncode != 0:
        return None
    return t_base.stdout.strip() != t_cand.stdout.strip()


def _seal_uncommitted_worktree_candidate(
    repo_root: Path,
    exec_cwd: Path,
    attempt_branch: str | None,
    attempt_id: str,
    *,
    protected_paths: list[str] | None = None,
    protected_hashes: dict[str, str] | None = None,
    allow_kapi_source_edits: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """Hermetically seal uncommitted worktree edits left by sandboxed external CLIs.

    Returns ``(sealed_commit_sha_or_none, tamper_error_or_none, transient_git_error_or_none)``.
    Distinguishes confirmed absence of uncommitted edits ``(None, None, None)`` from Git execution
    failures ``(None, None, 'candidate_seal_git_error:...')`` so candidates are never silently discarded.
    """
    wt_ok, wt_err = _verify_isolated_worktree_gitdir(repo_root, exec_cwd, attempt_branch)
    if not wt_ok:
        return None, f"worktree_gitdir_tampered:{wt_err}", None

    try:
        st_proc = _git_hermetic_worktree(["status", "--porcelain", "-uall"], exec_cwd)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, None, f"candidate_seal_git_error:status:{exc}"
    if st_proc.returncode != 0:
        return None, None, f"candidate_seal_git_error:status_rc={st_proc.returncode}"
    dirty_lines = [ln for ln in (st_proc.stdout or "").splitlines() if ln.strip()]
    if not dirty_lines:
        return None, None, None

    # Extract dirty relative paths to detect kernel self-modification or .gitattributes driver injection pre-commit
    dirty_paths: list[str] = []
    for raw_ln in dirty_lines:
        entry = raw_ln[3:].strip() if len(raw_ln) > 3 else raw_ln.strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip()
        dirty_paths.append(entry.strip('"'))

    if allow_kapi_source_edits:
        try:
            contracts.assert_external_kapi_install(repo_root)
        except ValueError as exc:
            return None, f"oracle_tampering:{exc}", None

    pre_violations = _oracle.verify_protected_hashes(
        exec_cwd,
        protected_hashes or {},
        protected_paths=protected_paths,
        changed_files=dirty_paths,
        allow_kapi_source_edits=allow_kapi_source_edits,
    )
    if pre_violations:
        return None, f"oracle_tampering:{';'.join(pre_violations[:3])}", None

    for rel_p in dirty_paths:
        if Path(rel_p).name == ".gitattributes":
            attr_file = exec_cwd / rel_p
            if attr_file.is_file():
                try:
                    attr_txt = attr_file.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    return None, "gitattributes_unreadable", None
                if re.search(r"\b(filter|diff|merge|textconv)\s*=", attr_txt):
                    return None, "gitattributes_driver_injection_forbidden", None

    try:
        add_proc = _git_hermetic_worktree(["add", "-A"], exec_cwd)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, None, f"candidate_seal_git_error:add:{exc}"
    if add_proc.returncode != 0:
        return None, None, f"candidate_seal_git_error:add_rc={add_proc.returncode}"

    try:
        cached_diff = _git_hermetic_worktree(["diff", "--cached", "--no-ext-diff", "--quiet"], exec_cwd)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, None, f"candidate_seal_git_error:diff:{exc}"
    if cached_diff.returncode == 0:
        return None, None, None
    if cached_diff.returncode != 1:
        return None, None, f"candidate_seal_git_error:diff_rc={cached_diff.returncode}"

    try:
        commit_proc = _git_hermetic_worktree(
            [
                "-c",
                "user.name=KapiDaemon",
                "-c",
                "user.email=kapi@local",
                "commit",
                "--no-verify",
                "-q",
                "-m",
                f"kapi-candidate({attempt_id})",
            ],
            exec_cwd,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, None, f"candidate_seal_git_error:commit:{exc}"
    if commit_proc.returncode != 0:
        return None, None, f"candidate_seal_git_error:commit_rc={commit_proc.returncode}"

    try:
        head_proc = _git_hermetic_worktree(["rev-parse", "HEAD"], exec_cwd)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, None, f"candidate_seal_git_error:rev_parse:{exc}"
    sealed = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
    if not sealed:
        return None, None, "candidate_seal_git_error:rev_parse_empty"
    return sealed, None, None


def _ensure_goal_branch(repo_root: Path, base_branch: str, goal_branch: str) -> str:
    """Ensure ``goal_branch`` exists without touching the user's current checkout."""
    chk = _git(["rev-parse", "--verify", f"refs/heads/{goal_branch}"], repo_root)
    if chk.returncode == 0:
        return chk.stdout.strip()
    base = _git(["rev-parse", "--verify", base_branch], repo_root)
    if base.returncode != 0:
        base = _git(["rev-parse", "HEAD"], repo_root)
    if base.returncode != 0:
        raise RuntimeError(f"cannot resolve base commit in {repo_root}")
    sha = base.stdout.strip()
    mk = _git(["branch", goal_branch, sha], repo_root)
    if mk.returncode != 0:
        raise RuntimeError(f"failed to create goal branch {goal_branch}: {mk.stderr}")
    return sha


def _create_attempt_worktree(
    repo_root: Path,
    goal_id: str,
    attempt_id: str,
    goal_branch: str,
    worktree_base: Path | None = None,
) -> tuple[Path, str, str]:
    base_dir = worktree_base or (_legacy.home_dir() / "v3-worktrees")
    wt_path = base_dir / goal_id / attempt_id
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    attempt_branch = f"kapi-v3-att/{goal_id}/{attempt_id}"
    base_sha = _git(["rev-parse", goal_branch], repo_root).stdout.strip()
    proc = _git(
        ["worktree", "add", "-B", attempt_branch, str(wt_path), goal_branch],
        repo_root,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {proc.stderr or proc.stdout}")
    actual_sha = _git_head(wt_path) or base_sha
    return wt_path, attempt_branch, actual_sha


def _cleanup_worktree(
    repo_root: Path, wt_path: Path | None, attempt_branch: str | None = None
) -> None:
    if wt_path is not None and wt_path.exists():
        _git(["worktree", "remove", "--force", str(wt_path)], repo_root)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
            _git(["worktree", "prune"], repo_root)
    if attempt_branch:
        _git(["branch", "-D", attempt_branch], repo_root)


def _destroy_scratch_dir(path: Path) -> bool:
    """Recursively chmod u+rwx and remove a scratch directory; returns True iff completely gone."""
    if path.is_symlink():
        # Never traverse or chmod through a symlink root; unlink the symlink itself.
        try:
            path.unlink()
        except OSError:
            pass
        return not path.exists() and not path.is_symlink()
    if not path.exists():
        return True
    try:
        # Only chmod directories (never files!) so POSIX unlink succeeds on read-only dirs
        # without ever mutating mode bits on hard-linked files outside scratch.
        for dirpath, _dirnames, _filenames in os.walk(path, topdown=True, followlinks=False):
            try:
                os.chmod(dirpath, 0o700)
            except OSError:
                pass
        shutil.rmtree(path, ignore_errors=False)
    except OSError:
        pass
    return not path.exists() and not path.is_symlink()


def _maybe_adjudicate_test_tampering(
    *,
    store: KapiStore,
    goal: dict[str, Any],
    task: dict[str, Any],
    attempt: dict[str, Any],
    verify_token: str,
    repo_root: Path,
    base_commit: str | None,
    candidate_commit: str,
    receipt: _oracle.OracleReceipt,
    oracle_fn: Callable[..., _oracle.OracleReceipt],
    profiles: dict[str, _router.ModelProfile] | None = None,
) -> tuple[str, _oracle.OracleReceipt, dict[str, Any] | None]:
    """Cross-vendor semantic adjudication for declared `Kapi-Test-Refactor:` test refactors.

    Shared by `run_tick`, `reconcile_goal`, and `merge_queue_v3`.
    Returns `(outcome, final_receipt, adjudication_meta)`:
      - `"unchanged"`: no declaration or rejected -> keep original `test_tampering_detected` receipt
      - `"upheld"`: cross-vendor Verifier explicitly returned raw_verdict == "approve" AND re-ran Oracle passed/evaluated
      - `"defer"`: budget exceeded or auxiliary reservation contention -> caller should defer without burning task retries
    """
    if (
        receipt.passed
        or receipt.rejection_reason != "test_tampering_detected"
        or not candidate_commit
        or candidate_commit == "no-git-commit"
        or not base_commit
        or not receipt.test_tampering_candidates
    ):
        return "unchanged", receipt, None

    # Inspect ALL commits in base_commit..candidate_commit (supports multi-commit candidates!)
    msg_proc = _git(["log", "--format=%B", f"{base_commit}..{candidate_commit}"], repo_root)
    commit_msgs = msg_proc.stdout if msg_proc.returncode == 0 else ""
    trailer_lines = [
        ln.split(":", 1)[1].strip()
        for ln in commit_msgs.splitlines()
        if ln.strip().lower().startswith("kapi-test-refactor:")
    ]
    refactor_decl = " ".join(x for x in trailer_lines if x).strip()
    if not refactor_decl:
        return "unchanged", receipt, None

    from . import readonly_review as _ro_adj

    goal_id = goal["goal_id"]
    aid = attempt["attempt_id"]
    try:
        eff_profiles = profiles if profiles is not None else _router.load_goal_profiles(repo_root)
        gen_name = (task.get("generator_profile") or goal["generator_profile"]).strip()
        gen_p = _router.resolve_profile(gen_name, eff_profiles)
        ver_p = _router.resolve_profile(goal["verifier_profile"], eff_profiles)
    except Exception:
        return "unchanged", receipt, None

    if _role_changed(goal, "reviewer", ver_p):
        return "unchanged", receipt, None
    persisted_gen_ident = str(attempt.get("generator_vendor") or "").strip()
    if persisted_gen_ident and _router.identities_conflict(persisted_gen_ident, ver_p):
        return "unchanged", receipt, None
    adj_eligible, adj_use_ro = _ro_adj.is_reviewer_eligible(goal, ver_p)
    if not (adj_eligible and adj_use_ro):
        return "unchanged", receipt, None

    adj_est = _router.estimate_max_reservation_usd(ver_p)
    try:
        adj_resv = store.reserve_auxiliary_budget(
            goal_id=goal_id,
            provider=ver_p.name,
            model=ver_p.model,
            estimated_max_usd=adj_est,
            note=f"test_tampering_adjudication:{aid}",
            expected_revision=int(attempt["goal_revision"]),
            require_dispatch_mark=True,
        )
    except BudgetExceededError:
        if verify_token:
            store.handle_budget_block(
                goal_id=goal_id,
                expected_revision=int(attempt["goal_revision"]),
                estimated_needed_usd=adj_est,
                action_key=f"adjudicate:{aid}",
                verify_attempt=(aid, verify_token),
            )
        return "defer", receipt, None
    except ConflictError:
        return "defer", receipt, None

    did_dispatch = False
    adj_res: _ro_adj.ReadonlyReviewResult | None = None
    try:
        if not store.is_auxiliary_reservation_active(
            goal_id,
            adj_resv["reservation_id"],
            expected_revision=int(attempt["goal_revision"]),
            mark_dispatched=True,
            verify_attempt=(aid, verify_token),
        ):
            return "defer", receipt, None
        did_dispatch = True
        adj_res = _ro_adj.adjudicate_test_tampering(
            repo_root=repo_root,
            base_sha=base_commit,
            candidate_sha=candidate_commit,
            tampering_candidates=list(receipt.test_tampering_candidates),
            refactor_declaration=refactor_decl,
            verifier_profile=ver_p,
            generator_profile=gen_p,
            generator_identities=[persisted_gen_ident] if persisted_gen_ident else None,
        )
    except Exception:
        adj_res = None
    finally:
        settled_ok = store.settle_auxiliary_budget(
            goal_id=goal_id,
            provider=ver_p.name,
            model=ver_p.model,
            reserved_usd=adj_resv["reserved_usd"],
            reserve_utc_day=adj_resv["utc_day"],
            actual_usd=None if did_dispatch else 0.0,
            reservation_id=adj_resv["reservation_id"],
            usage_source="reserved" if did_dispatch else "pre_dispatch_abort",
            note=f"test_tampering_adjudication:{aid}",
        )
    if not settled_ok:
        return "defer", receipt, None

    # Re-verify goal revision & verification lease ownership after settlement BEFORE
    # writing evidence or running a second Oracle pass (guards against expired/reclaimed leases).
    fresh_goal = store.get_goal(goal_id)
    fresh_att = store.get_attempt(aid)
    if (
        fresh_goal.get("phase") != "active"
        or int(fresh_goal.get("revision") or 0) != int(attempt["goal_revision"])
        or fresh_att.get("status") != "verifying"
        or fresh_att.get("lease_token") != verify_token
        or float(fresh_att.get("lease_expires_at") or 0.0) <= time.time()
    ):
        return "defer", receipt, None

    if adj_res is None:
        return "unchanged", receipt, None

    # Require explicit RAW approval (never accept empty raw_verdict or fallback to filtered verdict!)
    explicit_raw_ok = adj_res.raw_verdict == "approve"
    upheld = bool(
        explicit_raw_ok
        and adj_res.verdict == "approve"
        and not adj_res.blocking
        and not adj_res.escalation_findings
        and not adj_res.mutated_repos
    )
    meta = {
        "verdict": "upheld" if upheld else "rejected",
        "raw_verdict": adj_res.raw_verdict,
        "verifier_profile": adj_res.verifier_profile,
        "verifier_vendor": adj_res.verifier_vendor,
        "summary": adj_res.summary,
        "refactor_declaration": refactor_decl[:400],
        "flagged_candidates": list(receipt.test_tampering_candidates),
    }
    store.add_evidence(
        goal_id=goal_id,
        task_id=task["task_id"],
        attempt_id=aid,
        kind="review_finding",
        summary=f"Test refactor adjudication: {meta['verdict']} by {ver_p.name}",
        commit_sha=candidate_commit,
        payload=meta,
    )
    if not upheld:
        return "unchanged", receipt, meta

    rerun_receipt = _run_oracle_on_clean_commit(
        goal=goal,
        task=task,
        repo_root=repo_root,
        candidate_commit=candidate_commit,
        oracle_cmd=goal["oracle_cmd"],
        oracle_version=goal["oracle_version"],
        protected_paths=goal["protected_paths"],
        protected_hashes=goal["protected_hashes"],
        base_commit=base_commit,
        oracle_fn=oracle_fn,
        holdout_dir=goal.get("holdout_dir") or None,
        holdout_hashes=goal.get("holdout_hashes") if goal.get("holdout_dir") else None,
        check_test_tampering=False,
    )
    return "upheld", rerun_receipt, meta


def _run_oracle_on_clean_commit(
    *,
    repo_root: Path,
    candidate_commit: str,
    oracle_cmd: str,
    oracle_version: str,
    protected_paths: list[str],
    protected_hashes: dict[str, str],
    base_commit: str | None,
    oracle_fn: Callable[..., _oracle.OracleReceipt],
    holdout_dir: str | Path | None = None,
    holdout_hashes: dict[str, str] | None = None,
    goal: dict | None = None,
    task: dict | None = None,
    check_test_tampering: bool = True,
) -> _oracle.OracleReceipt:
    """Create a clean detached checkout of ``candidate_commit`` for isolated Oracle verification."""
    if goal and goal.get("contract") and task:
        try:
            _check_changed_paths(repo_root, goal, task, base_commit, candidate_commit)
        except ValueError as exc:
            return _oracle.OracleReceipt(False, 95, None, 0, oracle_cmd, oracle_version,
                                         rejection_reason=str(exc))
    with tempfile.TemporaryDirectory(prefix="kapi-verify-") as tmpdir:
        verify_wt = Path(tmpdir) / "checkout"
        add = _git(["worktree", "add", "--detach", str(verify_wt), candidate_commit], repo_root)
        if add.returncode != 0:
            return _oracle.OracleReceipt(
                passed=False,
                exit_code=94,
                metric_value=None,
                duration_ms=0,
                oracle_cmd=oracle_cmd,
                oracle_version=oracle_version,
                rejection_reason=f"verify_checkout_failed:{add.stderr.strip()}",
            )
        try:
            oracle_kwargs: dict[str, Any] = {
                "worktree": verify_wt,
                "oracle_cmd": oracle_cmd,
                "oracle_version": oracle_version,
                "protected_paths": protected_paths,
                "protected_hashes": protected_hashes,
                "base_commit": base_commit,
            }
            if holdout_dir:
                oracle_kwargs["holdout_dir"] = holdout_dir
                if holdout_hashes is not None:
                    oracle_kwargs["holdout_hashes"] = holdout_hashes
            if goal and goal.get("contract"):
                scope = ("final" if task["kind"] == "final" else "stage") if task else "baseline"
                oracle_kwargs.update(contract=goal["contract"],scope=scope,candidate_commit=candidate_commit,
                                     scenario_ids=task["scenario_ids"] if task else [])
            if not check_test_tampering:
                oracle_kwargs["check_test_tampering"] = False
            return oracle_fn(**oracle_kwargs)
        finally:
            _git(["worktree", "remove", "--force", str(verify_wt)], repo_root)


def _would_improve(goal: dict[str, Any], metric_value: float | None) -> bool:
    best = goal.get("best_metric")
    if best is None and goal.get("baseline"):
        best = goal["baseline"]["metric_value"]
    target = goal.get("target_metric")
    direction = goal.get("metric_direction", "higher")
    if metric_value is None:
        return best is None and target is None
    if not math.isfinite(metric_value):
        return False
    if best is None:
        return True
    return (metric_value > float(best)) if direction == "higher" else (metric_value < float(best))


def _would_accept(goal: dict[str, Any], metric_value: float | None) -> bool:
    """True if a passed attempt either strictly improves OR is a non-regressing step (refactor/scaffolding)."""
    if _would_improve(goal, metric_value):
        return True
    best = goal.get("best_metric")
    if best is None and goal.get("baseline"):
        best = goal["baseline"]["metric_value"]
    if metric_value is None or best is None or not math.isfinite(metric_value):
        return False
    return float(metric_value) == float(best)


def _promote_to_goal_branch_status(
    repo_root: Path,
    goal_branch: str,
    candidate_commit: str,
    *,
    expected_old_sha: str | None = None,
) -> str:
    """Atomically advance ``goal_branch`` ref via CAS.

    Returns:
      - ``"promoted"``: ref is now at ``candidate_commit``
      - ``"diverged"``: true non-fast-forward or branch moved to another commit
      - ``"transient_error"``: ref-lock or unreadable ref (caller should retry, not reject)
    """
    if goal_branch in ("main", "master"):
        raise ValueError(f"refusing to promote directly to protected branch {goal_branch!r}")
    if expected_old_sha is not None:
        old_sha = expected_old_sha
        cur_proc = _git(["rev-parse", "--verify", f"refs/heads/{goal_branch}"], repo_root)
        if cur_proc.returncode != 0:
            return "transient_error"
        if cur_proc.stdout.strip() == candidate_commit:
            return "promoted"
    else:
        old_proc = _git(["rev-parse", "--verify", f"refs/heads/{goal_branch}"], repo_root)
        if old_proc.returncode != 0:
            return "transient_error"
        old_sha = old_proc.stdout.strip()
    if old_sha == candidate_commit:
        return "promoted"
    is_anc = _git(["merge-base", "--is-ancestor", old_sha, candidate_commit], repo_root)
    if is_anc.returncode == 1:
        return "diverged"
    if is_anc.returncode != 0:
        return "transient_error"
    upd = _git(["update-ref", f"refs/heads/{goal_branch}", candidate_commit, old_sha], repo_root)
    if upd.returncode == 0:
        return "promoted"
    post_proc = _git(["rev-parse", "--verify", f"refs/heads/{goal_branch}"], repo_root)
    if post_proc.returncode != 0:
        return "transient_error"
    post_sha = post_proc.stdout.strip()
    if post_sha == candidate_commit:
        return "promoted"
    if post_sha == old_sha:
        # Ref did not move — transient lock failure, not a branch divergence
        return "transient_error"
    return "diverged"


def _promote_to_goal_branch(
    repo_root: Path,
    goal_branch: str,
    candidate_commit: str,
    *,
    expected_old_sha: str | None = None,
) -> bool:
    return (
        _promote_to_goal_branch_status(
            repo_root, goal_branch, candidate_commit, expected_old_sha=expected_old_sha
        )
        == "promoted"
    )


def _compensate_rejected_git_promote(
    *,
    repo_root: Path,
    goal_branch: str,
    old_sha: str,
    cand_sha: str,
) -> tuple[bool, bool]:
    """Idempotently roll back ``goal_branch`` from ``cand_sha`` -> ``old_sha`` via CAS.

    Returns ``(synced_ok, rolled_back)``. Never clears ``promote_old_sha`` on rejected
    attempts so even an arbitrarily delayed zombie process that executes A->C after
    lease expiry will still be rolled back on the next reconcile.
    """
    if old_sha == cand_sha:
        return True, False
    cur = _git(["rev-parse", "--verify", f"refs/heads/{goal_branch}"], repo_root)
    if cur.returncode == 0 and cur.stdout.strip() != cand_sha:
        return True, False
    rb = _git(["update-ref", f"refs/heads/{goal_branch}", old_sha, cand_sha], repo_root)
    if rb.returncode == 0:
        return True, True
    cur2 = _git(["rev-parse", "--verify", f"refs/heads/{goal_branch}"], repo_root)
    if cur2.returncode == 0 and cur2.stdout.strip() != cand_sha:
        return True, False
    return False, False


def wait_until(
    condition_fn: Callable[[], bool],
    *,
    timeout_sec: float = 3600.0,
    poll_interval_sec: float = 5.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Zero-Token Waiter: poll an external condition with 0 LLM calls until True or timeout."""
    deadline = time.monotonic() + float(timeout_sec)
    while True:
        if condition_fn():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        sleep_fn(min(float(poll_interval_sec), remaining))


def _reconcile_goal_branch_locked(
    store: KapiStore,
    repo_root: Path,
    goal: dict[str, Any],
    *,
    skip_attempt_id: str | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Must be called while holding ``_goal_git_lock``.

    1. Finalize any ``verifying`` attempt that already recorded ``promote_old_sha``
       (crashed between Git CAS and SQLite finalize) before evaluating newer attempts.
    2. Compensate all ``rejected`` attempts with ``promote_old_sha`` (skipping authoritative best).
    3. Verify/sync ``goal_branch`` to authoritative ``best_checkpoint``.

    Returns ``(branch_clean, actions)``. If ``branch_clean`` is False (e.g., transient ref lock),
    callers MUST NOT evaluate or reject other valid candidates yet; retry on next tick.
    """
    goal_id = goal["goal_id"]
    gbranch = goal["goal_branch"]
    actions: list[dict[str, Any]] = []

    # 1. Resolve any verifying attempt that already initiated Git CAS before a crash
    # (Skip while paused_budget so already-paid approved candidates await human budget approval.)
    for att in store.list_attempts(goal_id):
        if _goal_preserves_inflight_candidates(goal):
            break
        aid = att["attempt_id"]
        if aid == skip_attempt_id:
            continue
        if att["status"] == "verifying" and att.get("promote_old_sha") and att.get("oracle_receipt") is not None:
            rec = att["oracle_receipt"]
            cand_sha = att.get("candidate_commit") or ""
            raw_m = rec.get("metric_value")
            m_val = float(raw_m) if raw_m is not None else None
            # Check evidence-review eligibility BEFORE advancing Git CAS so unreviewed commits never bounce on goal_branch
            rev_mode_p1 = str(goal.get("verifier_review_mode") or "off").strip().lower()
            has_valid_rev_p1 = _review_matches_receipt(att.get("evidence_review"), cand_sha, rec) or _review_matches_receipt(
                rec.get("evidence_review"), cand_sha, rec
            )
            if (rec.get("passed") is True) and rev_mode_p1 in ("always", "milestone") and not has_valid_rev_p1:
                rec_probe_p1 = _oracle.OracleReceipt(
                    passed=True,
                    exit_code=int(rec.get("exit_code") or 0),
                    metric_value=m_val,
                    duration_ms=0,
                    oracle_cmd=str(rec.get("oracle_cmd") or goal["oracle_cmd"]),
                    oracle_version=str(rec.get("oracle_version") or goal["oracle_version"]),
                )
                if rev_mode_p1 == "always" or _should_run_evidence_review(store, goal, att["task_id"], rec_probe_p1):
                    if att.get("promote_old_sha") and cand_sha:
                        comp_ok, _ = _compensate_rejected_git_promote(
                            repo_root=repo_root,
                            goal_branch=gbranch,
                            old_sha=att["promote_old_sha"],
                            cand_sha=cand_sha,
                        )
                        if not comp_ok:
                            return False, actions
                        store.clear_promote_intent(aid, allow_verifying=True)
                    actions.append({"attempt_id": aid, "reconciled": "deferred_pending_git_cas_for_milestone_review"})
                    continue
            # Re-verify whether Git CAS succeeded, hit transient lock, or truly diverged
            override_rej = None
            if rec.get("passed") is True and cand_sha and cand_sha != "no-git-commit":
                trow = store.get_task(att["task_id"])
                base_ref = att.get("base_commit") or att.get("promote_old_sha")
                diff_chk = (
                    _has_real_tree_diff(repo_root, base_ref, cand_sha)
                    if (trow.get("kind", "code") == "code" and not att.get("no_change") and base_ref)
                    else True
                )
                if diff_chk is None:
                    return False, actions
                try:
                    _check_changed_paths(repo_root, goal, trow, base_ref, cand_sha)
                except ValueError as exc:
                    override_rej = str(exc)
                if override_rej:
                    pass
                elif diff_chk is False:
                    override_rej = "no_code_diff_produced"
                else:
                    st = _promote_to_goal_branch_status(
                        repo_root, gbranch, cand_sha, expected_old_sha=att["promote_old_sha"]
                    )
                    if st == "transient_error":
                        return False, actions
                    if st == "diverged":
                        override_rej = "git_cas_promote_failed"
            try:
                fin = store.finalize_attempt_verification(
                    attempt_id=aid,
                    passed=(rec.get("passed") is True),
                    metric_value=m_val,
                    oracle_version=str(rec.get("oracle_version") or goal["oracle_version"]),
                    receipt=rec,
                    rejection_reason=rec.get("rejection_reason"),
                    override_reject_reason=override_rej,
                )
            except ConflictError as exc:
                if "milestone_evidence_review_required" not in str(exc):
                    raise
                if att.get("promote_old_sha") and cand_sha:
                    comp_ok, _ = _compensate_rejected_git_promote(
                        repo_root=repo_root,
                        goal_branch=gbranch,
                        old_sha=att["promote_old_sha"],
                        cand_sha=cand_sha,
                    )
                    if not comp_ok:
                        return False, actions
                    store.clear_promote_intent(aid, allow_verifying=True)
                actions.append({"attempt_id": aid, "reconciled": "deferred_pending_git_cas_for_milestone_review"})
                continue
            if fin.get("status") == "verified":
                store.clear_promote_intent(aid)
            if fin["status"] in ("verified", "rejected", "failed", "timed_out") and att.get("worktree_path"):
                if not store.is_worktree_locked(aid) and (
                    att.get("external_kind") != "orca" or fin["status"] == "verified"
                ):
                    _cleanup_worktree(repo_root, Path(att["worktree_path"]), att.get("attempt_branch"))
            actions.append({"attempt_id": aid, "reconciled": "resolved_pending_git_cas", "status": fin["status"]})

    # 2. Compensate all rejected attempts that ever initiated Git CAS
    best_sha = _best_checkpoint_sha(store, goal_id)
    latest_sha = _latest_checkpoint_sha(store, goal_id)
    protected_shas = {s for s in (best_sha, latest_sha) if s}
    for att in store.list_attempts(goal_id):
        if att["status"] == "rejected" and att.get("promote_old_sha") and att.get("candidate_commit"):
            cand_sha = att["candidate_commit"]
            if cand_sha in protected_shas:
                continue
            synced_ok, rolled_back = _compensate_rejected_git_promote(
                repo_root=repo_root,
                goal_branch=gbranch,
                old_sha=att["promote_old_sha"],
                cand_sha=cand_sha,
            )
            if not synced_ok:
                return False, actions
            if rolled_back:
                actions.append(
                    {"attempt_id": att["attempt_id"], "reconciled": "compensated_rejected_git_promote"}
                )

    # 3. Ensure goal_branch matches authoritative working checkpoint (latest verified, or best)
    working_sha = latest_sha or best_sha
    if working_sha:
        branch_head = _git(["rev-parse", "--verify", f"refs/heads/{gbranch}"], repo_root)
        if branch_head.returncode != 0:
            return False, actions
        if branch_head.stdout.strip() != working_sha:
            if not _promote_to_goal_branch(repo_root, gbranch, working_sha):
                return False, actions
            actions.append({"reconciled": "synced_goal_branch_to_working_checkpoint", "commit": working_sha})

    return True, actions


def _resolve_review_verifier(
    goal: dict[str, Any], att: dict[str, Any], profiles: dict[str, _router.ModelProfile] | None
) -> _router.ModelProfile:
    eff_gen = att["provider"] if att.get("provider") not in (None, "", "oracle") else goal["generator_profile"]
    _, ver_prof = _router.assert_cross_vendor(eff_gen, goal["verifier_profile"], profiles=profiles)
    if goal.get("execution_runtime") == "orca" and (
        ver_prof.tier == "cheap" or _router.infer_underlying_vendor(ver_prof) == "xiaomi"
    ):
        raise _router.CrossVendorViolationError(
            f"Verifier profile ({ver_prof.name}) violates Orca cost-tier invariant"
        )
    return ver_prof


def _promote_and_finalize(
    *,
    store: KapiStore,
    repo_root: Path,
    goal_id: str,
    attempt_id: str,
    cand_sha: str,
    passed: bool,
    metric_value: float | None,
    oracle_version: str,
    receipt: dict[str, Any],
    rejection_reason: str | None,
    use_worktree: bool = True,
    override_reject_reason: str | None = None,
    retry_on_base_advance: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Serialized (per-goal flock + thread lock) Git CAS promotion + SQLite finalization."""
    with _goal_git_lock(store, goal_id):
        fresh_goal = store.get_goal(goal_id)
        if use_worktree:
            branch_clean, _ = _reconcile_goal_branch_locked(
                store, repo_root, fresh_goal, skip_attempt_id=attempt_id
            )
            if not branch_clean:
                # Preserve valid receipt/attempt in verifying state for retry on next tick
                return store.get_attempt(attempt_id), False
            fresh_goal = store.get_goal(goal_id)

        fresh_att = store.get_attempt(attempt_id)
        if fresh_att["status"] in ("verified", "rejected"):
            res = dict(fresh_att)
            cps = store.list_checkpoints(goal_id)
            res["promoted"] = any(
                cp.get("attempt_id") == attempt_id and bool(cp.get("promoted")) for cp in cps
            )
            res["task_verified"] = fresh_att["status"] == "verified"
            return res, True
        if _goal_preserves_inflight_candidates(fresh_goal) and fresh_att["status"] in ("committed", "verifying"):
            # Preserve already-paid candidate during paused_budget / verifier_review_unavailable instead of rejecting it
            return fresh_att, False
        gbranch = fresh_goal["goal_branch"]

        can_promote = (
            passed
            and use_worktree
            and bool(cand_sha)
            and cand_sha != "no-git-commit"
            and fresh_goal["phase"] == "active"
            and int(fresh_att["goal_revision"]) == int(fresh_goal["revision"])
            and _would_accept(fresh_goal, metric_value)
        )

        old_sha: str | None = fresh_att.get("promote_old_sha")
        git_promoted = False
        override_rej: str | None = override_reject_reason
        # Honor persisted reviewer verdict BEFORE touching Git CAS:
        # 1. A persisted rejection MUST block Git CAS;
        # 2. A persisted receipt-matching approval MUST NOT be overridden by a stale reclaimed reviewer's rejection.
        persisted_er = fresh_att.get("evidence_review")
        if isinstance(persisted_er, dict) and persisted_er.get("status") == "reject":
            passed = False
            can_promote = False
            rejection_reason = str(persisted_er.get("rejection_reason") or "verifier_rejected")
            if not override_rej:
                override_rej = rejection_reason
        elif _review_matches_receipt(persisted_er, cand_sha, receipt) and override_rej and override_rej.startswith("verifier_"):
            override_rej = None
            passed = True
            rejection_reason = None
        if override_rej:
            passed = False
            can_promote = False
        if passed and use_worktree and cand_sha and cand_sha != "no-git-commit":
            trow = store.get_task(fresh_att["task_id"])
            base_ref = (
                fresh_att.get("base_commit")
                or fresh_att.get("promote_old_sha")
                or _latest_checkpoint_sha(store, goal_id)
            )
            try:
                _check_changed_paths(repo_root, fresh_goal, trow, base_ref, cand_sha)
                if fresh_goal.get("contract") and cand_sha == base_ref:
                    branch = _git(["rev-parse", "--verify", f"refs/heads/{gbranch}"], repo_root)
                    if branch.returncode:
                        return fresh_att, False
                    if branch.stdout.strip() != cand_sha:
                        raise ValueError("acceptance_head_changed")
            except ValueError as exc:
                override_rej = str(exc)
                can_promote = False
            if trow.get("kind", "code") == "code" and not fresh_att.get("no_change"):
                if not base_ref:
                    override_rej = "no_code_diff_produced"
                    can_promote = False
                else:
                    diff_chk = _has_real_tree_diff(repo_root, base_ref, cand_sha)
                    if diff_chk is None:
                        return fresh_att, False
                    if diff_chk is False:
                        override_rej = "no_code_diff_produced"
                        can_promote = False
        # Check transactional evidence-review eligibility BEFORE advancing Git ref so we never leave
        # an unreviewed or receipt-mismatched commit promoted on goal_branch in 'always' or 'milestone' mode.
        rev_mode = str(fresh_goal.get("verifier_review_mode") or "off").strip().lower()
        has_valid_rev = _review_matches_receipt(
            fresh_att.get("evidence_review"), cand_sha, receipt
        ) or _review_matches_receipt(
            receipt.get("evidence_review") if isinstance(receipt, dict) else None, cand_sha, receipt
        )
        if (
            passed
            and rev_mode in ("always", "milestone")
            and not has_valid_rev
            and fresh_goal["phase"] == "active"
            and int(fresh_att["goal_revision"]) == int(fresh_goal["revision"])
        ):
            rec_probe = _oracle.OracleReceipt(
                passed=True,
                exit_code=0,
                metric_value=metric_value,
                duration_ms=0,
                oracle_cmd=fresh_goal["oracle_cmd"],
                oracle_version=oracle_version,
            )
            if rev_mode == "always" or _should_run_evidence_review(store, fresh_goal, fresh_att["task_id"], rec_probe):
                raise ConflictError("milestone_evidence_review_required")

        if can_promote and not (fresh_goal.get("contract") and cand_sha == fresh_att["base_commit"]):
            if not old_sha:
                old_proc = _git(["rev-parse", "--verify", f"refs/heads/{gbranch}"], repo_root)
                if old_proc.returncode != 0:
                    return fresh_att, False
                local_old = old_proc.stdout.strip()
                if not local_old:
                    return fresh_att, False
                if retry_on_base_advance and fresh_att.get("base_commit") and local_old != fresh_att["base_commit"]:
                    raise ConflictError("merge_queue_base_advanced")
                old_sha = store.record_promote_intent(attempt_id, local_old)
            st = _promote_to_goal_branch_status(
                repo_root, gbranch, cand_sha, expected_old_sha=old_sha
            )
            if st == "transient_error":
                # Transient ref lock — preserve valid attempt in verifying for retry
                return fresh_att, False
            git_promoted = st == "promoted"
            if not git_promoted:
                override_rej = "git_cas_promote_failed"

        finalized = store.finalize_attempt_verification(
            attempt_id=attempt_id,
            passed=passed,
            metric_value=metric_value,
            oracle_version=oracle_version,
            receipt=receipt,
            rejection_reason=rejection_reason,
            override_reject_reason=override_rej,
        )

        persisted_old = finalized.get("promote_old_sha") or old_sha
        if finalized.get("status") == "rejected" and persisted_old and cand_sha:
            # Never roll back a commit that is currently the authoritative working or best checkpoint
            protected_shas = {
                s for s in (_best_checkpoint_sha(store, goal_id), _latest_checkpoint_sha(store, goal_id)) if s
            }
            if cand_sha in protected_shas:
                return finalized, True
            comp_ok, _ = _compensate_rejected_git_promote(
                repo_root=repo_root,
                goal_branch=gbranch,
                old_sha=persisted_old,
                cand_sha=cand_sha,
            )
            return finalized, comp_ok
        if finalized.get("status") == "verified" and persisted_old:
            store.clear_promote_intent(attempt_id)

        return finalized, (git_promoted if can_promote else True)


def _best_checkpoint_sha(store: KapiStore, goal_id: str) -> str | None:
    goal = store.get_goal(goal_id)
    best_id = goal.get("best_checkpoint_id")
    if not best_id:
        return None
    for cp in store.list_checkpoints(goal_id):
        if cp["checkpoint_id"] == best_id:
            return cp.get("commit_sha") or None
    return None


def _latest_checkpoint_sha(store: KapiStore, goal_id: str) -> str | None:
    cp = store.get_latest_checkpoint(goal_id)
    if not cp:
        return None
    return cp.get("commit_sha") or None


def reconcile_goal(
    store: KapiStore,
    goal_id: str,
    *,
    now_ts: float | None = None,
    oracle_runner: Callable[..., _oracle.OracleReceipt] = _oracle.run_oracle,
    profiles: dict[str, _router.ModelProfile] | None = None,
    dispatch_fn: Callable[..., _router.ExecutionResult] = _router.dispatch_profile,
    orca_client: Any = None,
) -> dict[str, Any]:
    """3-point crash-recovery reconciler executed on every daemon startup / tick.

    1. Fault Point 3 (``verifying`` with persisted oracle_receipt): atomically
       complete promotion/rejection without re-running Oracle.
    2. Fault Point 2 (``reserved``/``running`` whose worktree already has a new
       commit != base_commit): idempotently transition to ``committed`` without
       re-running worker.
    3. Fault Point 1 (expired ``reserved``/``running`` lease with no new commit):
       release budget reservation, mark ``timed_out``, requeue task.
    4. Unverified ``committed`` attempt: run independent Oracle & finalize.
    """
    now = now_ts if now_ts is not None else time.time()
    goal = store.get_goal(goal_id)
    repo_root = Path(goal["repo_root"])
    if (goal.get("contract") or {}).get("allow_kapi_source_edits"):
        contracts.assert_external_kapi_install(repo_root)
    if profiles is None:
        profiles = _router.load_goal_profiles(repo_root)
    actions: list[dict[str, Any]] = []

    viol_clean, viol_actions = _replay_pending_violations(store, goal_id)
    actions.extend(viol_actions)
    if not viol_clean:
        return {"goal_id": goal_id, "actions": actions, "branch_clean": False}

    reclaimed_aux = store.reclaim_expired_auxiliary_reservations(goal_id, now_ts=now)
    if reclaimed_aux > 0:
        actions.append({"reconciled": "reclaimed_expired_auxiliary_reservations", "count": reclaimed_aux})

    # Re-read authoritative goal phase AFTER pending-violation replay (which may have transitioned to paused_budget)
    goal = store.get_goal(goal_id)

    if goal.get("wait_kind") == "daily":
        if not store.wake_daily(goal_id, goal["wait_id"]):
            return {"goal_id": goal_id, "actions": actions}
        goal = store.get_goal(goal_id)
        actions.append({"reconciled": "daily_budget_rechecked"})

    # Pass 1 (under per-goal lock): resolve pending Git CAS, run all rejected compensations,
    # and sync goal_branch to authoritative best_checkpoint. If branch is not clean (e.g.,
    # transient ref lock), stop immediately without evaluating/rejecting other valid candidates.
    with _goal_git_lock(store, goal_id):
        branch_clean, pass1_actions = _reconcile_goal_branch_locked(store, repo_root, goal)
        actions.extend(pass1_actions)
        if not branch_clean:
            return {"goal_id": goal_id, "actions": actions, "branch_clean": False}

    terminal_transitioned = False

    def _audit_experiences_if_needed() -> None:
        if not self_evolution_hot_path_enabled():
            return
        if actions or terminal_transitioned:
            from . import experience as _exp_rec

            learning.optional(_exp_rec.audit_repo_experiences, store, str(repo_root))

    # Pass 2: process in-flight attempts (Fault Points 3, 2, 1 and committed verification)
    for att in store.list_attempts(goal_id):
        aid = att["attempt_id"]
        status = att["status"]
        if status in ("verified", "rejected", "failed", "timed_out"):
            continue
        goal = store.get_goal(goal_id)

        # Fault Point 3: Oracle already produced a receipt before crash.
        # While paused_budget, preserve already-paid candidates awaiting human budget approval!
        if status == "verifying" and att["oracle_receipt"] is not None:
            if _goal_preserves_inflight_candidates(goal):
                continue
            receipt = att["oracle_receipt"]
            cand_sha = att.get("candidate_commit") or ""
            raw_m = receipt.get("metric_value")
            m_val = float(raw_m) if raw_m is not None else None
            fp3_passed = (receipt.get("passed") is True)
            fp3_rej = receipt.get("rejection_reason")
            try:
                fin, synced = _promote_and_finalize(
                    store=store,
                    repo_root=repo_root,
                    goal_id=goal_id,
                    attempt_id=aid,
                    cand_sha=cand_sha,
                    passed=fp3_passed,
                    metric_value=m_val,
                    oracle_version=str(receipt.get("oracle_version") or goal["oracle_version"]),
                    receipt=receipt,
                    rejection_reason=fp3_rej,
                    use_worktree=True,
                )
            except ConflictError as exc:
                if "milestone_evidence_review_required" not in str(exc):
                    raise
                vtoken_fp3 = store.claim_verifying_review_lease(aid, now_ts=now)
                if vtoken_fp3 is None:
                    actions.append({"attempt_id": aid, "reconciled": "fault_point_3_review_inflight"})
                    continue
                try:
                    ver_prof = _resolve_review_verifier(goal, att, profiles)
                except _router.RouterError as r_exc:
                    store.release_verification_lease(aid, vtoken_fp3)
                    _escalate_reviewer_block(
                        store,
                        goal_id,
                        blocked_code="verifier_review_config_error",
                        blocked_message=f"Verifier configuration error ({r_exc}); paid candidate {cand_sha[:12]} preserved.",
                        approval_title="Verifier configuration invalid — fix verifier profile and resume",
                        details={"attempt_id": aid, "candidate_commit": cand_sha, "error": str(r_exc)},
                    )
                    actions.append({"attempt_id": aid, "reconciled": "fault_point_3_verifier_config_error", "error": str(r_exc)})
                    _audit_experiences_if_needed()
                    return {"goal_id": goal_id, "actions": actions, "branch_clean": False}
                rec_obj = _oracle.OracleReceipt.from_dict(receipt) if goal.get("contract") else _oracle.OracleReceipt(
                    passed=fp3_passed,
                    exit_code=int(receipt.get("exit_code") or 0),
                    metric_value=m_val,
                    duration_ms=int(receipt.get("duration_ms") or 0),
                    oracle_cmd=str(receipt.get("oracle_cmd") or goal["oracle_cmd"]),
                    oracle_version=str(receipt.get("oracle_version") or goal["oracle_version"]),
                    stdout_tail=str(receipt.get("stdout_tail") or ""),
                    stderr_tail=str(receipt.get("stderr_tail") or ""),
                    rejection_reason=fp3_rej,
                )
                rev_status, rev_reason, rev_meta = _run_independent_evidence_review(
                    store=store,
                    goal=goal,
                    ver_profile=ver_prof,
                    attempt=store.get_attempt(aid),
                    cand_sha=cand_sha,
                    receipt=rec_obj,
                    repo_root=repo_root,
                    dispatch_fn=dispatch_fn,
                    verify_token=vtoken_fp3,
                )
                if rev_status == "defer":
                    actions.append({"attempt_id": aid, "reconciled": "fault_point_3_milestone_review_deferred", "reason": rev_reason})
                    _audit_experiences_if_needed()
                    return {"goal_id": goal_id, "actions": actions, "branch_clean": False}
                if rev_status != "stale" and isinstance(receipt, dict):
                    receipt = dict(receipt)
                    receipt["evidence_review"] = rev_meta
                if rev_status == "reject":
                    fp3_passed = False
                    fp3_rej = rev_reason
                fin, synced = _promote_and_finalize(
                    store=store,
                    repo_root=repo_root,
                    goal_id=goal_id,
                    attempt_id=aid,
                    cand_sha=cand_sha,
                    passed=fp3_passed,
                    metric_value=m_val,
                    oracle_version=str(receipt.get("oracle_version") or goal["oracle_version"]),
                    receipt=receipt,
                    rejection_reason=fp3_rej,
                    use_worktree=True,
                    override_reject_reason=fp3_rej if rev_status == "reject" else None,
                )
            if fin["status"] in ("verified", "rejected", "failed", "timed_out"):
                terminal_transitioned = True
                if att.get("external_kind") == "orca":
                    from . import merge_queue_v3 as _mq3, orca_worker as _ow

                    _ow.on_attempt_finalized(store, goal, fin, client=orca_client)
                    _mq3.cleanup_merge_candidate_ref(repo_root, goal_id, aid)
                if att.get("worktree_path") and not store.is_worktree_locked(aid):
                    if att.get("external_kind") != "orca" or fin["status"] == "verified":
                        _cleanup_worktree(repo_root, Path(att["worktree_path"]), att.get("attempt_branch"))
            actions.append({"attempt_id": aid, "reconciled": "fault_point_3_finalized", "status": fin["status"]})
            if not synced:
                _audit_experiences_if_needed()
                return {"goal_id": goal_id, "actions": actions, "branch_clean": False}
            continue

        # Expired verification claim without receipt -> reclaim back to committed
        if status == "verifying" and att["oracle_receipt"] is None and float(att["lease_expires_at"]) <= now:
            if store.reclaim_expired_verification(aid, now_ts=now):
                status = "committed"
                att = store.get_attempt(aid)
                actions.append({"attempt_id": aid, "reconciled": "reclaimed_expired_verification"})

        # Successful worker, transient Git failure. Recover before ordinary lease expiry.
        if status == "running" and att.get("seal_json"):
            if goal["phase"] != "active":
                continue
            with _goal_git_lock(store, goal_id):
                current = store.get_attempt(aid)
                if current["status"] != "running" or not current.get("seal_json"):
                    continue
                tree = Path(current["worktree_path"])
                # Old file-content digests cannot establish an exact Git tree.
                proof = json.loads(current["seal_json"]).get("snapshot")
                observed = _seal_snapshot(repo_root, tree, current["attempt_branch"])
                if (not isinstance(proof, dict) or not observed or observed["tree"] != proof.get("tree")
                        or current["goal_revision"] != goal["revision"]):
                    if tree.is_dir():
                        wt_h = (
                            _git_head(tree)
                            if _verify_isolated_worktree_gitdir(repo_root, tree, current.get("attempt_branch"))[0]
                            else None
                        )
                        learning.optional(
                            learning.verify_dispatch_capability_for_attempt,
                            store,
                            goal["repo_root"],
                            aid,
                            tree,
                            current["base_commit"],
                            candidate_commit=(
                                wt_h if (wt_h and wt_h != current["base_commit"]) else None
                            ),
                        )
                    store.fail_attempt(attempt_id=aid, reason="seal_snapshot_unconfirmed",
                                       actual_usd=current["actual_usd"],outcome_unknown=True)
                    terminal_transitioned = True
                    actions.append({"attempt_id":aid,"reconciled":"seal_snapshot_unconfirmed"})
                    continue
                sealed, invalid, retry = _seal_uncommitted_worktree_candidate(
                    repo_root, tree, current["attempt_branch"], aid,
                    protected_paths=goal["protected_paths"], protected_hashes=goal["protected_hashes"],
                    allow_kapi_source_edits=bool((goal.get("contract") or {}).get("allow_kapi_source_edits")),
                )
                if retry:
                    actions.append({"attempt_id": aid, "reconciled": "seal_retry"})
                    continue
                head = sealed or (None if invalid else _git_head(tree))
                if not head or head == current["base_commit"]:
                    if tree.is_dir():
                        wt_h_inv = (
                            _git_head(tree)
                            if _verify_isolated_worktree_gitdir(repo_root, tree, current.get("attempt_branch"))[0]
                            else None
                        )
                        learning.optional(
                            learning.verify_dispatch_capability_for_attempt,
                            store,
                            goal["repo_root"],
                            aid,
                            tree,
                            current["base_commit"],
                            candidate_commit=(
                                wt_h_inv if (wt_h_inv and wt_h_inv != current["base_commit"]) else None
                            ),
                        )
                    fail_reason = invalid or "no_code_diff_produced"
                    store.fail_attempt(attempt_id=aid, reason=fail_reason,
                                       actual_usd=current["actual_usd"])
                    terminal_transitioned = True
                    actions.append({"attempt_id": aid, "reconciled": "seal_failed", "reason": fail_reason})
                    continue
                if not _seal_commit_matches(repo_root, head, proof):
                    if tree.is_dir():
                        learning.optional(
                            learning.verify_dispatch_capability_for_attempt,
                            store,
                            goal["repo_root"],
                            aid,
                            tree,
                            current["base_commit"],
                            candidate_commit=head,
                        )
                    store.fail_attempt(attempt_id=aid, reason="seal_snapshot_unconfirmed",
                                       actual_usd=current["actual_usd"], outcome_unknown=True)
                    terminal_transitioned = True
                    actions.append({"attempt_id": aid, "reconciled": "seal_snapshot_unconfirmed"})
                    continue
                cap_err_rec = learning.verify_dispatch_capability_for_attempt(
                    store,
                    goal["repo_root"],
                    aid,
                    tree,
                    current["base_commit"],
                    candidate_commit=head,
                )
                if cap_err_rec:
                    store.fail_attempt(
                        attempt_id=aid,
                        reason=cap_err_rec,
                        actual_usd=current["actual_usd"],
                        usage_source=str(current.get("usage_source") or ""),
                    )
                    terminal_transitioned = True
                    _cleanup_worktree(repo_root, tree, current.get("attempt_branch"))
                    actions.append({"attempt_id": aid, "reconciled": "capability_rejected", "error": cap_err_rec})
                    continue
                cost = current["actual_usd"] if current["actual_usd"] is not None else current["reserved_usd"]
                try:
                    att = store.record_attempt_committed(
                        attempt_id=aid, lease_token=current["lease_token"], candidate_commit=head,
                        artifact_hash=hashlib.sha256(head.encode()).hexdigest()[:16],
                        actual_usd=cost, allow_expired_recovery=True,
                    )
                except CapabilityCommitRejectedError as cap_exc_rec:
                    store.fail_attempt(
                        attempt_id=aid,
                        reason=cap_exc_rec.reason,
                        actual_usd=current["actual_usd"],
                        usage_source=str(current.get("usage_source") or ""),
                    )
                    terminal_transitioned = True
                    _cleanup_worktree(repo_root, tree, current.get("attempt_branch"))
                    actions.append({"attempt_id": aid, "reconciled": "capability_rejected", "error": cap_exc_rec.reason})
                    continue
                status = "committed"
                actions.append({"attempt_id": aid, "reconciled": "seal_recovered"})
        from . import external_backend as _ext_backend

        if _ext_backend.is_external_kind(att.get("external_kind")) and status in ("reserved", "running"):
            handled_ext, ext_action = _ext_backend.reconcile_external_attempt(
                store, goal, att, profiles=profiles, now_ts=now, orca_client=orca_client
            )
            if handled_ext:
                if ext_action:
                    actions.append(ext_action)
                att = store.get_attempt(aid)
                status = att["status"]
                if status in ("verified", "rejected", "failed", "timed_out"):
                    terminal_transitioned = True
                    rec_tag = (ext_action or {}).get("reconciled")
                    if (
                        rec_tag in ("orca_not_dispatched", "orca_stopped")
                        and att.get("worktree_path")
                        and not store.is_worktree_locked(aid)
                    ):
                        _cleanup_worktree(repo_root, Path(att["worktree_path"]), att.get("attempt_branch"))
                if status != "committed" or att.get("external_kind") != "orca":
                    continue

        # Fault Point 2 & 1: ONLY touch reserved/running attempts AFTER their lease expired
        # (never steal an active, non-expired worker's attempt).
        if status in ("reserved", "running") and float(att["lease_expires_at"]) <= now:
            if _ext_backend.is_external_kind(att.get("external_kind")):
                # An unseen reply could still arrive. A remote edit, even a
                # commit already present locally, is never proof of completion.
                exp_action = _ext_backend.handle_expired_external_attempt(
                    store, goal, att, orca_client=orca_client, now_ts=now
                )
                if exp_action.get("reconciled") != "host_native_lease_reclaimed":
                    terminal_transitioned = True
                if (
                    exp_action.get("reconciled") in (
                        "orca_not_dispatched",
                        "orca_stopped",
                        "external_not_dispatched",
                        "host_native_lease_expired",
                    )
                    and att.get("worktree_path")
                    and not store.is_worktree_locked(aid)
                ):
                    _cleanup_worktree(repo_root, Path(att["worktree_path"]), att.get("attempt_branch"))
                actions.append(exp_action)
                continue
            wt_str = att.get("worktree_path")
            base_commit = att.get("base_commit")
            wt_head_cand: str | None = None
            recovered_commit = None
            transient_git_err = False
            if (
                wt_str
                and Path(wt_str).is_dir()
                and _verify_isolated_worktree_gitdir(repo_root, Path(wt_str), att.get("attempt_branch"))[0]
            ):
                head_proc = _git_hermetic_worktree(["rev-parse", "HEAD"], Path(wt_str))
                head = head_proc.stdout.strip() if (head_proc.returncode == 0 and head_proc.stdout.strip()) else None
                if head is None:
                    transient_git_err = True
                elif base_commit and head != base_commit:
                    wt_head_cand = head
                    trow = store.get_task(att["task_id"])
                    if trow.get("kind", "code") != "code":
                        recovered_commit = head
                    else:
                        diff_res = _has_real_tree_diff(Path(wt_str), base_commit, head)
                        if diff_res is True:
                            recovered_commit = head
                        elif diff_res is None:
                            transient_git_err = True

            if recovered_commit and (goal.get("contract") or att.get("profile_hash")):
                # A stranded HEAD cannot attest to a dispatched call's completion or identity,
                # but dispatch-bound capability checks MUST still audit the worktree & commit for counterexamples!
                if wt_str and Path(wt_str).is_dir():
                    learning.optional(
                        learning.verify_dispatch_capability_for_attempt,
                        store,
                        goal["repo_root"],
                        aid,
                        Path(wt_str),
                        base_commit,
                        candidate_commit=recovered_commit,
                    )
                store.fail_attempt(attempt_id=aid,reason="unconfirmed_expired_commit",timed_out=True,
                    actual_usd=att["actual_usd"],outcome_unknown=True)
                terminal_transitioned = True
                actions.append({"attempt_id":aid,"reconciled":"unconfirmed_expired_commit"})
                continue
            if recovered_commit:
                # Legacy in-flight rows have no dispatch identity. Use the local ref journal timestamp, never worker-controlled
                # author/committer dates. No journal means no completion proof.
                journal = _git_hermetic_worktree(["rev-parse","--git-path","logs/HEAD"],Path(wt_str))
                try:
                    path = Path(wt_str) / journal.stdout.strip()
                    if (journal.returncode or not path.is_file() or path.stat().st_mtime > att["lease_expires_at"]
                            or path.read_bytes().splitlines()[-1].split()[1].decode() != recovered_commit):
                        recovered_commit = None
                except (OSError, IndexError, UnicodeError):
                    recovered_commit = None
            if transient_git_err:
                actions.append(
                    {"attempt_id": aid, "reconciled": "fault_point_2_git_lookup_retry"}
                )
                continue
            if recovered_commit is not None:
                if wt_str and Path(wt_str).is_dir():
                    cap_err_fp2 = learning.verify_dispatch_capability_for_attempt(
                        store,
                        goal["repo_root"],
                        aid,
                        Path(wt_str),
                        base_commit,
                        candidate_commit=recovered_commit,
                    )
                    if cap_err_fp2:
                        store.fail_attempt(
                            attempt_id=aid,
                            reason=cap_err_fp2,
                            actual_usd=att["actual_usd"],
                            usage_source=str(att.get("usage_source") or ""),
                        )
                        terminal_transitioned = True
                        _cleanup_worktree(repo_root, Path(wt_str), att.get("attempt_branch"))
                        actions.append({"attempt_id": aid, "reconciled": "capability_rejected", "error": cap_err_fp2})
                        continue
                art_hash = hashlib.sha256(recovered_commit.encode("utf-8")).hexdigest()[:16]
                rec_cost = (
                    float(att["actual_usd"])
                    if att.get("actual_usd") is not None
                    else float(att.get("reserved_usd") or 0.0)
                )
                try:
                    store.record_attempt_committed(
                        attempt_id=aid,
                        lease_token=att["lease_token"],
                        candidate_commit=recovered_commit,
                        artifact_hash=art_hash,
                        input_tokens=int(att.get("input_tokens") or 0),
                        output_tokens=int(att.get("output_tokens") or 0),
                        actual_usd=rec_cost,
                        allow_expired_recovery=True,
                    )
                except CapabilityCommitRejectedError as cap_exc_fp2:
                    store.fail_attempt(
                        attempt_id=aid,
                        reason=cap_exc_fp2.reason,
                        actual_usd=att["actual_usd"],
                        usage_source=str(att.get("usage_source") or ""),
                    )
                    terminal_transitioned = True
                    if wt_str:
                        _cleanup_worktree(repo_root, Path(wt_str), att.get("attempt_branch"))
                    actions.append({"attempt_id": aid, "reconciled": "capability_rejected", "error": cap_exc_fp2.reason})
                    continue
                status = "committed"
                att = store.get_attempt(aid)
                actions.append(
                    {"attempt_id": aid, "reconciled": "fault_point_2_recovered_commit", "commit": recovered_commit}
                )
            else:
                reclaim_cost = (
                    float(att["actual_usd"])
                    if att.get("actual_usd") is not None
                    else (None if status == "running" else 0.0)
                )
                store.fail_attempt(
                    attempt_id=aid,
                    reason="lease_expired_reclaimed",
                    actual_usd=reclaim_cost,
                    timed_out=True,
                    usage_source=str(att.get("usage_source") or ""),
                )
                terminal_transitioned = True
                if wt_str:
                    if Path(wt_str).is_dir():
                        learning.optional(
                            learning.verify_dispatch_capability_for_attempt,
                            store,
                            goal["repo_root"],
                            aid,
                            Path(wt_str),
                            base_commit,
                            candidate_commit=wt_head_cand,
                        )
                    _cleanup_worktree(repo_root, Path(wt_str), att.get("attempt_branch"))
                actions.append({"attempt_id": aid, "reconciled": "fault_point_1_lease_reclaimed"})
                continue

        # Committed but not yet verified -> atomically claim verification ownership first.
        # While paused_budget, preserve already-paid committed candidates awaiting human budget approval!
        if status == "committed":
            if _goal_preserves_inflight_candidates(goal):
                continue
            latest_cp = store.get_latest_checkpoint(goal_id)
            if (
                int(goal.get("max_concurrency") or 1) > 1
                and latest_cp
                and latest_cp.get("commit_sha")
                and att.get("base_commit")
                and latest_cp["commit_sha"] != att["base_commit"]
            ):
                from . import merge_queue_v3 as _mq3

                fin, synced = _mq3.verify_and_promote_rebased_candidate(
                    store=store,
                    goal=goal,
                    attempt=att,
                    task=store.get_task(att["task_id"]),
                    oracle_fn=oracle_runner,
                    promote_fn=_promote_and_finalize,
                    profiles=profiles,
                    dispatch_fn=dispatch_fn,
                )
                if fin["status"] in ("verified", "rejected", "failed", "timed_out"):
                    terminal_transitioned = True
                    if att.get("external_kind") == "orca":
                        from . import orca_worker as _ow

                        _ow.on_attempt_finalized(store, goal, fin, client=orca_client)
                    if att.get("worktree_path") and not store.is_worktree_locked(aid):
                        if att.get("external_kind") != "orca" or fin["status"] == "verified":
                            _cleanup_worktree(repo_root, Path(att["worktree_path"]), att.get("attempt_branch"))
                actions.append({"attempt_id": aid, "reconciled": "merge_queue_verified", "status": fin["status"]})
                if not synced:
                    _audit_experiences_if_needed()
                    return {"goal_id": goal_id, "actions": actions, "branch_clean": False}
                continue
            vtoken = store.claim_attempt_for_verification(aid)
            if not vtoken:
                continue
            cand_sha = att.get("candidate_commit") or ""
            rec_task = store.get_task(att["task_id"])
            receipt_obj = _run_oracle_on_clean_commit(
                goal=goal, task=rec_task,
                repo_root=repo_root,
                candidate_commit=cand_sha,
                oracle_cmd=goal["oracle_cmd"],
                oracle_version=goal["oracle_version"],
                protected_paths=goal["protected_paths"],
                protected_hashes=goal["protected_hashes"],
                base_commit=att.get("base_commit"),
                oracle_fn=oracle_runner,
                holdout_dir=goal.get("holdout_dir") or None,
                holdout_hashes=goal.get("holdout_hashes") if goal.get("holdout_dir") else None,
            )
            adj_outcome, receipt_obj, adj_meta = _maybe_adjudicate_test_tampering(
                store=store,
                goal=goal,
                task=rec_task,
                attempt=att,
                verify_token=vtoken,
                repo_root=repo_root,
                base_commit=att.get("base_commit"),
                candidate_commit=cand_sha,
                receipt=receipt_obj,
                oracle_fn=oracle_runner,
                profiles=profiles,
            )
            if adj_outcome == "defer":
                store.release_verification_lease(aid, vtoken)
                actions.append({"attempt_id": aid, "reconciled": "adjudication_deferred"})
                continue
            passed = receipt_obj.passed
            rej_reason = receipt_obj.rejection_reason
            receipt_dict = receipt_obj.to_dict()
            receipt_dict["candidate_commit"] = cand_sha
            if adj_meta is not None:
                receipt_dict["test_refactor_adjudication"] = adj_meta
            if passed and _should_run_evidence_review(store, goal, att["task_id"], receipt_obj):
                # Persist completed Oracle receipt BEFORE evidence review so early deferral never loses Oracle work
                if store.get_attempt(aid).get("oracle_receipt") is None:
                    store.record_oracle_receipt(attempt_id=aid, receipt=receipt_dict, verify_token=vtoken)
                try:
                    ver_prof = _resolve_review_verifier(goal, att, profiles)
                except _router.RouterError as r_exc:
                    store.release_verification_lease(aid, vtoken)
                    _escalate_reviewer_block(
                        store,
                        goal_id,
                        blocked_code="verifier_review_config_error",
                        blocked_message=f"Verifier configuration error ({r_exc}); paid candidate {cand_sha[:12]} preserved.",
                        approval_title="Verifier configuration invalid — fix verifier profile and resume",
                        details={"attempt_id": aid, "candidate_commit": cand_sha, "error": str(r_exc)},
                    )
                    actions.append({"attempt_id": aid, "reconciled": "evidence_review_config_error", "error": str(r_exc)})
                    continue
                rev_status, rev_reason, rev_meta = _run_independent_evidence_review(
                    store=store,
                    goal=goal,
                    ver_profile=ver_prof,
                    attempt=store.get_attempt(aid),
                    cand_sha=cand_sha,
                    receipt=receipt_obj,
                    repo_root=repo_root,
                    dispatch_fn=dispatch_fn,
                    verify_token=vtoken,
                )
                if rev_status == "defer":
                    actions.append({"attempt_id": aid, "reconciled": "evidence_review_deferred", "reason": rev_reason})
                    continue
                if rev_status != "stale":
                    receipt_dict["evidence_review"] = rev_meta
                    if rev_status != "approve":
                        passed = False
                        rej_reason = rev_reason
            receipt_dict["passed"] = passed
            receipt_dict["rejection_reason"] = rej_reason
            if store.get_attempt(aid).get("oracle_receipt") is None:
                store.record_oracle_receipt(attempt_id=aid, receipt=receipt_dict, verify_token=vtoken)
            try:
                fin, synced = _promote_and_finalize(
                    store=store,
                    repo_root=repo_root,
                    goal_id=goal_id,
                    attempt_id=aid,
                    cand_sha=cand_sha,
                    passed=passed,
                    metric_value=receipt_obj.metric_value,
                    oracle_version=receipt_obj.oracle_version,
                    receipt=receipt_dict,
                    rejection_reason=rej_reason,
                    use_worktree=True,
                )
            except ConflictError as exc:
                if "milestone_evidence_review_required" not in str(exc):
                    raise
                try:
                    ver_prof = _resolve_review_verifier(goal, att, profiles)
                except _router.RouterError as r_exc:
                    store.release_verification_lease(aid, vtoken)
                    _escalate_reviewer_block(
                        store,
                        goal_id,
                        blocked_code="verifier_review_config_error",
                        blocked_message=f"Verifier configuration error ({r_exc}); paid candidate {cand_sha[:12]} preserved.",
                        approval_title="Verifier configuration invalid — fix verifier profile and resume",
                        details={"attempt_id": aid, "candidate_commit": cand_sha, "error": str(r_exc)},
                    )
                    actions.append({"attempt_id": aid, "reconciled": "milestone_review_config_error", "error": str(r_exc)})
                    continue
                rev_status, rev_reason, rev_meta = _run_independent_evidence_review(
                    store=store,
                    goal=goal,
                    ver_profile=ver_prof,
                    attempt=store.get_attempt(aid),
                    cand_sha=cand_sha,
                    receipt=receipt_obj,
                    repo_root=repo_root,
                    dispatch_fn=dispatch_fn,
                    verify_token=vtoken,
                )
                if rev_status == "defer":
                    actions.append({"attempt_id": aid, "reconciled": "milestone_evidence_review_deferred", "reason": rev_reason})
                    continue
                if rev_status != "approve":
                    passed = False
                    rej_reason = rev_reason
                fin, synced = _promote_and_finalize(
                    store=store,
                    repo_root=repo_root,
                    goal_id=goal_id,
                    attempt_id=aid,
                    cand_sha=cand_sha,
                    passed=passed,
                    metric_value=receipt_obj.metric_value,
                    oracle_version=receipt_obj.oracle_version,
                    receipt=receipt_dict,
                    rejection_reason=rej_reason,
                    use_worktree=True,
                    override_reject_reason=rej_reason if rev_status == "reject" else None,
                )
            if fin["status"] in ("verified", "rejected", "failed", "timed_out"):
                terminal_transitioned = True
                if att.get("external_kind") == "orca":
                    from . import merge_queue_v3 as _mq3, orca_worker as _ow

                    _ow.on_attempt_finalized(store, goal, fin, client=orca_client)
                    _mq3.cleanup_merge_candidate_ref(repo_root, goal_id, aid)
                if att.get("worktree_path") and not store.is_worktree_locked(aid):
                    if att.get("external_kind") != "orca" or fin["status"] == "verified":
                        _cleanup_worktree(repo_root, Path(att["worktree_path"]), att.get("attempt_branch"))
            actions.append({"attempt_id": aid, "reconciled": "verified_committed_attempt", "status": fin["status"]})
            if not synced:
                _audit_experiences_if_needed()
                return {"goal_id": goal_id, "actions": actions, "branch_clean": False}

    _audit_experiences_if_needed()
    return {"goal_id": goal_id, "actions": actions}


def _build_worker_prompt(
    goal: dict[str, Any],
    task: dict[str, Any],
    falsified_routes: list[dict[str, Any]],
    *,
    prior_attempts: list[dict[str, Any]] | None = None,
    adapter: str = "cli",
    scratch_dir: Path | None = None,
) -> str:
    """Build a unified, host-agnostic outer-loop worker assignment prompt.

    Ordered strictly for KV prefix-cache stability:
    1. Immutable Zero-Trust delivery boundaries & adapter instructions FIRST
       (byte-identical across tasks & retries of the same Goal);
    2. Stable Goal title, objective, protected paths, contract scenario IDs;
    3. Task-specific instructions, allowed write scopes, stage scenarios, deps;
    4. Volatile attempt tail LAST: current best metric, $KAPI_SCRATCH_DIR,
       prior attempt diagnostics, and falsified routes.
    """
    # 1. Immutable Zero-Trust delivery boundaries & adapter instructions FIRST
    lines = [
        "## Delivery Boundaries (Zero-Trust Hard Rules)",
        "- Keep all production/delivery edits strictly inside this isolated git worktree and allowed write scopes.",
    ]
    if adapter == "openai_compat":
        lines.append(
            "- Use the available tools (`list_files`, `grep_files`, `read_file`, `write_file`, `edit_file`, `run_command`) "
            "to inspect code, test locally, and leave your changes committed or cleanly written in the worktree."
        )
    else:
        lines.append(
            "- Inspect the codebase, verify locally, and leave clean file edits in the worktree "
            "(commit if your sandbox permits, or leave modified files for Kapi to seal as a candidate commit)."
        )
    lines.extend(
        [
            "- NEVER modify protected Verifier/Oracle, Holdout test, or Kapi kernel files.",
            "- NEVER inject mock/stub fallbacks into business runtime code to fake passing.",
            "- Do NOT delete, skip, or weaken existing tests (if legitimately refactoring tests into parametrized cases or assertion helpers, include a `Kapi-Test-Refactor: <reason>` trailer in your commit message for mandatory cross-vendor Verifier adjudication).",
            "- An independent Verifier/Oracle will evaluate your candidate on a clean checkout; self-reported pass is ignored.",
        ]
    )

    # 2. Stable Goal context (identical across tasks & retries of the same Goal)
    lines.extend(
        [
            "",
            "## Goal Context",
            f"Goal: {goal['title']}",
            f"Objective: {goal['objective']}",
            f"Metric Direction: {goal['metric_direction']}",
        ]
    )
    prot = goal.get("protected_paths") or []
    if prot:
        lines.append(f"- Protected Paths (DO NOT MODIFY): {prot}")
    if goal.get("contract"):
        lines.extend(
            [
                f"Target: {goal['target_metric']}. Required IDs: {goal['contract']['scenario_ids']}",
                "Read .kapi-spec/manifest.json and the public OpenSpec snapshot there. Do not edit them.",
                "If already satisfied, leave the tree unchanged for independent verification.",
            ]
        )

    # 3. Task instructions (varies per task)
    lines.extend(
        [
            "",
            f"# Kapi Autonomous Task: {task['subject']}",
            "## Task Instructions",
            task["description"],
        ]
    )
    if goal.get("contract"):
        lines.extend(
            [
                f"Allowed paths: {task['write_scopes']}",
                f"This stage: {task['scenario_ids']}",
                f"Dependencies: {task['depends_on']}. Task ID: {task['task_id']}",
            ]
        )

    # 4. Volatile attempt tail LAST (best metric, scratch_dir, retry diagnostics, falsified routes)
    lines.extend(
        [
            "",
            "## Attempt Runtime Context",
            f"- Current Best Metric: {goal['best_metric']}",
        ]
    )
    if scratch_dir is not None:
        lines.extend(
            [
                "",
                "## Experimentation Scratchpad & Tool Leverage (`$KAPI_SCRATCH_DIR`)",
                f"- Designated isolated scratch directory (outside git): `{scratch_dir}` (also set in `$KAPI_SCRATCH_DIR` and `$TMPDIR`).",
                "- You are explicitly encouraged to build temporary non-intrusive verification harnesses here "
                "(e.g. local reverse proxies on `localhost`, in-memory state fixtures, schema/dry-run probes, or E2E verification scripts) "
                "to thoroughly prove end-to-end behavior WITHOUT polluting the git worktree or adding mock code to production files.",
                "- Kapi automatically deletes `$KAPI_SCRATCH_DIR` BEFORE independent Oracle verification runs, so production code MUST NEVER import or depend on scratch files.",
            ]
        )

    # Ralph Loop Retry Handoff: inject concise prior failure diagnostics so fresh workers never repeat blindly
    retry_count = int(task.get("retry_count") or 0)
    max_retries = int(task.get("max_retries") or 0)
    last_error = str(task.get("last_error") or "").strip()
    failed_prior = [
        a for a in (prior_attempts or []) if a.get("status") in ("failed", "rejected", "timed_out")
    ][:2]
    if retry_count > 0 or last_error or failed_prior:
        lines.append("")
        lines.append(f"## Prior Attempt Diagnostics (Retry {retry_count}/{max_retries} — Do Not Repeat)")
        if last_error:
            lines.append(f"- Last Task Error: {last_error[:600]}")
        for att in failed_prior:
            reason = str(att.get("rejection_reason") or att.get("status") or "failed").strip()[:400]
            sha = str(att.get("candidate_commit") or "-")[:12]
            lines.append(f"- Attempt `{att['attempt_id']}` (status={att['status']}, commit={sha}): {reason}")
            from . import digest as _digest_prompt

            rev_proj = _digest_prompt.format_evidence_review_projection(att.get("evidence_review"))
            if rev_proj:
                if rev_proj.get("reason"):
                    lines.append(f"  - Reviewer Summary ({rev_proj.get('verifier_profile') or 'verifier'}): {rev_proj['reason'][:400]}")
                for bf in (rev_proj.get("blocking_findings") or [])[:8]:
                    loc = f"{bf.get('file') or '?'}:{bf.get('line') or '?'}"
                    fix_txt = f" | Fix: {bf['fix']}" if bf.get("fix") else ""
                    lines.append(
                        f"  - Blocking [{bf.get('severity', 'high')}/{bf.get('defect_type', 'bug')}] `{loc}`: "
                        f"{bf.get('issue', '')}{fix_txt}"
                    )
                for ef in (rev_proj.get("escalation_findings") or [])[:4]:
                    loc = f"{ef.get('file') or '?'}:{ef.get('line') or '?'}"
                    lines.append(f"  - Escalation `{loc}`: {ef.get('issue', '')}")

    if falsified_routes:
        lines.append("")
        lines.append("## Previously Falsified Routes (Do Not Repeat)")
        for ev in falsified_routes[:8]:
            lines.append(f"- [{ev.get('commit_sha') or '-'}] {ev['summary']}")
    return "\n".join(lines) + "\n"


def _parse_replan_tasks(raw_text: str, _depth: int = 0) -> list[dict[str, Any]]:
    """Extract a list of proposed task specs from model JSON or structured CLI JSON/JSONL output."""
    if _depth > 3:
        return []
    text = (raw_text or "").strip()
    if not text:
        return []

    parsed: Any = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # 1. Try JSONL event streams BEFORE stripping markdown fences (strictly LF-delimited, never U+2028)
        extracted_texts: list[str] = []
        for line in text.split("\n"):
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if isinstance(obj.get("result"), str):
                extracted_texts.append(obj["result"])
            item = obj.get("item")
            if (
                isinstance(item, dict)
                and item.get("type") in ("agent_message", "message", "assistant_message")
                and isinstance(item.get("text"), str)
            ):
                extracted_texts.append(item["text"])
        if extracted_texts:
            # Use ONLY the final assistant output so a superseded earlier draft is never executed
            return _parse_replan_tasks(extracted_texts[-1], _depth=_depth + 1)

        # 2. Try stripping markdown code fences around plain-text model output
        if "```" in text:
            for part in text.split("```"):
                candidate = part.strip()
                if candidate.startswith("json"):
                    candidate = candidate[4:].strip()
                if candidate.startswith("[") or candidate.startswith("{"):
                    try:
                        parsed = json.loads(candidate)
                        break
                    except json.JSONDecodeError:
                        continue
        if parsed is None:
            return []

    if isinstance(parsed, dict) and "tasks" not in parsed:
        if isinstance(parsed.get("result"), str):
            return _parse_replan_tasks(parsed["result"], _depth=_depth + 1)
        item = parsed.get("item")
        if (
            isinstance(item, dict)
            and item.get("type") in ("agent_message", "message", "assistant_message")
            and isinstance(item.get("text"), str)
        ):
            return _parse_replan_tasks(item["text"], _depth=_depth + 1)
    items = parsed.get("tasks") if isinstance(parsed, dict) else parsed
    if not isinstance(items, list):
        return []
    if any(not isinstance(item, dict) for item in items):
        return []
    for item in items:
        if "priority" in item and item["priority"] is not None:
            raw_prio = item["priority"]
            if isinstance(raw_prio, bool):
                return []
            try:
                prio_val = int(raw_prio)
            except (TypeError, ValueError, OverflowError):
                return []
            if prio_val < -(1 << 63) or prio_val > (1 << 63) - 1:
                return []
    return items


def _has_wrapped_cycle(fn: Callable[..., Any]) -> bool:
    """Return True if ``fn`` has a cyclic ``__wrapped__`` / ``partial.func`` chain (cannot safely inspect bounds)."""
    visiting: set[int] = set()
    visited: set[int] = set()

    def _dfs(cur: Any) -> bool:
        if cur is None:
            return False
        cid = id(cur)
        if cid in visiting:
            return True
        if cid in visited:
            return False
        visiting.add(cid)
        for nxt in (getattr(cur, "func", None), getattr(cur, "__wrapped__", None)):
            if nxt is not None and _dfs(nxt):
                return True
        visiting.remove(cid)
        visited.add(cid)
        return False

    return _dfs(fn)


def _dispatch_accepts_kw(dispatch_fn: Callable[..., Any], kw: str) -> bool:
    if _has_wrapped_cycle(dispatch_fn):
        return False
    seen: set[int] = set()
    stack: list[Any] = [dispatch_fn]
    while stack:
        cur = stack.pop()
        if cur is None:
            continue
        cid = id(cur)
        if cid in seen:
            continue
        seen.add(cid)
        try:
            sig = inspect.signature(cur, follow_wrapped=False)
        except (TypeError, ValueError):
            return False
        param = sig.parameters.get(kw)
        accepts = (
            (
                param is not None
                and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            )
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )
        if not accepts:
            return False
        for nxt in (getattr(cur, "func", None), getattr(cur, "__wrapped__", None)):
            if nxt is not None:
                stack.append(nxt)
    return True


def _extract_bound_kw(fn: Callable[..., Any], kw: str) -> Any:
    """Walk functools.partial and __wrapped__ chains to find the strictest bound value for ``kw``."""
    vals: list[Any] = []
    seen: set[int] = set()
    stack: list[Any] = [fn]
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        bound_kw = getattr(cur, "keywords", None)
        if isinstance(bound_kw, dict) and kw in bound_kw and bound_kw[kw] is not None:
            vals.append(bound_kw[kw])
        inner_func = getattr(cur, "func", None)
        if inner_func is not None:
            stack.append(inner_func)
        wrapped = getattr(cur, "__wrapped__", None)
        if wrapped is not None:
            stack.append(wrapped)
    if not vals:
        return None
    numeric: list[float] = []
    for v in vals:
        try:
            f = float(v)
            if math.isfinite(f):
                numeric.append(f)
        except (TypeError, ValueError):
            pass
    return min(numeric) if numeric else None


def _wraps_callable(fn: Any, target: Any) -> bool:
    """Return True if ``fn`` is ``target`` or wraps it via ``functools.partial`` / ``__wrapped__``."""
    seen: set[int] = set()
    stack: list[Any] = [fn]
    while stack:
        cur = stack.pop()
        if cur is None:
            continue
        if cur is target:
            return True
        cid = id(cur)
        if cid in seen:
            continue
        seen.add(cid)
        for nxt in (getattr(cur, "func", None), getattr(cur, "__wrapped__", None)):
            if nxt is not None:
                stack.append(nxt)
    return False


def _autonomous_replan_with_cost(
    store: KapiStore,
    goal: dict[str, Any],
    profile: _router.ModelProfile,
    reason: str,
    *,
    est_usd: float,
    dispatch_fn: Callable[..., _router.ExecutionResult] = _router.dispatch_profile,
    reservation_id: str | None = None,
    expected_revision: int | None = None,
    reservation_created_at: float | None = None,
    frozen_skill: str | None = None,
) -> tuple[list[dict[str, Any]], float | None, bool, str]:
    """Run the replanner model in an isolated scratch dir and return (proposed_tasks, actual_usd, budget_viol, usage_source)."""
    if (
        _has_wrapped_cycle(dispatch_fn)
        or not _router.profile_allowed_for_budget_policy(profile, goal.get("budget_policy", "hard"))
        or (_router.profile_is_paid(profile) and not _dispatch_accepts_kw(dispatch_fn, "max_budget_usd"))
    ):
        return [], 0.0, False, ""
    res: _router.ExecutionResult | None = None
    did_dispatch = False
    caller_cap = _extract_bound_kw(dispatch_fn, "max_budget_usd")
    eff_cap = max(0.0, min(float(caller_cap), est_usd)) if caller_cap is not None else est_usd
    try:
        goal_id = goal["goal_id"]
        tasks = store.list_tasks(goal_id)
        falsified = store.list_evidence(goal_id, kind="falsified_route", limit=8)
        prompt_lines = [
            f"# Kapi Autonomous Replanner ({reason})",
            f"Goal: {goal['title']}",
            f"Objective: {goal['objective']}",
            f"Metric: current best={goal['best_metric']} | target={goal['target_metric']} | direction={goal['metric_direction']}",
            "",
            "## Existing Tasks",
        ]
        for t in tasks:
            prompt_lines.append(json.dumps({k: t.get(k) for k in
                ("task_id","status","subject","description","last_error","kind","scenario_ids","depends_on","write_scopes")}))
        if goal.get("contract"):
            prompt_lines.append(f"Dispatchable USD: {store.get_budget_snapshot(goal_id).dispatchable_usd}")
            prompt_lines += [json.dumps(goal["contract"]["scenarios"], ensure_ascii=False),
                f"Allowed scope: {goal['contract']['write_scopes']}. Remaining rounds: {goal['max_rounds']-goal['rounds_completed']}.",
                'Use code or verify with scenario_ids. Use id, depends_on, write_scopes. Repair failed required steps using {"reopen":"task ID","depends_on":["new local id"]}.']
        if falsified:
            prompt_lines.append("")
            prompt_lines.append("## Falsified Routes (Do Not Repeat)")
            for ev in falsified:
                prompt_lines.append(f"- {ev['summary']}")
        prompt_lines.extend(
            [
                "",
                "Propose a bounded set of next steps addressing the outstanding evidence.",
                'Respond ONLY with JSON: {"tasks": [{"subject": "...", "description": "...", "kind": "code", "priority": 10}]}',
            ]
        )
        prompt = "\n".join(prompt_lines) + "\n"
        # Isolate replanner in an empty scratch dir so CLI generators can NEVER touch goal["repo_root"].
        # Initialize a minimal empty git repo for CLI adapters (e.g. codex exec requires a git repo).
        with tempfile.TemporaryDirectory(prefix="kapi-replan-") as tmpdir:
            scratch = Path(tmpdir)
            if profile.adapter == "cli":
                init_proc = _git(["init", "-q"], scratch)
                if init_proc is not None and getattr(init_proc, "returncode", 0) != 0:
                    return [], 0.0, False, ""
            is_observe_plan = goal.get("budget_policy") == "observe"
            kwargs: dict[str, Any] = {"prompt": prompt, "cwd": scratch}
            if _dispatch_accepts_kw(dispatch_fn, "enable_tools"):
                kwargs["enable_tools"] = False
            if _dispatch_accepts_kw(dispatch_fn, "max_budget_usd"):
                kwargs["max_budget_usd"] = None if is_observe_plan else eff_cap
            if is_observe_plan and _dispatch_accepts_kw(dispatch_fn, "enforce_budget_cap"):
                kwargs["enforce_budget_cap"] = False
            if reservation_created_at is not None:
                rem_ttl = int(590 - (time.time() - float(reservation_created_at)))
                if rem_ttl <= 5:
                    return [], 0.0, False, ""
            else:
                rem_ttl = 540
            if _dispatch_accepts_kw(dispatch_fn, "timeout_sec"):
                caller_to = _extract_bound_kw(dispatch_fn, "timeout_sec")
                kwargs["timeout_sec"] = max(1, min(int(caller_to), rem_ttl)) if caller_to is not None else rem_ttl
            if reservation_id is not None and not store.is_auxiliary_reservation_active(
                goal["goal_id"], reservation_id, expected_revision=expected_revision, mark_dispatched=True
            ):
                return [], 0.0, False, ""
            if frozen_skill:
                kwargs["prompt"] = learning.optional(
                    learning.inject, store, goal,
                    learning.planner_task_for_goal(goal),
                    profile, "planner", reservation_id, prompt, frozen_skill, default=prompt,
                )
            did_dispatch = True
            res = dispatch_fn(profile, **kwargs)
    except Exception:
        if res is None:
            if did_dispatch and frozen_skill and reservation_id is not None:
                from . import experience as _exp_plan

                learning.optional(
                    _exp_plan.observe_experience_dispatch,
                    store,
                    goal["repo_root"],
                    reservation_id,
                    dispatched=True,
                    uncertain=True,
                    actual_usd=None,
                    outcome="failed",
                )
            return [], (None if did_dispatch else 0.0), False, ("reserved" if did_dispatch else "")
    actual_usd = res.actual_usd if res is not None else None
    usage_src = _router.resolve_exec_usage_source_for_store(res, actual_usd=actual_usd)
    err_str = (res.error or "") if res is not None else ""
    err_l = err_str.lower()
    is_budget_viol = False if goal.get("budget_policy") == "observe" else (
        res is not None and (
            "budget cap exceeded" in err_l
            or "budget cap reached" in err_l
            or "exceeded max_budget_usd" in err_l
            or (actual_usd is not None and actual_usd > eff_cap + 1e-9)
        )
    )
    proposed_tasks = (
        _parse_replan_tasks(res.output)
        if (res is not None and res.ok and not is_budget_viol)
        else []
    )
    if frozen_skill and res is not None:
        plan_outcome: str | None = None
        if is_budget_viol:
            plan_outcome = "cost_overrun"
        elif res.dispatched and (not res.ok or not proposed_tasks):
            plan_outcome = "failed"
        learning.optional(
            learning.observe,
            store,
            goal["repo_root"],
            reservation_id,
            res,
            outcome=plan_outcome,
        )
    return proposed_tasks, actual_usd, is_budget_viol, usage_src


def _autonomous_replan(
    store: KapiStore,
    goal: dict[str, Any],
    profile: _router.ModelProfile,
    reason: str,
    *,
    dispatch_fn: Callable[..., _router.ExecutionResult] = _router.dispatch_profile,
) -> list[dict[str, Any]]:
    """Ask the generator model to propose next experimental tasks inside an isolated scratch dir."""
    if (
        _has_wrapped_cycle(dispatch_fn)
        or not _router.profile_allowed_for_budget_policy(profile, goal.get("budget_policy", "hard"))
        or (_router.profile_is_paid(profile) and not _dispatch_accepts_kw(dispatch_fn, "max_budget_usd"))
    ):
        return []
    goal_id = goal["goal_id"]
    est = _router.estimate_max_reservation_usd(profile)
    try:
        reservation = store.reserve_auxiliary_budget(
            goal_id=goal_id,
            provider=profile.name,
            model=profile.model,
            estimated_max_usd=est,
            note=f"autonomous_replan:{reason}",
            require_dispatch_mark=True,
        )
    except (BudgetExceededError, ConflictError):
        return []
    actual_usd: float | None = None
    is_budget_viol = False
    usage_src: str | None = ""
    try:
        tasks_out, actual_usd, is_budget_viol, usage_src = _autonomous_replan_with_cost(
            store,
            goal,
            profile,
            reason,
            est_usd=est,
            dispatch_fn=dispatch_fn,
            reservation_id=reservation["reservation_id"],
            expected_revision=int(goal["revision"]),
            reservation_created_at=reservation.get("created_at"),
        )
        return tasks_out
    finally:
        try:
            store.settle_auxiliary_budget(
                goal_id=goal_id,
                provider=profile.name,
                model=profile.model,
                reserved_usd=reservation["reserved_usd"],
                reserve_utc_day=reservation["utc_day"],
                actual_usd=actual_usd,
                reservation_id=reservation["reservation_id"],
                note=f"autonomous_replan:{reason}",
                budget_violation=is_budget_viol,
                usage_source=usage_src,
            )
        except Exception:
            if is_budget_viol:
                _spool_pending_violation(
                    store,
                    goal_id,
                    {
                        "kind": "auxiliary",
                        "provider": profile.name,
                        "model": profile.model,
                        "reserved_usd": float(reservation["reserved_usd"]),
                        "reserve_utc_day": reservation["utc_day"],
                        "actual_usd": _finite_nonneg_usd(actual_usd, float(reservation["reserved_usd"])),
                        "actual_estimated": not _is_measured_nonneg_usd(actual_usd),
                        "usage_source": (
                            "reserved"
                            if (
                                not _is_measured_nonneg_usd(actual_usd)
                                or (
                                    usage_src is not None
                                    and _router.is_invalid_or_reserved_exec_usage_source(usage_src)
                                )
                            )
                            else (usage_src or "reported")
                        ),
                        "reservation_id": reservation["reservation_id"],
                        "note": f"autonomous_replan:{reason}",
                    },
                )
            raise


def _role_changed(goal, role, profile):
    roles = (goal.get("contract") or {}).get("policy", {}).get("roles", {})
    expected = roles.get(role, {}).get("fingerprint")
    if role == "planner" and not goal.get("planner_profile"):
        expected = goal.get("profile_hash")
    return bool(expected and expected != _router.profile_fingerprint(profile))


def _try_autonomous_replan(
    store: KapiStore,
    goal: dict[str, Any],
    profile: _router.ModelProfile,
    reason: str,
    *,
    known_task_ids: set[str],
    max_replans: int,
    replan_fn: Callable[..., list[dict[str, Any]]] | None,
    dispatch_fn: Callable[..., _router.ExecutionResult],
) -> dict[str, Any] | None:
    if replan_fn is None or max_replans <= 0:
        return None
    if goal.get("target_metric") is None and not goal.get("contract"):
        return None
    if _role_changed(goal,"planner",profile):
        return {"ok":False,"goal_id":goal["goal_id"],"action":"config_error","error":"planner_profile_changed"}
    if goal.get("contract") and not _router.supports_tool_free(profile):
        store.update_goal_phase(goal["goal_id"], expected_revision=goal["revision"],phase="needs_human",
            blocked_code="planner_unavailable",blocked_message="No authorized tool-free planner")
        return {"ok": True,"goal_id":goal["goal_id"],"action":"needs_human","reason":"planner_unavailable"}
    goal_id = goal["goal_id"]
    pre_revision = int(goal["revision"])
    if int(goal["rounds_completed"]) >= int(goal["max_rounds"]):
        return None
    replan_used = store.count_replan_slots(goal_id)
    if replan_used >= int(max_replans):
        return None
    proposed: list[dict[str, Any]] = []
    reservation: dict[str, Any] | None = None
    aux_actual_usd: float | None = None
    aux_budget_viol = False
    aux_usage_src: str | None = ""
    is_builtin_replan = _wraps_callable(replan_fn, _autonomous_replan)
    # Only allow unattended autonomous replanning when the adapter enforces a hard spending ceiling
    if is_builtin_replan and not _router.profile_allowed_for_budget_policy(profile, goal.get("budget_policy", "hard")):
        return None
    if is_builtin_replan:
        plan_input = learning.planner_task_for_goal(goal)
        frozen = (
            learning.optional(learning.selection, store, goal, plan_input, profile, "planner")
            if self_evolution_hot_path_enabled()
            else None
        )
        est = _router.estimate_max_reservation_usd(profile)
        try:
            reservation = store.reserve_auxiliary_budget(
                goal_id=goal_id,
                provider=profile.name,
                model=profile.model,
                estimated_max_usd=est,
                note=f"autonomous_replan:{reason}",
                expected_revision=pre_revision,
                max_replans=int(max_replans),
                known_task_ids=known_task_ids,
                require_dispatch_mark=True,
            )
        except BudgetExceededError:
            return store.handle_budget_block(
                goal_id=goal_id, expected_revision=pre_revision,
                estimated_needed_usd=est, action_key="replan",
            )
        except ConflictError:
            return None
        try:
            proposed, aux_actual_usd, aux_budget_viol, aux_usage_src = _autonomous_replan_with_cost(
                store,
                goal,
                profile,
                reason,
                est_usd=est,
                dispatch_fn=dispatch_fn,
                reservation_id=reservation["reservation_id"],
                expected_revision=pre_revision,
                reservation_created_at=reservation.get("created_at"),
                frozen_skill=frozen,
            )
        except Exception:
            proposed = []
            aux_actual_usd = None
            aux_budget_viol = False
            aux_usage_src = "reserved"
    else:
        proposed = replan_fn(store, goal, profile, reason, dispatch_fn=dispatch_fn)

    try:
        if not proposed:
            return None
        try:
            created = store.apply_replan(
                goal_id,
                expected_revision=pre_revision,
                new_tasks=proposed,
                max_replans=int(max_replans),
                reason=f"autonomous_replan:{reason}",
                known_task_ids=known_task_ids,
                reservation_id=reservation["reservation_id"] if reservation is not None else None,
            )
        except ConflictError:
            if is_builtin_replan and frozen and reservation is not None:
                from . import experience as _exp_conf_plan

                learning.optional(
                    _exp_conf_plan.observe_experience_dispatch,
                    store,
                    goal["repo_root"],
                    reservation["reservation_id"],
                    dispatched=True,
                    uncertain=(aux_usage_src == "reserved" or aux_actual_usd is None),
                    actual_usd=aux_actual_usd,
                    outcome="superseded",
                )
            return None
        except (ValueError, TypeError, OverflowError):
            if is_builtin_replan and frozen and reservation is not None:
                from . import experience as _exp_bad_plan

                learning.optional(
                    _exp_bad_plan.observe_experience_dispatch,
                    store,
                    goal["repo_root"],
                    reservation["reservation_id"],
                    dispatched=True,
                    uncertain=False,
                    actual_usd=aux_actual_usd,
                    outcome="failed",
                )
            return None
        return {
            "ok": True,
            "goal_id": goal_id,
            "action": "replanned",
            "reason": reason,
            "new_tasks": [t["task_id"] for t in created],
        }
    finally:
        if reservation is not None:
            try:
                store.settle_auxiliary_budget(
                    goal_id=goal_id,
                    provider=profile.name,
                    model=profile.model,
                    reserved_usd=reservation["reserved_usd"],
                    reserve_utc_day=reservation["utc_day"],
                    actual_usd=aux_actual_usd,
                    reservation_id=reservation["reservation_id"],
                    note=f"autonomous_replan:{reason}",
                    budget_violation=aux_budget_viol,
                    usage_source=aux_usage_src,
                )
            except Exception:
                if aux_budget_viol:
                    _spool_pending_violation(
                        store,
                        goal_id,
                        {
                            "kind": "auxiliary",
                            "provider": profile.name,
                            "model": profile.model,
                            "reserved_usd": float(reservation["reserved_usd"]),
                            "reserve_utc_day": reservation["utc_day"],
                            "actual_usd": _finite_nonneg_usd(aux_actual_usd, float(reservation["reserved_usd"])),
                            "actual_estimated": not _is_measured_nonneg_usd(aux_actual_usd),
                            "usage_source": (
                                "reserved"
                                if (not _is_measured_nonneg_usd(aux_actual_usd) or aux_usage_src == "reserved")
                                else (aux_usage_src or "reported")
                            ),
                            "reservation_id": reservation["reservation_id"],
                            "note": f"autonomous_replan:{reason}",
                        },
                    )
                raise


def _truncate_json_ascii_bytes(text: str, max_bytes: int) -> str:
    """Truncate ``text`` so ``json.dumps(result, ensure_ascii=True)`` stays strictly <= ``max_bytes``."""
    if not text or max_bytes <= 0:
        return ""
    clean = text.encode("utf-8", errors="replace").decode("utf-8")
    if len(json.dumps(clean, ensure_ascii=True)) <= max_bytes:
        return clean
    lo, hi = 0, len(clean)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(json.dumps(clean[:mid], ensure_ascii=True)) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return clean[:lo]


def _receipt_fingerprint(cand_sha: str, receipt: _oracle.OracleReceipt) -> str:
    return _compute_receipt_fingerprint(cand_sha, receipt.to_dict())


def _should_run_evidence_review(
    store: KapiStore,
    goal: dict[str, Any],
    task_id: str,
    receipt: _oracle.OracleReceipt,
) -> bool:
    """Decide whether an independent cross-vendor Evidence Reviewer must audit this candidate."""
    mode = str(goal.get("verifier_review_mode") or "off").strip().lower()
    policy_mode = str(((goal.get("contract") or {}).get("policy") or {}).get("verifier_review") or "").strip().lower()
    if mode != "off" and store.get_task(task_id)["kind"] == "final":
        return True
    if mode == "always":
        return True
    if mode not in ("milestone", "final"):
        return False
    if mode == "final" or policy_mode == "final":
        # Contract goals schedule a dedicated kind='final' task (policy.schedule_final), so skip
        # intermediate/last code-task reviews to guarantee exactly one cross-vendor LLM review.
        if goal.get("contract"):
            return False
        tasks = [t for t in store.list_tasks(goal["goal_id"]) if t["status"] != "obsolete"]
        return bool(tasks and all(t["status"] == "verified" or t["task_id"] == task_id for t in tasks))
    # Milestone trigger 1: candidate meets or beats target_metric
    target = goal.get("target_metric")
    if target is not None and receipt.metric_value is not None and math.isfinite(receipt.metric_value):
        direction = goal.get("metric_direction", "higher")
        if (receipt.metric_value >= float(target)) if direction == "higher" else (receipt.metric_value <= float(target)):
            return True
    # Milestone trigger 2: this is the final unverified non-obsolete task
    tasks = [t for t in store.list_tasks(goal["goal_id"]) if t["status"] != "obsolete"]
    if tasks and all(t["status"] == "verified" or t["task_id"] == task_id for t in tasks):
        return True
    return False


def _parse_evidence_review_json(raw_text: str, _depth: int = 0) -> dict[str, Any] | None:
    """Parse structured JSON verdict from model output (raw JSON, JSONL stream, or markdown fence)."""
    if _depth > 3:
        return None
    text = (raw_text or "").strip()
    if not text:
        return None
    parsed: Any = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        extracted_texts: list[str] = []
        for line in text.split("\n"):
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if isinstance(obj.get("result"), str):
                extracted_texts.append(obj["result"])
            item = obj.get("item")
            if (
                isinstance(item, dict)
                and item.get("type") in ("agent_message", "message", "assistant_message")
                and isinstance(item.get("text"), str)
            ):
                extracted_texts.append(item["text"])
        if extracted_texts:
            return _parse_evidence_review_json(extracted_texts[-1], _depth=_depth + 1)
        if "```" in text:
            fenced_objs: list[dict[str, Any]] = []
            for part in text.split("```"):
                candidate = part.strip()
                if candidate.startswith("json"):
                    candidate = candidate[4:].strip()
                if candidate.startswith("{"):
                    try:
                        obj = json.loads(candidate)
                        if isinstance(obj, dict) and "verdict" in obj:
                            fenced_objs.append(obj)
                    except json.JSONDecodeError:
                        continue
            if len(fenced_objs) == 1:
                parsed = fenced_objs[0]
            elif len(fenced_objs) > 1:
                verdicts = {str(o.get("verdict") or "").strip().lower() for o in fenced_objs}
                if len(verdicts) == 1:
                    parsed = fenced_objs[-1]
                else:
                    return None
        if parsed is None:
            return None

    if isinstance(parsed, dict) and "verdict" not in parsed:
        if isinstance(parsed.get("result"), str):
            return _parse_evidence_review_json(parsed["result"], _depth=_depth + 1)
        item = parsed.get("item")
        if (
            isinstance(item, dict)
            and item.get("type") in ("agent_message", "message", "assistant_message")
            and isinstance(item.get("text"), str)
        ):
            return _parse_evidence_review_json(item["text"], _depth=_depth + 1)
    return parsed if isinstance(parsed, dict) else None


def _has_min_grounded_substance(snippet: str) -> bool:
    """Require >=6 non-whitespace chars and >=2 alphanumeric chars so trivial punctuation fragments never pass."""
    non_ws = sum(1 for ch in snippet if not ch.isspace())
    alnum = sum(1 for ch in snippet if ch.isalnum())
    return non_ws >= 6 and alnum >= 2


def _strip_unified_diff_prefixes(diff_text: str) -> str:
    """Strip a single leading unified-diff marker (+/-/space) per body line while preserving contiguous line order."""
    out_lines: list[str] = []
    for ln in diff_text.splitlines():
        if ln.startswith(("+++", "---", "@@", "diff --git", "index ")):
            out_lines.append(ln)
        elif ln and ln[0] in ("+", "-", " "):
            out_lines.append(ln[1:])
        else:
            out_lines.append(ln)
    return "\n".join(out_lines)


def _excerpt_is_grounded(excerpt: str, corpus: str, *, diff_excerpt: str = "") -> bool:
    """Verify that a claim's source_excerpt appears verbatim and contiguously in the exact reviewer payload."""
    ex = (excerpt or "").strip()
    if not corpus or not _has_min_grounded_substance(ex):
        return False
    if ex in corpus:
        return True
    if diff_excerpt and ex in _strip_unified_diff_prefixes(diff_excerpt):
        return True
    return False


MAX_EVIDENCE_REVIEW_INFRA_RETRIES = 3


def _run_independent_evidence_review(
    *,
    store: KapiStore,
    goal: dict[str, Any],
    ver_profile: _router.ModelProfile,
    attempt: dict[str, Any],
    cand_sha: str,
    receipt: _oracle.OracleReceipt,
    repo_root: Path,
    dispatch_fn: Callable[..., _router.ExecutionResult] = _router.dispatch_profile,
    verify_token: str | None = None,
) -> tuple[str, str | None, dict[str, Any]]:
    """Run a tool-free, cross-vendor Evidence Reviewer bounded by auxiliary budget.

    Returns ``(status, rejection_reason_or_none, review_metadata)`` where ``status`` is
    ``"approve"`` | ``"reject"`` | ``"defer"`` | ``"stale"``.
    - Approval requires a grounded, strictly upheld claim per ID, across all
      groups. Missing material gets one repair on the original candidate.
    - Transport, timeout, budget-cap, or JSON parse failures classify as ``"defer"`` (preserving
      the paid candidate and Oracle receipt without polluting ``falsified_route``); after
      ``MAX_EVIDENCE_REVIEW_INFRA_RETRIES`` consecutive infra failures, the goal escalates to ``needs_human``.
    - Verdict persistence is fenced by ``verify_token`` so expired/reclaimed review leases settle cost
      idempotently without ever overwriting a newer lease's verdict.
    """
    goal_id = goal["goal_id"]
    aid = attempt["attempt_id"]

    # 1. Idempotency: reuse already-persisted terminal evidence review ONLY if candidate SHA AND receipt fingerprint match
    rec_fp = _receipt_fingerprint(cand_sha, receipt)
    existing_er = attempt.get("evidence_review")
    prev_infra_failures = 0
    if (
        isinstance(existing_er, dict)
        and existing_er.get("candidate_commit") == cand_sha
        and existing_er.get("receipt_fingerprint") == rec_fp
    ):
        ex_status = str(existing_er.get("status") or "")
        if ex_status in ("approve", "reject"):
            return ex_status, existing_er.get("rejection_reason"), existing_er
        if ex_status == "defer":
            prev_infra_failures = int(existing_er.get("infra_failures") or 0)

    # 2. Enforce immutable cross-vendor & upstream identity recorded when the attempt was reserved
    persisted_gen_ident = str(attempt.get("generator_vendor") or "").strip()
    if _router.identities_conflict(persisted_gen_ident, ver_profile):
        return (
            "reject",
            f"verifier_same_upstream_as_generator:{ver_profile.vendor}",
            {"verifier_profile": ver_profile.name, "verifier_vendor": ver_profile.vendor},
        )

    def _early_defer(reason_code: str) -> tuple[str, str, dict[str, Any]]:
        if verify_token:
            store.release_verification_lease(aid, verify_token)
        return "defer", reason_code, {"verifier_profile": ver_profile.name}

    # 3. Preserve paid candidates during paused_budget / verifier_review_unavailable; route other inactive attempts through stale finalization
    fresh_goal = store.get_goal(goal_id)
    if _goal_preserves_inflight_candidates(fresh_goal):
        return _early_defer(f"goal_{fresh_goal['phase']}")
    if fresh_goal["phase"] != "active" or int(fresh_goal["revision"]) != int(attempt["goal_revision"]):
        return "stale", "stale_goal_revision", {"verifier_profile": ver_profile.name}

    # 4. Enforce hard-budget + true tool-free capability (or command_gate read-only sandbox):
    # reviewer misconfiguration escalates goal cleanly (preserving paid candidate)
    from . import readonly_review as _ro_review

    _rev_eligible, use_readonly_sandbox = _ro_review.is_reviewer_eligible(
        fresh_goal,
        ver_profile,
        is_default_dispatch=_wraps_callable(dispatch_fn, _router.dispatch_profile)
        and bool(cand_sha)
        and cand_sha != "no-git-commit",
    )
    cfg_err: str | None = None
    if _role_changed(fresh_goal, "reviewer", ver_profile):
        cfg_err = "reviewer_profile_changed"
    elif _has_wrapped_cycle(dispatch_fn):
        cfg_err = "verifier_review_cyclic_dispatch"
    elif not _rev_eligible:
        cfg_err = f"verifier_review_unsupported_profile:{ver_profile.name}"
    elif use_readonly_sandbox and not _router.profile_allowed_for_budget_policy(
        ver_profile, fresh_goal.get("budget_policy")
    ):
        cfg_err = f"verifier_review_budget_policy_unsupported:{ver_profile.name}"
    elif not _dispatch_accepts_kw(dispatch_fn, "enable_tools"):
        cfg_err = "verifier_review_dispatch_missing_enable_tools"
    elif _router.profile_is_paid(ver_profile) and not _dispatch_accepts_kw(dispatch_fn, "max_budget_usd"):
        cfg_err = "verifier_review_dispatch_missing_max_budget_usd"
    if cfg_err is not None:
        _escalate_reviewer_block(
            store,
            goal_id,
            blocked_code="verifier_review_config_error",
            blocked_message=f"Evidence reviewer misconfigured ({cfg_err}); paid candidate {cand_sha[:12]} preserved.",
            approval_title="Evidence reviewer misconfigured — fix verifier profile and resume",
            details={"attempt_id": aid, "candidate_commit": cand_sha, "error": cfg_err},
        )
        return _early_defer(cfg_err)

    if _wraps_callable(dispatch_fn, _router.dispatch_profile):
        readiness = _router.check_profile_readiness(
            ver_profile,
            role="worker" if use_readonly_sandbox else "reviewer",
            budget_policy=fresh_goal.get("budget_policy"),
        )
        if not readiness["ready"]:
            not_ready_code = f"verifier_not_ready:{readiness['detail']}"
            _escalate_reviewer_block(
                store,
                goal_id,
                blocked_code="verifier_review_unavailable",
                blocked_message=f"Evidence reviewer not ready ({readiness['detail']}); paid candidate {cand_sha[:12]} preserved.",
                approval_title="Evidence reviewer not ready — configure credentials/endpoint and resume",
                details={"attempt_id": aid, "candidate_commit": cand_sha, "error": not_ready_code},
            )
            return _early_defer(not_ready_code)

    # 5. Prepare review inputs before reserving budget. Only the diff is
    # excerpted. Each group includes its complete scenario materials.
    base_sha = attempt.get("base_commit") or ""
    diff_stat = ""
    diff_excerpt = ""
    diff_truncated = False
    if base_sha and cand_sha and cand_sha != "no-git-commit":
        try:
            args = ["diff", "--no-ext-diff", "--no-textconv", f"{base_sha}..{cand_sha}"]
            st_proc = _git([*args, "--stat"], repo_root)
            df_proc = _git(args, repo_root)
            if st_proc.returncode or df_proc.returncode:
                raise ValueError("git diff unavailable")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            _escalate_reviewer_block(
                store, goal_id, blocked_code="verifier_review_unavailable",
                blocked_message=f"Diff unavailable for {cand_sha[:12]}. Candidate preserved.",
                approval_title="Restore review materials before continuing",
                details={"attempt_id": aid, "error": str(exc)},
            )
            return _early_defer("verifier_review_diff_unavailable")
        full_diff_text = _oracle._redact(df_proc.stdout or "")
        diff_stat = _truncate_json_ascii_bytes(_oracle._redact(st_proc.stdout or ""), 1000)
        diff_excerpt = _truncate_json_ascii_bytes(full_diff_text, 4500)
        diff_truncated = len(diff_excerpt) < len(full_diff_text)

    receipt_summary = {
        "passed": receipt.passed,
        "exit_code": receipt.exit_code,
        "metric_value": receipt.metric_value,
        "oracle_version": receipt.oracle_version,
        "diff_truncated": diff_truncated,
        "stdout_tail": _truncate_json_ascii_bytes(_tail_utf8_bytes(receipt.stdout_tail or "", 1000), 1000),
        "stderr_tail": _truncate_json_ascii_bytes(_tail_utf8_bytes(receipt.stderr_tail or "", 500), 500),
    }
    receipt_summary_json = json.dumps(receipt_summary, ensure_ascii=False, indent=2)
    if use_readonly_sandbox:
        batch = None
        review_prompt = ""
        est_usd = _router.estimate_max_reservation_usd(ver_profile)
    else:
        from . import evidence

        try:
            batch = evidence.prepare(
                goal, receipt, rec_fp, attempt.get("review_groups") or {},
                candidate=cand_sha, profile=ver_profile, diff=diff_stat + "\n\n" + diff_excerpt,
                summary=receipt_summary_json,
            )
        except ValueError as exc:
            _escalate_reviewer_block(
                store, goal_id, blocked_code="verifier_review_config_error",
                blocked_message=f"Evidence cannot be reviewed: {exc}. Candidate {cand_sha[:12]} preserved.",
                approval_title="Resolve missing or oversized evidence before review",
                details={"attempt_id": aid, "error": str(exc)},
            )
            return _early_defer(str(exc))
        review_prompt = batch.prompt
        est_usd = _router.estimate_max_reservation_usd(
            ver_profile, max_input_tokens=batch.input_reservation, max_output_tokens=2_000
        )
    try:
        reservation = store.reserve_auxiliary_budget(
            goal_id=goal_id,
            provider=ver_profile.name,
            model=ver_profile.model,
            estimated_max_usd=est_usd,
            note=f"evidence_review:{aid}",
            expected_revision=int(attempt["goal_revision"]),
            require_dispatch_mark=True,
        )
    except BudgetExceededError as exc:
        if verify_token:
            store.handle_budget_block(
                goal_id=goal_id, expected_revision=int(attempt["goal_revision"]),
                estimated_needed_usd=est_usd, action_key=f"review:{aid}",
                verify_attempt=(aid, verify_token),
            )
        return _early_defer(f"verifier_review_budget_exceeded:{exc}")
    except ConflictError as exc:
        cur_g = store.get_goal(goal_id)
        if _goal_preserves_inflight_candidates(cur_g):
            return _early_defer(f"goal_{cur_g['phase']}")
        if cur_g["phase"] != "active" or int(cur_g["revision"]) != int(attempt["goal_revision"]):
            return "stale", "stale_goal_revision", {"verifier_profile": ver_profile.name}
        return _early_defer(f"verifier_review_contention:{exc}")

    aux_actual_usd: float | None = 0.0
    aux_budget_viol = False
    did_dispatch = False
    persisted_review: dict[str, Any] | None = None
    ret_status = "defer"
    ret_reason: str | None = "verifier_review_uninitialized"
    ret_meta: dict[str, Any] = {"verifier_profile": ver_profile.name}
    infra_fault_count = 0

    def _make_infra_defer(err_code: str) -> tuple[str, str, dict[str, Any]]:
        nonlocal infra_fault_count, persisted_review
        infra_fault_count = prev_infra_failures + 1
        meta_d = {
            "status": "defer",
            "candidate_commit": cand_sha,
            "receipt_fingerprint": rec_fp,
            "verifier_profile": ver_profile.name,
            "verifier_vendor": ver_profile.vendor,
            "infra_failures": infra_fault_count,
            "rejection_reason": err_code,
        }
        persisted_review = meta_d
        return "defer", err_code, meta_d

    settled_ok = False
    verdict_applied = True
    aux_usage_src: str | None = ""
    try:
        is_observe_rev = fresh_goal.get("budget_policy") == "observe"
        caller_cap = _extract_bound_kw(dispatch_fn, "max_budget_usd")
        eff_cap = max(0.0, min(float(caller_cap), est_usd)) if caller_cap is not None else est_usd
        with tempfile.TemporaryDirectory(prefix="kapi-evidence-review-") as review_dir:
            review_path = Path(review_dir)
            kw: dict[str, Any] = {"prompt": review_prompt, "cwd": review_path, "enable_tools": False}
            if _dispatch_accepts_kw(dispatch_fn, "max_budget_usd"):
                kw["max_budget_usd"] = None if is_observe_rev else eff_cap
            if is_observe_rev and _dispatch_accepts_kw(dispatch_fn, "enforce_budget_cap"):
                kw["enforce_budget_cap"] = False
            if _dispatch_accepts_kw(dispatch_fn, "timeout_sec"):
                caller_to = _extract_bound_kw(dispatch_fn, "timeout_sec")
                kw["timeout_sec"] = max(1, min(int(caller_to), 120)) if caller_to is not None else 120
            if not store.is_auxiliary_reservation_active(
                goal_id,
                reservation["reservation_id"],
                expected_revision=int(attempt["goal_revision"]),
                mark_dispatched=True,
                verify_attempt=(aid, verify_token) if verify_token else None,
                expected_review_absent=(aid, rec_fp),
            ):
                fresh_att_chk = store.get_attempt(aid)
                ex2 = fresh_att_chk.get("evidence_review")
                if (
                    isinstance(ex2, dict)
                    and ex2.get("candidate_commit") == cand_sha
                    and ex2.get("receipt_fingerprint") == rec_fp
                    and ex2.get("status") in ("approve", "reject")
                ):
                    ret_status, ret_reason, ret_meta = str(ex2["status"]), ex2.get("rejection_reason"), ex2
                else:
                    ret_status, ret_reason, ret_meta = (
                        "defer",
                        "verifier_review_stale_or_lease_expired",
                        {"verifier_profile": ver_profile.name},
                    )
            elif use_readonly_sandbox:
                did_dispatch = True
                contract_obj = goal.get("contract") or {}
                try:
                    ro_timeout = 300
                    if _dispatch_accepts_kw(dispatch_fn, "timeout_sec"):
                        caller_to = _extract_bound_kw(dispatch_fn, "timeout_sec")
                        if caller_to is not None:
                            ro_timeout = max(30, min(int(caller_to), 600))
                    gen_p = _router.resolve_profile(
                        goal["generator_profile"], _router.load_goal_profiles(repo_root)
                    )
                    ro_res = _ro_review.run_readonly_review(
                        title=str(goal.get("title") or goal_id),
                        objective=str(goal.get("objective") or ""),
                        candidates=[
                            _ro_review.RepoCandidate(
                                repo_key=repo_root.name,
                                repo_root=repo_root,
                                base_sha=base_sha or contract_obj.get("base_sha", ""),
                                candidate_sha=cand_sha,
                                change=contract_obj.get("change"),
                                spec_summary="\n".join(
                                    f"- {s['id']}: {s['text'][:240]}"
                                    for s in (contract_obj.get("scenarios") or [])
                                ),
                                frozen_sources=contract_obj.get("sources") or {},
                                oracle_summary=receipt_summary_json,
                            )
                        ],
                        verifier_profile=ver_profile,
                        generator_profile=gen_p,
                        timeout_sec=ro_timeout,
                        scenario_ids=list(contract_obj.get("scenario_ids") or []),
                    )
                    # Conservative reservation settlement for opaque CLI reviews (never fake $0.00 reported)
                    aux_actual_usd = None
                    aux_usage_src = "reserved"
                    persisted_review = {
                        "status": ro_res.verdict,
                        "candidate_commit": cand_sha,
                        "receipt_fingerprint": rec_fp,
                        "verifier_profile": ver_profile.name,
                        "verifier_vendor": ver_profile.vendor,
                        "reason": ro_res.summary,
                        "rejection_reason": ro_res.rejection_reason,
                        "readonly_review": ro_res.to_dict(),
                    }
                    ret_status = ro_res.verdict
                    ret_reason = ro_res.rejection_reason
                    ret_meta = persisted_review
                except Exception as exc:
                    aux_actual_usd = None
                    aux_usage_src = "reserved"
                    ret_status, ret_reason, ret_meta = _make_infra_defer(
                        f"readonly_review_exception:{exc}"
                    )
            else:
                did_dispatch = True
                res: _router.ExecutionResult | None = None
                dispatch_exc: Exception | None = None
                try:
                    res = dispatch_fn(ver_profile, **kw)
                except Exception as exc:
                    dispatch_exc = exc

                if dispatch_exc is not None:
                    aux_actual_usd = None
                    aux_usage_src = "reserved"
                    ret_status, ret_reason, ret_meta = _make_infra_defer(
                        f"verifier_review_exception:{dispatch_exc}"
                    )
                else:
                    assert res is not None
                    was_preflight_skip = not res.dispatched
                    err_lower = (res.error or "").lower()
                    if was_preflight_skip:
                        aux_actual_usd = 0.0
                        aux_budget_viol = False
                        aux_usage_src = ""
                        if not is_observe_rev and any(
                            tok in err_lower
                            for tok in (
                                "budget cap",
                                "budget ceiling",
                                "insufficient output headroom",
                                "exceeds conservative max_input_tokens",
                            )
                        ):
                            try:
                                cur_g = store.get_goal(goal_id)
                                if cur_g["phase"] == "active":
                                    store.pause_with_approval(
                                        goal_id=goal_id,
                                        expected_revision=int(cur_g["revision"]),
                                        phase="paused_budget",
                                        blocked_code="budget_cap_exceeded",
                                        blocked_message=f"Evidence review preflight blocked: {res.error}",
                                        approval_kind="budget_increase",
                                        approval_title="Evidence review preflight blocked by budget ceiling",
                                        details={"error": res.error, "attempt_id": aid},
                                    )
                            except ConflictError:
                                pass
                        ret_status, ret_reason, ret_meta = (
                            "defer",
                            f"verifier_review_preflight_skipped:{res.error or res.exit_code}",
                            {"verifier_profile": ver_profile.name},
                        )
                    else:
                        aux_budget_viol = False if is_observe_rev else (
                            "budget cap exceeded" in err_lower
                            or "budget cap reached" in err_lower
                            or "exceeded max_budget_usd" in err_lower
                            or (res.actual_usd is not None and res.actual_usd > eff_cap + 1e-9)
                        )
                        aux_actual_usd = res.actual_usd
                        aux_usage_src = _router.resolve_exec_usage_source_for_store(
                            res, actual_usd=aux_actual_usd
                        )
                        if aux_budget_viol:
                            # Budget cap violation pauses goal via settle_auxiliary_budget; preserve paid candidate via defer
                            ret_status, ret_reason, ret_meta = _make_infra_defer("verifier_review_budget_violation")
                        elif not res.ok:
                            ret_status, ret_reason, ret_meta = _make_infra_defer(
                                f"verifier_review_failed:{res.error or res.exit_code}"
                            )
                        else:
                            try:
                                parsed = _parse_evidence_review_json(res.output)
                            except Exception as exc:
                                parsed = None
                                parse_exc_str = str(exc)
                            else:
                                parse_exc_str = ""

                            if not isinstance(parsed, dict):
                                err_c = (
                                    f"verifier_review_parse_exception:{parse_exc_str}"
                                    if parse_exc_str
                                    else "verifier_review_invalid_json"
                                )
                                ret_status, ret_reason, ret_meta = _make_infra_defer(err_c)
                            else:
                                raw_verdict = parsed.get("verdict")
                                verdict = (
                                    raw_verdict.encode("utf-8", errors="replace").decode("utf-8").strip().lower()
                                    if isinstance(raw_verdict, str)
                                    else ""
                                )
                                if verdict not in ("approve", "reject"):
                                    ret_status, ret_reason, ret_meta = _make_infra_defer(
                                        f"verifier_review_invalid_verdict:{verdict or 'empty'}"
                                    )
                                else:
                                    ret_status, ret_reason, extra = evidence.assess(
                                        batch, parsed, _excerpt_is_grounded, diff_excerpt
                                    )
                                    persisted_review = {
                                        "status": ret_status,
                                        "candidate_commit": cand_sha,
                                        "receipt_fingerprint": rec_fp,
                                        "verifier_profile": ver_profile.name,
                                        "verifier_vendor": ver_profile.vendor,
                                        "verifier_model": ver_profile.model,
                                        "verdict": verdict,
                                        "rejection_reason": ret_reason,
                                        **extra,
                                    }
                                    ret_meta = persisted_review
    finally:
        atomic_oracle_rec: tuple[str, dict[str, Any]] | None = None
        if persisted_review is not None:
            # Save group progress with settlement under the same verification lease.
            persisted_review["groups"] = batch.state if batch is not None else {}
            rec_snap = receipt.to_dict()
            rec_snap["candidate_commit"] = cand_sha
            if persisted_review.get("status") == "approve":
                rec_snap["evidence_review"] = persisted_review
            elif persisted_review.get("status") == "reject":
                rec_snap["evidence_review"] = persisted_review
                rec_snap["passed"] = False
                rec_snap["rejection_reason"] = persisted_review.get("rejection_reason") or "verifier_rejected"
            # When status == 'defer', preserve original passed=True Oracle receipt (Fault Point 3) untouched!
            atomic_oracle_rec = (aid, rec_snap)
        try:
            verdict_applied = store.settle_auxiliary_budget(
                goal_id=goal_id,
                provider=ver_profile.name,
                model=ver_profile.model,
                reserved_usd=reservation["reserved_usd"],
                reserve_utc_day=reservation["utc_day"],
                actual_usd=aux_actual_usd,
                reservation_id=reservation["reservation_id"],
                note=f"evidence_review:{aid}",
                budget_violation=aux_budget_viol,
                evidence_review_record=(aid, persisted_review) if persisted_review is not None else None,
                oracle_receipt_record=atomic_oracle_rec,
                verify_attempt=(aid, verify_token) if (verify_token and persisted_review is not None) else None,
                usage_source=aux_usage_src,
            )
            settled_ok = True
        except Exception:
            if aux_budget_viol:
                _spool_pending_violation(
                    store,
                    goal_id,
                    {
                        "kind": "auxiliary",
                        "provider": ver_profile.name,
                        "model": ver_profile.model,
                        "reserved_usd": float(reservation["reserved_usd"]),
                        "reserve_utc_day": reservation["utc_day"],
                        "actual_usd": _finite_nonneg_usd(aux_actual_usd, float(reservation["reserved_usd"])),
                        "actual_estimated": not _is_measured_nonneg_usd(aux_actual_usd),
                        "usage_source": (
                            "reserved"
                            if (not _is_measured_nonneg_usd(aux_actual_usd) or aux_usage_src == "reserved")
                            else (aux_usage_src or "reported")
                        ),
                        "reservation_id": reservation["reservation_id"],
                        "note": f"evidence_review:{aid}",
                    },
                )
            raise

    if settled_ok and did_dispatch and persisted_review is not None and not verdict_applied:
        return "defer", "verifier_review_lease_lost", {"verifier_profile": ver_profile.name}

    if ret_status == "defer" and settled_ok and verdict_applied:
        if ret_meta.get("needs_human"):
            _escalate_reviewer_block(
                store, goal_id, blocked_code="verifier_review_unavailable",
                blocked_message=f"Evidence repair exhausted ({ret_reason}). Candidate {cand_sha[:12]} preserved.",
                approval_title="Resolve missing scenario evidence before continuing",
                details={"attempt_id": aid, "missing_ids": ret_meta["missing_ids"]},
            )
        elif infra_fault_count >= MAX_EVIDENCE_REVIEW_INFRA_RETRIES and not aux_budget_viol:
            try:
                cur_g = store.get_goal(goal_id)
                if cur_g["phase"] == "active":
                    store.pause_with_approval(
                        goal_id=goal_id,
                        expected_revision=int(cur_g["revision"]),
                        phase="needs_human",
                        blocked_code="verifier_review_unavailable",
                        blocked_message=(
                            f"Evidence reviewer failed {infra_fault_count} consecutive times "
                            f"({ret_reason}); paid candidate {cand_sha[:12]} preserved."
                        ),
                        approval_kind="blocked_escalation",
                        approval_title="Evidence reviewer unavailable — inspect verifier or resume",
                        details={
                            "attempt_id": aid,
                            "candidate_commit": cand_sha,
                            "infra_failures": infra_fault_count,
                            "last_error": ret_reason,
                        },
                    )
            except ConflictError:
                pass
        if verify_token:
            store.release_verification_lease(aid, verify_token)

    return ret_status, ret_reason, ret_meta


def _seal_snapshot(repo: Path, tree: Path, branch: str) -> dict[str, str] | None:
    """Capture the prospective Git tree, including modes, links, deletes and new files.

    Use a private copy so a transient lock on the attempt index cannot prevent
    recording the proof. Only the candidate commit's immutable tree can redeem it.
    """
    try:
        if not _verify_isolated_worktree_gitdir(repo, tree, branch)[0]:
            return None
        head = _git_hermetic_worktree(["--no-replace-objects", "rev-parse", "--verify", "HEAD"], tree)
        source = _git_hermetic_worktree(["rev-parse", "--git-path", "index"], tree)
        if head.returncode or source.returncode:
            return None
        index = tree / source.stdout.strip()
        if index.is_symlink() or not index.is_file():
            return None
        with tempfile.TemporaryDirectory(prefix="kapi-seal-") as tmp:
            private = Path(tmp) / "index"
            shutil.copyfile(index, private)
            for args in (["add", "-A"], ["write-tree"]):
                result = _git_hermetic_worktree(["--no-replace-objects", *args], tree, index_file=private)
                if result.returncode:
                    return None
            return {"head": head.stdout.strip(), "tree": result.stdout.strip()}
    except (OSError, subprocess.SubprocessError):
        return None


def _seal_commit_matches(repo: Path, head: str, proof: dict[str, str]) -> bool:
    """Fence changes between the worktree check and commit, including HEAD swaps."""
    try:
        result = _git_hermetic_worktree(
            ["--no-replace-objects", "show", "--no-patch", "--format=%T%x00%P", head, "--"], repo,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    tree, sep, parents = result.stdout.strip().partition("\0")
    return (result.returncode == 0 and bool(sep) and tree == proof.get("tree")
            and proof.get("head") in (head, parents))


def _worktree_progress(tree: Path, base_sha: str) -> str | None:
    """Hash bounded, observable edits rather than timestamps or a worker's prose."""
    paths: set[str] = set()
    try:
        for args in (
            ["diff", "--name-only", "--no-ext-diff", "--no-textconv", "-z", base_sha, "--"],
            ["ls-files", "--others", "--exclude-standard", "-z"],
        ):
            result = _git_hermetic_worktree(args, tree, timeout=5)
            if result.returncode:
                return None
            paths.update(filter(None, result.stdout.split("\0")))
        if not paths or len(paths) > 256:
            return None
        digest = hashlib.sha256()
        remaining = 8 * 1024 * 1024
        root = tree.resolve()
        for relative in sorted(paths):
            path = tree / relative
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                return None
            digest.update(os.fsencode(relative) + b"\0")
            if not path.exists():
                digest.update(b"deleted\0")
                continue
            if not path.is_file() or path.stat().st_size > remaining:
                return None
            with path.open("rb") as stream:
                data = stream.read(remaining + 1)
            remaining -= len(data)
            if remaining < 0:
                return None
            digest.update(hashlib.sha256(data).digest())
        return digest.hexdigest()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None


def _progress_callback(
    store: KapiStore, attempt: dict[str, Any], tree: Path,
    base_sha: str, window: float,
) -> Callable[[], bool]:
    """A CLI can keep running within its fixed authorization while it makes new edits."""
    aid, lease = attempt["attempt_id"], attempt["lease_token"]
    end = float(attempt["dispatch_deadline"])
    expires = float(attempt["lease_expires_at"])
    seen = {_worktree_progress(tree, base_sha)}
    next_sample = time.time() + min(30, window / 4)

    def poll() -> bool:
        nonlocal expires, next_sample
        if not store.dispatch_owned(aid, lease):
            return False
        now = time.time()
        if now < next_sample or expires >= end:
            return True
        next_sample = now + min(30, window / 4)
        digest = _worktree_progress(tree, base_sha)
        if digest is None or digest in seen:
            return store.dispatch_owned(aid, lease)
        try:
            row = store.renew_lease(aid, lease, extend_sec=window, progress_digest=digest)
        except ConflictError:
            return False
        expires = float(row["lease_expires_at"])
        seen.add(digest)
        return True

    return poll


def _measure_baseline(store, goal, runner):
    """Measure the original revision only. A failing new requirement is not a bad measurement."""
    gid = goal["goal_id"]
    if goal.get("baseline") or goal["target_metric"] is None or not goal.get("base_sha"):
        return None
    with _goal_git_lock(store, gid):
        current = store.get_goal(gid)
        if current["baseline"]:
            return None
        if current["phase"] != "active" or current["revision"] != goal["revision"]:
            return {"ok":True, "action":"baseline_superseded","goal_id":gid}
        sha = goal["base_sha"]
        try:
            result = _run_oracle_on_clean_commit(
                repo_root=Path(goal["repo_root"]),candidate_commit=sha,base_commit=sha,goal=goal,
                oracle_cmd=goal["oracle_cmd"],oracle_version=goal["oracle_version"],
                protected_paths=goal["protected_paths"],protected_hashes=goal["protected_hashes"],
                holdout_dir=goal.get("holdout_dir") or None, holdout_hashes=goal["holdout_hashes"],
                oracle_fn=runner,
            )
            receipt = result.to_dict()
            receipt["candidate_commit"] = sha
            if goal.get("contract"):
                _oracle.validate_receipt(goal["contract"],receipt,scope="baseline",candidate_commit=sha)
            if result.exit_code or result.metric_value is None or not math.isfinite(result.metric_value):
                raise ValueError(result.rejection_reason or "missing_baseline_metric")
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            with store._tx() as conn:
                conn.execute("UPDATE goals SET baseline_tries=baseline_tries+1 WHERE goal_id=? AND revision=?",(gid,goal["revision"]))
            action = "baseline_retry"
            if current["baseline_tries"] >= 2:
                store.update_goal_phase(gid,expected_revision=goal["revision"],phase="needs_human",
                                        blocked_code="baseline_failed",blocked_message=str(exc))
                action = "needs_human"
            return {"ok":True,"action":action,"goal_id":gid,"reason":str(exc)}
        with store._tx() as conn:
            conn.execute("UPDATE goals SET baseline_json=? WHERE goal_id=? AND revision=? AND phase='active'",
                         (json.dumps(receipt),gid,goal["revision"]))
            store._append_event(conn,gid,"baseline.measured",{"sha":sha,"metric":result.metric_value})
    return None


def _verify_existing(store, goal, task, dispatch_fn, profiles, oracle_fn):
    """Schedule verification on the exact working commit without invoking a writer."""
    gid = goal["goal_id"]
    latest = store.get_latest_checkpoint(gid)
    sha = latest["commit_sha"] if latest else goal["base_sha"]
    if task["kind"] == "final" and task["description"] != sha:
        with store._tx() as conn:
            conn.execute("UPDATE tasks SET status='obsolete' WHERE task_id=? AND status='pending'",(task["task_id"],))
        return {"ok":False,"goal_id":gid,"action":"stale_acceptance"}
    try:
        attempt = store.reserve_attempt(goal_id=gid,task_id=task["task_id"],provider="oracle",
            model=goal["oracle_version"],estimated_max_usd=0.0,base_commit=sha,
            expected_revision=goal["revision"],
            generator_vendor=_router.canonical_profile_identity(_router.resolve_profile(goal["generator_profile"],profiles)))
        aid = attempt["attempt_id"]
    except ConflictError as exc:
        return {"ok":True,"goal_id":gid,"action":"conflict","reason":str(exc)}
    result = reconcile_goal(store,gid,oracle_runner=oracle_fn,profiles=profiles,dispatch_fn=dispatch_fn)
    att = store.get_attempt(aid)
    state = store.get_goal(gid)
    return {"ok":True,"goal_id":gid,"action":"goal_verified" if state["phase"]=="verified" else
            ("verification_deferred" if att["status"]=="verifying" else att["status"]),
            "attempt_id":aid,"phase":state["phase"],"reconciled":result["actions"]}


def _check_changed_paths(repo, goal, task, base, candidate):
    if not goal.get("contract"):
        return
    status = _git(["diff","--no-renames","--name-only","-z",base,candidate,"--"],repo)
    if status.returncode:
        raise ValueError("scope_check_failed")
    contracts.check_paths(goal["contract"],[p for p in status.stdout.split("\0") if p],task["write_scopes"])


def run_tick(
    store: KapiStore,
    goal_id: str,
    *,
    profiles: dict[str, _router.ModelProfile] | None = None,
    worktree_base: Path | None = None,
    lease_ttl_sec: float = 900.0,
    dispatch_fn: Callable[..., _router.ExecutionResult] = _router.dispatch_profile,
    oracle_fn: Callable[..., _oracle.OracleReceipt] = _oracle.run_oracle,
    replan_fn: Callable[..., list[dict[str, Any]]] | None = _autonomous_replan,
    max_replans: int = 3,
    use_worktree: bool = True,
    orca_client: Any = None,
) -> dict[str, Any]:
    """Execute one deterministic outer-loop tick for a goal."""
    _g_init = store.get_goal(goal_id)
    if (_g_init.get("contract") or {}).get("allow_kapi_source_edits"):
        contracts.assert_external_kapi_install(_g_init["repo_root"])
    if _g_init.get("execution_runtime") == "orca":
        from . import external_backend as _ext_backend

        return _ext_backend.tick_orca_goal(
            store,
            goal_id,
            profiles=profiles,
            worktree_base=worktree_base,
            lease_ttl_sec=lease_ttl_sec,
            oracle_fn=oracle_fn,
            dispatch_fn=dispatch_fn,
            orca_client=orca_client,
        )
    if _should_drain_learning_hot_path(store, str(store.get_goal(goal_id)["repo_root"])):
        learning.optional(learning.drain, store, str(store.get_goal(goal_id)["repo_root"]))
    if profiles is None:
        profiles = _router.load_goal_profiles(store.get_goal(goal_id)["repo_root"])
    reconcile_res = reconcile_goal(
        store, goal_id, oracle_runner=oracle_fn, profiles=profiles, dispatch_fn=dispatch_fn
    )
    if reconcile_res.get("branch_clean") is False:
        return {
            "ok": True,
            "goal_id": goal_id,
            "action": "branch_reconcile_retry",
            "reconciled": reconcile_res["actions"],
        }
    goal = store.get_goal(goal_id)
    if goal.get("wait_kind") == "daily":
        return {
            "ok": True, "action": "daily_wait", "goal_id": goal_id,
            "wake_at": goal["wake_at"], "action_key": goal["wait_action_key"],
        }
    if _has_wrapped_cycle(dispatch_fn):
        return {
            "ok": True,
            "goal_id": goal_id,
            "action": "config_error",
            "error": "cyclic_dispatch_wrapper",
        }

    if goal["phase"] != "active":
        return {
            "ok": True,
            "goal_id": goal_id,
            "action": "idle",
            "phase": goal["phase"],
            "reconciled": reconcile_res["actions"],
        }

    if goal.get("contract") and not goal["start_key"]:
        return {"ok":True,"goal_id":goal_id,"action":"awaiting_start"}
    if goal.get("contract") and not use_worktree:
        return {"ok":False,"goal_id":goal_id,"action":"isolated_worktree_required"}
    baseline_result = _measure_baseline(store, goal, oracle_fn)
    if baseline_result:
        return baseline_result
    goal = store.get_goal(goal_id)
    if goal.get("contract"):
        _ensure_goal_branch(Path(goal["repo_root"]),goal["base_sha"],goal["goal_branch"])
        policy.schedule_final(store,goal)
    ready = store.list_ready_tasks(goal_id)
    if goal.get("contract"):
        if ready and ready[0]["kind"] in ("final","verify"):
            return _verify_existing(store,goal,ready[0],dispatch_fn,profiles,oracle_fn)
    # Enforce cross-vendor invariant before any work is dispatched or replanned
    try:
        gen_profile, ver_profile = _router.assert_cross_vendor(
            goal["generator_profile"], goal["verifier_profile"], profiles=profiles
        )
    except _router.RouterError as exc:
        return {
            "ok": True,
            "goal_id": goal_id,
            "action": "config_error",
            "error": str(exc),
        }
    if _role_changed(goal, "reviewer", ver_profile):
        return {"ok":False,"goal_id":goal_id,"action":"config_error","error":"reviewer_profile_changed"}
    if goal.get("profile_hash") and _router.profile_fingerprint(gen_profile) != goal["profile_hash"]:
        return {"ok":False,"goal_id":goal_id,"action":"config_error","error":"worker_profile_changed"}
    if _router.profile_is_paid(gen_profile) and not _dispatch_accepts_kw(dispatch_fn, "max_budget_usd"):
        return {
            "ok": True,
            "goal_id": goal_id,
            "action": "config_error",
            "error": "dispatch_missing_max_budget_usd",
        }
    if str(goal.get("verifier_review_mode") or "off").strip().lower() != "off":
        from . import readonly_review as _ro_review

        _tick_rev_ok, _tick_ro_sbx = _ro_review.is_reviewer_eligible(
            goal, ver_profile, is_default_dispatch=_wraps_callable(dispatch_fn, _router.dispatch_profile)
        )
        if not _tick_rev_ok:
            return {
                "ok": True,
                "goal_id": goal_id,
                "action": "config_error",
                "error": f"verifier_review_unsupported_profile:{ver_profile.name}",
            }
        if not _dispatch_accepts_kw(dispatch_fn, "enable_tools"):
            return {
                "ok": True,
                "goal_id": goal_id,
                "action": "config_error",
                "error": "verifier_review_dispatch_missing_enable_tools",
            }
        if _router.profile_is_paid(ver_profile) and not _dispatch_accepts_kw(dispatch_fn, "max_budget_usd"):
            return {
                "ok": True,
                "goal_id": goal_id,
                "action": "config_error",
                "error": "verifier_review_dispatch_missing_max_budget_usd",
            }

    if gen_profile.adapter == "handoff" and (ready or store.has_inflight_attempts(goal_id)):
        # Interactive work is explicitly exported. A daemon cannot authorize
        # the desktop or replay its request, even with a custom dispatch_fn.
        return {"ok": True, "goal_id": goal_id,
                "action": "awaiting_handoff" if store.has_inflight_attempts(goal_id) else "handoff_required"}
    # Fail-fast readiness check before reserving budget or consuming task retries
    if ready and _wraps_callable(dispatch_fn, _router.dispatch_profile):
        readiness = _router.check_profile_readiness(gen_profile,budget_policy=goal["budget_policy"])
        if not readiness["ready"]:
            return {
                "ok": False,
                "goal_id": goal_id,
                "action": "provider_not_ready",
                "reason": readiness["detail"],
            }
        if str(goal.get("verifier_review_mode") or "off").strip().lower() != "off":
            ver_ready = _router.check_profile_readiness(
                ver_profile,
                role="worker" if _tick_ro_sbx else "reviewer",
                budget_policy=goal.get("budget_policy"),
            )
            if not ver_ready["ready"]:
                return {
                    "ok": False,
                    "goal_id": goal_id,
                    "action": "provider_not_ready",
                    "reason": f"verifier:{ver_ready['detail']}",
                }

    if not ready:
        all_tasks_snapshot = store.list_tasks(goal_id)
        known_task_ids = {t["task_id"] for t in all_tasks_snapshot}
        tasks = [t for t in all_tasks_snapshot if t["status"] != "obsolete"]
        if tasks and all(t["status"] == "verified" for t in tasks):
            if goal.get("contract"):
                return {"ok":True,"goal_id":goal_id,"action":"acceptance_pending"}
            # All tasks verified, yet target_metric still not reached -> try autonomous replan first
            replanned = _try_autonomous_replan(
                store,
                goal,
                gen_profile,
                "target_metric_unreached",
                known_task_ids=known_task_ids,
                max_replans=max_replans,
                replan_fn=replan_fn,
                dispatch_fn=dispatch_fn,
            )
            if replanned is not None:
                return replanned
            fresh_goal = store.get_goal(goal_id)
            if fresh_goal["phase"] != "active":
                return {"ok": True, "goal_id": goal_id, "action": "idle", "phase": fresh_goal["phase"]}
            if store.list_ready_tasks(goal_id) or int(fresh_goal["revision"]) != int(goal["revision"]):
                return {"ok": True, "goal_id": goal_id, "action": "replan_superseded"}
            if (
                store.has_inflight_attempts(goal_id)
                or store.has_open_auxiliary_reservation(goal_id)
                or store.get_budget_snapshot(goal_id).total_reserved_usd > 0
            ):
                return {"ok": True, "goal_id": goal_id, "action": "replan_waiting_inflight"}
            try:
                store.pause_with_approval(
                    goal_id=goal_id,
                    expected_revision=fresh_goal["revision"],
                    phase="needs_human",
                    blocked_code="target_metric_unreached",
                    blocked_message=(
                        f"All tasks verified, but best_metric={fresh_goal['best_metric']} has not reached "
                        f"target_metric={fresh_goal['target_metric']}."
                    ),
                    approval_kind="scope_change",
                    approval_title="All tasks verified without reaching target metric — replan or accept",
                    details={"best_metric": fresh_goal["best_metric"], "target_metric": fresh_goal["target_metric"]},
                    require_no_ready_tasks=True,
                )
            except ConflictError:
                return {"ok": True, "goal_id": goal_id, "action": "replan_superseded"}
            return {"ok": True, "goal_id": goal_id, "action": "needs_human", "reason": "target_metric_unreached"}
        # If no task is currently in_progress and there are failed tasks (even if downstream tasks
        # remain pending on failed deps), try autonomous replan before escalating.
        if tasks and not any(t["status"] == "in_progress" for t in tasks) and any(
            t["status"] == "failed" for t in tasks
        ):
            replanned = _try_autonomous_replan(
                store,
                goal,
                _router.resolve_profile(goal["planner_profile"],profiles) if goal["planner_profile"] else gen_profile,
                "tasks_exhausted",
                known_task_ids=known_task_ids,
                max_replans=max_replans,
                replan_fn=replan_fn,
                dispatch_fn=dispatch_fn,
            )
            if replanned is not None:
                return replanned
            fresh_goal = store.get_goal(goal_id)
            if fresh_goal["phase"] != "active":
                return {"ok": True, "goal_id": goal_id, "action": "idle", "phase": fresh_goal["phase"]}
            if store.list_ready_tasks(goal_id) or int(fresh_goal["revision"]) != int(goal["revision"]):
                return {"ok": True, "goal_id": goal_id, "action": "replan_superseded"}
            if (
                store.has_inflight_attempts(goal_id)
                or store.has_open_auxiliary_reservation(goal_id)
                or store.get_budget_snapshot(goal_id).total_reserved_usd > 0
            ):
                return {"ok": True, "goal_id": goal_id, "action": "replan_waiting_inflight"}
            try:
                store.pause_with_approval(
                    goal_id=goal_id,
                    expected_revision=fresh_goal["revision"],
                    phase="needs_human",
                    blocked_code="tasks_exhausted",
                    blocked_message="Remaining tasks are failed or blocked by failed upstream dependencies.",
                    approval_kind="blocked_escalation",
                    approval_title="Tasks exhausted/blocked — replan or accept best checkpoint",
                    details={"best_metric": fresh_goal["best_metric"]},
                    require_no_ready_tasks=True,
                )
            except ConflictError:
                return {"ok": True, "goal_id": goal_id, "action": "replan_superseded"}
            return {"ok": True, "goal_id": goal_id, "action": "needs_human", "reason": "tasks_exhausted"}
        # If no task is in_progress, none failed, yet pending tasks remain permanently blocked
        # (e.g. depending on obsoleted or cyclic tasks), escalate cleanly instead of spinning.
        if tasks and not any(t["status"] == "in_progress" for t in tasks) and any(
            t["status"] == "pending" for t in tasks
        ):
            try:
                store.pause_with_approval(
                    goal_id=goal_id,
                    expected_revision=goal["revision"],
                    phase="needs_human",
                    blocked_code="tasks_blocked",
                    blocked_message="Pending tasks cannot become ready (unsatisfiable or obsolete dependencies).",
                    approval_kind="blocked_escalation",
                    approval_title="Pending tasks blocked by unsatisfiable dependencies — replan or resolve",
                    details={"best_metric": goal["best_metric"]},
                    require_no_ready_tasks=True,
                )
            except ConflictError:
                return {"ok": True, "goal_id": goal_id, "action": "replan_superseded"}
            return {"ok": True, "goal_id": goal_id, "action": "needs_human", "reason": "tasks_blocked"}
        return {
            "ok": True,
            "goal_id": goal_id,
            "action": "no_ready_tasks",
            "phase": goal["phase"],
            "reconciled": reconcile_res["actions"],
        }

    task = ready[0]
    repo_root = Path(goal["repo_root"])
    if not _router.profile_allowed_for_budget_policy(gen_profile, goal.get("budget_policy", "hard")):
        if (
            store.has_inflight_attempts(goal_id)
            or store.has_open_auxiliary_reservation(goal_id)
            or store.get_budget_snapshot(goal_id).total_reserved_usd > 0
        ):
            return {"ok": True, "goal_id": goal_id, "action": "budget_waiting_inflight"}
        try:
            store.pause_with_approval(
                goal_id=goal_id,
                expected_revision=goal["revision"],
                phase="needs_human",
                blocked_code="unsupported_hard_budget_worker",
                blocked_message=(
                    f"Generator profile {gen_profile.name!r} ({gen_profile.adapter}) cannot enforce a hard "
                    "per-attempt spending cap under budget_policy='hard'. Create the goal with --budget-policy soft "
                    "to authorize metered CLI execution, or switch to an OpenAI-compatible HTTP / $0 local profile."
                ),
                approval_kind="blocked_escalation",
                approval_title=f"Uncapped paid CLI worker {gen_profile.name!r} requires human intervention",
                details={
                    "generator_profile": gen_profile.name,
                    "adapter": gen_profile.adapter,
                    "budget_policy": goal.get("budget_policy", "hard"),
                },
            )
        except ConflictError:
            return {"ok": True, "goal_id": goal_id, "action": "conflict"}
        return {
            "ok": True,
            "goal_id": goal_id,
            "action": "needs_human",
            "reason": "unsupported_hard_budget_worker",
        }
    est_usd = _router.estimate_max_reservation_usd(gen_profile)

    if use_worktree:
        _ensure_goal_branch(repo_root, goal.get("base_sha") or goal["base_branch"], goal["goal_branch"])

    can_observe = (
        use_worktree and gen_profile.adapter in ("cli", "openai_compat")
        and _router._protocol(gen_profile) != "t3"
        and _dispatch_accepts_kw(dispatch_fn, "progress_callback")
        and lease_ttl_sec >= 30
    )
    frozen_skill = (
        learning.optional(learning.selection, store, goal, task, gen_profile, "worker")
        if self_evolution_hot_path_enabled()
        else None
    )
    window = lease_ttl_sec * 2 / 3 if can_observe else lease_ttl_sec
    try:
        attempt = store.reserve_attempt(
            goal_id=goal_id,
            task_id=task["task_id"],
            provider=gen_profile.name,
            model=gen_profile.model,
            estimated_max_usd=est_usd,
            lease_ttl_sec=lease_ttl_sec,
            initial_lease_sec=window,
            generator_vendor=_router.canonical_profile_identity(gen_profile),
            expected_revision=goal["revision"],
            expected_profile_hash=_router.profile_fingerprint(gen_profile),
        )
    except BudgetExceededError:
        return store.handle_budget_block(
            goal_id=goal_id, expected_revision=goal["revision"],
            estimated_needed_usd=est_usd, action_key=f"worker:{task['task_id']}",
        )
    except ConflictError as exc:
        return {"ok": False, "goal_id": goal_id, "action": "conflict", "reason": str(exc)}

    aid = attempt["attempt_id"]
    lease = attempt["lease_token"]
    wt_path: Path | None = None
    scratch_dir: Path | None = None
    attempt_branch: str | None = None
    base_sha: str | None = None
    pending_budget_viol: _PendingWorkerBudgetViolation | None = None

    try:
        if use_worktree:
            base_dir = worktree_base or (_legacy.home_dir() / "v3-worktrees")
            planned_wt = base_dir / goal_id / aid
            planned_branch = f"kapi-v3-att/{goal_id}/{aid}"
            base_sha = _git(["rev-parse", goal["goal_branch"]], repo_root).stdout.strip()
            # Persist deterministic worktree path BEFORE git worktree add so crash never orphans
            with store._tx() as conn:
                conn.execute(
                    """
                    UPDATE attempts SET worktree_path = ?, attempt_branch = ?, base_commit = ?
                    WHERE attempt_id = ?
                    """,
                    (str(planned_wt), planned_branch, base_sha, aid),
                )
            wt_path, attempt_branch, actual_base_sha = _create_attempt_worktree(
                repo_root, goal_id, aid, goal["goal_branch"], worktree_base=worktree_base
            )
            if actual_base_sha and actual_base_sha != base_sha:
                base_sha = actual_base_sha
                with store._tx() as conn:
                    conn.execute(
                        "UPDATE attempts SET base_commit = ? WHERE attempt_id = ?",
                        (base_sha, aid),
                    )
            exec_cwd = wt_path
        else:
            exec_cwd = repo_root
            base_sha = _git_head(repo_root)
            if base_sha:
                with store._tx() as conn:
                    conn.execute(
                        "UPDATE attempts SET base_commit = ? WHERE attempt_id = ?",
                        (base_sha, aid),
                    )

        falsified = store.list_evidence(goal_id, kind="falsified_route", limit=8)
        prior_attempts = store.list_task_attempts(task["task_id"], limit=5)
        snapshot_exposed = False
        if goal.get("contract"):
            contracts.expose_snapshot(goal["contract"],exec_cwd)
            snapshot_exposed = True
        scratch_dir = Path(tempfile.mkdtemp(prefix=f"kapi-scratch-{aid}-")).resolve()
        prompt = _build_worker_prompt(
            goal,
            task,
            falsified,
            prior_attempts=prior_attempts,
            adapter=gen_profile.adapter,
            scratch_dir=scratch_dir,
        )

        if _has_wrapped_cycle(dispatch_fn):
            shutil.rmtree(scratch_dir, ignore_errors=True)
            store.fail_attempt(
                attempt_id=aid,
                reason="cyclic_dispatch_wrapper",
                actual_usd=0.0,
            )
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "worker_failed",
                "error": "cyclic_dispatch_wrapper",
            }
        is_observe_goal = goal.get("budget_policy") == "observe"
        dispatch_kwargs: dict[str, Any] = {"prompt": prompt, "cwd": exec_cwd}
        if _dispatch_accepts_kw(dispatch_fn, "scratch_dir"):
            dispatch_kwargs["scratch_dir"] = scratch_dir
        caller_cap = _extract_bound_kw(dispatch_fn, "max_budget_usd")
        eff_attempt_cap = max(0.0, min(float(caller_cap), est_usd)) if caller_cap is not None else est_usd
        if _dispatch_accepts_kw(dispatch_fn, "max_budget_usd") or _dispatch_accepts_kw(dispatch_fn, "timeout_sec"):
            remaining_lease = float(attempt["lease_expires_at"]) - time.time()
            if remaining_lease <= 2.0:
                store.fail_attempt(
                    attempt_id=aid,
                    reason="lease_expired_before_dispatch",
                    actual_usd=0.0,
                    timed_out=True,
                )
                return {
                    "ok": True,
                    "goal_id": goal_id,
                    "attempt_id": aid,
                    "action": "worker_failed",
                    "error": "lease_expired_before_dispatch",
                }
            if _dispatch_accepts_kw(dispatch_fn, "max_budget_usd"):
                dispatch_kwargs["max_budget_usd"] = None if is_observe_goal else eff_attempt_cap
            if is_observe_goal and _dispatch_accepts_kw(dispatch_fn, "enforce_budget_cap"):
                dispatch_kwargs["enforce_budget_cap"] = False
            if _dispatch_accepts_kw(dispatch_fn, "timeout_sec"):
                # The process deadline never changes. A shorter revocable
                # lease is periodically checked only by capable CLI runners.
                lease_timeout = max(1, int(attempt["dispatch_deadline"] - time.time()) - 5)
                caller_timeout = _extract_bound_kw(dispatch_fn, "timeout_sec")
                dispatch_kwargs["timeout_sec"] = (
                    max(1, min(int(caller_timeout), lease_timeout))
                    if caller_timeout is not None
                    else lease_timeout
                )
        thread = _router._protocol(gen_profile) == "t3"
        with store._tx() as conn:
            conn.execute("UPDATE attempts SET external_kind=?,profile_hash=? WHERE attempt_id=?",
                          ("t3" if thread else None, _router.profile_fingerprint(gen_profile),aid))
        if thread:
            from . import external
            dispatch_kwargs.update(attempt_id=aid,session_path=external.session_path(store,aid))
        if can_observe and base_sha:
            dispatch_kwargs["progress_callback"] = _progress_callback(
                store, attempt, exec_cwd, base_sha, window
            )
        elif not thread and _dispatch_accepts_kw(dispatch_fn, "progress_callback"):
            dispatch_kwargs["progress_callback"] = lambda: store.dispatch_owned(aid, lease)
        try:
            store.mark_attempt_running(aid, lease)
        except ConflictError:
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "lease_expired_before_dispatch",
            }
        def _audit_early_exit_capability(
            *,
            dispatched: bool,
            uncertain: bool,
            actual_usd: float | None,
            budget_overrun: bool = False,
        ) -> None:
            nonlocal snapshot_exposed
            if not (dispatched and isinstance(frozen_skill, str) and frozen_skill.startswith("exp:")):
                return
            if use_worktree and not _verify_isolated_worktree_gitdir(repo_root, exec_cwd, attempt_branch)[0]:
                from . import experience as _exp

                learning.optional(
                    _exp.observe_experience_dispatch,
                    store,
                    goal["repo_root"],
                    aid,
                    dispatched=True,
                    uncertain=uncertain,
                    actual_usd=actual_usd,
                    outcome="counterexample",
                )
                return
            if snapshot_exposed and goal.get("contract"):
                snapshot_exposed = False
                try:
                    contracts.verify_and_remove_exposed_snapshot(goal["contract"], exec_cwd)
                except contracts.SnapshotCleanupError:
                    from . import experience as _exp

                    learning.optional(
                        _exp.observe_experience_dispatch,
                        store,
                        goal["repo_root"],
                        aid,
                        dispatched=True,
                        uncertain=uncertain if budget_overrun else True,
                        actual_usd=actual_usd,
                        outcome="cost_overrun" if budget_overrun else "failed",
                    )
                    return
                except (ValueError, OSError):
                    from . import experience as _exp

                    learning.optional(
                        _exp.observe_experience_dispatch,
                        store,
                        goal["repo_root"],
                        aid,
                        dispatched=True,
                        uncertain=uncertain,
                        actual_usd=actual_usd,
                        outcome="counterexample",
                    )
                    return
            learning.optional(
                learning.verify_worktree_capability,
                store,
                goal["repo_root"],
                frozen_skill,
                aid,
                exec_cwd,
                base_sha,
            )
            if budget_overrun:
                from . import experience as _exp

                learning.optional(
                    _exp.observe_experience_dispatch,
                    store,
                    goal["repo_root"],
                    aid,
                    dispatched=True,
                    uncertain=uncertain,
                    actual_usd=actual_usd,
                    outcome="cost_overrun",
                )

        if frozen_skill:
            dispatch_kwargs["prompt"] = learning.optional(
                learning.inject, store, goal, task, gen_profile, "worker", aid,
                prompt, frozen_skill, default=prompt,
            )
        if not store.dispatch_owned(aid, lease):
            if frozen_skill:
                learning.optional(
                    learning.observe,
                    store,
                    goal["repo_root"],
                    aid,
                    _router.ExecutionResult(
                        False,
                        "",
                        1,
                        gen_profile.name,
                        gen_profile.model,
                        error="lease_expired_before_dispatch",
                        actual_usd=0.0,
                        dispatched=False,
                    ),
                )
            store.fail_attempt(
                attempt_id=aid,
                reason="lease_expired_before_dispatch",
                actual_usd=0.0,
                timed_out=True,
            )
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "lease_expired_before_dispatch",
                "reason": "lease_expired_before_dispatch",
            }
        scratch_cleaned = True
        try:
            exec_res = dispatch_fn(gen_profile, **dispatch_kwargs)
        except Exception:
            if isinstance(frozen_skill, str) and frozen_skill.startswith("exp:"):
                from . import experience as _exp_exc

                learning.optional(
                    _exp_exc.observe_experience_dispatch,
                    store,
                    goal["repo_root"],
                    aid,
                    dispatched=True,
                    uncertain=True,
                    actual_usd=None,
                )
                _audit_early_exit_capability(
                    dispatched=True,
                    uncertain=True,
                    actual_usd=None,
                    budget_overrun=False,
                )
            raise
        finally:
            # Zero-Trust invariant: ALWAYS destroy $KAPI_SCRATCH_DIR BEFORE Oracle runs
            # and verify complete removal (fail-closed checked right after budget/lease guards).
            scratch_cleaned = _destroy_scratch_dir(scratch_dir)
        if frozen_skill:
            learning.optional(learning.observe, store, goal["repo_root"], aid, exec_res)

        # Evaluate budget violation & persist measured usage IMMEDIATELY BEFORE any Git inspection
        # so a Git exception can never discard an overrun or measured spend.
        err_lower = (exec_res.error or "").lower()
        is_budget_violation = False if is_observe_goal else (
            "budget cap exceeded" in err_lower
            or "budget cap reached" in err_lower
            or "exceeded max_budget_usd" in err_lower
            or (exec_res.actual_usd is not None and exec_res.actual_usd > eff_attempt_cap + 1e-9)
        )
        was_preflight_skip = not exec_res.dispatched
        settle_actual = exec_res.actual_usd
        exec_usage_src = _router.resolve_exec_usage_source_for_store(
            exec_res, actual_usd=0.0 if was_preflight_skip else settle_actual
        )

        if is_budget_violation:
            has_budget_marker = any(
                m in err_lower
                for m in (
                    "budget cap exceeded",
                    "budget cap reached",
                    "exceeded max_budget_usd",
                    "exceeds single-turn budget ceiling",
                    "budget_violation",
                )
            )
            fail_reason = (
                exec_res.error
                if (exec_res.error and has_budget_marker)
                else (
                    f"budget cap exceeded ({settle_actual} > {eff_attempt_cap}): {exec_res.error}"
                    if exec_res.error
                    else f"budget cap exceeded ({settle_actual} > {eff_attempt_cap})"
                )
            )
            in_tok_v = exec_res.input_tokens if not was_preflight_skip else 0
            out_tok_v = exec_res.output_tokens if not was_preflight_skip else 0
            pending_budget_viol = _PendingWorkerBudgetViolation(
                reason=fail_reason,
                actual_usd=settle_actual,
                input_tokens=in_tok_v,
                output_tokens=out_tok_v,
                usage_source=exec_usage_src,
            )
            store.fail_attempt(
                attempt_id=aid,
                reason=fail_reason,
                actual_usd=settle_actual,
                budget_violation=True,
                input_tokens=in_tok_v,
                output_tokens=out_tok_v,
                usage_source=exec_usage_src,
            )
            pending_budget_viol = None
            _audit_early_exit_capability(
                dispatched=bool(exec_res.dispatched),
                uncertain=bool(getattr(exec_res, "uncertain", False)),
                actual_usd=settle_actual,
                budget_overrun=True,
            )
            if use_worktree:
                reconcile_goal(store, goal_id, oracle_runner=oracle_fn)
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "worker_failed",
                "error": exec_res.error,
            }

        if exec_res.error == "model_identity_drift":
            store.fail_attempt(attempt_id=aid, reason=exec_res.error, actual_usd=settle_actual,
                input_tokens=exec_res.input_tokens, output_tokens=exec_res.output_tokens,
                usage_source=exec_usage_src)
            _audit_early_exit_capability(
                dispatched=bool(exec_res.dispatched),
                uncertain=bool(getattr(exec_res, "uncertain", False)),
                actual_usd=settle_actual,
            )
            return {"ok":False,"goal_id":goal_id,"action":"worker_failed","error":exec_res.error}
        if exec_res.dispatched and (getattr(exec_res, "uncertain", False)
                                    or not store.dispatch_owned(aid, lease)):
            unknown = bool(getattr(exec_res, "uncertain", False))
            reason = "external_result_unknown" if unknown else "worker_lease_lost"
            store.fail_attempt(
                attempt_id=aid,
                reason=(exec_res.error or reason) if thread and unknown else reason,
                actual_usd=settle_actual,
                outcome_unknown=unknown, timed_out=not (thread and unknown),
                input_tokens=exec_res.input_tokens, output_tokens=exec_res.output_tokens,
                usage_source=exec_usage_src,
            )
            _audit_early_exit_capability(
                dispatched=True,
                uncertain=unknown,
                actual_usd=settle_actual,
            )
            return {"ok": True, "goal_id": goal_id, "attempt_id": aid,
                    "action": "needs_human" if unknown else "lease_expired_deferred", "reason": reason}

        # Fail-closed on residual scratch directory AFTER budget/drift/uncertain/lease checks
        # and strictly BEFORE any Git sealing or independent Oracle verification.
        if not scratch_cleaned:
            store.fail_attempt(
                attempt_id=aid,
                reason="scratch_cleanup_failed",
                actual_usd=settle_actual,
                input_tokens=exec_res.input_tokens if not was_preflight_skip else 0,
                output_tokens=exec_res.output_tokens if not was_preflight_skip else 0,
                usage_source=exec_usage_src,
            )
            return {
                "ok": False,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "worker_failed",
                "error": "scratch_cleanup_failed",
            }

        # A T3 run needs a confirmed successful reply. A commit made before
        # failure cannot substitute for it, even when that commit passes Oracle.
        if was_preflight_skip or (thread and not exec_res.ok):
            reason = "preflight_skipped" if was_preflight_skip else "thread_failed"
            fail_reason_str = (
                f"preflight_skipped:{exec_res.error}"
                if (was_preflight_skip and exec_res.error and not str(exec_res.error).startswith("preflight_skipped"))
                else (exec_res.error or f"{reason}:rc={exec_res.exit_code}")
            )
            store.fail_attempt(
                attempt_id=aid,
                reason=fail_reason_str,
                actual_usd=0.0 if was_preflight_skip else settle_actual,
                budget_violation=False,
                usage_source="" if was_preflight_skip else exec_usage_src,
            )
            _audit_early_exit_capability(
                dispatched=bool(exec_res.dispatched),
                uncertain=bool(getattr(exec_res, "uncertain", False)),
                actual_usd=0.0 if was_preflight_skip else settle_actual,
            )
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "worker_failed",
                "error": exec_res.error,
            }

        store.record_attempt_usage(
            aid,
            actual_usd=settle_actual,
            usage_source=exec_usage_src,
            cached_input_tokens=getattr(exec_res, "cached_input_tokens", 0),
            input_tokens=exec_res.input_tokens,
            output_tokens=exec_res.output_tokens,
        )

        if use_worktree:
            wt_ok, wt_err = _verify_isolated_worktree_gitdir(repo_root, exec_cwd, attempt_branch)
            if not wt_ok:
                tamper_reason = f"worktree_gitdir_tampered:{wt_err}"
                store.fail_attempt(
                    attempt_id=aid,
                    reason=tamper_reason,
                    actual_usd=settle_actual,
                    usage_source=exec_usage_src,
                )
                _audit_early_exit_capability(
                    dispatched=bool(exec_res.dispatched),
                    uncertain=bool(getattr(exec_res, "uncertain", False)),
                    actual_usd=settle_actual,
                )
                return {
                    "ok": True,
                    "goal_id": goal_id,
                    "attempt_id": aid,
                    "action": "worker_failed",
                    "error": tamper_reason,
                }
            head_proc = _git_hermetic_worktree(["rev-parse", "HEAD"], exec_cwd)
            raw_head = head_proc.stdout.strip() if (head_proc.returncode == 0 and head_proc.stdout.strip()) else None
        else:
            raw_head = _git_head(exec_cwd)

        # Validate complete inventory/contents and remove framework-owned `.kapi-spec/` contract snapshot
        # BEFORE capability verification so neither deletion/symlink tampering nor false out-of-scope flags escape!
        if snapshot_exposed and goal.get("contract"):
            snapshot_exposed = False
            try:
                contracts.verify_and_remove_exposed_snapshot(goal["contract"], exec_cwd)
            except contracts.SnapshotCleanupError as exc:
                store.fail_attempt(attempt_id=aid, reason=str(exc), actual_usd=settle_actual, usage_source=exec_usage_src)
                if (
                    exec_res.dispatched
                    and isinstance(frozen_skill, str)
                    and frozen_skill.startswith("exp:")
                ):
                    from . import experience as _exp_snap

                    learning.optional(
                        _exp_snap.observe_experience_dispatch,
                        store,
                        goal["repo_root"],
                        aid,
                        dispatched=True,
                        uncertain=False,
                        actual_usd=settle_actual,
                        outcome="failed",
                    )
                return {"ok": True, "goal_id": goal_id, "attempt_id": aid, "action": "worker_failed", "error": str(exc)}
            except (ValueError, OSError) as exc:
                store.fail_attempt(attempt_id=aid, reason=str(exc), actual_usd=settle_actual, usage_source=exec_usage_src)
                if (
                    exec_res.dispatched
                    and isinstance(frozen_skill, str)
                    and frozen_skill.startswith("exp:")
                ):
                    from . import experience as _exp_snap

                    learning.optional(
                        _exp_snap.observe_experience_dispatch,
                        store,
                        goal["repo_root"],
                        aid,
                        dispatched=True,
                        uncertain=False,
                        actual_usd=settle_actual,
                        outcome="counterexample",
                    )
                return {"ok": True, "goal_id": goal_id, "attempt_id": aid, "action": "worker_failed", "error": str(exc)}

        if not exec_res.ok and exec_res.dispatched and isinstance(frozen_skill, str) and frozen_skill.startswith("exp:"):
            cap_err = learning.verify_worktree_capability(
                store,
                goal["repo_root"],
                frozen_skill,
                aid,
                exec_cwd,
                base_sha,
            )
            if cap_err:
                store.fail_attempt(attempt_id=aid, reason=cap_err, actual_usd=settle_actual, usage_source=exec_usage_src)
                return {
                    "ok": True,
                    "goal_id": goal_id,
                    "attempt_id": aid,
                    "action": "worker_failed",
                    "error": cap_err,
                }

        if goal.get("contract"):
            try:
                changed = _git(["diff","--no-renames","--name-only","-z",base_sha,"--"],exec_cwd)
                new = _git(["ls-files","--others","--exclude-standard","-z"],exec_cwd)
                if changed.returncode or new.returncode:
                    raise ValueError("scope_check_failed")
                paths = [p for p in (changed.stdout + new.stdout).split("\0") if p]
                contracts.check_paths(goal["contract"],paths,task["write_scopes"])
            except (ValueError, OSError) as exc:
                store.fail_attempt(attempt_id=aid, reason=str(exc), actual_usd=settle_actual, usage_source=exec_usage_src)
                _audit_early_exit_capability(
                    dispatched=bool(exec_res.dispatched),
                    uncertain=bool(getattr(exec_res, "uncertain", False)),
                    actual_usd=settle_actual,
                )
                return {"ok":True,"goal_id":goal_id,"attempt_id":aid,"action":"worker_failed","error":str(exc)}
        if exec_res.ok and use_worktree and base_sha and (raw_head == base_sha or goal.get("contract")):
            sealed_sha, seal_err, seal_git_err = _seal_uncommitted_worktree_candidate(
                repo_root,
                exec_cwd,
                attempt_branch,
                aid,
                protected_paths=goal["protected_paths"],
                protected_hashes=goal["protected_hashes"],
                allow_kapi_source_edits=bool((goal.get("contract") or {}).get("allow_kapi_source_edits")),
            )
            if seal_err:
                store.fail_attempt(
                    attempt_id=aid,
                    reason=seal_err,
                    actual_usd=settle_actual,
                    usage_source=exec_usage_src,
                )
                _audit_early_exit_capability(
                    dispatched=bool(exec_res.dispatched),
                    uncertain=bool(getattr(exec_res, "uncertain", False)),
                    actual_usd=settle_actual,
                )
                return {
                    "ok": True,
                    "goal_id": goal_id,
                    "attempt_id": aid,
                    "action": "worker_failed",
                    "error": seal_err,
                }
            if seal_git_err:
                snapshot = _seal_snapshot(repo_root, exec_cwd, attempt_branch)
                with store._tx() as conn:
                    conn.execute(
                        "UPDATE attempts SET seal_json=? WHERE attempt_id=? AND status='running' AND lease_token=? AND lease_expires_at>?",
                        (json.dumps({"reason": seal_git_err, "snapshot": snapshot}), aid, lease, time.time()),
                    )
                return {
                    "ok": True,
                    "goal_id": goal_id,
                    "attempt_id": aid,
                    "action": "git_lookup_retry",
                    "error": seal_git_err,
                }
            if sealed_sha:
                raw_head = sealed_sha
        cand_commit = raw_head or (base_sha or "no-git-commit")

        # Authoritative post-seal capability verification against the EXACT sealed candidate commit tree!
        if exec_res.dispatched and isinstance(frozen_skill, str) and frozen_skill.startswith("exp:"):
            cap_err = learning.verify_worktree_capability(
                store,
                goal["repo_root"],
                frozen_skill,
                aid,
                exec_cwd,
                base_sha,
                candidate_commit=(
                    cand_commit
                    if (use_worktree and cand_commit and cand_commit != "no-git-commit")
                    else None
                ),
            )
            if cap_err:
                store.fail_attempt(attempt_id=aid, reason=cap_err, actual_usd=settle_actual, usage_source=exec_usage_src)
                return {
                    "ok": True,
                    "goal_id": goal_id,
                    "attempt_id": aid,
                    "action": "worker_failed",
                    "error": cap_err,
                }
        has_new_commit = bool(base_sha and raw_head and raw_head != base_sha and raw_head != "no-git-commit")
        tree_diff: bool | None = (
            _has_real_tree_diff(exec_cwd, base_sha, raw_head)
            if (has_new_commit and base_sha and raw_head and task.get("kind", "code") == "code")
            else has_new_commit
        )
        has_tree_change = tree_diff is True
        transient_git_lookup = bool(base_sha and (raw_head is None or tree_diff is None))

        if transient_git_lookup:
            # Usage is already persisted; preserve attempt in 'running' + worktree intact for reconciliation.
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "git_lookup_retry",
            }

        if not exec_res.ok and not has_tree_change:
            fail_reason = exec_res.error or f"worker_failed:rc={exec_res.exit_code}"
            auth_codes = ("auth_required", "permission_denied", "quota_or_rate_limit", "model_unavailable")
            adapter_code = str(getattr(exec_res, "provider_failure_code", "") or "")
            classified_auth = (
                adapter_code
                if adapter_code in auth_codes
                else (fail_reason if fail_reason in auth_codes else "")
            )
            if classified_auth in auth_codes:
                known_usd_val = getattr(exec_res, "known_usd", None)
                known_usd_pos = (
                    isinstance(known_usd_val, (int, float))
                    and not isinstance(known_usd_val, bool)
                    and math.isfinite(float(known_usd_val))
                    and float(known_usd_val) > 0.0
                )
                zero_known_spend = known_usd_val is None or (
                    isinstance(known_usd_val, (int, float))
                    and not isinstance(known_usd_val, bool)
                    and math.isfinite(float(known_usd_val))
                    and float(known_usd_val) == 0.0
                )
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
                elif known_usd_pos and (
                    (settle_actual is not None and float(settle_actual) < float(known_usd_val))
                    or (settle_actual is None and float(known_usd_val) > float(est_usd) + 1e-9)
                ):
                    auth_settle_usd = float(known_usd_val)
                    auth_usage_src = exec_usage_src
                else:
                    auth_settle_usd = settle_actual
                    auth_usage_src = exec_usage_src
                att_res = store.fail_attempt(
                    attempt_id=aid,
                    reason=f"infra_auth_error:{classified_auth}:{fail_reason}",
                    actual_usd=auth_settle_usd,
                    budget_violation=False,
                    usage_source=auth_usage_src,
                    consume_retry=False,
                    pause_on_same_revision={
                        "phase": "needs_human",
                        "blocked_code": f"worker_{classified_auth}",
                        "blocked_message": (
                            f"Worker {gen_profile.name!r} failed with {classified_auth} ({fail_reason}). "
                            "Switch workers via `kapi goal set-worker` then `kapi goal resume`, "
                            "or re-authenticate and run `kapi goal approve --approval-id <id> --decision approved --resume-goal`."
                        ),
                        "approval_kind": "switch_worker",
                        "approval_title": f"Worker {gen_profile.name} blocked by {classified_auth}",
                        "details": {
                            "attempt_id": aid,
                            "provider": gen_profile.name,
                            "auth_code": classified_auth,
                            "error": fail_reason,
                        },
                    },
                )
                if att_res.get("goal_paused"):
                    return {
                        "ok": False,
                        "goal_id": goal_id,
                        "attempt_id": aid,
                        "action": "needs_human",
                        "blocked_code": f"worker_{classified_auth}",
                        "approval_id": att_res.get("approval_id"),
                        "error": fail_reason,
                    }
                return {
                    "ok": False,
                    "goal_id": goal_id,
                    "attempt_id": aid,
                    "action": "worker_failed",
                    "goal_phase": att_res.get("goal_phase"),
                    "error": fail_reason,
                }
            store.fail_attempt(
                attempt_id=aid,
                reason=fail_reason,
                actual_usd=settle_actual,
                budget_violation=False,
                usage_source=exec_usage_src,
            )
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "worker_failed",
                "error": exec_res.error,
            }

        no_change = bool(goal.get("contract") and task["scenario_ids"] and exec_res.ok and raw_head==base_sha)
        if no_change:
            with store._tx() as conn:
                conn.execute("UPDATE attempts SET no_change=1 WHERE attempt_id=?",(aid,))
        if task.get("kind", "code") == "code" and base_sha and not has_tree_change and not no_change:
            fail_reason = "no_code_commit_produced" if cand_commit == base_sha else "no_code_diff_produced"
            store.fail_attempt(
                attempt_id=aid,
                reason=fail_reason,
                actual_usd=settle_actual,
                usage_source=exec_usage_src,
            )
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "worker_failed",
                "error": fail_reason,
            }

        art_hash = hashlib.sha256(
            f"{cand_commit}:{exec_res.output}".encode("utf-8", errors="replace")
        ).hexdigest()[:16]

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
        except CapabilityCommitRejectedError as cap_exc:
            store.fail_attempt(
                attempt_id=aid,
                reason=cap_exc.reason,
                actual_usd=settle_actual,
                usage_source=exec_usage_src,
            )
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "worker_failed",
                "error": cap_exc.reason,
            }
        except ConflictError:
            # Lease expired right before settlement; Fault Point 2 reconciler will recover the commit
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "lease_expired_deferred",
            }

        # Atomically claim verification ownership so concurrent reconciler cannot double-run Oracle
        vtoken = store.claim_attempt_for_verification(aid)
        if not vtoken:
            return {
                "ok": True,
                "goal_id": goal_id,
                "attempt_id": aid,
                "action": "claimed_by_reconciler",
            }

        # Independent Oracle Verification on a clean detached checkout of candidate_commit
        if use_worktree and cand_commit != "no-git-commit":
            receipt = _run_oracle_on_clean_commit(
                goal=goal, task=task,
                repo_root=repo_root,
                candidate_commit=cand_commit,
                oracle_cmd=goal["oracle_cmd"],
                oracle_version=goal["oracle_version"],
                protected_paths=goal["protected_paths"],
                protected_hashes=goal["protected_hashes"],
                base_commit=base_sha,
                oracle_fn=oracle_fn,
                holdout_dir=goal.get("holdout_dir") or None,
                holdout_hashes=goal.get("holdout_hashes") if goal.get("holdout_dir") else None,
            )
        else:
            oracle_kwargs: dict[str, Any] = {
                "worktree": exec_cwd,
                "oracle_cmd": goal["oracle_cmd"],
                "oracle_version": goal["oracle_version"],
                "protected_paths": goal["protected_paths"],
                "protected_hashes": goal["protected_hashes"],
                "base_commit": base_sha,
            }
            if goal.get("holdout_dir"):
                oracle_kwargs["holdout_dir"] = goal["holdout_dir"]
                if goal.get("holdout_hashes") is not None:
                    oracle_kwargs["holdout_hashes"] = goal["holdout_hashes"]
            receipt = oracle_fn(**oracle_kwargs)
        adj_meta: dict[str, Any] | None = None
        if use_worktree and cand_commit != "no-git-commit":
            adj_outcome, receipt, adj_meta = _maybe_adjudicate_test_tampering(
                store=store,
                goal=goal,
                task=task,
                attempt=store.get_attempt(aid),
                verify_token=vtoken,
                repo_root=repo_root,
                base_commit=base_sha,
                candidate_commit=cand_commit,
                receipt=receipt,
                oracle_fn=oracle_fn,
                profiles=profiles,
            )
            if adj_outcome == "defer":
                store.release_verification_lease(aid, vtoken)
                return {
                    "ok": True,
                    "goal_id": goal_id,
                    "attempt_id": aid,
                    "action": "verification_deferred",
                }
        passed = receipt.passed
        rej_reason = receipt.rejection_reason
        receipt_dict = receipt.to_dict()
        receipt_dict["candidate_commit"] = cand_commit
        if adj_meta is not None:
            receipt_dict["test_refactor_adjudication"] = adj_meta
        if passed and _should_run_evidence_review(store, goal, task["task_id"], receipt):
            # Persist completed Oracle receipt BEFORE evidence review so early deferral never loses Oracle work
            if store.get_attempt(aid).get("oracle_receipt") is None:
                store.record_oracle_receipt(attempt_id=aid, receipt=receipt_dict, verify_token=vtoken)
            rev_status, rev_reason, rev_meta = _run_independent_evidence_review(
                store=store,
                goal=goal,
                ver_profile=ver_profile,
                attempt=store.get_attempt(aid),
                cand_sha=cand_commit,
                receipt=receipt,
                repo_root=repo_root,
                dispatch_fn=dispatch_fn,
                verify_token=vtoken,
            )
            if rev_status == "defer":
                return {
                    "ok": True,
                    "goal_id": goal_id,
                    "attempt_id": aid,
                    "task_id": task["task_id"],
                    "action": "verification_deferred",
                    "rejection_reason": rev_reason,
                }
            if rev_status != "stale":
                receipt_dict["evidence_review"] = rev_meta
                if rev_status != "approve":
                    passed = False
                    rej_reason = rev_reason
        receipt_dict["passed"] = passed
        receipt_dict["rejection_reason"] = rej_reason
        if store.get_attempt(aid).get("oracle_receipt") is None:
            store.record_oracle_receipt(attempt_id=aid, receipt=receipt_dict, verify_token=vtoken)

        try:
            finalized, promoted_ref = _promote_and_finalize(
                store=store,
                repo_root=repo_root,
                goal_id=goal_id,
                attempt_id=aid,
                cand_sha=cand_commit,
                passed=passed,
                metric_value=receipt.metric_value,
                oracle_version=receipt.oracle_version,
                receipt=receipt_dict,
                rejection_reason=rej_reason,
                use_worktree=use_worktree,
            )
        except ConflictError as exc:
            if "milestone_evidence_review_required" not in str(exc):
                raise
            rev_status, rev_reason, rev_meta = _run_independent_evidence_review(
                store=store,
                goal=goal,
                ver_profile=ver_profile,
                attempt=store.get_attempt(aid),
                cand_sha=cand_commit,
                receipt=receipt,
                repo_root=repo_root,
                dispatch_fn=dispatch_fn,
                verify_token=vtoken,
            )
            if rev_status == "defer":
                return {
                    "ok": True,
                    "goal_id": goal_id,
                    "attempt_id": aid,
                    "task_id": task["task_id"],
                    "action": "verification_deferred",
                    "rejection_reason": rev_reason,
                }
            if rev_status != "stale":
                receipt_dict["evidence_review"] = rev_meta
            if rev_status != "approve":
                passed = False
                rej_reason = rev_reason
            finalized, promoted_ref = _promote_and_finalize(
                store=store,
                repo_root=repo_root,
                goal_id=goal_id,
                attempt_id=aid,
                cand_sha=cand_commit,
                passed=passed,
                metric_value=receipt.metric_value,
                oracle_version=receipt.oracle_version,
                receipt=receipt_dict,
                rejection_reason=rej_reason,
                use_worktree=use_worktree,
                override_reject_reason=rej_reason if rev_status == "reject" else None,
            )

        if finalized.get("promoted"):
            tick_action = "promoted"
        elif finalized.get("status") == "verified":
            tick_action = "verified"
        elif finalized.get("status") == "verifying" and not promoted_ref:
            tick_action = "branch_reconcile_retry"
        else:
            tick_action = "rejected"

        return {
            "ok": True,
            "goal_id": goal_id,
            "attempt_id": aid,
            "task_id": task["task_id"],
            "action": tick_action,
            "goal_branch_synced": promoted_ref,
            "metric_value": receipt.metric_value,
            "rejection_reason": finalized.get("rejection_reason"),
        }
    except Exception as exc:
        if pending_budget_viol is not None:
            try:
                store.fail_attempt(
                    attempt_id=aid,
                    reason=pending_budget_viol.reason,
                    actual_usd=pending_budget_viol.actual_usd,
                    budget_violation=True,
                    input_tokens=pending_budget_viol.input_tokens,
                    output_tokens=pending_budget_viol.output_tokens,
                    usage_source=pending_budget_viol.usage_source,
                )
            except Exception:
                raw_act_v = pending_budget_viol.actual_usd
                viol_usage_src = pending_budget_viol.usage_source
                _spool_pending_violation(
                    store,
                    goal_id,
                    {
                        "kind": "worker",
                        "attempt_id": aid,
                        "reason": pending_budget_viol.reason,
                        "actual_usd": _finite_nonneg_usd(raw_act_v, float(est_usd)),
                        "actual_estimated": not _is_measured_nonneg_usd(raw_act_v),
                        "usage_source": (
                            "reserved"
                            if (
                                not _is_measured_nonneg_usd(raw_act_v)
                                or (
                                    viol_usage_src is not None
                                    and _router.is_invalid_or_reserved_exec_usage_source(viol_usage_src)
                                )
                            )
                            else (viol_usage_src or "reported")
                        ),
                        "input_tokens": pending_budget_viol.input_tokens,
                        "output_tokens": pending_budget_viol.output_tokens,
                    },
                )
        else:
            cur_head = None
            if (
                wt_path
                and wt_path.is_dir()
                and _verify_isolated_worktree_gitdir(repo_root, wt_path, attempt_branch)[0]
            ):
                hp = _git_hermetic_worktree(["rev-parse", "HEAD"], wt_path)
                cur_head = hp.stdout.strip() if (hp.returncode == 0 and hp.stdout.strip()) else None
            if not (cur_head and base_sha and cur_head != base_sha):
                store.fail_attempt(attempt_id=aid, reason=f"unhandled_exception:{exc}", actual_usd=None)
        raise
    finally:
        if scratch_dir is not None:
            _destroy_scratch_dir(scratch_dir)
        if self_evolution_hot_path_enabled() and isinstance(frozen_skill, str) and frozen_skill.startswith("exp:"):
            try:
                att_now = store.get_attempt(aid)
                if att_now.get("status") in ("verified", "rejected", "failed", "timed_out"):
                    from . import experience as _exp_fin

                    learning.optional(_exp_fin.audit_repo_experiences, store, goal["repo_root"])
            except Exception:
                pass
        if use_worktree and wt_path is not None:
            try:
                final_attempt = store.get_attempt(aid)
                final_status = final_attempt["status"]
                # Recovery may have recorded a more specific reason first.
                # The review belongs to this attempt, regardless of the writer.
                if final_status in ("failed", "timed_out") and (
                    final_attempt.get("rejection_reason") == "external_result_unknown"
                    or any(
                        item["kind"] == "external_result"
                        and item["details"].get("attempt_id") == aid
                        for item in store.list_approvals(goal_id, status="pending")
                    )
                ):
                    final_status = ""
            except Exception:
                final_status = ""
            if final_status in ("verified", "rejected", "failed", "timed_out"):
                _cleanup_worktree(repo_root, wt_path, attempt_branch)


def run_daemon(
    store: KapiStore,
    *,
    goal_id: str | None = None,
    max_ticks: int | None = None,
    poll_sec: float = 5.0,
    profiles: dict[str, _router.ModelProfile] | None = None,
    dispatch_fn: Callable[..., _router.ExecutionResult] = _router.dispatch_profile,
    oracle_fn: Callable[..., _oracle.OracleReceipt] = _oracle.run_oracle,
    replan_fn: Callable[..., list[dict[str, Any]]] | None = _autonomous_replan,
    max_replans: int = 3,
    use_worktree: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_failure: Callable[[dict[str, Any]], None] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    notify_config: Any | None = None,
    exit_on_block: bool = False,
    use_async_scheduler: bool = False,
    max_goal_workers: int = 4,
) -> list[dict[str, Any]]:
    """Schedule independent goals and report failures even in a never-ending run."""
    if use_async_scheduler:
        from . import scheduler as _scheduler

        sched_res = _scheduler.run_async_scheduler_loop(
            store,
            goal_id=goal_id,
            max_goal_workers=max(1, int(max_goal_workers)),
            poll_sec=poll_sec,
            max_ticks=max_ticks,
            exit_on_block=exit_on_block,
            notify_config=notify_config,
            on_progress=on_progress,
            on_failure=on_failure,
            dispatch_fn=dispatch_fn,
            oracle_fn=oracle_fn,
            profiles=profiles,
        )
        return list(sched_res.get("results") or [])

    results: list[dict[str, Any]] = []
    max_results_buffer = 200
    hb_monitor = None
    if notify_config is not None:
        from . import notifications as _notifications

        hb_monitor = _notifications.HeartbeatMonitor(notify_config)

    def _pump_notifications_and_heartbeat() -> None:
        if notify_config is None:
            return
        try:
            from . import notifications as _notifications

            if notify_config.has_channels():
                _notifications.drain_outbox(
                    store,
                    notify_config,
                    selective=bool(getattr(notify_config, "selective_interruption", True)),
                )
            if hb_monitor is not None:
                hb_monitor.maybe_ping()
        except Exception:
            # Outbound notifications & heartbeat are strictly non-blocking and must never crash scheduling.
            pass

    def _emit_progress(event: dict[str, Any]) -> None:
        if on_progress is not None:
            try:
                on_progress(event)
            except Exception:
                pass

    def record(result: dict[str, Any]) -> None:
        # Older tick implementations report some configuration failures as
        # successful control flow. They still prevented the requested work.
        if result.get("action") == "config_error":
            result = {**result, "ok": False}
        results.append(result)
        if len(results) > max_results_buffer:
            del results[:-max_results_buffer]
        _emit_progress(result)
        if result.get("ok") is False and on_failure is not None:
            on_failure(result)

    # On startup, reconcile ALL goals (including terminal verified/paused goals) so any
    # crash between SQLite checkpoint promotion and git goal_branch update-ref heals immediately.
    startup_ids = [goal_id] if goal_id else [g["goal_id"] for g in store.list_goals()]
    for gid in startup_ids:
        try:
            reconcile_goal(store, gid, oracle_runner=oracle_fn, profiles=profiles, dispatch_fn=dispatch_fn)
        except Exception as exc:
            # A paused goal may never receive a tick, so report this now.
            # Exception messages can contain private paths or provider data.
            record({"ok": False, "goal_id": gid, "action": "reconcile_exception",
                    "error": type(exc).__name__})
    _pump_notifications_and_heartbeat()

    tick = 0
    while max_ticks is None or tick < max_ticks:
        tick += 1
        _pump_notifications_and_heartbeat()
        target_ids = (
            [goal_id]
            if goal_id
            else [
                g["goal_id"] for g in store.list_goals(phase="active")
                if g.get("wait_kind") != "daily" or g["wake_at"] <= time.time()
            ]
        )
        if not target_ids:
            if _should_drain_learning_hot_path(store):
                learning.optional(learning.drain, store)
            if max_ticks is not None:
                break
            sleep_fn(poll_sec)
            continue

        made_progress = False
        has_pending_retry = False
        for gid in target_ids:
            try:
                res = run_tick(
                    store,
                    gid,
                    profiles=profiles,
                    dispatch_fn=dispatch_fn,
                    oracle_fn=oracle_fn,
                    replan_fn=replan_fn,
                    max_replans=max_replans,
                    use_worktree=use_worktree,
                )
            except Exception as exc:
                res = {"ok": False, "goal_id": gid, "action": "tick_exception",
                       "error": type(exc).__name__}
            record(res)
            act = res.get("action")
            if act in ("promoted", "verified", "replanned", "rejected", "worker_failed", "goal_verified"):
                made_progress = True
            elif act in ("verification_deferred", "branch_reconcile_retry", "git_lookup_retry"):
                has_pending_retry = True

        _pump_notifications_and_heartbeat()
        if max_ticks is None and _should_drain_learning_hot_path(store):
            learning.optional(learning.drain, store)
        if goal_id and (max_ticks is None or exit_on_block):
            try:
                cur_goal = store.get_goal(goal_id)
            except NotFoundError:
                break
            if max_ticks is None and cur_goal["phase"] in ("verified", "aborted"):
                break
            if (
                exit_on_block
                and cur_goal["phase"] in ("needs_human", "paused", "paused_budget", "blocked")
                and not cur_goal.get("wake_at")
            ):
                break
        if max_ticks is not None and tick >= max_ticks:
            break
        if not made_progress:
            if max_ticks is not None:
                if not has_pending_retry:
                    break
            else:
                sleep_fn(poll_sec)
    return results
