"""Transaction-local checks for serial OpenSpec continuations."""

from __future__ import annotations

import json
import sqlite3

from . import contracts, oracle, policy
from .store import ConflictError, NotFoundError


def version_ids(conn: sqlite3.Connection, goal_id: str) -> list[str]:
    """Walk to the root, then follow only the unique 4.0 child at each step."""
    rows = conn.execute(
        f"""WITH RECURSIVE ancestors(id, parent, version) AS (
            SELECT goal_id, parent_goal, policy_version FROM goals WHERE goal_id=?
            UNION
            SELECT g.goal_id, g.parent_goal, g.policy_version
            FROM ancestors a JOIN goals g ON g.goal_id=a.parent
            WHERE a.version={policy.SERIES_VERSION}
        ), versions(id, ordinal) AS (
            SELECT id, 1 FROM ancestors WHERE version!={policy.SERIES_VERSION}
            UNION ALL
            SELECT g.goal_id, v.ordinal + 1
            FROM versions v JOIN goals g ON g.parent_goal=v.id
            WHERE g.policy_version={policy.SERIES_VERSION}
        ) SELECT id FROM versions ORDER BY ordinal""",
        (goal_id,),
    )
    ids = [row[0] for row in rows]
    if not ids:
        raise NotFoundError(f"goal not found or broken series: {goal_id}")
    return ids


def validate_parent_evidence(conn: sqlite3.Connection, parent: dict) -> None:
    """Only a base from the frozen contract or a checked commit may carry over."""
    contract = parent["contract"]
    contracts.validate_contract(contract)
    gid = parent["goal_id"]
    sha = parent["working_sha"]
    if not sha or parent["base_sha"] != contract["base_sha"]:
        raise ConflictError("invalid parent base")
    final = parent["phase"] == "verified"
    if final:
        evidence = parent["final"]
        if not isinstance(evidence, dict) or not isinstance(evidence.get("attempt_id"), str):
            raise ConflictError("parent verification no longer valid")
    else:
        checkpoint = conn.execute(
            """SELECT attempt_id, receipt_json FROM checkpoints
               WHERE goal_id=? ORDER BY rowid DESC LIMIT 1""",
            (gid,),
        ).fetchone()
        if not checkpoint:
            return
        evidence = {
            "attempt_id": checkpoint["attempt_id"],
            "receipt": json.loads(checkpoint["receipt_json"]),
        }
    row = conn.execute(
        """SELECT a.attempt_id, a.status, a.rejection_reason, a.base_commit, a.candidate_commit,
                  a.oracle_receipt_json, t.scenario_ids_json, t.kind, t.description, t.status AS task_status
           FROM attempts a JOIN tasks t ON a.task_id=t.task_id AND a.goal_id=t.goal_id
           WHERE a.goal_id=? AND a.attempt_id=? AND a.status='verified'
             AND a.rejection_reason IS NULL AND a.candidate_commit=?
             AND t.status='verified' AND (t.kind='final')=?""",
        (gid, evidence.get("attempt_id"), sha, final),
    ).fetchone()
    if not row:
        raise ConflictError("parent verification no longer valid")
    receipt = json.loads(row["oracle_receipt_json"] or "null")
    if final:
        task = {"kind": row["kind"], "description": row["description"], "status": row["task_status"]}
        if not oracle.final_bound(parent, task, {**row, "oracle_receipt": receipt}, sha):
            raise ConflictError("parent verification no longer valid")
    elif not isinstance(receipt, dict) or receipt.get("passed") is not True or receipt != evidence["receipt"]:
        raise ConflictError("parent verification no longer valid")
    oracle.validate_receipt(
        contract,
        receipt,
        scope="final" if final else "stage",
        candidate_commit=sha,
        scenario_ids=json.loads(row["scenario_ids_json"]),
    )


def validate_successor(
    parent: dict,
    contract: dict,
    repo: str,
    holdout_dir: str,
    total: float,
    daily: float,
    budget_policy: str,
) -> None:
    """Compare authorization to live state after acquiring the SQLite write lock."""
    prior = parent["contract"]
    series = contract["series"]
    changes = prior.get("series", {}).get("changes", [prior["change"]])
    if (
        series["parent_goal"] != parent["goal_id"]
        or series["parent_revision"] != parent["revision"]
        or series["parent_digest"] != prior["contract_digest"]
        or contract["base_sha"] != parent["working_sha"]
        or contract["change"] in changes
        or series["changes"] != [*changes, contract["change"]]
        or repo != parent["repo_root"]
    ):
        raise ConflictError("parent revision, base or chain changed")
    budget_policy_ok = (
        budget_policy == parent["budget_policy"]
        or (
            budget_policy in ("soft", "observe")
            and parent["budget_policy"] in ("hard", "soft")
            and (contract.get("policy") or {}).get("execution_runtime") == "orca"
        )
    )
    if (
        not budget_policy_ok
        or total != parent["total_budget_usd"]
        or daily != parent["daily_budget_usd"]
        or holdout_dir != parent["holdout_dir"]
        or contract["oracle_digest"] != prior["oracle_digest"]
    ):
        raise ConflictError(
            "continuation requires unchanged budget and verification policy"
        )
    contracts.validate_scopes(prior, contract["write_scopes"])
    contracts.validate_composition(parent, contract)
