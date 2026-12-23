"""Project-local learning. Only the independent trial runner can activate a candidate."""

from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path

from . import contracts, oracle, remember, router, skill_trial
from .. import _legacy

# Compose instructions from verified categories only. No logs, private prompts or
# model output are copied into instructions for another worker.
_METHODS = {
    "recovery": (
        "Recover interrupted work",
        "Trace the last durable checkpoint and identify the first unconfirmed effect.",
        "Check its receipt before replay. Reproduce a crash between effect and receipt, "
        "then restart and check that the effect happens once.",
    ),
    "migration": (
        "Migrate an existing contract",
        "Inventory current readers and writers. Capture the old state before changing it.",
        "Exercise upgrade, second startup, and rollback on a copy. Compare readers on the same fixtures.",
    ),
    "regression": (
        "Reproduce a regression",
        "Minimize a failing example against the original behavior.",
        "Keep the failing input, add a nearby valid control, and replay both on the change.",
    ),
    "scoped-change": (
        "Verify a bounded change",
        "Map each required behavior to an allowed path and a reproducible check.",
        "Validate the smallest change and replay unaffected checks on the same revision.",
    ),
}
_MOVES = {
    "verified-change": "Check the original requirement on a clean revision.",
    "verified-repair": "Reproduce the earlier rejection, isolate the corrective change, and replay it.",
    "verified-comparison": "Run identical independent checks before and after the fix. Keep counterexamples.",
}
DAY = 86400
_TABLES = (
    """CREATE TABLE IF NOT EXISTS learn_matches(
    project TEXT, goal TEXT, task TEXT, role TEXT, config TEXT, method TEXT, reason TEXT, skill TEXT,
    seen REAL, PRIMARY KEY(project,goal,task,role,config,reason))""",
    """CREATE TABLE IF NOT EXISTS learn_policy(
        project TEXT PRIMARY KEY, config TEXT NOT NULL, role TEXT NOT NULL,
        total REAL NOT NULL, daily REAL NOT NULL, per_skill REAL NOT NULL,
        enabled INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 1)""",
    """CREATE TABLE IF NOT EXISTS learn_skills(
        project TEXT, id TEXT, family TEXT, payload TEXT, state TEXT, parent TEXT,
        created REAL, activated REAL, reason TEXT, PRIMARY KEY(project,id))""",
    """CREATE UNIQUE INDEX IF NOT EXISTS learn_active ON learn_skills(project,family)
       WHERE state='active'""",
    """CREATE TABLE IF NOT EXISTS learn_trials(
        project TEXT, digest TEXT, skill TEXT, status TEXT, reserved REAL, actual REAL,
        started REAL, expires REAL, result TEXT, PRIMARY KEY(project,digest))""",
    """CREATE TABLE IF NOT EXISTS learn_uses(
        project TEXT, dispatch TEXT, skill TEXT, role TEXT, goal TEXT, task TEXT,
        config TEXT, prompt_sha TEXT, phase TEXT, outcome TEXT, cost REAL, created REAL,
        PRIMARY KEY(project,dispatch))""",
)


def _money(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid_learning_budget")
    return float(value)


def _policy(conn, project):
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='learn_policy'"
    ).fetchone():
        return None
    row = conn.execute(
        "SELECT * FROM learn_policy WHERE project=?", (project,)
    ).fetchone()
    if row and row["version"] != 1:
        raise ValueError("learning_version")
    return row


def configure(
    store, repo, *, profile, role="worker", total=0, daily=None, per_skill=None
):
    repo = str(Path(repo).resolve())
    if role not in ("worker", "planner") or profile.adapter == "handoff":
        raise ValueError("unsupported_learning_role_or_adapter")
    total = _money(total)
    daily = total if daily is None else _money(daily)
    per_skill = daily if per_skill is None else _money(per_skill)
    config = router.profile_fingerprint(profile)
    remember.configure(store, repo, True)
    with store._tx() as conn:
        for statement in _TABLES:
            conn.execute(statement)
        _policy(conn, repo)
        # A new grant cannot revive any work authorized under an earlier one.
        _revoke_running(conn, repo)
        conn.execute(
            """INSERT INTO learn_policy(project,config,role,total,daily,per_skill,enabled)
            VALUES(?,?,?,?,?,?,1) ON CONFLICT(project) DO UPDATE SET
            config=excluded.config,role=excluded.role,total=excluded.total,
            daily=excluded.daily,per_skill=excluded.per_skill,enabled=1""",
            (repo, config, role, total, daily, per_skill),
        )
    return {"project": repo, "config": config, "role": role, "enabled": True}


def _active(conn, repo):
    p = _policy(conn, repo)
    return p if p and p["enabled"] and remember.enabled(conn, repo) else None


def _set(conn, repo, skill, state, reason):
    conn.execute(
        "UPDATE learn_skills SET state=?,reason=? WHERE project=? AND id=?",
        (state, reason, repo, skill),
    )


def _build(repo, policy, method, examples, *, rebased=False, name_prefix=_legacy.SKILL_NAME_PREFIX):
    label, first, second = _METHODS[method]
    role, config = policy["role"], policy["config"]
    family = contracts.digest([method, role, config])
    actions = sorted({e["action"] for e in examples})
    body = (
        "\n".join(
            [
                "---",
                f"name: {name_prefix}{method}",
                f"description: {label} for a {role} in this project.",
                "---",
                f"# {label}",
                f"Apply only to {method} work in the verified scope.",
                "Skip read-only investigations, conflicting instructions and ambiguous requirements.",
                "1. " + first,
                "2. " + second,
                *[f"{i}. {_MOVES[a]}" for i, a in enumerate(actions, 3)],
                "Record independent results and uncertainty. Stop if the required authority or evidence is missing.",
            ]
        )
        + "\n"
    )
    payload = {
        "project": repo,
        "config": config,
        "role": role,
        "method": method,
        "family": family,
        "body": body,
        "actions": actions,
    }
    data = {
        **payload,
        "id": contracts.digest(payload),
        "sources": sorted(
            {
                str(e[k])
                for e in examples
                for k in (
                    "source_id",
                    "goal_id",
                    "task_id",
                    "candidate_sha",
                    "delivery_sha",
                )
                if e.get(k)
            }
        ),
        "evidence": sorted({e["evidence_digest"] for e in examples}),
        "examples": sorted({e["source_id"] for e in examples}),
    }
    if rebased:
        data["evidence_batch"] = contracts.digest(data["evidence"])
        data["id"] = contracts.digest([data["id"], data["evidence_batch"]])
    return data


def _read(row):
    payload = json.loads(row["payload"])
    p = {
        k: payload[k]
        for k in ("project", "config", "role", "method", "family", "body", "actions")
    }
    key = contracts.digest(p)
    if "evidence_batch" in payload:
        key = contracts.digest([key, contracts.digest(payload["evidence"])])
    if (
        key != row["id"]
        or payload["id"] != row["id"]
        or row["family"] != p["family"]
        or row["project"] != p["project"]
    ):
        raise ValueError("learning_content_drift")
    return payload


def _row(conn, repo, skill):
    row = conn.execute(
        "SELECT * FROM learn_skills WHERE project=? AND id=?", (repo, skill)
    ).fetchone()
    if row is None:
        raise ValueError("unknown_learning_candidate")
    return row


def _fallback(conn, repo, row, reason):
    _set(conn, repo, row["id"], "disabled", reason)
    parent = row["parent"]
    seen = {row["id"]}
    while parent and parent not in seen:
        seen.add(parent)
        prior = _row(conn, repo, parent)
        if prior["family"] != row["family"]:
            break
        if (
            prior["state"] == "retired"
            and _valid(prior, _examples(conn, repo))
            and not _retire_reason(conn, repo, prior)
        ):
            _set(conn, repo, parent, "active", "rollback")
            break
        parent = prior["parent"]


def _has_table(conn, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _revoke_running(conn, repo):
    conn.execute(
        """UPDATE learn_trials SET status='revoked'
        WHERE project=? AND status='running'""",
        (repo,),
    )
    if _has_table(conn, "learn_extractions"):
        conn.execute(
            """UPDATE learn_extractions SET status='revoked'
            WHERE project=? AND status='running'""",
            (repo,),
        )


def stop(store, repo, skill=None):
    repo = str(Path(repo).resolve())
    with store._tx() as conn:
        if not _policy(conn, repo):
            return
        if skill:
            exp_key = skill[4:] if isinstance(skill, str) and skill.startswith("exp:") else skill
            is_skill = (
                not (isinstance(skill, str) and skill.startswith("exp:"))
                and conn.execute(
                    "SELECT 1 FROM learn_skills WHERE project=? AND id=?", (repo, skill)
                ).fetchone()
                is not None
            )
            if is_skill:
                row = _row(conn, repo, skill)
                if row["state"] == "active":
                    _fallback(conn, repo, row, "manual")
                else:
                    _set(conn, repo, skill, "disabled", "manual")
            elif _has_table(conn, "learn_experiences"):
                from . import experience

                exp_row = conn.execute(
                    "SELECT * FROM learn_experiences WHERE project=? AND id=?",
                    (repo, exp_key),
                ).fetchone()
                if exp_row is None:
                    raise ValueError("unknown_learning_candidate")
                experience._apply_transition_in_conn(
                    conn, repo, exp_key, target_state="disabled", reason="manual"
                )
            else:
                raise ValueError("unknown_learning_candidate")
        else:
            _revoke_running(conn, repo)
            if _has_table(conn, "learn_queue"):
                conn.execute(
                    "UPDATE learn_queue SET state='revoked' WHERE project=? AND state='waiting'",
                    (repo,),
                )
            conn.execute("UPDATE learn_policy SET enabled=0 WHERE project=?", (repo,))
    if not skill:
        remember.configure(store, repo, False)


def _assisted_goals(conn, repo: str) -> set[str]:
    """Unified set of goals influenced by either legacy skills or 5.0 experiences (shadow excluded)."""
    used: set[str] = set()
    if _has_table(conn, "learn_uses"):
        used.update(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT goal FROM learn_uses WHERE project=? AND phase IN ('loaded','uncertain','matched','offered')",
                (repo,),
            )
            if r[0]
        )
    if _has_table(conn, "learn_experience_uses"):
        used.update(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT goal_id FROM learn_experience_uses WHERE project=? AND phase IN ('loaded','uncertain','matched','offered')",
                (repo,),
            )
            if r[0]
        )
    return used


def _examples(conn, repo):
    used = _assisted_goals(conn, repo)
    return [
        s
        for s in remember.sources(conn, repo)
        if s.get("goal_id") not in used
        and s.get("method") in _METHODS
        and s.get("action") in _MOVES
    ]


def _eligible(examples):
    return len({e["source_id"] for e in examples}) >= 2 or any(
        e.get("paired") is True for e in examples
    )


def _valid(row, examples):
    try:
        skill = _read(row)
        bound = [
            e
            for e in examples
            if e["method"] == skill["method"]
            and e["evidence_digest"] in skill["evidence"]
        ]
        # Reconstruct the candidate from independent facts. Editing any field
        # or removing an attributed receipt invalidates the entire version.
        # Skills recorded before 1.0.1 carry the legacy skill-name prefix in their body.
        return _eligible(bound) and any(
            _build(
                row["project"],
                skill,
                skill["method"],
                bound,
                rebased="evidence_batch" in skill,
                name_prefix=prefix,
            )
            == skill
            for prefix in (_legacy.SKILL_NAME_PREFIX, _legacy.LEGACY_SKILL_NAME_PREFIX)
        )
    except (ValueError, KeyError, TypeError):
        return False


