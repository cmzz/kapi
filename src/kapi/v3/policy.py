"""Schema and transaction-local invariants for immutable OpenSpec goals."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from graphlib import TopologicalSorter

from .. import _legacy

WRITER_VERSION = 32
SERIES_VERSION = 40
COLUMNS = {
    "goals": {
        "contract_json": "TEXT",
        "base_sha": "TEXT",
        "start_key": "TEXT",
        "initial_digest": "TEXT",
        "creation_digest": "TEXT",
        "policy_version": "INTEGER NOT NULL DEFAULT 31",
        "baseline_json": "TEXT",
        "baseline_tries": "INTEGER DEFAULT 0",
        "final_json": "TEXT",
        "planner_profile": "TEXT",
        "profile_hash": "TEXT",
        "created_by": "TEXT",
        "rewarded_json": "TEXT NOT NULL DEFAULT '[]'",
        "parent_goal": "TEXT",
    },
    "tasks": {
        "scenario_ids_json": "TEXT NOT NULL DEFAULT '[]'",
        "optional": "INTEGER NOT NULL DEFAULT 0",
        "item_key": "TEXT",
        "item_digest": "TEXT",
    },
    "attempts": {
        "review_groups_json": "TEXT DEFAULT '{}'",
        "external_key": "TEXT",
        "no_change": "INTEGER NOT NULL DEFAULT 0",
        "profile_hash": "TEXT",
    },
}


def migrate(conn: sqlite3.Connection) -> None:
    # Old processes do not check user_version. A missing connection function
    # makes SQLite reject their DML, including writes to an existing ledger.
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > WRITER_VERSION and version != SERIES_VERSION:
        raise RuntimeError("database requires a newer Kapi writer")
    for table, columns in COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, declaration in columns.items():
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS task_item ON tasks(goal_id,item_key)"
    )
    _guard_writes(conn, version == SERIES_VERSION)


def enable_series(conn: sqlite3.Connection) -> None:
    """Upgrade in the same transaction as the first committed continuation."""
    if conn.execute("PRAGMA user_version").fetchone()[0] == WRITER_VERSION:
        _guard_writes(conn, True)


def _rename_legacy_guard_functions(conn: sqlite3.Connection) -> None:
    """Rewrite triggers created by Kapi <= 1.0.0 to call the renamed guard functions.

    Runs inside the caller's migration transaction (``BEGIN IMMEDIATE``): each trigger is
    dropped and recreated from its stored SQL with only the function name replaced, so a
    failure rolls back to the untouched legacy triggers.
    """
    legacy = tuple(_legacy.SQL_FN_RENAMES)
    rows = conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'").fetchall()
    for name, sql in ((r[0], r[1]) for r in rows):
        if not sql or not any(fn + "(" in sql for fn in legacy):
            continue
        new_sql = sql
        for old, new in _legacy.SQL_FN_RENAMES.items():
            new_sql = new_sql.replace(old + "(", new + "(")
        conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute(new_sql)


def _guard_writes(conn: sqlite3.Connection, series: bool) -> None:
    version = SERIES_VERSION if series else WRITER_VERSION
    check = _legacy.SQL_SERIES_FN if series else _legacy.SQL_WRITER_FN
    _rename_legacy_guard_functions(conn)
    if series:
        # 3.2 parent_goal is only a link. It is neither a succession nor
        # evidence of shared authority and can legitimately have siblings.
        conn.execute(f"""CREATE UNIQUE INDEX IF NOT EXISTS series_successor
            ON goals(parent_goal) WHERE policy_version={SERIES_VERSION}""")
    for table in (
        "goals",
        "tasks",
        "attempts",
        "budget_ledger",
        "checkpoints",
        "evidence",
        "human_approvals",
        "events",
    ):
        for op in ("INSERT", "UPDATE", "DELETE"):
            if series:
                conn.execute(f"DROP TRIGGER IF EXISTS writer32_{table}_{op}")
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS writer{version}_{table}_{op}
                BEFORE {op} ON {table} WHEN {check}() != {version}
                BEGIN SELECT RAISE(ABORT,'requires Kapi writer {version}'); END""")
    conn.execute(f"PRAGMA user_version={version}")


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def plan_digest(conn, gid):
    return digest(
        [
            tuple(r)
            for r in conn.execute(
                "SELECT item_key,item_digest FROM tasks WHERE goal_id=? AND item_key IS NOT NULL ORDER BY item_key",
                (gid,),
            )
        ]
    )


