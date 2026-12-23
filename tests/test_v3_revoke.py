"""Regression cases for no-change ancestors and newly required optional work."""

import pytest

from kapi.v3 import daemon
from kapi.v3.store import KapiStore
from test_v3_contracts import git, repo as repo
from test_v3_delivery import add, setup_goal, start, tick


@pytest.mark.parametrize(
    ("prefix", "per_attempt"), [(False, True), (True, True), (True, False)]
)
def test_overrun_without_checkpoint_revokes_successors(repo, prefix, per_attempt):
    store, gid, ids = setup_goal(repo)
    deps = []
    if prefix:
        pre = add(store, gid, "earlier", ids[:1])
        deps = [pre["task_id"]]
    a = add(store, gid, "already satisfied", ids[:1], depends_on=deps)
    b = add(store, gid, "improve", ids[1:], depends_on=[a["task_id"]])
    c = add(store, gid, "flat", ids, depends_on=[b["task_id"]])
    start(store, gid)
    if prefix:
        tick(store, gid, score=20)
    prior = store.get_latest_checkpoint(gid)
    tick(store, gid, score=20 if prefix else 10)
    (bad,) = store.list_task_attempts(a["task_id"])
    assert bad["status"] == "verified" and bad["no_change"]
    assert store.get_latest_checkpoint(gid) == prior
    tick(store, gid, score=30)
    tick(store, gid, migration="installed")
    tick(store, gid)
    assert store.get_goal(gid)["phase"] == "verified"
    assert len(store.list_checkpoints(gid)) == 2 + int(prefix)

    for _ in range(2):
        result = store.fail_attempt(
            attempt_id=bad["attempt_id"],
            reason="late usage",
            budget_violation=per_attempt,
            actual_usd=2 if per_attempt else 55,
        )
        assert result["status"] == "rejected"
    store = KapiStore(store.db_path)
    goal = store.get_goal(gid)
    assert goal["phase"] == "paused_budget"
    assert store.get_latest_checkpoint(gid) == prior
    assert store.list_checkpoints(gid) == ([prior] if prefix else [])
    assert goal["best_checkpoint_id"] == (prior["checkpoint_id"] if prefix else None)
    assert goal["best_metric"] == (20 if prefix else None)
    assert not goal["final"] and goal["rewarded"] == (ids[:1] if prefix else [])
    assert goal["no_progress_streak"] == 3
    assert (
        store.get_attempt(bad["attempt_id"])["rejection_reason"]
        == "budget_cap_exceeded"
    )
    for task in (a, b, c):
        assert store.get_task(task["task_id"])["status"] == "failed"
    for child in (b, c):
        (item,) = store.list_task_attempts(child["task_id"])
        assert (
            item["status"] == "rejected"
            and item["rejection_reason"] == "ancestor_budget_invalidated"
        )
        assert item["oracle_receipt"]["passed"]  # retained only for diagnosis
    assert store.get_budget_snapshot(gid).total_used_usd == (2 if per_attempt else 55)
    daemon.reconcile_goal(store, gid)
    assert git(repo, "rev-parse", goal["goal_branch"]) == (
        prior["commit_sha"] if prefix else goal["base_sha"]
    )


@pytest.mark.parametrize(
    ("remaining", "hops", "valid"),
    [(2, 1, False), (3, 1, True), (3, 2, False), (4, 2, True)],
)
def test_plan_counts_old_optional_dependencies_once(repo, remaining, hops, valid):
    store, gid, ids = setup_goal(repo, rounds=remaining + 1)
    failed = add(store, gid, "A", ids[:1], max_retries=1)
    chain = [failed["task_id"]]
    for i in range(hops):
        step = add(
            store, gid, f"option{i}", ids[:1], optional=True, depends_on=chain[-1:]
        )
        chain.append(step["task_id"])
    start(store, gid)
    tick(store, gid, score=8)
    assert store.get_task(chain[0])["status"] == "failed"
    goal = store.get_goal(gid)
    before = store.list_tasks(gid)
    snapshot = {t["task_id"] for t in before}
    reservation = store.reserve_auxiliary_budget(
        goal_id=gid,
        provider="fixture",
        model="fixture",
        estimated_max_usd=0,
        note="replan",
        known_task_ids=snapshot,
        expected_revision=goal["revision"],
    )
    changes = [
        {"id": "A-retry", "reopen": chain[0]},
        {
            "subject": "B",
            "description": "integrate",
            "depends_on": [chain[-1], "A-retry"],
        },
    ]
    args = dict(
        expected_revision=goal["revision"],
        max_replans=3,
        known_task_ids=snapshot,
        reservation_id=reservation["reservation_id"],
        new_tasks=changes,
    )
    if valid:
        created = store.apply_replan(gid, **args)
        assert len(created) == 2
        assert store.get_task(chain[0])["status"] == "pending"
    else:
        with pytest.raises(ValueError, match="remaining work allowance"):
            store.apply_replan(gid, **args)
        assert store.list_tasks(gid) == before
        assert store.get_goal(gid)["revision"] == goal["revision"]
