"""Durable SQLite WAL control plane for Kapi 3.0.

Implements:
- Versioned Goals with compare-and-set (``revision``) mutations
- Dynamic Task DAG ready-queue (replaces rigid layer barriers)
- Leased Attempts with idempotency keys and expiry tracking
- Reserve-before-dispatch -> settle-actual BudgetLedger (total + daily USD caps)
- Evidence & Falsified-Route index (prevents repeating disproved approaches)
- Verified Checkpoint lineage (only Oracle-verified winners can promote)
- Human Sign-Off Inbox (exception-only human-in-the-loop)

All multi-step writes execute inside ``BEGIN IMMEDIATE`` transactions so
concurrent workers or abrupt process crashes never corrupt state or overspend.
"""

from __future__ import annotations

from . import policy
from .. import _legacy

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import continuity


VALID_GOAL_PHASES = frozenset(
    {"active", "paused", "paused_budget", "blocked", "needs_human", "verified", "aborted"}
)
VALID_TASK_STATUSES = frozenset(
    {"pending", "in_progress", "verified", "failed", "obsolete", "needs_human"}
)
VALID_ATTEMPT_STATUSES = frozenset(
    {"reserved", "running", "committed", "verifying", "verified", "rejected", "timed_out", "failed"}
)
VALID_APPROVAL_STATUSES = frozenset({"pending", "approved", "rejected"})


class StoreError(Exception):
    """Base error for Kapi 3.0 durable store."""


class ConflictError(StoreError):
    """Raised on CAS revision mismatch, stale lease, or duplicate idempotency."""


class BudgetExceededError(StoreError):
    """Raised when reserving budget would breach total or daily USD cap."""


class NotFoundError(StoreError):
    """Raised when a requested goal, task, attempt, or approval does not exist."""


def _utc_now() -> float:
    return time.time()


def _utc_day(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


def request_goal_id(repo_root: str | Path, request_id: str) -> str:
    return "goal-" + policy.digest([str(Path(repo_root).resolve()), request_id])[:24]


def tail_utf8_bytes(text: str, max_bytes: int) -> str:
    """Return the trailing UTF-8 bytes of ``text`` bounded strictly to ``max_bytes``."""
    if not text or max_bytes <= 0:
        return ""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return raw.decode("utf-8", errors="replace")
    return raw[-max_bytes:].decode("utf-8", errors="ignore")


def compute_receipt_fingerprint(cand_sha: str, receipt: dict[str, Any]) -> str:
    """Deterministic fingerprint of the exact Oracle receipt evidence reviewed for ``cand_sha``."""
    if receipt.get("contract_digest"):
        return policy.digest([cand_sha, {k:v for k,v in receipt.items() if k != "evidence_review"}])
    raw_m = receipt.get("metric_value")
    norm_metric = (
        float(raw_m)
        if (isinstance(raw_m, (int, float)) and not isinstance(raw_m, bool) and math.isfinite(float(raw_m)))
        else None
    )
    payload = {
        "cand": str(cand_sha or ""),
        "passed": receipt.get("passed") is True,
        "exit_code": int(receipt.get("exit_code") or 0),
        "metric": norm_metric,
        "oracle_version": str(receipt.get("oracle_version") or "1"),
        "stdout_tail": tail_utf8_bytes(str(receipt.get("stdout_tail") or ""), 1000),
        "stderr_tail": tail_utf8_bytes(str(receipt.get("stderr_tail") or ""), 500),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("ascii")
    ).hexdigest()[:24]


def review_matches_receipt(review: Any, cand_sha: str, receipt: dict[str, Any]) -> bool:
    """Return True iff ``review`` is an explicit approval matching ``cand_sha`` and exact receipt fingerprint."""
    if not isinstance(review, dict):
        return False
    if review.get("status") != "approve":
        return False
    if review.get("candidate_commit") != cand_sha:
        return False
    expected_fp = compute_receipt_fingerprint(cand_sha, receipt)
    return review.get("receipt_fingerprint") == expected_fp


def default_db_path(repo_root: Path | None = None) -> Path:
    """Return default SQLite database path under ``~/.kapi/v3/`` (zero repo intrusion).

    New databases are always created under the new name. When only a database written by
    Kapi <= 1.0.0 exists (legacy home dir / file name), that file is opened in place so
    existing goals keep working; it is never moved or copied.
    """
    parts: tuple[str, ...] = ()
    if repo_root is not None:
        parts = (str(repo_root.resolve()).replace("/", "-").lstrip("-") or "default",)
    new = _legacy.home_dir().joinpath("v3", *parts, _legacy.DB_FILENAME)
    for legacy in (
        # legacy file name inside the new dir (after a plain ``mv`` of the legacy home dir)
        _legacy.home_dir().joinpath("v3", *parts, _legacy.LEGACY_DB_FILENAME),
        _legacy.legacy_home_dir().joinpath("v3", *parts, _legacy.LEGACY_DB_FILENAME),
    ):
        if not new.exists() and legacy.exists():
            return legacy
    return new


_SCHEMA_SQL = (Path(__file__).with_name("static") / "schema_v3.sql").read_text(encoding="utf-8")


@dataclass(frozen=True)
class BudgetSnapshot:
    total_budget_usd: float
    daily_budget_usd: float
    total_committed_usd: float
    total_reserved_usd: float
    today_committed_usd: float
    today_reserved_usd: float
    utc_day: str

    @property
    def total_used_usd(self) -> float:
        return round(self.total_committed_usd + self.total_reserved_usd, 6)

    @property
    def today_used_usd(self) -> float:
        return round(self.today_committed_usd + self.today_reserved_usd, 6)

    @property
    def total_remaining_usd(self) -> float:
        return round(max(0.0, self.total_budget_usd - self.total_used_usd), 6)

    @property
    def today_remaining_usd(self) -> float:
        return round(max(0.0, self.daily_budget_usd - self.today_used_usd), 6)

    @property
    def dispatchable_usd(self) -> float:
        # A reservation made yesterday can still be settled today.
        return round(max(0.0, min(
            self.total_budget_usd - self.total_committed_usd,
            self.daily_budget_usd - self.today_committed_usd,
        ) - self.total_reserved_usd), 6)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_budget_usd": self.total_budget_usd,
            "daily_budget_usd": self.daily_budget_usd,
            "total_committed_usd": round(self.total_committed_usd, 6),
            "total_reserved_usd": round(self.total_reserved_usd, 6),
            "total_used_usd": self.total_used_usd,
            "total_remaining_usd": self.total_remaining_usd,
            "today_committed_usd": round(self.today_committed_usd, 6),
            "today_reserved_usd": round(self.today_reserved_usd, 6),
            "today_used_usd": self.today_used_usd,
            "today_remaining_usd": self.today_remaining_usd,
            "dispatchable_usd": self.dispatchable_usd,
            "utc_day": self.utc_day,
        }


def _bootstrap_schema(conn: sqlite3.Connection) -> None:
    # Concurrent first opens can race on journal_mode=WAL even with busy_timeout.
    # Only this frozen, idempotent DDL is replayable, never migrations or writes.
    deadline = time.monotonic() + 5.0
    delay = 0.01
    while True:
        try:
            conn.executescript(_SCHEMA_SQL)
            return
        except sqlite3.OperationalError as exc:
            remaining = deadline - time.monotonic()
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(0.2, delay * 2)


def _is_explicit_invalid_or_reserved_usage(raw_us: Any, *, actual_usd: Any = None) -> bool:
    """Return True when an explicit usage_source is non-string, whitespace-only, or non-measured fallback.

    An explicit empty string ``""`` is only valid for zero-dollar pre-dispatch cancellation (``actual_usd == 0.0``);
    any positive or unknown spend accompanied by ``usage_source=""`` fails closed as unmeasured.
    """
    if raw_us is None:
        return False
    if not isinstance(raw_us, str):
        return True
    if raw_us == "":
        return not (
            actual_usd is not None
            and not isinstance(actual_usd, bool)
            and isinstance(actual_usd, (int, float))
            and math.isfinite(float(actual_usd))
            and float(actual_usd) == 0.0
        )
    return raw_us.strip().lower() in (
        "",
        "reserved",
        "estimated",
        "unknown",
        "unmeasured",
        "host_unreported",
        "host_tokens_only",
    )


