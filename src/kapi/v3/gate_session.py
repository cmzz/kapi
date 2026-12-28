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


def record_gate_run(
    *,
    repo_root: Path,
    base_sha: str,
    head_sha: str,
    result: dict[str, Any],
    preflight: bool = False,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Persist one `kapi gate` run and return its session/run metadata."""
    db = _resolve_safe_db_path(db_path, repo_root)
    sid = session_id_for(repo_root, base_sha)
    run_id = f"gr-{uuid.uuid4().hex[:12]}"
    now = time.time()
    rev_raw = result.get("review")
    review_obj: dict[str, Any] = rev_raw if isinstance(rev_raw, dict) else {}
    blocking = list(review_obj.get("blocking") or [])
    summary = {
        "risk_level": result.get("risk_level"),
        "changed_files_count": result.get("changed_files_count"),
        "merge_eligible": bool(result.get("merge_eligible", False)),
        "review_only": bool(result.get("review_only", False)),
        "blocking_count": len(blocking),
        "verifier_profile": review_obj.get("verifier_profile"),
        "panel_mode": review_obj.get("panel_mode"),
    }
    conn = _connect(db)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO gate_sessions(session_id, repo_root, base_sha, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET updated_at = excluded.updated_at
                """,
                (sid, str(Path(repo_root).resolve()), base_sha, now, now),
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
                    result.get("rejection_reason"),
                    result.get("gate_digest"),
                    json.dumps(blocking, ensure_ascii=False),
                    json.dumps(summary, ensure_ascii=False),
                    now,
                ),
            )
            cnt_row = conn.execute("SELECT COUNT(*) AS n FROM gate_runs WHERE session_id = ?", (sid,)).fetchone()
            run_count = int(cnt_row["n"]) if cnt_row else 1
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
            LIMIT 50
            """,
            (sid, head_sha),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()

    prev_sha = ""
    prior_findings: list[Any] = []
    for row in rows:
        # Exclude advisory `review_only` runs so they neither overwrite nor clear authoritative full-gate lineage
        try:
            row_sum = json.loads(row["summary_json"] or "{}")
        except json.JSONDecodeError:
            row_sum = {}
        if isinstance(row_sum, dict) and bool(row_sum.get("review_only")):
            continue
        cand_sha = str(row["head_sha"] or "").strip()
        if not _is_ancestor(repo, cand_sha, head_sha):
            continue
        # Stop at the first intervening passing ancestor run (prior rejections are already resolved!)
        if bool(row["passed"]):
            return None
        try:
            parsed = json.loads(row["blocking_json"] or "[]")
        except json.JSONDecodeError:
            parsed = []
        if isinstance(parsed, list) and parsed:
            prev_sha = cand_sha
            prior_findings = parsed
            break
    if not prev_sha or not prior_findings:
        return None

    diff_nf = _daemon._git(
        ["-c", "core.hooksPath=/dev/null", "diff", "--no-ext-diff", "--name-only", "-z", f"{prev_sha}..{head_sha}"],
        repo,
    )
    if diff_nf.returncode != 0:
        return None
    rem_changed = {
        _review_plan.normalize_finding_path(p)
        for p in (diff_nf.stdout or "").split("\0")
        if p.strip()
    }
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
    return {
        "session_id": sid,
        "prev_rejected_sha": prev_sha,
        "remediation_changed_files": rem_changed,
        "remediation_caller_files": rem_callers,
        "remediation_diff_stat": rem_stat,
        "prior_findings": prior_findings[:25],
        "prior_finding_files": prior_files,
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
