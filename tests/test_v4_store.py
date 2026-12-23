"""SQLite serial handoff, accounting and recovery against a real Git repository."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from test_v3_continuity import _aux, _settle
from test_v3_continuity import clock as clock  # noqa: PLC0414 - shared pytest fixture
from test_v3_contracts import DELTA, SCRIPT, git
from test_v3_contracts import repo as repo  # noqa: PLC0414 - shared pytest fixture
from test_v3_delivery import add, setup_goal, start, tick

from kapi.v3 import contracts, policy
from kapi.v3.store import (
    BudgetExceededError,
    ConflictError,
    NotFoundError,
    KapiStore,
    request_goal_id,
)


@pytest.fixture()
def chain(repo):
    judge = SCRIPT.replace(
        'assert Path("score").read_text() == "10"',
        'supported.extend(["compat/new/legacy", "compat/new/rollback", '
        '"compat/third/legacy", "compat/third/rollback"])',
    )
    (repo / "judge.py").write_text(judge)
    git(repo, "add", "judge.py")
    git(repo, "commit", "-m", "Bind support for the three changes in advance")
    for change in ("new", "third"):
        spec = repo / f"openspec/changes/{change}/specs/compat/spec.md"
        spec.parent.mkdir(parents=True)
        spec.write_text(DELTA.replace("Requirement: Export", f"Requirement: {change}"))
    return setup_goal(repo, total_budget_usd=10, daily_budget_usd=6)


def _phase(store, gid, phase):
    return store.update_goal_phase(
        gid, expected_revision=store.get_goal(gid)["revision"], phase=phase
    )


def _prepare(store, gid, change="new"):
    parent = store.series_parent(gid)
    shared = {
        "repo_root": parent["repo_root"],
        "base_branch": parent["working_sha"],
        "oracle_cmd": parent["oracle_cmd"],
        "protected_paths": parent["protected_paths"],
        "target_metric": parent["target_metric"],
    }
    return {
        **shared,
        "title": change,
        "objective": parent["objective"],
        "total_budget_usd": parent["total_budget_usd"],
        "daily_budget_usd": parent["daily_budget_usd"],
        "contract": contracts.compile_contract(
            change=change, predecessor=parent, **shared
        ),
        "parent_goal": gid,
        "request_id": change,
    }


def _deliver(store, gid, ids):
    add(store, gid, "step", ids)
    start(store, gid)
    tick(store, gid, score=30)
    tick(store, gid)
    goal = store.get_goal(gid)
    assert goal["phase"] == "verified"
    return goal["final"]["receipt"]["candidate_commit"]


@pytest.mark.parametrize("verified", [True, False])
def test_continuation_is_serial_and_restartable(chain, verified):
    store, gid, ids = chain
    if verified:
        sha = _deliver(store, gid, ids)
    else:
        add(store, gid, "stage", ids)
        start(store, gid)
        tick(store, gid, score=30)
        _phase(store, gid, "paused")
        sha = store.get_latest_checkpoint(gid)["commit_sha"]
    before = store.get_goal(gid)
    args = _prepare(store, gid)
    assert args["base_branch"] == sha != before["base_sha"]
    assert store.get_goal(gid) == before

    gate = threading.Barrier(2)

    def writer(request):
        gate.wait()
        try:
            return store.create_goal(**(args | {"request_id": request}))
        except ConflictError as exc:
            assert "successor" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(writer, ["A", "B"]))
    (child,) = [row for row in results if row is not None]
    replay = args | {"request_id": "A" if results[0] else "B"}
    child_id = request_goal_id(args["repo_root"], replay["request_id"])
    assert child_id == child["goal_id"]
    restarted = KapiStore(store.db_path)
    assert restarted.create_goal(**replay) == child
    assert restarted.series_ids(child_id) == [gid, child_id]
    assert restarted.get_goal(gid)["phase"] == ("verified" if verified else "aborted")
    with pytest.raises(ConflictError, match="closed"):
        _phase(restarted, gid, "active")
    with pytest.raises(ConflictError, match="reused"):
        restarted.create_goal(**(replay | {"objective": "other"}))


def test_shared_budget_utc_wait_and_legacy_links_do_not_mix(chain, clock):
    store, gid, _ = chain
    _settle(store, gid, _aux(store, gid, 5), 5)
    _phase(store, gid, "paused")
    child = store.create_goal(**_prepare(store, gid))["goal_id"]
    with pytest.raises(BudgetExceededError, match="daily"):
        _aux(store, child, 2)
    _settle(store, child, _aux(store, child, 1), 1)
    clock[0] += 86400
    store = KapiStore(store.db_path)
    _phase(store, child, "paused")
    third = store.create_goal(**_prepare(store, child, "third"))["goal_id"]
    independent = store.create_goal(
        title="legacy",
        objective="independent",
        repo_root=store.get_goal(gid)["repo_root"],
        oracle_cmd="python3 judge.py",
        parent_goal=gid,
    )["goal_id"]
    _settle(store, independent, _aux(store, independent, 7), 7)
    assert store.series_ids(independent) == [independent]
    with pytest.raises(BudgetExceededError, match="total_budget_insufficient"):
        _aux(store, third, 4.01)
    res = _aux(store, third, 4)
    for version in (gid, child, third):
        assert store.series_ids(version) == [gid, child, third]
        snap = store.get_budget_snapshot(version)
        assert snap.total_committed_usd == 6
        assert snap.today_committed_usd == 0
        assert snap.today_reserved_usd == snap.total_reserved_usd == 4
    _settle(store, third, res, 3)
    assert store.get_budget_snapshot(gid).total_used_usd == 9
    assert store.get_budget_snapshot(child).today_used_usd == 3
    assert store.get_budget_snapshot(independent).total_used_usd == 7


def test_upgrade_only_after_success_and_fence_old_open_writer(chain):
    store, gid, _ = chain
    _phase(store, gid, "paused")
    args = _prepare(store, gid)
    with closing(sqlite3.connect(store.db_path, isolation_level=None)) as old:
        old.create_function("kapi_writer_version", 0, lambda: 32)
        sql = "UPDATE goals SET title=title WHERE goal_id=?"
        assert old.execute(sql, (gid,)).rowcount == 1
        with pytest.raises(ConflictError):
            store.create_goal(**(args | {"budget_policy": "soft"}))
        assert old.execute("PRAGMA user_version").fetchone()[0] == 32
        assert old.execute(sql, (gid,)).rowcount == 1
        store.create_goal(**args)
        KapiStore(store.db_path)
        assert old.execute("PRAGMA user_version").fetchone()[0] == policy.SERIES_VERSION
        with pytest.raises(sqlite3.OperationalError, match="kapi_series_writer"):
            old.execute(sql, (gid,))
        with pytest.raises(sqlite3.OperationalError, match="kapi_series_writer"):
            old.execute("DELETE FROM budget_ledger WHERE goal_id=?", (gid,))
        assert not old.execute("PRAGMA foreign_key_check").fetchall()


def test_pending_and_stale_previews_do_not_consume_the_parent(chain):
    store, gid, _ = chain
    reserved = _aux(store, gid, 0)
    _phase(store, gid, "paused")
    with pytest.raises(ConflictError, match="unsettled"):
        store.series_parent(gid)
    _settle(store, gid, reserved, 0)
    args = _prepare(store, gid)
    _phase(store, gid, "active")
    _phase(store, gid, "paused")
    with pytest.raises(ConflictError, match="revision"):
        store.create_goal(**args)
    fresh = _prepare(store, gid)
    store.request_human_approval(goal_id=gid, title="scope", kind="scope_change")
    with pytest.raises(ConflictError, match="approval"):
        store.create_goal(**fresh)
    assert store.get_goal(gid)["phase"] == "paused"
    assert store.series_ids(gid) == [gid]


def test_authorization_is_rechecked_in_the_transaction(chain):
    store, gid, _ = chain
    _phase(store, gid, "paused")
    args = _prepare(store, gid)
    for options in [
        {"total_budget_usd": 11},
        {"daily_budget_usd": 7},
        {"budget_policy": "soft"},
    ]:
        with pytest.raises(ConflictError):
            store.create_goal(**(args | options))
    for changes in [
        {"base_sha": "a" * 40},
        {"write_scopes": ["extra"]},
        {"oracle_digest": "wrong"},
        {"protected_paths": []},
    ]:
        contract = args["contract"] | changes
        del contract["contract_digest"]
        contract["contract_digest"] = contracts.digest(contract)
        with pytest.raises((ConflictError, ValueError)):
            store.create_goal(**(args | {"contract": contract}))
    assert store.series_ids(gid) == [gid]
    assert store.get_goal(gid)["phase"] == "paused"


def test_corrupt_final_cannot_anchor_successor(chain):
    store, gid, ids = chain
    _deliver(store, gid, ids)
    args = _prepare(store, gid)
    with store._tx() as conn:
        conn.execute("UPDATE goals SET final_json=NULL WHERE goal_id=?", (gid,))
    with pytest.raises(ConflictError, match="verification"):
        store.create_goal(**args)
    assert store.series_ids(gid) == [gid]


def test_late_ancestor_violation_revokes_every_derived_proof(chain):
    store, gid, ids = chain
    _deliver(store, gid, ids)
    ancestor = store.get_goal(gid)["final"]["attempt_id"]
    child = store.create_goal(**_prepare(store, gid))["goal_id"]
    start(store, child)
    tick(store, child)
    third = store.create_goal(**_prepare(store, child, "third"))["goal_id"]
    start(store, third)
    tick(store, third)
    assert store.get_goal(third)["phase"] == "verified"
    for _ in range(2):
        store.fail_attempt(
            attempt_id=ancestor,
            reason="late amount",
            actual_usd=11,
            budget_violation=True,
        )
    store = KapiStore(store.db_path)
    for version in [gid, child, third]:
        goal = store.get_goal(version)
        assert goal["phase"] == "aborted" and goal["final"] is None
        assert goal["blocked_code"] == "series_ancestor_revoked"
        assert store.get_budget_snapshot(version).total_committed_usd == 11
        with pytest.raises(ConflictError, match="closed"):
            _phase(store, version, "active")
        if version != gid:
            assert store.list_attempts(version)[0]["status"] == "rejected"


def test_reclaimed_cost_reconciles_to_highest_known_value_on_latest_goal(chain, clock):
    store, gid, _ = chain
    res = _aux(store, gid, 2)
    clock[0] += 3600
    assert store.reclaim_expired_auxiliary_reservations(gid) == 1
    _phase(store, gid, "paused")
    child = store.create_goal(**_prepare(store, gid))["goal_id"]
    for cost in (3, 3, 2, 7, 7):
        _settle(store, gid, res, cost)
    assert store.get_goal(gid)["phase"] == "aborted"
    assert store.get_goal(child)["phase"] == "paused_budget"
    assert not store.list_approvals(gid)
    (approval,) = store.list_approvals(child)
    assert store.get_budget_snapshot(child).total_committed_usd == 7
    store.decide_approval(
        approval["approval_id"],
        decision="approved",
        add_daily_budget_usd=1,
        resume_goal=True,
    )
    assert store.get_budget_snapshot(gid).daily_budget_usd == 7
    assert store.get_goal(child)["phase"] == "active"


def test_previously_approved_per_attempt_violation_is_not_reopened_on_replay(chain):
    store, gid, _ = chain
    res = _aux(store, gid, 1)
    _settle(store, gid, res, 2, budget_violation=True)
    (approval,) = store.list_approvals(gid)
    store.decide_approval(
        approval["approval_id"], decision="approved", resume_goal=True
    )
    _phase(store, gid, "paused")
    child = store.create_goal(**_prepare(store, gid))["goal_id"]
    _settle(store, gid, res, 2, budget_violation=True)
    assert not store.list_approvals(child)
    assert store.get_goal(child)["phase"] == "active"


def test_live_attempt_blocks_continuation_even_with_zero_reservation(chain):
    store, gid, ids = chain
    task = add(store, gid, "run", ids)
    start(store, gid)
    attempt = store.reserve_attempt(
        goal_id=gid,
        task_id=task["task_id"],
        provider="local",
        model="local",
        estimated_max_usd=0,
    )
    _phase(store, gid, "paused")
    with pytest.raises(ConflictError, match="unsettled"):
        store.series_parent(gid)
    store.fail_attempt(attempt_id=attempt["attempt_id"], reason="cancelled")
    assert store.series_parent(gid)["working_sha"] == store.get_goal(gid)["base_sha"]


def test_missing_link_cannot_reset_accounting(chain):
    store, gid, _ = chain
    _phase(store, gid, "paused")
    child = store.create_goal(**_prepare(store, gid))["goal_id"]
    with store._tx() as conn:
        conn.execute("UPDATE goals SET parent_goal=NULL WHERE goal_id=?", (child,))
    with pytest.raises(NotFoundError, match="broken series"):
        _aux(store, child, 1)
    assert not store.list_ledger(child)


@pytest.mark.parametrize("resume_on_approval", [True, False])
def test_late_parent_charge_requires_fresh_final_when_tip_was_verified(
    chain, clock, resume_on_approval
):
    store, gid, _ = chain
    res = _aux(store, gid, 2)
    clock[0] += 3600
    assert store.reclaim_expired_auxiliary_reservations(gid) == 1
    _phase(store, gid, "paused")
    child = store.create_goal(**_prepare(store, gid))
    tip = child["goal_id"]
    sha = _deliver(store, tip, child["contract"]["scenario_ids"])
    original = store.get_goal(tip)["final"]
    checkpoints = store.list_checkpoints(tip)

    for _ in range(2):
        _settle(store, gid, res, 7)
    paused = store.get_goal(tip)
    assert paused["phase"] == "paused_budget"
    assert tick(store, tip)["action"] == "idle"
    (approval,) = store.list_approvals(tip)
    store.decide_approval(
        approval["approval_id"],
        decision="approved",
        add_daily_budget_usd=1,
        resume_goal=resume_on_approval,
    )
    store = KapiStore(store.db_path)
    if not resume_on_approval:
        _phase(store, tip, "active")
    assert tick(store, tip)["action"] == "goal_verified"
    assert paused["final"] is None
    prior = store.get_attempt(original["attempt_id"])
    assert prior["status"] == "rejected"
    assert prior["rejection_reason"] == "budget_cap_exceeded"
    assert prior["oracle_receipt"] == original["receipt"]
    assert store.get_task(prior["task_id"])["status"] == "obsolete"
    fresh = store.get_goal(tip)["final"]
    assert fresh["attempt_id"] != original["attempt_id"]
    assert fresh["receipt"]["candidate_commit"] == sha
    assert store.list_checkpoints(tip) == checkpoints
    assert store.get_budget_snapshot(tip).total_committed_usd == 7
    assert tick(store, tip)["action"] == "idle"


def test_store_requires_explicit_consent_for_changed_obligations(chain, repo):
    store, gid, _ = chain
    _phase(store, gid, "paused")
    spec = repo / "openspec/changes/new/specs/compat/spec.md"
    spec.write_text(
        DELTA.replace("ADDED", "MODIFIED").replace("load the file", "migrate it")
    )
    args = _prepare(store, gid)
    assert args["contract"]["series"]["requires_acceptance"]
    with pytest.raises(ConflictError, match="accept-replacements"):
        store.create_goal(**args)
    with pytest.raises(ConflictError, match="accept-replacements"):
        store.create_goal(**args, accept_replacements="false")
    assert store.series_ids(gid) == [gid]
    assert store.get_goal(gid)["phase"] == "paused"

    child = store.create_goal(**args, accept_replacements=True)
    assert store.create_goal(**args, accept_replacements=True) == child
    with pytest.raises(ConflictError, match="accept-replacements"):
        store.create_goal(**args)


def test_untrusted_caller_cannot_hide_replacement_by_rehashing_the_preview(chain, repo):
    store, gid, _ = chain
    _phase(store, gid, "paused")
    spec = repo / "openspec/changes/new/specs/compat/spec.md"
    spec.write_text(
        DELTA.replace("ADDED", "MODIFIED").replace("load the file", "reject the file")
    )
    args = _prepare(store, gid)
    altered = args["contract"]
    altered["series"]["requires_acceptance"] = False
    del altered["contract_digest"]
    altered["contract_digest"] = contracts.digest(altered)
    with pytest.raises((ValueError, ConflictError)):
        store.create_goal(**args)
    assert store.series_ids(gid) == [gid]
    assert store.get_goal(gid)["phase"] == "paused"
