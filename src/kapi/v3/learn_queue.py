"""One-use authorization for an externally maintained trial, never its result."""

import time
from pathlib import Path

from . import contracts, learning, skill_trial

TABLE = """CREATE TABLE IF NOT EXISTS learn_queue(
    project TEXT, consent TEXT, method TEXT, movement TEXT, suite TEXT,
    state TEXT, expires REAL, trial TEXT, PRIMARY KEY(project,consent))"""


def _plan(conn, repo, method, moves, suite):
    p = learning._active(conn, repo)
    if (
        not p
        or not moves
        or method not in learning._METHODS
        or not set(moves) <= learning._MOVES.keys()
    ):
        raise ValueError("invalid_learning_plan")
    # Template preview, never stored as a source or an eligible candidate.
    refs = [
        dict(action=a, source_id="prospective-" + a, evidence_digest="prospective-" + a)
        for a in moves
    ]
    example = learning._build(repo, p, method, refs)
    old = learning._current(conn, repo, example["family"])
    if old and not learning._usable(conn, repo, old):
        raise ValueError("stale_baseline")
    preview = skill_trial.prepare(
        suite=suite,
        repo_root=repo,
        candidate=example,
        route=lambda t: learning._matches(
            example,
            t if isinstance(t, dict) else {"description": t},
            p["role"],
            p["config"],
        ),
        baseline=learning._read(old)["body"] if old else "",
    )
    plan = {
        "method": method,
        "actions": sorted(set(moves)),
        "project": repo,
        "suite": str(suite),
        "baseline": old["id"] if old else None,
        "preview": preview,
        "body": example["body"],
        "valid_days": 14,
    }
    return {**plan, "consent": contracts.digest(plan)}


def enroll(store, repo, method, moves, suite, expect_digest=None):
    suite = Path(suite).resolve()
    with store._ro() as conn:
        plan = _plan(conn, repo, method, moves, suite)
    if not expect_digest:
        return plan
    if plan["consent"] != expect_digest or plan["preview"]["reason"] != "ready":
        raise ValueError("plan_not_confirmed")
    with store._tx() as conn:
        if _plan(conn, repo, method, moves, suite) != plan:
            raise ValueError("plan_changed")
        conn.execute(TABLE)
        conn.execute(
            """INSERT OR IGNORE INTO learn_queue VALUES (?,?,?,?,?,'waiting',?,NULL)""",
            (
                repo,
                expect_digest,
                method,
                ",".join(plan["actions"]),
                str(suite),
                time.time() + 14 * learning.DAY,
            ),
        )
        row = conn.execute(
            "SELECT state,expires FROM learn_queue WHERE project=? AND consent=?",
            (repo, expect_digest),
        ).fetchone()
    return {"consent": expect_digest, **dict(row)}


def pending(conn, repo):
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='learn_queue'"
    ).fetchone():
        return []
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM learn_queue WHERE project=? ORDER BY rowid", (repo,)
        )
    ]


def _close(store, repo, key, reason):
    with store._tx() as conn:
        conn.execute(
            """UPDATE learn_queue SET state=? WHERE project=? AND consent=? AND state='waiting'""",
            (reason, repo, key),
        )


def claim(conn, repo, key, skill, suite, preview):
    row = conn.execute(
        "SELECT * FROM learn_queue WHERE project=? AND consent=?", (repo, key)
    ).fetchone()
    if (
        not row
        or row["state"] != "waiting"
        or row["expires"] <= time.time()
        or row["suite"] != str(suite)
    ):
        raise ValueError("plan_closed")
    if busy(conn, repo):
        raise ValueError("delivery_in_progress")
    plan = _plan(conn, repo, row["method"], row["movement"].split(","), suite)
    if (
        key != plan["consent"]
        or skill["body"] != plan["body"]
        or preview["suite_digest"] != plan["preview"]["suite_digest"]
    ):
        raise ValueError("plan_changed")
    conn.execute(
        """UPDATE learn_queue SET state='claimed',trial=? WHERE project=? AND consent=?""",
        (preview["digest"], repo, key),
    )


def busy(conn, repo):
    return bool(
        conn.execute(
            "SELECT 1 FROM goals WHERE repo_root=? AND phase='active' LIMIT 1", (repo,)
        ).fetchone()
    )


def work(store, repo):
    with store._ro() as conn:
        if not learning._active(conn, repo):
            return {"state": "disabled"}
        if busy(conn, repo):
            return {"state": "delivery_in_progress"}
    learning.drain(store, repo)
    with store._ro() as conn:
        items = pending(conn, repo)
        candidates = [
            learning._read(r)
            for r in conn.execute(
                "SELECT * FROM learn_skills WHERE project=? AND state='candidate' ORDER BY created",
                (repo,),
            )
        ]
    for entry in items:
        if entry["state"] != "waiting":
            continue
        key = entry["consent"]
        if entry["expires"] <= time.time():
            _close(store, repo, key, "expired")
            continue
        try:
            suite = Path(entry["suite"])
            with store._ro() as conn:
                plan = _plan(
                    conn, repo, entry["method"], entry["movement"].split(","), suite
                )
            if key != plan["consent"]:
                raise ValueError("plan_changed")
            c = next(
                (
                    v
                    for v in candidates
                    if v["body"] == plan["body"]
                    and v["config"] == plan["preview"]["config"]
                ),
                None,
            )
            if c is None:
                continue
            args = (store, repo, c["id"], suite)
            actual = learning.trial(*args)
            outcome = learning.trial(*args, actual["digest"], consent=key)
            return {"state": "attempted", "consent": key, "outcome": outcome}
        except (ValueError, OSError) as exc:
            reason = str(exc)
            if reason in (
                "insufficient_learning_budget",
                "learning_spend_exceeds_delivery_ratio_cap",
                "learning_reconciliation_required",
                "delivery_in_progress",
            ):
                return {"state": "deferred", "reason": reason}
            _close(store, repo, key, "invalidated")
    return {"state": "idle"}


def run(store, repo, watch=False):
    while True:
        report = work(store, repo)
        if not watch or report["state"] == "disabled":
            return report
        time.sleep(15)
