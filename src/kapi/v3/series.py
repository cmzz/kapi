"""Read-only comparison of pre-declared impact predictions with full Oracle results."""

from __future__ import annotations

import json

from . import contracts, oracle, policy


def _observation(contract, task, attempt):
    sha = attempt["candidate_commit"]
    obs = {
        "attempt_id": attempt["attempt_id"],
        "sha": sha,
        "status": "unavailable",
        "missed": None,
    }
    reason = attempt.get("rejection_reason")
    if reason in ("ancestor_budget_invalidated", "budget_cap_exceeded"):
        return {**obs, "status": "revoked"}
    receipt = attempt.get("oracle_receipt")
    if (
        attempt["status"] not in ("verified", "rejected")
        or not isinstance(receipt, dict)
        or not sha
        or sha != task["description"]
        or sha != attempt["base_commit"]
    ):
        return obs
    try:
        oracle.validate_receipt(contract, receipt, scope="final", candidate_commit=sha)
    except (KeyError, TypeError, ValueError):
        return {**obs, "status": "invalid"}
    failed = {c["id"] for c in receipt["checks"] if not c["passed"]}
    predicted = contract.get("series", {}).get("predicted")
    if predicted is not None:
        obs["missed"] = sorted(failed.difference(predicted))
    return {
        **obs,
        "status": "measured",
        "failed": sorted(failed),
        "checks": [
            {k: c[k] for k in ("id", "passed", "sha256")} for c in receipt["checks"]
        ],
        "metric": receipt.get("metric_value"),
        "duration_ms": receipt.get("duration_ms"),
        "result_digest": receipt["result_digest"],
    }


def _version(store, gid, previous):
    goal = store.get_goal(gid)
    contract = goal["contract"]
    contracts.validate_contract(contract)
    series = contract.get("series")
    if previous:
        if (
            not series
            or series["parent_goal"] != previous["goal_id"]
            or series["parent_digest"] != previous["digest"]
            or goal["parent_goal"] != previous["goal_id"]
        ):
            raise ValueError("series_parent_mismatch")
    elif series:
        raise ValueError("series_missing_root")

    current = policy.working_sha(store.conn, gid)
    finals = {t["task_id"]: t for t in store.list_tasks(gid) if t["kind"] == "final"}
    results = []
    accepted = None
    for att in reversed(store.list_attempts(gid)):
        task = finals.get(att["task_id"])
        if not task:
            continue
        obs = _observation(contract, task, att)
        results.append(obs)
        if (obs["status"] == "measured" and not obs["failed"]
                and oracle.final_bound(goal, task, att, current)):
            accepted = current
    return {
        "goal_id": gid,
        "change": contract["change"],
        "digest": contract["contract_digest"],
        "created_by": goal["created_by"],
        "phase": goal["phase"],
        "base_sha": contract["base_sha"],
        "current_sha": current,
        "delivery_sha": accepted,
        "required": contract["scenario_ids"],
        "impact": {
            key: series[key]
            for key in (
                "added",
                "changed",
                "retired",
                "origins",
                "predicted",
                "unassessed",
                "reasons",
            )
        }
        if series
        else None,
        "finals": results,
        "challenges": [
            {**json.loads(row["payload_json"]), "at": row["created_at"]}
            for row in store.conn.execute(
                "SELECT payload_json, created_at FROM events "
                "WHERE goal_id=? AND kind='goal.challenged' ORDER BY seq", (gid,)
            )
        ],
    }


def report(store, gid):
    """The caller provides a single SQLite read snapshot, including budget and lineage."""
    versions = []
    for version_id in store.series_ids(gid):
        versions.append(_version(store, version_id, versions[-1] if versions else None))
    latest = versions[-1]
    return {
        "root": versions[0]["goal_id"],
        "latest": latest["goal_id"],
        "delivery_sha": latest["delivery_sha"],
        "budget": store.get_budget_snapshot(latest["goal_id"]).to_dict(),
        "versions": versions,
    }
