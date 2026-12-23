"""UTC, lease and recovery integration tests. Real SQLite, worktrees and Oracle subprocesses."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kapi.v3 import daemon, router
from kapi.v3.store import BudgetExceededError, ConflictError, KapiStore
from test_v3_daemon_and_cli import _init_git_repo


@pytest.fixture
def clock(monkeypatch):
    # Fake only the process wall clock; the ledger and daemon use the same UTC time.
    current = [1_800_000_000.0]
    monkeypatch.setattr(time, "time", lambda: current[0])
    return current


def _goal(tmp_path, **kwargs):
    store = KapiStore(tmp_path / "state.sqlite")
    settings = dict(
        title="export",
        objective="compatibility",
        repo_root=tmp_path,
        oracle_cmd="python3 oracle.py",
        total_budget_usd=10,
        daily_budget_usd=3,
    )
    goal = store.create_goal(**(settings | kwargs))
    return store, goal["goal_id"]


def _aux(store, gid, cost, **kw):
    return store.reserve_auxiliary_budget(
        goal_id=gid, provider="test", model="test", estimated_max_usd=cost, **kw
    )


def _settle(store, gid, res, cost, **kw):
    return store.settle_auxiliary_budget(
        goal_id=gid,
        provider="test",
        model="test",
        reserved_usd=res["reserved_usd"],
        reserve_utc_day=res["utc_day"],
        reservation_id=res["reservation_id"],
        actual_usd=cost,
        **kw,
    )


def _reserve(store, gid, cost, **kw):
    task = store.add_task(gid, subject="step", description="step")
    return store.reserve_attempt(
        goal_id=gid,
        provider="test",
        model="test",
        task_id=task["task_id"],
        estimated_max_usd=cost,
        **kw,
    )


def _handle(store, gid, cost, action="replan"):
    return store.handle_budget_block(
        goal_id=gid,
        expected_revision=store.get_goal(gid)["revision"],
        estimated_needed_usd=cost,
        action_key=action,
    )


def test_daily_wait_persists_and_only_one_scheduler_can_wake(tmp_path, clock):
    store, gid = _goal(tmp_path)
    _settle(store, gid, _aux(store, gid, 2.5), 2.5)
    with store._tx() as conn:
        conn.execute(
            "UPDATE goals SET rounds_completed=3,no_progress_streak=2 WHERE goal_id=?",
            (gid,),
        )
    assert _handle(store, gid, 1)["action"] == "daily_wait"
    wait = store.get_goal(gid)
    assert wait["phase"] == "active" and not store.list_approvals(gid)
    assert wait["wake_at"] == (clock[0] // 86400 + 1) * 86400
    assert wait["wait_required_usd"] == 1 and wait["wait_action_key"] == "replan"
    clock[0] -= 86400
    assert not store.wake_daily(gid, wait["wait_id"])
    with pytest.raises(ConflictError):
        _aux(store, gid, 0)
    clock[0] = wait["wake_at"] + 86400 * 2
    barrier = threading.Barrier(2)

    def compete():
        db = KapiStore(store.db_path)
        barrier.wait(timeout=5)
        return db.wake_daily(gid, wait["wait_id"])

    with ThreadPoolExecutor(2) as executor:
        jobs = [executor.submit(compete) for _ in range(2)]
        assert sorted(job.result() for job in jobs) == [False, True]
    after = store.get_goal(gid)
    assert after["wait_id"] is None and after["revision"] == wait["revision"]
    assert after["no_progress_streak"] == 2 and after["rounds_completed"] == 3
    assert store.count_events(gid, "goal.daily_rechecked") == 1
    assert store.get_budget_snapshot(gid).dispatchable_usd == 3


@pytest.mark.parametrize(
    "source", ["pause", "late_spend", "approval", "old_budget_pause"]
)
def test_manual_or_late_decision_beats_wake(tmp_path, clock, source):
    store, gid = _goal(tmp_path)
    reservation = _aux(store, gid, 2.5)
    _settle(store, gid, reservation, 2.5)
    if source != "old_budget_pause":
        _handle(store, gid, 1)
    before = store.get_goal(gid)
    if source == "late_spend":
        _settle(store, gid, reservation, 3, budget_violation=True)
    elif source == "approval":
        store.request_human_approval(
            goal_id=gid, kind="manual", title="Decision needed"
        )
    else:
        store.update_goal_phase(
            gid,
            expected_revision=before["revision"],
            phase="paused" if source == "pause" else "paused_budget",
        )
    clock[0] += 86400
    assert not store.wake_daily(gid, before["wait_id"] or "old")
    with pytest.raises(ConflictError):
        _aux(store, gid, 1)
    assert store.count_events(gid, "goal.daily_rechecked") == 0


@pytest.mark.parametrize(
    ("total", "cost", "code"),
    [
        (3, 1, "total_budget_insufficient"),
        (10, 4, "single_call_exceeds_day"),
    ],
)
def test_only_todays_shortfall_is_retryable(tmp_path, clock, total, cost, code):
    store, gid = _goal(tmp_path, total_budget_usd=total)
    _settle(store, gid, _aux(store, gid, 2.5), 2.5)
    assert _handle(store, gid, cost)["reason"] == code
    assert store.get_goal(gid)["phase"] == "paused_budget"
    assert not store.get_goal(gid)["wait_id"]
    assert len(store.list_approvals(gid)) == 1


@pytest.mark.parametrize("kind", ["primary", "auxiliary"])
def test_carryover_is_counted_and_released_on_original_day(tmp_path, clock, kind):
    store, gid = _goal(tmp_path)
    old = _reserve(store, gid, 2) if kind == "primary" else _aux(store, gid, 2)
    day1 = store.get_budget_snapshot(gid).utc_day
    clock[0] += 86400
    if kind == "primary":
        _settle(store, gid, _aux(store, gid, 0.5), 0.5)
        with pytest.raises(BudgetExceededError):
            _aux(store, gid, 1)
    else:
        # A separate primary can complete while last night's auxiliary is open.
        paid = _reserve(store, gid, 0.5)
        store.fail_attempt(attempt_id=paid["attempt_id"], actual_usd=0.5, reason="done")
        with pytest.raises(BudgetExceededError):
            _reserve(store, gid, 1)
    snap = store.get_budget_snapshot(gid)
    assert snap.dispatchable_usd == 0.5 and snap.today_remaining_usd == 2.5
    assert _handle(store, gid, 1)["action"] == "budget_waiting_inflight"
    assert not store.list_approvals(gid) and not store.get_goal(gid)["wait_id"]
    if kind == "primary":
        store.fail_attempt(attempt_id=old["attempt_id"], actual_usd=1.5, reason="done")
    else:
        _settle(store, gid, old, 1.5)
    assert store.get_budget_snapshot(gid, day1).today_used_usd == 0
    assert store.get_budget_snapshot(gid).dispatchable_usd == 1
    assert _aux(store, gid, 1)["reserved_usd"] == 1


def test_undispatched_releases_and_late_aux_delta_is_idempotent(tmp_path, clock):
    store, gid = _goal(tmp_path)
    _aux(store, gid, 1, require_dispatch_mark=True)
    clock[0] += 3600
    assert store.reclaim_expired_auxiliary_reservations(gid) == 1
    assert store.get_budget_snapshot(gid).total_used_usd == 0
    sent = _aux(store, gid, 1)
    clock[0] += 86400
    assert store.reclaim_expired_auxiliary_reservations(gid) == 1
    assert store.get_budget_snapshot(gid).today_used_usd == 1
    for _ in range(2):
        _settle(store, gid, sent, 1.2, budget_violation=True)
    assert store.get_budget_snapshot(gid).today_used_usd == 1.2
    assert len(store.list_approvals(gid)) == 1


@pytest.mark.parametrize("sent", [True, False])
def test_expired_handoff_never_replays_an_unresolved_request(tmp_path, clock, sent):
    store, gid = _goal(tmp_path, repo_root=_init_git_repo(tmp_path))
    item = _reserve(store, gid, 1)
    aid = item["attempt_id"]
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET external_kind='handoff' WHERE attempt_id=?", (aid,)
        )
    if sent:
        store.mark_attempt_running(aid, item["lease_token"])
    clock[0] += 86400
    daemon.reconcile_goal(store, gid)
    assert store.get_budget_snapshot(gid).total_reserved_usd == 0
    assert store.get_budget_snapshot(gid).total_committed_usd == int(sent)
    assert store.get_attempt(aid)["status"] == "timed_out"
    assert store.get_goal(gid)["phase"] == ("needs_human" if sent else "active")
    if sent:
        for _ in range(2):
            store.fail_attempt(attempt_id=aid, actual_usd=1.25, reason="late")
        assert store.get_budget_snapshot(gid).total_committed_usd == 1.25
        assert store.get_attempt(aid)["status"] == "timed_out"
        with pytest.raises(ConflictError):
            _aux(store, gid, 0.1)


def test_only_changed_artifacts_can_renew_and_deadline_is_absolute(tmp_path, clock):
    repo = _init_git_repo(tmp_path)
    store, gid = _goal(tmp_path, repo_root=repo)
    item = _reserve(store, gid, 1, lease_ttl_sec=90, initial_lease_sec=45)
    aid, token = item["attempt_id"], item["lease_token"]
    store.mark_attempt_running(aid, token)
    poll = daemon._progress_callback(store, item, repo, daemon._git_head(repo), 45)
    clock[0] += 12
    assert (
        poll()
        and store.get_attempt(aid)["lease_expires_at"] == item["lease_expires_at"]
    )
    (repo / "score.txt").write_text("10.5")
    clock[0] += 12
    assert poll()
    renewed = store.get_attempt(aid)
    assert renewed["lease_expires_at"] == clock[0] + 45
    clock[0] += 12
    assert poll()
    assert store.get_attempt(aid)["lease_expires_at"] == renewed["lease_expires_at"]
    with pytest.raises(ConflictError):
        store.renew_lease(aid, token, progress_digest=renewed["progress_digest"])
    (repo / "score.txt").write_text("11")
    clock[0] += 12
    assert poll()
    assert store.get_attempt(aid)["lease_expires_at"] == item["dispatch_deadline"]
    assert store.count_events(gid, "attempt.renewed") == 2
    clock[0] += 60
    assert not poll()
    with pytest.raises(ConflictError):
        store.renew_lease(aid, token, progress_digest="a" * 64)


def test_active_manual_pause_revokes_observed_worker(tmp_path, clock):
    store, gid = _goal(tmp_path)
    item = _reserve(store, gid, 1, lease_ttl_sec=120, initial_lease_sec=60)
    aid, token = item["attempt_id"], item["lease_token"]
    store.mark_attempt_running(aid, token)
    assert store.dispatch_owned(aid, token) and not store.dispatch_owned(aid, "wrong")
    store.update_goal_phase(
        gid, phase="paused", expected_revision=store.get_goal(gid)["revision"]
    )
    assert not store.dispatch_owned(aid, token)
    with pytest.raises(ConflictError):
        store.renew_lease(aid, token, progress_digest="a" * 64)


def _cost(name="deepseek"):
    return router.estimate_max_reservation_usd(router.resolve_profile(name))


@pytest.mark.parametrize("global_loop", [False, True])
def test_worker_sleeps_utc_after_exact_daily_use_and_resumes_once(
    tmp_path, clock, monkeypatch, global_loop
):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = _init_git_repo(tmp_path)
    daily = _cost()
    store, gid = _goal(tmp_path, repo_root=repo, daily_budget_usd=daily)
    store.add_task(gid, subject="first", description="first")
    store.add_task(gid, subject="second", description="second")
    calls = []

    def dispatch(profile, prompt, cwd, max_budget_usd, **kwargs):
        calls.append(profile.name)
        (Path(cwd) / "score.txt").write_text(str(10 + len(calls)))
        return router.ExecutionResult(
            True, "ok", 0, profile.name, profile.model, actual_usd=daily
        )

    opts = {
        "goal_id": None if global_loop else gid,
        "max_ticks": 4,
        "dispatch_fn": dispatch,
    }
    daemon.run_daemon(store, **opts)
    wait = store.get_goal(gid)
    assert wait["wait_kind"] == "daily" and wait["wait_action_key"].startswith(
        "worker:"
    )
    assert not store.list_approvals(gid)
    assert wait["rounds_completed"] == 1 and calls == ["deepseek"]
    daemon.run_daemon(KapiStore(store.db_path), **opts)
    assert calls == ["deepseek"]
    clock[0] = wait["wake_at"]
    daemon.run_daemon(KapiStore(store.db_path), **opts)
    assert (
        calls == ["deepseek", "deepseek"] and store.get_goal(gid)["phase"] == "verified"
    )
    assert store.get_budget_snapshot(gid).today_used_usd == daily


@pytest.mark.parametrize("manual_pause", [False, True])
def test_review_wait_reuses_receipt_without_spending_failure_slots(
    tmp_path, clock, manual_pause
):
    repo = _init_git_repo(tmp_path)
    review_cost = router.estimate_max_reservation_usd(
        router.resolve_profile("qwen"), max_input_tokens=16000, max_output_tokens=2000
    )
    generation = _cost() - review_cost / 2
    store, gid = _goal(
        tmp_path,
        repo_root=repo,
        daily_budget_usd=_cost(),
        verifier_profile="qwen",
        verifier_review_mode="always",
    )
    store.add_task(gid, subject="upgrade", description="upgrade")
    calls = []

    def dispatch(profile, prompt, cwd, max_budget_usd, enable_tools=True, **kwargs):
        calls.append(profile.name)
        if not enable_tools:
            output = json.dumps(
                {
                    "verdict": "approve",
                    "reason": "score supported",
                    "claims": [
                        {
                            "id": "score",
                            "statement": "Metric is 55",
                            "source_url": "oracle://receipt",
                            "source_excerpt": '"metric_value": 55.0',
                            "evidence_strength": "strong",
                            "challenge_status": "upheld",
                        }
                    ],
                }
            )
            return router.ExecutionResult(
                True, output, 0, profile.name, profile.model, actual_usd=review_cost
            )
        (Path(cwd) / "score.txt").write_text("55.0")
        return router.ExecutionResult(
            True, "ok", 0, profile.name, profile.model, actual_usd=generation
        )

    def oracle(**kwargs):
        calls.append("oracle")
        return daemon._oracle.run_oracle(**kwargs)

    opts = {
        "worktree_base": tmp_path / "trees",
        "dispatch_fn": dispatch,
        "oracle_fn": oracle,
    }
    daemon.run_tick(store, gid, **opts)
    wait = store.get_goal(gid)
    assert wait["wait_kind"] == "daily" and wait["wait_action_key"].startswith(
        "review:"
    )
    for _ in range(4):
        assert daemon.run_tick(store, gid, **opts)["action"] == "daily_wait"
    assert calls == ["deepseek", "oracle"]
    (attempt,) = store.list_attempts(gid)
    assert attempt["oracle_receipt"] and not attempt["evidence_review"]
    assert not store.list_approvals(gid)
    if manual_pause:
        paused = store.update_goal_phase(
            gid, phase="paused", expected_revision=wait["revision"]
        )
        assert not paused["wait_id"]
        clock[0] = wait["wake_at"]
        assert daemon.run_tick(store, gid, **opts)["action"] == "idle"
        assert calls == ["deepseek", "oracle"]
        store.update_goal_phase(
            gid, phase="active", expected_revision=paused["revision"]
        )
    clock[0] = wait["wake_at"]
    daemon.run_tick(KapiStore(store.db_path), gid, **opts)
    assert calls == ["deepseek", "oracle", "qwen"]
    assert store.get_goal(gid)["phase"] == "verified"
    assert store.get_budget_snapshot(gid).today_used_usd == review_cost


def test_replanner_wait_does_not_consume_slot(tmp_path, clock):
    store, gid = _goal(tmp_path, daily_budget_usd=_cost(), target_metric=10)
    _settle(store, gid, _aux(store, gid, _cost()), _cost())
    result = daemon._try_autonomous_replan(
        store,
        store.get_goal(gid),
        router.resolve_profile("deepseek"),
        "tasks_exhausted",
        known_task_ids=set(),
        max_replans=3,
        replan_fn=daemon._autonomous_replan,
        dispatch_fn=lambda *a, **kw: pytest.fail("must not dispatch"),
    )
    assert result["action"] == "daily_wait"
    assert store.count_replan_slots(gid) == 0
    assert store.get_goal(gid)["wait_action_key"] == "replan"