def required(conn, gid):
    rows = conn.execute(
        "SELECT * FROM tasks WHERE goal_id=? AND status!='obsolete' AND kind!='final'",
        (gid,),
    ).fetchall()
    by_id = {r["task_id"]: r for r in rows}
    todo = [r["task_id"] for r in rows if not r["optional"]]
    ids = set()
    while todo:
        tid = todo.pop()
        if tid not in ids:
            ids.add(tid)
            todo.extend(json.loads(by_id[tid]["depends_on_json"]))
    return {tid: by_id[tid]["status"] for tid in ids}


def can_finish(conn, grow, metric):
    gid = grow["goal_id"]
    target = grow["target_metric"]
    if target is not None and (
        metric is None
        or (
            metric < target if grow["metric_direction"] == "higher" else metric > target
        )
    ):
        return False
    if (grow["contract_json"] or target is None) and any(
        v != "verified" for v in required(conn, gid).values()
    ):
        return False
    if grow["contract_json"]:
        if not grow["start_key"] or grow["phase"] != "active" or grow["wait_kind"]:
            return False
        if conn.execute(
            "SELECT 1 FROM human_approvals WHERE goal_id=? AND status='pending'", (gid,)
        ).fetchone():
            return False
    return True


def working_sha(conn, gid):
    row = conn.execute(
        "SELECT commit_sha FROM checkpoints WHERE goal_id=? ORDER BY rowid DESC LIMIT 1",
        (gid,),
    ).fetchone()
    if row:
        return row[0]
    return conn.execute(
        "SELECT base_sha FROM goals WHERE goal_id=?", (gid,)
    ).fetchone()[0]


def final_pending(conn, gid):
    """Includes the gap between completing the last stage and creating a final task."""
    if not conn.execute(
        "SELECT 1 FROM goals WHERE goal_id=? AND start_key IS NOT NULL AND contract_json IS NOT NULL",
        (gid,),
    ).fetchone() or any(v != "verified" for v in required(conn, gid).values()):
        return False
    return not conn.execute(
        """SELECT 1 FROM tasks WHERE goal_id=? AND kind='final' AND description=?
           AND status IN ('failed', 'verified')""",
        (gid, working_sha(conn, gid)),
    ).fetchone()


def schedule_final(store, goal):
    """Only issue a full check once per integrated commit, even across restarts."""
    gid = goal["goal_id"]
    with store._tx() as conn:
        g = conn.execute("SELECT * FROM goals WHERE goal_id=?", (gid,)).fetchone()
        if (
            g["revision"] != goal["revision"]
            or g["phase"] != "active"
            or not g["start_key"]
            or g["wait_kind"]
            or store._has_open_auxiliary_reservation_in_conn(conn, gid)
        ):
            return
        if conn.execute(
            """SELECT 1 FROM attempts WHERE goal_id=?
             AND status IN ('reserved','running','committed','verifying')""",
            (gid,),
        ).fetchone():
            return
        if conn.execute(
            "SELECT 1 FROM human_approvals WHERE goal_id=? AND status='pending'", (gid,)
        ).fetchone():
            return
        if any(v != "verified" for v in required(conn, gid).values()):
            conn.execute(
                "UPDATE tasks SET status='obsolete' WHERE goal_id=? AND kind='final' AND status='pending'",
                (gid,),
            )
            return
        sha = working_sha(conn, gid)
        conn.execute(
            """UPDATE tasks SET status='obsolete' WHERE goal_id=? AND kind='final'
            AND description!=? AND status IN ('pending','failed')""",
            (gid, sha),
        )
        now = time.time()
        if conn.execute(
            """SELECT 1 FROM tasks WHERE goal_id=? AND kind='final'
                AND description=? AND status!='obsolete'""",
            (gid, sha),
        ).fetchone():
            return
        tid = "final-" + uuid.uuid4().hex[:20]
        conn.execute(
            """INSERT INTO tasks
            (task_id,goal_id,goal_revision,subject,description,kind,priority,max_retries,
             scenario_ids_json,created_at,updated_at) VALUES (?,?,?,?,?,'final',-1000001,1,?,?,?)""",
            (
                tid,
                gid,
                g["revision"],
                "Full acceptance",
                sha,
                json.dumps(goal["contract"]["scenario_ids"]),
                now,
                now,
            ),
        )