def _counterexample(conn, repo, goal):
    # A comparison can test another proposed replacement. Check the exact
    # delivered SHA, plus explicit revocations and vetoes.
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remember_events'"
        ).fetchone()
        is None
    ):
        return False
    rem_cols = {str(c[1]) for c in conn.execute("PRAGMA table_info(remember_events)").fetchall()}
    if not ({"repo", "goal_id", "status"} <= rem_cols):
        return False
    if conn.execute(
        """SELECT 1 FROM remember_events WHERE repo=? AND goal_id=?
                AND status IN ('vetoed','revoked')""",
        (repo, goal),
    ).fetchone():
        return True
    has_rem_facts = {"kind", "facts"} <= rem_cols
    delivered = (
        {
            r[0]
            for r in conn.execute(
                """SELECT json_extract(facts,'$.candidate_sha')
                   FROM remember_events
                   WHERE repo=? AND goal_id=? AND kind='goal' AND status='verified'
                     AND json_valid(facts) AND json_type(facts,'$.candidate_sha')='text'""",
                (repo, goal),
            )
            if isinstance(r[0], str) and r[0]
        }
        if has_rem_facts
        else set()
    )
    has_goals_tbl = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='goals'"
        ).fetchone()
        is not None
    )
    if has_goals_tbl:
        goal_cols = {str(c[1]) for c in conn.execute("PRAGMA table_info(goals)").fetchall()}
        if {"repo_root", "goal_id", "phase", "final_json"} <= goal_cols:
            delivered.update(
                r[0]
                for r in conn.execute(
                    """SELECT json_extract(final_json,'$.receipt.candidate_commit')
                       FROM goals
                       WHERE repo_root=? AND goal_id=? AND phase='verified'
                         AND json_valid(final_json)
                         AND json_type(final_json,'$.receipt.candidate_commit')='text'""",
                    (repo, goal),
                )
                if isinstance(r[0], str) and r[0]
            )
    if not delivered or not has_rem_facts:
        return False
    for event in conn.execute(
        """SELECT status,facts FROM remember_events
        WHERE repo=? AND kind='correction' AND status='challenged' AND json_valid(facts)""",
        (repo,),
    ):
        try:
            facts = json.loads(event["facts"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(facts, dict):
            continue
        cand_sha = facts.get("candidate_sha")
        base_sha = facts.get("base_sha")
        if event["status"] == "challenged" and (
            (
                isinstance(cand_sha, str)
                and cand_sha in delivered
                and not facts.get("candidate_passed")
            )
            or (
                isinstance(base_sha, str)
                and base_sha in delivered
                and bool(facts.get("fixed") or facts.get("still_failing"))
            )
        ):
            return True
    return False


def _retire_reason(conn, repo, row):
    has_goals_tbl = _has_table(conn, "goals")
    if has_goals_tbl:
        uses = conn.execute(
            """SELECT u.goal,u.role,u.phase,u.outcome,u.created,a.status,g.phase AS goal_phase,g.start_key
            FROM learn_uses u
            LEFT JOIN attempts a ON a.attempt_id=u.dispatch
            LEFT JOIN goals g ON g.goal_id=u.goal
            WHERE u.project=? AND u.skill=?
              AND (u.phase='loaded' OR (u.phase IN ('matched','offered','uncertain') AND (u.outcome IN ('failed','cost_overrun','verified') OR u.role='planner')))
            ORDER BY u.created DESC,u.rowid DESC""",
            (repo, row["id"]),
        ).fetchall()
    else:
        uses = conn.execute(
            """SELECT u.goal,u.role,u.phase,u.outcome,u.created,a.status,NULL AS goal_phase,NULL AS start_key
            FROM learn_uses u
            LEFT JOIN attempts a ON a.attempt_id=u.dispatch
            WHERE u.project=? AND u.skill=?
              AND (u.phase='loaded' OR (u.phase IN ('matched','offered','uncertain') AND u.outcome IN ('failed','cost_overrun','verified')))
            ORDER BY u.created DESC,u.rowid DESC""",
            (repo, row["id"]),
        ).fetchall()
    if any(_counterexample(conn, repo, g) for g in {u["goal"] for u in uses}):
        return "counterexample"

    def _classify_use_terminal_state(u) -> str | None:
        st = u["status"]
        out = u["outcome"]
        if st in ("timed_out", "rejected", "failed") or out in ("failed", "cost_overrun"):
            return "failed"
        if st == "verified" or out in ("verified", "passed", "ok", "accepted", "succeeded"):
            return "verified"
        if u["role"] == "planner" and out in (None, "", "unknown"):
            gp = u["goal_phase"]
            if u["phase"] == "offered" and u["start_key"] is None:
                return None
            if gp == "verified":
                return "verified"
            if gp == "aborted":
                return "failed"
        return None

    completed_states = [s for s in (_classify_use_terminal_state(u) for u in uses) if s is not None]
    if len(completed_states) >= 2 and all(s == "failed" for s in completed_states[:2]):
        return "consecutive_failures"
    loaded_or_resolved = [u for u in uses if u["phase"] == "loaded" or _classify_use_terminal_state(u) is not None]
    if (
        not row["activated"]
        or time.time() - (loaded_or_resolved[0]["created"] if loaded_or_resolved else row["activated"]) > 30 * DAY
    ):
        return "idle"
    has_trusted_trial = False
    for tr in conn.execute(
        "SELECT * FROM learn_trials WHERE project=? AND skill=?",
        (repo, row["id"]),
    ):
        if trusted_trial_receipt_doc(tr, require_digest=True) is not None:
            has_trusted_trial = True
            break
    if not has_trusted_trial:
        return "missing_trial"
    return None


def _usable(conn, repo, row):
    return (
        row is not None
        and row["state"] == "active"
        and _valid(row, _examples(conn, repo))
        and not _retire_reason(conn, repo, row)
    )


def _audit(conn, repo, examples):
    rows = conn.execute(
        """SELECT * FROM learn_skills WHERE project=? AND state IN
        ('active','retired','candidate') ORDER BY state='active'""",
        (repo,),
    ).fetchall()
    for row in rows:
        state = row["state"]
        reason = None
        if not _valid(row, examples):
            reason = "evidence_or_content_changed"
        elif state == "candidate" and time.time() - row["created"] > 14 * DAY:
            reason = "expired_candidate"
        elif state in ("active", "retired"):
            reason = _retire_reason(conn, repo, row)
        if reason:
            if state == "active":
                _fallback(conn, repo, row, reason)
            else:
                _set(conn, repo, row["id"], "disabled", reason)


def _current(conn, repo, family):
    return conn.execute(
        "SELECT * FROM learn_skills WHERE project=? AND family=? AND state='active'",
        (repo, family),
    ).fetchone()


def _refresh(conn, repo, policy):
    conn.execute(
        """UPDATE learn_trials SET status='unknown'
        WHERE project=? AND status='running' AND expires<=?""",
        (repo, time.time()),
    )
    if _has_table(conn, "learn_uses") and _has_table(conn, "events"):
        # Only clear un-adopted planner offers when `goal.started` explicitly recorded a string
        # `$.adopted_offer` (Kapi 5.0+). Pre-5.0 historical `goal.started` events omitted
        # `adopted_offer` (`json_type IS NULL`) and MUST preserve `'offered'` attribution!
        conn.execute(
            """UPDATE learn_uses
               SET phase = 'not_sent'
               WHERE project=? AND role='planner' AND phase='offered'
                 AND (
                   SELECT json_type(ev.payload_json, '$.adopted_offer')
                   FROM events ev
                   WHERE ev.goal_id=learn_uses.goal AND ev.kind='goal.started'
                   ORDER BY ev.seq DESC LIMIT 1
                 ) = 'text'
                 AND (
                   SELECT json_extract(ev.payload_json, '$.adopted_offer')
                   FROM events ev
                   WHERE ev.goal_id=learn_uses.goal AND ev.kind='goal.started'
                   ORDER BY ev.seq DESC LIMIT 1
                 ) != learn_uses.dispatch""",
            (repo,),
        )
    conn.execute(
        """UPDATE learn_uses SET
        outcome=CASE
          WHEN outcome IN ('counterexample', 'cost_overrun') THEN outcome
          ELSE CASE (SELECT a.status FROM attempts a WHERE a.attempt_id=dispatch)
            WHEN 'verified' THEN 'verified' WHEN 'rejected' THEN 'failed'
            WHEN 'timed_out' THEN 'failed' WHEN 'failed' THEN 'failed' ELSE 'unknown' END
        END
        WHERE project=? AND role='worker' AND phase='loaded'""",
        (repo,),
    )
    if _has_table(conn, "learn_uses") and _has_table(conn, "goals"):
        conn.execute(
            """UPDATE learn_uses SET
               phase = CASE
                 WHEN phase = 'matched'
                      AND (SELECT g.phase FROM goals g WHERE g.goal_id=learn_uses.goal) IN ('verified', 'aborted')
                 THEN 'loaded'
                 WHEN phase = 'offered'
                      AND (SELECT g.start_key FROM goals g WHERE g.goal_id=learn_uses.goal) IS NOT NULL
                      AND (SELECT g.phase FROM goals g WHERE g.goal_id=learn_uses.goal) IN ('verified', 'aborted')
                 THEN 'loaded'
                 ELSE phase
               END,
               outcome = CASE
                 WHEN outcome IN ('counterexample', 'cost_overrun', 'failed') THEN outcome
                 WHEN (phase IN ('loaded', 'matched') OR (phase = 'offered' AND (SELECT g.start_key FROM goals g WHERE g.goal_id=learn_uses.goal) IS NOT NULL))
                      AND (SELECT g.phase FROM goals g WHERE g.goal_id=learn_uses.goal) = 'verified'
                 THEN 'verified'
                 WHEN (phase IN ('loaded', 'matched') OR (phase = 'offered' AND (SELECT g.start_key FROM goals g WHERE g.goal_id=learn_uses.goal) IS NOT NULL))
                      AND (SELECT g.phase FROM goals g WHERE g.goal_id=learn_uses.goal) = 'aborted'
                 THEN 'failed'
                 ELSE outcome
               END
               WHERE project=? AND role='planner' AND phase IN ('loaded', 'matched', 'offered', 'uncertain')""",
            (repo,),
        )
    for lu_row in conn.execute(
        """SELECT lu.dispatch, a.actual_usd, a.usage_source
           FROM learn_uses lu
           LEFT JOIN attempts a ON a.attempt_id = lu.dispatch
           WHERE lu.project=? AND lu.role='worker' AND lu.phase='loaded'""",
        (repo,),
    ).fetchall():
        meas_cost = (
            float(lu_row["actual_usd"])
            if (lu_row["actual_usd"] is not None and is_affirmative_measured_usage_source(lu_row["usage_source"]))
            else None
        )
        conn.execute(
            "UPDATE learn_uses SET cost=? WHERE project=? AND dispatch=? AND role='worker' AND phase='loaded'",
            (meas_cost, repo, lu_row["dispatch"]),
        )
    for use in conn.execute(
        """SELECT DISTINCT goal FROM learn_uses WHERE project=?
                            AND phase='loaded'""",
        (repo,),
    ).fetchall():
        if _counterexample(conn, repo, use["goal"]):
            conn.execute(
                """UPDATE learn_uses SET outcome='counterexample'
             WHERE project=? AND goal=? AND phase='loaded'""",
                (repo, use["goal"]),
            )
    examples = _examples(conn, repo)
    _audit(conn, repo, examples)
    created = []
    for method in _METHODS:
        rows = [s for s in examples if s["method"] == method]
        if not _eligible(rows):
            continue
        data = _build(repo, policy, method, rows)
        # Keep equal content bound to its original trial. Only a new
        # independently eligible batch after retraction can be tested anew.
        versions = conn.execute(
            "SELECT * FROM learn_skills WHERE project=? AND family=? ORDER BY created DESC,rowid DESC",
            (repo, data["family"]),
        )
        for version in versions:
            try:
                prior = _read(version)
            except (ValueError, KeyError, TypeError):
                if version["id"] == data["id"]:
                    data = None
                    break
                continue
            # A pre-1.0.1 version differs only by the legacy skill-name prefix.
            legacy_body = data["body"].replace(
                f"name: {_legacy.SKILL_NAME_PREFIX}{method}\n",
                f"name: {_legacy.LEGACY_SKILL_NAME_PREFIX}{method}\n",
                1,
            )
            if prior["body"] not in (data["body"], legacy_body):
                continue
            if version["reason"] != "evidence_or_content_changed" or set(
                prior["evidence"]
            ) <= set(data["evidence"]):
                data = None
            else:
                data = _build(repo, policy, method, rows, rebased=True)
            break
        if not data:
            continue
        old = _current(conn, repo, data["family"])
        cursor = conn.execute(
            """INSERT OR IGNORE INTO learn_skills VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                repo,
                data["id"],
                data["family"],
                json.dumps(data, sort_keys=True),
                "candidate",
                old["id"] if old else None,
                time.time(),
                None,
                "awaiting_trial",
            ),
        )
        if cursor.rowcount:
            created.append(data["id"])
    return created


def drain(store, repo=None):
    result = remember.drain(store, repo)
    result["created"] = []
    with store._ro() as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='learn_policy'"
        ).fetchone():
            return result
        projects = [
            r[0]
            for r in conn.execute("SELECT project FROM learn_policy WHERE enabled=1")
            if repo is None or r[0] == repo
        ]
    for project in projects:
        with store._tx() as conn:
            p = _active(conn, project)
            if p:
                result["created"].extend(_refresh(conn, project, p))
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='learn_experiences'"
                ).fetchone():
                    from . import experience

                    experience.audit_experiences(conn, project)
    return result


def status(store, repo):
    from . import learn_queue

    repo = str(Path(repo).resolve())
    with store._ro() as conn:
        p = _policy(conn, repo)
        if not p:
            return {"enabled": False, "candidates": []}
        skills = [
            dict(r)
            for r in conn.execute(
                "SELECT id,state,parent,created,activated,reason FROM learn_skills WHERE project=?",
                (repo,),
            )
        ]
        raw_trials = conn.execute("SELECT * FROM learn_trials WHERE project=?", (repo,)).fetchall()
        trial_summaries = [(tr, trial_billing_summary(tr)) for tr in raw_trials]
        trials = []
        for tr, tb in trial_summaries:
            rdoc = tb["result_doc"] if isinstance(tb["result_doc"], dict) else {}
            passed_val = rdoc.get("passed")
            trials.append(
                {
                    "digest": tr["digest"],
                    "skill": tr["skill"],
                    "status": tr["status"],
                    "reserved": tr["reserved"],
                    "actual": tr["actual"],
                    "started": tr["started"],
                    "expires": tr["expires"],
                    "reason": rdoc.get("reason"),
                    "metric": rdoc.get("metric"),
                    "passed": (1 if passed_val else 0) if isinstance(passed_val, bool) else passed_val,
                }
            )
        uses = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM learn_uses WHERE project=? ORDER BY created DESC LIMIT 100",
                (repo,),
            )
        ]
        totals = conn.execute(
            """SELECT TOTAL(cost),count(*) FILTER (WHERE cost IS NULL)
                 FROM learn_uses WHERE project=? AND phase NOT IN ('not_sent','offered')
                   AND NOT (role='planner' AND dispatch LIKE 'plan-%')""",
            (repo,),
        ).fetchone()
        matches = []
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='learn_matches'"
        ).fetchone():
            matches = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM learn_matches WHERE project=? ORDER BY seen DESC LIMIT 100",
                    (repo,),
                )
            ]
        now_ts = time.time()
        unresolved_reservations: list[dict] = []
        for tr, tb in trial_summaries:
            if tb["reconciliation_required"]:
                reconcilable = not (
                    tb["sql_actual"] is None
                    and tr["status"] in ("running", "revoked")
                    and float(tr["expires"] or 0.0) > now_ts
                )
                entry: dict = {
                    "id": tr["digest"],
                    "kind": "trial",
                    "status": tr["status"],
                    "reserved_usd": tb["reserved_usd"],
                    "expires": float(tr["expires"] or 0.0),
                    "reconcilable": reconcilable,
                }
                floor_v = tb["known_floor_usd"]
                if floor_v is not None and (tb["sql_actual"] is not None or floor_v > 0.0):
                    entry["known_lower_bound_usd"] = floor_v
                unresolved_reservations.append(entry)
        ext_used = 0.0
        ext_held = 0.0
        if _has_table(conn, "learn_extractions"):
            for er in conn.execute(
                "SELECT * FROM learn_extractions WHERE project=?",
                (repo,),
            ):
                eb = extraction_billing_summary(er)
                ext_used += float(eb["effective_usd"])
                if eb["reconciliation_required"]:
                    ext_held += max(0.0, eb["reserved_usd"] - eb["effective_usd"])
                    reconcilable = not (
                        eb["sql_actual"] is None
                        and er["status"] in ("running", "revoked")
                        and float(er["expires"] or 0.0) > now_ts
                    )
                    ext_entry: dict = {
                        "id": er["extraction_id"],
                        "kind": "extraction",
                        "status": er["status"],
                        "reserved_usd": eb["reserved_usd"],
                        "expires": float(er["expires"] or 0.0),
                        "reconcilable": reconcilable,
                    }
                    if eb["known_floor_usd"] is not None and (
                        eb["sql_actual"] is not None or eb["known_floor_usd"] > 0.0
                    ):
                        ext_entry["known_lower_bound_usd"] = eb["known_floor_usd"]
                    unresolved_reservations.append(ext_entry)
        return {
            **dict(p),
            "matches": matches,
            "enabled": bool(_active(conn, repo)),
            "candidates": skills,
            "queue": learn_queue.pending(conn, repo),
            "pending_events": conn.execute(
                "SELECT COUNT(*) " + remember._PENDING,
                {"repo": repo, "format": remember._FORMAT},
            ).fetchone()[0],
            "trials": trials,
            "unresolved_reservations": unresolved_reservations,
            "uses": uses,
            "used_usd": sum(tb["effective_usd"] for _tr, tb in trial_summaries) + ext_used,
            "held_usd": sum(
                max(0.0, tb["reserved_usd"] - tb["effective_usd"])
                for _tr, tb in trial_summaries
                if tb["reconciliation_required"]
            )
            + ext_held,
            "behavior": "unknown",
            "observed_dispatch_usd": totals[0],
            "observed_unsettled": totals[1],
        }


def describe(store, repo, skill):
    with store._ro() as conn:
        row = _row(conn, repo, skill)
        data = _read(row)
        related = [
            s["source_id"]
            for s in _examples(conn, repo)
            if s["method"] == data["method"] and s["action"] in data["actions"]
        ]
        return {
            "related_sources": sorted(set(related)),
            **data,
            "state": row["state"],
            "reason": row["reason"],
            "filename": "SKILL.md",
        }


def _matches(skill, task, role, config, *, contract=None):
    from . import experience_retrieval

    if experience_retrieval.is_readonly_task(task, contract=contract):
        return False
    return (
        skill["role"] == role
        and skill["config"] == config
        and skill["method"] == remember.method_for(task)
    )


def _verified_candidate(conn, repo, skill):
    policy = _active(conn, repo)
    if not policy:
        raise ValueError("learning_disabled")
    row = _row(conn, repo, skill)
    candidate = _read(row)
    current = _current(conn, repo, row["family"])
    if (
        row["state"] != "candidate"
        or (current["id"] if current else None) != row["parent"]
        or policy["config"] != candidate["config"]
        or policy["role"] != candidate["role"]
        or time.time() - row["created"] > 14 * DAY
    ):
        raise ValueError("stale_candidate")
    facts = _examples(conn, repo)
    if not _valid(row, facts) or (current and not _usable(conn, repo, current)):
        raise ValueError("learning_evidence_changed")
    originals = set()
    proj_gids: set[str] = set()
    proj_tids: set[str] = set()
    for example in facts:
        if example.get("goal_id"):
            proj_gids.add(str(example["goal_id"]))
        if example.get("task_id"):
            proj_tids.add(str(example["task_id"]))
    try:
        for rs_item in remember.sources(conn, repo):
            if isinstance(rs_item, dict):
                if isinstance(rs_item.get("goal_id"), str) and rs_item["goal_id"].strip():
                    proj_gids.add(rs_item["goal_id"].strip())
                if isinstance(rs_item.get("task_id"), str) and rs_item["task_id"].strip():
                    proj_tids.add(rs_item["task_id"].strip())
    except Exception:
        pass
    if (proj_gids or proj_tids) and _has_table(conn, "tasks"):
        tc_parts: list[str] = []
        tc_params: list[str] = []
        if proj_gids:
            gs_v = sorted(proj_gids)
            tc_parts.append(f"goal_id IN ({','.join('?' for _ in gs_v)})")
            tc_params.extend(gs_v)
        if proj_tids:
            ts_v = sorted(proj_tids)
            tc_parts.append(f"task_id IN ({','.join('?' for _ in ts_v)})")
            tc_params.extend(ts_v)
        for task in conn.execute(
            f"SELECT subject, description FROM tasks WHERE {' OR '.join(tc_parts)}",
            tuple(tc_params),
        ).fetchall():
            ts_s = str(task["subject"] or "").strip()
            td_s = str(task["description"] or "").strip()
            tf_s = f"{ts_s} {td_s}".strip()
            for s in (ts_s, td_s, tf_s):
                if s:
                    originals.add(s)
    candidate["source_tasks"] = sorted(originals)
    return policy, row, candidate, _read(current)["body"] if current else ""


def is_affirmative_measured_usage_source(val) -> bool:
    """Single canonical Python/SQLite provenance predicate rejecting empty, whitespace-only, reserved, or estimated sources."""
    return isinstance(val, str) and val.strip().lower() not in (
        "",
        "reserved",
        "estimated",
        "unknown",
        "unmeasured",
    )


def _safe_nonneg_float(val) -> tuple[bool, float | None]:
    """Parse finite non-negative numeric USD without raising OverflowError on oversized integers."""
    if val is None:
        return True, None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False, None
    try:
        fval = float(val)
    except (OverflowError, TypeError, ValueError):
        return False, None
    if not math.isfinite(fval) or fval < 0.0:
        return False, None
    return True, fval


def _parse_trial_result_object(raw_result) -> dict | None:
    """Decode a trial JSON receipt strictly into a dict (rejecting duplicate keys and recursion bombs)."""
    if not isinstance(raw_result, str) or not raw_result.strip():
        return None
    try:
        parsed = json.loads(raw_result, object_pairs_hook=oracle._object)
    except (TypeError, ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


_RETRYABLE_NON_SCORING_TRIAL_REASONS = frozenset(
    {
        "evaluation_infrastructure_error",
        "preflight_undispatched",
        "worktree_setup_failed",
        "model_identity_drift",
    }
)


def _recover_trial_metadata(raw_result) -> dict:
    """Losslessly salvage exposure identity and maximum numeric spend floors even across duplicate JSON keys."""

    def _multi_hook(pairs):
        return {"__multi_pairs__": list(pairs)}

    if not isinstance(raw_result, str) or not raw_result.strip():
        return {"recovered_doc": {}, "floors": [], "exposure_unrecoverable": True}
    try:
        top = json.loads(raw_result, object_pairs_hook=_multi_hook)
    except (TypeError, ValueError, RecursionError):
        return {"recovered_doc": {}, "floors": [], "exposure_unrecoverable": True}
    if not isinstance(top, dict) or "__multi_pairs__" not in top:
        return {"recovered_doc": {}, "floors": [], "exposure_unrecoverable": True}

    nested_duplicate_detected = False

    def _unwrap(val):
        nonlocal nested_duplicate_detected
        if isinstance(val, dict) and "__multi_pairs__" in val:
            raw_pairs = val["__multi_pairs__"]
            seen_nested: set[str] = set()
            for nk, _ in raw_pairs:
                if nk in seen_nested:
                    nested_duplicate_detected = True
                seen_nested.add(nk)
            return {k: _unwrap(v) for k, v in raw_pairs}
        if isinstance(val, list):
            return [_unwrap(x) for x in val]
        return val

    pairs = top["__multi_pairs__"]
    floors: list[float] = []
    exposure_keys = ("holdouts", "case_ids", "exposed_holdouts", "exposed_case_ids")
    exposure_lists_by_key: dict[str, list[Any]] = {ek: [] for ek in exposure_keys}
    seen_exposure_keys: set[str] = set()
    manifest_keys = ("cases_manifest", "negative_manifest")
    manifests_by_key: dict[str, list[Any]] = {mk: [] for mk in manifest_keys}
    seen_manifest_keys: set[str] = set()
    modes: list[Any] = []
    preempted_vals: list[Any] = []
    passed_vals: list[Any] = []
    scalars_by_key: dict[str, list[Any]] = {}

    for k, raw_v in pairs:
        v = _unwrap(raw_v)
        if k in ("known_lower_bound_usd", "known_usd", "total_usd"):
            ok_f, fv = _safe_nonneg_float(v)
            if ok_f and fv is not None:
                floors.append(fv)
        elif k in exposure_keys:
            seen_exposure_keys.add(k)
            exposure_lists_by_key[k].append(v)
        elif k in manifest_keys:
            seen_manifest_keys.add(k)
            manifests_by_key[k].append(v)
        elif k == "mode":
            modes.append(v)
        elif k == "preempted":
            preempted_vals.append(v)
        elif k == "passed":
            passed_vals.append(v)
        elif k in (
            "protocol",
            "digest",
            "reason",
            "experience_id",
            "experience_body_sha256",
            "worker_config",
            "incumbent_id",
            "incumbent_mode",
            "incumbent_body_sha256",
            "exposure_unrecoverable",
        ):
            scalars_by_key.setdefault(k, []).append(v)

    recovered: dict = {}
    exposure_corrupted = bool(nested_duplicate_detected)
    for sk, svals in scalars_by_key.items():
        if len(svals) > 1:
            exposure_corrupted = True
        if sk == "exposure_unrecoverable":
            if any(sv is True for sv in svals):
                recovered["exposure_unrecoverable"] = True
        elif svals and len(set(json.dumps(sv, sort_keys=True) for sv in svals)) == 1:
            recovered[sk] = svals[0]

    mode_valid = (
        len(modes) == 1
        and isinstance(modes[0], str)
        and modes[0] in ("trusted", "research", "diagnostic")
    )
    if len(modes) >= 1 and all(
        isinstance(m, str) and m in ("trusted", "research", "diagnostic") for m in modes
    ) and len(set(modes)) == 1:
        recovered["mode"] = modes[0]
        if len(modes) > 1:
            exposure_corrupted = True
    else:
        # Missing, non-string, unknown, or conflicting mode conservatively closes as trusted and unrecoverable!
        recovered["mode"] = "trusted"
        exposure_corrupted = True

    if len(preempted_vals) > 1 or any(type(pv) is not bool for pv in preempted_vals) or len(set(preempted_vals)) > 1:
        exposure_corrupted = True
    if len(passed_vals) > 1:
        exposure_corrupted = True
    if any(type(pv) is not bool for pv in passed_vals) or len(set(passed_vals)) > 1:
        exposure_corrupted = True
    elif passed_vals:
        recovered["passed"] = passed_vals[0]

    for ek_chk in seen_exposure_keys:
        if len(exposure_lists_by_key[ek_chk]) > 1:
            exposure_corrupted = True
    for mk_chk in seen_manifest_keys:
        if len(manifests_by_key[mk_chk]) > 1:
            exposure_corrupted = True

    is_preempted = False
    if preempted_vals and all(type(pv) is bool for pv in preempted_vals) and len(set(preempted_vals)) == 1:
        is_preempted = bool(preempted_vals[0] is True)
        if is_preempted and "reason" in scalars_by_key and recovered.get("reason") != "preempted_by_delivery":
            exposure_corrupted = True
        if (not is_preempted) and recovered.get("reason") == "preempted_by_delivery":
            exposure_corrupted = True
    elif not preempted_vals and recovered.get("reason") == "preempted_by_delivery":
        is_preempted = True
    if is_preempted and recovered.get("passed") is True:
        exposure_corrupted = True
    if is_preempted and not exposure_corrupted:
        recovered["preempted"] = True

    # Base plan `case_ids` and `holdouts` MUST preserve exact parallel index-aligned order!
    for pk in ("case_ids", "holdouts"):
        if pk not in seen_exposure_keys:
            continue
        ordered_candidates: list[tuple[str, ...]] = []
        for candidate_list in exposure_lists_by_key[pk]:
            if (
                not isinstance(candidate_list, list)
                or len(candidate_list) == 0
                or any(not isinstance(item, str) or not item.strip() for item in candidate_list)
            ):
                exposure_corrupted = True
            else:
                norm_seq = tuple(item.strip() for item in candidate_list)
                if pk == "case_ids" and len(set(norm_seq)) != len(norm_seq):
                    exposure_corrupted = True
                else:
                    ordered_candidates.append(norm_seq)
        if ordered_candidates and len(set(ordered_candidates)) == 1:
            recovered[pk] = list(ordered_candidates[0])
        else:
            exposure_corrupted = True

    for ek in ("exposed_holdouts", "exposed_case_ids"):
        if ek not in seen_exposure_keys:
            continue
        allow_empty = bool(
            is_preempted
            or (
                recovered.get("passed") is False
                and recovered.get("reason") in _RETRYABLE_NON_SCORING_TRIAL_REASONS
            )
        )
        exposed_sets: list[frozenset[str]] = []
        for candidate_list in exposure_lists_by_key[ek]:
            if (
                not isinstance(candidate_list, list)
                or (not allow_empty and len(candidate_list) == 0)
                or any(not isinstance(item, str) or not item.strip() for item in candidate_list)
            ):
                exposure_corrupted = True
            else:
                exposed_sets.append(frozenset(item.strip() for item in candidate_list))
        if exposed_sets and len(set(exposed_sets)) == 1:
            recovered[ek] = sorted(exposed_sets[0])
        else:
            exposure_corrupted = True

    has_base_plan_identity = ("holdouts" in recovered) and ("case_ids" in recovered)
    plan_pairs: list[tuple[str, str]] = []
    if has_base_plan_identity:
        if len(recovered["case_ids"]) != len(recovered["holdouts"]):
            exposure_corrupted = True
        else:
            plan_pairs = list(zip(recovered["case_ids"], recovered["holdouts"]))

    if seen_manifest_keys:
        if (
            "cases_manifest" not in seen_manifest_keys
            or "negative_manifest" not in seen_manifest_keys
            or len(manifests_by_key["cases_manifest"]) != 1
            or len(manifests_by_key["negative_manifest"]) != 1
            or not has_base_plan_identity
        ):
            exposure_corrupted = True
        else:
            cm = manifests_by_key["cases_manifest"][0]
            nm = manifests_by_key["negative_manifest"][0]
            if not isinstance(cm, list) or not isinstance(nm, list) or len(cm) == 0:
                exposure_corrupted = True
            else:
                manifest_pairs: list[tuple[str, str]] = []
                for entry in [*cm, *nm]:
                    if (
                        not isinstance(entry, dict)
                        or not isinstance(entry.get("case_id_sha256"), str)
                        or not entry["case_id_sha256"].strip()
                        or not isinstance(entry.get("holdout_sha256"), str)
                        or not entry["holdout_sha256"].strip()
                    ):
                        exposure_corrupted = True
                        break
                    ec_s = entry["case_id_sha256"].strip()
                    eh_s = entry["holdout_sha256"].strip()
                    for alias_key, req_sha in (
                        ("alias_case_id_shas", ec_s),
                        ("alias_holdout_shas", eh_s),
                        ("qualified_holdout_shas", eh_s),
                    ):
                        if alias_key in entry:
                            raw_aliases = entry.get(alias_key)
                            if (
                                not isinstance(raw_aliases, list)
                                or len(raw_aliases) == 0
                                or any(not isinstance(a, str) or not a.strip() for a in raw_aliases)
                                or req_sha not in {a.strip() for a in raw_aliases}
                            ):
                                exposure_corrupted = True
                                break
                    if exposure_corrupted:
                        break
                    manifest_pairs.append((ec_s, eh_s))
                if not exposure_corrupted and manifest_pairs != plan_pairs:
                    exposure_corrupted = True
                if not exposure_corrupted:
                    recovered["cases_manifest"] = cm
                    recovered["negative_manifest"] = nm

    is_builtin_eval_proto = bool(
        "protocol" in scalars_by_key
        or (
            isinstance(recovered.get("protocol"), str)
            and _legacy.is_builtin_eval_protocol(recovered["protocol"])
        )
    )
    if is_builtin_eval_proto:
        if (
            not isinstance(recovered.get("protocol"), str)
            or not _legacy.is_builtin_eval_protocol(recovered["protocol"])
            or "cases_manifest" not in seen_manifest_keys
            or "negative_manifest" not in seen_manifest_keys
        ):
            exposure_corrupted = True
        is_terminal_receipt = bool(passed_vals or preempted_vals or "reason" in scalars_by_key)
        if is_terminal_receipt and (
            "exposed_holdouts" not in seen_exposure_keys
            or "exposed_case_ids" not in seen_exposure_keys
        ):
            exposure_corrupted = True

    has_any_exposed_key = ("exposed_holdouts" in seen_exposure_keys) or ("exposed_case_ids" in seen_exposure_keys)
    if has_any_exposed_key:
        if (
            "exposed_holdouts" not in recovered
            or "exposed_case_ids" not in recovered
            or not has_base_plan_identity
            or not plan_pairs
        ):
            exposure_corrupted = True
        else:
            eh_set = set(recovered["exposed_holdouts"])
            ec_set = set(recovered["exposed_case_ids"])
            plan_c_set = set(recovered["case_ids"])
            plan_h_set = set(recovered["holdouts"])
            # Exposed case and holdout dimensions are recorded in lockstep along the sealed plan pairs:
            # validate emptiness symmetry, subset containment, and exact paired correspondence f(E_C) == E_H!
            if (len(eh_set) == 0) != (len(ec_set) == 0):
                exposure_corrupted = True
            if not (ec_set <= plan_c_set) or not (eh_set <= plan_h_set):
                exposure_corrupted = True
            expected_eh = {h for (c, h) in plan_pairs if c in ec_set}
            if eh_set != expected_eh:
                exposure_corrupted = True
            if len(plan_h_set) == len(plan_pairs):
                expected_ec = {c for (c, h) in plan_pairs if h in eh_set}
                if ec_set != expected_ec:
                    exposure_corrupted = True
            if recovered.get("passed") is True and (ec_set != plan_c_set or eh_set != plan_h_set):
                exposure_corrupted = True
    exposure_unrecoverable = bool(
        recovered.get("exposure_unrecoverable") is True
        or not mode_valid
        or exposure_corrupted
        or not has_base_plan_identity
    )
    return {
        "recovered_doc": recovered,
        "floors": floors,
        "exposure_unrecoverable": exposure_unrecoverable,
    }


def trial_billing_summary(row) -> dict:
    """Authoritative single-source interpretation of a persisted ``learn_trials`` row."""
    act_ok, sql_actual = _safe_nonneg_float(row["actual"])
    res_ok, raw_reserved = _safe_nonneg_float(row["reserved"])
    reserved_usd = raw_reserved if (res_ok and raw_reserved is not None) else 0.0
    rdoc = _parse_trial_result_object(row["result"])
    json_valid = rdoc is not None
    floors: list[float] = []
    if sql_actual is not None:
        floors.append(sql_actual)
    json_understated = False
    json_total_mismatch = False
    json_invalid_amount = False
    if json_valid:
        assert rdoc is not None
        for key in ("known_lower_bound_usd", "known_usd", "total_usd"):
            if key not in rdoc:
                continue
            kv = rdoc.get(key)
            if kv is None:
                if key == "total_usd":
                    json_invalid_amount = True
                continue
            kv_ok, fkv = _safe_nonneg_float(kv)
            if not kv_ok or fkv is None:
                json_invalid_amount = True
                continue
            floors.append(fkv)
            if sql_actual is not None and fkv > sql_actual + 1e-9:
                json_understated = True
            if key == "total_usd" and sql_actual is not None and abs(fkv - sql_actual) > 1e-9:
                json_total_mismatch = True
    else:
        floors.extend(_recover_trial_metadata(row["result"])["floors"])
    known_floor = max(floors) if floors else None
    explicit_cost_flag_invalid = bool(
        rdoc is not None and "cost_complete" in rdoc and rdoc.get("cost_complete") is not True
    )
    raw_u_src = rdoc.get("usage_source") if (rdoc is not None and "usage_source" in rdoc) else None
    explicit_usage_invalid = bool(
        rdoc is not None
        and (
            ("usage_source" in rdoc and not is_affirmative_measured_usage_source(raw_u_src))
            or ("protocol" in rdoc and "usage_source" not in rdoc)
        )
    )
    explicit_incomplete = bool(
        not act_ok
        or not res_ok
        or not json_valid
        or explicit_cost_flag_invalid
        or explicit_usage_invalid
        or json_understated
        or json_total_mismatch
        or json_invalid_amount
    )
    status_s = str(row["status"] or "")
    is_complete = bool(
        sql_actual is not None
        and status_s in ("settled", "reconciled")
        and not explicit_incomplete
    )
    effective_usd = known_floor if known_floor is not None else 0.0
    trusted_settled_within_budget = bool(
        is_complete
        and status_s == "settled"
        and effective_usd <= reserved_usd + 1e-9
    )
    return {
        "sql_actual": sql_actual,
        "reserved_usd": reserved_usd,
        "known_floor_usd": known_floor,
        "effective_usd": effective_usd,
        "cost_complete": is_complete,
        "reconciliation_required": not is_complete,
        "trusted_settled_within_budget": trusted_settled_within_budget,
        "result_doc": rdoc if json_valid else None,
    }


def checkpoint_trial_progress_in_conn(
    conn,
    *,
    repo_root: str,
    trial_digest: str,
    prog_doc: dict,
    known_floor_usd: float,
) -> None:
    """Persist monotonic running trial floor and reopen prematurely reconciled rows when late charges exceed ``actual``."""
    trow = conn.execute(
        "SELECT * FROM learn_trials WHERE project=? AND digest=?",
        (repo_root, trial_digest),
    ).fetchone()
    if trow is None:
        return
    tb = trial_billing_summary(trow)
    rec_meta = _recover_trial_metadata(trow["result"])
    prior_rdoc = tb["result_doc"] if isinstance(tb["result_doc"], dict) else rec_meta["recovered_doc"]
    prior_floor = tb["known_floor_usd"] or 0.0
    prior_actual = tb["sql_actual"]
    eff_floor = round(max(float(known_floor_usd), prior_floor, prior_actual or 0.0), 8)
    merged_cases = sorted(
        {str(x) for x in (prog_doc.get("exposed_case_ids") or ()) if isinstance(x, str)}
        | {str(x) for x in (prior_rdoc.get("exposed_case_ids") or ()) if isinstance(x, str)}
    )
    merged_holdouts = sorted(
        {str(x) for x in (prog_doc.get("exposed_holdouts") or ()) if isinstance(x, str)}
        | {str(x) for x in (prior_rdoc.get("exposed_holdouts") or ()) if isinstance(x, str)}
    )
    was_reopened = bool(prior_rdoc.get("reopened_after_reconcile"))
    prog_cost_incomplete = (
        prog_doc.get("cost_complete") is False
        or (
            "usage_source" in prog_doc
            and not is_affirmative_measured_usage_source(prog_doc.get("usage_source"))
        )
    )
    if trow["actual"] is None:
        next_doc = {
            **prog_doc,
            "known_lower_bound_usd": eff_floor,
            "exposed_case_ids": merged_cases,
            "exposed_holdouts": merged_holdouts,
        }
        if was_reopened or prog_cost_incomplete:
            next_doc["total_usd"] = None
            next_doc["cost_complete"] = False
            next_doc["usage_source"] = "reserved"
        if was_reopened:
            next_doc["reopened_after_reconcile"] = True
        conn.execute(
            "UPDATE learn_trials SET result=? WHERE project=? AND digest=? AND actual IS NULL",
            (json.dumps(next_doc, allow_nan=False), repo_root, trial_digest),
        )
        return
    if prog_cost_incomplete or float(known_floor_usd) > (prior_actual if prior_actual is not None else -1.0) + 1e-9:
        reopen_doc = {
            **prog_doc,
            "total_usd": None,
            "known_lower_bound_usd": eff_floor,
            "cost_complete": False,
            "usage_source": "reserved",
            "exposed_case_ids": merged_cases,
            "exposed_holdouts": merged_holdouts,
            "reopened_after_reconcile": True,
        }
        reopen_doc.pop("passed", None)
        reopen_doc.pop("reason", None)
        if rec_meta["exposure_unrecoverable"]:
            reopen_doc.pop("cases_manifest", None)
            reopen_doc.pop("negative_manifest", None)
            reopen_doc["exposure_unrecoverable"] = True
        conn.execute(
            "UPDATE learn_trials SET status='unknown', actual=NULL, result=? WHERE project=? AND digest=?",
            (json.dumps(reopen_doc, allow_nan=False), repo_root, trial_digest),
        )
    elif not rec_meta["exposure_unrecoverable"] and isinstance(tb["result_doc"], dict):
        prev_c = sorted({str(x) for x in (prior_rdoc.get("exposed_case_ids") or ()) if isinstance(x, str)})
        prev_h = sorted({str(x) for x in (prior_rdoc.get("exposed_holdouts") or ()) if isinstance(x, str)})
        if merged_cases != prev_c or merged_holdouts != prev_h:
            exp_upd = {
                **tb["result_doc"],
                "exposed_case_ids": merged_cases,
                "exposed_holdouts": merged_holdouts,
            }
            if "terminal_digest" in exp_upd:
                exp_upd["terminal_digest"] = compute_terminal_eval_digest(exp_upd)
            conn.execute(
                "UPDATE learn_trials SET result=? WHERE project=? AND digest=?",
                (json.dumps(exp_upd, allow_nan=False), repo_root, trial_digest),
            )


def settle_or_reopen_trial_in_conn(
    conn,
    *,
    repo_root: str,
    trial_digest: str,
    target_status: str,
    sql_actual: float | None,
    known_floor_usd: float,
    terminal_doc: dict,
) -> None:
    """Settle an active/unsettled trial or reopen a prematurely reconciled row when late spend exceeds ``actual``."""
    trow = conn.execute(
        "SELECT * FROM learn_trials WHERE project=? AND digest=?",
        (repo_root, trial_digest),
    ).fetchone()
    if trow is None:
        return
    tb = trial_billing_summary(trow)
    rec_meta = _recover_trial_metadata(trow["result"])
    prior_rdoc = tb["result_doc"] if isinstance(tb["result_doc"], dict) else rec_meta["recovered_doc"]
    prior_floor = tb["known_floor_usd"] or 0.0
    prior_actual = tb["sql_actual"]
    was_reconciled = (str(trow["status"] or "") == "reconciled") or bool(prior_rdoc.get("reopened_after_reconcile"))
    has_exposed_fields = ("exposed_case_ids" in terminal_doc) or ("exposed_case_ids" in prior_rdoc)
    merged_cases = sorted(
        {str(x) for x in (terminal_doc.get("exposed_case_ids") or ()) if isinstance(x, str)}
        | {str(x) for x in (prior_rdoc.get("exposed_case_ids") or ()) if isinstance(x, str)}
    )
    merged_holdouts = sorted(
        {str(x) for x in (terminal_doc.get("exposed_holdouts") or ()) if isinstance(x, str)}
        | {str(x) for x in (prior_rdoc.get("exposed_holdouts") or ()) if isinstance(x, str)}
    )
    eff_floor = round(
        max(
            float(known_floor_usd),
            float(sql_actual) if sql_actual is not None else 0.0,
            prior_floor,
            prior_actual or 0.0,
        ),
        8,
    )
    if trow["actual"] is None and not was_reconciled:
        out_doc = dict(terminal_doc)
        eff_sql_actual = round(max(float(sql_actual), eff_floor), 8) if sql_actual is not None else None
        doc_changed = False
        if has_exposed_fields and (
            out_doc.get("exposed_case_ids") != merged_cases or out_doc.get("exposed_holdouts") != merged_holdouts
        ):
            out_doc["exposed_case_ids"] = merged_cases
            out_doc["exposed_holdouts"] = merged_holdouts
            doc_changed = True
        if "known_lower_bound_usd" in out_doc and float(out_doc.get("known_lower_bound_usd") or 0.0) + 1e-9 < eff_floor:
            out_doc["known_lower_bound_usd"] = eff_floor
            doc_changed = True
        if eff_sql_actual is not None and out_doc.get("total_usd") is not None and abs(float(out_doc["total_usd"]) - eff_sql_actual) > 1e-9:
            out_doc["total_usd"] = eff_sql_actual
            doc_changed = True
        if doc_changed and "terminal_digest" in out_doc:
            out_doc["terminal_digest"] = compute_terminal_eval_digest(out_doc)
        conn.execute(
            "UPDATE learn_trials SET status=?, actual=?, result=? WHERE project=? AND digest=? AND actual IS NULL",
            (target_status, eff_sql_actual, json.dumps(out_doc, allow_nan=False), repo_root, trial_digest),
        )
        return
    late_charge_exceeds = (
        float(known_floor_usd) > (prior_actual if prior_actual is not None else -1.0) + 1e-9
        or (sql_actual is not None and float(sql_actual) > (prior_actual if prior_actual is not None else -1.0) + 1e-9)
    )
    late_cost_incomplete = (
        target_status == "unknown"
        or sql_actual is None
        or terminal_doc.get("cost_complete") is False
        or (
            "usage_source" in terminal_doc
            and not is_affirmative_measured_usage_source(terminal_doc.get("usage_source"))
        )
    )
    if trow["actual"] is None or late_charge_exceeds or late_cost_incomplete:
        reopen_doc = {
            **terminal_doc,
            "passed": False,
            "total_usd": None,
            "known_lower_bound_usd": eff_floor,
            "cost_complete": False,
            "usage_source": "reserved",
            "reopened_after_reconcile": True,
        }
        if has_exposed_fields:
            reopen_doc["exposed_case_ids"] = merged_cases
            reopen_doc["exposed_holdouts"] = merged_holdouts
        if "known_usd" in reopen_doc:
            reopen_doc["known_usd"] = eff_floor
        if rec_meta["exposure_unrecoverable"]:
            reopen_doc.pop("cases_manifest", None)
            reopen_doc.pop("negative_manifest", None)
            reopen_doc["exposure_unrecoverable"] = True
        if "terminal_digest" in reopen_doc:
            reopen_doc["terminal_digest"] = compute_terminal_eval_digest(reopen_doc)
        conn.execute(
            "UPDATE learn_trials SET status='unknown', actual=NULL, result=? WHERE project=? AND digest=?",
            (json.dumps(reopen_doc, allow_nan=False), repo_root, trial_digest),
        )
    elif has_exposed_fields and not rec_meta["exposure_unrecoverable"] and isinstance(tb["result_doc"], dict):
        prev_c = sorted({str(x) for x in (prior_rdoc.get("exposed_case_ids") or ()) if isinstance(x, str)})
        prev_h = sorted({str(x) for x in (prior_rdoc.get("exposed_holdouts") or ()) if isinstance(x, str)})
        if merged_cases != prev_c or merged_holdouts != prev_h:
            exp_upd = {
                **tb["result_doc"],
                "exposed_case_ids": merged_cases,
                "exposed_holdouts": merged_holdouts,
            }
            if "terminal_digest" in exp_upd:
                exp_upd["terminal_digest"] = compute_terminal_eval_digest(exp_upd)
            conn.execute(
                "UPDATE learn_trials SET result=? WHERE project=? AND digest=?",
                (json.dumps(exp_upd, allow_nan=False), repo_root, trial_digest),
            )


BUILTIN_EVAL_PROTOCOL = _legacy.BUILTIN_EVAL_PROTOCOL_PREFIX + "-v3"
SEALED_EVAL_PLAN_KEYS = (
    "protocol",
    "run_nonce",
    "project",
    "config",
    "worker_config",
    "role",
    "experience_id",
    "experience_body_sha256",
    "capability_binding",
    "incumbent_id",
    "incumbent_mode",
    "incumbent_body_sha256",
    "gate1_digest",
    "cold_start",
    "arms",
    "cases_manifest",
    "negative_manifest",
    "case_ids",
    "holdouts",
    "attempts",
    "max_usd",
    "timeout_s",
    "mode",
    "metric",
    "max_delivery_spend_ratio",
    "bootstrap_allowance_usd",
)
LEGACY_SKILL_TRIAL_PLAN_KEYS = (
    "trial_id",
    "digest",
    "suite_digest",
    "body_sha256",
    "baseline_sha256",
    "case_ids",
    "holdouts",
    "attempts",
    "max_usd",
    "timeout_s",
    "role",
    "config",
    "metric",
)
TERMINAL_EVAL_EVIDENCE_KEYS = (
    "digest",
    "passed",
    "reason",
    "preempted",
    "exposed_case_ids",
    "exposed_holdouts",
    "total_usd",
    "known_lower_bound_usd",
    "cost_complete",
    "usage_source",
    "recommended_arm",
    "effectiveness",
    "gate1",
)


def compute_terminal_eval_digest(doc: dict) -> str:
    """Cryptographically bind terminal Gate 2 verdict, effectiveness, exposure, and billing."""
    return contracts.digest({k: doc.get(k) for k in TERMINAL_EVAL_EVIDENCE_KEYS})


def _validate_trusted_effectiveness_doc(rdoc: dict) -> bool:
    """Verify Gate 2 effectiveness statistics, hard invariants, primary effect, and recommended_arm consistency."""
    rec_arm = rdoc.get("recommended_arm")
    arms_list = rdoc.get("arms")
    cold_start = rdoc.get("cold_start")
    cases_manifest = rdoc.get("cases_manifest")
    eff = rdoc.get("effectiveness")
    if (
        rec_arm not in ("skill", "skill_tool")
        or not isinstance(arms_list, list)
        or not arms_list
        or rec_arm not in arms_list
        or type(cold_start) is not bool
        or not isinstance(cases_manifest, list)
        or len(cases_manifest) < 1
        or not isinstance(eff, dict)
    ):
        return False
    if rec_arm == "skill_tool" and not isinstance(rdoc.get("capability_binding"), dict):
        return False
    if cold_start and "previous" in arms_list:
        return False
    if not cold_start and "previous" not in arms_list:
        return False
    if "none" not in arms_list or "skill" not in arms_list:
        return False
    n_cases = len(cases_manifest)
    if (
        eff.get("cold_start") is not cold_start
        or type(eff.get("cases")) is not int
        or eff["cases"] != n_cases
        or eff.get("recommended_arm") != rec_arm
        or type(eff.get("tool_incremental_gain")) is not bool
    ):
        return False
    if rec_arm == "skill_tool" and eff["tool_incremental_gain"] is not True:
        return False

    arms_map = eff.get("arms")
    if not isinstance(arms_map, dict) or set(arms_map) != set(arms_list):
        return False
    for _arm_name, st in arms_map.items():
        if not isinstance(st, dict):
            return False
        if (
            type(st.get("passed")) is not int
            or not (0 <= st["passed"] <= n_cases)
            or type(st.get("repair_cycles")) is not int
            or st["repair_cycles"] < 0
            or type(st.get("critical_regressions")) is not int
            or st["critical_regressions"] < 0
            or type(st.get("regressions")) is not int
            or st["regressions"] < 0
        ):
            return False
        if "check_regressions" in st and (
            type(st["check_regressions"]) is not int or st["check_regressions"] < 0
        ):
            return False
        ok_c, fc = _safe_nonneg_float(st.get("cost_usd"))
        ok_d, fd = _safe_nonneg_float(st.get("duration_sec"))
        if not ok_c or fc is None or not ok_d or fd is None:
            return False

    req_controls = ("none",) if cold_start else ("none", "previous")
    if any(arms_map[ca]["critical_regressions"] != 0 for ca in req_controls):
        return False
    cand = arms_map[rec_arm]
    if (
        cand["critical_regressions"] != 0
        or cand["regressions"] != 0
        or cand.get("check_regressions", 0) != 0
    ):
        return False
    ctrl = arms_map["none" if cold_start else "previous"]
    raw_pass_lift = (cand["passed"] - ctrl["passed"]) / n_cases
    raw_repair_red = (
        (ctrl["repair_cycles"] - cand["repair_cycles"]) / ctrl["repair_cycles"]
        if ctrl["repair_cycles"] > 0
        else 0.0
    )
    raw_cost_red = (
        (float(ctrl["cost_usd"]) - float(cand["cost_usd"])) / float(ctrl["cost_usd"])
        if float(ctrl["cost_usd"]) > 1e-9
        else 0.0
    )
    raw_time_red = (
        (float(ctrl["duration_sec"]) - float(cand["duration_sec"])) / float(ctrl["duration_sec"])
        if float(ctrl["duration_sec"]) > 1e-9
        else 0.0
    )
    same_or_better = cand["passed"] > 0 and cand["passed"] >= ctrl["passed"]
    primary_ok = (
        raw_pass_lift >= 0.15 - 1e-12
        or (same_or_better and raw_repair_red >= 0.25 - 1e-12)
        or (same_or_better and raw_cost_red >= 0.20 - 1e-12)
        or (same_or_better and raw_time_red >= 0.20 - 1e-12)
    )
    if not primary_ok:
        return False

    decisions = eff.get("decisions")
    if not isinstance(decisions, dict) or rec_arm not in decisions:
        return False
    expected_dec_keys = {"skill", "skill_tool"} if "skill_tool" in arms_list else {"skill"}
    if not expected_dec_keys <= set(decisions):
        return False
    rec_dec = decisions[rec_arm]
    if (
        not isinstance(rec_dec, dict)
        or rec_dec.get("hard_invariants_passed") is not True
        or rec_dec.get("primary_effect_met") is not True
    ):
        return False
    if rec_arm == "skill_tool":
        sk = arms_map["skill"]
        tool_beats_skill = cand["passed"] > sk["passed"] or (
            cand["passed"] == sk["passed"]
            and (
                cand["repair_cycles"] < sk["repair_cycles"]
                or float(cand["cost_usd"]) + 1e-9 < float(sk["cost_usd"])
                or float(cand["duration_sec"]) + 1e-9 < float(sk["duration_sec"])
            )
        )
        if not tool_beats_skill:
            return False
    return True


def trusted_trial_receipt_doc(
    row, *, for_experience: bool = False, require_digest: bool = False
) -> dict | None:
    """Authoritative validator for passing trusted-trial evidence across 5.0 and 4.2 consumers.

    - Kapi 5.0 built-in evaluations (``for_experience=True`` or ``"protocol" in rdoc``) MUST supply
      the complete ``kapi-5-builtin-eval-v3`` schema (manifests, explicit exposure arrays, Gate 1
      digest, effectiveness report) AND match the recomputed canonical ``SEALED_EVAL_PLAN_KEYS`` digest.
    - Legacy 4.2 ``learn_skills`` trials (``for_experience=False`` and no ``"protocol"``) follow a
      dedicated explicit compatibility check over ``LEGACY_SKILL_TRIAL_PLAN_KEYS``.
    """
    tb = trial_billing_summary(row)
    if not tb["trusted_settled_within_budget"]:
        return None
    rdoc = tb["result_doc"]
    if (
        not isinstance(rdoc, dict)
        or rdoc.get("passed") is not True
        or rdoc.get("mode") != "trusted"
        or rdoc.get("preempted") is True
        or rdoc.get("reason") == "preempted_by_delivery"
        or rdoc.get("exposure_unrecoverable") is True
    ):
        return None
    rec_meta = _recover_trial_metadata(row["result"])
    if rec_meta["exposure_unrecoverable"]:
        return None

    row_keys = set(row.keys()) if hasattr(row, "keys") else set()
    has_row_digest = "digest" in row_keys
    has_row_skill = "skill" in row_keys
    has_row_project = "project" in row_keys
    has_row_reserved = "reserved" in row_keys

    if for_experience or "protocol" in rdoc:
        if rdoc.get("protocol") not in _legacy.builtin_eval_protocols(BUILTIN_EVAL_PROTOCOL):
            return None
        required_terminal_keys = (
            *SEALED_EVAL_PLAN_KEYS,
            "digest",
            "terminal_digest",
            "exposed_case_ids",
            "exposed_holdouts",
            "preempted",
            "cost_complete",
            "usage_source",
            "recommended_arm",
            "effectiveness",
            "gate1",
        )
        if not all(k in rdoc for k in required_terminal_keys):
            return None
        if (
            rdoc.get("cost_complete") is not True
            or not is_affirmative_measured_usage_source(rdoc.get("usage_source"))
            or rdoc.get("preempted") is not False
            or not isinstance(rdoc.get("effectiveness"), dict)
            or not isinstance(rdoc.get("gate1"), dict)
            or rdoc["gate1"].get("passed") is not True
            or not _validate_trusted_effectiveness_doc(rdoc)
        ):
            return None
        try:
            expected_plan_digest = contracts.digest({k: rdoc[k] for k in SEALED_EVAL_PLAN_KEYS})
            g1_body = {k: v for k, v in rdoc["gate1"].items() if k != "digest"}
            expected_g1_digest = contracts.digest(g1_body)
            expected_term_digest = compute_terminal_eval_digest(rdoc)
            ok_max, max_usd_val = _safe_nonneg_float(rdoc.get("max_usd"))
        except Exception:
            return None
        if not ok_max or max_usd_val is None:
            return None
        if not isinstance(rdoc.get("digest"), str) or rdoc["digest"] != expected_plan_digest:
            return None
        if not isinstance(rdoc.get("terminal_digest"), str) or rdoc["terminal_digest"] != expected_term_digest:
            return None
        if has_row_digest and row["digest"] != expected_plan_digest:
            return None
        if has_row_skill and rdoc.get("experience_id") != row["skill"]:
            return None
        if has_row_project and rdoc.get("project") != row["project"]:
            return None
        if has_row_reserved and abs(max_usd_val - float(row["reserved"])) > 1e-6:
            return None
        if (
            rdoc["gate1"].get("digest") != expected_g1_digest
            or rdoc.get("gate1_digest") != expected_g1_digest
        ):
            return None
        return rdoc

    # Explicit 4.2 legacy `skill-trial-v1` compatibility path (`for_experience=False` only)
    if not all(k in rdoc for k in LEGACY_SKILL_TRIAL_PLAN_KEYS):
        return None
    if not isinstance(rdoc.get("digest"), str) or not rdoc["digest"].strip():
        return None
    if rdoc.get("trial_id") != rdoc["digest"]:
        return None
    if (require_digest or has_row_digest) and has_row_digest and rdoc["digest"] != row["digest"]:
        return None
    ok_leg_max, leg_max_usd = _safe_nonneg_float(rdoc.get("max_usd"))
    if not ok_leg_max or leg_max_usd is None:
        return None
    if has_row_reserved and abs(leg_max_usd - float(row["reserved"])) > 1e-6:
        return None
    return rdoc


def _trial_known_floor_usd(row) -> float | None:
    """Return the greatest valid known lower-bound USD across SQL actual and JSON trial receipts."""
    return trial_billing_summary(row)["known_floor_usd"]


def _trial_is_incomplete_bound(row) -> bool:
    """Return True when a trial has non-null SQL actual whose final billing remains incomplete."""
    tb = trial_billing_summary(row)
    return bool(tb["sql_actual"] is not None and tb["reconciliation_required"])


def extraction_billing_summary(row) -> dict:
    """Single source of truth for learn_extractions billing, lower bounds, and reconciliation status."""
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    raw_res = row["reserved_usd"] if "reserved_usd" in keys else 0.0
    reserved_usd = (
        float(raw_res)
        if (
            raw_res is not None
            and type(raw_res) in (int, float)
            and math.isfinite(float(raw_res))
            and float(raw_res) >= 0.0
        )
        else 0.0
    )
    raw_act = row["actual_usd"] if "actual_usd" in keys else None
    sql_actual: float | None = None
    act_malformed = False
    if raw_act is not None:
        if type(raw_act) in (int, float) and math.isfinite(float(raw_act)) and float(raw_act) >= 0.0:
            sql_actual = float(raw_act)
        else:
            act_malformed = True
    raw_kn = row["known_usd"] if "known_usd" in keys else None
    known_floor: float | None = None
    kn_malformed = False
    if raw_kn is not None:
        if type(raw_kn) in (int, float) and math.isfinite(float(raw_kn)) and float(raw_kn) >= 0.0:
            known_floor = float(raw_kn)
        else:
            kn_malformed = True
    below_floor = (
        sql_actual is not None
        and known_floor is not None
        and sql_actual + 1e-9 < known_floor
    )
    reconciliation_required = bool(
        sql_actual is None or act_malformed or kn_malformed or below_floor
    )
    effective_usd = max(sql_actual or 0.0, known_floor or 0.0)
    return {
        "reserved_usd": reserved_usd,
        "sql_actual": sql_actual,
        "known_floor_usd": known_floor,
        "effective_usd": effective_usd,
        "reconciliation_required": reconciliation_required,
        "cost_complete": not reconciliation_required,
    }


def _ledger_totals_in_conn(conn, repo: str, now: float, *, window_days: float = 30.0) -> dict:
    """Shared transaction-local expenditure ledger across trials AND extractions."""
    day = int(now // DAY) * DAY
    window_since = now - float(window_days) * DAY
    total_used = 0.0
    daily_used = 0.0
    window_used = 0.0
    reconciliation_required = False
    per_skill: dict[str, float] = {}

    if _has_table(conn, "learn_trials"):
        for r in conn.execute("SELECT * FROM learn_trials WHERE project=?", (repo,)):
            tb = trial_billing_summary(r)
            if tb["reconciliation_required"]:
                reconciliation_required = True
            val = float(tb["effective_usd"])
            if tb["sql_actual"] is None and val <= 0.0:
                continue
            started = float(r["started"])
            total_used += val
            if started >= day:
                daily_used += val
            if started >= window_since:
                window_used += val
            sk = str(r["skill"])
            per_skill[sk] = per_skill.get(sk, 0.0) + val

    if _has_table(conn, "learn_extractions"):
        for r in conn.execute(
            "SELECT * FROM learn_extractions WHERE project=?",
            (repo,),
        ):
            eb = extraction_billing_summary(r)
            if eb["reconciliation_required"]:
                reconciliation_required = True
            val = float(eb["effective_usd"])
            if eb["sql_actual"] is None and val <= 0.0:
                continue
            created = float(r["created"])
            total_used += val
            if created >= day:
                daily_used += val
            if created >= window_since:
                window_used += val

    return {
        "total_used": total_used,
        "daily_used": daily_used,
        "window_used": window_used,
        "per_skill": per_skill,
        "reconciliation_required": reconciliation_required,
    }


def _is_suspect_attempt_settle_note(note_val: Any) -> bool:
    if not isinstance(note_val, str):
        return False
    ns = note_val.strip()
    nlow = ns.lower()
    return (
        nlow.startswith("res=")
        or ":res=" in nlow
        or ns == ":measured"
        or (nlow.endswith(":measured") and not ns.endswith(":measured"))
        or nlow == "estimated"
        or nlow.endswith(":estimated")
        or "cost unknown" in nlow
        or nlow.startswith("reserved amount")
        or nlow.startswith("reclaimed:")
        or ":reclaimed:" in nlow
        or nlow.startswith("reconcile_delta:")
        or ":reconcile_delta:" in nlow
    )


def _settled_delivery_usd_in_conn(conn, repo: str, *, since_ts: float | None = None) -> float:
    """Sum only MEASURED delivery settlements (excluding reclaimed/estimated/adjust/orphan/unreconciled fallbacks)."""
    from decimal import Decimal
    from fractions import Fraction

    if not _has_table(conn, "budget_ledger") or not _has_table(conn, "goals"):
        return 0.0
    has_attempts = _has_table(conn, "attempts")
    att_cols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)")} if has_attempts else set()
    has_usage_col = has_attempts and ("usage_source" in att_cols)
    has_actual_col = has_attempts and ("actual_usd" in att_cols)
    has_reserved_col = has_attempts and ("reserved_usd" in att_cols)

    def _num_to_frac(v: float) -> Fraction:
        return Fraction(Decimal(str(float(v))))

    aux_res_frac_by_key: dict[tuple[str, str], Fraction] = {}
    dup_aux_res_keys: set[tuple[str, str]] = set()
    bad_aux_res_keys: set[tuple[str, str]] = set()
    bad_aux_goals: set[str] = set()
    unlinked_bad_aux_goals: set[str] = set()
    aux_rel_rows_by_gid: list[tuple[str, str | None, Fraction]] = []
    for ar in conn.execute(
        """SELECT bl.goal_id, bl.entry_id, bl.entry_type, bl.amount_usd, bl.note
           FROM budget_ledger bl
           JOIN goals g ON g.goal_id = bl.goal_id
           WHERE g.repo_root = ? AND bl.attempt_id IS NULL AND bl.entry_type IN ('reserve', 'release', 'adjust')""",
        (repo,),
    ).fetchall():
        g_k = ar["goal_id"]
        if not isinstance(g_k, str) or not g_k:
            continue
        if ar["entry_type"] == "adjust":
            bad_aux_goals.add(g_k)
            unlinked_bad_aux_goals.add(g_k)
            continue
        raw_ra = ar["amount_usd"]
        if (
            raw_ra is None
            or isinstance(raw_ra, bool)
            or not isinstance(raw_ra, (int, float))
            or not math.isfinite(float(raw_ra))
        ):
            unlinked_bad_aux_goals.add(g_k)
            if ar["entry_type"] == "reserve" and isinstance(ar["entry_id"], str) and ar["entry_id"]:
                bad_aux_res_keys.add((g_k, ar["entry_id"]))
            elif (
                ar["entry_type"] == "release"
                and isinstance(ar["note"], str)
                and ar["note"].startswith("release:")
                and ar["note"][len("release:") :]
            ):
                bad_aux_res_keys.add((g_k, ar["note"][len("release:") :]))
            else:
                bad_aux_goals.add(g_k)
            continue
        ra_f = float(raw_ra)
        if ar["entry_type"] == "reserve":
            eid_k = ar["entry_id"]
            if not isinstance(eid_k, str) or not eid_k or ra_f < 0.0:
                unlinked_bad_aux_goals.add(g_k)
                if isinstance(eid_k, str) and eid_k:
                    bad_aux_res_keys.add((g_k, eid_k))
                else:
                    bad_aux_goals.add(g_k)
                continue
            rk = (g_k, eid_k)
            if rk in aux_res_frac_by_key:
                dup_aux_res_keys.add(rk)
            else:
                aux_res_frac_by_key[rk] = _num_to_frac(ra_f)
        elif ar["entry_type"] == "release":
            rn_raw = ar["note"] if isinstance(ar["note"], str) else None
            if ra_f > 0.0:
                unlinked_bad_aux_goals.add(g_k)
                if isinstance(rn_raw, str) and rn_raw.startswith("release:") and rn_raw[len("release:") :]:
                    bad_aux_res_keys.add((g_k, rn_raw[len("release:") :]))
                else:
                    bad_aux_goals.add(g_k)
                continue
            aux_rel_rows_by_gid.append((g_k, rn_raw, _num_to_frac(ra_f)))

    aux_rel_frac_by_key: dict[tuple[str, str], Fraction] = {}
    aux_rel_cnt_by_key: dict[tuple[str, str], int] = {}
    for g_k, rn, rel_fr in aux_rel_rows_by_gid:
        if not isinstance(rn, str) or not rn.startswith("release:"):
            bad_aux_goals.add(g_k)
            unlinked_bad_aux_goals.add(g_k)
            continue
        t_eid = rn[len("release:") :]
        if not t_eid:
            bad_aux_goals.add(g_k)
            unlinked_bad_aux_goals.add(g_k)
            continue
        if (g_k, t_eid) not in aux_res_frac_by_key:
            unlinked_bad_aux_goals.add(g_k)
            bad_aux_res_keys.add((g_k, t_eid))
            continue
        aux_rel_frac_by_key[(g_k, t_eid)] = aux_rel_frac_by_key.get((g_k, t_eid), Fraction(0)) + rel_fr
        aux_rel_cnt_by_key[(g_k, t_eid)] = aux_rel_cnt_by_key.get((g_k, t_eid), 0) + 1

    res_bind_counts: dict[tuple[str, str], int] = {}
    for sr_all in conn.execute(
        """SELECT bl.goal_id, bl.note
           FROM budget_ledger bl
           JOIN goals g ON g.goal_id = bl.goal_id
           WHERE g.repo_root = ? AND bl.attempt_id IS NULL AND bl.entry_type = 'settle'""",
        (repo,),
    ).fetchall():
        g_s = sr_all["goal_id"]
        n_s = sr_all["note"]
        if not isinstance(g_s, str) or not g_s or not isinstance(n_s, str):
            continue
        n_s_str = n_s.strip()
        n_s_low = n_s_str.lower()
        body_s = ""
        body_s_low = ""
        for sfx_l in (":measured", ":estimated"):
            if n_s_low.endswith(sfx_l):
                body_s = n_s_str[: -len(sfx_l)]
                body_s_low = n_s_low[: -len(sfx_l)]
                break
        if not body_s_low:
            continue
        if body_s_low.startswith("res="):
            rid_s = body_s[len("res=") :]
        elif ":res=" in body_s_low:
            r_pos = body_s_low.rfind(":res=")
            rid_s = body_s[r_pos + len(":res=") :]
        else:
            continue
        if rid_s and ":" not in rid_s:
            res_bind_counts[(g_s, rid_s)] = res_bind_counts.get((g_s, rid_s), 0) + 1

    def _has_suspect_aux_seg(txt_seg: str) -> bool:
        for raw_tok in txt_seg.split(":"):
            tok_l = raw_tok.strip().lower()
            if (
                tok_l in ("estimated", "measured", "unknown", "unmeasured", "reserved")
                or tok_l.startswith("reconcile_delta")
                or tok_l.startswith("reclaimed")
                or tok_l.startswith("reserved amount")
                or "cost unknown" in tok_l
            ):
                return True
        return False

    def _valid_measured_aux_settle(goal_k: Any, s_note: Any) -> bool:
        if not isinstance(goal_k, str) or not goal_k or goal_k in bad_aux_goals or not isinstance(s_note, str):
            return False
        if s_note == "measured":
            return goal_k not in unlinked_bad_aux_goals
        if not s_note.endswith(":measured"):
            return False
        body_nm = s_note[: -len(":measured")]
        body_low = body_nm.strip().lower()
        has_ci_res = body_low.startswith("res=") or ":res=" in body_low
        has_exact_res = body_nm.startswith("res=") or ":res=" in body_nm
        if (
            not body_low
            or body_low.startswith("reconcile_delta:")
            or ":reconcile_delta:" in body_low
            or body_low.startswith("reclaimed:")
            or ":reclaimed:" in body_low
            or body_low == "estimated"
            or body_low.endswith(":estimated")
            or "cost unknown" in body_low
            or body_low.startswith("reserved amount")
            or _has_suspect_aux_seg(body_nm)
            or (has_ci_res and not has_exact_res)
        ):
            return False
        if has_exact_res:
            if body_nm.startswith("res="):
                s_pfx, b_rid = "", body_nm[len("res=") :]
            else:
                s_pfx, _, b_rid = body_nm.rpartition(":res=")
            s_pfx_low = s_pfx.lower()
            rk = (goal_k, b_rid)
            if (
                not b_rid
                or ":" in b_rid
                or s_pfx_low.startswith("res=")
                or ":res=" in s_pfx_low
                or (s_pfx and _has_suspect_aux_seg(s_pfx))
                or rk in dup_aux_res_keys
                or rk in bad_aux_res_keys
                or rk not in aux_res_frac_by_key
                or aux_rel_cnt_by_key.get(rk, 0) == 0
                or abs(aux_res_frac_by_key[rk] + aux_rel_frac_by_key.get(rk, Fraction(0))) > Fraction(1, 10**9)
                or res_bind_counts.get(rk, 0) != 1
            ):
                return False
            return True
        return goal_k not in unlinked_bad_aux_goals

    valid_att_keys: set[tuple[str, str]] = set()
    if has_usage_col:
        att_bad_keys: set[tuple[str, str]] = set()
        att_res_eids_by_pair: dict[tuple[str, str], set[str]] = {}
        att_res_sum_by_pair: dict[tuple[str, str], Fraction] = {}
        att_rel_sum_by_pair: dict[tuple[str, str], Fraction] = {}
        att_rel_notes_by_pair: list[tuple[tuple[str, str], str]] = []
        for arr in conn.execute(
            """SELECT bl.goal_id, bl.attempt_id, bl.entry_id, bl.entry_type, bl.amount_usd, bl.note
               FROM budget_ledger bl
               JOIN goals g ON g.goal_id = bl.goal_id
               WHERE g.repo_root = ? AND bl.attempt_id IS NOT NULL AND bl.entry_type IN ('reserve', 'release', 'adjust')""",
            (repo,),
        ).fetchall():
            gk_rr = arr["goal_id"]
            ak_rr = arr["attempt_id"]
            if not isinstance(gk_rr, str) or not gk_rr or not isinstance(ak_rr, str) or not ak_rr:
                continue
            pk_rr = (gk_rr, ak_rr)
            if arr["entry_type"] == "adjust" or _is_suspect_attempt_settle_note(arr["note"]):
                att_bad_keys.add(pk_rr)
                continue
            raw_rr = arr["amount_usd"]
            if (
                raw_rr is None
                or isinstance(raw_rr, bool)
                or not isinstance(raw_rr, (int, float))
                or not math.isfinite(float(raw_rr))
            ):
                att_bad_keys.add(pk_rr)
                continue
            rr_f = float(raw_rr)
            if arr["entry_type"] == "reserve":
                eid_rr = arr["entry_id"]
                if rr_f < 0.0 or not isinstance(eid_rr, str) or not eid_rr:
                    att_bad_keys.add(pk_rr)
                    continue
                att_res_eids_by_pair.setdefault(pk_rr, set()).add(eid_rr)
                att_res_sum_by_pair[pk_rr] = att_res_sum_by_pair.get(pk_rr, Fraction(0)) + _num_to_frac(rr_f)
            elif arr["entry_type"] == "release":
                if rr_f > 0.0:
                    att_bad_keys.add(pk_rr)
                    continue
                if isinstance(arr["note"], str) and arr["note"].startswith("release:"):
                    att_rel_notes_by_pair.append((pk_rr, arr["note"][len("release:") :]))
                att_rel_sum_by_pair[pk_rr] = att_rel_sum_by_pair.get(pk_rr, Fraction(0)) + _num_to_frac(rr_f)
        for pk_rr, rel_tgt in att_rel_notes_by_pair:
            if not rel_tgt or rel_tgt not in att_res_eids_by_pair.get(pk_rr, set()):
                att_bad_keys.add(pk_rr)
        for pk_rr in set(att_res_sum_by_pair) | set(att_rel_sum_by_pair):
            if pk_rr not in att_res_eids_by_pair:
                att_bad_keys.add(pk_rr)
                continue
            if abs(att_res_sum_by_pair.get(pk_rr, Fraction(0)) + att_rel_sum_by_pair.get(pk_rr, Fraction(0))) > Fraction(
                1, 10**9
            ):
                att_bad_keys.add(pk_rr)

        act_sel = "a.actual_usd" if has_actual_col else "NULL AS actual_usd"
        res_sel = "a.reserved_usd" if has_reserved_col else "NULL AS reserved_usd"
        att_settle_rows = conn.execute(
            f"""SELECT bl.goal_id, bl.attempt_id, bl.amount_usd, bl.note,
                       a.attempt_id AS joined_aid, a.usage_source, {act_sel}, {res_sel}
                FROM budget_ledger bl
                JOIN goals g ON g.goal_id = bl.goal_id
                LEFT JOIN attempts a ON a.attempt_id = bl.attempt_id AND a.goal_id = bl.goal_id
                WHERE g.repo_root = ? AND bl.attempt_id IS NOT NULL AND bl.entry_type = 'settle'""",
            (repo,),
        ).fetchall()
        att_sum_by_key: dict[tuple[str, str], Fraction] = {}
        att_act_by_key: dict[tuple[str, str], Fraction | None] = {}
        for asr in att_settle_rows:
            gk_a = asr["goal_id"]
            ak_a = asr["attempt_id"]
            if not isinstance(gk_a, str) or not gk_a or not isinstance(ak_a, str) or not ak_a:
                continue
            pair_k = (gk_a, ak_a)
            if asr["joined_aid"] is None or not is_affirmative_measured_usage_source(asr["usage_source"]):
                att_bad_keys.add(pair_k)
                continue
            if _is_suspect_attempt_settle_note(asr["note"]):
                att_bad_keys.add(pair_k)
                continue
            if has_reserved_col:
                raw_ru = asr["reserved_usd"]
                if raw_ru is not None:
                    if (
                        isinstance(raw_ru, bool)
                        or not isinstance(raw_ru, (int, float))
                        or not math.isfinite(float(raw_ru))
                        or float(raw_ru) < 0.0
                    ):
                        att_bad_keys.add(pair_k)
                        continue
                    exp_res_fr = _num_to_frac(float(raw_ru))
                    if exp_res_fr > Fraction(1, 10**9) and (
                        pair_k not in att_res_eids_by_pair
                        or att_res_sum_by_pair.get(pair_k, Fraction(0)) + Fraction(1, 10**6) < exp_res_fr
                    ):
                        att_bad_keys.add(pair_k)
                        continue
            raw_la = asr["amount_usd"]
            if (
                raw_la is None
                or isinstance(raw_la, bool)
                or not isinstance(raw_la, (int, float))
                or not math.isfinite(float(raw_la))
                or float(raw_la) < 0.0
            ):
                att_bad_keys.add(pair_k)
                continue
            if has_actual_col:
                raw_aa = asr["actual_usd"]
                if (
                    raw_aa is None
                    or isinstance(raw_aa, bool)
                    or not isinstance(raw_aa, (int, float))
                    or not math.isfinite(float(raw_aa))
                    or float(raw_aa) < 0.0
                ):
                    att_bad_keys.add(pair_k)
                    continue
                att_act_by_key[pair_k] = _num_to_frac(float(raw_aa))
            else:
                att_act_by_key[pair_k] = None
            att_sum_by_key[pair_k] = att_sum_by_key.get(pair_k, Fraction(0)) + _num_to_frac(float(raw_la))
        for pair_k, s_frac in att_sum_by_key.items():
            if pair_k in att_bad_keys:
                continue
            exp_act = att_act_by_key.get(pair_k)
            if exp_act is not None and s_frac > exp_act + Fraction(1, 10**6):
                continue
            valid_att_keys.add(pair_k)

    params: list = [repo]
    time_clause = ""
    if since_ts is not None:
        time_clause = " AND bl.created_at >= ?"
        params.append(float(since_ts))
    if has_usage_col:
        rows = conn.execute(
            f"""SELECT bl.goal_id, bl.amount_usd, bl.attempt_id, bl.note
                FROM budget_ledger bl
                JOIN goals g ON g.goal_id = bl.goal_id
                WHERE g.repo_root = ?
                  AND bl.entry_type = 'settle'{time_clause}""",
            tuple(params),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""SELECT bl.goal_id, bl.amount_usd, bl.attempt_id, bl.note
                FROM budget_ledger bl
                JOIN goals g ON g.goal_id = bl.goal_id
                WHERE g.repo_root = ?
                  AND bl.attempt_id IS NULL
                  AND bl.entry_type = 'settle'{time_clause}""",
            tuple(params),
        ).fetchall()
    total = 0.0
    for r in rows:
        raw_amt = r["amount_usd"]
        if (
            raw_amt is None
            or isinstance(raw_amt, bool)
            or not isinstance(raw_amt, (int, float))
            or not math.isfinite(float(raw_amt))
            or float(raw_amt) <= 0.0
        ):
            continue
        if r["attempt_id"] is not None:
            gk_r = r["goal_id"]
            ak_r = r["attempt_id"]
            if (
                not isinstance(gk_r, str)
                or not isinstance(ak_r, str)
                or (gk_r, ak_r) not in valid_att_keys
                or _is_suspect_attempt_settle_note(r["note"])
            ):
                continue
        else:
            if not _valid_measured_aux_settle(r["goal_id"], r["note"]):
                continue
        total += float(raw_amt)
    return max(0.0, total)


MAX_DELIVERY_SPEND_RATIO = 0.10
MAX_BOOTSTRAP_ALLOWANCE_USD = 5.0


def _enforce_delivery_spend_ratio_in_conn(
    conn,
    repo: str,
    now: float,
    amount: float,
    *,
    ratio_cap: float | None = MAX_DELIVERY_SPEND_RATIO,
    window_days: float = 30.0,
    bootstrap_usd: float = MAX_BOOTSTRAP_ALLOWANCE_USD,
) -> None:
    if (
        type(ratio_cap) not in (int, float)
        or not math.isfinite(float(ratio_cap))
        or not (0.0 < float(ratio_cap) <= MAX_DELIVERY_SPEND_RATIO + 1e-12)
        or type(window_days) not in (int, float)
        or not math.isfinite(float(window_days))
        or float(window_days) <= 0.0
        or type(bootstrap_usd) not in (int, float)
        or not math.isfinite(float(bootstrap_usd))
        or not (0.0 <= float(bootstrap_usd) <= MAX_BOOTSTRAP_ALLOWANCE_USD + 1e-12)
    ):
        raise ValueError("invalid_delivery_spend_ratio")
    win_ledger = _ledger_totals_in_conn(conn, repo, now, window_days=float(window_days))
    trailing_delivery = _settled_delivery_usd_in_conn(
        conn, repo, since_ts=now - float(window_days) * DAY
    )
    allowed_pool = max(float(bootstrap_usd), trailing_delivery * float(ratio_cap))
    if win_ledger["window_used"] + float(amount) > allowed_pool + 1e-9:
        raise ValueError("learning_spend_exceeds_delivery_ratio_cap")


def _extract_trial_identity_sets(
    doc: dict, *, exposed_only: bool
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Collect (primary_identities, all_component_shas, pos_qualified_shas, neg_qualified_shas) across 4.2 and 5.0 trials."""
    primary: set[str] = set()
    all_comp: set[str] = set()
    pos_qual: set[str] = set()
    neg_qual: set[str] = set()
    if exposed_only:
        has_partial = ("exposed_holdouts" in doc) or ("exposed_case_ids" in doc)
        exp_h = {
            s.strip()
            for s in (doc["exposed_holdouts"] if "exposed_holdouts" in doc else (doc.get("holdouts") or ()))
            if isinstance(s, str) and s.strip()
        }
        exp_c = {
            s.strip()
            for s in (doc["exposed_case_ids"] if "exposed_case_ids" in doc else (doc.get("case_ids") or ()))
            if isinstance(s, str) and s.strip()
        }
        primary.update(exp_h)
        primary.update(exp_c)
        for mk, target_qual in (("cases_manifest", pos_qual), ("negative_manifest", neg_qual)):
            m_list = doc.get(mk)
            if not isinstance(m_list, list):
                continue
            for entry in m_list:
                if not isinstance(entry, dict):
                    continue
                ec = entry.get("case_id_sha256")
                eh = entry.get("holdout_sha256")
                ec_s = ec.strip() if isinstance(ec, str) else ""
                eh_s = eh.strip() if isinstance(eh, str) else ""
                if (not has_partial) or (ec_s and ec_s in exp_c) or (eh_s and eh_s in exp_h):
                    if ec_s:
                        primary.add(ec_s)
                    if eh_s:
                        primary.add(eh_s)
                    cid_aliases = entry.get("alias_case_id_shas")
                    if isinstance(cid_aliases, list):
                        primary.update(a.strip() for a in cid_aliases if isinstance(a, str) and a.strip())
                    hold_aliases = entry.get("alias_holdout_shas")
                    if isinstance(hold_aliases, list):
                        all_comp.update(a.strip() for a in hold_aliases if isinstance(a, str) and a.strip())
                    qual_aliases = (
                        entry.get("qualified_holdout_shas")
                        if "qualified_holdout_shas" in entry
                        else hold_aliases
                    )
                    if isinstance(qual_aliases, list):
                        target_qual.update(a.strip() for a in qual_aliases if isinstance(a, str) and a.strip())
        return primary, all_comp, pos_qual, neg_qual

    for top_k in ("holdouts", "case_ids", "alias_case_id_shas"):
        top_list = doc.get(top_k)
        if isinstance(top_list, list):
            primary.update(s.strip() for s in top_list if isinstance(s, str) and s.strip())
    top_hold_aliases = doc.get("alias_holdout_shas")
    if isinstance(top_hold_aliases, list):
        all_comp.update(s.strip() for s in top_hold_aliases if isinstance(s, str) and s.strip())
        pos_qual.update(s.strip() for s in top_hold_aliases if isinstance(s, str) and s.strip())
    for mk, target_qual in (("cases_manifest", pos_qual), ("negative_manifest", neg_qual)):
        m_list = doc.get(mk)
        if not isinstance(m_list, list):
            continue
        for entry in m_list:
            if not isinstance(entry, dict):
                continue
            for fk in ("case_id_sha256", "holdout_sha256"):
                fv = entry.get(fk)
                if isinstance(fv, str) and fv.strip():
                    primary.add(fv.strip())
            cid_aliases = entry.get("alias_case_id_shas")
            if isinstance(cid_aliases, list):
                primary.update(a.strip() for a in cid_aliases if isinstance(a, str) and a.strip())
            hold_aliases = entry.get("alias_holdout_shas")
            if isinstance(hold_aliases, list):
                all_comp.update(a.strip() for a in hold_aliases if isinstance(a, str) and a.strip())
            qual_aliases = (
                entry.get("qualified_holdout_shas")
                if "qualified_holdout_shas" in entry
                else hold_aliases
            )
            if isinstance(qual_aliases, list):
                target_qual.update(a.strip() for a in qual_aliases if isinstance(a, str) and a.strip())
    return primary, all_comp, pos_qual, neg_qual


def reserve(conn, repo, p, skill, preview):
    now = time.time()
    amount = _money(preview["max_usd"])
    if amount <= 0:
        raise ValueError("missing_trial_reservation")
    ledger = _ledger_totals_in_conn(conn, repo, now)
    if ledger["reconciliation_required"]:
        raise ValueError("learning_reconciliation_required")

    new_prim, new_all_comp, new_pos_qual, new_neg_qual = _extract_trial_identity_sets(preview, exposed_only=False)
    proj_ext_shas: set[str] = set()
    proj_ext_commits: set[str] = set()
    proj_ext_gids: set[str] = set()
    proj_ext_tids: set[str] = set()
    if _has_table(conn, "learn_experiences"):
        for r_pe in conn.execute("SELECT payload FROM learn_experiences WHERE project=?", (repo,)):
            try:
                pe_doc = json.loads(r_pe["payload"])
            except (ValueError, TypeError):
                continue
            if not isinstance(pe_doc, dict):
                continue
            for raw_tsha in pe_doc.get("source_task_shas") or ():
                if isinstance(raw_tsha, str) and raw_tsha.strip():
                    proj_ext_shas.add(raw_tsha.strip())
            for id_field in ("source_ids", "goal_ids"):
                for raw_idv in pe_doc.get(id_field) or ():
                    if isinstance(raw_idv, str) and raw_idv.strip():
                        clean_idv = raw_idv.strip()
                        if id_field == "goal_ids":
                            proj_ext_gids.add(clean_idv)
                        proj_ext_shas.add(clean_idv)
                        proj_ext_shas.add(skill_trial._sha(clean_idv))
                        norm_idv = skill_trial._normalize(clean_idv)
                        if norm_idv:
                            proj_ext_shas.add(skill_trial._sha(norm_idv))
            ce_doc = pe_doc.get("counterexample")
            if isinstance(ce_doc, dict):
                for ce_k in ("rejected_sha", "verified_sha", "base_sha"):
                    ce_v = ce_doc.get(ce_k)
                    if isinstance(ce_v, str) and ce_v.strip():
                        proj_ext_commits.add(ce_v.strip())
    if _has_table(conn, "learn_extractions"):
        for r_pext in conn.execute("SELECT source_id FROM learn_extractions WHERE project=?", (repo,)):
            sid_v = r_pext["source_id"]
            if isinstance(sid_v, str) and sid_v.strip():
                s_clean = sid_v.strip()
                proj_ext_shas.add(s_clean)
                proj_ext_shas.add(skill_trial._sha(s_clean))
                norm_s = skill_trial._normalize(s_clean)
                if norm_s:
                    proj_ext_shas.add(skill_trial._sha(norm_s))
    if _has_table(conn, "learn_skills"):
        for r_psk in conn.execute("SELECT payload FROM learn_skills WHERE project=?", (repo,)):
            try:
                psk_doc = json.loads(r_psk["payload"])
            except (ValueError, TypeError):
                continue
            if isinstance(psk_doc, dict):
                for raw_sid in psk_doc.get("sources") or ():
                    if isinstance(raw_sid, str) and raw_sid.strip():
                        s_clean = raw_sid.strip()
                        proj_ext_shas.add(s_clean)
                        proj_ext_shas.add(skill_trial._sha(s_clean))
                        norm_s = skill_trial._normalize(s_clean)
                        if norm_s:
                            proj_ext_shas.add(skill_trial._sha(norm_s))
    try:
        rem_srcs = remember.sources(conn, repo)
    except Exception:
        rem_srcs = []
    for rs_item in rem_srcs:
        if not isinstance(rs_item, dict):
            continue
        for rs_k, rs_set in (("source_id", None), ("goal_id", proj_ext_gids), ("task_id", proj_ext_tids)):
            rv = rs_item.get(rs_k)
            if isinstance(rv, str) and rv.strip():
                rc = rv.strip()
                proj_ext_shas.add(rc)
                proj_ext_shas.add(skill_trial._sha(rc))
                norm_rc = skill_trial._normalize(rc)
                if norm_rc:
                    proj_ext_shas.add(skill_trial._sha(norm_rc))
                if rs_set is not None:
                    rs_set.add(rc)
        for c_k in ("candidate_sha", "delivery_sha"):
            cv = rs_item.get(c_k)
            if isinstance(cv, str) and cv.strip():
                proj_ext_commits.add(cv.strip())
    if (proj_ext_gids or proj_ext_tids) and _has_table(conn, "tasks"):
        t_clauses: list[str] = []
        t_params: list[str] = []
        if proj_ext_gids:
            gs = sorted(proj_ext_gids)
            t_clauses.append(f"goal_id IN ({','.join('?' for _ in gs)})")
            t_params.extend(gs)
        if proj_ext_tids:
            ts = sorted(proj_ext_tids)
            t_clauses.append(f"task_id IN ({','.join('?' for _ in ts)})")
            t_params.extend(ts)
        for trow_p in conn.execute(
            f"SELECT task_id, goal_id, subject, description FROM tasks WHERE {' OR '.join(t_clauses)}",
            tuple(t_params),
        ):
            for tid_c in (trow_p["task_id"], trow_p["goal_id"]):
                if isinstance(tid_c, str) and tid_c.strip():
                    tc = tid_c.strip()
                    proj_ext_shas.add(tc)
                    proj_ext_shas.add(skill_trial._sha(tc))
                    norm_tc = skill_trial._normalize(tc)
                    if norm_tc:
                        proj_ext_shas.add(skill_trial._sha(norm_tc))
            t_subj = str(trow_p["subject"] or "").strip()
            t_desc = str(trow_p["description"] or "").strip()
            t_full = f"{t_subj} {t_desc}".strip()
            for t_part in (t_subj, t_desc, t_full):
                if t_part:
                    proj_ext_shas.add(skill_trial._sha(t_part))
                    norm_tp = skill_trial._normalize(t_part)
                    if norm_tp:
                        proj_ext_shas.add(skill_trial._sha(norm_tp))
    if (proj_ext_gids or proj_ext_tids) and _has_table(conn, "attempts"):
        a_clauses: list[str] = []
        a_params: list[str] = []
        if proj_ext_gids:
            gs_a = sorted(proj_ext_gids)
            a_clauses.append(f"goal_id IN ({','.join('?' for _ in gs_a)})")
            a_params.extend(gs_a)
        if proj_ext_tids:
            ts_a = sorted(proj_ext_tids)
            a_clauses.append(f"task_id IN ({','.join('?' for _ in ts_a)})")
            a_params.extend(ts_a)
        for arow_p in conn.execute(
            f"SELECT base_commit, candidate_commit FROM attempts WHERE {' OR '.join(a_clauses)}",
            tuple(a_params),
        ):
            for ac_k in ("base_commit", "candidate_commit"):
                ac_v = arow_p[ac_k]
                if isinstance(ac_v, str) and ac_v.strip():
                    proj_ext_commits.add(ac_v.strip())
    if preview.get("mode") != "research":
        for pub_tok in skill_trial._PUBLISHED:
            p_clean = str(pub_tok).strip()
            if p_clean:
                proj_ext_shas.add(p_clean)
                proj_ext_shas.add(skill_trial._sha(p_clean))
                norm_pub = skill_trial._normalize(p_clean)
                if norm_pub:
                    proj_ext_shas.add(skill_trial._sha(norm_pub))
    if (new_prim | new_all_comp) & proj_ext_shas:
        raise ValueError("promotion_pool_contamination")
    if proj_ext_commits and isinstance(preview.get("cases_manifest"), list):
        for cm_entry in preview["cases_manifest"]:
            if isinstance(cm_entry, dict):
                cm_base = cm_entry.get("base_commit")
                if isinstance(cm_base, str) and cm_base.strip() in proj_ext_commits:
                    raise ValueError("promotion_pool_contamination")
    for r in conn.execute("SELECT * FROM learn_trials WHERE project=?", (repo,)):
        strict_res = _parse_trial_result_object(r["result"])
        rec_meta = _recover_trial_metadata(r["result"])
        rec_doc = rec_meta["recovered_doc"]
        result = strict_res if strict_res is not None else rec_doc
        if preview.get("mode") == "trusted" and (
            result.get("exposure_unrecoverable") is True
            or rec_meta["exposure_unrecoverable"]
        ):
            raise ValueError("unrecoverable_trial_exposure")
        was_preempted = bool(rec_doc.get("preempted") is True)
        was_stale_incumbent = bool(
            result.get("passed") is True
            and "incumbent_id" in preview
            and (
                result.get("incumbent_id"),
                result.get("incumbent_mode"),
                result.get("incumbent_body_sha256"),
            )
            != (
                preview.get("incumbent_id"),
                preview.get("incumbent_mode"),
                preview.get("incumbent_body_sha256"),
            )
        )
        was_retryable_non_scoring = bool(
            strict_res is not None
            and strict_res.get("passed") is False
            and strict_res.get("reason") in _RETRYABLE_NON_SCORING_TRIAL_REASONS
            and r["status"] in ("settled", "reconciled")
        )
        eff_mode = rec_doc.get("mode") or result.get("mode")
        if (
            r["skill"] == skill
            and preview["mode"] == "trusted"
            and eff_mode == "trusted"
            and not was_preempted
            and not was_stale_incumbent
            and not was_retryable_non_scoring
        ):
            raise ValueError("candidate_trial_closed")
        old_prim, old_all_comp, old_pos_qual, old_neg_qual = _extract_trial_identity_sets(
            rec_doc, exposed_only=True
        )
        if (
            (new_prim & (old_prim | old_all_comp))
            or (new_all_comp & old_prim)
            or (new_pos_qual & (old_pos_qual | old_neg_qual))
            or (new_neg_qual & old_pos_qual)
        ):
            raise ValueError("holdout_reuse")

    total = ledger["total_used"]
    daily = ledger["daily_used"]
    per_skill = ledger["per_skill"].get(str(skill), 0.0)
    for col, spent in (("total", total), ("daily", daily), ("per_skill", per_skill)):
        if amount + spent > p[col] + 1e-9:
            raise ValueError("insufficient_learning_budget")

    eff_ratio_cap = (
        preview["max_delivery_spend_ratio"]
        if "max_delivery_spend_ratio" in preview
        else MAX_DELIVERY_SPEND_RATIO
    )
    eff_bootstrap_usd = (
        preview["bootstrap_allowance_usd"]
        if "bootstrap_allowance_usd" in preview
        else MAX_BOOTSTRAP_ALLOWANCE_USD
    )
    _enforce_delivery_spend_ratio_in_conn(
        conn,
        repo,
        now,
        amount,
        ratio_cap=eff_ratio_cap,
        window_days=preview["delivery_window_days"] if "delivery_window_days" in preview else 30.0,
        bootstrap_usd=eff_bootstrap_usd,
    )

    lease = preview["attempts"] * (3 * preview["timeout_s"] + 5) + 60
    conn.execute(
        "INSERT INTO learn_trials VALUES (?,?,?,'running',?,NULL,?,?,?)",
        (repo, preview["digest"], skill, amount, now, now + lease, json.dumps(preview)),
    )


def trial(store, repo, skill, suite, expect_digest=None, *, consent=None):
    with store._ro() as conn:
        _, row, c, baseline = _verified_candidate(conn, repo, skill)

    def route(text):
        task = text if isinstance(text, dict) else {"description": text}
        return _matches(c, task, c["role"], c["config"])

    args = dict(
        suite=suite, repo_root=repo, candidate=c, route=route, baseline=baseline
    )
    preview = skill_trial.prepare(**args)
    if not expect_digest:
        return preview
    if preview["digest"] != expect_digest or preview["reason"] != "ready":
        raise ValueError("trial_not_confirmed_or_routing_failed")
    with store._tx() as conn:
        p, _, again, old = _verified_candidate(conn, repo, skill)
        if again != c or baseline != old:
            raise ValueError("trial_source_drift")
        if consent is not None:
            from . import learn_queue

            learn_queue.claim(conn, repo, consent, c, suite, preview)
        reserve(conn, repo, p, skill, preview)

    def live(conn):
        entry = conn.execute(
            "SELECT status, expires FROM learn_trials WHERE project=? AND digest=?",
            (repo, expect_digest),
        ).fetchone()
        if not entry or entry[0] != "running" or entry[1] <= time.time():
            return False
        try:
            _, _, new, prior = _verified_candidate(conn, repo, skill)
            return new == c and prior == baseline
        except ValueError:
            return False

    def can_continue():
        with store._ro() as conn:
            if consent is not None and learn_queue.busy(conn, repo):
                return False
            return live(conn)

    try:
        outcome = skill_trial.run(
            expect_digest=expect_digest, can_continue=can_continue, **args
        )
        actual = outcome["total_usd"]
        if actual is not None:
            actual = _money(actual)
    except Exception:
        outcome = {
            **preview,
            "passed": False,
            "reason": "trial_interrupted",
            "total_usd": None,
        }
        actual = None
    with store._tx() as conn:
        # Keep the registered plan with the result, even for partial receipts.
        outcome = {**preview, **outcome}
        if outcome["passed"]:
            if not (
                preview["mode"] == "trusted"
                and actual is not None
                and actual <= preview["max_usd"]
                and outcome["digest"] == expect_digest
                and live(conn)
            ):
                outcome.update(passed=False, reason="trial_invalidated")
            else:
                if row["parent"]:
                    _set(conn, repo, row["parent"], "retired", "replaced")
                _set(conn, repo, skill, "active", "independent_gain")
                conn.execute(
                    "UPDATE learn_skills SET activated=? WHERE project=? AND id=?",
                    (time.time(), repo, skill),
                )
        settle_or_reopen_trial_in_conn(
            conn,
            repo_root=repo,
            trial_digest=expect_digest,
            target_status="unknown" if actual is None else "settled",
            sql_actual=actual,
            known_floor_usd=float(actual) if actual is not None else float(outcome.get("known_usd") or 0.0),
            terminal_doc=outcome,
        )
    return outcome


def selection(store, goal, task, profile, role):
    """Freeze before reservation. Never match on a previous worker's session."""
    repo = str(goal["repo_root"])
    has_exp_table = False
    with store._ro() as conn:
        if not _active(conn, repo):
            return None
        has_exp_table = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='learn_experiences'"
            ).fetchone()
            is not None
        )
    if has_exp_table:
        from . import experience, experience_retrieval

        exp_hit = experience_retrieval.retrieve_experience(
            store,
            repo,
            task,
            role=role,
            profile=profile,
            goal_id=str(goal["goal_id"]),
            worker_config=goal_worker_fingerprint(goal) if role == "planner" else None,
        )
        if exp_hit.get("selected"):
            shadow_ids = list(exp_hit.get("shadow_candidates") or [])
            if exp_hit.get("phase") == "shadow" and exp_hit["selected"] not in shadow_ids:
                shadow_ids.append(str(exp_hit["selected"]))
            if shadow_ids:
                all_exps = {x["id"]: x for x in experience.list_experiences(store, repo)}
                for sid in shadow_ids:
                    exp_doc = all_exps.get(sid)
                    if exp_doc is not None and not exp_doc.get("corrupted"):
                        shadow_key = "shadow-" + contracts.digest(
                            [goal["goal_id"], task.get("task_id") or "", sid]
                        )
                        experience.record_experience_use(
                            store,
                            repo=repo,
                            dispatch=shadow_key,
                            experience_id=str(sid),
                            role=role,
                            goal_id=str(goal["goal_id"]),
                            task_id=task.get("task_id"),
                            config=router.profile_fingerprint(profile),
                            prompt_text=exp_doc.get("body", ""),
                            phase="shadow",
                            deployed_mode=str(exp_doc.get("deployed_mode") or "skill"),
                        )
            if exp_hit.get("inject"):
                return "exp:" + str(exp_hit["selected"])
    from . import experience_retrieval as _exp_retrieval

    config = router.profile_fingerprint(profile)
    goal_contract = goal.get("contract") if isinstance(goal.get("contract"), dict) else None
    is_ro = _exp_retrieval.is_readonly_task(task, contract=goal_contract)
    method = None if is_ro else remember.method_for(task)
    chosen = None
    with store._tx() as conn:
        p = _active(conn, repo)
        if not p:
            return None
        if role not in ("worker", "planner") or p["role"] != role:
            reason = "role_mismatch"
        elif profile.adapter == "handoff" or config != p["config"]:
            reason = "unverified_profile"
        elif not method:
            reason = "excluded_or_ambiguous"
        else:
            row = _current(conn, repo, contracts.digest([method, role, config]))
            if _usable(conn, repo, row):
                chosen = row["id"]
                reason = "matched"
            else:
                reason = "no_eligible_version"
        conn.execute(_TABLES[0])
        conn.execute(
            """INSERT OR REPLACE INTO learn_matches VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                repo,
                goal["goal_id"],
                task.get("task_id") or "",
                role,
                config,
                method,
                reason,
                chosen,
                time.time(),
            ),
        )
    return chosen


def goal_worker_fingerprint(goal: dict) -> str | None:
    """Resolve the authoritative generator/worker profile fingerprint for ``goal``."""
    ph = goal.get("profile_hash")
    if isinstance(ph, str) and ph.strip():
        return ph.strip()
    contract = goal.get("contract")
    if isinstance(contract, dict):
        w_fp = contract.get("policy", {}).get("roles", {}).get("worker", {}).get("fingerprint")
        if isinstance(w_fp, str) and w_fp.strip():
            return w_fp.strip()
    gen_name = goal.get("generator_profile")
    repo_root = goal.get("repo_root")
    if isinstance(gen_name, str) and gen_name.strip() and isinstance(repo_root, str) and repo_root.strip():
        try:
            gen_prof = router.resolve_profile(gen_name, router.load_goal_profiles(repo_root))
            if gen_prof.adapter == "handoff":
                return None
            return router.profile_fingerprint(gen_prof)
        except Exception:
            return None
    return None


def planner_task_for_goal(goal: dict) -> dict:
    """Build planner retrieval input preserving authorized contract write_scopes."""
    task: dict = {
        "subject": goal.get("title") or "",
        "description": goal.get("objective") or "",
    }
    contract = goal.get("contract")
    if isinstance(contract, dict) and "write_scopes" in contract:
        c_scopes = contract.get("write_scopes")
        task["write_scopes"] = list(c_scopes) if isinstance(c_scopes, list) else []
    else:
        task["allow_unscoped_plan"] = True
    return task


def initial_plan(store, repo, gid, profile):
    """Advisory material for a registered first planner. Offering is not dispatch."""
    repo = str(Path(repo).resolve())
    goal = store.get_goal(gid)
    if repo != goal["repo_root"] or not goal.get("contract"):
        return {"reason": "unbound_goal"}
    bound = goal.get("planner_profile") or goal["generator_profile"]
    roles = goal["contract"].get("policy", {}).get("roles", {})
    expected = (
        roles.get("planner", {}).get("fingerprint")
        if goal.get("planner_profile")
        else goal.get("profile_hash")
    )
    cfg = router.profile_fingerprint(profile)
    if profile.name != bound or cfg != expected:
        return {"reason": "unverified_planner"}
    task = planner_task_for_goal(goal)
    key = selection(store, goal, task, profile, "planner")
    if not key:
        with store._tx() as conn:
            current = conn.execute(
                "SELECT revision,start_key FROM goals WHERE goal_id=? AND repo_root=?",
                (gid, repo),
            ).fetchone()
            if (
                current
                and current["revision"] == goal["revision"]
                and not current["start_key"]
            ):
                if _has_table(conn, "learn_experience_uses"):
                    conn.execute(
                        """UPDATE learn_experience_uses
                           SET phase='not_sent'
                           WHERE project=? AND goal_id=? AND role='planner' AND phase='offered'""",
                        (repo, gid),
                    )
                if _has_table(conn, "learn_uses"):
                    conn.execute(
                        """UPDATE learn_uses
                           SET phase='not_sent'
                           WHERE project=? AND goal=? AND role='planner' AND phase='offered'""",
                        (repo, gid),
                    )
        return {"reason": "no_eligible_version"}
    if isinstance(key, str) and key.startswith("exp:"):
        from . import experience, experience_extract as extract, experience_retrieval
        from .capabilities import sandbox as _cap_sandbox

        exp_id = key[4:]
        needs_plan_sb = False
        with store._ro() as ro_conn:
            if _has_table(ro_conn, "learn_experiences"):
                ro_er = ro_conn.execute(
                    "SELECT deployed_mode FROM learn_experiences WHERE project=? AND id=?",
                    (repo, exp_id),
                ).fetchone()
                if ro_er is not None and str(ro_er["deployed_mode"]) == "skill_tool":
                    needs_plan_sb = True
        host_sb_ok = bool(_cap_sandbox.detect_os_sandbox().get("available")) if needs_plan_sb else False
        with store._tx() as conn:
            p = _active(conn, repo)
            current = conn.execute(
                "SELECT revision,start_key FROM goals WHERE goal_id=? AND repo_root=?",
                (gid, repo),
            ).fetchone()
            if (
                not p
                or p["role"] != "planner"
                or p["config"] != cfg
                or not current
                or current["revision"] != goal["revision"]
                or current["start_key"]
                or not _has_table(conn, "learn_experiences")
            ):
                return {"reason": "stale_plan"}
            exp_row = conn.execute(
                "SELECT * FROM learn_experiences WHERE project=? AND id=?",
                (repo, exp_id),
            ).fetchone()
            live_refs = experience.live_evidence_digests(conn, repo)
            w_cfg = goal_worker_fingerprint(goal)
            if (
                exp_row is None
                or not w_cfg
                or exp_row["state"] not in ("active", "canary")
                or experience._experience_retire_reason(conn, repo, exp_row, live_refs) is not None
                or experience._trusted_trial_status_in_conn(
                    conn,
                    repo,
                    exp_row,
                    expected_mode=str(exp_row["deployed_mode"]),
                    check_incumbent=(exp_row["state"] == "canary"),
                    expected_worker_config=w_cfg,
                )
                is not None
            ):
                return {"reason": "stale_plan"}
            data = experience._read_experience(exp_row)
            if not experience_retrieval._deployment_supported_on_host(
                str(exp_row["deployed_mode"]), data, sandbox_available=host_sb_ok
            ):
                return {"reason": "stale_plan"}
            plan_disp = "plan-" + contracts.digest([gid, key, goal["revision"]])
            body = extract.effective_experience_body(
                data, deployed_mode=str(exp_row["deployed_mode"]), dispatch_id=plan_disp
            )
            experience.ensure_tables(conn)
            if _has_table(conn, "learn_uses"):
                conn.execute(
                    """UPDATE learn_uses
                       SET phase='not_sent'
                       WHERE project=? AND goal=? AND role='planner' AND phase='offered'""",
                    (repo, gid),
                )
            conn.execute(
                """UPDATE learn_experience_uses
                   SET phase='not_sent'
                   WHERE project=? AND goal_id=? AND role='planner' AND phase='offered' AND dispatch!=?""",
                (repo, gid, plan_disp),
            )
            plan_mode = str(exp_row["deployed_mode"])
            conn.execute(
                """INSERT INTO learn_experience_uses(
                       project, dispatch, experience_id, role, goal_id, task_id,
                       config, prompt_sha, phase, observably_used, outcome,
                       cost_usd, created, deployed_mode, resolved_at
                   ) VALUES (?,?,?,'planner',?,NULL,?,?,'offered',0,'unknown',NULL,?,?,NULL)
                   ON CONFLICT(project, dispatch) DO UPDATE SET
                       prompt_sha = excluded.prompt_sha,
                       phase = 'offered',
                       created = excluded.created,
                       deployed_mode = excluded.deployed_mode,
                       resolved_at = NULL
                   WHERE learn_experience_uses.phase IN ('not_sent', 'offered')
                     AND learn_experience_uses.outcome = 'unknown'""",
                (
                    repo,
                    plan_disp,
                    exp_id,
                    gid,
                    cfg,
                    hashlib.sha256(body.encode("utf-8")).hexdigest(),
                    time.time(),
                    plan_mode,
                ),
            )
            experience.write_dispatch_db_binding(
                store,
                repo,
                plan_disp,
                exp_id,
                deployed_mode=plan_mode,
                phase="offered",
            )
            return {
                "reason": "offered",
                "offer_id": plan_disp,
                "body": body,
                "skill": key,
                "behavior": "unknown",
            }
    with store._tx() as conn:
        p = _active(conn, repo)
        current = conn.execute(
            "SELECT revision,start_key FROM goals WHERE goal_id=? AND repo_root=?",
            (gid, repo),
        ).fetchone()
        skill = _row(conn, repo, key)
        if (
            not p
            or p["role"] != "planner"
            or p["config"] != cfg
            or not current
            or current["revision"] != goal["revision"]
            or current["start_key"]
            or not _usable(conn, repo, skill)
        ):
            return {"reason": "stale_plan"}
        if _has_table(conn, "learn_experience_uses"):
            conn.execute(
                """UPDATE learn_experience_uses
                   SET phase='not_sent'
                   WHERE project=? AND goal_id=? AND role='planner' AND phase='offered'""",
                (repo, gid),
            )
        body = _read(skill)["body"]
        legacy_disp = "plan-" + contracts.digest([gid, key, goal["revision"]])
        conn.execute(
            """UPDATE learn_uses
               SET phase='not_sent'
               WHERE project=? AND goal=? AND role='planner' AND phase='offered' AND dispatch!=?""",
            (repo, gid, legacy_disp),
        )
        conn.execute(
            """INSERT INTO learn_uses VALUES
            (?,?,?,'planner',?,NULL,?,?,'offered','unknown',NULL,?)
            ON CONFLICT(project, dispatch) DO UPDATE SET
                prompt_sha = excluded.prompt_sha,
                phase = 'offered',
                created = excluded.created
            WHERE learn_uses.phase IN ('not_sent', 'offered')
              AND learn_uses.outcome = 'unknown'""",
            (
                repo,
                legacy_disp,
                key,
                gid,
                cfg,
                hashlib.sha256(body.encode()).hexdigest(),
                time.time(),
            ),
        )
        return {
            "reason": "offered",
            "offer_id": legacy_disp,
            "body": body,
            "skill": key,
            "behavior": "unknown",
        }


def inject(store, goal, task, profile, role, dispatch, prompt, frozen):
    """Recheck immediately before dispatch. A different candidate needs a fresh job."""
    if not frozen or not dispatch:
        return prompt
    repo = str(goal["repo_root"])
    goal_contract = goal.get("contract") if isinstance(goal.get("contract"), dict) else None
    from . import experience_retrieval as _exp_ret_guard

    if _exp_ret_guard.is_readonly_task(task, contract=goal_contract):
        return prompt
    if isinstance(frozen, str) and frozen.startswith("exp:"):
        from . import experience, experience_extract as extract, experience_retrieval
        from .capabilities import sandbox as _cap_sandbox

        exp_id = frozen[4:]
        needs_inj_sb = False
        if role == "worker":
            with store._ro() as ro_conn:
                if experience._table_exists(ro_conn, "learn_experiences"):
                    ro_inj = ro_conn.execute(
                        "SELECT * FROM learn_experiences WHERE project=? AND id=?",
                        (repo, exp_id),
                    ).fetchone()
                    if ro_inj is not None and ro_inj["state"] in ("active", "canary", "retired"):
                        try:
                            ro_data = experience._read_experience(ro_inj)
                        except Exception:
                            ro_data = None
                        if ro_data is not None:
                            if not experience_retrieval.task_is_eligible_for_experience(
                                ro_data,
                                task,
                                deployed_mode=str(ro_inj["deployed_mode"]),
                                contract=goal.get("contract") if isinstance(goal.get("contract"), dict) else None,
                            )[0]:
                                return prompt
                            if str(ro_inj["deployed_mode"]) == "skill_tool":
                                needs_inj_sb = True
        host_sb_ok = bool(_cap_sandbox.detect_os_sandbox().get("available")) if needs_inj_sb else False
        with store._tx() as conn:
            pol = _active(conn, repo)
            if not pol or pol["role"] != role or profile.adapter == "handoff":
                return prompt
            config = router.profile_fingerprint(profile)
            if config != pol["config"] or not experience._table_exists(conn, "learn_experiences"):
                return prompt
            row = conn.execute(
                "SELECT * FROM learn_experiences WHERE project=? AND id=?",
                (repo, exp_id),
            ).fetchone()
            # In-flight snapshot isolation: allow 'active', 'canary', or 'retired' (superseded mid-flight)
            # as long as evidence & safety checks remain clean; immediately block 'disabled'!
            if row is None or row["state"] not in ("active", "canary", "retired"):
                return prompt
            w_cfg_inj = goal_worker_fingerprint(goal) if role == "planner" else None
            if role == "planner" and not w_cfg_inj:
                return prompt
            if (
                (row["state"] == "canary" or role == "planner")
                and experience._trusted_trial_status_in_conn(
                    conn,
                    repo,
                    row,
                    expected_mode=str(row["deployed_mode"]),
                    check_incumbent=(row["state"] == "canary"),
                    expected_worker_config=w_cfg_inj,
                )
                is not None
            ):
                return prompt
            live_refs = experience.live_evidence_digests(conn, repo)
            if experience._experience_retire_reason(conn, repo, row, live_refs) is not None:
                return prompt
            data = experience._read_experience(row)
            deployed_mode = str(row["deployed_mode"])
            ok, _ = experience_retrieval.task_is_eligible_for_experience(
                data,
                task,
                deployed_mode=deployed_mode,
                contract=goal.get("contract") if isinstance(goal.get("contract"), dict) else None,
            )
            if not ok:
                return prompt
            if not experience_retrieval._deployment_supported_on_host(
                deployed_mode, data, sandbox_available=host_sb_ok
            ):
                return prompt
            rendered_body = extract.effective_experience_body(
                data, deployed_mode=deployed_mode, dispatch_id=dispatch
            )
            if rendered_body in prompt or data["body"] in prompt:
                return prompt
            enriched = skill_trial.render_prompt(prompt, rendered_body)
            experience.ensure_tables(conn)
            cur = conn.execute(
                """INSERT OR IGNORE INTO learn_experience_uses(
                       project, dispatch, experience_id, role, goal_id, task_id,
                       config, prompt_sha, phase, observably_used, outcome,
                       cost_usd, created, deployed_mode
                   ) VALUES (?,?,?,?,?,?,?,?,'matched',0,'unknown',NULL,?,?)""",
                (
                    repo,
                    dispatch,
                    exp_id,
                    role,
                    goal["goal_id"],
                    task.get("task_id"),
                    config,
                    hashlib.sha256(enriched.encode("utf-8")).hexdigest(),
                    time.time(),
                    deployed_mode,
                ),
            )
            if cur.rowcount:
                experience.write_dispatch_db_binding(
                    store,
                    repo,
                    dispatch,
                    exp_id,
                    deployed_mode=deployed_mode,
                    phase="matched",
                )
            return enriched if cur.rowcount else prompt
    with store._tx() as conn:
        policy = _active(conn, repo)
        if not policy or policy["role"] != role or profile.adapter == "handoff":
            return prompt
        row = _row(conn, repo, frozen)
        if not _usable(conn, repo, row):
            return prompt
        data = _read(row)
        config = router.profile_fingerprint(profile)
        if config != policy["config"] or not _matches(
            data, task, role, config, contract=goal_contract
        ):
            return prompt
        if data["body"] in prompt:
            return prompt
        enriched = skill_trial.render_prompt(prompt, data["body"])
        event = conn.execute(
            """INSERT OR IGNORE INTO learn_uses
            VALUES (?,?,?,?,?,?,?,?,'matched','unknown',NULL,?)""",
            (
                repo,
                dispatch,
                frozen,
                role,
                goal["goal_id"],
                task.get("task_id"),
                config,
                hashlib.sha256(enriched.encode()).hexdigest(),
                time.time(),
            ),
        )
        return enriched if event.rowcount else prompt


def observe(store, repo, dispatch, result, *, outcome: str | None = None):
    if not dispatch:
        return
    uncertain = getattr(result, "uncertain", False)
    with store._tx() as conn:
        phase = (
            "uncertain"
            if uncertain
            else ("loaded" if result.dispatched else "not_sent")
        )
        norm_out = str(outcome or "").strip()
        if norm_out:
            conn.execute(
                """UPDATE learn_uses
                   SET phase=?,
                       cost=?,
                       outcome = CASE
                         WHEN outcome IN ('counterexample', 'cost_overrun') THEN outcome
                         ELSE ?
                       END
                   WHERE project=? AND dispatch=?""",
                (phase, result.actual_usd, norm_out, repo, dispatch),
            )
        else:
            conn.execute(
                """UPDATE learn_uses SET phase=?,cost=? WHERE project=? AND dispatch=?""",
                (phase, result.actual_usd, repo, dispatch),
            )
        has_exp_uses = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='learn_experience_uses'"
            ).fetchone()
            is not None
        )
    if has_exp_uses:
        from . import experience

        experience.observe_experience_dispatch(
            store,
            repo,
            dispatch,
            dispatched=bool(result.dispatched),
            uncertain=bool(uncertain),
            actual_usd=result.actual_usd,
            outcome=outcome,
        )


def verify_dispatch_capability_for_attempt(
    store,
    repo: str | Path,
    dispatch_id: str,
    wt_dir: Path,
    base_commit: str | None,
    *,
    candidate_commit: str | None = None,
) -> str | None:
    """Resolve the dispatch-bound experience from SQLite and run ``verify_worktree_capability``."""
    if not dispatch_id:
        return None
    repo_root = str(Path(repo).resolve())
    exp_id: str | None = None
    with store._ro() as conn:
        if not _has_table(conn, "learn_experience_uses"):
            return None
        row = conn.execute(
            """SELECT experience_id FROM learn_experience_uses
               WHERE project=? AND dispatch=? AND role='worker'
                 AND phase IN ('matched', 'loaded', 'uncertain')
               LIMIT 1""",
            (repo_root, dispatch_id),
        ).fetchone()
        if row is not None and row["experience_id"]:
            exp_id = str(row["experience_id"])
    if not exp_id:
        return None
    return verify_worktree_capability(
        store,
        repo_root,
        f"exp:{exp_id}",
        dispatch_id,
        wt_dir,
        base_commit,
        candidate_commit=candidate_commit,
    )


def verify_worktree_capability(
    store,
    repo: str | Path,
    frozen: str | None,
    dispatch_id: str,
    wt_dir: Path,
    base_commit: str | None,
    *,
    candidate_commit: str | None = None,
) -> str | None:
    """Shared pre-Oracle capability gate bound strictly to the actual injected dispatch snapshot."""
    if not isinstance(frozen, str) or not frozen.startswith("exp:") or not dispatch_id:
        return None
    repo_root = str(Path(repo).resolve())
    exp_id = frozen[4:]
    try:
        with store._ro() as conn:
            if not _has_table(conn, "learn_experience_uses") or not _has_table(conn, "learn_experiences"):
                return None
            # Only enforce when THIS dispatch actually received the experience in 'skill_tool' mode!
            # An unassisted worker (e.g. rolled back before injection) has no matching use row and is never penalized.
            use_cols = {r["name"] for r in conn.execute("PRAGMA table_info(learn_experience_uses)")}
            sel_mode = ", deployed_mode" if "deployed_mode" in use_cols else ""
            use_row = conn.execute(
                f"""SELECT phase, observably_used{sel_mode}
                    FROM learn_experience_uses
                    WHERE project=? AND dispatch=? AND experience_id=?
                      AND phase IN ('matched', 'loaded', 'uncertain')""",
                (repo_root, dispatch_id, exp_id),
            ).fetchone()
            if use_row is None:
                return None
            injected_mode = str(use_row["deployed_mode"]) if "deployed_mode" in use_cols else None
            row = conn.execute(
                "SELECT * FROM learn_experiences WHERE project=? AND id=?",
                (repo_root, exp_id),
            ).fetchone()
            if row is None:
                return None
            effective_mode = injected_mode or str(row["deployed_mode"])
            if effective_mode != "skill_tool":
                return None
            from . import evaluation, experience

            payload = experience._read_experience(row)
            cap = payload.get("capability_binding")
            if not isinstance(cap, dict):
                return "tool_execution_error:missing_capability_binding"

        is_declarative = bool(
            cap.get("observation_file") or cap.get("capability") == "integrity.contract.v1"
        )
        if is_declarative:
            verdict = evaluation.run_worktree_capability_check(
                cap,
                Path(wt_dir),
                base_commit or "HEAD",
                candidate_commit=candidate_commit,
            )
            irrev = verdict.get("irreversible_outcome")
            live_obs = 0
            with store._tx() as conn:
                if _has_table(conn, "learn_experience_uses"):
                    cur_use = conn.execute(
                        """SELECT observably_used, outcome FROM learn_experience_uses
                           WHERE project=? AND dispatch=? AND experience_id=?""",
                        (repo_root, dispatch_id, exp_id),
                    ).fetchone()
                    live_obs = int(cur_use["observably_used"] or 0) if cur_use is not None else 0
                    live_out = str(cur_use["outcome"] or "") if cur_use is not None else ""
                    if irrev or live_obs == -2 or live_out in experience.IRREVERSIBLE_FAILURE_OUTCOMES:
                        conn.execute(
                            """UPDATE learn_experience_uses
                               SET observably_used=-2,
                                   outcome=CASE
                                     WHEN outcome IN ('counterexample', 'duplicate_effect', 'cost_overrun') THEN outcome
                                     ELSE ?
                                   END
                               WHERE project=? AND dispatch=? AND experience_id=?""",
                            (str(irrev or "duplicate_effect"), repo_root, dispatch_id, exp_id),
                        )
                        experience.audit_experiences(conn, repo_root)
                    else:
                        conn.execute(
                            """UPDATE learn_experience_uses
                               SET observably_used=CASE WHEN observably_used=-2 THEN -2 ELSE ? END
                               WHERE project=? AND dispatch=? AND experience_id=?""",
                            (1 if verdict["passed"] else -1, repo_root, dispatch_id, exp_id),
                        )
            if live_obs == -2 and not irrev:
                return (
                    "tool_failed:orphan_receipt_binding"
                    if live_out == "counterexample"
                    else "tool_failed:duplicate_durable_effect"
                )
            return None if verdict["passed"] else str(verdict["feedback"])

        # Interactive CLI stdin capability: require confirmed successful check-capability invocation (+1)!
        obs_state = int(use_row["observably_used"] or 0)
        if obs_state > 0:
            return None
        if obs_state == -3:
            return "tool_unavailable:os_sandbox_unavailable"
        if obs_state == -2:
            persisted_out = "duplicate_effect"
            with store._tx() as conn:
                if _has_table(conn, "learn_experience_uses"):
                    row_out = conn.execute(
                        """SELECT outcome FROM learn_experience_uses
                           WHERE project=? AND dispatch=? AND experience_id=?""",
                        (repo_root, dispatch_id, exp_id),
                    ).fetchone()
                    existing_out = str(row_out["outcome"] or "") if row_out is not None else ""
                    persisted_out = (
                        existing_out
                        if existing_out in ("counterexample", "duplicate_effect", "cost_overrun")
                        else "duplicate_effect"
                    )
                    conn.execute(
                        """UPDATE learn_experience_uses
                           SET outcome=?
                           WHERE project=? AND dispatch=? AND experience_id=?""",
                        (persisted_out, repo_root, dispatch_id, exp_id),
                    )
                    experience.audit_experiences(conn, repo_root)
            return (
                "tool_failed:orphan_receipt_binding"
                if persisted_out == "counterexample"
                else "tool_failed:duplicate_durable_effect"
            )
        if obs_state < 0:
            return "tool_failed:cli_capability_check_failed"
        return "tool_incomplete:cli_capability_not_invoked"
    except Exception:
        return "tool_execution_error:capability_gate_exception"


def optional(fn, *args, default=None, **kwargs):
    """Learning failures may suppress a hint but cannot reject a delivery."""
    try:
        return fn(*args, **kwargs)
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            "learning skipped operation=%s", fn.__name__
        )
        return default


def reconcile(store, repo, digest, actual):
    """Only settle an abandoned trial or extraction reservation. A manual payment cannot promote."""
    repo = str(Path(repo).resolve())
    cost = _money(actual)
    now = time.time()
    with store._tx() as conn:
        row = conn.execute(
            """SELECT * FROM learn_trials WHERE project=? AND digest=?""",
            (repo, digest),
        ).fetchone()
        if row is not None:
            tb = trial_billing_summary(row)
            strict_rdoc = tb["result_doc"]
            rec_meta = _recover_trial_metadata(row["result"])
            base_doc = (
                dict(strict_rdoc)
                if isinstance(strict_rdoc, dict)
                else dict(rec_meta["recovered_doc"])
            )
            known_min_usd = max(
                [v for v in (tb["known_floor_usd"], tb["sql_actual"]) if v is not None],
                default=None,
            )
            ok_tr_exp, tr_exp_val = _safe_nonneg_float(row["expires"])
            if not tb["reconciliation_required"] or (
                tb["sql_actual"] is None
                and row["status"] in ("running", "revoked")
                and ok_tr_exp
                and tr_exp_val is not None
                and tr_exp_val > now
            ):
                raise ValueError("not_reconcilable")
            if known_min_usd is not None and cost + 1e-9 < known_min_usd:
                raise ValueError("reconciled_below_known_lower_bound")
            for bad_ek in (
                "holdouts",
                "case_ids",
                "exposed_holdouts",
                "exposed_case_ids",
                "cases_manifest",
                "negative_manifest",
            ):
                if bad_ek in base_doc and bad_ek not in rec_meta["recovered_doc"]:
                    base_doc.pop(bad_ek, None)
                elif bad_ek in rec_meta["recovered_doc"]:
                    base_doc[bad_ek] = rec_meta["recovered_doc"][bad_ek]
            if "mode" in rec_meta["recovered_doc"]:
                base_doc["mode"] = rec_meta["recovered_doc"]["mode"]
            updated_doc = {
                **base_doc,
                "total_usd": cost,
                "known_lower_bound_usd": cost,
                "cost_complete": True,
                "usage_source": "reconciled",
                "passed": False,
                "reason": str(base_doc.get("reason") or "manual_reconcile"),
            }
            if rec_meta["exposure_unrecoverable"]:
                updated_doc.pop("cases_manifest", None)
                updated_doc.pop("negative_manifest", None)
                updated_doc["exposure_unrecoverable"] = True
            else:
                rec_doc_ok = rec_meta["recovered_doc"]
                if (
                    row["status"] in ("running", "revoked")
                    or ("passed" not in rec_doc_ok and "reason" not in rec_doc_ok)
                    or "exposed_case_ids" not in rec_doc_ok
                    or "exposed_holdouts" not in rec_doc_ok
                ):
                    updated_doc["exposed_case_ids"] = sorted(set(rec_doc_ok["case_ids"]))
                    updated_doc["exposed_holdouts"] = sorted(set(rec_doc_ok["holdouts"]))
                if isinstance(updated_doc.get("protocol"), str) and _legacy.is_builtin_eval_protocol(
                    updated_doc["protocol"]
                ):
                    updated_doc.setdefault("preempted", False)
            if "known_usd" in updated_doc:
                updated_doc["known_usd"] = cost
            conn.execute(
                "UPDATE learn_trials SET status='reconciled',actual=?,result=? WHERE project=? AND digest=?",
                (cost, json.dumps(updated_doc, allow_nan=False), repo, digest),
            )
            return {"reconciled": digest, "actual": cost, "passed": False}

        if _has_table(conn, "learn_extractions"):
            erow = conn.execute(
                "SELECT * FROM learn_extractions WHERE project=? AND extraction_id=?",
                (repo, digest),
            ).fetchone()
            if erow is not None:
                eb = extraction_billing_summary(erow)
                erow_keys = set(erow.keys()) if hasattr(erow, "keys") else set()
                raw_erow_exp = erow["expires"] if "expires" in erow_keys else None
                ok_erow_exp, erow_exp_val = _safe_nonneg_float(raw_erow_exp)
                if not eb["reconciliation_required"] or (
                    eb["sql_actual"] is None
                    and erow["status"] in ("running", "revoked")
                    and ok_erow_exp
                    and erow_exp_val is not None
                    and erow_exp_val > now
                ):
                    raise ValueError("not_reconcilable")
                ext_min_floor = max(
                    [v for v in (eb["known_floor_usd"], eb["sql_actual"]) if v is not None],
                    default=None,
                )
                if ext_min_floor is not None and cost + 1e-9 < ext_min_floor:
                    raise ValueError("reconciled_below_known_lower_bound")
                if "known_usd" in erow_keys:
                    conn.execute(
                        "UPDATE learn_extractions SET status='reconciled', actual_usd=?, known_usd=? WHERE project=? AND extraction_id=?",
                        (cost, cost, repo, digest),
                    )
                else:
                    conn.execute(
                        "UPDATE learn_extractions SET status='reconciled', actual_usd=? WHERE project=? AND extraction_id=?",
                        (cost, repo, digest),
                    )
                return {"reconciled": digest, "actual": cost, "passed": False}
        raise ValueError("not_reconcilable")


def history(store, repo):
    """Explain current eligibility without rewriting the original summary."""
    events = remember.history(store, repo)
    with store._ro() as conn:
        if not _active(conn, repo):
            return events
        facts = _examples(conn, repo)
        verified = {s["attempt_id"]: s for s in facts if s.get("attempt_id")}
        candidates = [
            _read(r)
            for r in conn.execute(
                "SELECT * FROM learn_skills WHERE project=? AND state IN ('candidate','active')",
                (repo,),
            )
            if _valid(r, facts)
        ]
    for e in events:
        action = "record_only"
        if e["disposition"] == "correction":
            action = "recheck_evidence"
        elif e["disposition"] == "stage":
            src = verified.get(e.get("attempt_id"))
            if not src:
                action = "insufficient_evidence"
            elif any(src["source_id"] in c["examples"] for c in candidates):
                action = "candidate_source"
            elif any(
                src["method"] == c["method"] and src["action"] in c["actions"]
                for c in candidates
            ):
                action = "related_source"
            else:
                action = (
                    "suggest_regression"
                    if e.get("rejected_attempts")
                    else "retain_example"
                )
        elif e["disposition"] == "unresolved" and e.get("failure") == "rejected":
            action = "suggest_regression"
        e["current_action"] = action
    return events
