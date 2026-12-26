"""Working-State Constraints Ledger (<= 500 token hard cap, tail-injected for KV cache).

Lazy SQLite table ``goal_constraints`` keeps DDL_31 SHA-256 untouched.
Constraints represent active human/coordinator decisions or discoveries that
override prior assumptions without rewriting frozen OpenSpec contracts.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
import uuid
from typing import Any

MAX_CONSTRAINTS_LEDGER_TOKENS = 500

_GOAL_CONSTRAINTS_DDL = """
CREATE TABLE IF NOT EXISTS goal_constraints (
    constraint_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    supersedes_id TEXT NOT NULL DEFAULT '',
    invalidation_condition TEXT NOT NULL DEFAULT '',
    close_reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_goal_constraints_goal_status
    ON goal_constraints(goal_id, status, created_at ASC);
"""


def ensure_constraints_table(conn: sqlite3.Connection) -> None:
    """Create goal_constraints using conn.execute() so active SQLite transactions stay intact."""
    for stmt in _GOAL_CONSTRAINTS_DDL.split(";"):
        s = stmt.strip()
        if s:
            conn.execute(s)


def estimate_tokens(text: str) -> int:
    """Conservative UTF-8 byte/4 token estimator (matching kapi.telemetry)."""
    b = len((text or "").encode("utf-8", errors="replace"))
    return (b + 3) // 4 if b > 0 else 0


def add_constraint(
    conn: sqlite3.Connection,
    *,
    goal_id: str,
    body: str,
    invalidation_condition: str = "",
    supersedes_id: str = "",
) -> dict[str, Any]:
    ensure_constraints_table(conn)
    clean_body = " ".join((body or "").split()).strip()
    if not clean_body:
        raise ValueError("constraint body must be non-empty")
    clean_inv = " ".join((invalidation_condition or "").split()).strip()
    now = time.time()
    cid = f"cst-{uuid.uuid4().hex[:10]}"
    inv_suffix = f" [invalidate if: {clean_inv}]" if clean_inv else ""
    sample_block = (
        "## Working-State Constraints (Active Ledger)\n"
        f"- [{cid}] {clean_body}{inv_suffix}\n"
        "- [truncated: older constraints omitted to enforce <=500 token cap]"
    )
    if estimate_tokens(sample_block) > MAX_CONSTRAINTS_LEDGER_TOKENS:
        raise ValueError(f"single constraint (including metadata) exceeds {MAX_CONSTRAINTS_LEDGER_TOKENS} token cap")
    if supersedes_id:
        cur = conn.execute(
            "UPDATE goal_constraints SET status = 'superseded', close_reason = ?, updated_at = ? "
            "WHERE constraint_id = ? AND goal_id = ? AND status = 'active'",
            (f"superseded_by:{cid}", now, supersedes_id, goal_id),
        )
        if cur.rowcount == 0:
            exists = conn.execute(
                "SELECT status FROM goal_constraints WHERE constraint_id = ? AND goal_id = ?",
                (supersedes_id, goal_id),
            ).fetchone()
            if exists is None:
                raise KeyError(f"superseded constraint not found: {supersedes_id}")
            raise ValueError(f"constraint_already_superseded_or_closed:{supersedes_id}")
    conn.execute(
        """
        INSERT INTO goal_constraints (
            constraint_id, goal_id, body, status, supersedes_id,
            invalidation_condition, close_reason, created_at, updated_at
        ) VALUES (?, ?, ?, 'active', ?, ?, '', ?, ?)
        """,
        (cid, goal_id, clean_body, supersedes_id or "", clean_inv, now, now),
    )
    return {
        "constraint_id": cid,
        "goal_id": goal_id,
        "body": clean_body,
        "status": "active",
        "supersedes_id": supersedes_id or "",
        "invalidation_condition": clean_inv,
        "close_reason": "",
        "created_at": now,
        "updated_at": now,
    }


def close_constraint(
    conn: sqlite3.Connection,
    *,
    goal_id: str,
    constraint_id: str,
    reason: str = "resolved",
) -> dict[str, Any]:
    ensure_constraints_table(conn)
    now = time.time()
    cur = conn.execute(
        "UPDATE goal_constraints SET status = 'closed', close_reason = ?, updated_at = ? "
        "WHERE constraint_id = ? AND goal_id = ? AND status = 'active'",
        (reason.strip() or "resolved", now, constraint_id, goal_id),
    )
    if cur.rowcount == 0:
        exists = conn.execute(
            "SELECT status FROM goal_constraints WHERE constraint_id = ? AND goal_id = ?",
            (constraint_id, goal_id),
        ).fetchone()
        if exists is None:
            raise KeyError(f"constraint not found: {constraint_id}")
        raise ValueError(f"constraint_already_closed_or_superseded:{constraint_id}")
    row = conn.execute(
        "SELECT * FROM goal_constraints WHERE constraint_id = ? AND goal_id = ?",
        (constraint_id, goal_id),
    ).fetchone()
    return dict(row) if isinstance(row, sqlite3.Row) else {"constraint_id": constraint_id, "status": "closed"}


def _has_constraints_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='goal_constraints'"
        ).fetchone()
        is not None
    )


def constraints_revision(conn: sqlite3.Connection, goal_id: str) -> int:
    """Monotonic revision for a goal's constraints ledger (pure read-only, zero DDL)."""
    if not _has_constraints_table(conn):
        return 0
    row = conn.execute(
        "SELECT COUNT(*) + COALESCE(SUM(CASE WHEN status != 'active' THEN 1 ELSE 0 END), 0) "
        "FROM goal_constraints WHERE goal_id = ?",
        (goal_id,),
    ).fetchone()
    return int(row[0] or 0) if row is not None else 0


def list_constraints(
    conn: sqlite3.Connection,
    goal_id: str,
    *,
    active_only: bool = False,
) -> list[dict[str, Any]]:
    if not _has_constraints_table(conn):
        return []
    if active_only:
        rows = conn.execute(
            "SELECT * FROM goal_constraints WHERE goal_id = ? AND status = 'active' "
            "ORDER BY created_at ASC, rowid ASC",
            (goal_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM goal_constraints WHERE goal_id = ? ORDER BY created_at ASC, rowid ASC",
            (goal_id,),
        ).fetchall()
    cols = [
        "constraint_id", "goal_id", "body", "status", "supersedes_id",
        "invalidation_condition", "close_reason", "created_at", "updated_at",
    ]
    return [dict(r) if isinstance(r, sqlite3.Row) else dict(zip(cols, r)) for r in rows]


def render_constraints_tail(
    conn: sqlite3.Connection,
    goal_id: str,
    *,
    max_tokens: int = MAX_CONSTRAINTS_LEDGER_TOKENS,
) -> dict[str, Any]:
    """Render active constraints as a compact tail block strictly capped at <= max_tokens.

    When total active constraints exceed ``max_tokens``, keeps the newest active constraints
    within budget and reports ``truncated=True`` so KV prefix cache & context stay lean.
    """
    active = list_constraints(conn, goal_id, active_only=True)
    if not active:
        return {"text": "", "tokens": 0, "included_ids": [], "truncated": False, "digest": ""}

    header = "## Working-State Constraints (Active Ledger)"
    trunc_line = "- [truncated: older constraints omitted to enforce <=500 token cap]"
    budget = max(32, int(max_tokens))
    formatted = []
    for item in active:
        inv = f" [invalidate if: {item['invalidation_condition']}]" if item.get("invalidation_condition") else ""
        formatted.append((item["constraint_id"], f"- [{item['constraint_id']}] {item['body']}{inv}"))

    full_text = "\n".join([header, *(ln for _, ln in formatted)])
    if estimate_tokens(full_text) <= budget:
        return {
            "text": full_text,
            "tokens": estimate_tokens(full_text),
            "included_ids": [cid for cid, _ in formatted],
            "truncated": False,
            "digest": hashlib.sha256(full_text.encode("utf-8")).hexdigest()[:16],
        }

    # Reserve exact space for header + truncation notice BEFORE packing newest constraints
    chosen_rev: list[tuple[str, str]] = []
    for cid, line in reversed(formatted):
        cand_lines = [header, *(ln for _, ln in reversed(chosen_rev)), line, trunc_line]
        if estimate_tokens("\n".join(cand_lines)) <= budget:
            chosen_rev.append((cid, line))

    chosen = list(reversed(chosen_rev))
    lines = [header, *(ln for _, ln in chosen), trunc_line]
    text = "\n".join(lines)
    while chosen and estimate_tokens(text) > budget:
        chosen.pop(0)
        lines = [header, *(ln for _, ln in chosen), trunc_line]
        text = "\n".join(lines)
    return {
        "text": text,
        "tokens": estimate_tokens(text),
        "included_ids": [cid for cid, _ in chosen],
        "truncated": True,
        "digest": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
    }
