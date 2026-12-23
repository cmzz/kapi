"""End-to-end checks with real Git, SQLite and an isolated scenario verifier."""

import json
from pathlib import Path

import pytest

from kapi.v3 import contracts, daemon, router
from kapi.v3.store import ConflictError, KapiStore
from test_v3_contracts import git, repo as repo


def setup_goal(repo, *, target=30, direction="higher", rounds=12, **extra):
    store = KapiStore(repo.parent / "state.db")
    options = dict(
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=target,
        metric_direction=direction,
    )
    contract = contracts.compile_contract(
        repo, "export", write_scopes=["score", "migration"], **options
    )
    goal = store.create_goal(
        title="Export",
        objective="Preserve rollback",
        repo_root=repo,
        **options,
        contract=contract,
        request_id="delivery",
        max_rounds=rounds,
        **extra,
    )
    return store, goal["goal_id"], contract["scenario_ids"]


def add(store, gid, key, ids, **options):
    return store.add_task(
        gid,
        task_key=key,
        subject=key,
        description="Perform " + key,
        scenario_ids=ids,
        **options,
    )


def start(store, gid):
    return store.start(gid, store.plan_digest(gid), "seal")


def tick(store, gid, **files):
    def worker(profile, *, cwd, **kw):
        assert files, "unexpected generation"
        for path, contents in files.items():
            (Path(cwd) / path).write_text(str(contents))
        return router.ExecutionResult(
            True, "ready", 0, profile.name, profile.model, actual_usd=0
        )

    return daemon.run_tick(
        store,
        gid,
        dispatch_fn=worker,
        replan_fn=None,
        worktree_base=Path(store.get_goal(gid)["repo_root"]).parent / "work",
    )


@pytest.mark.parametrize("optional", [True, False])
def test_delivery_requires_fresh_final_at_integrated_head(repo, optional):
    store, gid, ids = setup_goal(repo, rounds=1 if optional else 2)
    a = add(store, gid, "A", ids[:1])
    b = add(store, gid, "B", ids[1:], depends_on=[a["task_id"]], optional=optional)
    assert tick(store, gid)["action"] == "awaiting_start"
    start(store, gid)
    first = tick(store, gid, score=30)
    assert store.get_task(a["task_id"])["status"] == "verified", first
    assert store.get_goal(gid)["phase"] == "active"
    assert store.get_goal(gid)["baseline"]["metric_value"] == 10
    store = KapiStore(repo.parent / "state.db")
    if not optional:
        second = tick(store, gid, migration="done")
        assert store.get_task(b["task_id"])["status"] == "verified", second
    result = tick(store, gid)
    assert store.get_goal(gid)["phase"] == "verified", (
        result,
        store.list_attempts(gid)[0],
    )
    assert len(store.list_checkpoints(gid)) == (1 if optional else 2)
    assert git(repo, "rev-parse", "main") == store.get_goal(gid)["base_sha"]
    assert store.list_attempts(gid)[0]["candidate_commit"] == git(
        repo, "rev-parse", store.get_goal(gid)["goal_branch"]
    )
    assert store.list_attempts(gid)[0]["oracle_receipt"]["scope"] == "final"


@pytest.mark.parametrize("direction,bad,flat", [("higher", 8, 10), ("lower", 12, 10)])
def test_first_candidate_must_not_regress(repo, direction, bad, flat):
    store, gid, ids = setup_goal(
        repo, direction=direction, target=30 if direction == "higher" else 5
    )
    a = add(store, gid, "A", ids[:1])
    start(store, gid)
    tick(store, gid, score=bad)
    assert not store.list_checkpoints(gid)
    assert store.get_task(a["task_id"])["status"] == "pending"
    result = tick(store, gid, score=flat, migration="installed")
    assert store.get_task(a["task_id"])["status"] == "verified", result
    assert len(store.list_checkpoints(gid)) == 1


def test_no_diff_and_read_only_use_independent_verifier(repo):
    store, gid, ids = setup_goal(repo)
    a = add(store, gid, "A", ids[:1])
    b = add(store, gid, "B", ids[1:], kind="verify", depends_on=[a["task_id"]])
    start(store, gid)
    tick(store, gid, score=10)
    assert store.get_task(a["task_id"])["status"] == "verified"
    tick(store, gid)
    assert store.get_task(b["task_id"])["status"] != "verified"
    assert not store.list_checkpoints(gid)


