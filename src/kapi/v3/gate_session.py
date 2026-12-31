"""Stateful Gate Sessions & Finding Lineage Store (`gate_session.py`).

Persists lightweight `kapi gate` run history and finding lineage in an isolated SQLite
database OUTSIDE the target repository (`~/.kapi/gate_sessions.db` by default, so it
NEVER dirties `git status` and NEVER touches `state.db` / `DDL_31`):
1. Tracks `(repo_root, base_sha)` sessions across repeated `kapi gate` commits.
2. Automatically supplies remediation-aware delta context (prior blocking findings +
   remediation-changed files + 1-hop caller files via `impact_map`) on follow-up runs.
3. Identifies `(rejected_sha, fixed_sha, finding)` pairs for Pillar 4 Defect-to-Ratchet
   automatic Red-Before-Green invariant check drafting.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from .. import _legacy as _legacy
from . import daemon as _daemon
from . import impact_map as _impact_map
from . import oracle as _oracle
from . import review_plan as _review_plan

_GATE_SESSION_DDL = """
CREATE TABLE IF NOT EXISTS gate_sessions (
    session_id TEXT PRIMARY KEY,
    repo_root TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS gate_runs (
    run_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    preflight INTEGER NOT NULL DEFAULT 0,
    passed INTEGER NOT NULL DEFAULT 0,
    rejection_reason TEXT,
    gate_digest TEXT,
    blocking_json TEXT NOT NULL DEFAULT '[]',
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    FOREIGN KEY (session_id) REFERENCES gate_sessions(session_id)
);

CREATE INDEX IF NOT EXISTS idx_gate_runs_session_time
    ON gate_runs(session_id, created_at DESC);
"""


def default_gate_db_path(repo_root: Path | None = None) -> Path:
    """Return default gate session SQLite path OUTSIDE any target repository."""
    cand = (_legacy.home_dir() / "gate_sessions.db").resolve()
    if repo_root is not None:
        try:
            cand.relative_to(Path(repo_root).resolve())
            # P1-07: Never place gate_sessions.db inside target repo (even if KAPI_HOME is repo-local)
            return (Path(tempfile.gettempdir()) / "kapi-gate-sessions" / "gate_sessions.db").resolve()
        except ValueError:
            pass
    return cand


def _resolve_safe_db_path(db_path: Path | None, repo_root: Path | None = None) -> Path:
    if db_path is not None:
        resolved = Path(db_path).expanduser().resolve()
        if repo_root is not None:
            try:
                resolved.relative_to(Path(repo_root).resolve())
                raise ValueError(f"gate_db_inside_repo_forbidden:{resolved}")
            except ValueError as exc:
                if str(exc).startswith("gate_db_inside_repo_forbidden:"):
                    raise
        return resolved
    return default_gate_db_path(repo_root)


def _connect(db_path: Path) -> sqlite3.Connection:
    p = Path(db_path).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.executescript(_GATE_SESSION_DDL)
    return conn


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    """Strictly read-only SQLite connection (zero WAL creation or schema writes)."""
    p = Path(db_path).expanduser().resolve()
    conn = sqlite3.connect(f"{p.as_uri()}?mode=ro", uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _is_ancestor(repo: Path, ancestor_sha: str, descendant_sha: str) -> bool:
    if not ancestor_sha or not descendant_sha or ancestor_sha == descendant_sha:
        return False
    proc = _daemon._git(
        ["-c", "core.hooksPath=/dev/null", "merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
        repo,
    )
    return proc.returncode == 0


def session_id_for(repo_root: Path, base_sha: str) -> str:
    raw = f"{Path(repo_root).resolve()}::{base_sha.strip()}"
    return "gs-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


_REVIEW_FAILURE_PREFIXES: tuple[str, ...] = (
    "readonly_review_",
    "gate_review_",
    "review_panel_",
    "unanchored_critical_escalation",
)


def _active_worktree_paths_for_repo(repo_root: Path) -> set[str]:
    """Return normalized paths of `repo_root` and all active sibling worktrees sharing the same repository."""
    resolved = Path(repo_root).resolve()
    paths: set[str] = {str(resolved)}
    from . import lifecycle as _lifecycle

    topo = _lifecycle._resolve_repo_topology(resolved)
    mw = topo.get("main_wt")
    if isinstance(mw, Path):
        paths.add(str(mw.resolve()))
    for wt in topo.get("worktrees") or ():
        if isinstance(wt, dict) and wt.get("path"):
            paths.add(str(Path(wt["path"]).resolve()))
    return paths


def _find_unresolved_review_failure_in_conn(
    conn: sqlite3.Connection,
    *,
    repo: Path,
    active_wt_paths: set[str],
    base_sha: str,
    head_sha: str,
) -> dict[str, Any] | None:
    """Evaluate all full-gate reviewed runs for this repo's base..head lineage in strict chronological order.

    Matches `lifecycle._find_passing_gate_receipt` scope: includes active sibling worktrees, removed
    ephemeral worktrees whose `base_sha` and `head_sha` belong to this repo's DAG, and ancestor/descendant
    `base_sha` shifts (e.g. `base_ref="main~1"`) so callers cannot evade a prior review rejection.
    """
    rows = conn.execute(
        """
        SELECT r.session_id, r.run_id, s.repo_root, s.base_sha, r.head_sha,
               r.passed, r.rejection_reason, r.summary_json
        FROM gate_runs r
        JOIN gate_sessions s ON s.session_id = r.session_id
        WHERE r.preflight = 0
        ORDER BY r.created_at ASC, r.rowid ASC
        """
    ).fetchall()

    unresolved_by_range: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        try:
            raw_sum = json.loads(row["summary_json"] or "{}")
        except json.JSONDecodeError:
            raw_sum = {}
        if isinstance(raw_sum, dict) and bool(raw_sum.get("review_only")):
            continue
        row_sum: dict[str, Any] = raw_sum if isinstance(raw_sum, dict) else {}
        cand_sha = str(row["head_sha"] or "").strip()
        if not cand_sha or (cand_sha != head_sha and not _is_ancestor(repo, cand_sha, head_sha)):
            continue
        sess_base = str(row["base_sha"] or "").strip()
        if not sess_base:
            continue
        if not (
            sess_base == base_sha
            or _is_ancestor(repo, sess_base, base_sha)
            or _is_ancestor(repo, base_sha, sess_base)
        ):
            continue
        raw_root = str(row["repo_root"] or "").strip()
        row_root = str(Path(raw_root).resolve()) if raw_root else ""
        in_active_wts = row_root in active_wt_paths
        is_removed_wt = bool(row_root) and not Path(row_root).exists()
        if not in_active_wts and not is_removed_wt:
            continue
        vprof = str(row_sum.get("verifier_profile") or "").strip()
        rej = str(row["rejection_reason"] or "").strip()
        had_review = bool(vprof) or any(rej.startswith(pfx) for pfx in _REVIEW_FAILURE_PREFIXES)
        if not had_review:
            continue
        if bool(row["passed"]):
            # Clear a prior failed range [f_base..f_head] ONLY when the passing review covers
            # BOTH its base (`sess_base` is equal to or ancestor of `f_base`) AND its head (`f_head` <= `cand_sha`).
            for f_base, f_head in list(unresolved_by_range):
                base_covered = sess_base == f_base or _is_ancestor(repo, sess_base, f_base)
                head_covered = f_head == cand_sha or _is_ancestor(repo, f_head, cand_sha)
                if base_covered and head_covered:
                    unresolved_by_range.pop((f_base, f_head), None)
        else:
            unresolved_by_range[(sess_base, cand_sha)] = {
                "session_id": str(row["session_id"]),
                "prior_run_id": str(row["run_id"]),
                "prior_base_sha": sess_base,
                "prior_head_sha": cand_sha,
                "prior_verifier_profile": vprof or None,
                "prior_rejection_reason": rej or None,
            }

    if not unresolved_by_range:
        return None
    return list(unresolved_by_range.values())[-1]


def session_has_unresolved_review_failure(
    *,
    repo_root: Path,
    base_sha: str,
    head_sha: str,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """Return prior unresolved review-enabled failure metadata if this repo+base previously failed review.

    Enforces strict chronological ordering on same-SHA re-runs, checks across active and removed sibling
    git worktrees and shifted base refs, and fails closed if an existing session database cannot be read.
    """
    db = _resolve_safe_db_path(db_path, repo_root)
    if not db.exists():
        return None
    sid = session_id_for(repo_root, base_sha)
    repo = Path(repo_root).resolve()
    try:
        active_wt_paths = _active_worktree_paths_for_repo(repo)
    except Exception as exc:
        return {
            "session_id": sid,
            "prior_run_id": None,
            "prior_head_sha": head_sha,
            "prior_verifier_profile": None,
            "prior_rejection_reason": f"gate_session_topology_failed:{exc}",
        }
    try:
        conn = _connect_ro(db)
    except (sqlite3.Error, OSError) as exc:
        return {
            "session_id": sid,
            "prior_run_id": None,
            "prior_head_sha": head_sha,
            "prior_verifier_profile": None,
            "prior_rejection_reason": f"gate_session_db_unreadable:{exc}",
        }
    try:
        return _find_unresolved_review_failure_in_conn(
            conn,
            repo=repo,
            active_wt_paths=active_wt_paths,
            base_sha=base_sha,
            head_sha=head_sha,
        )
    except sqlite3.Error as exc:
        return {
            "session_id": sid,
            "prior_run_id": None,
            "prior_head_sha": head_sha,
            "prior_verifier_profile": None,
            "prior_rejection_reason": f"gate_session_query_failed:{exc}",
        }
    finally:
        conn.close()


def record_gate_run(
    *,
    repo_root: Path,
    base_sha: str,
    head_sha: str,
    result: dict[str, Any],
    preflight: bool = False,
    db_path: Path | None = None,
    enforce_no_unresolved_review_failure: bool = False,
) -> dict[str, Any]:
    """Persist one `kapi gate` run (atomically enforcing unresolved-review anti-bypass under write lock)."""
    db = _resolve_safe_db_path(db_path, repo_root)
    repo = Path(repo_root).resolve()
    sid = session_id_for(repo, base_sha)
    active_wt_paths = _active_worktree_paths_for_repo(repo) if enforce_no_unresolved_review_failure else {str(repo)}
    run_id = f"gr-{uuid.uuid4().hex[:12]}"
    now = time.time()
    rev_raw = result.get("review")
    review_obj: dict[str, Any] = rev_raw if isinstance(rev_raw, dict) else {}
    blocking = list(review_obj.get("blocking") or [])

    def _build_summary() -> dict[str, Any]:
        return {
            "risk_level": result.get("risk_level"),
            "changed_files_count": result.get("changed_files_count"),
            "merge_eligible": bool(result.get("merge_eligible", False)),
            "review_only": bool(result.get("review_only", False)),
            "parallel_review": bool(result.get("parallel_review", False)),
            "passed": bool(result.get("passed", False)),
            "blocking_count": len(blocking),
            "deferred_count": int(review_obj.get("deferred_remediation_count") or 0),
            "remediation_round": int(result.get("remediation_round") or review_obj.get("remediation_round") or 0),
            "duration_ms": int(result.get("duration_ms") or 0),
            "oracle_duration_ms": int(result.get("oracle_duration_ms") or 0),
            "review_duration_ms": int(review_obj.get("duration_ms") or 0),
            "verifier_profile": review_obj.get("verifier_profile"),
            "panel_mode": review_obj.get("panel_mode"),
        }

    conn = _connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if (
                enforce_no_unresolved_review_failure
                and not preflight
                and not bool(result.get("review_only"))
                and bool(result.get("passed"))
            ):
                prior_fail = _find_unresolved_review_failure_in_conn(
                    conn,
                    repo=repo,
                    active_wt_paths=active_wt_paths,
                    base_sha=base_sha,
                    head_sha=head_sha,
                )
                if prior_fail is not None:
                    result["ok"] = False
                    result["passed"] = False
                    result["merge_eligible"] = False
                    result["rejection_reason"] = "review_required_after_prior_review_failure"
                    result["prior_review_failure"] = prior_fail
                    result["gate_digest"] = hashlib.sha256(
                        json.dumps(
                            {
                                k: result.get(k)
                                for k in (
                                    "passed",
                                    "preflight",
                                    "review_only",
                                    "merge_eligible",
                                    "base_sha",
                                    "head_sha",
                                    "checks",
                                    "review",
                                )
                            },
                            sort_keys=True,
                            ensure_ascii=True,
                        ).encode("utf-8")
                    ).hexdigest()[:24]
            summary = _build_summary()
            conn.execute(
                """
                INSERT INTO gate_sessions(session_id, repo_root, base_sha, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET updated_at = excluded.updated_at
                """,
                (sid, str(repo), base_sha, now, now),
            )
            conn.execute(
                """
                INSERT INTO gate_runs(
                    run_id, session_id, head_sha, preflight, passed,
                    rejection_reason, gate_digest, blocking_json, summary_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    sid,
                    head_sha,
                    1 if preflight else 0,
                    1 if bool(result.get("passed")) else 0,
                    (_oracle._redact(str(result.get("rejection_reason")))[:1500] if result.get("rejection_reason") else None),
                    result.get("gate_digest"),
                    json.dumps(blocking, ensure_ascii=False),
                    json.dumps(summary, ensure_ascii=False),
                    now,
                ),
            )
            cnt_row = conn.execute("SELECT COUNT(*) AS n FROM gate_runs WHERE session_id = ?", (sid,)).fetchone()
            run_count = int(cnt_row["n"]) if cnt_row else 1
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()
    return {
        "session_id": sid,
        "run_id": run_id,
        "run_count": run_count,
        "db_path": str(db),
    }


def load_gate_remediation_context(
    *,
    repo_root: Path,
    base_sha: str,
    head_sha: str,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """Load prior blocking findings + caller-aware remediation delta for `(repo_root, base_sha)`.

    P1-06: Requires verified git commit ancestry (`prev_sha` is an ancestor of `head_sha`)
    and stops carrying resolved rejections across an intervening passing ancestor run.
    P1-07: Uses strictly read-only SQLite connection (`mode=ro`).
    """
    db = _resolve_safe_db_path(db_path, repo_root)
    if not db.is_file():
        return None
    sid = session_id_for(repo_root, base_sha)
    repo = Path(repo_root).resolve()
    try:
        conn = _connect_ro(db)
    except sqlite3.Error:
        return None
    try:
        rows = conn.execute(
            """
            SELECT head_sha, passed, blocking_json, summary_json
            FROM gate_runs
            WHERE session_id = ? AND preflight = 0 AND head_sha != ?
            ORDER BY created_at DESC, rowid DESC
            """,
            (sid, head_sha),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()

    # Collect newest authoritative full-gate verdict per ancestor SHA (rows are ordered newest-first),
    # so an older pass on the SAME commit never cancels a newer rejection on that commit!
    valid_ancestor_rows: list[tuple[str, bool, list[Any]]] = []
    passing_ancestors: list[str] = []
    seen_ancestor_shas: set[str] = set()
    for row in rows:
        try:
            row_sum = json.loads(row["summary_json"] or "{}")
        except json.JSONDecodeError:
            row_sum = {}
        if isinstance(row_sum, dict) and bool(row_sum.get("review_only")):
            continue
        cand_sha = str(row["head_sha"] or "").strip()
        if not cand_sha or cand_sha in seen_ancestor_shas:
            continue
        if not _is_ancestor(repo, cand_sha, head_sha):
            continue
        seen_ancestor_shas.add(cand_sha)
        is_passed = bool(row["passed"])
        if is_passed:
            if cand_sha not in passing_ancestors:
                passing_ancestors.append(cand_sha)
            valid_ancestor_rows.append((cand_sha, True, []))
            continue
        try:
            parsed = json.loads(row["blocking_json"] or "[]")
        except json.JSONDecodeError:
            parsed = []
        valid_ancestor_rows.append((cand_sha, False, parsed if isinstance(parsed, list) else []))

    # Filter strictly by git ancestry (not execution timestamp!) so re-running an older passing
    # commit after a newer rejected descendant NEVER discards the descendant's unresolved rejection.
    unresolved_rejected: list[tuple[str, list[Any]]] = []
    for cand_sha, is_passed, parsed in valid_ancestor_rows:
        if is_passed:
            continue
        if any(cand_sha == ps or _is_ancestor(repo, cand_sha, ps) for ps in passing_ancestors):
            continue
        if parsed:
            unresolved_rejected.append((cand_sha, parsed))

    if not unresolved_rejected:
        return None

    # Choose the most-descendant unresolved rejected commit as `prev_sha` (so re-running an older
    # rejected ancestor cannot shadow a newer rejected descendant).
    prev_sha, prior_findings = unresolved_rejected[0]
    for cand_sha, parsed in unresolved_rejected[1:]:
        if cand_sha != prev_sha and _is_ancestor(repo, prev_sha, cand_sha):
            prev_sha, prior_findings = cand_sha, parsed

    rejected_shas_in_streak: list[str] = []
    prior_finding_ids: set[str] = set()
    prior_finding_lines: dict[str, list[int]] = {}
    for cand_sha, parsed in unresolved_rejected:
        if cand_sha not in rejected_shas_in_streak:
            rejected_shas_in_streak.append(cand_sha)
        per_commit_lines: dict[str, list[int]] = {}
        for pf in parsed:
            if isinstance(pf, dict):
                fid = str(pf.get("finding_id") or _review_plan.fingerprint_finding(pf, default_repo_key=repo.name))
                if fid:
                    prior_finding_ids.add(fid)
                prel = _review_plan.normalize_finding_path(pf.get("file"), repo_key=str(pf.get("repo") or ""))
                try:
                    pln = int(pf.get("line") or 0)
                except (TypeError, ValueError):
                    pln = 0
                if prel and pln > 0:
                    per_commit_lines.setdefault(prel, []).append(pln)
        if per_commit_lines:
            projected = _review_plan.project_lines_across_diff(repo, cand_sha, head_sha, per_commit_lines)
            for prel, plns in projected.items():
                prior_finding_lines.setdefault(prel, []).extend(plns)

    diff_nf = _daemon._git(
        ["-c", "core.hooksPath=/dev/null", "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", f"{prev_sha}..{head_sha}"],
        repo,
    )
    if diff_nf.returncode != 0:
        return None
    rem_changed = {
        _review_plan.normalize_finding_path(p)
        for p in (diff_nf.stdout or "").split("\0")
        if p.strip()
    }
    rem_changed_lines = _review_plan.extract_diff_changed_lines(repo, prev_sha, head_sha)
    diff_stat = _daemon._git(
        ["-c", "core.hooksPath=/dev/null", "diff", "--no-ext-diff", "--stat", f"{prev_sha}..{head_sha}"],
        repo,
    )
    rem_stat = (diff_stat.stdout or "").strip() if diff_stat.returncode == 0 else ""

    rem_callers: set[str] = set()
    if rem_changed:
        try:
            imp = _impact_map.build_impact_map(repo, prev_sha, head_sha, changed_files=sorted(rem_changed))
            rem_callers = {_review_plan.normalize_finding_path(cf) for cf in (imp.get("caller_files") or ()) if cf}
        except Exception:
            rem_callers = set()

    prior_files = {
        _review_plan.normalize_finding_path(pf.get("file"), repo_key=str(pf.get("repo") or ""))
        for pf in prior_findings
        if isinstance(pf, dict) and pf.get("file")
    }
    remediation_round = len(rejected_shas_in_streak) if rem_changed else 0
    return {
        "session_id": sid,
        "prev_rejected_sha": prev_sha,
        "remediation_round": remediation_round,
        "remediation_changed_files": rem_changed,
        "remediation_changed_lines": rem_changed_lines,
        "remediation_caller_files": rem_callers,
        "remediation_diff_stat": rem_stat,
        "prior_findings": prior_findings[:25],
        "prior_finding_files": prior_files,
        "prior_finding_ids": prior_finding_ids,
        "prior_finding_lines": prior_finding_lines,
    }


def get_latest_gate_status(
    *,
    repo_root: Path | None = None,
    base_sha: str | None = None,
    session_id: str | None = None,
    limit: int = 10,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Return latest gate session and run history (strictly read-only SQLite query)."""
    db = _resolve_safe_db_path(db_path, repo_root)
    if not db.is_file():
        return {"ok": True, "found": False, "sessions": [], "runs": []}
    try:
        conn = _connect_ro(db)
    except sqlite3.Error:
        return {"ok": True, "found": False, "sessions": [], "runs": []}
    try:
        if session_id and repo_root is not None:
            sess_rows = conn.execute(
                "SELECT * FROM gate_sessions WHERE session_id = ? AND repo_root = ? ORDER BY updated_at DESC LIMIT 1",
                (session_id, str(Path(repo_root).resolve())),
            ).fetchall()
        elif session_id:
            sess_rows = conn.execute(
                "SELECT * FROM gate_sessions WHERE session_id = ? ORDER BY updated_at DESC LIMIT 1",
                (session_id,),
            ).fetchall()
        elif repo_root is not None and base_sha:
            sid = session_id_for(repo_root, base_sha)
            sess_rows = conn.execute(
                "SELECT * FROM gate_sessions WHERE session_id = ? ORDER BY updated_at DESC LIMIT 1",
                (sid,),
            ).fetchall()
        elif repo_root is not None:
            sess_rows = conn.execute(
                "SELECT * FROM gate_sessions WHERE repo_root = ? ORDER BY updated_at DESC LIMIT 5",
                (str(Path(repo_root).resolve()),),
            ).fetchall()
        else:
            sess_rows = conn.execute("SELECT * FROM gate_sessions ORDER BY updated_at DESC LIMIT 5").fetchall()

        sessions = [dict(r) for r in sess_rows]
        runs: list[dict[str, Any]] = []
        if sessions:
            top_sid = sessions[0]["session_id"]
            r_rows = conn.execute(
                """
                SELECT run_id, session_id, head_sha, preflight, passed, rejection_reason,
                       gate_digest, blocking_json, summary_json, created_at
                FROM gate_runs
                WHERE session_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (top_sid, max(1, min(int(limit), 50))),
            ).fetchall()
            for r in r_rows:
                runs.append(
                    {
                        "run_id": r["run_id"],
                        "session_id": r["session_id"],
                        "head_sha": r["head_sha"],
                        "preflight": bool(r["preflight"]),
                        "passed": bool(r["passed"]),
                        "rejection_reason": r["rejection_reason"],
                        "gate_digest": r["gate_digest"],
                        "blocking": json.loads(r["blocking_json"] or "[]"),
                        "summary": json.loads(r["summary_json"] or "{}"),
                        "created_at": r["created_at"],
                    }
                )
    except sqlite3.Error:
        return {"ok": True, "found": False, "sessions": [], "runs": []}
    finally:
        conn.close()
    return {
        "ok": True,
        "found": bool(sessions),
        "session": sessions[0] if sessions else None,
        "sessions": sessions,
        "runs": runs,
    }


def find_ratchet_candidate_pair(
    *,
    repo_root: Path,
    session_id: str | None = None,
    finding_id: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """Find an ancestry-verified `(rejected_sha, fixed_sha, finding)` pair from committed gate runs."""
    repo = Path(repo_root).resolve()
    status = get_latest_gate_status(
        repo_root=repo,
        session_id=session_id,
        limit=30,
        db_path=db_path,
    )
    runs = [
        r
        for r in (status.get("runs") or [])
        if not r.get("preflight") and not bool((r.get("summary") or {}).get("review_only"))
    ]
    if len(runs) < 2:
        return None
    fixed_run = next((r for r in runs if r.get("passed")), None)
    if fixed_run is None:
        return None
    fixed_sha = str(fixed_run.get("head_sha") or "").strip()
    fixed_idx = runs.index(fixed_run)
    for older in runs[fixed_idx + 1 :]:
        if older.get("passed"):
            continue
        older_sha = str(older.get("head_sha") or "").strip()
        if not _is_ancestor(repo, older_sha, fixed_sha):
            continue
        blocking = older.get("blocking") or []
        if not blocking:
            continue
        chosen = None
        if finding_id:
            chosen = next((f for f in blocking if str(f.get("finding_id") or "") == finding_id), None)
        else:
            chosen = blocking[0]
        if chosen is not None:
            return {
                "session_id": fixed_run["session_id"],
                "rejected_sha": older_sha,
                "fixed_sha": fixed_sha,
                "finding": chosen,
                "rejected_run_id": older["run_id"],
                "fixed_run_id": fixed_run["run_id"],
            }
    return None