class KapiStore:
    """Thread-safe, crash-safe SQLite WAL store for Kapi 3.0."""

    def __init__(self, db_path: Path, *, read_only: bool = False):
        self.db_path = Path(db_path)
        self._read_only = bool(read_only)
        if not self._read_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if self._read_only:
            resolved_db = self.db_path.resolve()
            uri = f"{resolved_db.as_uri()}?mode=ro"
            # In a non-writable directory with no -wal sidecar present on the resolved target,
            # SQLite cannot create -shm; use immutable=1 strictly for that read-only directory case.
            wal_path = Path(f"{resolved_db}-wal")
            if not os.access(str(resolved_db.parent), os.W_OK) and not wal_path.exists():
                uri += "&immutable=1"
            conn = sqlite3.connect(
                uri,
                uri=True,
                timeout=10.0,
                isolation_level=None,
            )
        else:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=10.0,
                isolation_level=None,  # explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK
            )
        conn.row_factory = sqlite3.Row
        conn.create_function(_legacy.SQL_WRITER_FN, 0, lambda: policy.WRITER_VERSION)
        conn.create_function(_legacy.SQL_SERIES_FN, 0, lambda: policy._LEGACY_SERIES_VERSION)
        # Databases from Kapi <= 1.0.0 keep legacy-named triggers until _init_db migrates them.
        conn.create_function(_legacy.LEGACY_SQL_WRITER_FN, 0, lambda: policy.WRITER_VERSION)
        conn.create_function(_legacy.LEGACY_SQL_SERIES_FN, 0, lambda: policy._LEGACY_SERIES_VERSION)
        if self._read_only:
            conn.execute("PRAGMA query_only = ON;")
        else:
            conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            _bootstrap_schema(conn)
            # Idempotent forward migrations serialized under BEGIN IMMEDIATE to prevent multi-process races
            conn.execute("BEGIN IMMEDIATE;")
            try:
                continuity.migrate(conn)
                goal_cols = {r["name"] for r in conn.execute("PRAGMA table_info(goals)").fetchall()}
                for col, ddl in (
                    ("holdout_dir", "ALTER TABLE goals ADD COLUMN holdout_dir TEXT NOT NULL DEFAULT ''"),
                    ("holdout_hashes_json", "ALTER TABLE goals ADD COLUMN holdout_hashes_json TEXT NOT NULL DEFAULT '{}'"),
                    ("verifier_review_mode", "ALTER TABLE goals ADD COLUMN verifier_review_mode TEXT NOT NULL DEFAULT 'off'"),
                    ("budget_policy", "ALTER TABLE goals ADD COLUMN budget_policy TEXT NOT NULL DEFAULT 'hard'"),
                    ("execution_runtime", "ALTER TABLE goals ADD COLUMN execution_runtime TEXT NOT NULL DEFAULT 'local'"),
                    ("max_concurrency", "ALTER TABLE goals ADD COLUMN max_concurrency INTEGER NOT NULL DEFAULT 1"),
                ):
                    if col not in goal_cols:
                        try:
                            conn.execute(ddl)
                        except sqlite3.OperationalError as exc:
                            if "duplicate column name" not in str(exc).lower():
                                raise
                task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
                for col, ddl in (
                    ("generator_profile", "ALTER TABLE tasks ADD COLUMN generator_profile TEXT"),
                    ("generator_profile_hash", "ALTER TABLE tasks ADD COLUMN generator_profile_hash TEXT"),
                ):
                    if col not in task_cols:
                        try:
                            conn.execute(ddl)
                        except sqlite3.OperationalError as exc:
                            if "duplicate column name" not in str(exc).lower():
                                raise
                att_cols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)").fetchall()}
                for col, ddl in (
                    ("generator_vendor", "ALTER TABLE attempts ADD COLUMN generator_vendor TEXT NOT NULL DEFAULT ''"),
                    ("evidence_review_json", "ALTER TABLE attempts ADD COLUMN evidence_review_json TEXT"),
                    ("seal_json", "ALTER TABLE attempts ADD COLUMN seal_json TEXT"),
                    ("external_kind", "ALTER TABLE attempts ADD COLUMN external_kind TEXT"),
                ):
                    if col not in att_cols:
                        try:
                            conn.execute(ddl)
                        except sqlite3.OperationalError as exc:
                            if "duplicate column name" not in str(exc).lower():
                                raise
                apr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(human_approvals)").fetchall()}
                if "decision_idempotency_key" not in apr_cols:
                    try:
                        conn.execute("ALTER TABLE human_approvals ADD COLUMN decision_idempotency_key TEXT")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column name" not in str(exc).lower():
                            raise
                policy.migrate(conn)
                # Sync Orca, Outbox & Remote tables AFTER policy.migrate() so user_version is 32
                # and writer32_* triggers are properly installed on all auxiliary tables!
                if self._has_orca_tables_in_conn(conn):
                    self._ensure_orca_tables_in_conn(conn)
                if self._has_outbox_tables_in_conn(conn):
                    self._ensure_outbox_tables_in_conn(conn)
                if self._has_remote_tables_in_conn(conn):
                    self._ensure_remote_tables_in_conn(conn)
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        if self._read_only:
            raise PermissionError("KapiStore opened in read_only mode")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            if not self._has_outbox_tables_in_conn(conn):
                self._ensure_outbox_tables_in_conn(conn)
            if not self._has_remote_tables_in_conn(conn):
                self._ensure_remote_tables_in_conn(conn)
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def _ro(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _append_event(
        self, conn: sqlite3.Connection, goal_id: str, kind: str, payload: dict[str, Any]
    ) -> None:
        conn.execute(
            "INSERT INTO events (goal_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
            (goal_id, kind, json.dumps(payload, ensure_ascii=False), _utc_now()),
        )

    # ------------------------------------------------------------------
    # Goals
    # ------------------------------------------------------------------

    def create_goal(
        self,
        *,
        title: str,
        objective: str,
        repo_root: str | Path,
        oracle_cmd: str,
        base_branch: str = "main",
        goal_branch: str | None = None,
        protected_paths: list[str] | None = None,
        protected_hashes: dict[str, str] | None = None,
        metric_direction: str = "higher",
        target_metric: float | None = None,
        total_budget_usd: float = 50.0,
        daily_budget_usd: float = 15.0,
        max_no_progress_rounds: int = 5,
        max_rounds: int = 100,
        generator_profile: str = "deepseek",
        verifier_profile: str = "codex",
        holdout_dir: str | Path | None = None,
        verifier_review_mode: str = "off",
        budget_policy: str = "hard",
        goal_id: str | None = None,
        contract: dict | None = None,
        planner_profile: str | None = None,
        request_id: str | None = None,
        profile_hash: str | None = None,
        host: str = "cli",
        parent_goal: str | None = None,
        accept_replacements: bool = False,
        execution_runtime: str = "local",
        max_concurrency: int = 1,
    ) -> dict[str, Any]:
        if execution_runtime not in ("local", "orca"):
            raise ValueError("execution_runtime must be 'local' or 'orca'")
        if execution_runtime == "orca" and budget_policy not in ("soft", "observe"):
            raise ValueError("execution_runtime='orca' requires budget_policy='observe' or budget_policy='soft'")
        if type(max_concurrency) is not int or max_concurrency < 1:
            raise ValueError("max_concurrency must be an integer >= 1")
        if target_metric is not None and not math.isfinite(target_metric):
            raise ValueError("target must be finite")
        if max_rounds < 1 or max_no_progress_rounds < 1:
            raise ValueError("positive round limits required")
        if metric_direction not in ("higher", "lower"):
            raise ValueError("metric_direction must be 'higher' or 'lower'")
        if verifier_review_mode not in ("off", "milestone", "always"):
            raise ValueError("verifier_review_mode must be 'off', 'milestone', or 'always'")
        if budget_policy not in ("hard", "soft", "observe"):
            raise ValueError("budget_policy must be 'observe', 'soft', or 'hard'")
        if not (math.isfinite(total_budget_usd) and math.isfinite(daily_budget_usd)):
            raise ValueError("budget caps must be finite numbers")
        if total_budget_usd <= 0 or daily_budget_usd <= 0:
            raise ValueError("budget caps must be positive")
        resolved_repo = Path(repo_root).resolve()
        resolved_holdout = ""
        holdout_hashes: dict[str, str] = {}
        if holdout_dir:
            import subprocess as _sp
            from . import oracle as _oracle_mod

            hd = Path(holdout_dir).resolve()
            if not hd.is_dir():
                raise ValueError(f"holdout_dir does not exist or is not a directory: {hd}")
            repo_roots = [resolved_repo]
            if resolved_repo.is_dir():
                top_proc = _sp.run(
                    ["git", "-C", str(resolved_repo), "rev-parse", "--show-toplevel"],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                )
                if top_proc.returncode == 0 and top_proc.stdout.strip():
                    top_path = Path(top_proc.stdout.strip()).resolve()
                    if top_path not in repo_roots:
                        repo_roots.append(top_path)
            for rr in repo_roots:
                if hd.is_relative_to(rr):
                    raise ValueError(f"holdout_dir must live outside repo_root ({rr})")
                if rr.is_relative_to(hd):
                    raise ValueError(f"holdout_dir cannot be an ancestor of repo_root ({rr})")
            holdout_hashes = _oracle_mod.snapshot_holdout_hashes(hd)
            resolved_holdout = str(hd)
        base_sha = None
        if contract:
            from .contracts import validate_contract
            validate_contract(contract)
            if (oracle_cmd != contract["oracle_cmd"] or metric_direction != contract["metric_direction"]
                    or target_metric != contract["target_metric"]
                    or verifier_review_mode != contract["verifier_review_mode"]
                    or bool(resolved_holdout) != contract["holdout_enabled"]):
                raise ValueError("goal conditions differ from the confirmed contract")
            protected_paths = contract["protected_paths"]
            base_sha = contract["base_sha"]
            protected_hashes = contract["protected_hashes"]
            if holdout_hashes != contract["holdout_hashes"]:
                raise ValueError("holdout changed after preview")
        elif target_metric is not None and (resolved_repo / ".git").exists():
            from .contracts import resolve_base
            base_sha = resolve_base(resolved_repo, base_branch)
        create_hash_parts = [title, objective, str(resolved_repo), contract, oracle_cmd, metric_direction,
               target_metric,total_budget_usd,daily_budget_usd,max_no_progress_rounds,max_rounds,generator_profile,
               verifier_profile,planner_profile,verifier_review_mode,budget_policy,profile_hash,parent_goal,base_branch,goal_branch,resolved_holdout,protected_paths,protected_hashes]
        if execution_runtime != "local" or max_concurrency != 1:
            create_hash_parts.extend([execution_runtime, int(max_concurrency)])
        create_hash = policy.digest(create_hash_parts)
        if request_id:
            goal_id = request_goal_id(resolved_repo, request_id)
        gid = goal_id or f"goal-{uuid.uuid4().hex[:10]}"
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", gid):
            raise ValueError(f"invalid goal_id: {gid!r}")
        gbranch = goal_branch or f"kapi-v3/{gid}"
        if gbranch in ("main", "master", base_branch):
            raise ValueError(
                f"goal_branch cannot be protected branch {gbranch!r} (must isolate from {base_branch!r})"
            )
        now = _utc_now()
        with self._tx() as conn:
            if request_id:
                previous = conn.execute("SELECT * FROM goals WHERE goal_id=?", (gid,)).fetchone()
                if previous:
                    if previous["creation_digest"] != create_hash:
                        raise ConflictError("request id reused with different authorization")
                    return self._row_to_goal(previous)
            if parent_goal:
                old = conn.execute("SELECT * FROM goals WHERE goal_id=?",(parent_goal,)).fetchone()
                if (not old or old["repo_root"] != str(resolved_repo) or old["phase"] not in ("paused","verified","aborted")
                    or self._inflight_budget(conn, parent_goal)):
                    raise ConflictError("parent must be paused or closed with all costs settled")
                if old["phase"] == "paused":
                    conn.execute("UPDATE goals SET phase='aborted',revision=revision+1 WHERE goal_id=?",(parent_goal,))
            conn.execute(
                """
                INSERT INTO goals (
                    goal_id, revision, title, objective, repo_root, base_branch, goal_branch,
                    oracle_cmd, protected_paths_json, protected_hashes_json,
                    metric_direction, target_metric, phase,
                    total_budget_usd, daily_budget_usd, max_no_progress_rounds,
                    max_rounds, generator_profile, verifier_profile,
                    holdout_dir, holdout_hashes_json, verifier_review_mode, budget_policy, created_at, updated_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    gid,
                    title,
                    objective,
                    str(resolved_repo),
                    base_branch,
                    gbranch,
                    oracle_cmd,
                    json.dumps(protected_paths or [], ensure_ascii=False),
                    json.dumps(protected_hashes or {}, ensure_ascii=False),
                    metric_direction,
                    target_metric,
                    float(total_budget_usd),
                    float(daily_budget_usd),
                    int(max_no_progress_rounds),
                    int(max_rounds),
                    generator_profile,
                    verifier_profile,
                    resolved_holdout,
                    json.dumps(holdout_hashes, ensure_ascii=False),
                    verifier_review_mode,
                    budget_policy,
                    now,
                    now,
                ),
            )
            conn.execute("""UPDATE goals SET contract_json=?, base_sha=?, planner_profile=?,
                         creation_digest=?,profile_hash=?,created_by=?,policy_version=?,parent_goal=?,
                         execution_runtime=?,max_concurrency=?
                         WHERE goal_id=?""",
                         (json.dumps(contract) if contract else None,base_sha,planner_profile,create_hash,
                          profile_hash,host,policy.WRITER_VERSION,
                          parent_goal,execution_runtime,int(max_concurrency),gid))
            self._append_event(
                conn,
                gid,
                "goal.created",
                {
                    "title": title,
                    "total_budget_usd": total_budget_usd,
                    "daily_budget_usd": daily_budget_usd,
                    "generator_profile": generator_profile,
                    "verifier_profile": verifier_profile,
                },
            )
        return self.get_goal(gid)

    def supersede_empty_goals_for_replacement(
        self,
        *,
        replacement_goal_id: str,
        repo_root: str | Path,
        base_branch: str,
        title: str,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Atomically abort older untouched 0-attempt active goals on the same `(repo_root, base_branch, title)`.

        Runs inside a single `BEGIN IMMEDIATE` transaction so concurrent attempt reservations
        cannot race with the emptiness check and two concurrent launches cannot mutually abort
        each other (strict `(created_at, goal_id)` ordering + active check on replacement).
        """
        resolved_repo = str(Path(repo_root).resolve())
        superseded: list[str] = []
        active_siblings: list[dict[str, Any]] = []
        now = _utc_now()
        with self._tx() as conn:
            rep = conn.execute(
                "SELECT goal_id, phase, created_at FROM goals WHERE goal_id = ?",
                (replacement_goal_id,),
            ).fetchone()
            if not rep or str(rep["phase"]) != "active":
                return [], []
            rep_created = float(rep["created_at"] or 0.0)
            candidates = conn.execute(
                """
                SELECT goal_id, revision, rounds_completed, created_at
                FROM goals
                WHERE goal_id != ?
                  AND phase = 'active'
                  AND repo_root = ?
                  AND base_branch = ?
                  AND title = ?
                ORDER BY created_at ASC, goal_id ASC
                """,
                (replacement_goal_id, resolved_repo, base_branch, title),
            ).fetchall()
            for row in candidates:
                pgid = str(row["goal_id"])
                p_rounds = int(row["rounds_completed"] or 0)
                p_created = float(row["created_at"] or 0.0)
                is_older = (p_created < rep_created) or (p_created == rep_created and pgid < replacement_goal_id)
                att_cnt = int(
                    conn.execute("SELECT COUNT(*) FROM attempts WHERE goal_id = ?", (pgid,)).fetchone()[0]
                )
                ledger_cnt = int(
                    conn.execute("SELECT COUNT(*) FROM budget_ledger WHERE goal_id = ?", (pgid,)).fetchone()[0]
                )
                cp_cnt = int(
                    conn.execute("SELECT COUNT(*) FROM checkpoints WHERE goal_id = ?", (pgid,)).fetchone()[0]
                )
                apr_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM human_approvals WHERE goal_id = ?",
                        (pgid,),
                    ).fetchone()[0]
                )
                is_untouched = (p_rounds == 0 and att_cnt == 0 and ledger_cnt == 0 and cp_cnt == 0 and apr_cnt == 0)
                if is_older and is_untouched:
                    cur = conn.execute(
                        """
                        UPDATE goals
                        SET phase = 'aborted',
                            revision = revision + 1,
                            blocked_code = 'superseded_empty_goal',
                            blocked_message = ?,
                            updated_at = ?
                        WHERE goal_id = ?
                          AND phase = 'active'
                          AND rounds_completed = 0
                          AND NOT EXISTS (SELECT 1 FROM attempts WHERE goal_id = ?)
                          AND NOT EXISTS (SELECT 1 FROM budget_ledger WHERE goal_id = ?)
                          AND NOT EXISTS (SELECT 1 FROM checkpoints WHERE goal_id = ?)
                          AND NOT EXISTS (SELECT 1 FROM human_approvals WHERE goal_id = ?)
                        """,
                        (
                            f"Superseded before first attempt by replacement goal {replacement_goal_id}",
                            now,
                            pgid,
                            pgid,
                            pgid,
                            pgid,
                            pgid,
                        ),
                    )
                    if cur.rowcount == 1:
                        self._append_event(
                            conn,
                            pgid,
                            "goal.phase_changed",
                            {
                                "phase": "aborted",
                                "blocked_code": "superseded_empty_goal",
                                "superseded_by": replacement_goal_id,
                            },
                        )
                        superseded.append(pgid)
                        continue
                active_siblings.append({"goal_id": pgid, "rounds_completed": p_rounds, "attempts": att_cnt})
        return superseded, active_siblings

    def _row_to_goal(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["protected_paths"] = json.loads(d.pop("protected_paths_json", "[]") or "[]")
        d["protected_hashes"] = json.loads(d.pop("protected_hashes_json", "{}") or "{}")
        for key in ("contract", "final", "rewarded", "baseline"):
            d[key] = json.loads(d.pop(key + "_json", None) or "null")
        raw_hh = d.pop("holdout_hashes_json", "{}")
        d["holdout_hashes"] = json.loads(raw_hh) if raw_hh else {}
        return d

    def get_goal(self, goal_id: str) -> dict[str, Any]:
        with self._ro() as conn:
            row = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            return self._row_to_goal(row)

    @staticmethod
    def _series_ids_in_conn(conn: sqlite3.Connection, goal_id: str) -> list[str]:
        row = conn.execute("SELECT 1 FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"goal not found: {goal_id}")
        return [goal_id]

    def list_goals(self, phase: str | None = None) -> list[dict[str, Any]]:
        with self._ro() as conn:
            if phase:
                rows = conn.execute(
                    "SELECT * FROM goals WHERE phase = ? ORDER BY updated_at DESC", (phase,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM goals ORDER BY updated_at DESC").fetchall()
            return [self._row_to_goal(r) for r in rows]

    @staticmethod
    def _resume_candidates(conn, gid, prior_revision, revision, clear_deferral, now):
        """Only a valid working version can anchor an already-paid candidate.

        A negative read-only check is evidence about an obligation. It does
        not invalidate the underlying version.
        """
        current = policy.working_sha(conn, gid)
        conn.execute(
            """UPDATE attempts SET goal_revision=?, updated_at=?,
                   evidence_review_json=CASE WHEN ? AND json_valid(evidence_review_json)
                       AND json_extract(evidence_review_json,'$.status')='defer'
                       THEN NULL ELSE evidence_review_json END
               WHERE goal_id=? AND status IN ('committed','verifying') AND goal_revision<=?
                 AND (base_commit IS NULL OR base_commit='' OR base_commit=?
                      OR (? IS NULL AND base_commit NOT IN (
                          SELECT candidate_commit FROM attempts WHERE goal_id=? AND status='rejected'
                          AND candidate_commit IS NOT NULL AND candidate_commit IS NOT base_commit)))""",
            (revision, now, clear_deferral, gid, prior_revision, current, current, gid),
        )

    @staticmethod
    def _pending_resume_blocker_in_conn(
        conn: sqlite3.Connection,
        goal_id: str,
        *,
        exclude_approval_id: str | None = None,
    ) -> tuple[str, str] | None:
        """Return ``(approval_id, blocker_label)`` if an unresolved safety/worker approval blocks resuming."""
        if exclude_approval_id is not None:
            rows = conn.execute(
                """SELECT approval_id, kind, details_json FROM human_approvals
                   WHERE goal_id = ? AND status = 'pending' AND approval_id != ?
                     AND kind IN ('switch_worker', 'fenced_unknown', 'external_result', 'blocked_escalation')""",
                (goal_id, exclude_approval_id),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT approval_id, kind, details_json FROM human_approvals
                   WHERE goal_id = ? AND status = 'pending'
                     AND kind IN ('switch_worker', 'fenced_unknown', 'external_result', 'blocked_escalation')""",
                (goal_id,),
            ).fetchall()
        for r in rows:
            kind = str(r["kind"])
            if kind in ("switch_worker", "fenced_unknown", "external_result"):
                return str(r["approval_id"]), kind
            if kind == "blocked_escalation":
                try:
                    det = json.loads(r["details_json"] or "{}")
                except Exception:
                    det = {}
                if isinstance(det, dict) and det.get("worktree_locked") is True:
                    return str(r["approval_id"]), "fenced_unknown"
        return None

    def update_goal_phase(
        self,
        goal_id: str,
        *,
        expected_revision: int,
        phase: str,
        blocked_code: str | None = None,
        blocked_message: str | None = None,
        add_max_rounds: int = 0,
        retry_failed_tasks: bool = False,
        add_total_budget_usd: float = 0.0,
        add_daily_budget_usd: float = 0.0,
        budget_policy: str | None = None,
        idempotency_key: str | None = None,
        command_digest: str | None = None,
    ) -> dict[str, Any]:
        if phase == "verified":
            raise ConflictError("completion requires independent verification")
        if phase not in VALID_GOAL_PHASES:
            raise ValueError(f"invalid goal phase: {phase}")
        if budget_policy is not None and budget_policy not in ("hard", "soft", "observe"):
            raise ValueError("budget_policy must be 'observe', 'soft', or 'hard'")
        if int(add_max_rounds) < 0:
            raise ValueError("add_max_rounds must be >= 0")
        if not (math.isfinite(add_total_budget_usd) and math.isfinite(add_daily_budget_usd)):
            raise ValueError("budget increments must be finite")
        if add_total_budget_usd < 0 or add_daily_budget_usd < 0:
            raise ValueError("budget increments must be >= 0")
        with self._tx() as conn:
            now = _utc_now()
            prior = conn.execute("SELECT phase, budget_policy FROM goals WHERE goal_id=?", (goal_id,)).fetchone()
            if prior and prior["phase"] in ("verified","aborted"):
                raise ConflictError("closed goal cannot be reactivated")
            eff_bp = budget_policy if budget_policy is not None else (str(prior["budget_policy"]) if prior else "hard")
            if phase == "active":
                grow = conn.execute(
                    "SELECT phase, blocked_code, rounds_completed, max_rounds, budget_policy FROM goals WHERE goal_id = ?",
                    (goal_id,),
                ).fetchone()
                if grow is not None:
                    new_max = int(grow["max_rounds"]) + int(add_max_rounds)
                    if int(grow["rounds_completed"]) >= new_max and not policy.final_pending(conn,goal_id):
                        raise ConflictError(
                            f"cannot activate goal {goal_id} with rounds_completed={grow['rounds_completed']} "
                            f">= max_rounds={new_max}; pass add_max_rounds > 0"
                        )
                    pending_blocker = self._pending_resume_blocker_in_conn(conn, goal_id)
                    if pending_blocker is not None:
                        baid, bkind = pending_blocker
                        if bkind == "switch_worker":
                            raise ConflictError(
                                f"cannot resume goal {goal_id} with pending switch_worker approval ({baid}); "
                                f"run `kapi goal set-worker` to switch workers or `kapi goal approve --approval-id {baid} --decision approved --resume-goal` after re-authenticating"
                            )
                        raise ConflictError(
                            f"cannot resume goal {goal_id} with pending {bkind} approval ({baid}); decide it via `kapi goal approve` first"
                        )
                    if eff_bp == "observe":
                        conn.execute(
                            """
                            UPDATE human_approvals
                            SET status = 'approved',
                                decision_note = 'auto-resolved: switched goal to budget_policy=observe',
                                decided_at = ?
                            WHERE goal_id = ? AND kind = 'budget_increase' AND status = 'pending'
                            """,
                            (now, goal_id),
                        )
                    else:
                        pending_bud = conn.execute(
                            "SELECT 1 FROM human_approvals WHERE goal_id = ? AND kind = 'budget_increase' AND status = 'pending' LIMIT 1",
                            (goal_id,),
                        ).fetchone()
                        snap_act = self._budget_snapshot_in_conn(conn, goal_id, utc_day=_utc_day(now))
                        if (
                            pending_bud is not None
                            or snap_act.total_committed_usd > snap_act.total_budget_usd + float(add_total_budget_usd) + 1e-9
                            or snap_act.today_committed_usd > snap_act.daily_budget_usd + float(add_daily_budget_usd) + 1e-9
                        ):
                            raise ConflictError(
                                f"cannot resume goal {goal_id} with pending budget_increase approval or over-cap spend"
                            )
            prev_phase = str(grow["phase"]) if (phase == "active" and grow is not None) else ""
            prev_blocked_code = str(grow["blocked_code"] or "") if (phase == "active" and grow is not None) else ""
            cur = conn.execute(
                """
                UPDATE goals
                SET phase = ?, blocked_code = ?, blocked_message = ?,
                    budget_policy = COALESCE(?, budget_policy),
                    max_rounds = max_rounds + ?,
                    total_budget_usd = total_budget_usd + ?,
                    daily_budget_usd = daily_budget_usd + ?,
                    no_progress_streak = CASE WHEN ? = 'active' THEN 0 ELSE no_progress_streak END,
                    revision = revision + 1, updated_at = ?
                WHERE goal_id = ? AND revision = ?
                """,
                (
                    phase,
                    blocked_code,
                    blocked_message,
                    budget_policy,
                    int(add_max_rounds),
                    float(add_total_budget_usd),
                    float(add_daily_budget_usd),
                    phase,
                    now,
                    goal_id,
                    expected_revision,
                ),
            )
            if cur.rowcount == 0:
                raise ConflictError(
                    f"goal revision conflict for {goal_id} (expected_revision={expected_revision})"
                )
            if phase == "active" and prev_phase == "paused":
                # Only the pending review of an already sealed, measured
                # candidate may continue after manual pause. Do not revive
                # the worker or unrelated stale attempts on earlier plans.
                conn.execute(
                    """UPDATE attempts SET goal_revision=?,updated_at=?
                       WHERE goal_id=? AND goal_revision=? AND status='verifying'
                       AND oracle_receipt_json IS NOT NULL
                       AND (base_commit=COALESCE((SELECT commit_sha FROM checkpoints
                           WHERE goal_id=? ORDER BY rowid DESC LIMIT 1),base_commit))""",
                    (expected_revision + 1, now, goal_id, expected_revision - 1, goal_id),
                )
            preserves_candidates = prev_phase == "paused_budget" or (
                prev_phase == "needs_human"
                and prev_blocked_code in ("verifier_review_unavailable", "verifier_review_config_error")
            )
            reset_defer_er = prev_phase == "needs_human" and prev_blocked_code in (
                "verifier_review_unavailable",
                "verifier_review_config_error",
            )
            if phase == "active" and preserves_candidates:
                self._resume_candidates(conn, goal_id, int(expected_revision), int(expected_revision)+1,
                                        reset_defer_er, now)
            if phase == "active" and retry_failed_tasks:
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'pending', retry_count = 0, owner_attempt_id = NULL,
                        last_error = NULL, revision = revision + 1, updated_at = ?
                    WHERE goal_id = ? AND status = 'failed' AND kind!='final'
                    """,
                    (now, goal_id),
                )
            phase_ev_payload: dict[str, Any] = {
                "phase": phase,
                "blocked_code": blocked_code,
                "blocked_message": blocked_message,
                "add_max_rounds": int(add_max_rounds),
                "retry_failed_tasks": bool(retry_failed_tasks),
            }
            if isinstance(idempotency_key, str) and idempotency_key.strip():
                phase_ev_payload["idempotency_key"] = idempotency_key.strip()
            if isinstance(command_digest, str) and command_digest.strip():
                phase_ev_payload["command_digest"] = command_digest.strip()
            self._append_event(
                conn,
                goal_id,
                "goal.phase_changed",
                phase_ev_payload,
            )
        return self.get_goal(goal_id)

    def apply_replan(
        self,
        goal_id: str,
        *,
        expected_revision: int,
        new_tasks: list[dict[str, Any]],
        max_replans: int,
        reason: str = "replan",
        known_task_ids: set[str] | None = None,
        reservation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Atomically verify revision + replan cap + reservation ownership, and apply a validated DAG delta."""
        if not new_tasks:
            raise ValueError("new_tasks must be non-empty")
        now = _utc_now()
        created_ids: list[str] = []
        with self._tx() as conn:
            grow = conn.execute(
                "SELECT * FROM goals WHERE goal_id = ?",
                (goal_id,),
            ).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            if grow["phase"] != "active":
                raise ConflictError(f"goal {goal_id} is not active ({grow['phase']})")
            if int(grow["revision"]) != int(expected_revision):
                raise ConflictError(
                    f"goal revision conflict for {goal_id} (expected={expected_revision}, actual={grow['revision']})"
                )
            if int(grow["rounds_completed"]) >= int(grow["max_rounds"]):
                raise ConflictError(f"max_rounds exceeded for {goal_id}")
            if reservation_id is not None:
                res_exists = conn.execute(
                    "SELECT 1 FROM budget_ledger WHERE goal_id = ? AND attempt_id IS NULL AND entry_id = ? AND entry_type = 'reserve' LIMIT 1",
                    (goal_id, reservation_id),
                ).fetchone()
                rel_exists = conn.execute(
                    "SELECT 1 FROM budget_ledger WHERE goal_id = ? AND attempt_id IS NULL AND entry_type = 'release' AND note = ? LIMIT 1",
                    (goal_id, f"release:{reservation_id}"),
                ).fetchone()
                if res_exists is None or rel_exists is not None:
                    raise ConflictError(f"replan reservation {reservation_id} was already released/reclaimed")
            if grow["contract_json"] and (not grow["start_key"] or grow["wait_kind"]):
                raise ConflictError("cannot replan before start or during a wait")
            if grow["contract_json"] and (known_task_ids is None or reservation_id is None):
                raise ConflictError("bound replanning requires a reserved planner and a task snapshot")
            if known_task_ids is not None:
                cur_rows = conn.execute(
                    "SELECT task_id, status, depends_on_json FROM tasks WHERE goal_id = ? AND status != 'obsolete'",
                    (goal_id,),
                ).fetchall()
                status_map = {r["task_id"]: r["status"] for r in cur_rows}
                for r in cur_rows:
                    if r["status"] == "in_progress":
                        raise ConflictError(f"in-progress task blocks replan: {r['task_id']}")
                    if r["task_id"] not in known_task_ids:
                        raise ConflictError(f"new task added during replan: {r['task_id']}")
                    if r["status"] == "pending":
                        deps = json.loads(r["depends_on_json"])
                        if all(status_map.get(d) == "verified" for d in deps):
                            raise ConflictError(f"ready task exists during replan: {r['task_id']}")
            if self._count_replan_slots_in_conn(conn, goal_id, reservation_id) >= int(max_replans):
                raise ConflictError(f"max_replans={max_replans} exceeded for {goal_id}")

            for item_chk in new_tasks:
                if isinstance(item_chk, dict) and "priority" in item_chk and item_chk["priority"] is not None:
                    raw_p = item_chk["priority"]
                    if isinstance(raw_p, bool):
                        raise ValueError("invalid task priority")
                    try:
                        p_int = int(raw_p)
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise ValueError("invalid task priority") from exc
                    if p_int < -(1 << 63) or p_int > (1 << 63) - 1:
                        raise ValueError("invalid task priority")
            new_rev = int(expected_revision) + 1
            conn.execute(
                "UPDATE goals SET revision = ?, updated_at = ? WHERE goal_id = ?",
                (new_rev, now, goal_id),
            )
            created_ids = policy.apply_plan(conn, grow, new_rev, new_tasks, now)
            self._append_event(
                conn,
                goal_id,
                "goal.replanned",
                {
                    "new_revision": new_rev,
                    "reason": reason,
                    "new_tasks": created_ids,
                    "reservation_id": reservation_id,
                },
            )
        return [self.get_task(tid) for tid in created_ids]

    def plan_digest(self, goal_id: str) -> str:
        with self._ro() as conn:
            return policy.plan_digest(conn, goal_id)

    def amend_task(
        self,
        goal_id: str,
        task_id: str,
        *,
        expected_revision: int,
        description: str | None = None,
        append_note: str | None = None,
        retry_failed: bool = False,
        host: str = "cli",
    ) -> dict[str, Any]:
        """Clarify a task's description (and optionally reset a failed task) while goal is paused/needs_human.

        Zero-Trust invariant: never modifies contract, protected_paths, oracle_cmd, write_scopes,
        or scenario_ids. Logs an immutable `task.amended` audit event and bumps goal revision.
        """
        from .registry import scan_secrets

        if description is not None and append_note is not None:
            raise ValueError("specify at most one of --description or --append-note")
        if description is None and append_note is None and not retry_failed:
            raise ValueError("amend_task requires --description, --append-note, or --retry")
        if description is not None and not description.strip():
            raise ValueError("description must be non-empty")
        if append_note is not None and not append_note.strip():
            raise ValueError("append_note must be non-empty")
        if scan_secrets(description or "") or scan_secrets(append_note or ""):
            raise ValueError("task_amendment_contains_secrets")

        now = _utc_now()
        with self._tx() as conn:
            grow = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            if int(grow["revision"]) != int(expected_revision):
                raise ConflictError("stale goal revision")
            if grow["phase"] not in ("needs_human", "paused", "paused_budget", "blocked"):
                raise ConflictError(
                    f"amend_task requires goal in needs_human or paused phase (got {grow['phase']!r})"
                )
            if grow["contract_json"] and not grow["start_key"]:
                raise ConflictError("goal has not started yet; modify plan via add-task before start")
            trow = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ? AND goal_id = ?",
                (task_id, goal_id),
            ).fetchone()
            if trow is None:
                raise NotFoundError(f"task not found: {task_id}")
            if trow["kind"] == "final":
                raise ConflictError("cannot amend final verification task")
            if trow["status"] not in ("pending", "failed"):
                raise ConflictError(f"cannot amend task in status {trow['status']!r} (must be pending or failed)")
            # Prevent bumping goals.revision while ANY attempt in this goal is in-flight or awaiting verification/review
            inflight = conn.execute(
                """SELECT task_id, status FROM attempts WHERE goal_id = ?
                   AND status IN ('reserved', 'running', 'committed', 'verifying')
                   LIMIT 1""",
                (goal_id,),
            ).fetchone()
            if inflight is not None:
                raise ConflictError(
                    f"cannot amend task while goal has in-flight/verifying attempt on {inflight['task_id']} ({inflight['status']})"
                )
            # Do not allow amending/resetting tasks guarded by pending fenced_unknown / external_result approvals
            pending_safety_aprs = conn.execute(
                """SELECT approval_id, kind, details_json FROM human_approvals
                   WHERE goal_id = ? AND status = 'pending'
                   AND kind IN ('fenced_unknown', 'external_result', 'blocked_escalation')""",
                (goal_id,),
            ).fetchall()
            for apr_row in pending_safety_aprs:
                try:
                    det = json.loads(apr_row["details_json"] or "{}")
                except Exception:
                    det = {}
                if not isinstance(det, dict):
                    continue
                if apr_row["kind"] == "blocked_escalation" and det.get("worktree_locked") is not True:
                    continue
                guarded_task_id = det.get("task_id")
                if not guarded_task_id and det.get("attempt_id"):
                    att_owner = conn.execute(
                        "SELECT task_id FROM attempts WHERE attempt_id = ? AND goal_id = ?",
                        (str(det["attempt_id"]), goal_id),
                    ).fetchone()
                    if att_owner is not None:
                        guarded_task_id = att_owner["task_id"]
                if guarded_task_id == task_id:
                    raise ConflictError(
                        f"cannot amend task guarded by pending {apr_row['kind']} approval ({apr_row['approval_id']})"
                    )

            new_desc = trow["description"]
            if description is not None:
                new_desc = description.strip()
            elif append_note is not None:
                new_desc = f"{trow['description'].rstrip()}\n\n[Clarification]\n{append_note.strip()}"

            reset_applied = bool(
                retry_failed and (trow["status"] == "failed" or int(trow["retry_count"] or 0) > 0)
            )
            if description is None and append_note is None and not reset_applied:
                raise ConflictError("task is already pending with retry_count=0; nothing to amend")
            if reset_applied:
                conn.execute(
                    """UPDATE tasks
                       SET description = ?, status = 'pending', retry_count = 0,
                           last_error = NULL, revision = revision + 1, updated_at = ?
                       WHERE task_id = ?""",
                    (new_desc, now, task_id),
                )
            else:
                conn.execute(
                    """UPDATE tasks
                       SET description = ?, revision = revision + 1, updated_at = ?
                       WHERE task_id = ?""",
                    (new_desc, now, task_id),
                )
            conn.execute(
                "UPDATE goals SET revision = revision + 1, updated_at = ? WHERE goal_id = ?",
                (now, goal_id),
            )
            self._append_event(
                conn,
                goal_id,
                "task.amended",
                {
                    "task_id": task_id,
                    "host": host,
                    "retry_reset": reset_applied,
                    "note_appended": append_note is not None,
                    "description_sha256": hashlib.sha256(new_desc.encode("utf-8")).hexdigest(),
                },
            )
        return {"goal": self.get_goal(goal_id), "task": self.get_task(task_id)}

    def start(
        self,
        goal_id: str,
        plan_digest: str,
        start_key: str,
        host: str = "cli",
    ):
        with self._tx() as conn:
            goal = conn.execute("SELECT * FROM goals WHERE goal_id=?", (goal_id,)).fetchone()
            if not goal or not goal["contract_json"] or not start_key:
                raise ValueError("registered contract and start key required")
            if goal["start_key"]:
                if goal["start_key"] != start_key or goal["initial_digest"] != plan_digest:
                    raise ConflictError("initial plan already sealed")
            else:
                if policy.plan_digest(conn, goal_id) != plan_digest or goal["phase"] != "active":
                    raise ConflictError("plan incomplete or changed")
                conn.execute(
                    "UPDATE goals SET initial_digest=?,start_key=?,revision=revision+1 WHERE goal_id=?",
                    (plan_digest, start_key, goal_id),
                )
                self._append_event(
                    conn,
                    goal_id,
                    "goal.started",
                    {"host": host, "digest": plan_digest},
                )
        return self.get_goal(goal_id)

    @staticmethod
    def _remediation_escalation_status(
        conn: sqlite3.Connection,
        goal_id: str,
        *,
        attempt_id: str | None = None,
        used_rems: int | None = None,
    ) -> str | None:
        rows = conn.execute(
            "SELECT status, details_json FROM human_approvals WHERE goal_id = ? AND kind = 'blocked_escalation' ORDER BY rowid DESC",
            (goal_id,),
        ).fetchall()
        for r in rows:
            try:
                det = json.loads(r["details_json"] or "{}")
            except Exception:
                continue
            if not isinstance(det, dict):
                continue
            if det.get("reason") != "remediation_limit_reached" and det.get("used_remediations") is None:
                continue
            if attempt_id is not None and det.get("attempt_id") != attempt_id and det.get("source_attempt_id") != attempt_id:
                continue
            if used_rems is not None and det.get("used_remediations") != used_rems:
                continue
            return str(r["status"])
        return None

    def has_remediation_escalation(self, goal_id: str, *, attempt_id: str, used_rems: int) -> str | None:
        with self._ro() as conn:
            return self._remediation_escalation_status(conn, goal_id, attempt_id=attempt_id, used_rems=used_rems)

    def add_remediation_tasks(
        self,
        goal_id: str,
        *,
        source_attempt_id: str,
        tasks: list[dict[str, Any]],
        expected_revision: int | None = None,
        max_remediations: int = 3,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Atomically attach host-authorized remediation tasks after a rejected final/review attempt.

        Preserves contract, protected_paths, Oracle, and reviewer policy immutably while
        retiring stale failed ``final`` tasks so a fresh final review runs after repair.
        """
        if not tasks:
            raise ValueError("remediation requires at least one task")
        if max_remediations < 1 or max_remediations > 5:
            raise ValueError("max_remediations must be in 1..5")
        now = _utc_now()
        limit_exceeded = False
        with self._tx() as conn:
            grow = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            if grow["phase"] in ("verified", "aborted"):
                raise ConflictError(f"goal already closed (phase={grow['phase']})")
            if expected_revision is not None and int(grow["revision"]) != int(expected_revision):
                raise ConflictError(
                    f"revision mismatch: expected {expected_revision}, got {grow['revision']}"
                )
            if self._pending_approval(conn, goal_id):
                raise ConflictError("pending_human_approval_blocks_remediation")
            allowed_blocked = (
                None,
                "",
                "manual_pause",
                "planner_unavailable",
                "final_review_remediation_required",
                "final_rejected",
                "remediation_limit_reached",
            )
            if grow["phase"] in ("needs_human", "paused"):
                if grow["blocked_code"] not in allowed_blocked:
                    raise ConflictError(
                        f"cannot add remediation while blocked on {grow['blocked_code']!r}"
                    )
            elif grow["phase"] != "active":
                raise ConflictError(f"cannot add remediation in phase={grow['phase']!r}")
            if grow["wait_kind"]:
                raise ConflictError(f"cannot add remediation while waiting on {grow['wait_kind']!r}")

            # Replay idempotency check
            prior_events = [
                json.loads(r["payload_json"] or "{}")
                for r in conn.execute(
                    "SELECT payload_json FROM events WHERE goal_id = ? AND kind = 'remediation.added' ORDER BY seq",
                    (goal_id,),
                ).fetchall()
            ]
            if idempotency_key:
                for pe in prior_events:
                    if pe.get("idempotency_key") == idempotency_key:
                        return {
                            "ok": True,
                            "idempotent_replay": True,
                            "goal_id": goal_id,
                            "revision": int(grow["revision"]),
                            "remediation_index": pe.get("remediation_index", len(prior_events)),
                            "task_ids": pe.get("task_ids", []),
                            "source_attempt_id": source_attempt_id,
                        }

            # Expanding past the default 3-remediation cap (or while blocked on remediation_limit_reached)
            # ALWAYS requires affirmative human approval, even after manual goal resume.
            if grow["blocked_code"] == "remediation_limit_reached" or (len(prior_events) >= 3 and len(prior_events) < max_remediations):
                esc_status = self._remediation_escalation_status(conn, goal_id)
                if esc_status != "approved":
                    raise ConflictError(
                        f"remediation_expansion_not_approved (latest escalation status={esc_status!r})"
                    )

            inflight = conn.execute(
                "SELECT attempt_id FROM attempts WHERE goal_id = ? AND status IN ('reserved','running','committed','verifying') LIMIT 1",
                (goal_id,),
            ).fetchone()
            if inflight is not None:
                raise ConflictError(
                    f"cannot add remediation while attempt {inflight['attempt_id']} is still in flight"
                )

            srow = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ? AND goal_id = ?",
                (source_attempt_id, goal_id),
            ).fetchone()
            if srow is None:
                raise NotFoundError(f"source attempt not found in goal: {source_attempt_id}")
            if srow["status"] not in ("rejected", "failed"):
                raise ConflictError(f"source attempt {source_attempt_id} is not rejected/failed")
            stask = conn.execute("SELECT kind FROM tasks WHERE task_id = ?", (srow["task_id"],)).fetchone()
            ev_rev = json.loads(srow["evidence_review_json"] or "null")
            is_review_reject = isinstance(ev_rev, dict) and (
                ev_rev.get("status") == "reject"
                or (ev_rev.get("readonly_review") or {}).get("verdict") == "reject"
            )
            if not (is_review_reject or (stask and stask["kind"] == "final")):
                raise ConflictError(
                    f"source attempt {source_attempt_id} is neither a rejected final nor a rejected review"
                )

            findings_digest = hashlib.sha256(
                json.dumps(ev_rev or {"reason": srow["rejection_reason"]}, sort_keys=True, ensure_ascii=True).encode("utf-8")
            ).hexdigest()[:16]
            if len(prior_events) >= max_remediations:
                lim_msg = f"Remediation limit ({max_remediations}) reached; human decision required"
                conn.execute(
                    "UPDATE goals SET phase='needs_human', blocked_code='remediation_limit_reached', blocked_message=?, revision=revision+1, updated_at=? WHERE goal_id=?",
                    (lim_msg, now, goal_id),
                )
                prior_esc = self._remediation_escalation_status(
                    conn, goal_id, attempt_id=source_attempt_id, used_rems=len(prior_events)
                )
                if not self._pending_approval(conn, goal_id) and prior_esc != "approved":
                    conn.execute(
                        """
                        INSERT INTO human_approvals (
                            approval_id, goal_id, kind, title, details_json, status, created_at
                        ) VALUES (?, ?, 'blocked_escalation', ?, ?, 'pending', ?)
                        """,
                        (
                            f"apr-{uuid.uuid4().hex[:8]}",
                            goal_id,
                            lim_msg,
                            json.dumps(
                                {
                                    "reason": "remediation_limit_reached",
                                    "source_attempt_id": source_attempt_id,
                                    "attempt_id": source_attempt_id,
                                    "used_remediations": len(prior_events),
                                    "max_remediations": max_remediations,
                                },
                                ensure_ascii=True,
                            ),
                            now,
                        ),
                    )
                limit_exceeded = True
            elif any(pe.get("findings_digest") == findings_digest for pe in prior_events):
                raise ConflictError("duplicate_remediation_findings: same findings already remediated")
            else:
                contract = json.loads(grow["contract_json"] or "null")
                protected_paths = json.loads(grow["protected_paths_json"] or "[]")
                new_rev = int(grow["revision"]) + 1
                remediation_idx = len(prior_events) + 1
                created_ids: list[str] = []
                for idx, spec in enumerate(tasks, start=1):
                    kind = str(spec.get("kind") or "code")
                    if kind != "code":
                        raise ValueError(f"remediation task kind must be 'code', got {kind!r}")
                    if spec.get("optional"):
                        raise ValueError("remediation tasks cannot be optional")
                    subj = str(spec.get("subject") or "").strip()
                    desc = str(spec.get("description") or "").strip()
                    if not subj or not desc:
                        raise ValueError("remediation task requires non-empty subject and description")
                    w_scopes = spec.get("write_scopes")
                    scen_ids = list(spec.get("scenario_ids") or [])
                    tkey = spec.get("task_key") or f"rem-{remediation_idx:02d}-{idx:02d}-{uuid.uuid4().hex[:6]}"
                    prio = int(spec.get("priority") or (90 + idx))
                    mret = int(spec.get("max_retries") or 3)
                    if contract:
                        w_scopes = policy.validate_task(contract, "code", scen_ids, w_scopes)
                    elif w_scopes is not None:
                        if not isinstance(w_scopes, list):
                            raise ValueError("write_scopes must be a list of strings")
                        from . import contracts as _contracts

                        validated_ws: list[str] = []
                        for raw_s in w_scopes:
                            if not isinstance(raw_s, str):
                                raise ValueError(f"invalid_write_scope:{raw_s!r}")
                            canon = _contracts.format_canonical_scope(raw_s, strict=True)
                            pf, _md = _contracts.canonicalize_scope_rule(canon, strict=True)
                            if pf and any(_contracts.scope_matches_path(pp, pf) for pp in protected_paths if pp):
                                raise ValueError(f"remediation_scope_protected:{canon}")
                            validated_ws.append(canon)
                        w_scopes = sorted(set(validated_ws))
                    tid = f"task-{uuid.uuid4().hex[:8]}"
                    item_digest = policy.digest([subj, desc, "code", [], scen_ids, False, w_scopes or [], prio, mret]) if contract else None
                    conn.execute(
                        """
                        INSERT INTO tasks (
                            task_id, goal_id, goal_revision, revision, subject, description, kind,
                            status, depends_on_json, write_scopes_json, priority, retry_count, max_retries,
                            owner_attempt_id, last_error, created_at, updated_at,
                            scenario_ids_json, optional, item_key, item_digest
                        ) VALUES (?, ?, ?, 1, ?, ?, 'code', 'pending', '[]', ?, ?, 0, ?, NULL, NULL, ?, ?, ?, 0, ?, ?)
                        """,
                        (
                            tid, goal_id, new_rev, subj, desc,
                            json.dumps(w_scopes or [], ensure_ascii=True),
                            prio,
                            mret,
                            now, now,
                            json.dumps(scen_ids, ensure_ascii=True),
                            tkey,
                            item_digest,
                        ),
                    )
                    created_ids.append(tid)

                conn.execute(
                    "UPDATE tasks SET status = 'obsolete', revision = revision + 1, updated_at = ? WHERE goal_id = ? AND kind = 'final' AND status IN ('failed', 'pending')",
                    (now, goal_id),
                )
                # If source attempt belonged to a non-final failed task, retire it AND rewire any downstream deps to created_ids!
                if stask and stask["kind"] != "final":
                    old_tid = srow["task_id"]
                    ret_cur = conn.execute(
                        "UPDATE tasks SET status = 'obsolete', revision = revision + 1, updated_at = ? WHERE task_id = ? AND status = 'failed'",
                        (now, old_tid),
                    )
                    if ret_cur.rowcount == 1:
                        for drow in conn.execute(
                            "SELECT task_id, depends_on_json FROM tasks WHERE goal_id = ? AND status != 'obsolete'",
                            (goal_id,),
                        ).fetchall():
                            dlist = json.loads(drow["depends_on_json"] or "[]")
                            if old_tid in dlist:
                                new_deps = [d for d in dlist if d != old_tid]
                                for cid in created_ids:
                                    if cid not in new_deps and cid != drow["task_id"]:
                                        new_deps.append(cid)
                                conn.execute(
                                    "UPDATE tasks SET depends_on_json = ?, revision = revision + 1, updated_at = ? WHERE task_id = ?",
                                    (json.dumps(new_deps, ensure_ascii=True), now, drow["task_id"]),
                                )
                conn.execute(
                    """
                    UPDATE goals
                    SET phase = 'active', blocked_code = NULL, blocked_message = NULL,
                        no_progress_streak = 0, revision = ?, updated_at = ?
                    WHERE goal_id = ?
                    """,
                    (new_rev, now, goal_id),
                )
                self._append_event(
                    conn,
                    goal_id,
                    "remediation.added",
                    {
                        "source_attempt_id": source_attempt_id,
                        "findings_digest": findings_digest,
                        "remediation_index": remediation_idx,
                        "max_remediations": max_remediations,
                        "task_ids": created_ids,
                        "idempotency_key": idempotency_key,
                    },
                )
        if limit_exceeded:
            raise ConflictError(f"remediation_limit_reached:{max_remediations}")
        return {
            "ok": True,
            "idempotent_replay": False,
            "goal_id": goal_id,
            "revision": new_rev,
            "remediation_index": remediation_idx,
            "max_remediations": max_remediations,
            "task_ids": created_ids,
            "source_attempt_id": source_attempt_id,
            "findings_digest": findings_digest,
        }

    def add_task(
        self,
        goal_id: str,
        *,
        subject: str,
        description: str,
        kind: str = "code",
        depends_on: list[str] | None = None,
        write_scopes: list[str] | None = None,
        priority: int = 100,
        max_retries: int = 3,
        task_id: str | None = None,
        scenario_ids: list[str] | None = None,
        optional: bool = False,
        task_key: str | None = None,
        generator_profile: str | None = None,
        generator_profile_hash: str | None = None,
    ) -> dict[str, Any]:
        tid = task_id or f"task-{uuid.uuid4().hex[:8]}"
        now = _utc_now()
        with self._tx() as conn:
            grow = conn.execute(
                "SELECT * FROM goals WHERE goal_id = ?", (goal_id,)
            ).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            if generator_profile and (grow["execution_runtime"] or "local") != "orca":
                raise ValueError("per-task generator_profile is supported only on execution_runtime='orca' goals")
            item_digest = None
            if kind == "final":
                raise ValueError("final acceptance is scheduled by Kapi")
            if grow["contract_json"]:
                contract = json.loads(grow["contract_json"])
                if not task_key:
                    raise ValueError("bound tasks require --task-key")
                write_scopes = policy.validate_task(contract, kind, scenario_ids or [], write_scopes)
                digest_parts = [subject,description,kind,depends_on or [],scenario_ids or [],
                                optional,write_scopes,priority,max_retries]
                if generator_profile:
                    digest_parts.extend([generator_profile, generator_profile_hash or ""])
                item_digest = policy.digest(digest_parts)
                prev = conn.execute("SELECT * FROM tasks WHERE goal_id=? AND item_key=?", (goal_id,task_key)).fetchone()
                if prev:
                    if prev["item_digest"] != item_digest:
                        raise ConflictError("task key reused for different content")
                    return self._row_to_task(prev)
                if grow["start_key"]:
                    raise ConflictError("initial plan already sealed")
                conn.execute("UPDATE goals SET revision=revision+1 WHERE goal_id=?", (goal_id,))
            elif task_key or optional or scenario_ids:
                raise ValueError("task bindings require a change")
            if grow["phase"] in ("verified","aborted"):
                raise ConflictError("goal already closed")
            goal_rev = int(grow["revision"]) + int(bool(grow["contract_json"]))
            deps = list(depends_on or [])
            for dep in deps:
                if dep == tid:
                    raise ValueError(f"task {tid} cannot depend on itself")
                drow = conn.execute(
                    "SELECT task_id, status FROM tasks WHERE task_id = ? AND goal_id = ?", (dep, goal_id)
                ).fetchone()
                if drow is None:
                    raise NotFoundError(f"dependency task not found: {dep}")
                if drow["status"] == "obsolete":
                    raise ValueError(f"cannot depend on obsolete task: {dep}")
            if isinstance(priority, bool):
                raise ValueError("invalid task priority")
            try:
                prio_i64 = int(priority)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("invalid task priority") from exc
            if prio_i64 < -(1 << 63) or prio_i64 > (1 << 63) - 1:
                raise ValueError("invalid task priority")
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, goal_id, goal_revision, revision, subject, description,
                    kind, status, depends_on_json, write_scopes_json, priority,
                    retry_count, max_retries, created_at, updated_at
                ) VALUES (?, ?, ?, 1, ?, ?, ?, 'pending', ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    tid,
                    goal_id,
                    goal_rev,
                    subject,
                    description,
                    kind,
                    json.dumps(deps, ensure_ascii=False),
                    json.dumps(write_scopes or [], ensure_ascii=False),
                    int(priority),
                    int(max_retries),
                    now,
                    now,
                ),
            )
            conn.execute(
                "UPDATE tasks SET scenario_ids_json=?,optional=?,item_key=?,item_digest=?,generator_profile=?,generator_profile_hash=? WHERE task_id=?",
                (json.dumps(scenario_ids or []), int(optional), task_key, item_digest, generator_profile, generator_profile_hash, tid),
            )
            self._append_event(
                conn,
                goal_id,
                "task.added",
                {"task_id": tid, "subject": subject, "depends_on": deps, "kind": kind},
            )
        return self.get_task(tid)

    def _row_to_task(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["scenario_ids"] = json.loads(d.pop("scenario_ids_json", "[]") or "[]")
        d["depends_on"] = json.loads(d.pop("depends_on_json", "[]") or "[]")
        d["write_scopes"] = json.loads(d.pop("write_scopes_json", "[]") or "[]")
        return d

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self._ro() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {task_id}")
            return self._row_to_task(row)

    def list_tasks(self, goal_id: str) -> list[dict[str, Any]]:
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE goal_id = ? ORDER BY priority ASC, created_at ASC",
                (goal_id,),
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def list_ready_tasks(self, goal_id: str) -> list[dict[str, Any]]:
        """Return pending tasks whose dependencies are all ``verified`` and not locally task-blocked."""
        tasks = self.list_tasks(goal_id)
        locally_blocked: set[str] = set()
        for apr in self.list_approvals(goal_id, status="pending"):
            det = apr.get("details") or {}
            if isinstance(det, dict) and det.get("scope") == "task" and det.get("task_id"):
                locally_blocked.add(str(det["task_id"]))
        status_by_id = {t["task_id"]: t["status"] for t in tasks}
        ready: list[dict[str, Any]] = []
        for t in tasks:
            if t["status"] != "pending":
                continue
            if t["task_id"] in locally_blocked:
                continue
            if all(status_by_id.get(dep) == "verified" for dep in t["depends_on"]):
                ready.append(t)
        return sorted(ready, key=lambda task: (task["kind"] != "final", task["optional"]))

    def block_task_locally(
        self,
        goal_id: str,
        task_id: str,
        *,
        kind: str = "task_decision",
        title: str = "",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Block ONLY one task (and its DAG dependents) via a task-scoped pending approval.

        Unlike goal-level ``needs_human``, the Goal stays ``active`` so independent
        sibling tasks keep running and concurrency slots are released immediately.
        """
        now = _utc_now()
        with self._tx() as conn:
            grow = conn.execute("SELECT goal_id FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            trow = conn.execute(
                "SELECT task_id, subject, status FROM tasks WHERE task_id = ? AND goal_id = ?",
                (task_id, goal_id),
            ).fetchone()
            if trow is None:
                raise NotFoundError(f"task not found: {task_id}")
            if trow["status"] == "verified":
                raise ConflictError("cannot locally block an already verified task")
            aid = f"apr-{uuid.uuid4().hex[:8]}"
            det = {**(details or {}), "scope": "task", "task_id": task_id}
            apr_title = title.strip() or f"Task {task_id} ({trow['subject']}) requires input"
            conn.execute(
                """INSERT INTO human_approvals
                   (approval_id, goal_id, kind, title, details_json, status, created_at)
                   VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
                (aid, goal_id, kind, apr_title, json.dumps(det, ensure_ascii=True, sort_keys=True), now),
            )
            self._append_event(
                conn,
                goal_id,
                "task.locally_blocked",
                {"task_id": task_id, "approval_id": aid, "kind": kind, "title": apr_title},
            )
            return {"ok": True, "approval_id": aid, "goal_id": goal_id, "task_id": task_id, "scope": "task"}

    def requeue_task(
        self,
        goal_id: str,
        task_id: str,
        *,
        expected_revision: int,
        reason: str = "requeued",
        host: str = "hub",
    ) -> dict[str, Any]:
        """CAS-protected re-queue of a failed or locally-blocked task (never touches verified/final tasks)."""
        now = _utc_now()
        with self._tx() as conn:
            grow = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            if grow["phase"] in ("verified", "aborted"):
                raise ConflictError(f"cannot requeue task on terminal goal (phase={grow['phase']!r})")
            if int(grow["revision"]) != int(expected_revision):
                raise ConflictError("stale goal revision")
            trow = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ? AND goal_id = ?",
                (task_id, goal_id),
            ).fetchone()
            if trow is None:
                raise NotFoundError(f"task not found: {task_id}")
            if trow["kind"] == "final" or trow["status"] not in ("pending", "failed"):
                raise ConflictError(f"cannot requeue task in status {trow['status']!r} / kind {trow['kind']!r}")
            if trow["owner_attempt_id"]:
                raise ConflictError(f"cannot requeue task owned by live attempt {trow['owner_attempt_id']}")
            # Guard goals.revision bump against ANY in-flight attempt in this goal (matching amend_task)
            inflight_any = conn.execute(
                "SELECT task_id, attempt_id, status FROM attempts WHERE goal_id = ? "
                "AND status IN ('reserved', 'running', 'committed', 'verifying') LIMIT 1",
                (goal_id,),
            ).fetchone()
            if inflight_any is not None:
                raise ConflictError(
                    f"cannot requeue task while goal has active attempt {inflight_any['attempt_id']} "
                    f"on {inflight_any['task_id']} ({inflight_any['status']})"
                )
            # Resolve only non-safety task-scoped pending approvals for this task
            _SAFETY_APPROVAL_KINDS = ("fenced_unknown", "external_result", "blocked_escalation")
            rows = conn.execute(
                "SELECT approval_id, kind, details_json FROM human_approvals WHERE goal_id = ? AND status = 'pending'",
                (goal_id,),
            ).fetchall()
            resolved_aprs: list[str] = []
            for r in rows:
                try:
                    det = json.loads(r["details_json"] or "{}")
                except Exception:
                    det = {}
                if isinstance(det, dict) and det.get("scope") == "task" and det.get("task_id") == task_id:
                    if r["kind"] in _SAFETY_APPROVAL_KINDS:
                        raise ConflictError(
                            f"cannot auto-approve safety gate {r['approval_id']} ({r['kind']}) via requeue"
                        )
                    conn.execute(
                        "UPDATE human_approvals SET status = 'approved', decision_note = ?, decided_at = ? "
                        "WHERE approval_id = ?",
                        (f"requeued:{reason}", now, r["approval_id"]),
                    )
                    resolved_aprs.append(r["approval_id"])
            if trow["status"] == "pending" and not resolved_aprs:
                raise ConflictError("pending task has no local task-scoped block to requeue")
            conn.execute(
                "UPDATE tasks SET status = 'pending', retry_count = 0, owner_attempt_id = NULL, "
                "revision = revision + 1, updated_at = ? WHERE task_id = ? AND goal_id = ?",
                (now, task_id, goal_id),
            )
            new_rev = int(grow["revision"]) + 1
            conn.execute(
                "UPDATE goals SET revision = ?, updated_at = ? WHERE goal_id = ?",
                (new_rev, now, goal_id),
            )
            self._append_event(
                conn,
                goal_id,
                "task.requeued",
                {"task_id": task_id, "reason": reason, "host": host, "resolved_approvals": resolved_aprs},
            )
            return {
                "ok": True,
                "goal_id": goal_id,
                "task_id": task_id,
                "goal_revision": new_rev,
                "status": "pending",
                "resolved_approvals": resolved_aprs,
            }

    def has_blocking_approval(self, goal_id: str, *, task_id: str | None = None) -> bool:
        """Return True if a pending goal-wide approval or task-scoped approval for `task_id` blocks dispatch."""
        with self._ro() as conn:
            return self._pending_approval(conn, goal_id, task_id=task_id)

    def constraints_revision(self, goal_id: str) -> int:
        from . import constraints as _constraints

        with self._ro() as conn:
            return _constraints.constraints_revision(conn, goal_id)

    def add_constraint(
        self,
        goal_id: str,
        *,
        body: str,
        invalidation_condition: str = "",
        supersedes_id: str = "",
        expected_revision: int | None = None,
        expected_constraints_revision: int | None = None,
    ) -> dict[str, Any]:
        from . import constraints as _constraints
        from .registry import scan_secrets

        if not isinstance(body, str) or not body.strip():
            raise ValueError("constraint body must be a non-empty string")
        if scan_secrets(body) or scan_secrets(invalidation_condition or ""):
            raise ValueError("constraint_contains_secrets")

        with self._tx() as conn:
            grow = conn.execute("SELECT phase, revision FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            if grow["phase"] in ("verified", "aborted"):
                raise ConflictError(f"cannot add constraint to terminal goal (phase={grow['phase']!r})")
            if expected_revision is not None and int(grow["revision"]) != int(expected_revision):
                raise ConflictError("stale goal revision")
            cur_crev = _constraints.constraints_revision(conn, goal_id)
            if expected_constraints_revision is not None and cur_crev != int(expected_constraints_revision):
                raise ConflictError("stale constraints revision")
            rec = _constraints.add_constraint(
                conn,
                goal_id=goal_id,
                body=body,
                invalidation_condition=invalidation_condition,
                supersedes_id=supersedes_id,
            )
            rec["goal_revision"] = int(grow["revision"])
            rec["constraints_revision"] = _constraints.constraints_revision(conn, goal_id)
            self._append_event(conn, goal_id, "goal.constraint_added", {"constraint_id": rec["constraint_id"]})
            return rec

    def close_constraint(
        self,
        goal_id: str,
        constraint_id: str,
        *,
        reason: str = "resolved",
        expected_revision: int | None = None,
        expected_constraints_revision: int | None = None,
    ) -> dict[str, Any]:
        from . import constraints as _constraints

        with self._tx() as conn:
            grow = conn.execute("SELECT phase, revision FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            if grow["phase"] in ("verified", "aborted"):
                raise ConflictError(f"cannot close constraint on terminal goal (phase={grow['phase']!r})")
            if expected_revision is not None and int(grow["revision"]) != int(expected_revision):
                raise ConflictError("stale goal revision")
            cur_crev = _constraints.constraints_revision(conn, goal_id)
            if expected_constraints_revision is not None and cur_crev != int(expected_constraints_revision):
                raise ConflictError("stale constraints revision")
            rec = _constraints.close_constraint(conn, goal_id=goal_id, constraint_id=constraint_id, reason=reason)
            rec["goal_revision"] = int(grow["revision"])
            rec["constraints_revision"] = _constraints.constraints_revision(conn, goal_id)
            self._append_event(
                conn, goal_id, "goal.constraint_closed", {"constraint_id": constraint_id, "reason": reason}
            )
            return rec

    def list_constraints(self, goal_id: str, *, active_only: bool = False) -> list[dict[str, Any]]:
        """Read-only constraint listing (never acquires write lock or runs DDL)."""
        from . import constraints as _constraints

        with self._ro() as conn:
            return _constraints.list_constraints(conn, goal_id, active_only=active_only)

    def is_final_pending(self, goal_id: str) -> bool:
        """Read-only check matching `policy.schedule_final` eligibility (excludes obsolete/optional)."""
        with self._ro() as conn:
            g = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if g is None or g["phase"] != "active" or g["wait_kind"] or not g["contract_json"] or not g["start_key"]:
                return False
            if self._pending_approval(conn, goal_id):
                return False
            if conn.execute(
                "SELECT 1 FROM attempts WHERE goal_id = ? AND status IN ('reserved','running','committed','verifying')",
                (goal_id,),
            ).fetchone():
                return False
            return bool(policy.final_pending(conn, goal_id))

    def add_advisory(
        self,
        goal_id: str,
        *,
        severity: str,
        message: str,
        evidence_ref: str = "",
        source: str = "advisor",
        max_open: int | None = None,
    ) -> dict[str, Any]:
        """Record a non-blocking Layer-5 observation (never alters contracts, tasks, or approvals)."""
        from . import constraints as _constraints

        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM goals WHERE goal_id = ?", (goal_id,)).fetchone() is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            rec = _constraints.add_advisory(
                conn,
                goal_id=goal_id,
                severity=severity,
                message=message,
                evidence_ref=evidence_ref,
                source=source,
                max_open=max_open,
            )
            self._append_event(
                conn,
                goal_id,
                "goal.advisory_added",
                {"advisory_id": rec["advisory_id"], "severity": rec["severity"], "source": rec["source"]},
            )
            return rec

    def list_advisories(self, goal_id: str, *, open_only: bool = False) -> list[dict[str, Any]]:
        """Read-only advisory listing (never acquires write lock or runs DDL)."""
        from . import constraints as _constraints

        with self._ro() as conn:
            return _constraints.list_advisories(conn, goal_id, open_only=open_only)

    def ack_advisory(
        self,
        goal_id: str,
        advisory_id: str,
        *,
        disposition: str = "acknowledged",
        note: str = "",
    ) -> dict[str, Any]:
        from . import constraints as _constraints

        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM goals WHERE goal_id = ?", (goal_id,)).fetchone() is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            rec = _constraints.ack_advisory(
                conn, goal_id=goal_id, advisory_id=advisory_id, disposition=disposition, note=note
            )
            self._append_event(
                conn,
                goal_id,
                "goal.advisory_acked",
                {"advisory_id": advisory_id, "disposition": rec["disposition"]},
            )
            return rec

    def park_goal_quota_wait(
        self,
        goal_id: str,
        *,
        attempt_id: str,
        reason: str,
        actual_usd: float | None,
        usage_source: str | None,
        reset_at: float,
        provider: str,
        wait_kind: str = "quota",
    ) -> dict[str, Any]:
        """Atomically settle attempt (consume_retry=False) and park goal until quota resetAt in ONE transaction."""
        att_res = self.fail_attempt(
            attempt_id=attempt_id,
            reason=f"quota_wait:{reason}",
            actual_usd=actual_usd,
            budget_violation=False,
            usage_source=usage_source,
            consume_retry=False,
            quota_park={
                "wait_kind": wait_kind,
                "reset_at": float(reset_at),
                "provider": provider,
                "reason": reason,
            },
        )
        return {
            "ok": True,
            "goal_id": goal_id,
            "attempt_id": attempt_id,
            "wait_kind": wait_kind,
            "wake_at": float(reset_at),
            "attempt": att_res,
        }

    def clear_due_quota_wait(self, goal_id: str) -> bool:
        """Clear a quota wait whose wake_at has arrived so the goal resumes automatically."""
        now = _utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE goals SET wait_kind = NULL, wake_at = NULL, blocked_code = NULL, "
                "blocked_message = NULL, updated_at = ? "
                "WHERE goal_id = ? AND wait_kind = 'quota' AND (wake_at IS NULL OR wake_at <= ?)",
                (now, goal_id, now),
            )
            if cur.rowcount > 0:
                self._append_event(conn, goal_id, "goal.quota_resumed", {"resumed_at": now})
                return True
            return False

    # ------------------------------------------------------------------
    # Budget Ledger (Reserve-Before-Dispatch -> Settle-Actual)
    # ------------------------------------------------------------------

    def _budget_snapshot_in_conn(
        self, conn: sqlite3.Connection, goal_id: str, utc_day: str | None = None
    ) -> BudgetSnapshot:
        day = utc_day or _utc_day()
        ids = self._series_ids_in_conn(conn, goal_id)
        grow = conn.execute(
            "SELECT total_budget_usd, daily_budget_usd FROM goals WHERE goal_id = ?", (ids[-1],)
        ).fetchone()
        # Never carry a rounded balance into the successor. Count the actual
        # entries, including late charges against any earlier version.
        sums = conn.execute(
            """SELECT
               TOTAL(amount_usd) FILTER (WHERE entry_type IN ('settle','adjust')),
               TOTAL(amount_usd) FILTER (WHERE entry_type IN ('reserve','release')),
               TOTAL(amount_usd) FILTER (WHERE utc_day=? AND entry_type IN ('settle','adjust')),
               TOTAL(amount_usd) FILTER (WHERE utc_day=? AND entry_type IN ('reserve','release'))
               FROM budget_ledger WHERE goal_id IN (SELECT value FROM json_each(?))""",
            (day, day, json.dumps(ids)),
        ).fetchone()
        return BudgetSnapshot(
            total_budget_usd=float(grow["total_budget_usd"]),
            daily_budget_usd=float(grow["daily_budget_usd"]),
            total_committed_usd=sums[0],
            total_reserved_usd=max(0.0, sums[1]),
            today_committed_usd=sums[2],
            today_reserved_usd=max(0.0, sums[3]),
            utc_day=day,
        )

    def get_budget_snapshot(self, goal_id: str, utc_day: str | None = None) -> BudgetSnapshot:
        with self._ro() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            return self._budget_snapshot_in_conn(conn, goal_id, utc_day=utc_day)

    def list_ledger(self, goal_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM budget_ledger WHERE goal_id = ? ORDER BY created_at DESC LIMIT ?",
                (goal_id, int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Leased Attempts (Write-Ahead Dispatch + Atomic Settlement)
    # ------------------------------------------------------------------

    def reserve_attempt(
        self,
        *,
        goal_id: str,
        task_id: str,
        provider: str,
        model: str,
        estimated_max_usd: float,
        lease_ttl_sec: float = 1800.0,
        initial_lease_sec: float | None = None,
        idempotency_key: str | None = None,
        worktree_path: str | None = None,
        attempt_branch: str | None = None,
        base_commit: str | None = None,
        generator_vendor: str = "",
        expected_revision: int | None = None,
        expected_profile_hash: str | None = None,
    ) -> dict[str, Any]:
        """Atomically verify goal/task state, reserve budget upper bound, and issue attempt lease."""
        if not math.isfinite(estimated_max_usd) or estimated_max_usd < 0:
            raise ValueError("estimated_max_usd must be finite and >= 0")
        initial_lease = lease_ttl_sec if initial_lease_sec is None else initial_lease_sec
        if not (math.isfinite(lease_ttl_sec) and 0 < initial_lease <= lease_ttl_sec):
            raise ValueError("expected 0 < initial lease <= finite dispatch deadline")
        aid = f"att-{uuid.uuid4().hex[:10]}"
        lease_token = f"lease-{uuid.uuid4().hex[:12]}"
        idem = idempotency_key or f"{goal_id}:{task_id}:{aid}"

        with self._tx() as conn:
            now = _utc_now()
            day = _utc_day(now)
            grow = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            if grow["phase"] != "active":
                raise ConflictError(f"goal {goal_id} is not active (phase={grow['phase']})")
            if expected_revision is not None and int(grow["revision"]) != expected_revision:
                raise ConflictError("dispatch superseded by goal update")
            trow = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ? AND goal_id = ?", (task_id, goal_id)
            ).fetchone()
            if trow is None:
                raise NotFoundError(f"task not found: {task_id}")
            task_gen = trow["generator_profile"] if "generator_profile" in trow.keys() else None
            task_gen_hash = trow["generator_profile_hash"] if "generator_profile_hash" in trow.keys() else None
            if expected_profile_hash is not None:
                if task_gen:
                    if provider != task_gen or (task_gen_hash and task_gen_hash != expected_profile_hash):
                        raise ConflictError("task worker configuration changed before reservation")
                elif grow["profile_hash"] and (
                    grow["profile_hash"] != expected_profile_hash or grow["generator_profile"] != provider
                ):
                    raise ConflictError("worker configuration changed before reservation")
            if grow["contract_json"]:
                if grow["wait_kind"]:
                    raise ConflictError("pending approval or wait")
                pending_aprs = conn.execute(
                    "SELECT details_json FROM human_approvals WHERE goal_id=? AND status='pending'",
                    (goal_id,),
                ).fetchall()
                for apr_row in pending_aprs:
                    try:
                        det = json.loads(apr_row["details_json"] or "{}")
                    except Exception:
                        det = {}
                    # Task-scoped pending approvals block ONLY that task; goal-wide approvals block all tasks.
                    if isinstance(det, dict) and det.get("scope") == "task" and det.get("task_id"):
                        if str(det["task_id"]) == str(task_id):
                            raise ConflictError("pending approval or wait")
                    else:
                        raise ConflictError("pending approval or wait")
            inflight_rows = conn.execute(
                """
                SELECT a.attempt_id, t.kind, t.write_scopes_json
                FROM attempts a
                JOIN tasks t ON a.task_id = t.task_id
                WHERE a.goal_id = ? AND a.status IN ('reserved', 'running', 'committed', 'verifying')
                """,
                (goal_id,),
            ).fetchall()
            inflight = len(inflight_rows)
            max_conc = max(1, int(grow["max_concurrency"] or 1)) if "max_concurrency" in grow.keys() else 1
            if grow["contract_json"] and not grow["start_key"]:
                raise ConflictError("bound goal not ready or already running")
            if grow["contract_json"] and inflight > 0 and max_conc <= 1:
                raise ConflictError("bound goal not ready or already running")
            final = conn.execute("SELECT 1 FROM tasks WHERE goal_id=? AND task_id=? AND kind='final'",
                                 (goal_id,task_id)).fetchone()
            if not final and int(grow["rounds_completed"]) + inflight >= int(grow["max_rounds"]):
                raise ConflictError(
                    f"goal {goal_id} reached max_rounds={grow['max_rounds']} (inflight={inflight})"
                )

            if trow["status"] != "pending":
                raise ConflictError(f"task {task_id} is not pending (status={trow['status']})")
            verify_current = bool(grow["contract_json"] and trow["kind"] in ("verify", "final"))
            if grow["contract_json"]:
                if verify_current != (provider == "oracle"):
                    raise ConflictError("attempt role does not match task kind")
                final_due = policy.final_pending(conn, goal_id)
                if final_due != (trow["kind"] == "final"):
                    raise ConflictError("full acceptance takes priority over optional work")
                if verify_current and (
                    estimated_max_usd != 0 or base_commit != policy.working_sha(conn,goal_id)
                    or (final and trow["description"] != base_commit)
                ):
                    raise ConflictError("current version required for read-only verification")
            deps = json.loads(trow["depends_on_json"])
            if deps:
                placeholders = ",".join("?" for _ in deps)
                dep_rows = conn.execute(
                    f"SELECT task_id, status FROM tasks WHERE goal_id = ? AND task_id IN ({placeholders})",
                    (goal_id, *deps),
                ).fetchall()
                dep_status = {r["task_id"]: r["status"] for r in dep_rows}
                if any(dep_status.get(d) != "verified" for d in deps):
                    raise ConflictError(f"task {task_id} has unverified dependencies")
            # Single-writer lock for code tasks by default; when max_concurrency > 1 allow concurrent
            # code attempts ONLY when write_scopes are non-empty and strictly pairwise disjoint.
            # On contract goals, verify/final tasks remain strictly exclusive with code attempts.
            if inflight > 0:
                if grow["contract_json"] and trow["kind"] in ("verify", "final"):
                    raise ConflictError("verification task cannot run concurrently with in-flight attempts")
                if trow["kind"] == "code":
                    if any(r["kind"] in ("verify", "final") for r in inflight_rows):
                        raise ConflictError("code task cannot run concurrently with verification attempt")
                    code_inflight = [r for r in inflight_rows if r["kind"] == "code"]
                    if code_inflight:
                        if max_conc <= 1 or len(code_inflight) >= max_conc:
                            raise ConflictError(
                                f"goal {goal_id} already has an in-flight code attempt (single-writer lock)"
                            )
                        from . import merge_queue_v3

                        new_scopes = json.loads(trow["write_scopes_json"] or "[]")
                        for existing in code_inflight:
                            ex_scopes = json.loads(existing["write_scopes_json"] or "[]")
                            if not merge_queue_v3.scopes_allow_concurrent(new_scopes, ex_scopes):
                                raise ConflictError(
                                    f"goal {goal_id} overlapping write_scopes block concurrent attempt"
                                )

            # Budget check BEFORE dispatch (hard stop prevents concurrency/restart/cross-midnight overspend).
            # Include ALL in-flight reservations in today's check because a reservation started
            # before UTC midnight may settle today.
            snap = self._budget_snapshot_in_conn(conn, goal_id, utc_day=day)
            if not verify_current:
                self._check_reservation(conn, grow, snap, estimated_max_usd, task_id=task_id)

            try:
                conn.execute(
                    """
                    INSERT INTO attempts (
                        attempt_id, goal_id, task_id, goal_revision, lease_token,
                        lease_expires_at, dispatch_deadline, idempotency_key, provider, model, generator_vendor,
                        worktree_path, attempt_branch, base_commit,
                        status, reserved_usd, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?)
                    """,
                    (
                        aid,
                        goal_id,
                        task_id,
                        int(grow["revision"]),
                        lease_token,
                        now + float(initial_lease),
                        now + float(lease_ttl_sec),
                        idem,
                        provider,
                        model,
                        str(generator_vendor or ""),
                        worktree_path,
                        attempt_branch,
                        base_commit,
                        float(estimated_max_usd),
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"duplicate idempotency_key: {idem}") from exc

            conn.execute(
                """
                UPDATE tasks
                SET status = 'in_progress', owner_attempt_id = ?, revision = revision + 1,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (aid, now, task_id),
            )
            if estimated_max_usd > 0:
                conn.execute(
                    """
                    INSERT INTO budget_ledger (
                        entry_id, goal_id, attempt_id, utc_day, entry_type,
                        amount_usd, provider, model, note, created_at
                    ) VALUES (?, ?, ?, ?, 'reserve', ?, ?, ?, 'pre-dispatch reservation', ?)
                    """,
                    (
                        f"led-{uuid.uuid4().hex[:10]}",
                        goal_id,
                        aid,
                        day,
                        float(estimated_max_usd),
                        provider,
                        model,
                        now,
                    ),
                )
            self._append_event(
                conn,
                goal_id,
                "attempt.reserved",
                {
                    "attempt_id": aid,
                    "task_id": task_id,
                    "provider": provider,
                    "model": model,
                    "reserved_usd": estimated_max_usd,
                },
            )
            if verify_current:
                # No outside work happens between accepting this assignment and
                # checking the existing SHA. Record both in one durable transaction.
                conn.execute("""UPDATE attempts SET status='committed',usage_source='oracle',candidate_commit=?,
                        actual_usd=0,artifact_hash=? WHERE attempt_id=?""",
                        (base_commit,hashlib.sha256(base_commit.encode()).hexdigest(),aid))
                self._append_event(conn,goal_id,"attempt.committed",{
                    "attempt_id":aid,"candidate_commit":base_commit,"actual_usd":0,
                })
        return self.get_attempt(aid)

    def _row_to_attempt(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        raw_or = d.pop("oracle_receipt_json", None)
        d["oracle_receipt"] = json.loads(raw_or) if raw_or else None
        raw_er = d.pop("evidence_review_json", None)
        d["evidence_review"] = json.loads(raw_er) if raw_er else None
        d["review_groups"] = json.loads(d.pop("review_groups_json", "{}") or "{}")
        return d

    def get_attempt(self, attempt_id: str) -> dict[str, Any]:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"attempt not found: {attempt_id}")
            return self._row_to_attempt(row)

    def list_attempts(self, goal_id: str) -> list[dict[str, Any]]:
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM attempts WHERE goal_id = ? ORDER BY created_at DESC", (goal_id,)
            ).fetchall()
            return [self._row_to_attempt(r) for r in rows]

    def list_task_attempts(self, task_id: str, limit: int = 5) -> list[dict[str, Any]]:
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM attempts WHERE task_id = ? ORDER BY created_at DESC LIMIT ?",
                (task_id, int(limit)),
            ).fetchall()
            return [self._row_to_attempt(r) for r in rows]

    def mark_attempt_running(self, attempt_id: str, lease_token: str) -> dict[str, Any]:
        with self._tx() as conn:
            now = _utc_now()
            arow = conn.execute(
                "SELECT goal_id, task_id, goal_revision FROM attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if arow is None:
                raise NotFoundError(f"attempt not found: {attempt_id}")
            grow = conn.execute(
                "SELECT * FROM goals WHERE goal_id = ?",
                (arow["goal_id"],),
            ).fetchone()
            if grow is None or grow["phase"] != "active" or int(grow["revision"]) != int(arow["goal_revision"]):
                raise ConflictError(
                    f"cannot mark running: goal {arow['goal_id']} is no longer active at revision {arow['goal_revision']}"
                )
            snap_run = self._budget_snapshot_in_conn(conn, arow["goal_id"], utc_day=_utc_day(now))
            self._check_reservation(conn, grow, snap_run, 0.0, dispatching=True, task_id=arow["task_id"])
            cur = conn.execute(
                """
                UPDATE attempts SET status = 'running', updated_at = ?
                WHERE attempt_id = ? AND lease_token = ? AND status = 'reserved'
                  AND lease_expires_at > ?
                """,
                (now, attempt_id, lease_token, now),
            )
            if cur.rowcount == 0:
                raise ConflictError(f"cannot mark running (expired/stale lease or status): {attempt_id}")
        return self.get_attempt(attempt_id)

    def record_attempt_usage(
        self,
        attempt_id: str,
        *,
        actual_usd: float | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_input_tokens: int = 0,
        usage_source: str | None = None,
    ) -> None:
        """Persist measured worker cost/tokens on a running attempt (e.g. before git_lookup_retry)."""
        now = _utc_now()
        has_valid_actual = (
            actual_usd is not None
            and not isinstance(actual_usd, bool)
            and isinstance(actual_usd, (int, float))
            and math.isfinite(float(actual_usd))
            and float(actual_usd) >= 0.0
        )
        stored_us = (
            "reserved"
            if (
                (not has_valid_actual)
                or _is_explicit_invalid_or_reserved_usage(usage_source, actual_usd=actual_usd)
            )
            else (usage_source.strip() if isinstance(usage_source, str) and usage_source.strip() else "reported")
        )
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE attempts
                SET actual_usd = COALESCE(?, actual_usd),
                    cached_input_tokens = ?, usage_source = ?,
                    input_tokens = CASE WHEN ? > 0 THEN ? ELSE input_tokens END,
                    output_tokens = CASE WHEN ? > 0 THEN ? ELSE output_tokens END,
                    updated_at = ?
                WHERE attempt_id = ? AND status = 'running'
                """,
                (
                    float(actual_usd) if has_valid_actual else None,
                    int(cached_input_tokens), stored_us,
                    int(input_tokens),
                    int(input_tokens),
                    int(output_tokens),
                    int(output_tokens),
                    now,
                    attempt_id,
                ),
            )

    def dispatch_owned(self, attempt_id: str, lease_token: str) -> bool:
        """Read-only cancellation check. A heartbeat cannot renew ownership."""
        with self._ro() as conn:
            row = conn.execute(
                """SELECT a.goal_id, a.task_id FROM attempts a JOIN goals g ON a.goal_id=g.goal_id
                   WHERE a.attempt_id=? AND a.lease_token=? AND a.status='running'
                     AND a.lease_expires_at>? AND g.phase='active' AND g.wait_id IS NULL
                     AND g.revision=a.goal_revision""",
                (attempt_id, lease_token, _utc_now()),
            ).fetchone()
            if row is None:
                return False
            return not self._pending_approval(conn, row["goal_id"], task_id=row["task_id"])

    def renew_lease(
        self, attempt_id: str, lease_token: str, extend_sec: float = 600.0,
        *, progress_digest: str,
    ) -> dict[str, Any]:
        """Renew only on changed worktree content, never past the original deadline."""
        if not re.fullmatch(r"[0-9a-f]{64}", progress_digest):
            raise ValueError("expected sha256 of observed progress")
        if not math.isfinite(extend_sec) or extend_sec <= 0:
            raise ValueError("invalid lease extension")
        with self._tx() as conn:
            now = _utc_now()
            existing = conn.execute(
                """
                SELECT a.goal_id, a.task_id, a.status, a.lease_expires_at, a.dispatch_deadline,
                       a.progress_digest, a.goal_revision, g.phase, g.revision, g.wait_id
                FROM attempts a
                JOIN goals g ON g.goal_id = a.goal_id
                WHERE a.attempt_id=? AND a.lease_token=?
                """,
                (attempt_id, lease_token),
            ).fetchone()
            if existing is None or self._pending_approval(conn, existing["goal_id"], task_id=existing["task_id"]):
                raise ConflictError(f"lease_stale_or_revoked: {attempt_id}")
            if (
                existing["status"] != "running"
                or existing["phase"] != "active"
                or existing["wait_id"] is not None
                or int(existing["revision"]) != int(existing["goal_revision"])
            ):
                raise ConflictError(f"lease_stale_or_revoked: {attempt_id}")
            if float(existing["lease_expires_at"]) <= now:
                raise ConflictError(f"lease_expired: {attempt_id}")
            if existing["progress_digest"] == progress_digest:
                raise ConflictError(f"lease_unchanged_progress: {attempt_id}")
            if float(existing["lease_expires_at"]) >= min(now + extend_sec, float(existing["dispatch_deadline"])):
                raise ConflictError(f"lease_deadline_reached: {attempt_id}")
            cur = conn.execute(
                """
                UPDATE attempts
                SET lease_expires_at=MIN(?, dispatch_deadline), progress_digest=?, updated_at=?
                WHERE attempt_id=? AND lease_token=? AND status='running'
                  AND lease_expires_at>? AND lease_expires_at<MIN(?, dispatch_deadline)
                  AND progress_digest IS NOT ?
                  AND EXISTS (SELECT 1 FROM goals WHERE goal_id=attempts.goal_id
                     AND revision=attempts.goal_revision AND phase='active' AND wait_id IS NULL)
                """,
                (now + extend_sec, progress_digest, now, attempt_id, lease_token,
                 now, now + extend_sec, progress_digest),
            )
            if cur.rowcount == 0:
                raise ConflictError(f"lease_stale_or_revoked: {attempt_id}")
            row = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            self._append_event(conn, row["goal_id"], "attempt.renewed", {
                "attempt_id": attempt_id, "expires": row["lease_expires_at"], "digest": progress_digest,
            })
            return self._row_to_attempt(row)

    def reclaim_host_native_lease(
        self,
        attempt_id: str,
        lease_token: str,
        *,
        extend_sec: float = 1800.0,
        require_expired: bool = True,
        max_lifetime_sec: float = 7200.0,
    ) -> dict[str, Any]:
        """Losslessly reclaim an expired local host_native checkout lease when revision & ownership still match.

        Strictly restricted to `external_kind = 'host_native'` (no opaque external CLI subprocess).
        Fenced by:
        - matching `lease_token`, `goal.phase = 'active'`, `goal.revision = a.goal_revision`,
          `wait_id IS NULL`, zero pending approvals, and active task ownership;
        - `require_expired=True` (default): refuses to bypass progress-based renewal while unexpired;
        - bounded cumulative lifetime (`created_at + max_lifetime_sec`, default 7200s);
        - continuous ownership history (no intervening attempt created on the same task).
        """
        if not math.isfinite(extend_sec) or extend_sec <= 0 or extend_sec > 86400.0:
            raise ValueError("invalid lease extension (must be in (0, 86400])")
        if not math.isfinite(max_lifetime_sec) or max_lifetime_sec <= 0:
            raise ValueError("invalid max_lifetime_sec")
        with self._tx() as conn:
            now = _utc_now()
            existing = conn.execute(
                """
                SELECT rowid, goal_id, task_id, created_at, lease_expires_at, external_kind, status
                FROM attempts
                WHERE attempt_id=? AND lease_token=?
                """,
                (attempt_id, lease_token),
            ).fetchone()
            if existing is None or self._pending_approval(conn, existing["goal_id"], task_id=existing["task_id"]):
                raise ConflictError(f"host_native lease cannot be reclaimed for {attempt_id}")
            if existing["external_kind"] != "host_native" or existing["status"] != "running":
                raise ConflictError(f"host_native lease cannot be reclaimed for {attempt_id}")
            if require_expired and float(existing["lease_expires_at"]) > now:
                raise ConflictError(f"host_native_lease_not_expired: {attempt_id}")
            created_at = float(existing["created_at"])
            max_horizon = created_at + float(max_lifetime_sec)
            if now >= max_horizon:
                raise ConflictError(f"host_native_lifetime_cap_reached: {attempt_id}")
            intervening = conn.execute(
                """
                SELECT 1 FROM attempts
                WHERE goal_id = ? AND task_id = ? AND rowid > ?
                LIMIT 1
                """,
                (existing["goal_id"], existing["task_id"], int(existing["rowid"])),
            ).fetchone()
            if intervening is not None:
                raise ConflictError(f"host_native_intervening_attempt: {attempt_id}")
            new_exp = min(max_horizon, now + float(extend_sec))
            new_dl = min(max_horizon, now + max(float(extend_sec) * 2.0, float(extend_sec) + 600.0))
            cur = conn.execute(
                """
                UPDATE attempts
                SET lease_expires_at = MAX(lease_expires_at, ?),
                    dispatch_deadline = MAX(dispatch_deadline, ?),
                    updated_at = ?
                WHERE attempt_id = ? AND lease_token = ?
                  AND external_kind = 'host_native'
                  AND status = 'running'
                  AND (? = 0 OR lease_expires_at <= ?)
                  AND EXISTS (
                      SELECT 1 FROM goals
                      WHERE goal_id = attempts.goal_id
                        AND revision = attempts.goal_revision
                        AND phase = 'active'
                        AND wait_id IS NULL
                  )
                  AND EXISTS (
                      SELECT 1 FROM tasks
                      WHERE task_id = attempts.task_id
                        AND status = 'in_progress'
                        AND owner_attempt_id = attempts.attempt_id
                  )
                """,
                (new_exp, new_dl, now, attempt_id, lease_token, 1 if require_expired else 0, now),
            )
            if cur.rowcount == 0:
                raise ConflictError(f"host_native lease cannot be reclaimed for {attempt_id}")
            row = conn.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            self._append_event(
                conn,
                row["goal_id"],
                "attempt.reclaimed",
                {
                    "attempt_id": attempt_id,
                    "expires": row["lease_expires_at"],
                    "dispatch_deadline": row["dispatch_deadline"],
                    "max_horizon": max_horizon,
                },
            )
            return self._row_to_attempt(row)

    def record_event(self, goal_id: str, kind: str, payload: dict[str, Any]) -> None:
        """Append a structured observability/provenance event to an existing goal."""
        with self._tx() as conn:
            self._append_event(conn, goal_id, kind, payload)

    def get_progressive_checkpoint_state(
        self,
        goal_id: str,
        *,
        contract_base_sha: str,
        contract_digest: str = "",
    ) -> tuple[str, int]:
        """Unbounded chronological query for progressive checkpoint approvals (never truncated by limit)."""
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM events
                WHERE goal_id = ? AND kind = 'review.checkpoint_completed'
                ORDER BY seq ASC
                """,
                (goal_id,),
            ).fetchall()
        count = 0
        last_sha = contract_base_sha
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            if contract_digest and payload.get("contract_digest") and payload.get("contract_digest") != contract_digest:
                continue
            if payload.get("verdict") == "approve":
                count += 1
                cand = str(payload.get("candidate_sha") or "").strip()
                if cand:
                    last_sha = cand
        return last_sha, count

    def has_inflight_attempts(self, goal_id: str) -> bool:
        with self._ro() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM attempts
                WHERE goal_id = ? AND status IN ('reserved', 'running', 'committed', 'verifying')
                """,
                (goal_id,),
            ).fetchone()
            return bool(row and int(row["cnt"]) > 0)

    def _release_reservation_in_conn(
        self, conn: sqlite3.Connection, row: sqlite3.Row, note: str
    ) -> None:
        reserved = float(row["reserved_usd"] or 0.0)
        if reserved <= 0:
            return
        # Check whether reservation was already released (idempotent)
        existing = conn.execute(
            "SELECT 1 FROM budget_ledger WHERE attempt_id = ? AND entry_type = 'release' LIMIT 1",
            (row["attempt_id"],),
        ).fetchone()
        if existing is not None:
            return
        # Release on the same UTC day the reservation was booked
        res_row = conn.execute(
            "SELECT utc_day FROM budget_ledger WHERE attempt_id = ? AND entry_type = 'reserve' LIMIT 1",
            (row["attempt_id"],),
        ).fetchone()
        day = res_row["utc_day"] if res_row else _utc_day()
        conn.execute(
            """
            INSERT INTO budget_ledger (
                entry_id, goal_id, attempt_id, utc_day, entry_type,
                amount_usd, provider, model, note, created_at
            ) VALUES (?, ?, ?, ?, 'release', ?, ?, ?, ?, ?)
            """,
            (
                f"led-{uuid.uuid4().hex[:10]}",
                row["goal_id"],
                row["attempt_id"],
                day,
                -reserved,
                row["provider"],
                row["model"],
                note,
                _utc_now(),
            ),
        )

    def record_attempt_committed(
        self,
        *,
        attempt_id: str,
        lease_token: str,
        candidate_commit: str,
        artifact_hash: str,
        actual_usd: float,
        input_tokens: int = 0,
        output_tokens: int = 0,
        allow_expired_recovery: bool = False,
        usage_source: str | None = None,
    ) -> dict[str, Any]:
        """Record candidate commit and settle actual cost (releasing pre-dispatch reservation)."""
        if (
            isinstance(actual_usd, bool)
            or not isinstance(actual_usd, (int, float))
            or not math.isfinite(float(actual_usd))
            or float(actual_usd) < 0
        ):
            raise ValueError("actual_usd must be finite and >= 0")
        with self._tx() as conn:
            now = _utc_now()
            day = _utc_day(now)
            row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"attempt not found: {attempt_id}")
            if row["lease_token"] != lease_token:
                raise ConflictError(f"stale lease_token for {attempt_id}")
            if not allow_expired_recovery and float(row["lease_expires_at"]) <= now:
                raise ConflictError(f"lease expired for {attempt_id}")
            if row["status"] not in ("reserved", "running"):
                raise ConflictError(f"attempt {attempt_id} cannot commit from status={row['status']}")

            from . import external_backend as _ext_backend

            if _ext_backend.is_external_kind(row["external_kind"]) and (
                not conn.execute(
                    "SELECT 1 FROM goals WHERE goal_id=? AND phase='active' AND revision=? AND wait_kind IS NULL",
                    (row["goal_id"], row["goal_revision"]),
                ).fetchone()
                or self._pending_approval(conn, row["goal_id"], task_id=row["task_id"])
            ):
                raise ConflictError(f"external dispatch revoked for {attempt_id}")
            if allow_expired_recovery:
                if row["actual_usd"] is not None:
                    actual_usd = float(row["actual_usd"])
                if int(row["input_tokens"] or 0) > 0:
                    input_tokens = int(row["input_tokens"])
                if int(row["output_tokens"] or 0) > 0:
                    output_tokens = int(row["output_tokens"])
            row_us_incomplete = _is_explicit_invalid_or_reserved_usage(
                row["usage_source"],
                actual_usd=0.0 if row["actual_usd"] is None else row["actual_usd"],
            ) or (
                row["actual_usd"] is not None
                and (not isinstance(row["usage_source"], str) or row["usage_source"].strip().lower() in ("", "reserved"))
            )
            caller_us_incomplete = _is_explicit_invalid_or_reserved_usage(
                usage_source, actual_usd=actual_usd
            )
            caller_clean_us = usage_source.strip() if isinstance(usage_source, str) else ""
            raw_row_us = "" if row_us_incomplete else str(row["usage_source"] or "").strip()
            is_host_native = row["external_kind"] == "host_native"
            host_reported = is_host_native and caller_clean_us == "host_reported"
            host_tokens_only = is_host_native and caller_clean_us == "host_tokens_only"
            if host_reported:
                usage = "host_reported"
            elif host_tokens_only:
                usage = "host_tokens_only"
            elif is_host_native and (caller_us_incomplete or not caller_clean_us):
                usage = "host_unreported"
            elif (
                caller_us_incomplete
                or (row_us_incomplete and not caller_clean_us)
                or (bool(row["external_kind"]) and not host_reported)
                or (allow_expired_recovery and (row["actual_usd"] is None or row_us_incomplete))
            ):
                usage = "reserved"
            else:
                usage = caller_clean_us or raw_row_us or "reported"
            self._release_reservation_in_conn(conn, row, "settled on commit")
            if actual_usd > 0:
                ledger_note = (
                    "host_unreported conservative reserve"
                    if usage == "host_unreported"
                    else ("reserved amount (cost unknown)" if usage == "reserved" else f"actual attempt cost:{usage}")
                )
                conn.execute(
                    """
                    INSERT INTO budget_ledger (
                        entry_id, goal_id, attempt_id, utc_day, entry_type,
                        amount_usd, provider, model, note, created_at
                    ) VALUES (?, ?, ?, ?, 'settle', ?, ?, ?, ?, ?)
                    """,
                    (
                        f"led-{uuid.uuid4().hex[:10]}",
                        row["goal_id"],
                        attempt_id,
                        day,
                        float(actual_usd),
                        row["provider"],
                        row["model"],
                        ledger_note,
                        now,
                    ),
                )
            persisted_in = None if usage == "host_unreported" else int(input_tokens)
            persisted_out = None if usage == "host_unreported" else int(output_tokens)
            conn.execute(
                """
                UPDATE attempts
                SET status = 'committed', usage_source = ?, candidate_commit = ?, artifact_hash = ?,
                    actual_usd = ?, input_tokens = ?, output_tokens = ?, updated_at = ?
                WHERE attempt_id = ?
                """,
                (
                    usage,
                    candidate_commit,
                    artifact_hash,
                    float(actual_usd),
                    persisted_in,
                    persisted_out,
                    now,
                    attempt_id,
                ),
            )
            self._append_event(
                conn,
                row["goal_id"],
                "attempt.committed",
                {
                    "attempt_id": attempt_id,
                    "candidate_commit": candidate_commit,
                    "actual_usd": actual_usd,
                },
            )
        return self.get_attempt(attempt_id)

    def claim_attempt_for_verification(
        self, attempt_id: str, verify_lease_sec: float = 600.0
    ) -> str | None:
        """Atomically claim a ``committed`` attempt for Oracle verification.

        Rotates ``lease_token`` to a fresh verification ownership token and returns it
        (or ``None`` if another worker already claimed it).
        """
        now = _utc_now()
        vtoken = f"vlease-{uuid.uuid4().hex[:12]}"
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE attempts
                SET status = 'verifying', lease_token = ?, lease_expires_at = ?, updated_at = ?
                WHERE attempt_id = ? AND status = 'committed'
                """,
                (vtoken, now + float(verify_lease_sec), now, attempt_id),
            )
            return vtoken if cur.rowcount == 1 else None

    def reclaim_expired_verification(
        self, attempt_id: str, *, now_ts: float | None = None
    ) -> bool:
        """Return an expired receipt-less ``verifying`` attempt to ``committed`` so recovery can retry."""
        now = now_ts if now_ts is not None else _utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE attempts SET status = 'committed', updated_at = ?
                WHERE attempt_id = ? AND status = 'verifying'
                  AND oracle_receipt_json IS NULL AND lease_expires_at <= ?
                """,
                (now, attempt_id, now),
            )
            return cur.rowcount == 1

    def count_verifying_reclaims(self, goal_id: str, attempt_id: str) -> int:
        """Exact SQL count of verifying_reclaimed events for an attempt (never truncated by limit=100)."""
        with self._ro() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM events
                WHERE goal_id = ? AND kind = 'attempt.verifying_reclaimed'
                  AND json_extract(payload_json, '$.attempt_id') = ?
                """,
                (goal_id, attempt_id),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def fail_exhausted_verification(
        self,
        attempt_id: str,
        *,
        reason: str = "verifying_timeout_exhausted",
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically transition an expired receipt-less ``verifying`` attempt to ``failed`` and release its task.

        Avoids double-charging budget (committed attempts already settled their reservation) and guarantees
        the task never remains wedged in ``in_progress`` with a deleted worktree.
        """
        now = now_ts if now_ts is not None else _utc_now()
        with self._tx() as conn:
            arow = conn.execute(
                """
                SELECT * FROM attempts
                WHERE attempt_id = ? AND status = 'verifying'
                  AND oracle_receipt_json IS NULL AND lease_expires_at <= ?
                """,
                (attempt_id, now),
            ).fetchone()
            if arow is None:
                return None
            conn.execute(
                "UPDATE attempts SET status = 'failed', rejection_reason = ?, updated_at = ? WHERE attempt_id = ?",
                (reason, now, attempt_id),
            )
            trow = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (arow["task_id"],)).fetchone()
            if trow is not None and trow["owner_attempt_id"] == attempt_id:
                new_retries = int(trow["retry_count"]) + 1
                new_status = "failed" if new_retries >= int(trow["max_retries"]) else "pending"
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, retry_count = ?, owner_attempt_id = NULL, last_error = ?,
                        revision = revision + 1, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (new_status, new_retries, reason, now, trow["task_id"]),
                )
            self._append_event(
                conn,
                arow["goal_id"],
                "attempt.failed",
                {"attempt_id": attempt_id, "task_id": arow["task_id"], "reason": reason},
            )
            updated = conn.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            return self._row_to_attempt(updated) if updated is not None else None

    def claim_verifying_review_lease(
        self,
        attempt_id: str,
        verify_lease_sec: float = 300.0,
        *,
        now_ts: float | None = None,
    ) -> str | None:
        """Atomically acquire a fresh verification lease on an expired ``verifying`` attempt with an Oracle receipt.

        Prevents Fault Point 3 reconcilers from racing an active in-flight reviewer whose lease is still live.
        """
        vtoken = f"vlease-{uuid.uuid4().hex[:12]}"
        with self._tx() as conn:
            now = now_ts if now_ts is not None else _utc_now()
            cur = conn.execute(
                """
                UPDATE attempts
                SET lease_token = ?, lease_expires_at = ?, updated_at = ?
                WHERE attempt_id = ? AND status = 'verifying'
                  AND oracle_receipt_json IS NOT NULL
                  AND (lease_expires_at <= ? OR lease_token NOT LIKE 'vlease-%')
                """,
                (vtoken, now + float(verify_lease_sec), now, attempt_id, now),
            )
            return vtoken if cur.rowcount == 1 else None

    def renew_verification_lease(
        self, attempt_id: str, verify_token: str, *, extend_sec: float = 600.0
    ) -> bool:
        """Extend an active verification lease owned by ``verify_token``."""
        if not verify_token:
            return False
        with self._tx() as conn:
            now = _utc_now()
            cur = conn.execute(
                """
                UPDATE attempts
                SET lease_expires_at = ?, updated_at = ?
                WHERE attempt_id = ? AND status = 'verifying' AND lease_token = ?
                """,
                (now + float(extend_sec), now, attempt_id, verify_token),
            )
            return cur.rowcount == 1

    def release_verification_lease(self, attempt_id: str, verify_token: str) -> bool:
        """Immediately expire the caller's verification lease on transient review deferral so next tick can retry."""
        if not verify_token:
            return False
        with self._tx() as conn:
            now = _utc_now()
            cur = conn.execute(
                """
                UPDATE attempts
                SET lease_expires_at = ?, updated_at = ?
                WHERE attempt_id = ? AND status = 'verifying' AND lease_token = ?
                """,
                (now, now, attempt_id, verify_token),
            )
            return cur.rowcount == 1

    def _pause_if_budget_exhausted_in_conn(
        self, conn: sqlite3.Connection, goal_id: str, now: float
    ) -> None:
        """Settle free work first. A new day alone never resolves an actual overrun."""
        goal_id = self._series_ids_in_conn(conn, goal_id)[-1]
        goal = conn.execute("SELECT * FROM goals WHERE goal_id=?", (goal_id,)).fetchone()
        if goal is None or goal["phase"] == "aborted" or goal["budget_policy"] == "observe":
            return
        snap = self._budget_snapshot_in_conn(conn, goal_id, _utc_day(now))
        if continuity.classify(snap, 0) == "budget_cap_exceeded":
            self._record_budget_violation_approval_in_conn(
                conn, goal_id=goal_id,
                source_key=f"ledger:{snap.utc_day}:{snap.total_committed_usd:.9f}",
                blocked_message="Actual spend exceeded authorized budget",
                title="Review budget overrun before continuing", details=snap.to_dict(), now=now,
            )
            return

        # Unbound goals have no separate final oracle. Preserve their total-cap
        # decision after the last outstanding candidate has settled.
        if (goal["phase"] == "active" and not dict(goal).get("contract_json")
                and snap.total_committed_usd >= snap.total_budget_usd - continuity.EPS
                and not self._inflight_budget(conn, goal_id)):
            self._request_budget(conn, goal, now, "total_budget_insufficient", 0, "settlement")

    def record_oracle_receipt(
        self,
        *,
        attempt_id: str,
        receipt: dict[str, Any],
        verify_token: str | None = None,
    ) -> dict[str, Any]:
        """Persist Oracle receipt once before final promotion/rejection (Fault Point 3 durability).

        ``now`` is sampled AFTER acquiring the ``BEGIN IMMEDIATE`` write lock so a lease
        that expires while waiting on SQLite lock cannot write a receipt.
        When an attempt is already claimed (``verifying``), a valid ``verify_token`` is mandatory.
        """
        if not isinstance(receipt.get("passed"), bool):
            raise ValueError("invalid_oracle_passed")
        with self._tx() as conn:
            now = _utc_now()
            if verify_token is not None:
                cur = conn.execute(
                    """
                    UPDATE attempts
                    SET status = 'verifying', oracle_receipt_json = ?, updated_at = ?
                    WHERE attempt_id = ? AND status = 'verifying'
                      AND lease_token = ? AND lease_expires_at > ?
                      AND oracle_receipt_json IS NULL
                    """,
                    (json.dumps(receipt, ensure_ascii=True), now, attempt_id, verify_token, now),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE attempts
                    SET status = 'verifying', oracle_receipt_json = ?, updated_at = ?
                    WHERE attempt_id = ? AND status = 'committed'
                      AND oracle_receipt_json IS NULL
                    """,
                    (json.dumps(receipt, ensure_ascii=True), now, attempt_id),
                )
            if cur.rowcount == 0:
                raise ConflictError(
                    f"attempt {attempt_id} not ready for oracle receipt (expired/missing verify_token or already recorded)"
                )
        return self.get_attempt(attempt_id)

    def finalize_attempt_verification(
        self,
        *,
        attempt_id: str,
        passed: bool,
        metric_value: float | None,
        oracle_version: str,
        receipt: dict[str, Any],
        rejection_reason: str | None = None,
        override_reject_reason: str | None = None,
        allow_diverged_rejection: bool = True,
        expected_verify_token: str | None = None,
    ) -> dict[str, Any]:
        """Atomically apply Oracle verdict: promote best checkpoint if improved, or log falsified route."""
        now = _utc_now()
        with self._tx() as conn:
            arow = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if arow is None:
                raise NotFoundError(f"attempt not found: {attempt_id}")
            if arow["status"] in ("verified", "rejected"):
                # Idempotent replay (e.g., crash recovery): preserve accurate promoted flag
                res = self.get_attempt(attempt_id)
                res["promoted"] = arow["status"] == "verified"
                return res
            if arow["status"] not in ("committed", "verifying"):
                raise ConflictError(
                    f"attempt {attempt_id} cannot finalize from status={arow['status']}"
                )
            if (
                expected_verify_token is not None
                and arow["status"] == "verifying"
                and arow["lease_token"] != expected_verify_token
            ):
                raise ConflictError(
                    f"verification_lease_lost: attempt {attempt_id} verify_token mismatch"
                )
            if arow["status"] == "verifying" and arow["oracle_receipt_json"] is None:
                raise ConflictError(
                    f"attempt {attempt_id} is verifying without a persisted oracle receipt"
                )

            # Persisted Oracle receipt is authoritative and immutable once recorded
            if arow["oracle_receipt_json"] is not None:
                persisted = json.loads(arow["oracle_receipt_json"])
                receipt = persisted
                passed = persisted.get("passed") is True
                raw_m = persisted.get("metric_value")
                metric_value = float(raw_m) if raw_m is not None else None
                oracle_version = str(persisted.get("oracle_version") or oracle_version)
                rejection_reason = persisted.get("rejection_reason")
            if passed is not True or receipt.get("passed") is not True:
                passed = False
                if not isinstance(receipt.get("passed"), bool):
                    rejection_reason = "invalid_oracle_passed"
            if arow["evidence_review_json"] is not None:
                persisted_er = json.loads(arow["evidence_review_json"])
                if isinstance(persisted_er, dict) and persisted_er.get("status") == "reject":
                    passed = False
                    rejection_reason = str(persisted_er.get("rejection_reason") or "verifier_rejected")
            if override_reject_reason:
                passed = False
                rejection_reason = override_reject_reason
            elif arow["rejection_reason"] == "budget_cap_exceeded":
                passed = False
                rejection_reason = "budget_cap_exceeded"

            if rejection_reason is not None:
                rejection_reason = str(rejection_reason).encode("utf-8", errors="replace").decode("utf-8")

            goal_id = arow["goal_id"]
            task_id = arow["task_id"]
            grow = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            trow = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            assert grow is not None and trow is not None

            # Guard non-active goals & stale revisions: late results MUST NOT mutate
            # paused/needs_human/verified/aborted goal state or advance counters.
            stale_reason: str | None = None
            if grow["phase"] != "active":
                stale_reason = f"goal_not_active:{grow['phase']}"
            elif int(arow["goal_revision"]) != int(grow["revision"]):
                stale_reason = (
                    f"stale_goal_revision: attempt={arow['goal_revision']} != goal={grow['revision']}"
                )
            elif grow["contract_json"] and conn.execute(
                """SELECT 1 FROM json_each(?) AS deps LEFT JOIN tasks t
                   ON t.task_id=deps.value AND t.goal_id=? WHERE t.status IS NOT 'verified'""",
                (trow["depends_on_json"], goal_id),
            ).fetchone():
                stale_reason = "dependency_no_longer_verified"
            elif trow["kind"] != "final" and int(grow["rounds_completed"]) >= int(grow["max_rounds"]):
                stale_reason = f"max_rounds_exceeded:{grow['max_rounds']}"
            elif arow["base_commit"]:
                latest_cp = conn.execute(
                    "SELECT commit_sha FROM checkpoints WHERE goal_id = ? ORDER BY rowid DESC LIMIT 1",
                    (goal_id,),
                ).fetchone()
                if (
                    latest_cp
                    and latest_cp["commit_sha"]
                    and arow["base_commit"] != latest_cp["commit_sha"]
                ):
                    if allow_diverged_rejection and not passed:
                        receipt = dict(receipt)
                        receipt["base_diverged"] = True
                        receipt["diverged_from_working"] = latest_cp["commit_sha"]
                    else:
                        stale_reason = (
                            f"stale_base_commit: attempt_base={arow['base_commit']} != working={latest_cp['commit_sha']}"
                        )

            if stale_reason is not None:
                conn.execute(
                    """
                    UPDATE attempts
                    SET status = 'rejected', oracle_receipt_json = ?,
                        rejection_reason = ?, updated_at = ?
                    WHERE attempt_id = ?
                    """,
                    (json.dumps(receipt, ensure_ascii=True), stale_reason, now, attempt_id),
                )
                # Release task back to pending (if it was in_progress owned by this attempt)
                # so the task never gets wedged with status=in_progress and owner_attempt_id=NULL.
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = CASE WHEN status = 'in_progress' THEN 'pending' ELSE status END,
                        owner_attempt_id = NULL,
                        revision = revision + 1,
                        updated_at = ?
                    WHERE task_id = ? AND owner_attempt_id = ?
                    """,
                    (now, task_id, attempt_id),
                )
                self._append_event(
                    conn,
                    goal_id,
                    "attempt.stale_rejected",
                    {"attempt_id": attempt_id, "reason": stale_reason},
                )
            else:
                promoted = False
                contract = json.loads(grow["contract_json"] or "null")
                is_final = trow["kind"] == "final"
                read_only = bool(contract and (is_final or trow["kind"]=="verify" or arow["no_change"]))
                if contract and passed:
                    from .oracle import validate_receipt
                    try:
                        if not arow["oracle_receipt_json"] or not grow["start_key"]:
                            raise ValueError("missing_authoritative_receipt")
                        validate_receipt(contract, receipt, scope="final" if is_final else "stage",
                                         candidate_commit=arow["candidate_commit"],
                                         scenario_ids=json.loads(trow["scenario_ids_json"]))
                        current = conn.execute("SELECT commit_sha FROM checkpoints WHERE goal_id=? ORDER BY rowid DESC LIMIT 1",(goal_id,)).fetchone()
                        expected_base = current[0] if current else grow["base_sha"]
                        if expected_base != arow["base_commit"] or (read_only and expected_base != arow["candidate_commit"]):
                            raise ValueError("stale_working_version")
                        if is_final and (not policy.can_finish(conn,grow,metric_value)
                                or self._has_open_auxiliary_reservation_in_conn(conn,goal_id)
                                or conn.execute("SELECT 1 FROM attempts WHERE goal_id=? AND attempt_id!=? AND status IN ('running','committed','verifying','reserved')",(goal_id,attempt_id)).fetchone()):
                            raise ValueError("final_conditions_not_met")
                    except ValueError as exc:
                        passed = False
                        rejection_reason = str(exc)
                best_metric = grow["best_metric"]
                if best_metric is None and grow["baseline_json"]:
                    best_metric = json.loads(grow["baseline_json"])["metric_value"]
                direction = grow["metric_direction"]
                target_metric = grow["target_metric"]
                improved = False
                non_regressing = False

                if metric_value is not None and not math.isfinite(metric_value):
                    passed = False
                    metric_value = None
                    rejection_reason = "non_finite_metric"

                # Transactional evidence-review guard: prevent Fault Point 3, direct committed finalization,
                # or concurrent task finalizations from promoting unreviewed or receipt-mismatched candidates.
                rev_mode = str(grow["verifier_review_mode"] or "off").strip().lower()
                policy_rev_mode = str(
                    ((contract or {}).get("policy") or {}).get("verifier_review") or ""
                ).strip().lower()
                cand_for_review = str(arow["candidate_commit"] or "")
                er_obj_from_row = (
                    json.loads(arow["evidence_review_json"]) if arow["evidence_review_json"] is not None else None
                )
                er_obj_from_rec = receipt.get("evidence_review") if isinstance(receipt, dict) else None
                effective_receipt = dict(receipt) if isinstance(receipt, dict) else {}
                effective_receipt["passed"] = bool(passed)
                effective_receipt["metric_value"] = metric_value
                effective_receipt["oracle_version"] = oracle_version
                has_valid_review = (
                    review_matches_receipt(er_obj_from_row, cand_for_review, effective_receipt)
                    or review_matches_receipt(er_obj_from_rec, cand_for_review, effective_receipt)
                )
                if passed and rev_mode in ("always", "milestone") and not has_valid_review:
                    if rev_mode == "always":
                        raise ConflictError("milestone_evidence_review_required")
                    if policy_rev_mode in ("final", "progressive"):
                        if contract:
                            # Contract goals run a dedicated kind='final' task via policy.schedule_final;
                            # require cross-vendor LLM evidence review strictly on that final acceptance task
                            # (progressive checkpoints are enforced before promotion by daemon/merge_queue).
                            if is_final:
                                raise ConflictError("milestone_evidence_review_required")
                        else:
                            remaining_other = conn.execute(
                                """
                                SELECT COUNT(*) AS cnt FROM tasks
                                WHERE goal_id = ? AND status NOT IN ('verified', 'obsolete') AND task_id != ?
                                """,
                                (goal_id, task_id),
                            ).fetchone()
                            is_last_task = remaining_other is not None and int(remaining_other["cnt"]) == 0
                            if is_last_task or is_final:
                                raise ConflictError("milestone_evidence_review_required")
                    else:
                        hits_target = (
                            target_metric is not None
                            and metric_value is not None
                            and (
                                (metric_value >= float(target_metric))
                                if direction == "higher"
                                else (metric_value <= float(target_metric))
                            )
                        )
                        remaining_other = conn.execute(
                            """
                            SELECT COUNT(*) AS cnt FROM tasks
                            WHERE goal_id = ? AND status NOT IN ('verified', 'obsolete') AND task_id != ?
                            """,
                            (goal_id, task_id),
                        ).fetchone()
                        is_last_task = remaining_other is not None and int(remaining_other["cnt"]) == 0
                        if hits_target or is_last_task or is_final:
                            raise ConflictError("milestone_evidence_review_required")

                if passed:
                    if metric_value is None:
                        improved = best_metric is None and target_metric is None
                    elif best_metric is None:
                        improved = True
                    elif direction == "higher":
                        improved = metric_value > float(best_metric)
                        non_regressing = metric_value == float(best_metric)
                    else:
                        improved = metric_value < float(best_metric)
                        non_regressing = metric_value == float(best_metric)

                accepted = passed and (improved or non_regressing)
                if accepted:
                    rewarded = set(json.loads(grow["rewarded_json"]))
                    newly_proved = set(json.loads(trow["scenario_ids_json"])) - rewarded
                    promoted = bool(improved and not read_only and (not contract or metric_value is not None))
                    if contract:
                        conn.execute("UPDATE goals SET rewarded_json=? WHERE goal_id=?",
                                     (json.dumps(sorted(rewarded | newly_proved)),goal_id))
                    cp_id = f"cp-{uuid.uuid4().hex[:10]}"
                    if not read_only:
                        conn.execute(
                            """
                            INSERT INTO checkpoints (
                                checkpoint_id, goal_id, attempt_id, commit_sha,
                                metric_value, oracle_version, receipt_json, promoted, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                cp_id,
                                goal_id,
                                attempt_id,
                                arow["candidate_commit"] or "",
                                metric_value,
                                oracle_version,
                                json.dumps(receipt, ensure_ascii=True),
                                1 if promoted else 0,
                                now,
                            ),
                        )
                    conn.execute(
                        """
                        UPDATE attempts
                        SET status = 'verified', oracle_receipt_json = ?, updated_at = ?
                        WHERE attempt_id = ?
                        """,
                        (json.dumps(receipt, ensure_ascii=True), now, attempt_id),
                    )
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'verified', owner_attempt_id = NULL,
                            revision = revision + 1, updated_at = ?
                        WHERE task_id = ?
                        """,
                        (now, task_id),
                    )
                    new_rounds = int(grow["rounds_completed"]) + int(not is_final)
                    # In metric-free / command_gate goals (metric_value is None and target_metric is None),
                    # verifying and advancing a distinct code task IS real forward progress — do NOT let
                    # 8 consecutive passing code tasks trigger a false stagnation_limit halt.
                    task_verified_progress = bool(
                        not read_only
                        and not is_final
                        and trow["kind"] == "code"
                        and metric_value is None
                        and target_metric is None
                        and (not contract or contract.get("coverage_mode") == "command_gate")
                    )
                    new_streak = (
                        0
                        if (promoted or newly_proved or task_verified_progress)
                        else int(grow["no_progress_streak"]) + 1
                    )
                    new_phase = grow["phase"]
                    rev_bump = 0
                    blocked_code = grow["blocked_code"]
                    blocked_msg = grow["blocked_message"]
                    if is_final or (not contract and policy.can_finish(conn, grow, metric_value)):
                        new_phase = "verified"
                        rev_bump = 1
                        if is_final:
                            conn.execute("UPDATE goals SET final_json=? WHERE goal_id=?",
                                (json.dumps({"attempt_id":attempt_id,"receipt":receipt,"review":er_obj_from_row}),goal_id))
                    elif not policy.final_pending(conn, goal_id):
                        if new_streak >= grow["max_no_progress_rounds"] or new_rounds >= grow["max_rounds"]:
                            new_phase = "needs_human"
                            rev_bump = 1
                            blocked_code = "max_rounds" if new_rounds >= grow["max_rounds"] else "stagnation_limit"
                            blocked_msg = f"Reached {blocked_code} before completing goal"

                    if promoted:
                        conn.execute(
                            """
                            UPDATE goals
                            SET best_checkpoint_id = ?,
                                best_metric = COALESCE(?, best_metric),
                                no_progress_streak = 0,
                                rounds_completed = ?,
                                phase = ?,
                                revision = revision + ?,
                                blocked_code = ?,
                                blocked_message = ?,
                                updated_at = ?
                            WHERE goal_id = ?
                            """,
                            (cp_id, metric_value, new_rounds, new_phase, rev_bump, blocked_code, blocked_msg, now, goal_id),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE goals
                            SET no_progress_streak = ?,
                                rounds_completed = ?,
                                phase = ?,
                                revision = revision + ?,
                                blocked_code = ?,
                                blocked_message = ?,
                                updated_at = ?
                            WHERE goal_id = ?
                            """,
                            (new_streak, new_rounds, new_phase, rev_bump, blocked_code, blocked_msg, now, goal_id),
                        )
                    if new_phase == "needs_human":
                        conn.execute(
                            """
                            INSERT INTO human_approvals (
                                approval_id, goal_id, kind, title, details_json, status, created_at
                            ) VALUES (?, ?, 'blocked_escalation', ?, ?, 'pending', ?)
                            """,
                            (
                                f"apr-{uuid.uuid4().hex[:8]}",
                                goal_id,
                                blocked_msg or "Human decision required",
                                json.dumps(
                                    {
                                        "best_metric": metric_value if promoted else best_metric,
                                        "max_rounds": grow["max_rounds"],
                                        "no_progress_streak": new_streak,
                                    },
                                    ensure_ascii=False,
                                ),
                                now,
                            ),
                        )
                    self._append_event(
                        conn,
                        goal_id,
                        "checkpoint.promoted" if promoted else "checkpoint.verified",
                        {
                            "checkpoint_id": cp_id,
                            "attempt_id": attempt_id,
                            "commit_sha": arow["candidate_commit"],
                            "metric_value": metric_value,
                            "promoted": promoted,
                            "goal_phase": new_phase,
                        },
                    )
                    if policy_rev_mode == "progressive" and not is_final and has_valid_review and cand_for_review:
                        self._append_event(
                            conn,
                            goal_id,
                            "review.checkpoint_completed",
                            {
                                "attempt_id": attempt_id,
                                "goal_revision": int(arow["goal_revision"]),
                                "contract_digest": str((contract or {}).get("contract_digest") or ""),
                                "candidate_sha": cand_for_review,
                                "verdict": "approve",
                                "promoted": bool(promoted),
                            },
                        )
                else:
                    reason = rejection_reason or (
                        "missing_metric"
                        if (passed and metric_value is None)
                        else ("metric_regressed" if passed else "oracle_rejected")
                    )
                    next_retry = int(trow["retry_count"]) + 1
                    task_status = "pending" if next_retry < int(trow["max_retries"]) else "failed"
                    new_streak = int(grow["no_progress_streak"]) + int(not is_final)
                    new_rounds = int(grow["rounds_completed"]) + int(not is_final)
                    new_phase = grow["phase"]
                    rev_bump = 0
                    blocked_code = grow["blocked_code"]
                    blocked_msg = grow["blocked_message"]
                    create_escalation_approval = False
                    escalation_details: dict[str, Any] = {"reason": reason, "no_progress_streak": new_streak}
                    if new_streak >= int(grow["max_no_progress_rounds"]):
                        new_phase = "needs_human"
                        rev_bump = 1
                        blocked_code = "stagnation_limit"
                        blocked_msg = (
                            f"Reached {new_streak} consecutive rounds without Oracle-verified progress."
                        )
                        create_escalation_approval = True
                    elif new_rounds >= int(grow["max_rounds"]):
                        new_phase = "needs_human"
                        rev_bump = 1
                        blocked_code = "max_rounds"
                        blocked_msg = f"Reached max_rounds={grow['max_rounds']}."
                        create_escalation_approval = True
                    elif (
                        is_final
                        and task_status == "failed"
                        and new_phase == "active"
                        and not grow["planner_profile"]
                        and conn.execute(
                            "SELECT 1 FROM attempts WHERE goal_id = ? AND external_kind = 'host_native' LIMIT 1",
                            (goal_id,),
                        ).fetchone()
                        is not None
                    ):
                        used_rems = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM events WHERE goal_id = ? AND kind = 'remediation.added'",
                                (goal_id,),
                            ).fetchone()[0]
                        )
                        new_phase = "needs_human"
                        rev_bump = 1
                        if used_rems >= 3:
                            blocked_code = "remediation_limit_reached"
                            blocked_msg = (
                                f"Final verification rejected ({reason}) after {used_rems} remediation round(s); "
                                f"review findings for {attempt_id} in kapi inbox/hub to take over or clear approval before adding more remediation."
                            )
                            prior_esc = self._remediation_escalation_status(
                                conn, goal_id, attempt_id=attempt_id, used_rems=used_rems
                            )
                            create_escalation_approval = (not self._pending_approval(conn, goal_id)) and prior_esc != "approved"
                            escalation_details = {
                                "reason": "remediation_limit_reached",
                                "rejection_reason": reason,
                                "attempt_id": attempt_id,
                                "used_remediations": used_rems,
                                "max_remediations": 3,
                            }
                        else:
                            # Host-native final rejection enters actionable remediation state
                            # (without inserting a generic blocking approval that forbids add-remediation).
                            blocked_code = "final_review_remediation_required"
                            blocked_msg = (
                                f"Final verification rejected ({reason}); attach remediation via "
                                f"`kapi task add-remediation --goal-id {goal_id} --from-attempt {attempt_id} "
                                f"--subject '<fix>' --description '<plan>'`"
                            )

                    conn.execute(
                        """
                        UPDATE goals
                        SET no_progress_streak = ?, rounds_completed = ?,
                            phase = ?, revision = revision + ?,
                            blocked_code = ?, blocked_message = ?, updated_at = ?
                        WHERE goal_id = ?
                        """,
                        (new_streak, new_rounds, new_phase, rev_bump, blocked_code, blocked_msg, now, goal_id),
                    )
                    if create_escalation_approval:
                        conn.execute(
                            """
                            INSERT INTO human_approvals (
                                approval_id, goal_id, kind, title, details_json, status, created_at
                            ) VALUES (?, ?, 'blocked_escalation', ?, ?, 'pending', ?)
                            """,
                            (
                                f"apr-{uuid.uuid4().hex[:8]}",
                                goal_id,
                                blocked_msg or "Stagnation limit reached — human decision required",
                                json.dumps(escalation_details, ensure_ascii=True),
                                now,
                            ),
                        )
                    conn.execute(
                        """
                        UPDATE attempts
                        SET status = 'rejected', oracle_receipt_json = ?,
                            rejection_reason = ?, updated_at = ?
                        WHERE attempt_id = ?
                        """,
                        (json.dumps(receipt, ensure_ascii=True), reason, now, attempt_id),
                    )
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = ?, retry_count = ?, owner_attempt_id = NULL,
                            last_error = ?, revision = revision + 1, updated_at = ?
                        WHERE task_id = ?
                        """,
                        (task_status, next_retry, reason, now, task_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO evidence (
                            evidence_id, goal_id, task_id, attempt_id, kind,
                            summary, commit_sha, payload_json, created_at
                        ) VALUES (?, ?, ?, ?, 'falsified_route', ?, ?, ?, ?)
                        """,
                        (
                            f"ev-{uuid.uuid4().hex[:10]}",
                            goal_id,
                            task_id,
                            attempt_id,
                            f"Rejected ({reason})",
                            arow["candidate_commit"],
                            json.dumps(
                                {
                                    "reason": reason,
                                    "metric_value": metric_value,
                                    "receipt": receipt,
                                },
                                ensure_ascii=True,
                            ),
                            now,
                        ),
                    )
                    self._append_event(
                        conn,
                        goal_id,
                        "attempt.rejected",
                        {
                            "attempt_id": attempt_id,
                            "task_id": task_id,
                            "reason": reason,
                            "no_progress_streak": new_streak,
                            "goal_phase": new_phase,
                        },
                    )
            # Check budget exhaustion across BOTH stale and normal branches
            self._pause_if_budget_exhausted_in_conn(conn, goal_id, now)
        res = self.get_attempt(attempt_id)
        res["promoted"] = bool(stale_reason is None and promoted)
        res["task_verified"] = res["status"] == "verified"
        return res

    def fail_attempt(
        self,
        *,
        attempt_id: str,
        reason: str,
        actual_usd: float | None = 0.0,
        timed_out: bool = False,
        outcome_unknown: bool = False,
        budget_violation: bool | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        usage_source: str | None = None,
        consume_retry: bool = True,
        pause_on_same_revision: dict[str, Any] | None = None,
        quota_park: dict[str, Any] | None = None,
        require_expired_before: float | None = None,
    ) -> dict[str, Any]:
        """Mark an in-flight (reserved/running) attempt failed/timed_out, settle cost, update stagnation."""
        now = _utc_now()
        day = _utc_day(now)
        status = "timed_out" if timed_out else "failed"
        goal_paused_atomically = False
        final_goal_phase: str | None = None
        atomic_approval_id: str | None = None
        with self._tx() as conn:
            arow = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if arow is None:
                raise NotFoundError(f"attempt not found: {attempt_id}")
            if (
                require_expired_before is not None
                and arow["status"] in ("reserved", "running")
                and float(arow["lease_expires_at"] or 0.0) > float(require_expired_before)
            ):
                res_skip = self._row_to_attempt(arow)
                res_skip["skipped_not_expired"] = True
                return res_skip
            gbp_row = conn.execute(
                "SELECT budget_policy FROM goals WHERE goal_id = ?", (arow["goal_id"],)
            ).fetchone()
            is_observe_goal = bool(gbp_row and gbp_row["budget_policy"] == "observe")
            if arow["status"] in ("verified", "rejected", "failed", "timed_out", "committed", "verifying"):
                # If a late worker reports higher known spend OR a per-attempt budget violation
                # (even if recovery already settled a larger reservation), record delta & enforce rejection.
                reason_l = (reason or "").lower()
                if is_observe_goal:
                    is_per_attempt_budget = False
                elif budget_violation is not None:
                    is_per_attempt_budget = bool(budget_violation)
                else:
                    is_per_attempt_budget = (
                        "budget cap exceeded" in reason_l
                        or "budget cap reached" in reason_l
                        or "exceeded max_budget_usd" in reason_l
                    )
                late_delta_added = False
                if (
                    actual_usd is not None
                    and not isinstance(actual_usd, bool)
                    and isinstance(actual_usd, (int, float))
                    and math.isfinite(float(actual_usd))
                    and float(actual_usd) > 0
                ):
                    settled_row = conn.execute(
                        "SELECT COALESCE(SUM(amount_usd), 0.0) AS s FROM budget_ledger WHERE attempt_id = ? AND entry_type = 'settle'",
                        (attempt_id,),
                    ).fetchone()
                    already_settled = float(settled_row["s"]) if settled_row is not None else 0.0
                    if float(actual_usd) > already_settled + 1e-9:
                        late_delta_added = True
                        conn.execute(
                            """
                            INSERT INTO budget_ledger (
                                entry_id, goal_id, attempt_id, utc_day, entry_type,
                                amount_usd, provider, model, note, created_at
                            ) VALUES (?, ?, ?, ?, 'settle', ?, ?, ?, ?, ?)
                            """,
                            (
                                f"led-{uuid.uuid4().hex[:10]}",
                                arow["goal_id"],
                                attempt_id,
                                day,
                                float(actual_usd) - already_settled,
                                arow["provider"],
                                arow["model"],
                                f"late_overrun_delta:{attempt_id}",
                                now,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE attempts
                            SET actual_usd = ?,
                                usage_source = CASE WHEN ? = 'reserved' THEN 'reserved' ELSE usage_source END,
                                input_tokens = CASE WHEN ? > 0 THEN ? ELSE input_tokens END,
                                output_tokens = CASE WHEN ? > 0 THEN ? ELSE output_tokens END,
                                updated_at = ?
                            WHERE attempt_id = ?
                            """,
                            (
                                float(actual_usd),
                                "reserved"
                                if (
                                    actual_usd is None
                                    or _is_explicit_invalid_or_reserved_usage(usage_source, actual_usd=actual_usd)
                                )
                                else "",
                                int(input_tokens),
                                int(input_tokens),
                                int(output_tokens),
                                int(output_tokens),
                                now,
                                attempt_id,
                            ),
                        )
                if not late_delta_added and (
                    int(input_tokens) > 0
                    or int(output_tokens) > 0
                    or _is_explicit_invalid_or_reserved_usage(usage_source, actual_usd=actual_usd)
                ):
                    conn.execute(
                        """
                        UPDATE attempts
                        SET usage_source = CASE WHEN ? = 'reserved' THEN 'reserved' ELSE usage_source END,
                            input_tokens = CASE WHEN ? > 0 THEN ? ELSE input_tokens END,
                            output_tokens = CASE WHEN ? > 0 THEN ? ELSE output_tokens END,
                            updated_at = ?
                        WHERE attempt_id = ?
                        """,
                        (
                            "reserved"
                            if _is_explicit_invalid_or_reserved_usage(usage_source, actual_usd=actual_usd)
                            else "",
                            int(input_tokens),
                            int(input_tokens),
                            int(output_tokens),
                            int(output_tokens),
                            now,
                            attempt_id,
                        ),
                    )
                snap_over = self._budget_snapshot_in_conn(conn, arow["goal_id"], day)
                over_goal_cap = (
                    snap_over.total_committed_usd > snap_over.total_budget_usd + 1e-9
                    or snap_over.today_committed_usd > snap_over.daily_budget_usd + 1e-9
                )
                if not is_observe_goal and (is_per_attempt_budget or (late_delta_added and over_goal_cap)):
                    conn.execute(
                        "UPDATE attempts SET rejection_reason = 'budget_cap_exceeded', updated_at = ? WHERE attempt_id = ?",
                        (now, attempt_id),
                    )
                    if arow["status"] == "verified":
                        policy.revoke_conclusions(conn, arow["goal_id"], attempt_id, now)
                        self._invalidate_successors(conn, arow["goal_id"], attempt_id, now)
                        prev_cp = conn.execute(
                            """
                            SELECT c.checkpoint_id, c.metric_value
                            FROM checkpoints c
                            JOIN attempts a ON a.attempt_id = c.attempt_id
                            WHERE c.goal_id = ? AND c.promoted = 1
                              AND a.status = 'verified' AND a.rejection_reason IS NULL
                            ORDER BY c.rowid DESC LIMIT 1
                            """,
                            (arow["goal_id"],),
                        ).fetchone()
                        conn.execute(
                            "UPDATE goals SET best_checkpoint_id = ?, best_metric = ?, updated_at = ? WHERE goal_id = ?",
                            (
                                prev_cp["checkpoint_id"] if prev_cp is not None else None,
                                prev_cp["metric_value"] if prev_cp is not None else None,
                                now,
                                arow["goal_id"],
                            ),
                        )
                handled_new_viol = False
                grow_over = conn.execute(
                    "SELECT phase FROM goals WHERE goal_id = ?", (arow["goal_id"],)
                ).fetchone()
                if is_per_attempt_budget and grow_over is not None:
                    handled_new_viol = self._record_budget_violation_approval_in_conn(
                        conn,
                        goal_id=arow["goal_id"],
                        source_key=f"attempt:{attempt_id}",
                        blocked_message=f"Late per-attempt budget overrun on {attempt_id}: {actual_usd or 0.0:.6f} USD",
                        title=f"Late budget violation on attempt {attempt_id} — review or approve",
                        details={"attempt_id": attempt_id, "actual_usd": float(actual_usd or 0.0)},
                        now=now,
                    )
                if late_delta_added or handled_new_viol:
                    self._pause_if_budget_exhausted_in_conn(conn, arow["goal_id"], now)
                # A separate reader would still see the pre-revocation verdict.
                return self._row_to_attempt(conn.execute(
                    "SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)
                ).fetchone())

            # If already dispatched (running) and cost is unknown (None) or defaulted to 0.0 while persisted actual_usd exists,
            # preserve persisted actual_usd; else conservatively retain reserved_usd.
            caller_has_valid_actual = (
                actual_usd is not None
                and not isinstance(actual_usd, bool)
                and isinstance(actual_usd, (int, float))
                and math.isfinite(float(actual_usd))
                and float(actual_usd) >= 0.0
            )
            arow_us_incomplete = (
                not isinstance(arow["usage_source"], str)
                or arow["usage_source"].strip().lower() in ("", "reserved")
            )
            arow_has_incomplete_observation = (
                _is_explicit_invalid_or_reserved_usage(
                    arow["usage_source"],
                    actual_usd=0.0 if arow["actual_usd"] is None else arow["actual_usd"],
                )
                or (arow["actual_usd"] is not None and arow_us_incomplete)
            )
            caller_has_affirmative_us = (
                isinstance(usage_source, str)
                and usage_source.strip().lower() not in ("", "reserved")
            )
            persisted_has_measured_actual = arow["actual_usd"] is not None and not arow_us_incomplete
            used_persisted_actual = False
            eff_actual = (
                float(actual_usd)
                if caller_has_valid_actual
                else (None if (actual_usd is None or isinstance(actual_usd, bool)) else actual_usd)
            )
            if arow["actual_usd"] is not None:
                if eff_actual is None:
                    eff_actual = float(arow["actual_usd"])
                    used_persisted_actual = True
                elif arow["status"] == "running" and float(eff_actual) == 0.0 and float(arow["actual_usd"]) > 0.0:
                    eff_actual = float(arow["actual_usd"])
                    used_persisted_actual = True
            reservation_derived = eff_actual is None
            settled_usd = (
                float(arow["reserved_usd"] or 0.0)
                if (eff_actual is None and arow["status"] == "running")
                else float(eff_actual or 0.0)
            )
            if not math.isfinite(settled_usd) or settled_usd < 0:
                raise ValueError("actual_usd must be finite and >= 0")

            if (
                reservation_derived
                or _is_explicit_invalid_or_reserved_usage(usage_source, actual_usd=eff_actual)
                or (used_persisted_actual and not persisted_has_measured_actual)
                or ((not caller_has_valid_actual) and arow_us_incomplete)
                or (arow_has_incomplete_observation and not caller_has_affirmative_us)
            ):
                usage = "reserved"
            else:
                explicit_usage = usage_source.strip() if isinstance(usage_source, str) else ""
                arow_clean_us = "" if arow_us_incomplete else str(arow["usage_source"] or "").strip()
                usage = explicit_usage or arow_clean_us or "reported"
            self._release_reservation_in_conn(conn, arow, f"released on {status}")
            if settled_usd > 0:
                conn.execute(
                    """
                    INSERT INTO budget_ledger (
                        entry_id, goal_id, attempt_id, utc_day, entry_type,
                        amount_usd, provider, model, note, created_at
                    ) VALUES (?, ?, ?, ?, 'settle', ?, ?, ?, ?, ?)
                    """,
                    (
                        f"led-{uuid.uuid4().hex[:10]}",
                        arow["goal_id"],
                        attempt_id,
                        day,
                        settled_usd,
                        arow["provider"],
                        arow["model"],
                        f"reserved amount (cost unknown) on {status}" if usage == "reserved" else f"cost on {status}",
                        now,
                    ),
                )
            conn.execute(
                """
                UPDATE attempts
                SET status = ?, usage_source = ?, actual_usd = ?,
                    input_tokens = CASE WHEN ? > 0 THEN ? ELSE input_tokens END,
                    output_tokens = CASE WHEN ? > 0 THEN ? ELSE output_tokens END,
                    rejection_reason = ?, updated_at = ?
                WHERE attempt_id = ?
                """,
                (
                    status,
                    usage,
                    settled_usd,
                    int(input_tokens),
                    int(input_tokens),
                    int(output_tokens),
                    int(output_tokens),
                    reason,
                    now,
                    attempt_id,
                ),
            )
            grow = conn.execute(
                "SELECT revision, rounds_completed, max_rounds, no_progress_streak, max_no_progress_rounds, phase, blocked_code, blocked_message FROM goals WHERE goal_id = ?",
                (arow["goal_id"],),
            ).fetchone()
            same_revision = (
                grow is not None and int(arow["goal_revision"]) == int(grow["revision"])
            )
            trow = conn.execute(
                "SELECT retry_count, max_retries, status FROM tasks WHERE task_id = ?",
                (arow["task_id"],),
            ).fetchone()
            if trow is not None:
                if same_revision and consume_retry:
                    next_retry = int(trow["retry_count"]) + 1
                    next_status = "pending" if next_retry < int(trow["max_retries"]) else "failed"
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = ?, retry_count = ?, owner_attempt_id = NULL,
                            last_error = ?, revision = revision + 1, updated_at = ?
                        WHERE task_id = ?
                        """,
                        (next_status, next_retry, reason, now, arow["task_id"]),
                    )
                else:
                    # Stale-revision or infra/auth circuit-breaker failure must NOT burn task retries
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = CASE WHEN status = 'in_progress' THEN 'pending' ELSE status END,
                            owner_attempt_id = NULL, last_error = ?, revision = revision + 1, updated_at = ?
                        WHERE task_id = ? AND owner_attempt_id = ?
                        """,
                        (reason, now, arow["task_id"], attempt_id),
                    )
            if outcome_unknown and grow is not None:
                # Do not re-dispatch an external request until someone has
                # checked whether it took effect. Never override a manual pause.
                conn.execute(
                    """UPDATE goals SET phase='needs_human', blocked_code='external_result_unknown',
                       blocked_message=?, revision=revision+1, updated_at=?,
                       rounds_completed=rounds_completed+1
                       WHERE goal_id=? AND phase='active'""",
                    (reason, now, arow["goal_id"]),
                )
                conn.execute(
                    """INSERT INTO human_approvals
                       (approval_id, goal_id, kind, title, details_json, status, created_at)
                       VALUES (?, ?, 'external_result', ?, ?, 'pending', ?)""",
                    (f"apr-{uuid.uuid4().hex[:8]}", arow["goal_id"],
                     "Check external outcome before retrying",
                     json.dumps({"attempt_id": attempt_id, "reason": reason}), now),
                )
            elif (
                pause_on_same_revision is not None
                and same_revision
                and grow is not None
                and grow["phase"] == "active"
            ):
                p_phase = str(pause_on_same_revision.get("phase") or "needs_human")
                if p_phase not in ("paused", "paused_budget", "needs_human", "blocked"):
                    raise ValueError(f"invalid pause_on_same_revision phase: {p_phase}")
                p_code = str(pause_on_same_revision.get("blocked_code") or "worker_blocked")
                p_msg = str(pause_on_same_revision.get("blocked_message") or reason)
                p_kind = str(pause_on_same_revision.get("approval_kind") or "switch_worker")
                p_title = str(pause_on_same_revision.get("approval_title") or p_msg)
                p_details = pause_on_same_revision.get("details")
                atomic_approval_id = f"apr-{uuid.uuid4().hex[:8]}"
                conn.execute(
                    """
                    UPDATE goals
                    SET phase = ?, blocked_code = ?, blocked_message = ?,
                        revision = revision + 1, updated_at = ?
                    WHERE goal_id = ? AND revision = ? AND phase = 'active'
                    """,
                    (p_phase, p_code, p_msg, now, arow["goal_id"], int(grow["revision"])),
                )
                conn.execute(
                    """
                    INSERT INTO human_approvals (
                        approval_id, goal_id, kind, title, details_json, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        atomic_approval_id,
                        arow["goal_id"],
                        p_kind,
                        p_title,
                        json.dumps(p_details if isinstance(p_details, dict) else {}, ensure_ascii=False),
                        now,
                    ),
                )
                self._append_event(
                    conn,
                    arow["goal_id"],
                    "goal.paused_with_approval",
                    {"phase": p_phase, "blocked_code": p_code, "approval_id": atomic_approval_id},
                )
                goal_paused_atomically = True
                final_goal_phase = p_phase
            elif same_revision and isinstance(quota_park, dict) and grow is not None and grow["phase"] == "active":
                q_wait_kind = str(quota_park.get("wait_kind") or "quota")
                q_reset_at = float(quota_park["reset_at"])
                q_reason = str(quota_park.get("reason") or reason)
                q_provider = str(quota_park.get("provider") or arow["provider"] or "")
                conn.execute(
                    """
                    UPDATE goals
                    SET wait_kind = ?, wake_at = ?, blocked_code = 'quota_wait',
                        blocked_message = ?, updated_at = ?
                    WHERE goal_id = ? AND revision = ? AND phase = 'active'
                    """,
                    (
                        q_wait_kind,
                        q_reset_at,
                        f"Account quota exhausted ({q_reason}); auto-resuming at resetAt.",
                        now,
                        arow["goal_id"],
                        int(grow["revision"]),
                    ),
                )
                self._append_event(
                    conn,
                    arow["goal_id"],
                    "goal.quota_parked",
                    {
                        "attempt_id": attempt_id,
                        "provider": q_provider,
                        "wait_kind": q_wait_kind,
                        "reset_at": q_reset_at,
                        "reason": q_reason,
                    },
                )
            elif same_revision and consume_retry and grow is not None and grow["phase"] == "active":
                new_streak = int(grow["no_progress_streak"]) + 1
                new_rounds = int(grow["rounds_completed"]) + 1
                new_phase = grow["phase"]
                rev_bump = 0
                b_code = grow["blocked_code"]
                b_msg = grow["blocked_message"]
                if new_streak >= int(grow["max_no_progress_rounds"]):
                    new_phase = "needs_human"
                    rev_bump = 1
                    b_code = "stagnation_limit"
                    b_msg = f"Reached {new_streak} consecutive rounds without progress."
                elif new_rounds >= int(grow["max_rounds"]):
                    new_phase = "needs_human"
                    rev_bump = 1
                    b_code = "max_rounds"
                    b_msg = f"Reached max_rounds={grow['max_rounds']}."
                conn.execute(
                    """
                    UPDATE goals
                    SET no_progress_streak = ?, rounds_completed = ?,
                        phase = ?, revision = revision + ?,
                        blocked_code = ?, blocked_message = ?, updated_at = ?
                    WHERE goal_id = ?
                    """,
                    (new_streak, new_rounds, new_phase, rev_bump, b_code, b_msg, now, arow["goal_id"]),
                )
                if new_phase == "needs_human":
                    conn.execute(
                        """
                        INSERT INTO human_approvals (
                            approval_id, goal_id, kind, title, details_json, status, created_at
                        ) VALUES (?, ?, 'blocked_escalation', ?, ?, 'pending', ?)
                        """,
                        (
                            f"apr-{uuid.uuid4().hex[:8]}",
                            arow["goal_id"],
                            b_msg or "Stagnation limit reached — human decision required",
                            json.dumps({"reason": reason, "no_progress_streak": new_streak}, ensure_ascii=False),
                            now,
                        ),
                    )
            reason_l_norm = (reason or "").lower()
            if is_observe_goal:
                is_norm_budget_viol = False
            elif budget_violation is not None:
                is_norm_budget_viol = bool(budget_violation)
            else:
                is_norm_budget_viol = (
                    "budget cap exceeded" in reason_l_norm
                    or "budget cap reached" in reason_l_norm
                    or "exceeded max_budget_usd" in reason_l_norm
                )
            if is_norm_budget_viol and grow is not None:
                self._record_budget_violation_approval_in_conn(
                    conn,
                    goal_id=arow["goal_id"],
                    source_key=f"attempt:{attempt_id}",
                    blocked_message=reason,
                    title=f"Per-attempt budget violation on {attempt_id} — review or approve",
                    details={"attempt_id": attempt_id, "reason": reason, "settled_usd": settled_usd},
                    now=now,
                )
            self._pause_if_budget_exhausted_in_conn(conn, arow["goal_id"], now)
            grow_end = conn.execute(
                "SELECT phase FROM goals WHERE goal_id = ?", (arow["goal_id"],)
            ).fetchone()
            if grow_end is not None:
                final_goal_phase = str(grow_end["phase"])
            self._append_event(
                conn,
                arow["goal_id"],
                f"attempt.{status}",
                {"attempt_id": attempt_id, "task_id": arow["task_id"], "reason": reason},
            )
        out_att = self.get_attempt(attempt_id)
        if pause_on_same_revision is not None:
            out_att["goal_paused"] = goal_paused_atomically
            out_att["goal_phase"] = final_goal_phase
            if atomic_approval_id is not None:
                out_att["approval_id"] = atomic_approval_id
        return out_att

    # ------------------------------------------------------------------
    # Evidence, Checkpoints & Human Sign-Off Inbox
    # ------------------------------------------------------------------

    def add_evidence(
        self,
        *,
        goal_id: str,
        kind: str,
        summary: str,
        task_id: str | None = None,
        attempt_id: str | None = None,
        commit_sha: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eid = f"ev-{uuid.uuid4().hex[:10]}"
        now = _utc_now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO evidence (
                    evidence_id, goal_id, task_id, attempt_id, kind,
                    summary, commit_sha, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    goal_id,
                    task_id,
                    attempt_id,
                    kind,
                    summary,
                    commit_sha,
                    json.dumps(payload or {}, ensure_ascii=False),
                    now,
                ),
            )
        return {"evidence_id": eid, "goal_id": goal_id, "kind": kind, "summary": summary}

    def list_evidence(
        self, goal_id: str, kind: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self._ro() as conn:
            if kind:
                rows = conn.execute(
                    "SELECT * FROM evidence WHERE goal_id = ? AND kind = ? ORDER BY created_at DESC LIMIT ?",
                    (goal_id, kind, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM evidence WHERE goal_id = ? ORDER BY created_at DESC LIMIT ?",
                    (goal_id, int(limit)),
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json"))
                out.append(d)
            return out

    def list_checkpoints(self, goal_id: str) -> list[dict[str, Any]]:
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM checkpoints WHERE goal_id = ? ORDER BY rowid ASC", (goal_id,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["receipt"] = json.loads(d.pop("receipt_json"))
                out.append(d)
            return out

    def get_latest_checkpoint(self, goal_id: str) -> dict[str, Any] | None:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM checkpoints WHERE goal_id = ? ORDER BY rowid DESC LIMIT 1",
                (goal_id,),
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["receipt"] = json.loads(d.pop("receipt_json"))
            return d

    def _has_open_auxiliary_reservation_in_conn(
        self, conn: sqlite3.Connection, goal_id: str
    ) -> bool:
        rows = conn.execute(
            """
            SELECT entry_id FROM budget_ledger
            WHERE goal_id = ? AND attempt_id IS NULL AND entry_type = 'reserve'
            """,
            (goal_id,),
        ).fetchall()
        for r in rows:
            rel = conn.execute(
                "SELECT 1 FROM budget_ledger WHERE goal_id = ? AND entry_type = 'release' AND note = ? LIMIT 1",
                (goal_id, f"release:{r['entry_id']}"),
            ).fetchone()
            if rel is None:
                return True
        return False

    def _invalidate_successors(self, conn, goal_id: str, attempt_id: str, now: float) -> None:
        """A descendant's immutable base cannot be repaired by approving an overrun."""
        ids = self._series_ids_in_conn(conn, goal_id)
        if goal_id == ids[-1]:
            return
        for gid in ids[ids.index(goal_id):]:
            if gid != goal_id:
                policy.revoke_conclusions(conn, gid, None, now)
                conn.execute(
                    "UPDATE goals SET best_checkpoint_id=NULL, best_metric=NULL WHERE goal_id=?",
                    (gid,),
                )
            conn.execute(
                """UPDATE goals SET phase='aborted', revision=revision+1, updated_at=?,
                   blocked_code='series_ancestor_revoked', blocked_message=? WHERE goal_id=?""",
                (now, f"Invalidated by {attempt_id}. Start again from a verified base.", gid),
            )
            self._append_event(conn, gid, "series.revoked", {"ancestor": goal_id, "attempt": attempt_id})

    def _record_budget_violation_approval_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        goal_id: str,
        source_key: str,
        blocked_message: str,
        title: str,
        details: dict[str, Any],
        now: float,
    ) -> bool:
        """Pause the current version for a budget violation and deduplicate pending approvals.

        Returns False if ``source_key`` was already handled (replay), True otherwise.
        """
        ids = self._series_ids_in_conn(conn, goal_id)
        goal_id = ids[-1]
        existing_rows = conn.execute(
            """SELECT goal_id, approval_id, status, details_json FROM human_approvals
                WHERE goal_id IN (SELECT value FROM json_each(?)) AND kind='budget_increase'""",
            (json.dumps(ids),),
        ).fetchall()
        pending_row: sqlite3.Row | None = None
        for er in existing_rows:
            try:
                ed = json.loads(er["details_json"] or "{}")
            except Exception:
                ed = {}
            skeys = ed.get("source_keys") if isinstance(ed, dict) else None
            if isinstance(skeys, list) and source_key in skeys:
                return False  # Already handled (even if previously approved/resolved)
            if er["goal_id"] == goal_id and er["status"] == "pending" and pending_row is None:
                pending_row = er
        grow = conn.execute(
            "SELECT phase, contract_json IS NOT NULL AS bound FROM goals WHERE goal_id=?",
            (goal_id,),
        ).fetchone()
        if grow is None or grow["phase"] in ("completed", "aborted", "failed"):
            return True
        if grow["phase"] == "verified" and grow["bound"]:
            # A late settlement can pause a delivered tip even when no stage
            # was invalidated. Retain the receipt, but retire its final task
            # so approval can trigger a fresh full check on the same SHA.
            final = conn.execute(
                """SELECT a.attempt_id FROM attempts a JOIN tasks t ON t.task_id=a.task_id
                   WHERE a.goal_id=? AND a.status='verified' AND t.kind='final'
                   AND t.status='verified' ORDER BY a.rowid DESC LIMIT 1""",
                (goal_id,),
            ).fetchone()
            if final:
                policy.revoke_conclusions(conn, goal_id, final["attempt_id"], now)
        conn.execute(
            """
            UPDATE goals
            SET phase = 'paused_budget', blocked_code = 'budget_cap_exceeded',
                blocked_message = ?,
                revision = CASE WHEN phase = 'paused_budget' THEN revision ELSE revision + 1 END,
                updated_at = ?
            WHERE goal_id = ? AND phase NOT IN ('completed', 'aborted', 'failed')
            """,
            (blocked_message, now, goal_id),
        )
        if pending_row is not None:
            try:
                merged = json.loads(pending_row["details_json"] or "{}")
                if not isinstance(merged, dict):
                    merged = {}
            except Exception:
                merged = {}
            keys_list = list(merged.get("source_keys") or [])
            if source_key not in keys_list:
                keys_list.append(source_key)
            merged["source_keys"] = keys_list
            merged.update(details)
            conn.execute(
                "UPDATE human_approvals SET details_json = ? WHERE approval_id = ?",
                (json.dumps(merged, ensure_ascii=False), pending_row["approval_id"]),
            )
        else:
            payload = dict(details)
            payload["source_keys"] = [source_key]
            conn.execute(
                """
                INSERT INTO human_approvals (
                    approval_id, goal_id, kind, title, details_json, status, created_at
                ) VALUES (?, ?, 'budget_increase', ?, ?, 'pending', ?)
                """,
                (
                    f"apr-{uuid.uuid4().hex[:8]}",
                    goal_id,
                    title,
                    json.dumps(payload, ensure_ascii=False),
                    now,
                ),
            )
        return True

    def _count_replan_slots_in_conn(self, conn: sqlite3.Connection, goal_id: str, current_id=None) -> int:
        rows = conn.execute(
            "SELECT payload_json FROM events WHERE goal_id = ? AND kind IN ('goal.replanned', 'goal.replan_reclaimed')",
            (goal_id,),
        ).fetchall()
        seen_res_ids: set[str] = set()
        unkeyed = 0
        for r in rows:
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except Exception:
                payload = {}
            rid = payload.get("reservation_id") if isinstance(payload, dict) else None
            if isinstance(rid, str) and rid:
                seen_res_ids.add(rid)
            else:
                unkeyed += 1
        for row in conn.execute("""SELECT entry_id FROM budget_ledger WHERE goal_id=? AND attempt_id IS NULL
                AND entry_type='reserve' AND note LIKE 'autonomous_replan:%'
                AND note NOT LIKE '%:pre_dispatch'""", (goal_id,)):
            if row[0] != current_id:
                seen_res_ids.add(row[0])
        return len(seen_res_ids) + unkeyed

    def count_replan_slots(self, goal_id: str) -> int:
        with self._ro() as conn:
            return self._count_replan_slots_in_conn(conn, goal_id)

    def has_open_auxiliary_reservation(self, goal_id: str) -> bool:
        with self._ro() as conn:
            return self._has_open_auxiliary_reservation_in_conn(conn, goal_id)

    def has_auxiliary_reservation_entry(self, goal_id: str, reservation_id: str) -> bool:
        """Exact goal-scoped lookup verifying an auxiliary (attempt_id IS NULL) reserve row exists."""
        with self._ro() as conn:
            row = conn.execute(
                "SELECT 1 FROM budget_ledger WHERE entry_id = ? AND goal_id = ? AND attempt_id IS NULL AND entry_type = 'reserve' LIMIT 1",
                (reservation_id, goal_id),
            ).fetchone()
            return row is not None

    def is_auxiliary_reservation_active(
        self,
        goal_id: str,
        reservation_id: str,
        *,
        expected_revision: int | None = None,
        mark_dispatched: bool = False,
        verify_attempt: tuple[str, str] | None = None,
        expected_review_absent: tuple[str, str] | None = None,
        task_id: str | None = None,
    ) -> bool:
        """Verify an auxiliary reservation is still open, non-reclaimed, at expected revision, and within both caps."""
        with self._tx() as conn:
            now = _utc_now()
            day = _utc_day(now)
            grow = conn.execute(
                "SELECT * FROM goals WHERE goal_id = ?", (goal_id,)
            ).fetchone()
            if grow is None or grow["phase"] != "active":
                return False
            if expected_revision is not None and int(grow["revision"]) != int(expected_revision):
                return False
            if verify_attempt is not None:
                v_aid, v_tok = verify_attempt
                vrow = conn.execute(
                    """
                    SELECT goal_revision, status, lease_token, lease_expires_at
                    FROM attempts WHERE attempt_id = ? AND goal_id = ?
                    """,
                    (v_aid, goal_id),
                ).fetchone()
                if (
                    vrow is None
                    or int(vrow["goal_revision"]) != int(grow["revision"])
                    or vrow["status"] != "verifying"
                    or vrow["lease_token"] != v_tok
                    or float(vrow["lease_expires_at"]) <= now
                ):
                    return False
            if expected_review_absent is not None:
                er_aid, er_fp = expected_review_absent
                er_row = conn.execute(
                    "SELECT evidence_review_json FROM attempts WHERE attempt_id = ? AND goal_id = ?",
                    (er_aid, goal_id),
                ).fetchone()
                if er_row is not None and er_row["evidence_review_json"]:
                    try:
                        er_obj = json.loads(er_row["evidence_review_json"])
                        if (
                            isinstance(er_obj, dict)
                            and er_obj.get("receipt_fingerprint") == er_fp
                            and er_obj.get("status") in ("approve", "reject")
                        ):
                            return False
                    except ValueError:
                        pass
            res_row = conn.execute(
                "SELECT note FROM budget_ledger WHERE entry_id = ? AND goal_id = ? AND attempt_id IS NULL AND entry_type = 'reserve' LIMIT 1",
                (reservation_id, goal_id),
            ).fetchone()
            if res_row is None:
                return False
            rel_row = conn.execute(
                "SELECT 1 FROM budget_ledger WHERE goal_id = ? AND entry_type = 'release' AND note = ? LIMIT 1",
                (goal_id, f"release:{reservation_id}"),
            ).fetchone()
            if rel_row is not None:
                return False
            snap = self._budget_snapshot_in_conn(conn, goal_id, utc_day=day)
            try:
                self._check_reservation(conn, grow, snap, 0.0, dispatching=True, task_id=task_id)
            except ConflictError:
                return False
            if mark_dispatched:
                cur_note = str(res_row["note"] or "")
                if cur_note.endswith(":pre_dispatch"):
                    conn.execute(
                        "UPDATE budget_ledger SET note = ? WHERE entry_id = ?",
                        (cur_note[: -len(":pre_dispatch")], reservation_id),
                    )
            return True

    def reserve_auxiliary_budget(
        self,
        *,
        goal_id: str,
        provider: str,
        model: str,
        estimated_max_usd: float,
        note: str = "auxiliary",
        expected_revision: int | None = None,
        max_replans: int | None = None,
        known_task_ids: set[str] | None = None,
        require_dispatch_mark: bool = False,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Transactionally reserve budget (and single-flight lock) for non-attempt model spend."""
        if not math.isfinite(estimated_max_usd) or estimated_max_usd < 0:
            raise ValueError("estimated_max_usd must be finite and >= 0")
        eid = f"led-{uuid.uuid4().hex[:10]}"
        with self._tx() as conn:
            now = _utc_now()
            day = _utc_day(now)
            grow = conn.execute(
                "SELECT * FROM goals WHERE goal_id = ?", (goal_id,)
            ).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            if grow["phase"] != "active":
                raise ConflictError(f"goal {goal_id} is not active ({grow['phase']})")
            if expected_revision is not None and int(grow["revision"]) != int(expected_revision):
                raise ConflictError(
                    f"goal revision conflict for {goal_id} (expected={expected_revision}, actual={grow['revision']})"
                )
            if max_replans is not None:
                cnt_ev = self._count_replan_slots_in_conn(conn, goal_id)
                if cnt_ev >= int(max_replans):
                    raise ConflictError(f"max_replans={max_replans} exceeded for {goal_id}")
            if known_task_ids is not None:
                cur_rows = conn.execute(
                    "SELECT task_id, status, depends_on_json FROM tasks WHERE goal_id = ? AND status != 'obsolete'",
                    (goal_id,),
                ).fetchall()
                smap = {r["task_id"]: r["status"] for r in cur_rows}
                for r in cur_rows:
                    if r["status"] == "in_progress":
                        raise ConflictError(f"in-progress task blocks replan reserve: {r['task_id']}")
                    if r["task_id"] not in known_task_ids:
                        raise ConflictError(f"new task added before replan reserve: {r['task_id']}")
                    if r["status"] == "pending":
                        deps = json.loads(r["depends_on_json"])
                        if all(smap.get(d) == "verified" for d in deps):
                            raise ConflictError(f"ready task exists before replan reserve: {r['task_id']}")
            if self._has_open_auxiliary_reservation_in_conn(conn, goal_id):
                raise ConflictError(f"auxiliary reservation already in flight for {goal_id}")
            snap = self._budget_snapshot_in_conn(conn, goal_id, day)
            self._check_reservation(conn, grow, snap, estimated_max_usd, task_id=task_id)
            # Always insert reserve row (even when estimated_max_usd == 0.0 for local Ollama)
            # so concurrent replanners and pause guards see the active reservation atomically.
            stored_note = f"{note}:pre_dispatch" if require_dispatch_mark else note
            conn.execute(
                """
                INSERT INTO budget_ledger (
                    entry_id, goal_id, attempt_id, utc_day, entry_type,
                    amount_usd, provider, model, note, created_at
                ) VALUES (?, ?, NULL, ?, 'reserve', ?, ?, ?, ?, ?)
                """,
                (eid, goal_id, day, float(estimated_max_usd), provider, model, stored_note, now),
            )
        return {"reservation_id": eid, "utc_day": day, "reserved_usd": float(estimated_max_usd), "created_at": now}

    def settle_auxiliary_budget(
        self,
        *,
        goal_id: str,
        provider: str,
        model: str,
        reserved_usd: float,
        reserve_utc_day: str,
        actual_usd: float | None,
        reservation_id: str,
        note: str = "auxiliary",
        budget_violation: bool = False,
        evidence_review_record: tuple[str, dict[str, Any]] | None = None,
        oracle_receipt_record: tuple[str, dict[str, Any]] | None = None,
        verify_attempt: tuple[str, str] | None = None,
        usage_source: str | None = None,
    ) -> bool:
        """Idempotently release auxiliary reservation and settle spend; fence verdict writes by live verify lease.

        Returns ``True`` when no review verdict write was requested or when the caller held valid
        lease authority and wrote ``evidence_review_record``; returns ``False`` if the reservation
        was already reclaimed or the verification lease expired/rotated while the request was in flight.
        """
        if not reservation_id:
            raise ValueError("reservation_id is required to settle auxiliary budget idempotently")
        has_valid_reserved = (
            not isinstance(reserved_usd, bool)
            and isinstance(reserved_usd, (int, float))
            and math.isfinite(float(reserved_usd))
            and float(reserved_usd) >= 0
        )
        has_valid_amount = (
            actual_usd is not None
            and not isinstance(actual_usd, bool)
            and isinstance(actual_usd, (int, float))
            and math.isfinite(float(actual_usd))
            and float(actual_usd) >= 0
        )
        is_incomplete_usage = _is_explicit_invalid_or_reserved_usage(usage_source, actual_usd=actual_usd)
        actual_measured = has_valid_amount and not is_incomplete_usage
        caller_reserved = float(reserved_usd) if has_valid_reserved else 0.0
        tag_suffix = "measured" if actual_measured else "estimated"
        base_note = str(note or "")
        for sfx in (":measured", ":estimated"):
            if base_note.endswith(sfx):
                base_note = base_note[: -len(sfx)]
                break
        if base_note in ("measured", "estimated"):
            base_note = ""
        res_marker = f"res={reservation_id}"
        release_tag = f"release:{reservation_id}"
        with self._tx() as conn:
            now = _utc_now()
            aux_gbp = conn.execute("SELECT budget_policy FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            aux_is_observe = bool(aux_gbp and aux_gbp["budget_policy"] == "observe")
            res_row = conn.execute(
                "SELECT amount_usd, utc_day, note FROM budget_ledger WHERE goal_id = ? AND attempt_id IS NULL AND entry_id = ? AND entry_type = 'reserve' LIMIT 1",
                (goal_id, reservation_id),
            ).fetchone()
            if res_row is None:
                return False
            res_note_str = str(res_row["note"] or "")
            res_base_note = (
                res_note_str[: -len(":pre_dispatch")]
                if res_note_str.endswith(":pre_dispatch")
                else res_note_str
            )
            wants_verdict_write = evidence_review_record is not None or oracle_receipt_record is not None
            verdict_aids = {
                str(rec[0]) for rec in (evidence_review_record, oracle_receipt_record) if rec is not None
            }
            verdict_note_owned = (
                True
                if not wants_verdict_write
                else (len(verdict_aids) == 1 and res_base_note == f"evidence_review:{next(iter(verdict_aids))}")
            )
            if res_base_note.startswith("evidence_review:"):
                eff_base_note = res_base_note
            elif "evidence_review:" in base_note:
                eff_base_note = res_base_note
            else:
                eff_base_note = base_note
            if eff_base_note == res_marker or eff_base_note.endswith(f":{res_marker}"):
                settle_note = f"{eff_base_note}:{tag_suffix}"
            elif eff_base_note:
                settle_note = f"{eff_base_note}:{res_marker}:{tag_suffix}"
            else:
                settle_note = f"{res_marker}:{tag_suffix}"
            already = conn.execute(
                "SELECT 1 FROM budget_ledger WHERE goal_id = ? AND attempt_id IS NULL AND entry_type = 'release' AND note = ? LIMIT 1",
                (goal_id, release_tag),
            ).fetchone()
            auth_reserved = float(res_row["amount_usd"])
            auth_day = str(res_row["utc_day"])
            settled = (
                float(actual_usd)
                if actual_measured
                else max(float(actual_usd) if has_valid_amount else 0.0, auth_reserved, caller_reserved)
            )
            if already is not None:
                # ONLY record reconcile_delta if this reservation was TTL-reclaimed (not ordinarily settled)
                reclaimed_row = conn.execute(
                    "SELECT 1 FROM budget_ledger WHERE goal_id = ? AND attempt_id IS NULL AND entry_type = 'settle' AND note = ? LIMIT 1",
                    (goal_id, f"reclaimed:{reservation_id}"),
                ).fetchone()
                aux_delta_added = False
                if (
                    reclaimed_row is not None
                    and settled > auth_reserved + 1e-9
                ):
                    delta_base = f"reconcile_delta:{reservation_id}"
                    prior_delta = conn.execute(
                        "SELECT TOTAL(amount_usd) FROM budget_ledger WHERE goal_id = ? AND attempt_id IS NULL AND entry_type = 'settle' AND (note = ? OR note = ? OR note = ?)",
                        (goal_id, delta_base, f"{delta_base}:measured", f"{delta_base}:estimated"),
                    ).fetchone()[0]
                    outstanding = settled - auth_reserved - prior_delta
                    if outstanding > continuity.EPS:
                        aux_delta_added = True
                        delta_tag = f"{delta_base}:estimated" if is_incomplete_usage else f"{delta_base}:measured"
                        conn.execute(
                            """
                            INSERT INTO budget_ledger (
                                entry_id, goal_id, attempt_id, utc_day, entry_type,
                                amount_usd, provider, model, note, created_at
                            ) VALUES (?, ?, NULL, ?, 'settle', ?, ?, ?, ?, ?)
                            """,
                            (
                                f"led-{uuid.uuid4().hex[:10]}",
                                goal_id,
                                _utc_day(now),
                                outstanding,
                                provider,
                                model,
                                delta_tag,
                                now,
                            ),
                        )
                if budget_violation and not aux_is_observe:
                    self._record_budget_violation_approval_in_conn(
                        conn,
                        goal_id=goal_id,
                        source_key=f"res:{reservation_id}",
                        blocked_message=f"Auxiliary replan budget violation ({settled:.6f} USD)",
                        title=f"Replanner budget violation ({settled:.6f} USD) — review or approve",
                        details={"reservation_id": reservation_id, "settled_usd": settled},
                        now=now,
                    )
                if aux_delta_added:
                    self._pause_if_budget_exhausted_in_conn(conn, goal_id, now)
                # Never mutate evidence_review_json or oracle_receipt_json on a late/reclaimed settlement!
                return evidence_review_record is None and oracle_receipt_record is None
            conn.execute(
                """
                INSERT INTO budget_ledger (
                    entry_id, goal_id, attempt_id, utc_day, entry_type,
                    amount_usd, provider, model, note, created_at
                ) VALUES (?, ?, NULL, ?, 'release', ?, ?, ?, ?, ?)
                """,
                (
                    f"led-{uuid.uuid4().hex[:10]}",
                    goal_id,
                    auth_day,
                    -auth_reserved,
                    provider,
                    model,
                    release_tag,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO budget_ledger (
                    entry_id, goal_id, attempt_id, utc_day, entry_type,
                    amount_usd, provider, model, note, created_at
                ) VALUES (?, ?, NULL, ?, 'settle', ?, ?, ?, ?, ?)
                """,
                (
                    f"led-{uuid.uuid4().hex[:10]}",
                    goal_id,
                    _utc_day(now),
                    settled,
                    provider,
                    model,
                    settle_note,
                    now,
                ),
            )
            lease_authorized = not wants_verdict_write
            if wants_verdict_write and verify_attempt is not None and verdict_note_owned:
                v_aid, v_tok = verify_attempt
                target_ids_match = (
                    bool(v_tok)
                    and (evidence_review_record is None or evidence_review_record[0] == v_aid)
                    and (oracle_receipt_record is None or oracle_receipt_record[0] == v_aid)
                )
                if target_ids_match:
                    arow = conn.execute(
                        """
                        SELECT 1 FROM attempts
                        WHERE attempt_id = ? AND goal_id = ? AND status = 'verifying'
                          AND lease_token = ? AND lease_expires_at > ?
                        LIMIT 1
                        """,
                        (v_aid, goal_id, v_tok, now),
                    ).fetchone()
                    lease_authorized = arow is not None

            verdict_applied = not wants_verdict_write
            if lease_authorized and evidence_review_record is not None:
                er_aid, er_payload = evidence_review_record
                cur_er = conn.execute(
                    """
                    UPDATE attempts
                    SET evidence_review_json = ?, review_groups_json = ?, updated_at = ?
                    WHERE attempt_id = ? AND goal_id = ? AND status = 'verifying'
                      AND EXISTS (SELECT 1 FROM goals g WHERE g.goal_id = attempts.goal_id
                                  AND g.phase = 'active' AND g.revision = attempts.goal_revision)
                    """,
                    (json.dumps(er_payload, ensure_ascii=True),
                     json.dumps(er_payload.get("groups", {}), ensure_ascii=True), now, er_aid, goal_id),
                )
                verdict_applied = cur_er.rowcount == 1
            if lease_authorized and oracle_receipt_record is not None:
                or_aid, or_payload = oracle_receipt_record
                cur_or = conn.execute(
                    """
                    UPDATE attempts
                    SET status = 'verifying', oracle_receipt_json = ?, updated_at = ?
                    WHERE attempt_id = ? AND goal_id = ?
                      AND status = 'verifying' AND oracle_receipt_json IS NULL
                    """,
                    (json.dumps(or_payload, ensure_ascii=True), now, or_aid, goal_id),
                )
                if evidence_review_record is None:
                    verdict_applied = cur_or.rowcount == 1
            if budget_violation and not aux_is_observe:
                self._record_budget_violation_approval_in_conn(
                    conn,
                    goal_id=goal_id,
                    source_key=f"res:{reservation_id}",
                    blocked_message=f"Auxiliary replan budget violation ({settled:.6f} USD)",
                    title=f"Replanner budget violation ({settled:.6f} USD) — review or approve",
                    details={"reservation_id": reservation_id, "settled_usd": settled},
                    now=now,
                )
            self._pause_if_budget_exhausted_in_conn(conn, goal_id, now)
            return verdict_applied and lease_authorized

    def reclaim_expired_auxiliary_reservations(
        self, goal_id: str, *, ttl_sec: float = 600.0, now_ts: float | None = None
    ) -> int:
        """Reclaim orphaned auxiliary reservations (attempt_id IS NULL) left behind by a crashed replanner."""
        now = now_ts if now_ts is not None else _utc_now()
        cutoff = now - float(ttl_sec)
        reclaimed = 0
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT entry_id, utc_day, amount_usd, provider, model, note
                FROM budget_ledger
                WHERE goal_id = ? AND attempt_id IS NULL AND entry_type = 'reserve' AND created_at <= ?
                """,
                (goal_id, cutoff),
            ).fetchall()
            for r in rows:
                rel_tag = f"release:{r['entry_id']}"
                existing = conn.execute(
                    "SELECT 1 FROM budget_ledger WHERE goal_id = ? AND entry_type = 'release' AND note = ? LIMIT 1",
                    (goal_id, rel_tag),
                ).fetchone()
                if existing is not None:
                    continue
                amt = float(r["amount_usd"])
                conn.execute(
                    """
                    INSERT INTO budget_ledger (
                        entry_id, goal_id, attempt_id, utc_day, entry_type,
                        amount_usd, provider, model, note, created_at
                    ) VALUES (?, ?, NULL, ?, 'release', ?, ?, ?, ?, ?)
                    """,
                    (
                        f"led-{uuid.uuid4().hex[:10]}",
                        goal_id,
                        r["utc_day"],
                        -amt,
                        r["provider"],
                        r["model"],
                        rel_tag,
                        now,
                    ),
                )
                was_undispatched = str(r["note"] or "").endswith(":pre_dispatch")
                if not was_undispatched:
                    conn.execute(
                        """
                        INSERT INTO budget_ledger (
                            entry_id, goal_id, attempt_id, utc_day, entry_type,
                            amount_usd, provider, model, note, created_at
                        ) VALUES (?, ?, NULL, ?, 'settle', ?, ?, ?, ?, ?)
                        """,
                        (
                            f"led-{uuid.uuid4().hex[:10]}",
                            goal_id,
                            _utc_day(now),
                            amt,
                            r["provider"],
                            r["model"],
                            f"reclaimed:{r['entry_id']}",
                            now,
                        ),
                    )
                if not was_undispatched and str(r["note"] or "").startswith("autonomous_replan"):
                    self._append_event(
                        conn,
                        goal_id,
                        "goal.replan_reclaimed",
                        {"reservation_id": r["entry_id"], "amount_usd": amt},
                    )
                reclaimed += 1
            if reclaimed > 0:
                self._pause_if_budget_exhausted_in_conn(conn, goal_id, now)
        return reclaimed

    # ------------------------------------------------------------------
    # Human approvals
    # ------------------------------------------------------------------

    def request_human_approval(
        self,
        *,
        goal_id: str,
        kind: str,
        title: str,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        aid = f"apr-{uuid.uuid4().hex[:8]}"
        now = _utc_now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO human_approvals (
                    approval_id, goal_id, kind, title, details_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (aid, goal_id, kind, title, json.dumps(details or {}, ensure_ascii=False), now),
            )
            self._append_event(
                conn, goal_id, "approval.requested", {"approval_id": aid, "kind": kind, "title": title}
            )
        return self.get_approval(aid)

    def get_approval(self, approval_id: str) -> dict[str, Any]:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM human_approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"approval not found: {approval_id}")
            d = dict(row)
            d["details"] = json.loads(d.pop("details_json"))
            return d

    def list_approvals(self, goal_id: str, status: str | None = None) -> list[dict[str, Any]]:
        with self._ro() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM human_approvals WHERE goal_id = ? AND status = ? ORDER BY created_at DESC",
                    (goal_id, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM human_approvals WHERE goal_id = ? ORDER BY created_at DESC",
                    (goal_id,),
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["details"] = json.loads(d.pop("details_json"))
                out.append(d)
            return out

    def record_promote_intent(self, attempt_id: str, old_sha: str) -> str:
        """Persist pre-CAS goal_branch SHA atomically and return the authoritative stored SHA."""
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE attempts SET promote_old_sha = ?, updated_at = ?
                WHERE attempt_id = ? AND promote_old_sha IS NULL
                """,
                (old_sha, _utc_now(), attempt_id),
            )
            row = conn.execute(
                "SELECT promote_old_sha FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            return str(row["promote_old_sha"]) if (row and row["promote_old_sha"]) else old_sha

    def clear_promote_intent(self, attempt_id: str, *, allow_verifying: bool = False) -> None:
        with self._tx() as conn:
            if allow_verifying:
                conn.execute(
                    "UPDATE attempts SET promote_old_sha = NULL, updated_at = ? WHERE attempt_id = ? AND status IN ('verified', 'verifying')",
                    (_utc_now(), attempt_id),
                )
            else:
                conn.execute(
                    "UPDATE attempts SET promote_old_sha = NULL, updated_at = ? WHERE attempt_id = ? AND status = 'verified'",
                    (_utc_now(), attempt_id),
                )

    @staticmethod
    def _pending_approval(conn: sqlite3.Connection, goal_id: str, *, task_id: str | None = None) -> bool:
        rows = conn.execute(
            "SELECT details_json FROM human_approvals WHERE goal_id=? AND status='pending'",
            (goal_id,),
        ).fetchall()
        for r in rows:
            if task_id is None:
                return True
            try:
                det = json.loads(r["details_json"] or "{}")
            except Exception:
                det = {}
            if isinstance(det, dict) and det.get("scope") == "task" and det.get("task_id"):
                if str(det["task_id"]) == str(task_id):
                    return True
            else:
                return True
        return False

    def _check_reservation(
        self, conn: sqlite3.Connection, goal: sqlite3.Row, snap: BudgetSnapshot,
        required: float, *, dispatching: bool = False, task_id: str | None = None,
    ) -> None:
        if goal["wait_kind"] or self._pending_approval(conn, goal["goal_id"], task_id=task_id):
            raise ConflictError("goal is waiting for a budget recheck or approval")
        if goal["budget_policy"] == "observe":
            return
        reason = continuity.classify(snap, required)
        if reason != "available":
            exc = ConflictError if dispatching else BudgetExceededError
            raise exc(f"{reason}: available={snap.dispatchable_usd:.6f}, needed={required:.6f}")

    def _inflight_budget(
        self, conn: sqlite3.Connection, goal_id: str, *, reviewing: str = "",
    ) -> bool:
        # A reviewer is allowed to wait with its own already-paid candidate.
        return self._has_open_auxiliary_reservation_in_conn(conn, goal_id) or bool(
            conn.execute(
                """SELECT 1 FROM attempts WHERE goal_id=? AND attempt_id!=?
                   AND status IN ('reserved','running','committed','verifying') LIMIT 1""",
                (goal_id, reviewing),
            ).fetchone()
        )

    def _request_budget(
        self, conn: sqlite3.Connection, goal: sqlite3.Row, now: float,
        code: str, required: float, action_key: str,
    ) -> None:
        gid = goal["goal_id"]
        message = {
            "single_call_exceeds_day": "One call exceeds the entire daily allowance",
            "total_budget_insufficient": "Remaining total allowance cannot cover this call",
            "budget_cap_exceeded": "Actual spend exceeded the authorized budget",
        }[code]
        conn.execute(
            """UPDATE goals SET phase='paused_budget', blocked_code=?, blocked_message=?,
               revision=revision+1, updated_at=? WHERE goal_id=?""",
            (code, message, now, gid),
        )
        if not self._pending_approval(conn, gid):
            aid = f"apr-{uuid.uuid4().hex[:8]}"
            details = {"reason": code, "needed_usd": required, "action_key": action_key}
            conn.execute(
                """INSERT INTO human_approvals
                   (approval_id, goal_id, kind, title, details_json, status, created_at)
                   VALUES (?, ?, 'budget_increase', ?, ?, 'pending', ?)""",
                (aid, gid, message, json.dumps(details), now),
            )
            self._append_event(conn, gid, "goal.paused_with_approval", {
                "phase": "paused_budget", "approval_id": aid, **details,
            })

    def handle_budget_block(
        self, *, goal_id: str, expected_revision: int,
        estimated_needed_usd: float, action_key: str,
        verify_attempt: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """Recheck under a write lock after a failed reservation. Never reuse stale balances."""
        result = {"ok": True, "goal_id": goal_id}
        with self._tx() as conn:
            now = _utc_now()
            goal = conn.execute("SELECT * FROM goals WHERE goal_id=?", (goal_id,)).fetchone()
            if (not goal or goal["revision"] != expected_revision or goal["phase"] != "active"
                    or goal["blocked_code"] or goal["wait_id"] or self._pending_approval(conn, goal_id)):
                return {**result, "action": "conflict", "reason": "goal_changed"}
            aid = ""
            if verify_attempt:
                aid, token = verify_attempt
                owned = conn.execute(
                    """SELECT 1 FROM attempts WHERE attempt_id=? AND goal_id=? AND goal_revision=?
                       AND status='verifying' AND lease_token=? AND lease_expires_at>?""",
                    (aid, goal_id, expected_revision, token, now),
                ).fetchone()
                if not owned:
                    return {**result, "action": "conflict", "reason": "review_lease_lost"}
            snap = self._budget_snapshot_in_conn(conn, goal_id, _utc_day(now))
            if goal["budget_policy"] == "observe":
                return {**result, "action": "observe_noop", "reason": "budget_policy_observe"}
            code = continuity.classify(snap, estimated_needed_usd)
            if code == "available":
                return {**result, "action": "conflict", "reason": "budget_changed"}
            if code == "inflight" or self._inflight_budget(conn, goal_id, reviewing=aid):
                return {**result, "action": "budget_waiting_inflight", "reason": "inflight_active"}
            if code != "daily":
                self._request_budget(conn, goal, now, code, estimated_needed_usd, action_key)
                return {**result, "action": "paused_budget", "reason": code}
            wake_at = (math.floor(now / 86400) + 1) * 86400
            wait_id = uuid.uuid4().hex
            conn.execute(
                """UPDATE goals SET wait_kind='daily', wait_id=?, wait_revision=revision,
                   wake_at=?, wait_required_usd=?, wait_action_key=?, updated_at=?
                   WHERE goal_id=?""",
                (wait_id, wake_at, estimated_needed_usd, action_key, now, goal_id),
            )
            self._append_event(conn, goal_id, "goal.daily_wait", {
                "wait_id": wait_id, "action_key": action_key, "wake_at": wake_at,
                "required_usd": estimated_needed_usd, "revision": expected_revision,
            })
            return {**result, "action": "daily_wait", "wake_at": wake_at, "action_key": action_key}

    def wake_daily(self, goal_id: str, wait_id: str) -> bool:
        """Consume a due wait once. The caller must still reserve at current rates."""
        with self._tx() as conn:
            now = _utc_now()
            goal = conn.execute(
                """SELECT * FROM goals WHERE goal_id=? AND wait_kind='daily' AND wait_id=?
                   AND phase='active' AND blocked_code IS NULL AND revision=wait_revision
                   AND wake_at<=?""",
                (goal_id, wait_id, now),
            ).fetchone()
            if goal is None or self._pending_approval(conn, goal_id):
                return False
            snap = self._budget_snapshot_in_conn(conn, goal_id, _utc_day(now))
            code = "available" if goal["budget_policy"] == "observe" else continuity.classify(snap, goal["wait_required_usd"])
            if code == "inflight" or self._has_open_auxiliary_reservation_in_conn(conn, goal_id):
                return False
            if code not in ("available", "daily"):
                self._request_budget(conn, goal, now, code, goal["wait_required_usd"], goal["wait_action_key"])
                return False
            # Re-enter normal routing with no cached reservation. If intervening
            # charges exhausted another day, the new estimate can wait again.
            conn.execute(
                f"UPDATE goals SET {continuity.CLEAR_WAIT}, updated_at=? WHERE goal_id=? AND wait_id=?",
                (now, goal_id, wait_id),
            )
            self._append_event(conn, goal_id, "goal.daily_rechecked", {
                "wait_id": wait_id, "reason": code, "action_key": goal["wait_action_key"],
            })
            return True

    def pause_with_approval(
        self,
        *,
        goal_id: str,
        expected_revision: int,
        phase: str,
        blocked_code: str,
        blocked_message: str,
        approval_kind: str,
        approval_title: str,
        details: dict[str, Any] | None = None,
        require_no_ready_tasks: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Atomically pause/escalate a goal AND create its pending human approval item."""
        if phase not in ("paused", "paused_budget", "needs_human", "blocked"):
            raise ValueError(f"invalid goal phase: {phase}")
        aid = f"apr-{uuid.uuid4().hex[:8]}"
        with self._tx() as conn:
            now = _utc_now()
            if require_no_ready_tasks:
                if self._has_open_auxiliary_reservation_in_conn(conn, goal_id):
                    raise ConflictError(f"open auxiliary replan reservation blocks pause for {goal_id}")
                trows = conn.execute(
                    "SELECT task_id, status, depends_on_json FROM tasks WHERE goal_id = ? AND status != 'obsolete'",
                    (goal_id,),
                ).fetchall()
                smap = {r["task_id"]: r["status"] for r in trows}
                for r in trows:
                    if r["status"] == "in_progress":
                        raise ConflictError(f"in-progress task blocks pause for {goal_id}")
                    if r["status"] == "pending":
                        deps = json.loads(r["depends_on_json"])
                        if all(smap.get(d) == "verified" for d in deps):
                            raise ConflictError(f"ready task exists; refusing to pause {goal_id}")
            cur = conn.execute(
                """
                UPDATE goals
                SET phase = ?, blocked_code = ?, blocked_message = ?,
                    revision = revision + 1, updated_at = ?
                WHERE goal_id = ? AND revision = ? AND phase NOT IN ('verified','aborted')
                """,
                (phase, blocked_code, blocked_message, now, goal_id, expected_revision),
            )
            if cur.rowcount == 0:
                raise ConflictError(f"goal revision conflict for {goal_id}")
            conn.execute(
                """
                INSERT INTO human_approvals (
                    approval_id, goal_id, kind, title, details_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (aid, goal_id, approval_kind, approval_title, json.dumps(details or {}, ensure_ascii=False), now),
            )
            self._append_event(
                conn,
                goal_id,
                "goal.paused_with_approval",
                {"phase": phase, "blocked_code": blocked_code, "approval_id": aid},
            )
        return self.get_goal(goal_id), self.get_approval(aid)

    def decide_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        note: str = "",
        resume_goal: bool = False,
        add_total_budget_usd: float = 0.0,
        add_daily_budget_usd: float = 0.0,
        add_max_rounds: int = 0,
        retry_failed_tasks: bool = False,
        switch_generator: str | None = None,
        expected_revision: int | None = None,
        idempotency_key: str | None = None,
        command_digest: str | None = None,
    ) -> dict[str, Any]:
        if decision not in ("approved", "rejected"):
            raise ValueError("decision must be 'approved' or 'rejected'")
        if switch_generator is not None and not isinstance(switch_generator, str):
            raise ValueError("switch_generator must be a string")
        clean_switch_gen = (
            switch_generator.strip()
            if isinstance(switch_generator, str) and switch_generator.strip()
            else None
        )
        if clean_switch_gen is not None and decision != "approved":
            raise ValueError("switch_generator requires decision='approved'")
        if not (math.isfinite(add_total_budget_usd) and math.isfinite(add_daily_budget_usd)):
            raise ValueError("budget increments must be finite")
        if add_total_budget_usd < 0 or add_daily_budget_usd < 0:
            raise ValueError("budget increments must be >= 0")
        if int(add_max_rounds) < 0:
            raise ValueError("add_max_rounds must be >= 0")
        clean_idem = (
            idempotency_key.strip()
            if isinstance(idempotency_key, str) and idempotency_key.strip()
            else None
        )
        clean_digest = (
            command_digest.strip()
            if isinstance(command_digest, str) and command_digest.strip()
            else None
        )
        if clean_idem is not None and clean_digest is None:
            # Canonical fallback digest so idempotent replays with altered decision/budget/switch_generator always fail closed.
            _canon_payload = json.dumps(
                {
                    "approval_id": approval_id,
                    "decision": decision,
                    "note": note,
                    "resume_goal": bool(resume_goal),
                    "add_total_budget_usd": round(float(add_total_budget_usd), 6),
                    "add_daily_budget_usd": round(float(add_daily_budget_usd), 6),
                    "add_max_rounds": int(add_max_rounds),
                    "retry_failed_tasks": bool(retry_failed_tasks),
                    "switch_generator": clean_switch_gen,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
            clean_digest = hashlib.sha256(_canon_payload).hexdigest()

        # Preflight worker switch OUTSIDE the SQLite write lock (matches host.set_worker:
        # enforces cross-vendor orthogonality, handoff contract requirement, and CLI readiness).
        preflight_worker_routing: dict[str, Any] | None = None
        if clean_switch_gen is not None:
            pre_goal_dict: dict[str, Any] | None = None
            with self._ro() as ro_conn:
                pre_apr = ro_conn.execute(
                    "SELECT goal_id, status FROM human_approvals WHERE approval_id = ?",
                    (approval_id,),
                ).fetchone()
                if pre_apr is not None and pre_apr["status"] == "pending":
                    pre_goal = ro_conn.execute(
                        "SELECT * FROM goals WHERE goal_id = ?",
                        (pre_apr["goal_id"],),
                    ).fetchone()
                    if pre_goal is not None:
                        pre_goal_dict = dict(pre_goal)
            if pre_goal_dict is not None:
                from . import host as _host
                from . import router as _router

                profiles = _router.load_goal_profiles(pre_goal_dict["repo_root"])
                contract_obj = json.loads(pre_goal_dict["contract_json"]) if pre_goal_dict["contract_json"] else {}
                try:
                    roles, readiness = _host.routing(
                        clean_switch_gen,
                        pre_goal_dict["verifier_profile"],
                        pre_goal_dict["planner_profile"],
                        pre_goal_dict["verifier_review_mode"],
                        pre_goal_dict["budget_policy"],
                        profiles,
                        execution_runtime=pre_goal_dict["execution_runtime"] or "local",
                        coverage_mode=str(contract_obj.get("coverage_mode") or "strict_v2"),
                    )
                except _router.RouterError as exc:
                    raise ValueError(str(exc)) from exc
                if readiness["worker"]["adapter"] == "handoff" and not contract_obj:
                    raise ValueError("ZCode requires an OpenSpec goal")
                for role_name, role_st in readiness.items():
                    if not role_st["ready"]:
                        raise ConflictError(f"{role_name}: {role_st['detail']}")
                preflight_worker_routing = {
                    "verifier_profile": str(pre_goal_dict["verifier_profile"]),
                    "planner_profile": pre_goal_dict["planner_profile"],
                    "verifier_review_mode": str(pre_goal_dict["verifier_review_mode"]),
                    "budget_policy": str(pre_goal_dict["budget_policy"]),
                    "execution_runtime": str(pre_goal_dict["execution_runtime"] or "local"),
                    "worker": roles["worker"],
                }

        now = _utc_now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM human_approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"approval not found: {approval_id}")
            if row["status"] != "pending":
                if (
                    clean_idem is not None
                    and row["decision_idempotency_key"] == clean_idem
                    and row["status"] == decision
                ):
                    if clean_digest is not None:
                        recorded_digest = self._find_decision_digest_in_conn(
                            conn,
                            row["goal_id"],
                            clean_idem,
                            approval_id=approval_id,
                        )
                        if not recorded_digest or not hmac.compare_digest(recorded_digest, clean_digest):
                            raise ConflictError("idempotency_command_conflict")
                    out = dict(row)
                    out["details"] = json.loads(out.pop("details_json"))
                    out["idempotent_replay"] = True
                    return out
                raise ConflictError(f"approval {approval_id} already decided ({row['status']})")
            orig_goal_row = conn.execute(
                "SELECT * FROM goals WHERE goal_id = ?", (row["goal_id"],)
            ).fetchone()
            if expected_revision is not None:
                if orig_goal_row is None or int(orig_goal_row["revision"]) != int(expected_revision):
                    raise ConflictError("stale approval revision")
            switched_worker_info: dict[str, Any] | None = None
            if clean_switch_gen is not None and orig_goal_row is not None:
                if orig_goal_row["phase"] in ("verified", "aborted"):
                    raise ConflictError("cannot switch generator on a closed goal")
                if preflight_worker_routing is None or (
                    preflight_worker_routing["verifier_profile"] != str(orig_goal_row["verifier_profile"])
                    or preflight_worker_routing["planner_profile"] != orig_goal_row["planner_profile"]
                    or preflight_worker_routing["verifier_review_mode"] != str(orig_goal_row["verifier_review_mode"])
                    or preflight_worker_routing["budget_policy"] != str(orig_goal_row["budget_policy"])
                    or preflight_worker_routing["execution_runtime"] != str(orig_goal_row["execution_runtime"] or "local")
                ):
                    raise ConflictError("goal routing configuration changed during approval preflight")
                if conn.execute(
                    """SELECT 1 FROM attempts WHERE goal_id=? AND
                         (status IN ('reserved','running','committed','verifying') OR promote_old_sha IS NOT NULL)""",
                    (row["goal_id"],),
                ).fetchone() or self._has_open_auxiliary_reservation_in_conn(conn, row["goal_id"]):
                    raise ConflictError("cannot switch generator while goal has pending work or unsettled charges")
                worker_meta = preflight_worker_routing["worker"]
                snap_sw = self._budget_snapshot_in_conn(conn, row["goal_id"], utc_day=_utc_day(now))
                worker_res_usd = float(worker_meta.get("reservation_usd") or 0.0)
                if orig_goal_row["budget_policy"] != "observe":
                    eff_total_rem = max(0.0, (snap_sw.total_budget_usd + float(add_total_budget_usd)) - snap_sw.total_committed_usd)
                    eff_daily_rem = max(0.0, (snap_sw.daily_budget_usd + float(add_daily_budget_usd)) - snap_sw.today_committed_usd)
                    eff_disp = min(eff_total_rem, eff_daily_rem)
                    if snap_sw.total_reserved_usd > 0 or worker_res_usd > eff_disp + 1e-9:
                        raise ConflictError("budget does not cover replacement worker")
                switched_worker_info = {
                    "from": str(orig_goal_row["generator_profile"]),
                    "from_fingerprint": str(orig_goal_row["profile_hash"] or ""),
                    "to": str(worker_meta["name"]),
                    "to_fingerprint": str(worker_meta["fingerprint"]),
                    "after": worker_meta,
                }
            if resume_goal and decision == "approved":
                grow = conn.execute(
                    "SELECT phase, rounds_completed, max_rounds FROM goals WHERE goal_id = ?",
                    (row["goal_id"],),
                ).fetchone()
                if grow is not None and grow["phase"] not in ("verified", "aborted"):
                    new_max_rounds = int(grow["max_rounds"]) + int(add_max_rounds)
                    if int(grow["rounds_completed"]) >= new_max_rounds and not policy.final_pending(conn,row["goal_id"]):
                        raise ConflictError(
                            f"cannot resume goal {row['goal_id']} with rounds_completed={grow['rounds_completed']} "
                            f">= max_rounds={new_max_rounds}; pass add_max_rounds > 0"
                        )
                    other_bud = conn.execute(
                        "SELECT 1 FROM human_approvals WHERE goal_id = ? AND kind = 'budget_increase' AND status = 'pending' AND approval_id != ? LIMIT 1",
                        (row["goal_id"], approval_id),
                    ).fetchone()
                    if other_bud is not None:
                        raise ConflictError(
                            f"cannot resume goal {row['goal_id']} while another budget_increase approval is pending"
                        )
                    other_blocker = self._pending_resume_blocker_in_conn(
                        conn, row["goal_id"], exclude_approval_id=approval_id
                    )
                    if other_blocker is not None:
                        baid, bkind = other_blocker
                        raise ConflictError(
                            f"cannot resume goal {row['goal_id']} while pending {bkind} approval ({baid}) is unresolved"
                        )
                    snap_dec = self._budget_snapshot_in_conn(conn, row["goal_id"], utc_day=_utc_day(now))
                    if (
                        orig_goal_row is not None
                        and orig_goal_row["budget_policy"] != "observe"
                        and (
                            snap_dec.total_committed_usd > snap_dec.total_budget_usd + float(add_total_budget_usd) + 1e-9
                            or snap_dec.today_committed_usd > snap_dec.daily_budget_usd + float(add_daily_budget_usd) + 1e-9
                        )
                    ):
                        raise ConflictError(
                            f"cannot resume goal {row['goal_id']} while committed spend still exceeds budget cap"
                        )
            orig_phase_dec = str(orig_goal_row["phase"]) if orig_goal_row is not None else ""
            orig_blocked_dec = str(orig_goal_row["blocked_code"] or "") if orig_goal_row is not None else ""
            orig_rev_dec = int(orig_goal_row["revision"]) if orig_goal_row is not None else 0
            conn.execute(
                """
                UPDATE human_approvals
                SET status = ?, decision_note = ?, decided_at = ?, decision_idempotency_key = ?
                WHERE approval_id = ?
                """,
                (decision, note, now, clean_idem, approval_id),
            )
            if decision == "approved" and switched_worker_info is not None:
                self._append_event(
                    conn,
                    row["goal_id"],
                    "goal.worker_changed",
                    {
                        "approval_id": approval_id,
                        "before": {
                            "name": switched_worker_info["from"],
                            "fingerprint": switched_worker_info["from_fingerprint"],
                        },
                        "after": switched_worker_info["after"],
                    },
                )
            if decision == "approved" and retry_failed_tasks:
                # Reset failed tasks AND any 'needs_human' tasks whose fenced attempt is NOT still
                # waiting on another pending approval (prevents permanent wedge after fenced_unknown approval).
                still_pending_rows = conn.execute(
                    "SELECT details_json FROM human_approvals WHERE goal_id = ? AND status = 'pending'",
                    (row["goal_id"],),
                ).fetchall()
                blocked_task_ids: set[str] = set()
                for prow in still_pending_rows:
                    try:
                        pdet = json.loads(prow["details_json"] or "{}")
                    except json.JSONDecodeError:
                        pdet = {}
                    paid = pdet.get("attempt_id")
                    if paid:
                        at_row = conn.execute(
                            "SELECT task_id FROM attempts WHERE attempt_id = ? AND goal_id = ?",
                            (paid, row["goal_id"]),
                        ).fetchone()
                        if at_row:
                            blocked_task_ids.add(at_row["task_id"])
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'pending', retry_count = 0, owner_attempt_id = NULL,
                        last_error = NULL, revision = revision + 1, updated_at = ?
                    WHERE goal_id = ? AND status = 'failed' AND kind!='final'
                    """,
                    (now, row["goal_id"]),
                )
                nh_rows = conn.execute(
                    "SELECT task_id FROM tasks WHERE goal_id = ? AND status = 'needs_human' AND kind!='final'",
                    (row["goal_id"],),
                ).fetchall()
                for nh in nh_rows:
                    if nh["task_id"] not in blocked_task_ids:
                        conn.execute(
                            """
                            UPDATE tasks
                            SET status = 'pending', retry_count = 0, owner_attempt_id = NULL,
                                last_error = NULL, revision = revision + 1, updated_at = ?
                            WHERE task_id = ?
                            """,
                            (now, nh["task_id"]),
                        )
            # Consolidate all goal mutations (worker switch, budget/rounds top-up, resume) into ONE revision bump!
            if decision == "approved":
                set_clauses: list[str] = []
                params: list[Any] = []
                if switched_worker_info is not None:
                    set_clauses.extend(["generator_profile = ?", "profile_hash = ?"])
                    params.extend([switched_worker_info["to"], switched_worker_info["to_fingerprint"]])
                if add_total_budget_usd > 0 or add_daily_budget_usd > 0 or int(add_max_rounds) > 0:
                    set_clauses.extend([
                        "total_budget_usd = total_budget_usd + ?",
                        "daily_budget_usd = daily_budget_usd + ?",
                        "max_rounds = max_rounds + ?",
                    ])
                    params.extend([float(add_total_budget_usd), float(add_daily_budget_usd), int(add_max_rounds)])
                can_resume_phase = resume_goal and orig_phase_dec not in ("verified", "aborted")
                if can_resume_phase:
                    set_clauses.extend([
                        "phase = 'active'",
                        "blocked_code = NULL",
                        "blocked_message = NULL",
                        "no_progress_streak = 0",
                    ])
                if set_clauses:
                    set_clauses.extend(["revision = revision + 1", "updated_at = ?"])
                    params.append(now)
                    params.append(row["goal_id"])
                    conn.execute(
                        f"UPDATE goals SET {', '.join(set_clauses)} WHERE goal_id = ?",
                        tuple(params),
                    )
            dec_preserves_candidates = orig_phase_dec == "paused_budget" or (
                orig_phase_dec == "needs_human"
                and orig_blocked_dec in ("verifier_review_unavailable", "verifier_review_config_error")
            )
            dec_reset_defer_er = (
                resume_goal
                and orig_phase_dec == "needs_human"
                and orig_blocked_dec in ("verifier_review_unavailable", "verifier_review_config_error")
            )
            if decision == "approved" and dec_preserves_candidates:
                new_rev_row = conn.execute(
                    "SELECT revision FROM goals WHERE goal_id = ?", (row["goal_id"],)
                ).fetchone()
                if new_rev_row is not None:
                    # If resuming now, align to new_rev; if budget-only top-up while paused, align to
                    # new_rev - 1 so a subsequent `goal resume` aligns cleanly to new_rev + 1.
                    target_att_rev = int(new_rev_row["revision"]) if resume_goal else (int(new_rev_row["revision"]) - 1)
                    self._resume_candidates(conn, row["goal_id"], orig_rev_dec, target_att_rev,
                                            dec_reset_defer_er, now)
            dec_ev_payload: dict[str, Any] = {
                "approval_id": approval_id,
                "decision": decision,
                "note": note,
                "add_total_budget_usd": add_total_budget_usd,
                "add_daily_budget_usd": add_daily_budget_usd,
                "add_max_rounds": int(add_max_rounds),
                "retry_failed_tasks": bool(retry_failed_tasks),
            }
            if clean_idem is not None:
                dec_ev_payload["idempotency_key"] = clean_idem
            if clean_digest is not None:
                dec_ev_payload["command_digest"] = clean_digest
            if switched_worker_info is not None:
                dec_ev_payload["switched_generator_from"] = switched_worker_info["from"]
                dec_ev_payload["switched_generator_to"] = switched_worker_info["to"]
            self._append_event(
                conn,
                row["goal_id"],
                "approval.decided",
                dec_ev_payload,
            )
        return self.get_approval(approval_id)

    @staticmethod
    def _find_decision_digest_in_conn(
        conn: sqlite3.Connection,
        goal_id: str,
        idempotency_key: str,
        *,
        approval_id: str | None = None,
    ) -> str | None:
        rows = conn.execute(
            """
            SELECT kind, payload_json FROM events
            WHERE goal_id = ? AND kind IN ('approval.decided', 'goal.phase_changed')
            ORDER BY seq DESC
            """,
            (goal_id,),
        ).fetchall()
        for r in rows:
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("idempotency_key") != idempotency_key:
                continue
            if approval_id is not None and payload.get("approval_id") not in (None, approval_id):
                continue
            dig = payload.get("command_digest")
            if isinstance(dig, str) and dig.strip():
                return dig.strip()
        return None

    def find_decision_idempotency_event(
        self,
        idempotency_key: str,
        *,
        goal_id: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Return durable SQLite event recorded for ``idempotency_key`` across the store."""
        clean = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
        if not clean:
            return None
        with self._ro() as conn:
            if goal_id is not None:
                rows = conn.execute(
                    """
                    SELECT seq, goal_id, kind, payload_json, created_at FROM events
                    WHERE goal_id = ? AND kind IN ('approval.decided', 'goal.phase_changed')
                    ORDER BY seq DESC
                    """,
                    (goal_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT seq, goal_id, kind, payload_json, created_at FROM events
                    WHERE kind IN ('approval.decided', 'goal.phase_changed')
                    ORDER BY seq DESC
                    """
                ).fetchall()
            for r in rows:
                try:
                    payload = json.loads(r["payload_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                if payload.get("idempotency_key") != clean:
                    continue
                if approval_id is not None and payload.get("approval_id") not in (None, approval_id):
                    continue
                return {
                    "seq": int(r["seq"]),
                    "goal_id": str(r["goal_id"]),
                    "kind": str(r["kind"]),
                    "payload": payload,
                    "created_at": float(r["created_at"] or 0.0),
                }
        return None

    def count_events(self, goal_id: str, kind: str) -> int:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM events WHERE goal_id = ? AND kind = ?",
                (goal_id, kind),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def list_events(self, goal_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE goal_id = ? ORDER BY seq DESC LIMIT ?",
                (goal_id, int(limit)),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json"))
                out.append(d)
            return out

    # ── Transactional Notification Outbox (Tier 1 Always-On) ─────────────

    @staticmethod
    def _has_outbox_tables_in_conn(conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notification_outbox'"
        ).fetchone()
        return row is not None

    @staticmethod
    def _ensure_outbox_tables_in_conn(conn: sqlite3.Connection) -> None:
        """Lazily install notification_outbox + ACID triggers + writer-version guards."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notification_outbox (
                outbox_id TEXT PRIMARY KEY,
                dedupe_key TEXT NOT NULL UNIQUE,
                goal_id TEXT NOT NULL,
                approval_id TEXT,
                event_kind TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL,
                lease_token TEXT,
                lease_expires_at REAL,
                last_error TEXT,
                sent_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_outbox_due ON notification_outbox(status, next_attempt_at)"
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_outbox_approval_insert
            AFTER INSERT ON human_approvals
            WHEN NEW.status = 'pending'
            BEGIN
                INSERT OR IGNORE INTO notification_outbox (
                    outbox_id, dedupe_key, goal_id, approval_id, event_kind,
                    payload_json, status, attempts, next_attempt_at,
                    created_at, updated_at
                ) VALUES (
                    'ntf-' || lower(hex(randomblob(6))),
                    'approval:' || NEW.approval_id,
                    NEW.goal_id,
                    NEW.approval_id,
                    'approval.pending',
                    json_object(
                        'goal_id', NEW.goal_id,
                        'approval_id', NEW.approval_id,
                        'kind', NEW.kind,
                        'title', NEW.title
                    ),
                    'pending',
                    0,
                    NEW.created_at,
                    NEW.created_at,
                    NEW.created_at
                );
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_outbox_goal_phase
            AFTER UPDATE OF phase ON goals
            WHEN NEW.phase != OLD.phase
             AND NEW.phase IN ('verified', 'aborted', 'needs_human', 'paused_budget', 'blocked', 'awaiting_coordinator')
            BEGIN
                INSERT OR IGNORE INTO notification_outbox (
                    outbox_id, dedupe_key, goal_id, approval_id, event_kind,
                    payload_json, status, attempts, next_attempt_at,
                    created_at, updated_at
                ) VALUES (
                    'ntf-' || lower(hex(randomblob(6))),
                    'phase:' || NEW.goal_id || ':' || NEW.revision || ':' || NEW.phase,
                    NEW.goal_id,
                    NULL,
                    'goal.' || NEW.phase,
                    json_object(
                        'goal_id', NEW.goal_id,
                        'title', NEW.title,
                        'phase', NEW.phase,
                        'prev_phase', OLD.phase,
                        'revision', NEW.revision,
                        'blocked_code', COALESCE(NEW.blocked_code, '')
                    ),
                    'pending',
                    0,
                    NEW.updated_at,
                    NEW.updated_at,
                    NEW.updated_at
                );
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_outbox_approval_supersede
            AFTER UPDATE OF status ON human_approvals
            WHEN OLD.status = 'pending' AND NEW.status != 'pending'
            BEGIN
                UPDATE notification_outbox
                SET status = 'superseded',
                    lease_token = NULL,
                    lease_expires_at = NULL,
                    updated_at = COALESCE(NEW.decided_at, NEW.created_at)
                WHERE approval_id = NEW.approval_id
                  AND status IN ('pending', 'sending');
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_outbox_goal_phase_supersede
            AFTER UPDATE OF phase ON goals
            WHEN NEW.phase != OLD.phase
             AND NEW.phase IN ('active', 'verified', 'aborted')
            BEGIN
                UPDATE notification_outbox
                SET status = 'superseded',
                    lease_token = NULL,
                    lease_expires_at = NULL,
                    updated_at = NEW.updated_at
                WHERE goal_id = NEW.goal_id
                  AND status IN ('pending', 'sending')
                  AND (
                      event_kind IN ('goal.needs_human', 'goal.paused_budget', 'goal.blocked', 'goal.awaiting_coordinator')
                      OR (NEW.phase IN ('verified', 'aborted') AND event_kind = 'approval.pending')
                  );
            END
            """
        )
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version == policy.WRITER_VERSION:
            check = _legacy.SQL_WRITER_FN
            tbl = "notification_outbox"
            for op in ("INSERT", "UPDATE", "DELETE"):
                trig_name = f"writer{version}_{tbl}_{op}"
                existing = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                    (trig_name,),
                ).fetchone()
                if existing and existing["sql"] and check not in existing["sql"]:
                    conn.execute(f"DROP TRIGGER IF EXISTS {trig_name}")
                conn.execute(
                    f"""CREATE TRIGGER IF NOT EXISTS {trig_name}
                        BEFORE {op} ON {tbl} WHEN {check}() != {version}
                        BEGIN SELECT RAISE(ABORT,'requires Kapi writer {version}'); END"""
                )
        # Reconcile any pre-existing orphaned pending/sending notifications on DB open/migration.
        conn.execute(
            """
            UPDATE notification_outbox
            SET status = 'superseded',
                lease_token = NULL,
                lease_expires_at = NULL,
                updated_at = COALESCE(
                    (SELECT ha.decided_at FROM human_approvals ha WHERE ha.approval_id = notification_outbox.approval_id),
                    updated_at
                )
            WHERE status IN ('pending', 'sending')
              AND (
                  (approval_id IS NOT NULL AND EXISTS (
                      SELECT 1 FROM human_approvals ha
                      WHERE ha.approval_id = notification_outbox.approval_id AND ha.status != 'pending'
                  ))
                  OR (event_kind IN ('goal.needs_human', 'goal.paused_budget', 'goal.blocked', 'goal.awaiting_coordinator')
                      AND EXISTS (
                          SELECT 1 FROM goals g
                          WHERE g.goal_id = notification_outbox.goal_id AND g.phase IN ('active', 'verified', 'aborted')
                      ))
                  OR (event_kind = 'approval.pending'
                      AND EXISTS (
                          SELECT 1 FROM goals g
                          WHERE g.goal_id = notification_outbox.goal_id AND g.phase IN ('verified', 'aborted')
                      ))
              )
            """
        )

    def claim_due_notifications(
        self,
        *,
        limit: int = 20,
        lease_sec: float = 60.0,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Atomically claim due outbox rows (pending or expired-sending) with a fresh lease token."""
        now = float(now_ts) if now_ts is not None else _utc_now()
        lease_exp = now + max(1.0, float(lease_sec))
        claimed: list[dict[str, Any]] = []
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM notification_outbox
                WHERE (status = 'pending' AND next_attempt_at <= ?)
                   OR (status = 'sending' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
                ORDER BY created_at ASC, outbox_id ASC
                LIMIT ?
                """,
                (now, now, max(1, int(limit))),
            ).fetchall()
            for r in rows:
                token = f"nlease-{uuid.uuid4().hex[:12]}"
                cur = conn.execute(
                    """
                    UPDATE notification_outbox
                    SET status = 'sending',
                        attempts = attempts + 1,
                        lease_token = ?,
                        lease_expires_at = ?,
                        updated_at = ?
                    WHERE outbox_id = ? AND status = ?
                    """,
                    (token, lease_exp, now, r["outbox_id"], r["status"]),
                )
                if cur.rowcount == 1:
                    d = dict(r)
                    d["status"] = "sending"
                    d["attempts"] = int(r["attempts"]) + 1
                    d["lease_token"] = token
                    d["lease_expires_at"] = lease_exp
                    d["payload"] = json.loads(d.pop("payload_json") or "{}")
                    claimed.append(d)
        return claimed

    def mark_notification_sent(
        self, outbox_id: str, *, lease_token: str, now_ts: float | None = None
    ) -> bool:
        now = float(now_ts) if now_ts is not None else _utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE notification_outbox
                SET status = 'sent', sent_at = ?, lease_token = NULL,
                    lease_expires_at = NULL, last_error = NULL, updated_at = ?
                WHERE outbox_id = ? AND status = 'sending' AND lease_token = ?
                """,
                (now, now, outbox_id, lease_token),
            )
            return cur.rowcount == 1

    def mark_notification_retry(
        self,
        outbox_id: str,
        *,
        lease_token: str,
        error: str,
        retry_delay_sec: float = 15.0,
        max_attempts: int = 12,
        now_ts: float | None = None,
    ) -> bool:
        now = float(now_ts) if now_ts is not None else _utc_now()
        err_clean = (error or "delivery_failed")[:500]
        with self._tx() as conn:
            row = conn.execute(
                "SELECT attempts FROM notification_outbox WHERE outbox_id = ? AND status = 'sending' AND lease_token = ?",
                (outbox_id, lease_token),
            ).fetchone()
            if row is None:
                return False
            is_dead = int(row["attempts"]) >= max(1, int(max_attempts))
            new_status = "dead" if is_dead else "pending"
            next_at = now if is_dead else (now + max(1.0, float(retry_delay_sec)))
            cur = conn.execute(
                """
                UPDATE notification_outbox
                SET status = ?, next_attempt_at = ?, lease_token = NULL,
                    lease_expires_at = NULL, last_error = ?, updated_at = ?
                WHERE outbox_id = ? AND status = 'sending' AND lease_token = ?
                """,
                (new_status, next_at, err_clean, now, outbox_id, lease_token),
            )
            return cur.rowcount == 1

    def list_notifications(
        self,
        goal_id: str | None = None,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if goal_id:
            clauses.append("goal_id = ?")
            params.append(goal_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._ro() as conn:
            if not self._has_outbox_tables_in_conn(conn):
                return []
            rows = conn.execute(
                f"SELECT * FROM notification_outbox {where} ORDER BY created_at DESC, outbox_id DESC LIMIT ?",
                params,
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json") or "{}")
                out.append(d)
            return out

    # ── External Dispatch / Orca Binding / Gate Mirror Helpers ───────────

    @staticmethod
    def _has_orca_tables_in_conn(conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='external_dispatches'"
        ).fetchone()
        return row is not None

    @staticmethod
    def _ensure_orca_tables_in_conn(conn: sqlite3.Connection) -> None:
        """Lazily install Orca tables + writer-version triggers (keeps legacy DBs untouched)."""
        for ddl in (
            """CREATE TABLE IF NOT EXISTS external_dispatches (
                attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE CASCADE,
                goal_id TEXT NOT NULL REFERENCES goals(goal_id) ON DELETE CASCADE,
                backend TEXT NOT NULL,
                server_id TEXT NOT NULL DEFAULT 'local',
                run_id TEXT,
                external_task_id TEXT,
                dispatch_id TEXT,
                request_id TEXT NOT NULL,
                coordinator_handle TEXT,
                workspace_path TEXT,
                agent_id TEXT,
                model_id TEXT,
                profile_hash TEXT,
                lifecycle_state TEXT NOT NULL DEFAULT 'intent',
                dispatch_sent_at REAL,
                stop_evidence TEXT,
                worktree_locked INTEGER NOT NULL DEFAULT 0,
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS idx_ext_disp_goal ON external_dispatches(goal_id, lifecycle_state)",
            """CREATE TABLE IF NOT EXISTS orca_bindings (
                goal_id TEXT PRIMARY KEY REFERENCES goals(goal_id) ON DELETE CASCADE,
                run_id TEXT NOT NULL,
                coordinator_handle TEXT NOT NULL,
                max_concurrency INTEGER NOT NULL DEFAULT 1,
                disconnected_revision INTEGER,
                updated_at REAL NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS orca_gates (
                approval_id TEXT PRIMARY KEY REFERENCES human_approvals(approval_id) ON DELETE CASCADE,
                goal_id TEXT NOT NULL REFERENCES goals(goal_id) ON DELETE CASCADE,
                gate_id TEXT NOT NULL,
                orca_task_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )""",
        ):
            conn.execute(ddl)
        # Forward column check for existing orca_bindings
        ob_cols = {r["name"] for r in conn.execute("PRAGMA table_info(orca_bindings)").fetchall()}
        if "disconnected_revision" not in ob_cols:
            conn.execute("ALTER TABLE orca_bindings ADD COLUMN disconnected_revision INTEGER")
        # Enforce writer-version triggers on all three Orca tables using v1.0.1 kapi_* guard names.
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version == policy.WRITER_VERSION:
            check = _legacy.SQL_WRITER_FN
            for tbl in ("external_dispatches", "orca_bindings", "orca_gates"):
                for op in ("INSERT", "UPDATE", "DELETE"):
                    trig_name = f"writer{version}_{tbl}_{op}"
                    existing = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                        (trig_name,),
                    ).fetchone()
                    if existing and existing["sql"] and check not in existing["sql"]:
                        conn.execute(f"DROP TRIGGER IF EXISTS {trig_name}")
                    conn.execute(
                        f"""CREATE TRIGGER IF NOT EXISTS {trig_name}
                            BEFORE {op} ON {tbl} WHEN {check}() != {version}
                            BEGIN SELECT RAISE(ABORT,'requires Kapi writer {version}'); END"""
                    )

    def _row_to_external_dispatch(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["worktree_locked"] = bool(d.get("worktree_locked"))
        d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
        return d

    def create_external_dispatch(
        self,
        *,
        attempt_id: str,
        goal_id: str,
        backend: str,
        request_id: str,
        server_id: str = "local",
        run_id: str | None = None,
        external_task_id: str | None = None,
        dispatch_id: str | None = None,
        coordinator_handle: str | None = None,
        workspace_path: str | None = None,
        agent_id: str | None = None,
        model_id: str | None = None,
        profile_hash: str | None = None,
        lifecycle_state: str = "intent",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._tx() as conn:
            self._ensure_orca_tables_in_conn(conn)
            conn.execute(
                """
                INSERT INTO external_dispatches (
                    attempt_id, goal_id, backend, server_id, run_id, external_task_id,
                    dispatch_id, request_id, coordinator_handle, workspace_path,
                    agent_id, model_id, profile_hash, lifecycle_state,
                    dispatch_sent_at, stop_evidence, worktree_locked, meta_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, ?, ?, ?)
                """,
                (
                    attempt_id,
                    goal_id,
                    backend,
                    server_id,
                    run_id,
                    external_task_id,
                    dispatch_id,
                    request_id,
                    coordinator_handle,
                    workspace_path,
                    agent_id,
                    model_id,
                    profile_hash,
                    lifecycle_state,
                    json.dumps(meta or {}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM external_dispatches WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_external_dispatch(row)

    def begin_external_dispatch(
        self,
        *,
        attempt_id: str,
        lease_token: str,
        external_task_id: str,
    ) -> dict[str, Any]:
        """Atomically verify lease ownership, mark attempt ``running``, and persist ``starting`` + ``dispatch_sent_at``."""
        now = _utc_now()
        with self._tx() as conn:
            self._ensure_orca_tables_in_conn(conn)
            arow = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if arow is None:
                raise NotFoundError(f"attempt not found: {attempt_id}")
            if arow["status"] != "reserved" or arow["lease_token"] != lease_token:
                raise ConflictError(f"cannot begin dispatch for {attempt_id}: status={arow['status']}")
            if float(arow["lease_expires_at"]) <= now:
                raise ConflictError(f"lease expired before dispatch for {attempt_id}")
            grow = conn.execute(
                "SELECT phase, revision, wait_kind FROM goals WHERE goal_id = ?",
                (arow["goal_id"],),
            ).fetchone()
            if (
                grow is None
                or grow["phase"] != "active"
                or int(grow["revision"]) != int(arow["goal_revision"])
                or grow["wait_kind"]
                or conn.execute(
                    "SELECT 1 FROM human_approvals WHERE goal_id = ? AND status = 'pending'",
                    (arow["goal_id"],),
                ).fetchone()
            ):
                raise ConflictError(f"goal revoked or paused before dispatch for {attempt_id}")
            drow = conn.execute(
                "SELECT lifecycle_state FROM external_dispatches WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if drow is None or drow["lifecycle_state"] != "intent":
                raise ConflictError(f"external dispatch intent missing or mutated for {attempt_id}")
            conn.execute(
                "UPDATE attempts SET status = 'running', updated_at = ? WHERE attempt_id = ? AND status = 'reserved' AND lease_token = ?",
                (now, attempt_id, lease_token),
            )
            conn.execute(
                """
                UPDATE external_dispatches
                SET external_task_id = ?, lifecycle_state = 'starting',
                    dispatch_sent_at = ?, updated_at = ?
                WHERE attempt_id = ? AND lifecycle_state = 'intent'
                """,
                (external_task_id, now, now, attempt_id),
            )
            self._append_event(
                conn,
                arow["goal_id"],
                "attempt.running",
                {"attempt_id": attempt_id, "external_task_id": external_task_id},
            )
            updated = conn.execute(
                "SELECT * FROM external_dispatches WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            assert updated is not None
            return self._row_to_external_dispatch(updated)

    def quarantine_external_attempt(
        self,
        *,
        goal_id: str,
        attempt_id: str,
        reason: str,
        stop_evidence: str,
        timed_out: bool = False,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Single-transaction idempotent fail-closed quarantine for ``fenced_unknown`` attempts.

        Atomically locks worktree, marks external_dispatch ``fenced_unknown``,
        fails the attempt (retaining conservative reservation), pauses active/paused
        goal to ``needs_human``, and ensures a per-attempt human approval exists.
        """
        now = _utc_now()
        day = _utc_day(now)
        with self._tx() as conn:
            self._ensure_orca_tables_in_conn(conn)
            arow = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if arow is None or arow["goal_id"] != goal_id:
                raise ConflictError(
                    f"attempt {attempt_id} does not belong to goal {goal_id}"
                )
            drow = conn.execute(
                "SELECT * FROM external_dispatches WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if drow is not None and drow["goal_id"] != goal_id:
                raise ConflictError(
                    f"external_dispatch {attempt_id} does not belong to goal {goal_id}"
                )
            if drow is not None:
                meta = json.loads(drow["meta_json"] or "{}")
                meta.update({"quarantine_reason": reason, **(details or {})})
                conn.execute(
                    """
                    UPDATE external_dispatches
                    SET lifecycle_state = 'fenced_unknown',
                        stop_evidence = COALESCE(?, stop_evidence),
                        worktree_locked = 1,
                        meta_json = ?,
                        updated_at = ?
                    WHERE attempt_id = ?
                    """,
                    (stop_evidence, json.dumps(meta, ensure_ascii=False), now, attempt_id),
                )

            if arow["status"] in ("reserved", "running"):
                new_status = "timed_out" if timed_out else "failed"
                reserved_amt = float(arow["reserved_usd"] or 0.0)
                self._release_reservation_in_conn(conn, arow, f"quarantined:{reason}")
                if reserved_amt > 0:
                    conn.execute(
                        """
                        INSERT INTO budget_ledger (
                            entry_id, goal_id, attempt_id, utc_day, entry_type,
                            amount_usd, provider, model, note, created_at
                        ) VALUES (?, ?, ?, ?, 'settle', ?, ?, ?, 'reserved amount (fenced_unknown)', ?)
                        """,
                        (
                            f"led-{uuid.uuid4().hex[:10]}",
                            goal_id,
                            attempt_id,
                            day,
                            reserved_amt,
                            arow["provider"],
                            arow["model"],
                            now,
                        ),
                    )
                conn.execute(
                    """
                    UPDATE attempts
                    SET status = ?, actual_usd = ?, usage_source = 'reserved',
                        rejection_reason = ?, updated_at = ?
                    WHERE attempt_id = ?
                    """,
                    (new_status, reserved_amt, reason, now, attempt_id),
                )
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'needs_human', owner_attempt_id = NULL,
                        last_error = ?, revision = revision + 1, updated_at = ?
                    WHERE task_id = ? AND owner_attempt_id = ?
                    """,
                    (reason, now, arow["task_id"], attempt_id),
                )

            grow = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if grow is not None and grow["phase"] not in ("verified", "aborted"):
                # Ensure a dedicated pending approval exists for THIS fenced attempt (idempotent).
                existing_appr = conn.execute(
                    """
                    SELECT approval_id FROM human_approvals
                    WHERE goal_id = ? AND status = 'pending' AND details_json LIKE ?
                    LIMIT 1
                    """,
                    (goal_id, f'%"{attempt_id}"%'),
                ).fetchone()
                if existing_appr is None:
                    appr_id = f"appr-{uuid.uuid4().hex[:8]}"
                    appr_details = {
                        "attempt_id": attempt_id,
                        "reason": reason,
                        "stop_evidence": stop_evidence,
                        "worktree_locked": True,
                        **(details or {}),
                    }
                    conn.execute(
                        """
                        INSERT INTO human_approvals (
                            approval_id, goal_id, kind, title, details_json, status, created_at
                        ) VALUES (?, ?, 'blocked_escalation', ?, ?, 'pending', ?)
                        """,
                        (
                            appr_id,
                            goal_id,
                            f"Verify fenced Orca worker {attempt_id} before resuming",
                            json.dumps(appr_details, ensure_ascii=False),
                            now,
                        ),
                    )
                if grow["phase"] in ("active", "paused"):
                    conn.execute(
                        """
                        UPDATE goals
                        SET phase = 'needs_human', blocked_code = 'fenced_unknown',
                            blocked_message = ?, revision = revision + 1, updated_at = ?
                        WHERE goal_id = ?
                        """,
                        (
                            f"Orca dispatch for {attempt_id} entered fenced_unknown ({reason}); "
                            "worktree locked and reservation retained pending human check.",
                            now,
                            goal_id,
                        ),
                    )
            self._append_event(
                conn,
                goal_id,
                "orca.fenced_unknown",
                {"attempt_id": attempt_id, "reason": reason, "stop_evidence": stop_evidence},
            )
        return {
            "attempt_id": attempt_id,
            "reconciled": "fenced_unknown",
            "reason": reason,
            "stop_evidence": stop_evidence,
            "worktree_locked": True,
        }

    def get_external_dispatch(self, attempt_id: str) -> dict[str, Any] | None:
        with self._ro() as conn:
            if not self._has_orca_tables_in_conn(conn):
                return None
            row = conn.execute(
                "SELECT * FROM external_dispatches WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            return self._row_to_external_dispatch(row) if row is not None else None

    def list_external_dispatches(self, goal_id: str) -> list[dict[str, Any]]:
        with self._ro() as conn:
            if not self._has_orca_tables_in_conn(conn):
                return []
            rows = conn.execute(
                "SELECT * FROM external_dispatches WHERE goal_id = ? ORDER BY created_at DESC",
                (goal_id,),
            ).fetchall()
            return [self._row_to_external_dispatch(r) for r in rows]

    def get_latest_external_dispatch_for_task(
        self, goal_id: str, task_id: str
    ) -> dict[str, Any] | None:
        with self._ro() as conn:
            if not self._has_orca_tables_in_conn(conn):
                return None
            row = conn.execute(
                """
                SELECT d.* FROM external_dispatches d
                JOIN attempts a ON a.attempt_id = d.attempt_id
                WHERE d.goal_id = ? AND a.task_id = ?
                ORDER BY d.created_at DESC LIMIT 1
                """,
                (goal_id, task_id),
            ).fetchone()
            return self._row_to_external_dispatch(row) if row is not None else None

    def update_external_dispatch(
        self,
        attempt_id: str,
        *,
        external_task_id: str | None = None,
        dispatch_id: str | None = None,
        lifecycle_state: str | None = None,
        dispatch_sent_at: float | None = None,
        stop_evidence: str | None = None,
        worktree_locked: bool | None = None,
        meta_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._tx() as conn:
            self._ensure_orca_tables_in_conn(conn)
            row = conn.execute(
                "SELECT * FROM external_dispatches WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"external_dispatch not found: {attempt_id}")
            # Never allow ordinary lifecycle updates to downgrade fenced_unknown or unlock a locked worktree.
            if row["lifecycle_state"] == "fenced_unknown" and lifecycle_state not in (None, "fenced_unknown"):
                raise ConflictError(f"cannot overwrite fenced_unknown state on {attempt_id}")
            if row["worktree_locked"] and worktree_locked is False:
                raise ConflictError(f"cannot unlock quarantined worktree on {attempt_id}")
            meta = json.loads(row["meta_json"] or "{}")
            if meta_patch:
                meta.update(meta_patch)
            conn.execute(
                """
                UPDATE external_dispatches
                SET external_task_id = COALESCE(?, external_task_id),
                    dispatch_id = COALESCE(?, dispatch_id),
                    lifecycle_state = COALESCE(?, lifecycle_state),
                    dispatch_sent_at = COALESCE(?, dispatch_sent_at),
                    stop_evidence = COALESCE(?, stop_evidence),
                    worktree_locked = CASE WHEN ? IS NULL THEN worktree_locked ELSE ? END,
                    meta_json = ?,
                    updated_at = ?
                WHERE attempt_id = ?
                """,
                (
                    external_task_id,
                    dispatch_id,
                    lifecycle_state,
                    dispatch_sent_at,
                    stop_evidence,
                    None if worktree_locked is None else 1,
                    int(bool(worktree_locked)) if worktree_locked is not None else 0,
                    json.dumps(meta, ensure_ascii=False),
                    now,
                    attempt_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM external_dispatches WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            assert updated is not None
            return self._row_to_external_dispatch(updated)

    def is_worktree_locked(self, attempt_id: str) -> bool:
        with self._ro() as conn:
            if not self._has_orca_tables_in_conn(conn):
                return False
            row = conn.execute(
                "SELECT worktree_locked FROM external_dispatches WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            return bool(row and row["worktree_locked"])

    def upsert_orca_binding(
        self,
        *,
        goal_id: str,
        run_id: str,
        coordinator_handle: str,
        max_concurrency: int = 1,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._tx() as conn:
            self._ensure_orca_tables_in_conn(conn)
            conn.execute(
                """
                INSERT INTO orca_bindings (goal_id, run_id, coordinator_handle, max_concurrency, disconnected_revision, updated_at)
                VALUES (?, ?, ?, ?, NULL, ?)
                ON CONFLICT(goal_id) DO UPDATE SET
                    run_id = excluded.run_id,
                    coordinator_handle = excluded.coordinator_handle,
                    max_concurrency = excluded.max_concurrency,
                    updated_at = excluded.updated_at
                """,
                (goal_id, run_id, coordinator_handle, int(max_concurrency), now),
            )
            conn.execute(
                "UPDATE external_dispatches SET coordinator_handle = ?, updated_at = ? WHERE goal_id = ? AND run_id = ?",
                (coordinator_handle, now, goal_id, run_id),
            )
            row = conn.execute(
                "SELECT * FROM orca_bindings WHERE goal_id = ?", (goal_id,)
            ).fetchone()
            assert row is not None
            return dict(row)

    def mark_orca_disconnected(
        self,
        goal_id: str,
        *,
        expected_revision: int,
        message: str,
        expected_handle: str | None = None,
        expected_run_id: str | None = None,
        require_unbound: bool = False,
    ) -> bool:
        """Atomically pause an active goal in ``awaiting_coordinator`` and record ``disconnected_revision``.

        When ``require_unbound=True``, refuses to pause if a concurrent ``attach_goal`` has
        already created an ``orca_bindings`` row. When ``expected_handle`` or ``expected_run_id``
        is provided, verifies the current binding still matches so a stale disconnect can never
        pause a newly attached coordinator session.
        """
        now = _utc_now()
        with self._tx() as conn:
            self._ensure_orca_tables_in_conn(conn)
            grow = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if grow is None or grow["phase"] != "active" or int(grow["revision"]) != int(expected_revision):
                return False
            if require_unbound or expected_handle is not None or expected_run_id is not None:
                brow = conn.execute(
                    "SELECT run_id, coordinator_handle FROM orca_bindings WHERE goal_id = ?",
                    (goal_id,),
                ).fetchone()
                if require_unbound and brow is not None:
                    return False
                if brow is not None:
                    if expected_handle is not None and brow["coordinator_handle"] != expected_handle:
                        return False
                    if expected_run_id is not None and brow["run_id"] != expected_run_id:
                        return False
            conn.execute(
                """
                UPDATE goals
                SET phase = 'paused', blocked_code = 'awaiting_coordinator',
                    blocked_message = ?, revision = revision + 1, updated_at = ?
                WHERE goal_id = ? AND phase = 'active' AND revision = ?
                """,
                (message, now, goal_id, int(expected_revision)),
            )
            conn.execute(
                "UPDATE orca_bindings SET disconnected_revision = ?, updated_at = ? WHERE goal_id = ?",
                (int(expected_revision), now, goal_id),
            )
            self._append_event(
                conn,
                goal_id,
                "orca.coordinator_disconnected",
                {"disconnected_revision": int(expected_revision), "message": message},
            )
            return True

    def get_orca_binding(self, goal_id: str) -> dict[str, Any] | None:
        with self._ro() as conn:
            if not self._has_orca_tables_in_conn(conn):
                return None
            row = conn.execute(
                "SELECT * FROM orca_bindings WHERE goal_id = ?", (goal_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def resume_from_coordinator_wait(
        self, goal_id: str, *, expected_revision: int, run_id: str
    ) -> tuple[bool, str]:
        """Atomically resume ``awaiting_coordinator`` only if budget/approvals/rounds allow.

        Realigns ``goal_revision`` ONLY for non-fenced, unlocked Orca attempts that
        belong to ``run_id`` and matched ``disconnected_revision`` (never resurrects
        previously revoked attempts).
        """
        now = _utc_now()
        with self._tx() as conn:
            self._ensure_orca_tables_in_conn(conn)
            grow = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
            if grow is None:
                raise NotFoundError(f"goal not found: {goal_id}")
            if int(grow["revision"]) != int(expected_revision):
                raise ConflictError("stale goal revision on coordinator attach")
            if grow["phase"] != "paused" or grow["blocked_code"] != "awaiting_coordinator":
                return False, "not_awaiting_coordinator"
            if conn.execute(
                "SELECT 1 FROM human_approvals WHERE goal_id = ? AND status = 'pending' LIMIT 1",
                (goal_id,),
            ).fetchone():
                return False, "pending_approval_blocks_resume"
            snap = self._budget_snapshot_in_conn(conn, goal_id, utc_day=_utc_day(now))
            if (
                snap.total_committed_usd > snap.total_budget_usd + continuity.EPS
                or snap.today_committed_usd > snap.daily_budget_usd + continuity.EPS
            ):
                return False, "budget_cap_exceeded"
            if int(grow["rounds_completed"]) >= int(grow["max_rounds"]) and not policy.final_pending(conn, goal_id):
                return False, "max_rounds_reached"

            brow = conn.execute("SELECT disconnected_revision FROM orca_bindings WHERE goal_id = ?", (goal_id,)).fetchone()
            orig_rev = int(brow["disconnected_revision"]) if (brow and brow["disconnected_revision"] is not None) else (int(grow["revision"]) - 1)
            new_rev = int(grow["revision"]) + 1
            conn.execute(
                """
                UPDATE goals
                SET phase = 'active', blocked_code = NULL, blocked_message = NULL,
                    revision = ?, updated_at = ?
                WHERE goal_id = ?
                """,
                (new_rev, now, goal_id),
            )
            conn.execute(
                "UPDATE orca_bindings SET disconnected_revision = NULL, updated_at = ? WHERE goal_id = ?",
                (now, goal_id),
            )
            conn.execute(
                """
                UPDATE attempts
                SET goal_revision = ?, updated_at = ?
                WHERE goal_id = ?
                  AND external_kind = 'orca'
                  AND goal_revision = ?
                  AND status IN ('reserved', 'running', 'committed', 'verifying')
                  AND attempt_id IN (
                      SELECT attempt_id FROM external_dispatches
                      WHERE goal_id = ? AND run_id = ?
                        AND worktree_locked = 0 AND lifecycle_state != 'fenced_unknown'
                  )
                """,
                (new_rev, now, goal_id, orig_rev, goal_id, run_id),
            )
            self._append_event(
                conn, goal_id, "orca.coordinator_reattached", {"new_revision": new_rev, "run_id": run_id}
            )
        return True, "resumed"

    def update_attempt_rebased_candidate(
        self,
        *,
        attempt_id: str,
        verify_token: str,
        expected_old_base: str,
        expected_old_candidate: str,
        expected_goal_revision: int,
        new_base_commit: str,
        new_candidate_commit: str,
        new_artifact_hash: str,
    ) -> None:
        """CAS-update an attempt's base & candidate SHA after a clean Merge Queue rebase.

        NEVER updates ``goal_revision``: a goal whose revision advanced via pause/revoke
        cannot have stale attempts re-authorized by rebasing.
        """
        now = _utc_now()
        with self._tx() as conn:
            arow = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if arow is None:
                raise NotFoundError(f"attempt not found: {attempt_id}")
            if (
                arow["status"] != "verifying"
                or arow["lease_token"] != verify_token
                or float(arow["lease_expires_at"]) <= now
                or arow["base_commit"] != expected_old_base
                or arow["candidate_commit"] != expected_old_candidate
                or int(arow["goal_revision"]) != int(expected_goal_revision)
            ):
                raise ConflictError(f"stale verification lease or candidate on rebase for {attempt_id}")
            grow = conn.execute(
                "SELECT phase, revision FROM goals WHERE goal_id = ?", (arow["goal_id"],)
            ).fetchone()
            if grow is None or grow["phase"] != "active" or int(grow["revision"]) != int(expected_goal_revision):
                raise ConflictError(f"goal authorization changed during rebase for {attempt_id}")
            cur = conn.execute(
                """
                UPDATE attempts
                SET base_commit = ?, candidate_commit = ?, artifact_hash = ?, updated_at = ?
                WHERE attempt_id = ? AND status = 'verifying' AND lease_token = ?
                  AND base_commit = ? AND candidate_commit = ? AND goal_revision = ?
                """,
                (
                    new_base_commit,
                    new_candidate_commit,
                    new_artifact_hash,
                    now,
                    attempt_id,
                    verify_token,
                    expected_old_base,
                    expected_old_candidate,
                    int(expected_goal_revision),
                ),
            )
            if cur.rowcount == 0:
                raise ConflictError(f"cannot update rebased candidate for {attempt_id}")

    def reset_attempt_for_rebase_retry(self, *, attempt_id: str, verify_token: str) -> None:
        """Clear candidate-specific Oracle/review fields before re-rebasing after sibling promotion."""
        now = _utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE attempts
                SET oracle_receipt_json = NULL,
                    evidence_review_json = NULL,
                    review_groups_json = NULL,
                    updated_at = ?
                WHERE attempt_id = ? AND status = 'verifying'
                  AND lease_token = ? AND lease_expires_at > ?
                  AND promote_old_sha IS NULL
                """,
                (now, attempt_id, verify_token, now),
            )
            if cur.rowcount == 0:
                raise ConflictError(f"cannot reset attempt {attempt_id} for rebase retry")

    def record_orca_gate(
        self,
        *,
        approval_id: str,
        goal_id: str,
        gate_id: str,
        orca_task_id: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._tx() as conn:
            self._ensure_orca_tables_in_conn(conn)
            conn.execute(
                """
                INSERT INTO orca_gates (approval_id, goal_id, gate_id, orca_task_id, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'pending', ?, ?)
                ON CONFLICT(approval_id) DO UPDATE SET
                    gate_id = excluded.gate_id,
                    orca_task_id = excluded.orca_task_id,
                    updated_at = excluded.updated_at
                """,
                (approval_id, goal_id, gate_id, orca_task_id, now, now),
            )
            row = conn.execute(
                "SELECT * FROM orca_gates WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            assert row is not None
            return dict(row)

    def get_orca_gate(self, approval_id: str) -> dict[str, Any] | None:
        with self._ro() as conn:
            if not self._has_orca_tables_in_conn(conn):
                return None
            row = conn.execute(
                "SELECT * FROM orca_gates WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def list_orca_gates(self, goal_id: str, *, status: str | None = None) -> list[dict[str, Any]]:
        with self._ro() as conn:
            if not self._has_orca_tables_in_conn(conn):
                return []
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM orca_gates WHERE goal_id = ? AND status = ? ORDER BY created_at ASC",
                    (goal_id, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM orca_gates WHERE goal_id = ? ORDER BY created_at ASC",
                    (goal_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def mark_orca_gate_resolved(self, approval_id: str) -> dict[str, Any] | None:
        now = _utc_now()
        with self._tx() as conn:
            if not self._has_orca_tables_in_conn(conn):
                return None
            conn.execute(
                "UPDATE orca_gates SET status = 'resolved', updated_at = ? WHERE approval_id = ?",
                (now, approval_id),
            )
            row = conn.execute(
                "SELECT * FROM orca_gates WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def mark_orca_gate_delivery_failed(self, approval_id: str, *, error: str = "") -> dict[str, Any] | None:
        now = _utc_now()
        with self._tx() as conn:
            if not self._has_orca_tables_in_conn(conn):
                return None
            conn.execute(
                "UPDATE orca_gates SET status = 'answered_not_delivered', updated_at = ? WHERE approval_id = ? AND status != 'resolved'",
                (now, approval_id),
            )
            row = conn.execute(
                "SELECT * FROM orca_gates WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if row is not None:
                self._append_event(
                    conn,
                    row["goal_id"],
                    "orca.gate_delivery_failed",
                    {"approval_id": approval_id, "gate_id": row["gate_id"], "error": str(error)[:240]},
                )
            return dict(row) if row is not None else None

    # ── Cross-Node Remote Submissions (Kapi v1.4.0) ──────────────────────

    @staticmethod
    def _has_remote_tables_in_conn(conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remote_submissions'"
        ).fetchone()
        return row is not None

    @staticmethod
    def _ensure_remote_tables_in_conn(conn: sqlite3.Connection) -> None:
        """Lazily install remote_submissions + writer-version triggers (keeps DDL_31 untouched)."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS remote_submissions (
                submission_id TEXT PRIMARY KEY,
                payload_digest TEXT NOT NULL,
                source_node TEXT NOT NULL,
                repo_canonical_key TEXT NOT NULL,
                base_sha TEXT NOT NULL,
                goal_id TEXT NOT NULL REFERENCES goals(goal_id) ON DELETE CASCADE,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_remote_sub_goal ON remote_submissions(goal_id)"
        )
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version == policy.WRITER_VERSION:
            check = _legacy.SQL_WRITER_FN
            tbl = "remote_submissions"
            for op in ("INSERT", "UPDATE", "DELETE"):
                trig_name = f"writer{version}_{tbl}_{op}"
                existing = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                    (trig_name,),
                ).fetchone()
                if existing and existing["sql"] and check not in existing["sql"]:
                    conn.execute(f"DROP TRIGGER IF EXISTS {trig_name}")
                conn.execute(
                    f"""CREATE TRIGGER IF NOT EXISTS {trig_name}
                        BEFORE {op} ON {tbl} WHEN {check}() != {version}
                        BEGIN SELECT RAISE(ABORT,'requires Kapi writer {version}'); END"""
                )

    def get_remote_submission(self, submission_id: str) -> dict[str, Any] | None:
        with self._ro() as conn:
            if not self._has_remote_tables_in_conn(conn):
                return None
            row = conn.execute(
                "SELECT * FROM remote_submissions WHERE submission_id = ?",
                (submission_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_remote_submissions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._ro() as conn:
            if not self._has_remote_tables_in_conn(conn):
                return []
            rows = conn.execute(
                "SELECT * FROM remote_submissions ORDER BY created_at DESC, submission_id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def check_remote_submission(
        self, *, submission_id: str, payload_digest: str
    ) -> dict[str, Any] | None:
        sid = submission_id.strip() if isinstance(submission_id, str) else ""
        dig = payload_digest.strip() if isinstance(payload_digest, str) else ""
        if not sid:
            raise ValueError("submission_id must be a non-empty string")
        if not dig:
            raise ValueError("payload_digest must be a non-empty string")
        with self._ro() as conn:
            if not self._has_remote_tables_in_conn(conn):
                return None
            row = conn.execute(
                "SELECT * FROM remote_submissions WHERE submission_id = ?",
                (sid,),
            ).fetchone()
            if row is None:
                return None
            if row["payload_digest"] != dig:
                raise ConflictError(f"remote_submission_digest_conflict:{sid}")
            out = dict(row)
            out["replayed"] = True
            return out

    def record_remote_submission(
        self,
        *,
        submission_id: str,
        payload_digest: str,
        source_node: str,
        repo_canonical_key: str,
        base_sha: str,
        goal_id: str,
    ) -> dict[str, Any]:
        fields = {
            "submission_id": submission_id,
            "payload_digest": payload_digest,
            "source_node": source_node,
            "repo_canonical_key": repo_canonical_key,
            "base_sha": base_sha,
            "goal_id": goal_id,
        }
        cleaned: dict[str, str] = {}
        for fname, fval in fields.items():
            s = fval.strip() if isinstance(fval, str) else ""
            if not s:
                raise ValueError(f"{fname} must be a non-empty string")
            cleaned[fname] = s
        now = _utc_now()
        with self._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM remote_submissions WHERE submission_id = ?",
                (cleaned["submission_id"],),
            ).fetchone()
            if existing is not None:
                if existing["payload_digest"] != cleaned["payload_digest"]:
                    raise ConflictError(
                        f"remote_submission_digest_conflict:{cleaned['submission_id']}"
                    )
                out = dict(existing)
                out["replayed"] = True
                return out
            conn.execute(
                """
                INSERT INTO remote_submissions (
                    submission_id, payload_digest, source_node,
                    repo_canonical_key, base_sha, goal_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cleaned["submission_id"],
                    cleaned["payload_digest"],
                    cleaned["source_node"],
                    cleaned["repo_canonical_key"],
                    cleaned["base_sha"],
                    cleaned["goal_id"],
                    now,
                ),
            )
            self._append_event(
                conn,
                cleaned["goal_id"],
                "remote.submission_recorded",
                {
                    "submission_id": cleaned["submission_id"],
                    "source_node": cleaned["source_node"],
                    "repo_canonical_key": cleaned["repo_canonical_key"],
                    "base_sha": cleaned["base_sha"],
                },
            )
            row = conn.execute(
                "SELECT * FROM remote_submissions WHERE submission_id = ?",
                (cleaned["submission_id"],),
            ).fetchone()
            assert row is not None
            out = dict(row)
            out["replayed"] = False
            return out