def test_disallow_scope_expansion_and_second_start(repo):
    store, gid, ids = setup_goal(repo)
    a = add(store, gid, "A", ids, write_scopes=["score"])
    assert add(store, gid, "A", ids, write_scopes=["score"]) == a
    digest = store.plan_digest(gid)
    start(store, gid)
    store.start(gid, digest, "seal", "agy")
    with pytest.raises(ConflictError):
        store.start(gid, digest, "other")
    with pytest.raises(ConflictError):
        add(store, gid, "B", ids)
    result = tick(store, gid, migration="outside", score=30)
    assert result["action"] == "worker_failed" and "forbidden" in result["error"], (
        result
    )
    assert not store.list_checkpoints(gid)


def test_final_stale_approval_and_closed_goal(repo):
    from kapi.v3 import policy

    store, gid, ids = setup_goal(repo, rounds=1)
    add(store, gid, "A", ids)
    start(store, gid)
    tick(store, gid, score=30)
    goal = store.get_goal(gid)
    with store._tx() as conn:
        conn.execute(
            """INSERT INTO human_approvals (approval_id,goal_id,kind,title,details_json,status,created_at)
                      VALUES ('check',?,'scope_change','check','{}','pending',0)""",
            (gid,),
        )
    policy.schedule_final(store, goal)
    assert not store.list_ready_tasks(gid)
    with store._tx() as conn:
        conn.execute(
            "UPDATE human_approvals SET status='approved' WHERE approval_id='check'"
        )
    policy.schedule_final(store, goal)
    with store._tx() as conn:
        conn.execute("UPDATE tasks SET description='obsolete-sha' WHERE kind='final'")
    tick(store, gid)
    goal = store.get_goal(gid)
    assert goal["phase"] == "verified"
    with pytest.raises(ConflictError):
        store.update_goal_phase(gid, expected_revision=goal["revision"], phase="active")


def test_dispatch_revision_and_model_drift(repo):
    store, gid, ids = setup_goal(repo)
    task = add(store, gid, "A", ids)
    goal = start(store, gid)
    with pytest.raises(ConflictError, match="superseded"):
        store.reserve_attempt(
            goal_id=gid,
            task_id=task["task_id"],
            provider="deepseek",
            model="old",
            estimated_max_usd=0.1,
            expected_revision=goal["revision"] - 1,
        )

    def wrong_model(profile, *, cwd, **kw):
        (Path(cwd) / "score").write_text("30")
        git(cwd, "commit", "-am", "wrong model")
        return router.ExecutionResult(
            False,
            "",
            1,
            profile.name,
            profile.model,
            actual_usd=0.01,
            error="model_identity_drift",
        )

    result = daemon.run_tick(
        store, gid, dispatch_fn=wrong_model, worktree_base=repo.parent / "work"
    )
    assert result["error"] == "model_identity_drift"
    assert not store.list_checkpoints(gid)


def test_late_cost_revokes_read_only_and_final(repo):
    store, gid, ids = setup_goal(repo)
    a = add(store, gid, "A", ids[:1])
    b = add(store, gid, "B", ids[1:], kind="verify", depends_on=[a["task_id"]])
    start(store, gid)
    tick(store, gid, score=30)
    tick(store, gid)
    tick(store, gid)
    assert store.get_goal(gid)["phase"] == "verified"
    store.fail_attempt(
        attempt_id=store.list_task_attempts(a["task_id"])[0]["attempt_id"],
        reason="budget_cap_exceeded",
        budget_violation=True,
        actual_usd=2,
    )
    assert store.get_task(b["task_id"])["status"] == "failed"
    goal = store.get_goal(gid)
    assert (
        not goal["final"] and not goal["rewarded"] and goal["phase"] == "paused_budget"
    )
    assert not store.list_checkpoints(gid)
    daemon.reconcile_goal(store, gid)
    assert git(repo, "rev-parse", goal["goal_branch"]) == goal["base_sha"]


def test_legacy_non_boolean_receipt_is_never_success(tmp_path):
    store = KapiStore(tmp_path / "store")
    gid = store.create_goal(
        repo_root=tmp_path, oracle_cmd="judge", title="test", objective="check"
    )["goal_id"]
    tid = store.add_task(gid, subject="A", description="test")["task_id"]
    att = store.reserve_attempt(
        goal_id=gid, task_id=tid, provider="deepseek", model="old", estimated_max_usd=0
    )
    aid = att["attempt_id"]
    store.record_attempt_committed(
        attempt_id=aid,
        lease_token=att["lease_token"],
        candidate_commit="abc",
        artifact_hash="digest",
        actual_usd=0,
    )
    with pytest.raises(ValueError):
        store.record_oracle_receipt(attempt_id=aid, receipt={"passed": "false"})
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET status='verifying',oracle_receipt_json=? WHERE attempt_id=?",
            (json.dumps({"passed": "false", "metric_value": 100}), aid),
        )
    result = store.finalize_attempt_verification(
        attempt_id=aid,
        passed=True,
        receipt={"passed": True},
        metric_value=100,
        oracle_version="1",
    )
    assert result["status"] == "rejected" and not store.list_checkpoints(gid)