def validate_task(contract, kind, ids, scopes):
    from . import contracts

    if kind not in ("code", "verify") or (kind == "verify" and not ids):
        raise ValueError("expected code or a scoped verify task")
    if (
        not isinstance(ids, list)
        or len(set(ids)) != len(ids)
        or not set(ids) <= set(contract["scenario_ids"])
    ):
        raise ValueError("unknown or duplicate scenario")
    allowed = contracts.validate_scopes(contract, scopes)
    if kind == "code" and not allowed:
        raise ValueError("write authorization required")
    return allowed if kind == "code" else []


def apply_plan(conn, grow, revision, items, now):
    """Resolve local IDs, validate entire DAG, then write a bounded plan delta."""
    gid = grow["goal_id"]
    contract = json.loads(grow["contract_json"]) if grow["contract_json"] else None
    existing = {
        r["task_id"]: r
        for r in conn.execute(
            "SELECT * FROM tasks WHERE goal_id=? AND status!='obsolete' AND kind!='final'",
            (gid,),
        )
    }
    graph = {k: json.loads(r["depends_on_json"]) for k, r in existing.items()}
    keys = {}
    for i, item in enumerate(items):
        key = item.get("id", f"new-{i}")
        if not isinstance(key, str) or not key or key in keys or key in graph:
            raise ValueError("duplicate or invalid step id")
        keys[key] = (
            item.get("reopen") or item.get("cancel") or f"task-{uuid.uuid4().hex[:12]}"
        )
    if len(set(keys.values())) != len(items):
        raise ValueError("duplicate change")
    needed = required(conn, gid)
    new, reopened, cancelled = [], [], []
    for tid, item in zip(keys.values(), items):
        deps = item.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            raise ValueError("invalid dependencies")
        deps = [keys.get(d, d) for d in deps]
        old = existing.get(tid)
        if item.get("cancel"):
            if (
                not contract
                or not old
                or tid in needed
                or old["status"] != "pending"
                or old["retry_count"]
            ):
                raise ValueError("only unstarted optional routes can be cancelled")
            del graph[tid]
            cancelled.append(tid)
        elif item.get("reopen"):
            if (
                not contract
                or not old
                or old["status"] != "failed"
                or set(item) - {"id", "reopen", "depends_on"}
            ):
                raise ValueError("a repair cannot redefine the failed task")
            graph[tid] += deps
            reopened.append(tid)
        else:
            kind = item.get("kind", "code")
            ids = item.get("scenario_ids", [])
            if not all(
                isinstance(item.get(k), str) and item[k].strip()
                for k in ("subject", "description")
            ):
                raise ValueError("incomplete task")
            scopes = (
                validate_task(contract, kind, ids, item.get("write_scopes"))
                if contract
                else []
            )
            if not contract and kind != "code":
                raise ValueError("unbound plans require code")
            graph[tid] = deps
            new.append(
                (
                    tid,
                    gid,
                    revision,
                    item["subject"],
                    item["description"],
                    kind,
                    json.dumps(deps),
                    json.dumps(scopes),
                    json.dumps(ids),
                    int(item.get("priority", 100)),
                    now,
                    now,
                )
            )
    if any(d not in graph for deps in graph.values() for d in deps):
        raise ValueError("missing dependency")
    order = tuple(TopologicalSorter(graph).static_order())
    required_left = {item[0] for item in new} | set(reopened)
    if contract:
        # Walk the proposed graph from dependants to prerequisites. An old
        # optional route can become mandatory, even several levels deep.
        required_left.update(
            tid for tid, row in existing.items() if not row["optional"]
        )
        for tid in reversed(order):
            if tid in required_left:
                required_left.update(graph[tid])
        required_left.difference_update(
            tid for tid, row in existing.items() if row["status"] == "verified"
        )
    remaining = grow["max_rounds"] - grow["rounds_completed"]
    if not new and not reopened or len(required_left) > remaining:
        raise ValueError("plan exceeds remaining work allowance")
    conn.execute(
        "UPDATE tasks SET status='obsolete' WHERE goal_id=? AND kind='final' AND status='pending'",
        (gid,),
    )
    for tid in cancelled:
        conn.execute(
            "UPDATE tasks SET status='obsolete',revision=revision+1,updated_at=? WHERE task_id=?",
            (now, tid),
        )
    for tid in reopened:
        conn.execute(
            """UPDATE tasks SET status='pending',revision=revision+1,depends_on_json=?,
                        max_retries=max(max_retries,retry_count+1),updated_at=? WHERE task_id=?""",
            (json.dumps(graph[tid]), now, tid),
        )
    conn.executemany(
        """INSERT INTO tasks (task_id,goal_id,goal_revision,subject,description,kind,
        depends_on_json,write_scopes_json,scenario_ids_json,priority,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        new,
    )
    return [v[0] for v in new] + reopened


def revoke_conclusions(conn, gid, aid, now):
    """A revoked ancestor also invalidates no-diff proofs and the final receipt.

    aid=None invalidates an entire continuation built on a revoked base.
    Attempts are single-flight on a bound goal. Keep historical receipts on
    rejected attempts for diagnostics. Derive rewards only from surviving work.
    """
    bound = conn.execute(
        "SELECT contract_json IS NOT NULL FROM goals WHERE goal_id=?", (gid,)
    ).fetchone()[0]
    # A read-only attempt has no checkpoint. Its position in the single-flight
    # sequence still invalidates every later conclusion. Legacy goals use
    # checkpoint order because their attempts could run concurrently.
    affected = conn.execute(
        """SELECT a.attempt_id, a.task_id, c.checkpoint_id
        FROM attempts a LEFT JOIN checkpoints c ON c.attempt_id=a.attempt_id
        WHERE a.goal_id=:gid AND a.status='verified' AND (
            :aid IS NULL OR a.attempt_id=:aid
            OR (:bound AND a.rowid > (SELECT rowid FROM attempts WHERE attempt_id=:aid))
            OR (NOT :bound AND c.rowid > (SELECT rowid FROM checkpoints WHERE attempt_id=:aid))
        )""",
        {"gid": gid, "aid": aid, "bound": bound},
    ).fetchall()
    for attempt_id, task_id, checkpoint in affected:
        reason = (
            "budget_cap_exceeded"
            if attempt_id == aid
            else "ancestor_budget_invalidated"
        )
        conn.execute(
            """UPDATE attempts SET status='rejected', rejection_reason=?,
                promote_old_sha=CASE WHEN ? IS NOT NULL THEN COALESCE(promote_old_sha,base_commit)
                                     ELSE promote_old_sha END, updated_at=?
               WHERE attempt_id=?""",
            (reason, checkpoint, now, attempt_id),
        )
        conn.execute(
            """UPDATE tasks SET status='failed', last_error=?, revision=revision+1, updated_at=?
               WHERE task_id=? AND status='verified'""",
            (reason, now, task_id),
        )
        if checkpoint is not None:
            conn.execute("DELETE FROM checkpoints WHERE checkpoint_id=?", (checkpoint,))
    if not bound:
        return
    # In-flight accepted-for-verification work has spent its reservation.
    # Keep the receipt and charges for audit, but never rebase it onto a revoked
    # ancestor, even when that ancestor left the same Git tree behind.
    conn.execute(
        """UPDATE attempts SET status='rejected', rejection_reason='ancestor_budget_invalidated',
                   updated_at=? WHERE goal_id=? AND status IN ('committed','verifying')
                   AND (? IS NULL OR rowid > (SELECT rowid FROM attempts WHERE attempt_id=?))""",
        (now, gid, aid, aid),
    )
    conn.execute(
        """UPDATE tasks SET status='pending', owner_attempt_id=NULL, revision=revision+1,
                   last_error='ancestor_budget_invalidated', updated_at=? WHERE goal_id=?
                   AND status='in_progress' AND owner_attempt_id IN (
                       SELECT attempt_id FROM attempts WHERE goal_id=? AND status='rejected'
                       AND rejection_reason='ancestor_budget_invalidated')""",
        (now, gid, gid),
    )
    conn.execute(
        "UPDATE tasks SET status='obsolete' WHERE goal_id=? AND kind='final'", (gid,)
    )
    rows = conn.execute(
        """SELECT a.status,t.scenario_ids_json,c.promoted
        FROM attempts a JOIN tasks t ON t.task_id=a.task_id
        LEFT JOIN checkpoints c ON c.attempt_id=a.attempt_id
        WHERE a.goal_id=? AND t.kind!='final' AND a.status IN ('verified','rejected','failed','timed_out')
        ORDER BY a.rowid""",
        (gid,),
    )
    rewards = set()
    streak = 0
    for row in rows:
        ids = set(json.loads(row[1])) if row[0] == "verified" else set()
        progress = row[0] == "verified" and (ids - rewards or row[2])
        streak = 0 if progress else streak + 1
        rewards.update(ids)
    conn.execute(
        """UPDATE goals SET final_json=NULL, rewarded_json=?, no_progress_streak=?
        WHERE goal_id=?""",
        (json.dumps(sorted(rewards)), streak, gid),
    )
