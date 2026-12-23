"""Policy shared by worker, planner and reviewer reservations."""

from __future__ import annotations

import math
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import BudgetSnapshot

EPS = 1e-9

# Only a new, positive decision to wait is eligible for automatic wake. Never
# infer wake permission from the previous version's generic budget pauses.
CLEAR_WAIT = (
    "wait_kind=NULL, wait_id=NULL, wait_revision=NULL, wake_at=NULL, "
    "wait_required_usd=NULL, wait_action_key=NULL"
)


def migrate(conn: sqlite3.Connection) -> None:
    for table, columns in {
        "goals": {
            "wait_kind": "TEXT",
            "wait_id": "TEXT",
            "wait_revision": "INTEGER",
            "wake_at": "REAL",
            "wait_required_usd": "REAL",
            "wait_action_key": "TEXT",
        },
        "attempts": {
            "dispatch_deadline": "REAL",
            "progress_digest": "TEXT",
            "usage_source": "TEXT",
            "cached_input_tokens": "INTEGER NOT NULL DEFAULT 0",
        },
    }.items():
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, column_type in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {column_type}")

    # Manual decisions, changed plans, and late violations invalidate a wake.
    conn.execute(f"""
        CREATE TRIGGER IF NOT EXISTS discard_stale_daily_wait
        AFTER UPDATE OF phase,revision,blocked_code ON goals
        WHEN NEW.wait_id IS NOT NULL AND (
            NEW.phase != 'active' OR NEW.revision != NEW.wait_revision
            OR NEW.blocked_code IS NOT NULL
        )
        BEGIN
            UPDATE goals SET {CLEAR_WAIT} WHERE goal_id=NEW.goal_id;
        END
    """)


def classify(snap: BudgetSnapshot, required: float) -> str:
    """Classify an upper bound against all unsatisfied reservations, across UTC days."""
    if not math.isfinite(required) or required < 0:
        raise ValueError("estimated cost must be finite and nonnegative")
    if (
        snap.total_committed_usd > snap.total_budget_usd + EPS
        or snap.today_committed_usd > snap.daily_budget_usd + EPS
    ):
        return "budget_cap_exceeded"
    if snap.total_committed_usd + required > snap.total_budget_usd + EPS:
        return "total_budget_insufficient"
    if required > snap.daily_budget_usd + EPS:
        return "single_call_exceeds_day"
    # An outstanding reservation might be released, settled today, or charged
    # in a later day. Do not ask for additional funds or sleep through release.
    worst_total = snap.total_committed_usd + snap.total_reserved_usd + required
    worst_day = snap.today_committed_usd + snap.total_reserved_usd + required
    if (
        worst_total > snap.total_budget_usd + EPS
        or worst_day > snap.daily_budget_usd + EPS
    ):
        return "inflight" if snap.total_reserved_usd > EPS else "daily"
    return "available"