def test_replan_preserves_failed_work_and_all_five_steps_without_target(repo):
    store, gid, ids = setup_goal(repo, target=None)
    a = add(store, gid, "A", ids[:1], max_retries=1)
    b = add(store, gid, "B", ids[1:], depends_on=[a["task_id"]])
    start(store, gid)
    tick(store, gid, illegal="no")
    assert store.get_task(a["task_id"])["status"] == "failed"

    def plan(profile, *, prompt, enable_tools, **kw):
        assert not enable_tools and ids[0] in prompt and b["task_id"] in prompt
        steps = [
            dict(
                id=f"R{i}",
                subject=f"R{i}",
                description="repair",
                kind="verify" if i == 0 else "code",
                scenario_ids=ids[:1],
                depends_on=[f"R{i - 1}"] if i else [],
            )
            for i in range(5)
        ]
        steps.append(dict(reopen=a["task_id"], depends_on=["R4"]))
        return router.ExecutionResult(
            True,
            json.dumps({"tasks": steps}),
            0,
            profile.name,
            profile.model,
            actual_usd=0,
        )

    result = daemon.run_tick(store, gid, dispatch_fn=plan)
    assert result["action"] == "replanned", result
    assert len(result["new_tasks"]) == 6
    assert store.list_ready_tasks(gid)[0]["kind"] == "verify"
    assert store.get_task(a["task_id"])["retry_count"] == 1
    assert store.get_task(b["task_id"])["depends_on"] == [a["task_id"]]
    assert store.count_replan_slots(gid) == 1


@pytest.mark.parametrize("invalid", ["cycle", "missing", "scope", "rounds"])
def test_plan_failure_is_atomic_and_costs_one_slot(repo, invalid):
    store, gid, ids = setup_goal(repo, rounds=3 if invalid == "rounds" else 10)
    a = add(store, gid, "A", ids[:1], max_retries=1)
    add(store, gid, "B", ids[1:], depends_on=[a["task_id"]])
    start(store, gid)
    tick(store, gid, illegal=1)
    before = store.list_tasks(gid)

    def plan(profile, **kwargs):
        item = dict(id="R", subject="repair", description="fix", scenario_ids=ids[:1])
        if invalid == "cycle":
            item["depends_on"] = [a["task_id"]]
        if invalid == "missing":
            item["depends_on"] = ["missing"]
        if invalid == "scope":
            item["write_scopes"] = ["other"]
        steps = [item, dict(reopen=a["task_id"], depends_on=["R"])]
        return router.ExecutionResult(
            True,
            json.dumps({"tasks": steps}),
            0,
            profile.name,
            profile.model,
            actual_usd=0.001,
        )

    daemon.run_tick(store, gid, dispatch_fn=plan)
    assert store.list_tasks(gid) == before
    assert store.count_replan_slots(gid) == 1
    assert not store.has_open_auxiliary_reservation(gid)
    assert store.get_budget_snapshot(gid).total_used_usd == pytest.approx(0.001)


@pytest.mark.parametrize("unique", [True, False])
def test_only_first_proof_resets_stagnation(repo, unique):
    from test_v3_contracts import _five_scenario_contract

    _, ids = _five_scenario_contract(repo)
    store, gid, _ = setup_goal(repo, target=50, max_no_progress_rounds=5)
    previous = []
    for i in range(7):
        stages = [ids[i - 1] if unique else ids[0]] if 1 <= i <= 5 else []
        row = add(store, gid, str(i), stages, depends_on=previous)
        previous = [row["task_id"]]
    start(store, gid)
    tick(store, gid, score=30)
    best = store.get_goal(gid)["best_checkpoint_id"]
    for i in range(5):
        tick(KapiStore(repo.parent / "state.db"), gid, migration=i)
    goal = store.get_goal(gid)
    assert goal["best_metric"] == 30 and goal["best_checkpoint_id"] == best
    assert len(store.list_checkpoints(gid)) == 6
    if unique:
        assert goal["phase"] == "active" and goal["no_progress_streak"] == 0
        tick(store, gid, score=50)
        assert tick(store, gid)["phase"] == "verified"
    else:
        # The first assertion resets once. Four repetitions and another flat step exhaust the allowance.
        assert goal["no_progress_streak"] == 4
        tick(store, gid, migration="last")
        tick(store, gid)
        assert store.get_goal(gid)["phase"] == "needs_human"


