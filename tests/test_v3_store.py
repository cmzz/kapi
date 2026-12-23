"""Tests for Kapi 3.0 SQLite WAL store, CAS, ready-queue, and concurrent budget ledger."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from kapi.v3.store import BudgetExceededError, ConflictError, KapiStore


def _make_store(tmp_path: Path) -> tuple[KapiStore, dict]:
    store = KapiStore(tmp_path / "kapi-v3.db")
    goal = store.create_goal(
        title="Optimize parser",
        objective="Increase throughput > 500 MB/s",
        repo_root=tmp_path,
        oracle_cmd="pytest -q",
        total_budget_usd=10.0,
        daily_budget_usd=5.0,
        max_no_progress_rounds=2,
        generator_profile="deepseek",
        verifier_profile="codex",
    )
    return store, goal


def test_goal_cas_and_dynamic_replan(tmp_path: Path) -> None:
    store, goal = _make_store(tmp_path)
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="Route A", description="Try A")

    # Stale revision rejected
    with pytest.raises(ConflictError):
        store.update_goal_phase(gid, expected_revision=99, phase="paused")

    # A delayed planner cannot silently discard work added before settlement.
    changes = [dict(subject="Route B", description="Try B")]
    with pytest.raises(ConflictError, match="ready task"):
        store.apply_replan(gid, expected_revision=1, new_tasks=changes,
                           known_task_ids={t1["task_id"]}, max_replans=1)
    with store._tx() as conn:
        conn.execute("UPDATE tasks SET status='failed' WHERE task_id=?", (t1["task_id"],))
    created = store.apply_replan(gid, expected_revision=1, new_tasks=changes,
                                 known_task_ids={t1["task_id"]}, max_replans=1)
    assert store.get_goal(gid)["revision"] == 2
    assert created[0]["subject"] == "Route B"
    assert store.get_task(t1["task_id"])["status"] == "failed"


def test_ready_queue_has_no_global_layer_barrier(tmp_path: Path) -> None:
    """Task C depends only on A; B staying pending/failed must NOT block C."""
    store, goal = _make_store(tmp_path)
    gid = goal["goal_id"]
    a = store.add_task(gid, subject="A", description="A", priority=10)
    b = store.add_task(gid, subject="B", description="B", priority=20)
    c = store.add_task(gid, subject="C", description="C", depends_on=[a["task_id"]], priority=30)

    ready_ids = [t["task_id"] for t in store.list_ready_tasks(gid)]
    assert ready_ids == [a["task_id"], b["task_id"]]

    # Verify A via attempt
    att = store.reserve_attempt(
        goal_id=gid, task_id=a["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=1.0
    )
    store.record_attempt_committed(
        attempt_id=att["attempt_id"],
        lease_token=att["lease_token"],
        candidate_commit="abc123",
        artifact_hash="h1",
        actual_usd=0.25,
    )
    fin = store.finalize_attempt_verification(
        attempt_id=att["attempt_id"],
        passed=True,
        metric_value=10.0,
        oracle_version="1",
        receipt={"passed": True, "metric_value": 10.0},
    )
    assert fin["promoted"] is True

    # C is now ready even though B is still pending!
    ready_ids_2 = [t["task_id"] for t in store.list_ready_tasks(gid)]
    assert c["task_id"] in ready_ids_2
    assert b["task_id"] in ready_ids_2


def test_concurrent_budget_reservations_never_overspend(tmp_path: Path) -> None:
    """5 threads racing to reserve $2.00 each against a $5.00 daily cap: at most 2 succeed."""
    store, goal = _make_store(tmp_path)
    gid = goal["goal_id"]
    tasks = [store.add_task(gid, subject=f"T{i}", description="research", kind="research") for i in range(5)]

    results: list[str] = []
    lock = threading.Lock()

    def worker(tid: str) -> None:
        try:
            store.reserve_attempt(
                goal_id=gid,
                task_id=tid,
                provider="deepseek",
                model="deepseek-chat",
                estimated_max_usd=2.0,
            )
            with lock:
                results.append("ok")
        except BudgetExceededError:
            with lock:
                results.append("budget_exceeded")

    threads = [threading.Thread(target=worker, args=(t["task_id"],)) for t in tasks]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert results.count("ok") == 2
    assert results.count("budget_exceeded") == 3
    snap = store.get_budget_snapshot(gid)
    assert snap.today_used_usd <= 5.0 + 1e-6


def test_human_approval_resume_clears_streak(tmp_path: Path) -> None:
    store, goal = _make_store(tmp_path)
    gid = goal["goal_id"]
    store.update_goal_phase(
        gid, expected_revision=1, phase="needs_human", blocked_code="stagnation_limit"
    )
    apr = store.request_human_approval(
        goal_id=gid, kind="blocked_escalation", title="Approve new strategy"
    )
    decided = store.decide_approval(
        apr["approval_id"], decision="approved", note="go ahead", resume_goal=True
    )
    assert decided["status"] == "approved"
    g_after = store.get_goal(gid)
    assert g_after["phase"] == "active"
    assert g_after["no_progress_streak"] == 0


def test_p1_security_and_metric_regression_guards(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "sec.db")
    with pytest.raises(ValueError, match="invalid goal_id"):
        store.create_goal(
            title="Bad", objective="Bad", repo_root=tmp_path, oracle_cmd="true", goal_id="../escape"
        )
    with pytest.raises(ValueError, match="protected branch"):
        store.create_goal(
            title="Bad", objective="Bad", repo_root=tmp_path, oracle_cmd="true", goal_branch="main"
        )

    goal = store.create_goal(
        title="Metric guard",
        objective="Keep improving",
        repo_root=tmp_path,
        oracle_cmd="true",
        target_metric=100.0,
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="d")
    a1 = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    store.record_attempt_committed(
        attempt_id=a1["attempt_id"], lease_token=a1["lease_token"],
        candidate_commit="c1", artifact_hash="h1", actual_usd=0.01,
    )
    # Missing metric_value when target_metric is set must NOT promote
    fin = store.finalize_attempt_verification(
        attempt_id=a1["attempt_id"], passed=True, metric_value=None, oracle_version="1", receipt={"passed": True}
    )
    assert fin["promoted"] is False
    assert fin["status"] == "rejected"


def test_p1_max_rounds_inflight_and_terminal_goal_protection(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "r2.db")
    goal = store.create_goal(
        title="Max rounds",
        objective="Test",
        repo_root=tmp_path,
        oracle_cmd="true",
        max_rounds=1,
        target_metric=5.0,
        max_no_progress_rounds=1,
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="d", kind="research")
    t2 = store.add_task(gid, subject="T2", description="d", kind="research")

    store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    # Second concurrent reservation must fail because rounds_completed (0) + inflight (1) >= max_rounds (1)
    with pytest.raises(ConflictError, match="max_rounds"):
        store.reserve_attempt(
            goal_id=gid, task_id=t2["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
        )

    # Now test terminal goal protection with max_rounds=5
    goal2 = store.create_goal(
        title="Terminal guard",
        objective="Reach 5",
        repo_root=tmp_path,
        oracle_cmd="true",
        max_rounds=5,
        target_metric=5.0,
        max_no_progress_rounds=1,
    )
    gid2 = goal2["goal_id"]
    u1 = store.add_task(gid2, subject="U1", description="d", kind="research")
    u2 = store.add_task(gid2, subject="U2", description="d", kind="research")
    b1 = store.reserve_attempt(
        goal_id=gid2, task_id=u1["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    b2 = store.reserve_attempt(
        goal_id=gid2, task_id=u2["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    store.record_attempt_committed(
        attempt_id=b1["attempt_id"], lease_token=b1["lease_token"], candidate_commit="c1", artifact_hash="h1", actual_usd=0.01
    )
    store.record_attempt_committed(
        attempt_id=b2["attempt_id"], lease_token=b2["lease_token"], candidate_commit="c2", artifact_hash="h2", actual_usd=0.01
    )
    # b1 reaches target_metric=6.0 -> goal becomes verified
    store.finalize_attempt_verification(
        attempt_id=b1["attempt_id"], passed=True, metric_value=6.0, oracle_version="1", receipt={"passed": True}
    )
    assert store.get_goal(gid2)["phase"] == "verified"
    # Late rejected b2 must NOT overwrite verified goal into needs_human!
    fin2 = store.finalize_attempt_verification(
        attempt_id=b2["attempt_id"], passed=False, metric_value=1.0, oracle_version="1", receipt={"passed": False}
    )
    assert fin2["status"] == "rejected"
    assert store.get_goal(gid2)["phase"] == "verified"


def test_p1_stagnation_atomically_creates_approval(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "stag.db")
    goal = store.create_goal(
        title="Stagnation", objective="o", repo_root=tmp_path, oracle_cmd="true", max_no_progress_rounds=1
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="d")
    a1 = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.2
    )
    store.mark_attempt_running(a1["attempt_id"], a1["lease_token"])
    # Unknown cost (actual_usd=None) on running attempt conservatively retains reserved_usd
    store.fail_attempt(attempt_id=a1["attempt_id"], reason="timeout", actual_usd=None, timed_out=True)
    assert store.get_goal(gid)["phase"] == "needs_human"
    assert len(store.list_approvals(gid, status="pending")) == 1
    assert store.get_budget_snapshot(gid).total_committed_usd == pytest.approx(0.2)


def test_r3_state_machine_invariants(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "r3.db")

    # 1. max_rounds=1, single task, no target_metric -> transitions to verified (NOT paused)
    g1 = store.create_goal(
        title="Single round", objective="o", repo_root=tmp_path, oracle_cmd="true", max_rounds=1
    )
    t1 = store.add_task(g1["goal_id"], subject="Only task", description="d")
    a1 = store.reserve_attempt(
        goal_id=g1["goal_id"], task_id=t1["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    store.record_attempt_committed(
        attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="c1", artifact_hash="h1", actual_usd=0.01
    )
    vtok1 = store.claim_attempt_for_verification(a1["attempt_id"])
    assert vtok1 is not None
    assert store.claim_attempt_for_verification(a1["attempt_id"]) is None  # atomic single claim
    # Cannot bypass persisted receipt on a claimed verifying attempt
    with pytest.raises(ConflictError):
        store.record_oracle_receipt(attempt_id=a1["attempt_id"], receipt={"passed": True})
    with pytest.raises(ConflictError):
        store.finalize_attempt_verification(
            attempt_id=a1["attempt_id"], passed=True, metric_value=None, oracle_version="1", receipt={"passed": True}
        )
    store.record_oracle_receipt(attempt_id=a1["attempt_id"], receipt={"passed": True}, verify_token=vtok1)
    store.finalize_attempt_verification(
        attempt_id=a1["attempt_id"], passed=True, metric_value=None, oracle_version="1", receipt={"passed": True}
    )
    assert store.get_goal(g1["goal_id"])["phase"] == "verified"

    # 2. Stale revision rejection releases task back to pending (never wedged in_progress)
    g2 = store.create_goal(title="Stale release", objective="o", repo_root=tmp_path, oracle_cmd="true")
    t2 = store.add_task(g2["goal_id"], subject="T2", description="d")
    a2 = store.reserve_attempt(
        goal_id=g2["goal_id"], task_id=t2["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    store.record_attempt_committed(
        attempt_id=a2["attempt_id"], lease_token=a2["lease_token"], candidate_commit="c2", artifact_hash="h2", actual_usd=0.01
    )
    # Pause & resume bumps revision twice
    g2p = store.update_goal_phase(g2["goal_id"], expected_revision=1, phase="paused")
    store.update_goal_phase(g2["goal_id"], expected_revision=g2p["revision"], phase="active")
    store.finalize_attempt_verification(
        attempt_id=a2["attempt_id"], passed=True, metric_value=1.0, oracle_version="1", receipt={"passed": True}
    )
    t2_after = store.get_task(t2["task_id"])
    assert t2_after["status"] == "pending"
    assert t2_after["owner_attempt_id"] is None

    # 3. Old-revision fail_attempt does NOT mutate new-revision goal counters
    g3 = store.create_goal(
        title="Old fail guard", objective="o", repo_root=tmp_path, oracle_cmd="true", max_no_progress_rounds=1
    )
    t3 = store.add_task(g3["goal_id"], subject="T3", description="d")
    a3 = store.reserve_attempt(
        goal_id=g3["goal_id"], task_id=t3["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    g3p = store.update_goal_phase(g3["goal_id"], expected_revision=1, phase="paused")
    store.update_goal_phase(g3["goal_id"], expected_revision=g3p["revision"], phase="active")
    store.fail_attempt(attempt_id=a3["attempt_id"], reason="old timeout", actual_usd=0.0, timed_out=True)
    assert store.get_goal(g3["goal_id"])["phase"] == "active"
    assert store.get_goal(g3["goal_id"])["no_progress_streak"] == 0
    # P1-R4-06: Old-revision fail must NOT burn retries or fail the task!
    t3_after = store.get_task(t3["task_id"])
    assert t3_after["status"] == "pending"
    assert t3_after["retry_count"] == 0


def test_r4_verification_immutability_and_exact_budget_promotion(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "r4.db")

    # P1-R4-01 & P1-R4-02: Expired verifying claim is reclaimable; persisted receipt is immutable; running cannot finalize
    g1 = store.create_goal(title="Verify immutability", objective="o", repo_root=tmp_path, oracle_cmd="true")
    t1 = store.add_task(g1["goal_id"], subject="T1", description="d")
    a1 = store.reserve_attempt(
        goal_id=g1["goal_id"], task_id=t1["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    with pytest.raises(ConflictError):
        store.finalize_attempt_verification(
            attempt_id=a1["attempt_id"], passed=True, metric_value=1.0, oracle_version="1", receipt={"passed": True}
        )
    store.record_attempt_committed(
        attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="c1", artifact_hash="h1", actual_usd=0.01
    )
    vtok1 = store.claim_attempt_for_verification(a1["attempt_id"], verify_lease_sec=1.0)
    assert vtok1 is not None
    claimed = store.get_attempt(a1["attempt_id"])
    assert store.reclaim_expired_verification(a1["attempt_id"], now_ts=claimed["lease_expires_at"] + 5.0) is True
    assert store.get_attempt(a1["attempt_id"])["status"] == "committed"

    # Re-claim rotates verify_token; stale vtok1 MUST be rejected by record_oracle_receipt!
    vtok2 = store.claim_attempt_for_verification(a1["attempt_id"], verify_lease_sec=60.0)
    assert vtok2 is not None and vtok2 != vtok1
    with pytest.raises(ConflictError):
        store.record_oracle_receipt(attempt_id=a1["attempt_id"], receipt={"passed": True}, verify_token=vtok1)

    store.record_oracle_receipt(
        attempt_id=a1["attempt_id"], receipt={"passed": False, "rejection_reason": "real_fail"}, verify_token=vtok2
    )
    # Attempting to finalize with passed=True must NOT override persisted passed=False!
    fin = store.finalize_attempt_verification(
        attempt_id=a1["attempt_id"], passed=True, metric_value=99.0, oracle_version="1", receipt={"passed": True}
    )
    assert fin["status"] == "rejected"
    assert fin["promoted"] is False

    # P1-R4-04 & P1-R4-05: Exact budget exhaustion promotes current winner FIRST, then pauses goal
    g2 = store.create_goal(
        title="Exact budget", objective="o", repo_root=tmp_path, oracle_cmd="true",
        total_budget_usd=0.5, daily_budget_usd=0.5, target_metric=100.0,
    )
    t2 = store.add_task(g2["goal_id"], subject="T2", description="d")
    a2 = store.reserve_attempt(
        goal_id=g2["goal_id"], task_id=t2["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.5
    )
    store.record_attempt_committed(
        attempt_id=a2["attempt_id"], lease_token=a2["lease_token"], candidate_commit="c2", artifact_hash="h2", actual_usd=0.5
    )
    fin2 = store.finalize_attempt_verification(
        attempt_id=a2["attempt_id"], passed=True, metric_value=50.0, oracle_version="1", receipt={"passed": True, "metric_value": 50.0}
    )
    assert fin2["promoted"] is True
    assert store.get_goal(g2["goal_id"])["best_metric"] == 50.0
    assert store.get_goal(g2["goal_id"])["phase"] == "paused_budget"
    assert len(store.list_approvals(g2["goal_id"], status="pending")) == 1


def test_decoupled_intermediate_refactor_unblocks_downstream_and_preserves_best(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "decouple.db")
    goal = store.create_goal(
        title="Refactor chain",
        objective="A(30) -> B(refactor@30) -> C(optimize@55)",
        repo_root=tmp_path,
        oracle_cmd="true",
        target_metric=50.0,
        max_no_progress_rounds=5,
    )
    gid = goal["goal_id"]
    t_a = store.add_task(gid, subject="A baseline", description="d", priority=1)
    t_b = store.add_task(gid, subject="B refactor", description="d", depends_on=[t_a["task_id"]], priority=2)
    t_c = store.add_task(gid, subject="C optimize", description="d", depends_on=[t_b["task_id"]], priority=3)

    # Task A: 30.0 -> promoted
    a1 = store.reserve_attempt(
        goal_id=gid, task_id=t_a["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    store.record_attempt_committed(
        attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="sha_a", artifact_hash="ha", actual_usd=0.01
    )
    fin_a = store.finalize_attempt_verification(
        attempt_id=a1["attempt_id"], passed=True, metric_value=30.0, oracle_version="1", receipt={"passed": True, "metric_value": 30.0}
    )
    assert fin_a["status"] == "verified"
    assert fin_a["promoted"] is True
    assert fin_a["task_verified"] is True
    best_cp_after_a = store.get_goal(gid)["best_checkpoint_id"]

    # Task B (refactor @ 30.0): verified (unblocks C!), NOT promoted, preserves best_checkpoint_id
    a2 = store.reserve_attempt(
        goal_id=gid, task_id=t_b["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET base_commit = ? WHERE attempt_id = ?", ("sha_a", a2["attempt_id"]))
    store.record_attempt_committed(
        attempt_id=a2["attempt_id"], lease_token=a2["lease_token"], candidate_commit="sha_b", artifact_hash="hb", actual_usd=0.01
    )
    fin_b = store.finalize_attempt_verification(
        attempt_id=a2["attempt_id"], passed=True, metric_value=30.0, oracle_version="1", receipt={"passed": True, "metric_value": 30.0}
    )
    assert fin_b["status"] == "verified"
    assert fin_b["promoted"] is False
    assert fin_b["task_verified"] is True
    g_after_b = store.get_goal(gid)
    assert g_after_b["best_checkpoint_id"] == best_cp_after_a
    assert g_after_b["best_metric"] == 30.0
    assert g_after_b["no_progress_streak"] == 1
    assert [t["task_id"] for t in store.list_ready_tasks(gid)] == [t_c["task_id"]]

    # Task C based on sha_b -> passes stale_base_commit guard and reaches target 55.0!
    a3 = store.reserve_attempt(
        goal_id=gid, task_id=t_c["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET base_commit = ? WHERE attempt_id = ?", ("sha_b", a3["attempt_id"]))
    store.record_attempt_committed(
        attempt_id=a3["attempt_id"], lease_token=a3["lease_token"], candidate_commit="sha_c", artifact_hash="hc", actual_usd=0.01
    )
    fin_c = store.finalize_attempt_verification(
        attempt_id=a3["attempt_id"], passed=True, metric_value=55.0, oracle_version="1", receipt={"passed": True, "metric_value": 55.0}
    )
    assert fin_c["status"] == "verified"
    assert fin_c["promoted"] is True
    g_final = store.get_goal(gid)
    assert g_final["phase"] == "verified"
    assert g_final["best_metric"] == 55.0
    assert g_final["no_progress_streak"] == 0


def test_decide_approval_add_rounds_and_retry_failed(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "approve_recover.db")
    goal = store.create_goal(
        title="Recover blocked",
        objective="o",
        repo_root=tmp_path,
        oracle_cmd="true",
        max_rounds=1,
        max_no_progress_rounds=5,
        target_metric=10.0,
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="d", max_retries=1)
    a1 = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    store.record_attempt_committed(
        attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="c1", artifact_hash="h1", actual_usd=0.01
    )
    store.finalize_attempt_verification(
        attempt_id=a1["attempt_id"], passed=False, metric_value=None, oracle_version="1", receipt={"passed": False}
    )
    assert store.get_goal(gid)["phase"] == "needs_human"
    assert store.get_task(t1["task_id"])["status"] == "failed"

    apr = store.list_approvals(gid, status="pending")[0]
    # Resuming with rounds_completed >= max_rounds without adding rounds MUST raise ConflictError
    # and keep the approval pending (never strand an active goal!)
    with pytest.raises(ConflictError, match="add_max_rounds"):
        store.decide_approval(
            apr["approval_id"],
            decision="approved",
            resume_goal=True,
            retry_failed_tasks=True,
        )
    assert store.get_approval(apr["approval_id"])["status"] == "pending"

    store.decide_approval(
        apr["approval_id"],
        decision="approved",
        note="Add rounds and retry",
        resume_goal=True,
        add_max_rounds=5,
        retry_failed_tasks=True,
    )
    g_after = store.get_goal(gid)
    assert g_after["phase"] == "active"
    assert g_after["max_rounds"] == 6
    t_after = store.get_task(t1["task_id"])
    assert t_after["status"] == "pending"
    assert t_after["retry_count"] == 0

    # Atomic apply_replan enforces pre-model revision CAS and max_replans cap
    rev_before = store.get_goal(gid)["revision"]
    new_tasks = store.apply_replan(
        gid,
        expected_revision=rev_before,
        new_tasks=[{"subject": "Replanned 1", "description": "d"}],
        max_replans=1,
        reason="test",
    )
    assert len(new_tasks) == 1
    assert store.count_events(gid, "goal.replanned") == 1
    # Stale revision rejected
    with pytest.raises(ConflictError):
        store.apply_replan(
            gid,
            expected_revision=rev_before,
            new_tasks=[{"subject": "Stale", "description": "d"}],
            max_replans=2,
            reason="stale",
        )
    # max_replans=1 cap rejected even with fresh revision
    with pytest.raises(ConflictError, match="max_replans"):
        store.apply_replan(
            gid,
            expected_revision=store.get_goal(gid)["revision"],
            new_tasks=[{"subject": "Over cap", "description": "d"}],
            max_replans=1,
            reason="over",
        )

    # Transactional auxiliary budget reservation blocks concurrent overspend & settles conservatively on None
    g_bud = store.create_goal(
        title="Aux budget", objective="o", repo_root=tmp_path, oracle_cmd="true",
        total_budget_usd=0.04, daily_budget_usd=0.04,
    )
    r1 = store.reserve_auxiliary_budget(
        goal_id=g_bud["goal_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.025
    )
    # Single-flight lock blocks concurrent auxiliary reservations before spending extra budget
    with pytest.raises(ConflictError, match="already in flight"):
        store.reserve_auxiliary_budget(
            goal_id=g_bud["goal_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.025
        )
    # actual_usd=None conservatively settles reserved_usd (0.025) and zeroes reservation!
    store.settle_auxiliary_budget(
        goal_id=g_bud["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        reserved_usd=r1["reserved_usd"],
        reserve_utc_day=r1["utc_day"],
        actual_usd=None,
        reservation_id=r1["reservation_id"],
    )
    # After settlement, requesting more than remaining ($0.015) raises BudgetExceededError
    with pytest.raises(BudgetExceededError):
        store.reserve_auxiliary_budget(
            goal_id=g_bud["goal_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.025
        )
    snap_bud = store.get_budget_snapshot(g_bud["goal_id"])
    assert snap_bud.total_reserved_usd == pytest.approx(0.0)
    assert snap_bud.today_reserved_usd == pytest.approx(0.0)
    assert snap_bud.total_committed_usd == pytest.approx(0.025)

    # Orphaned auxiliary reservation from a crashed replanner is reclaimed after TTL
    r2 = store.reserve_auxiliary_budget(
        goal_id=g_bud["goal_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.01
    )
    assert store.get_budget_snapshot(g_bud["goal_id"]).total_reserved_usd == pytest.approx(0.01)
    assert store.reclaim_expired_auxiliary_reservations(g_bud["goal_id"], ttl_sec=0.0) == 1
    snap_bud2 = store.get_budget_snapshot(g_bud["goal_id"])
    assert snap_bud2.total_reserved_usd == pytest.approx(0.0)
    assert snap_bud2.total_committed_usd == pytest.approx(0.035)
    # Idempotent: settling after reclaim does not double-release or double-charge
    store.settle_auxiliary_budget(
        goal_id=g_bud["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        reserved_usd=r2["reserved_usd"],
        reserve_utc_day=r2["utc_day"],
        actual_usd=0.005,
        reservation_id=r2["reservation_id"],
    )
    assert store.get_budget_snapshot(g_bud["goal_id"]).total_committed_usd == pytest.approx(0.035)


def test_bootstrap_replays_only_busy_ddl_with_a_bounded_wait(monkeypatch):
    import sqlite3
    from unittest.mock import Mock
    from kapi.v3 import store

    clock = Mock()
    clock.monotonic.side_effect = [100, 100.01, 100.1, 101, 106.1, 107, 107.1]
    monkeypatch.setattr(store, "time", clock)
    db = Mock()
    busy = sqlite3.OperationalError("busy")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
    db.executescript.side_effect = [busy, busy, None]
    store._bootstrap_schema(db)
    assert db.executescript.call_count == 3
    assert clock.sleep.call_count == 2
    db.executescript.side_effect = busy
    with pytest.raises(sqlite3.OperationalError, match="busy"):
        store._bootstrap_schema(db)
    db.executescript.side_effect = sqlite3.OperationalError("disk error")
    with pytest.raises(sqlite3.OperationalError, match="disk error"):
        store._bootstrap_schema(db)
    assert db.executescript.call_count == 5
    assert clock.sleep.call_count == 2