def test_empty_plan_can_only_verify_the_current_sha(repo):
    store, gid, ids = setup_goal(repo)
    start(store, gid)
    tick(store, gid)
    first = store.list_attempts(gid)[0]
    assert first["oracle_receipt"]["scope"] == "final" and first["status"] == "rejected"
    tick(store, gid)
    assert len(store.list_attempts(gid)) == 1
    assert store.get_goal(gid)["phase"] == "needs_human"
    assert not store.list_checkpoints(gid)


def test_last_round_can_resume_before_final_and_reservation_is_atomic(repo):
    from kapi.v3 import policy

    store, gid, ids = setup_goal(repo, rounds=1)
    add(store, gid, "A", ids)
    start(store, gid)
    tick(store, gid, score=30)
    old = store.get_goal(gid)
    paused = store.update_goal_phase(
        gid, expected_revision=old["revision"], phase="paused"
    )
    goal = store.update_goal_phase(
        gid, expected_revision=paused["revision"], phase="active"
    )
    policy.schedule_final(store, goal)
    task = store.list_ready_tasks(gid)[0]
    att = store.reserve_attempt(
        goal_id=gid,
        task_id=task["task_id"],
        model="1",
        provider="oracle",
        estimated_max_usd=0,
        base_commit=task["description"],
    )
    assert att["status"] == "committed"
    store = KapiStore(repo.parent / "state.db")
    daemon.reconcile_goal(store, gid)
    assert store.get_goal(gid)["phase"] == "verified"
    assert store.get_goal(gid)["rounds_completed"] == 1


def test_paid_worker_cannot_take_verify_or_preempt_final(repo):
    from kapi.v3 import policy

    store, gid, ids = setup_goal(repo)
    verify = add(store, gid, "first", ids[:1], kind="verify")
    other = add(store, gid, "other", ids, optional=True)
    start(store, gid)
    args = dict(goal_id=gid, provider="deepseek", model="writer", estimated_max_usd=0.1)
    with pytest.raises(ConflictError, match="role"):
        store.reserve_attempt(task_id=verify["task_id"], **args)
    tick(store, gid)
    for _ in range(2):
        with pytest.raises(ConflictError, match="priority"):
            store.reserve_attempt(task_id=other["task_id"], **args)
        policy.schedule_final(store, store.get_goal(gid))
    assert store.get_budget_snapshot(gid).total_reserved_usd == 0
    tick(store, gid)
    assert store.list_ready_tasks(gid)[0]["task_id"] == other["task_id"]


@pytest.mark.parametrize("via_approval", [True, False])
def test_failed_final_is_not_a_revoked_base(repo, via_approval):
    store, gid, ids = setup_goal(repo)
    add(store, gid, "A", ids[:1])
    b = add(store, gid, "B", ids, optional=True)
    start(store, gid)
    tick(store, gid, score=20)
    tick(store, gid)
    previous = store.list_attempts(gid)[0]
    assert (
        previous["status"] == "rejected"
        and previous["oracle_receipt"]["scope"] == "final"
    )
    sha = store.get_latest_checkpoint(gid)["commit_sha"]
    assert previous["candidate_commit"] == sha
    attempt = store.reserve_attempt(
        goal_id=gid,
        task_id=b["task_id"],
        model="writer",
        provider="deepseek",
        estimated_max_usd=0.05,
        base_commit=sha,
    )
    aid = attempt["attempt_id"]
    store.record_attempt_committed(
        attempt_id=aid,
        lease_token=attempt["lease_token"],
        candidate_commit="repair",
        artifact_hash="candidate",
        actual_usd=0.01,
    )
    goal = store.get_goal(gid)
    _, approval = store.pause_with_approval(
        goal_id=gid,
        expected_revision=goal["revision"],
        phase="paused_budget",
        blocked_code="total_budget",
        blocked_message="review",
        approval_kind="budget_increase",
        approval_title="review",
    )
    store.decide_approval(
        approval["approval_id"],
        decision="approved",
        resume_goal=via_approval,
        add_total_budget_usd=1,
    )
    if not via_approval:
        store.update_goal_phase(
            gid, expected_revision=store.get_goal(gid)["revision"], phase="active"
        )
    assert store.get_attempt(aid)["goal_revision"] == store.get_goal(gid)["revision"]
    assert store.get_attempt(aid)["status"] == "committed"


def test_approval_api_cannot_force_verified(repo):
    store, gid, _ = setup_goal(repo)
    with pytest.raises(ValueError):
        store.pause_with_approval(
            goal_id=gid,
            expected_revision=1,
            phase="verified",
            blocked_code="done",
            blocked_message="done",
            approval_kind="scope_change",
            approval_title="done",
        )
    assert store.get_goal(gid)["phase"] == "active"


@pytest.mark.parametrize("verifying", [False, True])
def test_late_revoke_quarantines_inflight_child_at_same_sha(repo, verifying):
    store, gid, ids = setup_goal(repo)
    a = add(store, gid, "A", ids[:1])
    b = add(store, gid, "B", ids[1:], depends_on=[a["task_id"]])
    start(store, gid)
    tick(store, gid, score=10)
    first = store.list_attempts(gid)[0]
    assert first["no_change"]
    child = store.reserve_attempt(
        goal_id=gid,
        task_id=b["task_id"],
        model="writer",
        provider="deepseek",
        estimated_max_usd=0.05,
        base_commit=first["candidate_commit"],
    )
    aid = child["attempt_id"]
    store.record_attempt_committed(
        attempt_id=aid,
        lease_token=child["lease_token"],
        candidate_commit="repair",
        artifact_hash="candidate",
        actual_usd=0.01,
    )
    if verifying:
        assert store.claim_attempt_for_verification(aid)
    store.fail_attempt(
        attempt_id=first["attempt_id"],
        reason="budget_cap_exceeded",
        actual_usd=2,
        budget_violation=True,
    )
    approval = store.list_approvals(gid, status="pending")[0]
    store.decide_approval(
        approval["approval_id"],
        decision="approved",
        resume_goal=True,
        add_total_budget_usd=2,
    )
    assert store.get_attempt(aid)["status"] == "rejected"
    assert store.get_task(b["task_id"])["status"] == "pending"
    assert not store.list_ready_tasks(gid)
    assert not store.list_checkpoints(gid)


@pytest.mark.parametrize(
    "rounds,limit,reason", [(8, 1, "stagnation_limit"), (2, 5, "max_rounds")]
)
def test_no_repeat_of_failed_final_to_bypass_stop(repo, rounds, limit, reason):
    store, gid, ids = setup_goal(repo, rounds=rounds, max_no_progress_rounds=limit)
    add(store, gid, "A", ids[:1])
    v = add(store, gid, "V", ids[:1], kind="verify", optional=True)
    add(store, gid, "O", ids, optional=True, depends_on=[v["task_id"]])
    start(store, gid)
    tick(store, gid, score=20)
    tick(store, gid)
    assert store.list_attempts(gid)[0]["status"] == "rejected"
    tick(store, gid)
    assert store.get_goal(gid)["phase"] == "needs_human"
    assert store.get_goal(gid)["blocked_code"] == reason
    assert tick(store, gid)["action"] == "idle"


def test_unmeasurable_baseline_never_dispatches_and_retries_are_bounded(repo):
    judge = repo / "judge.py"
    judge.write_text(judge.read_text().replace("# TEST_BODY", 'if scope == "baseline": payload.pop("metric")'))
    git(repo, "commit", "-am", "simulate unavailable metric")
    store, gid, ids = setup_goal(repo)
    add(store, gid, "A", ids)
    start(store, gid)
    results = [tick(KapiStore(repo.parent / "state.db"), gid)["action"] for _ in range(3)]
    assert results == ["baseline_retry", "baseline_retry", "needs_human"]
    assert store.get_goal(gid)["blocked_code"] == "baseline_failed"
    assert store.list_attempts(gid) == [] and store.list_ledger(gid) == []


def test_empty_read_only_plan_succeeds_only_with_all_current_proofs(repo):
    judge = repo / "judge.py"
    judge.write_text(judge.read_text().replace("metric >= 30", "metric >= 10"))
    git(repo, "commit", "-am", "accept existing rollback behavior")
    options = dict(oracle_cmd="python3 judge.py", protected_paths=["judge.py"], target_metric=10)
    contract = contracts.compile_contract(repo, "export", **options)
    assert not contract["write_scopes"]
    store = KapiStore(repo.parent / "state.db")
    gid = store.create_goal(title="Read", objective="Verify", repo_root=repo,
                            contract=contract, request_id="read", **options)["goal_id"]
    with pytest.raises(ValueError):
        add(store, gid, "write", contract["scenario_ids"])
    start(store, gid)
    tick(store, gid)
    goal = store.get_goal(gid)
    assert goal["phase"] == "verified"
    assert goal["final"]["receipt"]["candidate_commit"] == goal["base_sha"]
    assert not store.list_checkpoints(gid) and goal["rounds_completed"] == 0
