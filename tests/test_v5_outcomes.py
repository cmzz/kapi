"""Tests for Phase 0 Day-1 comparable delivery outcomes and learning overhead ledger."""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from kapi.v3 import learning as learn, outcomes, router
from kapi.v3.store import KapiStore
from test_v3_contracts import repo as repo
from test_v3_delivery import add, setup_goal, start, tick


def test_outcomes_replay_consistency_and_learning_overhead_allocation(repo: Path) -> None:
    store, gid, ids = setup_goal(repo)
    prof = router.resolve_profile(
        store.get_goal(gid)["generator_profile"], router.load_goal_profiles(repo)
    )

    # Projecting outcomes on a clean DB must not create learning tables or alter user_version
    with store._ro() as conn:
        uv_before = conn.execute("PRAGMA user_version").fetchone()[0]
        tables_before = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

    first = add(store, gid, "Recover interrupted delivery intent", ids[:1])
    add(store, gid, "Replay pending notification callbacks", ids[1:], depends_on=[first["task_id"]])
    start(store, gid)
    tick(store, gid, score=20)
    tick(store, gid, score=30)
    tick(store, gid)

    rec = outcomes.project_goal_outcome(store, gid)
    assert rec["accepted"] is True
    assert rec["first_pass_accepted"] is True
    assert rec["repair_cycles"] == 0
    assert rec["time_to_verified_sec"] is not None and rec["time_to_verified_sec"] >= 0.0
    assert rec["cost_complete"] is True
    assert rec["savings_eligible"] is True
    assert rec["task_family"] == "recovery"
    assert rec["outcome_fields_complete"] is True

    with store._ro() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == uv_before
        assert {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        } == tables_before

    # Replay consistency across fresh KapiStore instances
    snap1 = outcomes.project_repo_outcomes(store, repo)
    snap2 = outcomes.project_repo_outcomes(KapiStore(store.db_path), repo)
    assert snap1 == snap2
    assert snap1["summary"]["outcome_completeness_rate"] >= 0.95

    # Allocate settled learning trial spend into $C_effective$ and block savings when unsettled
    learn.configure(store, repo, profile=prof, total=2.0)
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,?,?,?,?,?,?)",
            (str(repo.resolve()), "trial-1", "skill-1", "settled", 0.50, 0.24, 1.0, 2.0, '{"passed":true}'),
        )
    with_learning = outcomes.project_repo_outcomes(store, repo)
    assert with_learning["summary"]["total_learning_overhead_usd"] == pytest.approx(0.24)
    assert with_learning["summary"]["cost_complete"] is True
    assert with_learning["goals"][0]["allocated_learning_usd"] == pytest.approx(0.24)
    assert with_learning["summary"]["effective_cost_per_accepted_usd"] == pytest.approx(
        with_learning["summary"]["total_delivery_usd"] + 0.24
    )

    # Unsettled learning trial marks cost_complete=False and blocks savings_claim_eligible
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,?,?,?,?,?,?)",
            (str(repo.resolve()), "trial-open", "skill-2", "running", 0.40, None, 1.0, 9999999999.0, "{}"),
        )
    unsettled = outcomes.project_repo_outcomes(store, repo)
    assert unsettled["summary"]["cost_complete"] is False
    assert unsettled["summary"]["savings_claim_eligible"] is False
    assert unsettled["summary"]["effective_cost_per_accepted_usd"] is None

    # Settle the trial, then verify learn_extractions spend & unsettled extraction blocking
    with store._tx() as conn:
        conn.execute(
            "UPDATE learn_trials SET status='settled', actual=0.16 WHERE project=? AND digest='trial-open'",
            (str(repo.resolve()),),
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS learn_extractions(
                project TEXT NOT NULL,
                extraction_id TEXT NOT NULL,
                source_id TEXT NOT NULL,
                status TEXT NOT NULL,
                reserved_usd REAL NOT NULL,
                actual_usd REAL,
                created REAL NOT NULL,
                expires REAL NOT NULL,
                PRIMARY KEY(project, extraction_id)
            )"""
        )
        conn.execute(
            "INSERT INTO learn_extractions VALUES (?,?,?,'settled',0.02,0.01,1.0,2.0)",
            (str(repo.resolve()), "ext-1", "src-1"),
        )
    with_ext = outcomes.project_repo_outcomes(store, repo)
    assert with_ext["summary"]["total_learning_overhead_usd"] == pytest.approx(0.41)
    assert with_ext["summary"]["cost_complete"] is True

    with store._tx() as conn:
        conn.execute(
            "INSERT INTO learn_extractions VALUES (?,?,?,'unknown',0.02,NULL,1.0,2.0)",
            (str(repo.resolve()), "ext-unsettled", "src-2"),
        )
    ext_unsettled = outcomes.project_repo_outcomes(store, repo)
    assert ext_unsettled["summary"]["cost_complete"] is False
    assert ext_unsettled["summary"]["savings_claim_eligible"] is False


def test_outcomes_unknown_attempt_cost_excludes_savings_and_compares_cohorts(tmp_path: Path) -> None:
    repo_a = tmp_path / "proj_a"
    repo_a.mkdir()
    store = KapiStore(tmp_path / "outcomes.db")
    g = store.create_goal(
        title="Fix migration regression in recovery worker",
        objective="Handle multi-concern task",
        repo_root=str(repo_a),
        oracle_cmd="true",
        generator_profile="deepseek",
        verifier_profile="qwen",
    )
    t = store.add_task(g["goal_id"], subject="Fix recovery migration regression", description="test")
    att = store.reserve_attempt(
        goal_id=g["goal_id"],
        task_id=t["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.10,
        base_commit="a" * 40,
        generator_vendor="deepseek",
    )
    # Unsettled / reserved attempt -> cost_complete must be False!
    rec_inflight = outcomes.project_goal_outcome(store, g["goal_id"])
    assert rec_inflight["task_family"] == "multi-concern:migration+recovery+regression"
    assert rec_inflight["cost_complete"] is False
    assert rec_inflight["savings_eligible"] is False

    # Settle attempt cleanly, then verify unknown/estimated auxiliary spend (actual_usd=None)
    # ALSO marks cost_complete=False even after open reservations drop to $0!
    store.fail_attempt(attempt_id=att["attempt_id"], reason="done", actual_usd=0.04)
    assert outcomes.project_goal_outcome(store, g["goal_id"])["cost_complete"] is True
    aux = store.reserve_auxiliary_budget(
        goal_id=g["goal_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.03, note="autonomous_replan"
    )
    store.settle_auxiliary_budget(
        goal_id=g["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        reserved_usd=aux["reserved_usd"],
        reserve_utc_day=aux["utc_day"],
        actual_usd=None,
        reservation_id=aux["reservation_id"],
        note="autonomous_replan",
    )
    rec_est_aux = outcomes.project_goal_outcome(store, g["goal_id"])
    assert rec_est_aux["open_reserved_usd"] == pytest.approx(0.0)
    assert rec_est_aux["cost_complete"] is False
    assert rec_est_aux["savings_eligible"] is False

    # Spooled auxiliary budget-violation replay with unmeasured spend (`actual_estimated=True`)
    # MUST preserve `:estimated` provenance and keep cost_complete=False (`Codex P1-07`)!
    from kapi.v3 import daemon, experience

    g2 = store.create_goal(
        title="Test spooled violation replay",
        objective="Preserve estimated auxiliary provenance",
        repo_root=str(repo_a),
        oracle_cmd="true",
        generator_profile="deepseek",
        verifier_profile="qwen",
    )
    aux2 = store.reserve_auxiliary_budget(
        goal_id=g2["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.04,
        note="autonomous_replan:crash",
    )
    daemon._spool_pending_violation(
        store,
        g2["goal_id"],
        {
            "kind": "auxiliary",
            "provider": "deepseek",
            "model": "deepseek-chat",
            "reserved_usd": float(aux2["reserved_usd"]),
            "reserve_utc_day": aux2["utc_day"],
            "actual_usd": float(aux2["reserved_usd"]),
            "actual_estimated": True,
            "reservation_id": aux2["reservation_id"],
            "note": "autonomous_replan:crash",
        },
    )
    daemon._replay_pending_violations(store, g2["goal_id"])
    rec_replayed = outcomes.project_goal_outcome(store, g2["goal_id"])
    assert rec_replayed["open_reserved_usd"] == pytest.approx(0.0)
    assert rec_replayed["cost_complete"] is False
    assert rec_replayed["savings_eligible"] is False

    # Worker budget-violation spool with `actual_estimated=True` (`R7-P1-04`) MUST replay as `usage_source='reserved'`
    # and mark `cost_complete=False` / `savings_eligible=False`!
    g_wspool = store.create_goal(
        title="Worker estimated budget spool",
        objective="Preserve unknown worker cost provenance across spool replay",
        repo_root=str(repo_a),
        oracle_cmd="pytest -q",
        generator_profile="deepseek",
        verifier_profile="qwen",
    )
    t_wspool = store.add_task(g_wspool["goal_id"], subject="Task", description="Desc")
    a_wspool = store.reserve_attempt(
        goal_id=g_wspool["goal_id"],
        task_id=t_wspool["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.05,
    )
    store.mark_attempt_running(a_wspool["attempt_id"], a_wspool["lease_token"])
    daemon._spool_pending_violation(
        store,
        g_wspool["goal_id"],
        {
            "kind": "worker",
            "attempt_id": a_wspool["attempt_id"],
            "reason": "budget cap exceeded",
            "actual_usd": 0.05,
            "actual_estimated": True,
            "input_tokens": 0,
            "output_tokens": 0,
        },
    )
    clean_ws, _ = daemon._replay_pending_violations(store, g_wspool["goal_id"])
    assert clean_ws is True
    assert store.get_attempt(a_wspool["attempt_id"])["usage_source"] == "reserved"
    rec_wspool = outcomes.project_goal_outcome(store, g_wspool["goal_id"])
    assert rec_wspool["cost_complete"] is False
    assert rec_wspool["savings_eligible"] is False

    # Zero-dollar (`$0.00`) auxiliary reservations settled with unknown cost (`actual_usd=None`) or TTL-reclaimed (`R8-P1-04`)
    # MUST mark `cost_complete=False`, whereas explicitly measured `$0.00` (`actual_usd=0.0`) stays `cost_complete=True`!
    g_zero_meas = store.create_goal(
        title="Measured zero-dollar aux",
        objective="Explicit 0.0 auxiliary settlement stays cost_complete",
        repo_root=str(repo_a),
        oracle_cmd="pytest -q",
        generator_profile="deepseek",
        verifier_profile="qwen",
    )
    aux_zm = store.reserve_auxiliary_budget(
        goal_id=g_zero_meas["goal_id"],
        provider="ollama",
        model="local-qwen",
        estimated_max_usd=0.0,
        note="local_probe",
    )
    assert store.settle_auxiliary_budget(
        goal_id=g_zero_meas["goal_id"],
        provider="ollama",
        model="local-qwen",
        reserved_usd=0.0,
        reserve_utc_day=aux_zm["utc_day"],
        actual_usd=0.0,
        reservation_id=aux_zm["reservation_id"],
        note="local_probe",
    )
    assert outcomes.project_goal_outcome(store, g_zero_meas["goal_id"])["cost_complete"] is True

    g_zero_unk = store.create_goal(
        title="Unknown zero-dollar aux",
        objective="Unknown None settlement on 0.0 reservation marks cost_complete=False",
        repo_root=str(repo_a),
        oracle_cmd="pytest -q",
        generator_profile="deepseek",
        verifier_profile="qwen",
    )
    aux_zu = store.reserve_auxiliary_budget(
        goal_id=g_zero_unk["goal_id"],
        provider="ollama",
        model="local-qwen",
        estimated_max_usd=0.0,
        note="unknown_probe",
    )
    assert store.settle_auxiliary_budget(
        goal_id=g_zero_unk["goal_id"],
        provider="ollama",
        model="local-qwen",
        reserved_usd=0.0,
        reserve_utc_day=aux_zu["utc_day"],
        actual_usd=None,
        reservation_id=aux_zu["reservation_id"],
        note="unknown_probe",
    )
    rec_zu = outcomes.project_goal_outcome(store, g_zero_unk["goal_id"])
    assert rec_zu["cost_complete"] is False
    assert rec_zu["savings_eligible"] is False

    # Incomplete billing lower bound (`actual_usd > cap` with `usage_source='reserved'`, `R10-P1-07`)
    # MUST enforce the lower-bound budget overrun while keeping `usage_source='reserved'` and `cost_complete=False`!
    g_inc_bill = store.create_goal(
        title="Incomplete over-budget billing",
        objective="Enforce lower-bound overrun without falsely marking cost_complete=True",
        repo_root=str(repo_a),
        oracle_cmd="pytest -q",
        generator_profile="deepseek",
        verifier_profile="qwen",
        total_budget_usd=0.06,
        daily_budget_usd=0.06,
    )
    store.add_task(g_inc_bill["goal_id"], subject="Task", description="Desc")

    def lower_bound_overrun_worker(profile, *, prompt: str, cwd: Path, **kw):
        return router.ExecutionResult(
            ok=False,
            output="partial stream killed",
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.09,
            usage_source="reserved",
            error="cli dispatch exceeded max_budget_usd (0.090000 > 0.060000)",
        )

    tick_lb = daemon.run_tick(
        store,
        g_inc_bill["goal_id"],
        dispatch_fn=lower_bound_overrun_worker,
        replan_fn=None,
        use_worktree=False,
    )
    assert tick_lb["action"] == "worker_failed"
    att_lb = store.list_attempts(g_inc_bill["goal_id"])[0]
    assert att_lb["usage_source"] == "reserved"
    assert att_lb["actual_usd"] == pytest.approx(0.09)
    assert store.get_goal(g_inc_bill["goal_id"])["phase"] == "paused_budget"
    rec_lb = outcomes.project_goal_outcome(store, g_inc_bill["goal_id"])
    assert rec_lb["settled_delivery_usd"] == pytest.approx(0.09)
    assert rec_lb["cost_complete"] is False
    assert rec_lb["savings_eligible"] is False

    # Failed capability check (`observably_used = -1`) MUST NOT count as positive `artifacts_observably_used` (`SB P1-2`)!
    with store._tx() as conn:
        experience.ensure_tables(conn)
        conn.execute(
            """INSERT INTO learn_experience_uses(
                   project, dispatch, experience_id, role, goal_id, task_id,
                   config, prompt_sha, phase, observably_used, outcome,
                   cost_usd, created, deployed_mode
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                str(repo_a.resolve()),
                "disp-neg-obs",
                "exp-failed-tool",
                "worker",
                g2["goal_id"],
                None,
                "cfg-1",
                "a" * 64,
                "loaded",
                -1,
                "failed",
                0.01,
                1.0,
                "skill_tool",
            ),
        )
    rec_neg_obs = outcomes.project_goal_outcome(store, g2["goal_id"])
    assert rec_neg_obs["artifacts_loaded"] == ["exp-failed-tool"]
    assert rec_neg_obs["artifacts_observably_used"] == []

    # Open $0.00 auxiliary reservation MUST keep cost_complete=False (`Codex P2-02`)!
    g_zero_aux = store.create_goal(
        title="Zero-dollar open aux check",
        objective="Track unresolved zero-dollar reservation",
        repo_root=str(repo_a),
        oracle_cmd="true",
        generator_profile="deepseek",
        verifier_profile="qwen",
    )
    z_res = store.reserve_auxiliary_budget(
        goal_id=g_zero_aux["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.0,
        note="zero_probe",
    )
    assert outcomes.project_goal_outcome(store, g_zero_aux["goal_id"])["cost_complete"] is False
    store.settle_auxiliary_budget(
        goal_id=g_zero_aux["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        reserved_usd=0.0,
        reserve_utc_day=z_res["utc_day"],
        actual_usd=0.0,
        reservation_id=z_res["reservation_id"],
        note="zero_probe",
    )
    assert outcomes.project_goal_outcome(store, g_zero_aux["goal_id"])["cost_complete"] is True

    # Boolean actual_usd=True MUST NOT be treated as $1.00 measured spend (`R6-P2-03`)!
    b_res = store.reserve_auxiliary_budget(
        goal_id=g_zero_aux["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.05,
        note="bool_probe",
    )
    store.settle_auxiliary_budget(
        goal_id=g_zero_aux["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        reserved_usd=0.05,
        reserve_utc_day=b_res["utc_day"],
        actual_usd=True,  # type: ignore[arg-type]
        reservation_id=b_res["reservation_id"],
        note="bool_probe",
    )
    rec_bool = outcomes.project_goal_outcome(store, g_zero_aux["goal_id"])
    assert rec_bool["settled_delivery_usd"] == pytest.approx(0.05)
    assert rec_bool["cost_complete"] is False

    # Continuation series ($2 parent + $3 child): get_budget_snapshot returns $5 for each,
    # whereas project_repo_outcomes MUST aggregate strictly goal-local $2 + $3 = $5 (NEVER $10!) (`Codex P1-05`)!
    from kapi.v3 import policy

    repo_series = tmp_path / "proj_series"
    repo_series.mkdir()
    g_parent = store.create_goal(
        title="Series parent v1",
        objective="Deliver v1",
        repo_root=str(repo_series),
        oracle_cmd="true",
        generator_profile="deepseek",
        verifier_profile="qwen",
    )
    t_p = store.add_task(g_parent["goal_id"], subject="Parent task", description="v1")
    a_p = store.reserve_attempt(
        goal_id=g_parent["goal_id"],
        task_id=t_p["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=2.50,
        base_commit="a" * 40,
        generator_vendor="deepseek",
    )
    store.fail_attempt(attempt_id=a_p["attempt_id"], reason="done_v1", actual_usd=2.00)

    g_child = store.create_goal(
        title="Series child v2",
        objective="Deliver v2",
        repo_root=str(repo_series),
        oracle_cmd="true",
        generator_profile="deepseek",
        verifier_profile="qwen",
    )
    with store._tx() as conn:
        conn.execute(
            "UPDATE goals SET parent_goal=?, policy_version=? WHERE goal_id=?",
            (g_parent["goal_id"], policy.SERIES_VERSION, g_child["goal_id"]),
        )
    t_c = store.add_task(g_child["goal_id"], subject="Child task", description="v2")
    a_c = store.reserve_attempt(
        goal_id=g_child["goal_id"],
        task_id=t_c["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=3.50,
        base_commit="b" * 40,
        generator_vendor="deepseek",
    )
    store.fail_attempt(attempt_id=a_c["attempt_id"], reason="done_v2", actual_usd=3.00)

    # Confirm series snapshot sums to $5 on BOTH goals, while repo outcome ledger sums to $5 (zero double-count)!
    assert store.get_budget_snapshot(g_parent["goal_id"]).total_committed_usd == pytest.approx(5.00)
    assert store.get_budget_snapshot(g_child["goal_id"]).total_committed_usd == pytest.approx(5.00)
    series_outcomes = outcomes.project_repo_outcomes(store, repo_series)
    assert series_outcomes["summary"]["total_delivery_usd"] == pytest.approx(5.00)

    # Cohort comparison verifies 6-month gates & unknown-cost exclusion
    day1 = [
        {
            "eligible_completed": True,
            "outcome_fields_complete": True,
            "accepted": True,
            "first_pass_accepted": False,
            "time_to_verified_sec": 120.0,
            "repair_cycles": 2,
            "human_interventions": 1,
            "challenge_regressions": 0,
            "reopened_or_revoked": False,
            "settled_delivery_usd": 1.00,
            "cost_complete": True,
        },
        {
            "eligible_completed": True,
            "outcome_fields_complete": True,
            "accepted": True,
            "first_pass_accepted": True,
            "time_to_verified_sec": 100.0,
            "repair_cycles": 0,
            "human_interventions": 0,
            "challenge_regressions": 0,
            "reopened_or_revoked": False,
            "settled_delivery_usd": 1.00,
            "cost_complete": True,
        },
    ]
    month6 = [
        {
            "eligible_completed": True,
            "outcome_fields_complete": True,
            "accepted": True,
            "first_pass_accepted": True,
            "time_to_verified_sec": 70.0,
            "repair_cycles": 0,
            "human_interventions": 0,
            "challenge_regressions": 0,
            "reopened_or_revoked": False,
            "settled_delivery_usd": 0.65,
            "cost_complete": True,
        },
        {
            "eligible_completed": True,
            "outcome_fields_complete": True,
            "accepted": True,
            "first_pass_accepted": True,
            "time_to_verified_sec": 75.0,
            "repair_cycles": 0,
            "human_interventions": 0,
            "challenge_regressions": 0,
            "reopened_or_revoked": False,
            "settled_delivery_usd": 0.65,
            "cost_complete": True,
        },
    ]
    # Default treatment_learning_usd=None derives learning spend from records' allocated_learning_usd
    month6_with_alloc = [
        dict(month6[0], allocated_learning_usd=0.05),
        dict(month6[1], allocated_learning_usd=0.05),
    ]
    cmp_ok = outcomes.compare_cohorts(day1, month6_with_alloc)
    assert cmp_ok["savings_claim_eligible"] is True
    assert cmp_ok["cost_reduction_ratio"] == pytest.approx(0.30)
    assert cmp_ok["first_pass_lift"] == pytest.approx(0.50)
    assert cmp_ok["passes_six_month_gates"] is True

    # Baseline 0 human interventions -> treatment >0 interventions MUST fail 6-month gates!
    day1_zero_human = [dict(day1[0], human_interventions=0), dict(day1[1], human_interventions=0)]
    month6_extra_human = [
        dict(month6_with_alloc[0], first_pass_accepted=False, human_interventions=1),
        month6_with_alloc[1],
    ]
    cmp_human_regressed = outcomes.compare_cohorts(day1_zero_human, month6_extra_human)
    assert cmp_human_regressed["passes_six_month_gates"] is False

    # Mark one treatment record cost_complete=False -> savings claim blocked immediately!
    month6_unknown = [dict(month6[0], cost_complete=False), month6[1]]
    cmp_blocked = outcomes.compare_cohorts(day1, month6_unknown, treatment_learning_usd=0.10)
    assert cmp_blocked["savings_claim_eligible"] is False
    assert cmp_blocked["cost_reduction_ratio"] is None
    assert cmp_blocked["passes_six_month_gates"] is False


def test_auxiliary_lower_bound_reserved_usage_source_preserves_cost_incomplete(repo: Path) -> None:
    """Verify `R11-P1-01` & `R11-P2-01`: autonomous replanning, verifier evidence review, and
    spool replay preserve `cost_complete=False` (`:estimated`) while charging the numeric lower bound
    whenever a dispatch returns a numeric `actual_usd` with `usage_source='reserved'`.
    """
    from kapi.v3 import daemon

    profiles = router.load_goal_profiles(repo)
    gen_prof = router.resolve_profile("deepseek", profiles)
    ver_prof = router.resolve_profile("qwen", profiles)
    store = KapiStore(repo.parent / "aux_lb.db")

    # 1. Autonomous replanning lower-bound overrun (`actual_usd=0.09` with `usage_source='reserved'`)
    plain_oracle = (
        "python3 -c \"import json,os; open(os.environ['KAPI_ORACLE_OUT'],'w').write("
        "json.dumps({'passed':True,'metric':10.0}))\""
    )
    est_rep = router.estimate_max_reservation_usd(gen_prof)
    over_rep = round(est_rep + 0.05, 6)
    g_rep = store.create_goal(
        title="Replan lower-bound incomplete billing",
        objective="Ensure replanner reserved lower bound settles spend and keeps cost_complete=False",
        repo_root=str(repo.resolve()),
        oracle_cmd=plain_oracle,
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        target_metric=30.0,
        budget_policy="soft",
        total_budget_usd=5.00,
        daily_budget_usd=5.00,
    )
    t_rep = store.add_task(g_rep["goal_id"], subject="Initial failing task", description="Fail once", max_retries=1)
    with store._tx() as conn:
        conn.execute("UPDATE tasks SET status='failed', retry_count=1 WHERE task_id=?", (t_rep["task_id"],))

    def replan_lower_bound_dispatch(profile, *, prompt: str, cwd: Path, max_budget_usd=None, enable_tools=True, **kw):
        return router.ExecutionResult(
            ok=False,
            output="",
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            actual_usd=over_rep,
            usage_source="reserved",
            error="cli dispatch exceeded max_budget_usd",
        )

    res_rep_tick = daemon.run_tick(
        store,
        g_rep["goal_id"],
        dispatch_fn=replan_lower_bound_dispatch,
        replan_fn=daemon._autonomous_replan,
        use_worktree=False,
    )
    rec_rep = outcomes.project_goal_outcome(store, g_rep["goal_id"])
    assert rec_rep["settled_delivery_usd"] == pytest.approx(over_rep), res_rep_tick
    assert rec_rep["cost_complete"] is False
    assert rec_rep["savings_eligible"] is False

    # 2. Verifier evidence review lower-bound (`verifier_review_mode='always'`, `usage_source='reserved'`)
    g_ver = store.create_goal(
        title="Verifier review lower-bound incomplete billing",
        objective="Ensure verifier review reserved lower bound keeps cost_complete=False",
        repo_root=str(repo.resolve()),
        oracle_cmd=plain_oracle,
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        verifier_review_mode="always",
        budget_policy="soft",
        total_budget_usd=5.00,
        daily_budget_usd=5.00,
    )
    store.add_task(g_ver["goal_id"], subject="Update score", description="Write 30 to score")

    def worker_then_incomplete_verifier(profile, *, prompt: str, cwd: Path, max_budget_usd=None, enable_tools=True, **kw):
        if profile.name == gen_prof.name:
            (Path(cwd) / "score").write_text("30\n", encoding="utf-8")
            return router.ExecutionResult(
                ok=True,
                output="updated score",
                exit_code=0,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.02,
                usage_source="reported",
            )
        return router.ExecutionResult(
            ok=False,
            output="",
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.07,
            usage_source="reserved",
            error="cli dispatch exceeded max_budget_usd",
        )

    daemon.run_tick(
        store,
        g_ver["goal_id"],
        dispatch_fn=worker_then_incomplete_verifier,
        replan_fn=None,
        worktree_base=repo.parent / "aux_ver_wt",
    )
    rec_ver = outcomes.project_goal_outcome(store, g_ver["goal_id"])
    assert rec_ver["settled_delivery_usd"] == pytest.approx(0.09)
    assert rec_ver["cost_complete"] is False
    assert rec_ver["savings_eligible"] is False

    # 3. Spool replay of an auxiliary lower-bound violation (`actual_estimated=False`, `usage_source='reserved'`)
    g_sp = store.create_goal(
        title="Spooled aux lower-bound replay",
        objective="Ensure spooled aux lower-bound replay marks :estimated",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
    )
    res_sp = store.reserve_auxiliary_budget(
        goal_id=g_sp["goal_id"],
        provider=ver_prof.name,
        model=ver_prof.model,
        estimated_max_usd=0.03,
        note="evidence_review:spooled",
    )
    daemon._spool_pending_violation(
        store,
        g_sp["goal_id"],
        {
            "kind": "auxiliary",
            "reservation_id": res_sp["reservation_id"],
            "provider": ver_prof.name,
            "model": ver_prof.model,
            "reserved_usd": 0.03,
            "reserve_utc_day": res_sp["utc_day"],
            "actual_usd": 0.08,
            "actual_estimated": False,
            "usage_source": "reserved",
            "note": "evidence_review:spooled",
            "budget_violation": True,
        },
    )
    daemon._replay_pending_violations(store, g_sp["goal_id"])
    rec_sp = outcomes.project_goal_outcome(store, g_sp["goal_id"])
    assert rec_sp["settled_delivery_usd"] == pytest.approx(0.08)
    assert rec_sp["cost_complete"] is False
    assert rec_sp["savings_eligible"] is False

    # 4. `R12-P1-02`: Numeric timeout lower bounds (`uncertain=True`, `usage_source=""`) across replan & verifier review
    g_to_rep = store.create_goal(
        title="Replan timeout lower-bound provenance",
        objective="Ensure uncertain=True numeric lower bound normalizes to :estimated",
        repo_root=str(repo.resolve()),
        oracle_cmd=plain_oracle,
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        target_metric=30.0,
        budget_policy="soft",
        total_budget_usd=5.00,
        daily_budget_usd=5.00,
    )
    t_tr = store.add_task(g_to_rep["goal_id"], subject="Initial failing task", description="Fail once", max_retries=1)
    with store._tx() as conn:
        conn.execute("UPDATE tasks SET status='failed', retry_count=1 WHERE task_id=?", (t_tr["task_id"],))

    def replan_timeout_lower_bound_dispatch(profile, *, prompt: str, cwd: Path, max_budget_usd=None, enable_tools=True, **kw):
        return router.ExecutionResult(
            ok=False,
            output="partial stream",
            exit_code=124,
            provider=profile.name,
            model=profile.model,
            actual_usd=over_rep,
            uncertain=True,
            usage_source="",
            error="cli dispatch exceeded max_budget_usd",
        )

    daemon.run_tick(
        store,
        g_to_rep["goal_id"],
        dispatch_fn=replan_timeout_lower_bound_dispatch,
        replan_fn=daemon._autonomous_replan,
        use_worktree=False,
    )
    rec_to_rep = outcomes.project_goal_outcome(store, g_to_rep["goal_id"])
    assert rec_to_rep["settled_delivery_usd"] == pytest.approx(over_rep)
    assert rec_to_rep["cost_complete"] is False
    assert rec_to_rep["savings_eligible"] is False

    # 5. `R12-P2-02`: After TTL reclamation of an auxiliary reservation, submitting `actual_usd=True` (bool)
    # MUST NOT be accepted as `$1.00` on the late `reconcile_delta` path!
    g_rec_bool = store.create_goal(
        title="TTL reclaimed aux boolean guard",
        objective="Prevent boolean actual_usd=True from recording $0.95 reconcile_delta",
        repo_root=str(repo.resolve()),
        oracle_cmd=plain_oracle,
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
    )
    res_rb = store.reserve_auxiliary_budget(
        goal_id=g_rec_bool["goal_id"],
        provider=ver_prof.name,
        model=ver_prof.model,
        estimated_max_usd=0.05,
        note="evidence_review:ttl",
    )
    store.reclaim_expired_auxiliary_reservations(
        g_rec_bool["goal_id"], ttl_sec=0.0, now_ts=__import__("time").time() + 10.0
    )
    store.settle_auxiliary_budget(
        goal_id=g_rec_bool["goal_id"],
        provider=ver_prof.name,
        model=ver_prof.model,
        reserved_usd=0.05,
        reserve_utc_day=res_rb["utc_day"],
        actual_usd=True,  # type: ignore[arg-type]
        reservation_id=res_rb["reservation_id"],
        note="evidence_review:ttl",
    )
    rec_rb = outcomes.project_goal_outcome(store, g_rec_bool["goal_id"])
    assert rec_rb["settled_delivery_usd"] == pytest.approx(0.05)
    assert rec_rb["cost_complete"] is False

    # 6. `R13-P1-01`: HTTP incomplete usage (`all_usage_known=False`, missing completion_tokens) exceeding budget cap
    # MUST return `usage_source='reserved'` so `daemon.run_tick` and `outcomes` preserve `cost_complete=False`!
    import io
    import json

    http_prof = router.ModelProfile(
        name="paid-http-probe",
        vendor="openai",
        model="gpt-4o-mini-probe",
        tier="fast",
        adapter="openai_compat",
        base_url="https://api.example.test/v1",
        api_key_env="",
        input_usd_per_1m=1.0,
        output_usd_per_1m=2.0,
    )

    class _FakeHTTPResp:
        def __init__(self, payload_bytes: bytes) -> None:
            self._buf = io.BytesIO(payload_bytes)

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    partial_http_body = json.dumps(
        {
            "model": "gpt-4o-mini-probe",
            "choices": [{"message": {"role": "assistant", "content": "hi"}}],
            "usage": {"prompt_tokens": 150_000},
        }
    ).encode("utf-8")
    http_res = router._dispatch_openai_compat(
        http_prof,
        prompt="hello",
        cwd=repo,
        timeout_sec=10,
        enable_tools=False,
        max_budget_usd=0.10,
        http_opener=lambda req, timeout=10.0: _FakeHTTPResp(partial_http_body),
    )
    assert http_res.ok is False
    assert http_res.actual_usd == pytest.approx(0.15)
    assert http_res.usage_source == "reserved"

    # 7. `R13-P1-02`: Partial legacy `skill_trial` (`actual=NULL`, `result.known_usd=0.09`) enforces `$0.09`
    # reconciliation floor, contributes `$0.09` to `used_usd` / `_ledger_totals_in_conn` / `outcomes`, and blocks `< $0.09`!
    learn.configure(store, repo, profile=gen_prof, total=1.0)
    now_kt = __import__("time").time()
    kt_doc = {
        "mode": "trusted",
        "passed": False,
        "reason": "unsettled_cost",
        "total_usd": None,
        "known_usd": 0.09,
        "case_ids": ["kt-c1"],
        "holdouts": ["kt-h1"],
    }
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,'sk-known-floor','unknown',0.40,NULL,?,?,?)",
            (str(repo.resolve()), "dig-known-floor", now_kt, now_kt + 60.0, json.dumps(kt_doc)),
        )
    st_kt = learn.status(store, repo)
    assert st_kt["used_usd"] == pytest.approx(0.09)
    unres_kt = [u for u in st_kt["unresolved_reservations"] if u["id"] == "dig-known-floor"][0]
    assert unres_kt["known_lower_bound_usd"] == pytest.approx(0.09)
    out_kt = outcomes.project_repo_outcomes(store, repo)
    assert out_kt["summary"]["total_learning_overhead_usd"] == pytest.approx(0.09)
    assert out_kt["summary"]["cost_complete"] is False
    with pytest.raises(ValueError, match="reconciled_below_known_lower_bound"):
        learn.reconcile(store, repo, "dig-known-floor", 0.0)
    with pytest.raises(ValueError, match="reconciled_below_known_lower_bound"):
        learn.reconcile(store, repo, "dig-known-floor", 0.05)
    learn.reconcile(store, repo, "dig-known-floor", 0.12)
    assert learn.status(store, repo)["used_usd"] == pytest.approx(0.12)
    out_kt_rec = outcomes.project_repo_outcomes(store, repo)["summary"]
    assert out_kt_rec["total_learning_overhead_usd"] == pytest.approx(0.12)
    with store._ro() as conn:
        assert outcomes._project_learning_spend(conn, str(repo.resolve()))["learning_cost_complete"] is True

    # 8. `R14-P1-01`: Conflicting non-null SQL `actual=0.02` vs higher JSON `known_usd` / `known_lower_bound_usd` / `total_usd` (`0.09`)
    # MUST project `$0.09` identically across `_ledger_totals_in_conn`, `learn.status()["used_usd"]`, and `outcomes`,
    # while requiring reconciliation at `>= $0.09`!
    for idx_cf, json_key in enumerate(("known_usd", "known_lower_bound_usd", "total_usd")):
        dig_cf = f"dig-conflict-{json_key}"
        prior_total = learn.status(store, repo)["used_usd"]
        cf_doc = {
            "mode": "trusted",
            "passed": False,
            "reason": "incomplete_billing",
            json_key: 0.09,
        }
        with store._tx() as conn:
            conn.execute(
                "INSERT INTO learn_trials VALUES (?,?,'sk-cf','settled',0.40,0.02,?,?,?)",
                (str(repo.resolve()), dig_cf, now_kt + idx_cf + 1, now_kt + idx_cf + 61.0, json.dumps(cf_doc)),
            )
            led_cf = learn._ledger_totals_in_conn(conn, str(repo.resolve()), now_kt + 100.0)
            out_cf = outcomes._project_learning_spend(conn, str(repo.resolve()))
        st_cf = learn.status(store, repo)
        assert led_cf["total_used"] == pytest.approx(prior_total + 0.09)
        assert led_cf["reconciliation_required"] is True
        assert st_cf["used_usd"] == pytest.approx(prior_total + 0.09)
        assert any(u["id"] == dig_cf and u["known_lower_bound_usd"] == pytest.approx(0.09) for u in st_cf["unresolved_reservations"])
        assert out_cf["settled_learning_usd"] == pytest.approx(prior_total + 0.09)
        assert out_cf["learning_cost_complete"] is False
        with pytest.raises(ValueError, match="reconciled_below_known_lower_bound"):
            learn.reconcile(store, repo, dig_cf, 0.05)
        learn.reconcile(store, repo, dig_cf, 0.09)
        with store._ro() as conn:
            assert outcomes._project_learning_spend(conn, str(repo.resolve()))["learning_cost_complete"] is True

    # 9. `R15-P2-01`: Non-object JSON (`result='[]'`) in `learn_trials` requires reconciliation AND
    # `learn.reconcile` overwrites it with a canonical JSON object so `reconciliation_required` clears!
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,'sk-nonobj','settled',0.40,0.05,?,?,?)",
            (str(repo.resolve()), "dig-nonobj-json", now_kt + 10, now_kt + 70.0, "[]"),
        )
        nonobj_row = conn.execute(
            "SELECT * FROM learn_trials WHERE project=? AND digest='dig-nonobj-json'",
            (str(repo.resolve()),),
        ).fetchone()
    tb_nonobj = learn.trial_billing_summary(nonobj_row)
    assert tb_nonobj["reconciliation_required"] is True
    assert tb_nonobj["cost_complete"] is False
    learn.reconcile(store, repo, "dig-nonobj-json", 0.05)
    assert learn.status(store, repo)["unresolved_reservations"] == []
    with store._ro() as conn:
        assert outcomes._project_learning_spend(conn, str(repo.resolve()))["learning_cost_complete"] is True

    # 10. `R15-P2-03`: Symmetric `total_usd` mismatch (`actual=0.09` vs JSON `total_usd=0.02`) is treated as
    # conflicted/incomplete (`reconciliation_required=True`, `trusted_settled_within_budget=False`)!
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,'sk-tot-mm','settled',0.10,0.09,?,?,?)",
            (
                str(repo.resolve()),
                "dig-total-mismatch",
                now_kt + 11,
                now_kt + 71.0,
                json.dumps({"mode": "trusted", "passed": True, "total_usd": 0.02}),
            ),
        )
        mm_row = conn.execute(
            "SELECT * FROM learn_trials WHERE project=? AND digest='dig-total-mismatch'",
            (str(repo.resolve()),),
        ).fetchone()
    tb_mm = learn.trial_billing_summary(mm_row)
    assert tb_mm["effective_usd"] == pytest.approx(0.09)
    assert tb_mm["cost_complete"] is False
    assert tb_mm["reconciliation_required"] is True
    assert tb_mm["trusted_settled_within_budget"] is False
    learn.reconcile(store, repo, "dig-total-mismatch", 0.09)
    assert learn.status(store, repo)["unresolved_reservations"] == []

    # 11. `R16-P2-03`: Explicitly present invalid JSON billing values (`"total_usd": -1`, `"total_usd": null`,
    # `"known_usd": "bad"`, `"known_lower_bound_usd": true`) MUST mark `reconciliation_required=True` and
    # `trusted_settled_within_budget=False`, while historical records omitting `"total_usd"` remain compatible!
    for idx_inv, inv_doc in enumerate(
        (
            {"mode": "trusted", "passed": True, "total_usd": -1},
            {"mode": "trusted", "passed": True, "total_usd": None},
            {"mode": "trusted", "passed": True, "known_usd": "bad"},
            {"mode": "trusted", "passed": True, "known_lower_bound_usd": True},
        )
    ):
        dig_inv = f"dig-inv-total-{idx_inv}"
        with store._tx() as conn:
            conn.execute(
                "INSERT INTO learn_trials VALUES (?,?,'sk-inv','settled',1.0,0.09,?,?,?)",
                (str(repo.resolve()), dig_inv, now_kt + 20 + idx_inv, now_kt + 80.0 + idx_inv, json.dumps(inv_doc)),
            )
            inv_row = conn.execute(
                "SELECT * FROM learn_trials WHERE project=? AND digest=?",
                (str(repo.resolve()), dig_inv),
            ).fetchone()
        tb_inv = learn.trial_billing_summary(inv_row)
        assert tb_inv["reconciliation_required"] is True, inv_doc
        assert tb_inv["cost_complete"] is False, inv_doc
        assert tb_inv["trusted_settled_within_budget"] is False, inv_doc
        learn.reconcile(store, repo, dig_inv, 0.09)

    with store._tx() as conn:
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,'sk-leg-omit','settled',1.0,0.09,?,?,?)",
            (
                str(repo.resolve()),
                "dig-leg-omit",
                now_kt + 30,
                now_kt + 90.0,
                json.dumps({"mode": "trusted", "passed": True, "digest": "dig-leg-omit"}),
            ),
        )
        leg_omit_row = conn.execute(
            "SELECT * FROM learn_trials WHERE project=? AND digest='dig-leg-omit'",
            (str(repo.resolve()),),
        ).fetchone()
    tb_leg_omit = learn.trial_billing_summary(leg_omit_row)
    assert tb_leg_omit["reconciliation_required"] is False
    assert tb_leg_omit["cost_complete"] is True
    assert tb_leg_omit["trusted_settled_within_budget"] is True

    # 12. `R17-P2-01` & `R17-P2-02`: Oversized JSON integers (`10**309`), empty `result=""`, and malformed JSON
    # `result="{bad"` MUST NOT raise `OverflowError`, `sqlite3.OperationalError`, or `JSONDecodeError`;
    # they must mark `reconciliation_required=True` and be cleanly repairable via `learn.reconcile`!
    huge_json = '{"mode":"trusted","passed":true,"total_usd":' + ("9" * 320) + "}"
    for idx_mal, raw_res_str in enumerate((huge_json, "", "{bad-json")):
        dig_mal = f"dig-mal-r17-{idx_mal}"
        with store._tx() as conn:
            conn.execute(
                "INSERT INTO learn_trials VALUES (?,?,'sk-mal','settled',1.0,0.05,?,?,?)",
                (str(repo.resolve()), dig_mal, now_kt + 40 + idx_mal, now_kt + 100.0 + idx_mal, raw_res_str),
            )
            mal_row = conn.execute(
                "SELECT * FROM learn_trials WHERE project=? AND digest=?",
                (str(repo.resolve()), dig_mal),
            ).fetchone()
        tb_mal = learn.trial_billing_summary(mal_row)
        assert tb_mal["reconciliation_required"] is True, raw_res_str[:40]
        assert tb_mal["cost_complete"] is False
        assert tb_mal["trusted_settled_within_budget"] is False
        st_mal = learn.status(store, repo)
        assert any(u["id"] == dig_mal for u in st_mal["unresolved_reservations"])
        with store._tx() as conn:
            pol_mal = learn._policy(conn, str(repo.resolve()))
            with pytest.raises(ValueError, match="learning_reconciliation_required"):
                learn.reserve(
                    conn,
                    str(repo.resolve()),
                    pol_mal,
                    "sk-next",
                    {"max_usd": 0.05, "holdouts": ["h-nx"], "case_ids": ["c-nx"], "mode": "trusted", "attempts": 1, "timeout_s": 5, "digest": "d-nx"},
                )
        learn.reconcile(store, repo, dig_mal, 0.05)
    assert learn.status(store, repo)["unresolved_reservations"] == []

    # 13. `R18-P1-02` & `R18-P2-01`: Duplicate JSON keys (`"total_usd":0.12,"total_usd":0.02`),
    # non-boolean `cost_complete` (`0` / `null`), and deeply nested JSON recursion bombs (`"[" * 50000`)
    # MUST mark `reconciliation_required=True` and `trusted_settled_within_budget=False` without crashing!
    for idx_r18, raw_r18 in enumerate(
        (
            '{"mode":"trusted","passed":true,"total_usd":0.12,"total_usd":0.02}',
            '{"mode":"trusted","passed":true,"cost_complete":0}',
            '{"mode":"trusted","passed":true,"cost_complete":null}',
            "[" * 50000,
        )
    ):
        dig_r18 = f"dig-r18-ambig-{idx_r18}"
        sk_r18 = f"sk-r18-ambig-{idx_r18}"
        with store._tx() as conn:
            for st_sql in learn._TABLES:
                conn.execute(st_sql)
            conn.execute(
                "INSERT INTO learn_skills VALUES (?,?,?,'{}','active',NULL,?,?,NULL)",
                (str(repo.resolve()), sk_r18, f"fam-r18-{idx_r18}", now_kt + 50, now_kt + 50),
            )
            raw_with_dig = (
                raw_r18[:-1] + f',"digest":"{dig_r18}"}}'
                if raw_r18.startswith("{")
                else raw_r18
            )
            conn.execute(
                "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.05,0.02,?,?,?)",
                (str(repo.resolve()), dig_r18, sk_r18, now_kt + 50 + idx_r18, now_kt + 110.0 + idx_r18, raw_with_dig),
            )
            tr_r18 = conn.execute(
                "SELECT * FROM learn_trials WHERE project=? AND digest=?",
                (str(repo.resolve()), dig_r18),
            ).fetchone()
            sk_row_r18 = conn.execute(
                "SELECT * FROM learn_skills WHERE project=? AND id=?",
                (str(repo.resolve()), sk_r18),
            ).fetchone()
            tb_r18 = learn.trial_billing_summary(tr_r18)
            assert tb_r18["reconciliation_required"] is True, idx_r18
            assert tb_r18["trusted_settled_within_budget"] is False, idx_r18
            assert learn._retire_reason(conn, str(repo.resolve()), sk_row_r18) == "missing_trial", idx_r18
        if idx_r18 == 0:
            with pytest.raises(ValueError, match="reconciled_below_known_lower_bound"):
                learn.reconcile(store, repo, dig_r18, 0.05)
            learn.reconcile(store, repo, dig_r18, 0.12)
        else:
            learn.reconcile(store, repo, dig_r18, 0.05)

    # 14. `R19-P1-01`: Reconciling a duplicate-key receipt preserves `holdouts` / `case_ids` / `mode='trusted'`
    # so subsequent `learn.reserve` still blocks `holdout_reuse` and `candidate_trial_closed`; and reconciling
    # an unparseable receipt (`"{bad-json"`) fails closed on subsequent trusted reservations (`unrecoverable_trial_exposure`)!
    with store._tx() as conn:
        pol_unrec = learn._policy(conn, str(repo.resolve()))
        with pytest.raises(ValueError, match="unrecoverable_trial_exposure"):
            learn.reserve(
                conn,
                str(repo.resolve()),
                pol_unrec,
                "sk-after-unrec",
                {"max_usd": 0.05, "holdouts": ["h-fresh"], "case_ids": ["c-fresh"], "mode": "trusted", "attempts": 1, "timeout_s": 5, "digest": "d-fresh"},
            )

    repo_dup_exp = repo.parent / "repo_dup_exposure_r19"
    repo_dup_exp.mkdir()
    learn.configure(store, repo_dup_exp, profile=gen_prof, total=2.0)
    dup_exp_raw = (
        '{"mode":"trusted","holdouts":["h-dup-r19"],"case_ids":["c-dup-r19"],'
        '"total_usd":0.12,"total_usd":0.02}'
    )
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,'sk-dup-exp','settled',0.20,0.02,?,?,?)",
            (str(repo_dup_exp.resolve()), "dig-dup-exp-r19", now_kt + 70, now_kt + 130.0, dup_exp_raw),
        )
    learn.reconcile(store, repo_dup_exp, "dig-dup-exp-r19", 0.12)
    with store._tx() as conn:
        pol_dup_exp = learn._policy(conn, str(repo_dup_exp.resolve()))
        with pytest.raises(ValueError, match="holdout_reuse"):
            learn.reserve(
                conn,
                str(repo_dup_exp.resolve()),
                pol_dup_exp,
                "sk-other-cand",
                {"max_usd": 0.05, "holdouts": ["h-dup-r19"], "case_ids": ["c-other"], "mode": "trusted", "attempts": 1, "timeout_s": 5, "digest": "d-reuse"},
            )
        with pytest.raises(ValueError, match="candidate_trial_closed"):
            learn.reserve(
                conn,
                str(repo_dup_exp.resolve()),
                pol_dup_exp,
                "sk-dup-exp",
                {"max_usd": 0.05, "holdouts": ["h-brand-new"], "case_ids": ["c-brand-new"], "mode": "trusted", "attempts": 1, "timeout_s": 5, "digest": "d-closed"},
            )

    # 15. `R20-P1-01`: Incomplete or null exposure fields (`missing case_ids`, `missing mode`, `"holdouts": null`)
    # MUST mark `exposure_unrecoverable=True` across reconciliation and fail closed (`unrecoverable_trial_exposure`)
    # without raising `TypeError`!
    for idx_inc_exp, raw_inc_exp in enumerate(
        (
            '{"mode":"trusted","holdouts":["h-only"],"total_usd":0.12,"total_usd":0.02}',
            '{"holdouts":["h-nomode"],"case_ids":["c-nomode"],"total_usd":0.12,"total_usd":0.02}',
            '{"mode":"trusted","holdouts":null,"case_ids":["c-null"],"total_usd":0.05,"cost_complete":false}',
            '{"mode":"trusted","preempted":true,"holdouts":["h-asym"],"case_ids":["c-asym"],"exposed_holdouts":[],"exposed_case_ids":["c-asym"],"cost_complete":false}',
            '{"mode":"trusted","preempted":true,"holdouts":["h-asym"],"case_ids":["c-asym"],"exposed_holdouts":["h-asym"],"exposed_case_ids":[],"cost_complete":false}',
            '{"mode":"trusted","preempted":true,"holdouts":["h1","h2"],"case_ids":["c1","c2"],"exposed_holdouts":["h1"],"exposed_case_ids":["c1","c2"],"cost_complete":false}',
            '{"mode":"trusted","preempted":true,"holdouts":["h1","h2"],"case_ids":["c1","c2"],"exposed_holdouts":["h2"],"exposed_case_ids":["c1"],"cost_complete":false}',
            '{"mode":"trusted","preempted":true,"holdouts":["h1"],"case_ids":["c1","c2"],"exposed_holdouts":["h1"],"exposed_case_ids":["c1"],"cost_complete":false}',
            '{"mode":"trusted","preempted":false,"reason":"preempted_by_delivery","holdouts":["h1"],"case_ids":["c1"],"exposed_holdouts":["h1"],"exposed_case_ids":["c1"],"cost_complete":false}',
            '{"mode":"trusted","preempted":true,"reason":"preempted_by_delivery","holdouts":["h-dup-pass"],"case_ids":["c-dup-pass"],"exposed_holdouts":[],"exposed_case_ids":[],"passed":true,"passed":true}',
            '{"protocol":"kapi-5-builtin-eval-v3","mode":"trusted","preempted":true,"reason":"preempted_by_delivery","case_ids":["c1"],"holdouts":["h1"],"cases_manifest":[{"case_id_sha256":"c-bad","case_id_sha256":"c1","holdout_sha256":"h1"}],"negative_manifest":[],"exposed_case_ids":["c1"],"exposed_holdouts":["h1"],"cost_complete":false}',
            '{"protocol":"kapi-5-builtin-eval-v3","mode":"trusted","preempted":true,"reason":"preempted_by_delivery","case_ids":["c1"],"holdouts":["h1"],"cases_manifest":[{"case_id_sha256":"c1","case_id_sha256":"c1","holdout_sha256":"h1"}],"negative_manifest":[],"exposed_case_ids":["c1"],"exposed_holdouts":["h1"],"cost_complete":false}',
        )
    ):
        rp_inc = repo.parent / f"repo_inc_exp_r20_{idx_inc_exp}"
        rp_inc.mkdir()
        learn.configure(store, rp_inc, profile=gen_prof, total=2.0)
        dig_inc = f"dig-inc-exp-r20-{idx_inc_exp}"
        with store._tx() as conn:
            conn.execute(
                "INSERT INTO learn_trials VALUES (?,?,'sk-inc-exp','settled',0.20,0.02,?,?,?)",
                (str(rp_inc.resolve()), dig_inc, now_kt + 80 + idx_inc_exp, now_kt + 140.0 + idx_inc_exp, raw_inc_exp),
            )
        learn.reconcile(store, rp_inc, dig_inc, 0.12)
        with store._tx() as conn:
            pol_inc = learn._policy(conn, str(rp_inc.resolve()))
            with pytest.raises(ValueError, match="unrecoverable_trial_exposure"):
                learn.reserve(
                    conn,
                    str(rp_inc.resolve()),
                    pol_inc,
                    "sk-inc-exp",
                    {"max_usd": 0.05, "holdouts": ["h-next"], "case_ids": ["c-next"], "mode": "trusted", "attempts": 1, "timeout_s": 5, "digest": f"d-next-{idx_inc_exp}"},
                )

    # 16. `R22-P1-01` & `R22-P2-01`: Index-aligned non-sorted `(case_ids, holdouts)` pairs survive duplicate-key
    # reconciliation intact (blocking only exposed case 1 while permitting unexposed case 2), AND legacy previews
    # omitting `max_delivery_spend_ratio` centrally enforce the 10% / $5.00 delivery-spend ratio ceiling!
    rp_pair = repo.parent / "repo_pair_align_r22"
    rp_pair.mkdir()
    learn.configure(store, rp_pair, profile=gen_prof, total=10.0, daily=10.0, per_skill=10.0)
    raw_pair_preempt = (
        '{"mode":"trusted","preempted":true,"reason":"preempted_by_delivery",'
        '"case_ids":["c-alpha","c-omega"],"holdouts":["h-zulu","h-bravo"],'
        '"exposed_case_ids":["c-alpha"],"exposed_holdouts":["h-zulu"],'
        '"total_usd":0.08,"total_usd":0.02}'
    )
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,'sk-pair-r22','settled',0.20,0.02,?,?,?)",
            (str(rp_pair.resolve()), "dig-pair-r22", now_kt + 95, now_kt + 155.0, raw_pair_preempt),
        )
    learn.reconcile(store, rp_pair, "dig-pair-r22", 0.08)
    with store._tx() as conn:
        pol_pair = learn._policy(conn, str(rp_pair.resolve()))
        with pytest.raises(ValueError, match="holdout_reuse"):
            learn.reserve(
                conn,
                str(rp_pair.resolve()),
                pol_pair,
                "sk-pair-r22",
                {"max_usd": 0.05, "holdouts": ["h-zulu"], "case_ids": ["c-fresh-1"], "mode": "trusted", "attempts": 1, "timeout_s": 5, "digest": "d-pair-hit"},
            )
        with pytest.raises(ValueError, match="learning_spend_exceeds_delivery_ratio_cap"):
            learn.reserve(
                conn,
                str(rp_pair.resolve()),
                pol_pair,
                "sk-legacy-big",
                {"max_usd": 5.50, "holdouts": ["h-bravo"], "case_ids": ["c-omega"], "mode": "trusted", "attempts": 1, "timeout_s": 5, "digest": "d-legacy-cap"},
            )
        # 17. `R23-P1-03`: Central reservation boundary rejects disabled (`None`) or loosened (`> 0.10` / `> $5.00`)
        # delivery-spend caps while permitting tightened caps (`0.05` / `$2.50`)!
        for idx_bad_cap, bad_cap_fields in enumerate(
            (
                {"max_delivery_spend_ratio": None},
                {"max_delivery_spend_ratio": 0.50},
                {"bootstrap_allowance_usd": None},
                {"bootstrap_allowance_usd": 20.0},
            )
        ):
            with pytest.raises(ValueError, match="invalid_delivery_spend_ratio"):
                learn.reserve(
                    conn,
                    str(rp_pair.resolve()),
                    pol_pair,
                    f"sk-bad-cap-{idx_bad_cap}",
                    {
                        "max_usd": 0.05,
                        "holdouts": [f"h-bad-cap-{idx_bad_cap}"],
                        "case_ids": [f"c-bad-cap-{idx_bad_cap}"],
                        "mode": "trusted",
                        "attempts": 1,
                        "timeout_s": 5,
                        "digest": f"d-bad-cap-{idx_bad_cap}",
                        **bad_cap_fields,
                    },
                )
        learn.reserve(
            conn,
            str(rp_pair.resolve()),
            pol_pair,
            "sk-pair-r22",
            {
                "max_usd": 0.05,
                "holdouts": ["h-bravo"],
                "case_ids": ["c-omega"],
                "mode": "trusted",
                "attempts": 1,
                "timeout_s": 5,
                "digest": "d-pair-ok",
                "max_delivery_spend_ratio": 0.05,
                "bootstrap_allowance_usd": 2.50,
            },
        )

    # 18. `R24-P2-01`: Reopening and re-verifying a goal checks current acceptance eligibility against the current
    # working state while preserving the historical FIRST independent acceptance timestamp (`time_to_verified_sec`)!
    g_reopen = store.create_goal(
        title="Reopen first acceptance timing check",
        objective="Preserve first independent acceptance timing across reopen and re-verification",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        target_metric=10.0,
    )
    t_re1 = store.add_task(g_reopen["goal_id"], subject="Initial recovery fix", description="First pass", write_scopes=["score"])
    att_re1 = store.reserve_attempt(
        goal_id=g_reopen["goal_id"],
        task_id=t_re1["task_id"],
        provider=gen_prof.name,
        model=gen_prof.model,
        estimated_max_usd=0.02,
        base_commit="sha-re0",
        generator_vendor=router.canonical_profile_identity(gen_prof),
    )
    store.mark_attempt_running(att_re1["attempt_id"], att_re1["lease_token"])
    store.record_attempt_committed(
        attempt_id=att_re1["attempt_id"],
        lease_token=att_re1["lease_token"],
        candidate_commit="sha-re1",
        artifact_hash="art-re1",
        actual_usd=0.01,
    )
    store.finalize_attempt_verification(
        attempt_id=att_re1["attempt_id"],
        passed=True,
        metric_value=15.0,
        oracle_version="v1",
        receipt={"passed": True, "metric_value": 15.0},
    )
    first_out = outcomes.project_goal_outcome(store, g_reopen["goal_id"])
    assert first_out["accepted"] is True
    first_dur = first_out["time_to_verified_sec"]
    assert first_dur is not None

    time.sleep(0.05)
    with store._tx() as conn:
        conn.execute(
            "UPDATE goals SET phase='active', revision=revision+1, updated_at=? WHERE goal_id=?",
            (time.time(), g_reopen["goal_id"]),
        )
    assert outcomes.project_goal_outcome(store, g_reopen["goal_id"])["accepted"] is False
    t_re2 = store.add_task(g_reopen["goal_id"], subject="Follow-up recovery refinement", description="Second pass", write_scopes=["score"])
    att_re2 = store.reserve_attempt(
        goal_id=g_reopen["goal_id"],
        task_id=t_re2["task_id"],
        provider=gen_prof.name,
        model=gen_prof.model,
        estimated_max_usd=0.02,
        base_commit="sha-re1",
        generator_vendor=router.canonical_profile_identity(gen_prof),
    )
    store.mark_attempt_running(att_re2["attempt_id"], att_re2["lease_token"])
    store.record_attempt_committed(
        attempt_id=att_re2["attempt_id"],
        lease_token=att_re2["lease_token"],
        candidate_commit="sha-re2",
        artifact_hash="art-re2",
        actual_usd=0.01,
    )
    store.finalize_attempt_verification(
        attempt_id=att_re2["attempt_id"],
        passed=True,
        metric_value=25.0,
        oracle_version="v1",
        receipt={"passed": True, "metric_value": 25.0},
    )
    reverified_out = outcomes.project_goal_outcome(store, g_reopen["goal_id"])
    assert reverified_out["accepted"] is True
    assert reverified_out["time_to_verified_sec"] == pytest.approx(first_dur, abs=1e-5)

    # 17. `R25-P1-01`: Reconciling an abandoned `running` `kapi-5-builtin-eval-v3` reservation (which was persisted
    # at `reserve` time WITHOUT `exposed_case_ids` / `exposed_holdouts`) MUST conservatively materialize the full
    # sealed plan exposure arrays, keep `exposure_unrecoverable=False`, block reuse of the crashed trial's holdouts,
    # AND permit unrelated subsequent `mode='trusted'` reservations with disjoint holdouts!
    rp_r25 = repo.parent / "proj_r25_reconcile_abandoned"
    rp_r25.mkdir(exist_ok=True)
    learn.configure(store, rp_r25, profile=gen_prof, total=2.0)
    now_r25 = time.time()
    abandoned_plan = {
        "protocol": learn.BUILTIN_EVAL_PROTOCOL,
        "run_nonce": "r25-abandoned",
        "project": str(rp_r25.resolve()),
        "config": router.profile_fingerprint(gen_prof),
        "worker_config": router.profile_fingerprint(gen_prof),
        "role": "worker",
        "experience_id": "exp-abandoned-1",
        "experience_body_sha256": "a" * 64,
        "capability_binding": None,
        "incumbent_id": None,
        "incumbent_mode": None,
        "incumbent_body_sha256": None,
        "gate1_digest": "b" * 64,
        "cold_start": True,
        "arms": ["none", "skill"],
        "cases_manifest": [{"case_id_sha256": "ab-c1", "holdout_sha256": "ab-h1"}],
        "negative_manifest": [{"case_id_sha256": "ab-nc1", "holdout_sha256": "ab-nh1"}],
        "case_ids": ["ab-c1", "ab-nc1"],
        "holdouts": ["ab-h1", "ab-nh1"],
        "attempts": 4,
        "max_usd": 0.10,
        "timeout_s": 30,
        "mode": "trusted",
        "metric": "aggregate_effectiveness",
        "max_delivery_spend_ratio": learn.MAX_DELIVERY_SPEND_RATIO,
        "bootstrap_allowance_usd": learn.MAX_BOOTSTRAP_ALLOWANCE_USD,
    }
    ab_dig = learn.contracts.digest(abandoned_plan)
    abandoned_plan_with_dig = {**abandoned_plan, "digest": ab_dig}
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,'exp-abandoned-1','running',0.10,NULL,?,?,?)",
            (str(rp_r25.resolve()), ab_dig, now_r25 - 120.0, now_r25 - 10.0, json.dumps(abandoned_plan_with_dig)),
        )
    learn.reconcile(store, rp_r25, ab_dig, 0.04)
    with store._tx() as conn:
        rec_row_r25 = conn.execute(
            "SELECT * FROM learn_trials WHERE project=? AND digest=?",
            (str(rp_r25.resolve()), ab_dig),
        ).fetchone()
        assert learn._recover_trial_metadata(rec_row_r25["result"])["exposure_unrecoverable"] is False
        assert learn.trial_billing_summary(rec_row_r25)["reconciliation_required"] is False
        pol_r25 = learn._active(conn, str(rp_r25.resolve()))
        with pytest.raises(ValueError, match="holdout_reuse"):
            learn.reserve(
                conn,
                str(rp_r25.resolve()),
                pol_r25,
                "exp-unrelated-reuse",
                {"digest": "d-r25-reuse", "mode": "trusted", "max_usd": 0.05, "attempts": 1, "timeout_s": 5, "case_ids": ["fresh-c"], "holdouts": ["ab-h1"]},
            )
        # Disjoint holdouts on an unrelated candidate MUST succeed without `unrecoverable_trial_exposure`!
        learn.reserve(
            conn,
            str(rp_r25.resolve()),
            pol_r25,
            "exp-unrelated-fresh",
            {"digest": "d-r25-fresh", "mode": "trusted", "max_usd": 0.05, "attempts": 1, "timeout_s": 5, "case_ids": ["fresh-c2"], "holdouts": ["fresh-h2"]},
        )

    # 18. `R25-P2-03`: CLI database preflight (`_resolve_db_path`) honors `--db > KAPI_DB_PATH > default_db_path`
    # across continuation and challenge commands even when no default repo `.kapi/kapi_v3.db` file exists!
    import argparse
    import os
    from kapi.v3 import cli_v3

    env_db_file = repo.parent / "env_selected_r25.sqlite"
    KapiStore(env_db_file)
    explicit_db_file = repo.parent / "explicit_selected_r25.sqlite"
    KapiStore(explicit_db_file)
    empty_repo_dir = repo.parent / "no_default_db_repo_r25"
    empty_repo_dir.mkdir(exist_ok=True)
    old_env_db = os.environ.get("KAPI_DB_PATH")
    try:
        os.environ["KAPI_DB_PATH"] = str(env_db_file)
        ns_env = argparse.Namespace(db=None, repo=str(empty_repo_dir))
        assert cli_v3._resolve_db_path(ns_env, empty_repo_dir) == env_db_file
        assert cli_v3._resolve_db_path(argparse.Namespace(db=None), empty_repo_dir) == env_db_file
        ns_exp = argparse.Namespace(db=str(explicit_db_file), repo=str(empty_repo_dir))
        assert cli_v3._resolve_db_path(ns_exp, empty_repo_dir) == explicit_db_file
        os.environ.pop("KAPI_DB_PATH", None)
        assert cli_v3._resolve_db_path(ns_env, empty_repo_dir) == cli_v3.default_db_path(empty_repo_dir)
    finally:
        if old_env_db is None:
            os.environ.pop("KAPI_DB_PATH", None)
        else:
            os.environ["KAPI_DB_PATH"] = old_env_db

    # 19. `R26-P1-03`: Outcome projection counts canonical `events(kind='goal.challenged')` regressions by delivered SHA
    # even when `remember_events` is absent or `remember` is unregistered, deduplicates matching `remember_events`,
    # and preserves cross-goal attribution!
    import sqlite3

    mem_db = sqlite3.connect(":memory:")
    mem_db.row_factory = sqlite3.Row
    mem_db.execute("CREATE TABLE events(kind TEXT, payload TEXT)")
    mem_db.execute(
        "INSERT INTO events VALUES (?, ?)",
        ("goal.challenged", json.dumps({"base": {"sha": "sha-deliv-a"}, "still_failing": ["x"]})),
    )
    no_rem_proj = outcomes._goal_challenge_and_reopen(
        mem_db,
        "/repo",
        {"goal_id": "G", "phase": "verified", "final": {"receipt": {"candidate_commit": "sha-deliv-a"}}},
    )
    assert no_rem_proj["challenge_regressions"] == 1

    # Also verify full KapiStore with both `events(goal.challenged)` AND `remember_events(challenged)` counts 1 (zero double-count!)
    store_ch_out = KapiStore(repo.parent / "r26_ch_outcomes.db")
    g_ch_1 = store_ch_out.create_goal(
        title="Delivered goal without remember",
        objective="Track canonical challenge regression",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
    )
    g_ch_2 = store_ch_out.create_goal(
        title="Cross-goal challenge filing host",
        objective="Filed on sibling goal against g_ch_1 SHA",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
    )
    with store_ch_out._tx() as conn:
        conn.execute(
            "UPDATE goals SET phase='verified', final_json=? WHERE goal_id=?",
            (json.dumps({"receipt": {"candidate_commit": "sha-gch1-deliv"}}), g_ch_1["goal_id"]),
        )
        store_ch_out._append_event(
            conn,
            g_ch_2["goal_id"],
            "goal.challenged",
            {
                "digest": "comp-dig-r26-1",
                "base": {"sha": "sha-gch1-deliv"},
                "candidate": {"sha": "sha-gch2-fix"},
                "candidate_passed": True,
                "fixed": ["s/a/b"],
                "regressed": [],
                "still_failing": [],
            },
        )
    out_no_rem = outcomes.project_goal_outcome(store_ch_out, g_ch_1["goal_id"])
    assert out_no_rem["challenge_regressions"] == 1
    repo_out_no_rem = outcomes.project_repo_outcomes(store_ch_out, repo)
    assert repo_out_no_rem["summary"]["challenge_regressions"] == 1

    # Add corresponding `remember_events` row for the SAME `comparison_digest` -> still 1 (deduplicated!)
    learn.configure(store_ch_out, repo, profile=gen_prof, total=1.0)
    with store_ch_out._tx() as conn:
        conn.execute(
            """INSERT INTO remember_events(repo, goal_id, task_id, kind, status, revision, facts)
               VALUES (?,?,NULL,'correction','challenged',1,?)""",
            (
                str(repo.resolve()),
                g_ch_2["goal_id"],
                json.dumps(
                    {
                        "comparison_digest": "comp-dig-r26-1",
                        "base_sha": "sha-gch1-deliv",
                        "candidate_sha": "sha-gch2-fix",
                        "candidate_passed": True,
                        "fixed": 1,
                        "regressed": 0,
                        "still_failing": 0,
                    }
                ),
            ),
        )
    assert outcomes.project_goal_outcome(store_ch_out, g_ch_1["goal_id"])["challenge_regressions"] == 1

    # 16. `R27-P2-04`: Canonical verification followed by reopen/revocation projects `reopened_or_revoked=True`
    # AND preserves historical verified commit SHA challenge attribution even when `remember` is never enabled!
    store_reopen_no_rem = KapiStore(repo.parent / "r27_reopen_no_rem.db")
    g_ro = store_reopen_no_rem.create_goal(
        title="Verified then reopened without remember",
        objective="Detect reopen purely from canonical events",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
    )
    with store_reopen_no_rem._tx() as conn:
        store_reopen_no_rem._append_event(
            conn,
            g_ro["goal_id"],
            "checkpoint.promoted",
            {
                "checkpoint_id": "cp-hist-1",
                "attempt_id": "att-hist-1",
                "commit_sha": "sha-hist-verified-1",
                "metric_value": 1.0,
                "promoted": True,
                "goal_phase": "verified",
            },
        )
        store_reopen_no_rem._append_event(
            conn,
            g_ro["goal_id"],
            "goal.challenged",
            {
                "digest": "comp-dig-r27-hist",
                "base": {"sha": "sha-hist-verified-1"},
                "candidate": {"sha": "sha-hist-fix-2"},
                "candidate_passed": True,
                "fixed": ["s/a/b"],
                "regressed": [],
                "still_failing": [],
            },
        )
        # Simulate reopen back to active (and even subsequent re-verification!) with zero remember_events rows
        store_reopen_no_rem._append_event(
            conn,
            g_ro["goal_id"],
            "goal.phase_changed",
            {"phase": "active", "blocked_code": None, "blocked_message": None},
        )
        conn.execute(
            "DELETE FROM remember_events WHERE goal_id=?",
            (g_ro["goal_id"],),
        ) if outcomes._table_exists(conn, "remember_events") else None
    proj_ro_active = outcomes.project_goal_outcome(store_reopen_no_rem, g_ro["goal_id"])
    assert proj_ro_active["reopened_or_revoked"] is True
    assert proj_ro_active["challenge_regressions"] == 1
    with store_reopen_no_rem._tx() as conn:
        conn.execute(
            "UPDATE goals SET phase='verified', final_json=? WHERE goal_id=?",
            (json.dumps({"receipt": {"candidate_commit": "sha-hist-fix-2"}}), g_ro["goal_id"]),
        )
    proj_ro_reverified = outcomes.project_goal_outcome(store_reopen_no_rem, g_ro["goal_id"])
    assert proj_ro_reverified["reopened_or_revoked"] is True
    assert proj_ro_reverified["challenge_regressions"] == 1
    assert outcomes.project_repo_outcomes(store_reopen_no_rem, repo)["summary"]["reopened_count"] == 1

    # 17. `R29-P1-03`: Legacy un-suffixed auxiliary `settle` rows (pre-5.0 `note='autonomous_replan:retry'` where
    # `actual_usd=None` was settled at `reserved_usd` without `:estimated` or `:measured`) MUST be treated
    # conservatively as unmeasured (`cost_complete=False`, `savings_claim_eligible=False`, `$0.0` in
    # `learning._settled_delivery_usd_in_conn`), while Kapi 5.0 measured settlements (`:measured`) count!
    store_leg_aux = KapiStore(repo.parent / "r29_legacy_aux.db")
    g_laux = store_leg_aux.create_goal(
        title="Upgraded legacy goal with unsuffixed auxiliary settle",
        objective="Prevent unsupported savings claims after v4.2->v5.0 upgrade",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
    )
    now_laux = time.time()
    with store_leg_aux._tx() as conn:
        conn.execute(
            "UPDATE goals SET phase='verified', updated_at=?, final_json=? WHERE goal_id=?",
            (now_laux + 5.0, json.dumps({"receipt": {"candidate_commit": "sha-laux"}}), g_laux["goal_id"]),
        )
        conn.execute(
            """INSERT INTO budget_ledger(
                   entry_id, goal_id, attempt_id, utc_day, entry_type, amount_usd, provider, model, note, created_at
               ) VALUES (?,?,NULL,'2026-12-19','settle',2.50,'deepseek','deepseek-chat','autonomous_replan:retry',?)""",
            ("led-legacy-aux-1", g_laux["goal_id"], now_laux),
        )
        assert learn._settled_delivery_usd_in_conn(conn, str(repo.resolve())) == pytest.approx(0.0)
    proj_laux = outcomes.project_repo_outcomes(store_leg_aux, repo)
    assert proj_laux["summary"]["cost_complete"] is False
    assert proj_laux["summary"]["savings_claim_eligible"] is False

    # Now perform a genuine Kapi 5.0 measured auxiliary settlement on a second DB -> `:measured` provenance recorded & counted!
    store_m_aux = KapiStore(repo.parent / "r29_measured_aux.db")
    g_maux = store_m_aux.create_goal(
        title="Kapi 5.0 measured auxiliary settlement",
        objective="Record explicit :measured provenance",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    r_maux = store_m_aux.reserve_auxiliary_budget(
        goal_id=g_maux["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.50,
        note="autonomous_replan:retry",
    )
    store_m_aux.settle_auxiliary_budget(
        goal_id=g_maux["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        reserved_usd=r_maux["reserved_usd"],
        reserve_utc_day=r_maux["utc_day"],
        actual_usd=0.12,
        reservation_id=r_maux["reservation_id"],
        note="autonomous_replan:retry",
    )
    with store_m_aux._tx() as conn:
        conn.execute(
            "UPDATE goals SET phase='verified', updated_at=?, final_json=? WHERE goal_id=?",
            (now_laux + 5.0, json.dumps({"receipt": {"candidate_commit": "sha-maux"}}), g_maux["goal_id"]),
        )
        assert learn._settled_delivery_usd_in_conn(conn, str(repo.resolve())) == pytest.approx(0.12)
    proj_maux = outcomes.project_repo_outcomes(store_m_aux, repo)
    assert proj_maux["summary"]["cost_complete"] is True
    assert proj_maux["summary"]["savings_claim_eligible"] is True
    with store_m_aux._ro() as conn:
        maux_notes = [
            r[0]
            for r in conn.execute(
                "SELECT note FROM budget_ledger WHERE goal_id=? AND attempt_id IS NULL AND entry_type='settle'",
                (g_maux["goal_id"],),
            ).fetchall()
        ]
    assert maux_notes == [f"autonomous_replan:retry:res={r_maux['reservation_id']}:measured"]

    # 18 (`R30-P1-02`): Legacy pre-5.0 pending-violation spool records (omitting `actual_estimated` and `usage_source`)
    # MUST replay as unmeasured (`cost_complete=False`, `$0.0` in `_settled_delivery_usd_in_conn`) while retaining their
    # numeric budget charge (`paused_budget`), across BOTH auxiliary and worker replays!
    store_leg_spool = KapiStore(repo.parent / "r30_legacy_spool.db")
    g_lsp_aux = store_leg_spool.create_goal(
        title="Legacy auxiliary violation spool without provenance",
        objective="Retain numeric overrun charge without counting as measured delivery spend",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        total_budget_usd=0.03,
        daily_budget_usd=0.03,
    )
    res_lsp_aux = store_leg_spool.reserve_auxiliary_budget(
        goal_id=g_lsp_aux["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.02,
        note="probe",
    )
    daemon._spool_pending_violation(
        store_leg_spool,
        g_lsp_aux["goal_id"],
        {
            "kind": "auxiliary",
            "reservation_id": res_lsp_aux["reservation_id"],
            "provider": "deepseek",
            "model": "deepseek-chat",
            "reserved_usd": 0.02,
            "reserve_utc_day": res_lsp_aux["utc_day"],
            "actual_usd": 0.04,
            "note": "probe",
        },
    )
    clean_lsp_a, _ = daemon._replay_pending_violations(store_leg_spool, g_lsp_aux["goal_id"])
    assert clean_lsp_a is True
    assert store_leg_spool.get_goal(g_lsp_aux["goal_id"])["phase"] == "paused_budget"
    rec_lsp_aux = outcomes.project_goal_outcome(store_leg_spool, g_lsp_aux["goal_id"])
    assert rec_lsp_aux["settled_delivery_usd"] == pytest.approx(0.04)
    assert rec_lsp_aux["cost_complete"] is False
    assert rec_lsp_aux["savings_eligible"] is False

    g_lsp_w = store_leg_spool.create_goal(
        title="Legacy worker violation spool without provenance",
        objective="Retain numeric worker overrun charge without counting as measured delivery spend",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        total_budget_usd=0.03,
        daily_budget_usd=0.03,
    )
    t_lsp_w = store_leg_spool.add_task(g_lsp_w["goal_id"], subject="Task", description="Desc")
    a_lsp_w = store_leg_spool.reserve_attempt(
        goal_id=g_lsp_w["goal_id"],
        task_id=t_lsp_w["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.02,
    )
    store_leg_spool.mark_attempt_running(a_lsp_w["attempt_id"], a_lsp_w["lease_token"])
    daemon._spool_pending_violation(
        store_leg_spool,
        g_lsp_w["goal_id"],
        {
            "kind": "worker",
            "attempt_id": a_lsp_w["attempt_id"],
            "reason": "budget cap exceeded",
            "actual_usd": 0.05,
        },
    )
    clean_lsp_w, _ = daemon._replay_pending_violations(store_leg_spool, g_lsp_w["goal_id"])
    assert clean_lsp_w is True
    assert store_leg_spool.get_goal(g_lsp_w["goal_id"])["phase"] == "paused_budget"
    assert store_leg_spool.get_attempt(a_lsp_w["attempt_id"])["usage_source"] == "reserved"
    rec_lsp_w = outcomes.project_goal_outcome(store_leg_spool, g_lsp_w["goal_id"])
    assert rec_lsp_w["cost_complete"] is False
    assert rec_lsp_w["savings_eligible"] is False
    with store_leg_spool._ro() as conn:
        assert learn._settled_delivery_usd_in_conn(conn, str(repo.resolve())) == pytest.approx(0.0)

    # Kapi 5.0 spool record with explicit measured provenance (`actual_estimated=False`, `usage_source='reported'`) DOES count!
    store_v5_spool = KapiStore(repo.parent / "r30_v5_measured_spool.db")
    g_v5_sp = store_v5_spool.create_goal(
        title="Kapi 5.0 measured spool",
        objective="Count measured spool provenance",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        total_budget_usd=0.03,
        daily_budget_usd=0.03,
    )
    res_v5_sp = store_v5_spool.reserve_auxiliary_budget(
        goal_id=g_v5_sp["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.02,
        note="probe",
    )
    daemon._spool_pending_violation(
        store_v5_spool,
        g_v5_sp["goal_id"],
        {
            "kind": "auxiliary",
            "reservation_id": res_v5_sp["reservation_id"],
            "provider": "deepseek",
            "model": "deepseek-chat",
            "reserved_usd": 0.02,
            "reserve_utc_day": res_v5_sp["utc_day"],
            "actual_usd": 0.04,
            "actual_estimated": False,
            "usage_source": "reported",
            "note": "probe",
        },
    )
    assert daemon._replay_pending_violations(store_v5_spool, g_v5_sp["goal_id"])[0] is True
    assert outcomes.project_goal_outcome(store_v5_spool, g_v5_sp["goal_id"])["cost_complete"] is True
    with store_v5_spool._ro() as conn:
        assert learn._settled_delivery_usd_in_conn(conn, str(repo.resolve())) == pytest.approx(0.04)

    # 19 (`R30-P1-03`): Historical zero-dollar auxiliary `reserve 0.00` + `release 0.00 release:<id>` with NO `settle` row
    # (even when another reservation on the same goal settled cleanly!) MUST be marked `cost_complete=False`,
    # whereas undispatched `:pre_dispatch` releases and Kapi 5.0 `$0.00` `:res=<id>:measured` settlements stay `cost_complete=True`!
    store_hist_z = KapiStore(repo.parent / "r30_hist_zero_aux.db")
    g_hz = store_hist_z.create_goal(
        title="Historical zero-dollar auxiliary release without settle row",
        objective="Conservative incomplete cost classification for indistinguishable legacy zero release",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
    )
    r_hz_good = store_hist_z.reserve_auxiliary_budget(
        goal_id=g_hz["goal_id"],
        provider="ollama",
        model="local-qwen",
        estimated_max_usd=0.0,
        note="v5_zero_probe",
    )
    store_hist_z.settle_auxiliary_budget(
        goal_id=g_hz["goal_id"],
        provider="ollama",
        model="local-qwen",
        reserved_usd=0.0,
        reserve_utc_day=r_hz_good["utc_day"],
        actual_usd=0.0,
        reservation_id=r_hz_good["reservation_id"],
        note="v5_zero_probe",
    )
    assert outcomes.project_goal_outcome(store_hist_z, g_hz["goal_id"])["cost_complete"] is True

    # Undispatched `:pre_dispatch` TTL release -> still `cost_complete=True`
    r_hz_predisp = store_hist_z.reserve_auxiliary_budget(
        goal_id=g_hz["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.05,
        note="autonomous_replan:predisp",
        require_dispatch_mark=True,
    )
    assert r_hz_predisp["reservation_id"]
    assert store_hist_z.reclaim_expired_auxiliary_reservations(g_hz["goal_id"], ttl_sec=0.0) == 1
    assert outcomes.project_goal_outcome(store_hist_z, g_hz["goal_id"])["cost_complete"] is True

    # Now inject historical pre-5.0 `reserve 0.00` + `release 0.00 release:<id>` with NO `settle` row -> `cost_complete=False`!
    with store_hist_z._tx() as conn:
        conn.execute(
            """INSERT INTO budget_ledger(
                   entry_id, goal_id, attempt_id, utc_day, entry_type, amount_usd, provider, model, note, created_at
               ) VALUES (?,?,NULL,'2026-12-19','reserve',0.0,'ollama','local-qwen','probe',?)""",
            ("led-hist-z0", g_hz["goal_id"], now_laux),
        )
        conn.execute(
            """INSERT INTO budget_ledger(
                   entry_id, goal_id, attempt_id, utc_day, entry_type, amount_usd, provider, model, note, created_at
               ) VALUES (?,?,NULL,'2026-12-19','release',0.0,'ollama','local-qwen','release:led-hist-z0',?)""",
            ("led-hist-z0-rel", g_hz["goal_id"], now_laux + 1.0),
        )
    rec_hz = outcomes.project_goal_outcome(store_hist_z, g_hz["goal_id"])
    assert rec_hz["cost_complete"] is False
    assert rec_hz["savings_eligible"] is False

    # 20 (`R31-P1-03`): Migrated historical worker `attempts` rows with `usage_source IS NULL` (or `''`) MUST be
    # excluded from `learning._settled_delivery_usd_in_conn` and mark `cost_complete=False`!
    store_mig_w = KapiStore(repo.parent / "r31_migrated_null_worker.db")
    g_mw = store_mig_w.create_goal(
        title="Migrated historical worker attempt without usage_source",
        objective="Exclude unverified NULL usage_source from measured delivery spend",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        total_budget_usd=20.0,
        daily_budget_usd=20.0,
    )
    t_mw = store_mig_w.add_task(g_mw["goal_id"], subject="Task", description="Desc")
    a_mw = store_mig_w.reserve_attempt(
        goal_id=g_mw["goal_id"],
        task_id=t_mw["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=10.0,
    )
    store_mig_w.mark_attempt_running(a_mw["attempt_id"], a_mw["lease_token"])
    store_mig_w.fail_attempt(attempt_id=a_mw["attempt_id"], reason="timed_out", actual_usd=10.0, timed_out=True)
    with store_mig_w._tx() as conn:
        # Simulate pre-migration row where `ALTER TABLE attempts ADD COLUMN usage_source TEXT` left `NULL`!
        conn.execute("UPDATE attempts SET usage_source=NULL WHERE attempt_id=?", (a_mw["attempt_id"],))
        assert learn._settled_delivery_usd_in_conn(conn, str(repo.resolve())) == pytest.approx(0.0)
    rec_mw = outcomes.project_goal_outcome(store_mig_w, g_mw["goal_id"])
    assert rec_mw["settled_delivery_usd"] == pytest.approx(10.0)
    assert rec_mw["cost_complete"] is False
    assert rec_mw["savings_eligible"] is False

    # 21 (`R31-P1-04`): Late provider extraction invoice arriving AFTER manual reconciliation at `$0.00` MUST preserve
    # the measured `$0.20` charge as an authoritative lower bound and reopen reconciliation!
    from kapi.v3 import experience as exp_mod

    store_late_ext = KapiStore(repo.parent / "r31_late_ext.db")
    learn.configure(store_late_ext, repo, profile=gen_prof, total=2.0)
    with store_late_ext._tx() as conn:
        exp_mod.ensure_tables(conn)
        conn.execute(
            """INSERT INTO learn_extractions(
                   project, extraction_id, source_id, status, reserved_usd, actual_usd, created, expires, known_usd
               ) VALUES (?,?,?,'running',0.10,NULL,?,?,NULL)""",
            (str(repo.resolve()), "ext-r31-late", "src-r31", now_laux - 300.0, now_laux - 180.0),
        )
    # Manual reconciliation at $0 after lease expiry
    learn.reconcile(store_late_ext, repo, "ext-r31-late", 0.0)
    assert learn.status(store_late_ext, repo)["used_usd"] == pytest.approx(0.0)
    assert learn.status(store_late_ext, repo)["unresolved_reservations"] == []

    # Late provider response arrives charging $0.20!
    with store_late_ext._tx() as conn:
        exp_mod._settle_or_reopen_extraction_in_conn(
            conn,
            repo_root=str(repo.resolve()),
            ext_id="ext-r31-late",
            measured_cost=0.20,
            status_if_unsettled="over_budget",
        )
        led_late = learn._ledger_totals_in_conn(conn, str(repo.resolve()), time.time())
        assert led_late["total_used"] == pytest.approx(0.20)
        assert led_late["reconciliation_required"] is True
    st_late = learn.status(store_late_ext, repo)
    assert st_late["used_usd"] == pytest.approx(0.20)
    assert len(st_late["unresolved_reservations"]) == 1
    assert st_late["unresolved_reservations"][0]["known_lower_bound_usd"] == pytest.approx(0.20)
    assert outcomes.project_repo_outcomes(store_late_ext, repo)["summary"]["cost_complete"] is False
    with pytest.raises(ValueError, match="reconciled_below_known_lower_bound"):
        learn.reconcile(store_late_ext, repo, "ext-r31-late", 0.10)
    learn.reconcile(store_late_ext, repo, "ext-r31-late", 0.20)
    assert learn.status(store_late_ext, repo)["unresolved_reservations"] == []
    assert learn.status(store_late_ext, repo)["used_usd"] == pytest.approx(0.20)

    # 22 (`SB-R31-P1-02`): Legacy SQLite snapshot lacking `budget_ledger` table projects cleanly without `UnboundLocalError`!
    min_db_path = repo.parent / "r31_no_budget_ledger.sqlite"
    store_no_bl = KapiStore(min_db_path)
    g_nobl = store_no_bl.create_goal(
        title="No budget_ledger snapshot",
        objective="Project cleanly when budget_ledger table is absent",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
    )
    with store_no_bl._tx() as conn:
        conn.execute("DROP TABLE budget_ledger")
    min_proj = outcomes.project_goal_outcome(store_no_bl, g_nobl["goal_id"])
    assert min_proj["cost_complete"] is True

    # 23 (`R32-P1-03`): Snapshot lacking `budget_ledger` that contains a paid worker attempt (`actual_usd=1.25`,
    # `usage_source='reported'`) MUST reconstruct the $1.25 attempt spend floor AND mark `cost_complete=False`,
    # `effective_cost_usd=None`, `savings_eligible=False`, and `savings_claim_eligible=False`!
    paid_nobl_path = repo.parent / "r32_paid_no_budget_ledger.sqlite"
    store_paid_nobl = KapiStore(paid_nobl_path)
    g_pnobl = store_paid_nobl.create_goal(
        title="Paid delivery with missing budget_ledger",
        objective="Never convert paid delivery into $0 cost reduction when budget_ledger is missing",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    t_pnobl = store_paid_nobl.add_task(g_pnobl["goal_id"], subject="Fix recovery", description="Persist receipt")
    a_pnobl = store_paid_nobl.reserve_attempt(
        goal_id=g_pnobl["goal_id"],
        task_id=t_pnobl["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=1.50,
    )
    store_paid_nobl.mark_attempt_running(a_pnobl["attempt_id"], a_pnobl["lease_token"])
    store_paid_nobl.record_attempt_committed(
        attempt_id=a_pnobl["attempt_id"],
        lease_token=a_pnobl["lease_token"],
        candidate_commit="a" * 40,
        artifact_hash="h-pnobl",
        actual_usd=1.25,
    )
    with store_paid_nobl._tx() as conn:
        conn.execute("UPDATE tasks SET status='verified' WHERE task_id=?", (t_pnobl["task_id"],))
        conn.execute("UPDATE attempts SET status='verified' WHERE attempt_id=?", (a_pnobl["attempt_id"],))
        conn.execute(
            "UPDATE goals SET phase='verified', updated_at=?, final_json=? WHERE goal_id=?",
            (now_laux + 10.0, json.dumps({"receipt": {"candidate_commit": "a" * 40}}), g_pnobl["goal_id"]),
        )
        conn.execute("DROP TABLE budget_ledger")
    rec_pnobl = outcomes.project_goal_outcome(store_paid_nobl, g_pnobl["goal_id"])
    assert rec_pnobl["settled_delivery_usd"] == pytest.approx(1.25)
    assert rec_pnobl["cost_complete"] is False
    assert rec_pnobl["effective_cost_usd"] is None
    assert rec_pnobl["savings_eligible"] is False
    assert outcomes.project_repo_outcomes(store_paid_nobl, repo)["summary"]["savings_claim_eligible"] is False

    # `R33-P1-03`: Reopening `KapiStore(paid_nobl_path)` (which auto-executes `CREATE TABLE IF NOT EXISTS budget_ledger`
    # and recreates an empty `budget_ledger` table!) MUST STILL preserve the $1.25 known attempt spend AND keep
    # `cost_complete=False`, `effective_cost_usd=None`, `savings_eligible=False`, and `savings_claim_eligible=False`!
    reopened_paid_nobl = KapiStore(paid_nobl_path)
    rec_reopened = outcomes.project_goal_outcome(reopened_paid_nobl, g_pnobl["goal_id"])
    assert rec_reopened["settled_delivery_usd"] == pytest.approx(1.25)
    assert rec_reopened["cost_complete"] is False
    assert rec_reopened["effective_cost_usd"] is None
    assert rec_reopened["savings_eligible"] is False
    assert outcomes.project_repo_outcomes(reopened_paid_nobl, repo)["summary"]["savings_claim_eligible"] is False

    # 24 (`R34-P1-03`): Persisted `evidence_review_json` whose own `evidence_review:{attempt_id}` auxiliary settlement is
    # missing MUST NOT be masked by an unrelated measured auxiliary settlement (e.g. a $0.20 `autonomous_replan`)!
    er_partial_path = repo.parent / "r34_er_partial_ledger.sqlite"
    store_erp = KapiStore(er_partial_path)
    g_erp = store_erp.create_goal(
        title="Paid delivery with missing evidence_review settlement",
        objective="Require attempt-specific measured evidence_review ledger triad",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    t_erp = store_erp.add_task(g_erp["goal_id"], subject="Fix recovery", description="Persist receipt")
    a_erp = store_erp.reserve_attempt(
        goal_id=g_erp["goal_id"],
        task_id=t_erp["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=1.50,
    )
    store_erp.mark_attempt_running(a_erp["attempt_id"], a_erp["lease_token"])
    store_erp.record_attempt_committed(
        attempt_id=a_erp["attempt_id"],
        lease_token=a_erp["lease_token"],
        candidate_commit="b" * 40,
        artifact_hash="h-erp",
        actual_usd=1.25,
    )
    aux_rep = store_erp.reserve_auxiliary_budget(
        goal_id=g_erp["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.30,
        note="autonomous_replan",
    )
    store_erp.settle_auxiliary_budget(
        goal_id=g_erp["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        reserved_usd=aux_rep["reserved_usd"],
        reserve_utc_day=aux_rep["utc_day"],
        actual_usd=0.20,
        reservation_id=aux_rep["reservation_id"],
        note="autonomous_replan",
        usage_source="reported",
    )
    with store_erp._tx() as conn:
        conn.execute(
            "UPDATE attempts SET status='verified', evidence_review_json=? WHERE attempt_id=?",
            (json.dumps({"status": "approve", "candidate_commit": "b" * 40}), a_erp["attempt_id"]),
        )
        conn.execute("UPDATE tasks SET status='verified' WHERE task_id=?", (t_erp["task_id"],))
        conn.execute(
            "UPDATE goals SET phase='verified', updated_at=?, final_json=? WHERE goal_id=?",
            (now_laux + 20.0, json.dumps({"receipt": {"candidate_commit": "b" * 40}}), g_erp["goal_id"]),
        )
    rec_erp_missing = outcomes.project_goal_outcome(store_erp, g_erp["goal_id"])
    assert rec_erp_missing["settled_delivery_usd"] == pytest.approx(1.45)
    assert rec_erp_missing["cost_complete"] is False
    assert rec_erp_missing["effective_cost_usd"] is None
    assert rec_erp_missing["savings_eligible"] is False

    # Mismatched reservation ownership (`reserve.note='autonomous_replan'` paired with `evidence_review:{attempt_id}` settle)
    # MUST ALSO fail `cost_complete` (`R35-P1-03`)!
    with store_erp._tx() as conn:
        er_note = f"evidence_review:{a_erp['attempt_id']}"
        conn.execute(
            "UPDATE budget_ledger SET note=? WHERE goal_id=? AND entry_type='settle' AND note LIKE 'autonomous_replan:%'",
            (f"{er_note}:res={aux_rep['reservation_id']}:measured", g_erp["goal_id"]),
        )
    rec_erp_mismatched_owner = outcomes.project_goal_outcome(store_erp, g_erp["goal_id"])
    assert rec_erp_mismatched_owner["cost_complete"] is False
    assert rec_erp_mismatched_owner["savings_eligible"] is False
    with store_erp._tx() as conn:
        conn.execute(
            "UPDATE budget_ledger SET note=? WHERE goal_id=? AND entry_type='settle' AND note LIKE ?",
            (
                f"autonomous_replan:res={aux_rep['reservation_id']}:measured",
                g_erp["goal_id"],
                f"{er_note}:res={aux_rep['reservation_id']}:%",
            ),
        )

    # Recording the matching measured `evidence_review:{attempt_id}` reserve/release/settle triad restores `cost_complete=True`!
    with store_erp._tx() as conn:
        er_note = f"evidence_review:{a_erp['attempt_id']}"
        conn.execute(
            "INSERT INTO budget_ledger VALUES (?,?,NULL,'2026-12-20','reserve',0.10,'qwen','qwen',?,?)",
            ("led-er-res", g_erp["goal_id"], er_note, now_laux + 15.0),
        )
        conn.execute(
            "INSERT INTO budget_ledger VALUES (?,?,NULL,'2026-12-20','release',-0.10,'qwen','qwen','release:led-er-res',?)",
            ("led-er-rel", g_erp["goal_id"], now_laux + 16.0),
        )
        conn.execute(
            "INSERT INTO budget_ledger VALUES (?,?,NULL,'2026-12-20','settle',0.05,'qwen','qwen',?,?)",
            ("led-er-set", g_erp["goal_id"], f"{er_note}:res=led-er-res:measured", now_laux + 16.0),
        )
    rec_erp_ok = outcomes.project_goal_outcome(store_erp, g_erp["goal_id"])
    assert rec_erp_ok["settled_delivery_usd"] == pytest.approx(1.50)
    assert rec_erp_ok["cost_complete"] is True
    assert rec_erp_ok["savings_eligible"] is True

    # 25 (`R35-P1-04` & `R36-P1-04`): Case-insensitive, tab/newline, whitespace-only, and Unicode whitespace
    # (`" RESERVED "`, `"\tRESERVED\n"`, `"\t"`, `"\u00a0reserved\u00a0"`, `"\u3000"`) provenance on `attempts.usage_source`
    # MUST mark `cost_complete=False` / `savings_eligible=False` and be excluded from `_settled_delivery_usd_in_conn`!
    for bad_ws_usrc in (" RESERVED ", "\tRESERVED\n", "\t", "\u00a0reserved\u00a0", "\u3000"):
        with store_erp._tx() as conn:
            conn.execute("UPDATE attempts SET usage_source=? WHERE attempt_id=?", (bad_ws_usrc, a_erp["attempt_id"]))
        rec_erp_ws = outcomes.project_goal_outcome(store_erp, g_erp["goal_id"])
        assert rec_erp_ws["cost_complete"] is False, repr(bad_ws_usrc)
        assert rec_erp_ws["effective_cost_usd"] is None, repr(bad_ws_usrc)
        assert rec_erp_ws["savings_eligible"] is False, repr(bad_ws_usrc)
        with store_erp._ro() as conn:
            # Only the measured $0.20 replan + $0.05 review count ($0.25); the $1.25 worker attempt is excluded!
            assert learn._settled_delivery_usd_in_conn(conn, str(repo.resolve())) == pytest.approx(0.25), repr(bad_ws_usrc)

    # 26 (`R36-P1-03` write-side store tests): Direct `store.settle_auxiliary_budget` calls holding a valid live
    # verification lease against an `autonomous_replan` reservation MUST reject BOTH `evidence_review_record`
    # (without polluting `settle.note` with `evidence_review:...`) AND standalone `oracle_receipt_record`!
    store_wown = KapiStore(repo.parent / "r36_write_ownership.sqlite")
    g_wown = store_wown.create_goal(
        title="Verify auxiliary reservation write-side ownership",
        objective="Reject cross-operation review tags and oracle receipt writes",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=gen_prof.name,
        verifier_profile=ver_prof.name,
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    t_wown = store_wown.add_task(g_wown["goal_id"], subject="Fix recovery", description="Persist receipt")
    a_wown = store_wown.reserve_attempt(
        goal_id=g_wown["goal_id"],
        task_id=t_wown["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.20,
    )
    store_wown.mark_attempt_running(a_wown["attempt_id"], a_wown["lease_token"])
    store_wown.record_attempt_committed(
        attempt_id=a_wown["attempt_id"],
        lease_token=a_wown["lease_token"],
        candidate_commit="c" * 40,
        artifact_hash="h-wown",
        actual_usd=0.10,
    )
    vtok_wown = store_wown.claim_attempt_for_verification(a_wown["attempt_id"])
    # Case A: Mismatched `evidence_review_record` + caller-supplied `note="evidence_review:<aid>"` on `autonomous_replan` reservation
    res_rep_a = store_wown.reserve_auxiliary_budget(
        goal_id=g_wown["goal_id"],
        provider="qwen",
        model="qwen",
        estimated_max_usd=0.05,
        note="autonomous_replan",
    )
    ok_er_mismatch = store_wown.settle_auxiliary_budget(
        goal_id=g_wown["goal_id"],
        provider="qwen",
        model="qwen",
        reserved_usd=res_rep_a["reserved_usd"],
        reserve_utc_day=res_rep_a["utc_day"],
        actual_usd=0.02,
        reservation_id=res_rep_a["reservation_id"],
        note=f"evidence_review:{a_wown['attempt_id']}",
        evidence_review_record=(a_wown["attempt_id"], {"status": "approve", "candidate_commit": "c" * 40}),
        verify_attempt=(a_wown["attempt_id"], vtok_wown),
        usage_source="reported",
    )
    assert ok_er_mismatch is False
    assert store_wown.get_attempt(a_wown["attempt_id"])["evidence_review"] is None
    with store_wown._ro() as conn:
        set_note_a = conn.execute(
            "SELECT note FROM budget_ledger WHERE goal_id=? AND entry_type='settle' AND note LIKE ?",
            (g_wown["goal_id"], f"%res={res_rep_a['reservation_id']}%"),
        ).fetchone()["note"]
    assert set_note_a == f"autonomous_replan:res={res_rep_a['reservation_id']}:measured"
    assert "evidence_review:" not in set_note_a

    # Case B: Standalone `oracle_receipt_record` (without `evidence_review_record`) on `autonomous_replan` reservation
    res_rep_b = store_wown.reserve_auxiliary_budget(
        goal_id=g_wown["goal_id"],
        provider="qwen",
        model="qwen",
        estimated_max_usd=0.05,
        note="autonomous_replan",
    )
    ok_or_mismatch = store_wown.settle_auxiliary_budget(
        goal_id=g_wown["goal_id"],
        provider="qwen",
        model="qwen",
        reserved_usd=res_rep_b["reserved_usd"],
        reserve_utc_day=res_rep_b["utc_day"],
        actual_usd=0.02,
        reservation_id=res_rep_b["reservation_id"],
        note="autonomous_replan",
        oracle_receipt_record=(a_wown["attempt_id"], {"passed": True, "version": 2, "checks": []}),
        verify_attempt=(a_wown["attempt_id"], vtok_wown),
        usage_source="reported",
    )
    assert ok_or_mismatch is False
    assert store_wown.get_attempt(a_wown["attempt_id"])["oracle_receipt"] is None

    # 27 (`R37-P1-03`): Full Unicode `str.isspace()` parity (`\tRESERVED\n`, `\u2003reserved\u2003`, `\u202f`, `\u3000`)
    # in SQLite `remember_task` & `remember_goal_closed` triggers (both fresh DBs and upgraded DBs migrated by
    # `remember.install(conn)`) AND `experience.audit_experiences`!
    from kapi.v3 import experience as _exp_r37, remember as _rem_r37

    unicode_ws_cases = ("\tRESERVED\n", "\u2003reserved\u2003", "\u202f", "\u3000")

    def _assert_trigger_cost_unknown_and_audit(st: KapiStore, tag: str) -> None:
        for idx_u, raw_usrc in enumerate(unicode_ws_cases):
            g_u = st.create_goal(
                title=f"Unicode ws {tag}-{idx_u}",
                objective="Verify remember triggers & audit_experiences Unicode whitespace parity",
                repo_root=str(repo.resolve()),
                oracle_cmd="python3 judge.py",
                generator_profile=gen_prof.name,
                verifier_profile=ver_prof.name,
                total_budget_usd=5.0,
                daily_budget_usd=5.0,
            )
            t_u = st.add_task(g_u["goal_id"], subject="Fix recovery", description="Persist receipt")
            a_u = st.reserve_attempt(
                goal_id=g_u["goal_id"],
                task_id=t_u["task_id"],
                provider="deepseek",
                model="deepseek-chat",
                estimated_max_usd=0.20,
            )
            st.mark_attempt_running(a_u["attempt_id"], a_u["lease_token"])
            st.record_attempt_committed(
                attempt_id=a_u["attempt_id"],
                lease_token=a_u["lease_token"],
                candidate_commit="d" * 40,
                artifact_hash=f"h-{tag}-{idx_u}",
                actual_usd=0.10,
            )
            vtok_u = st.claim_attempt_for_verification(a_u["attempt_id"])
            assert vtok_u
            # Simulate legacy/external row containing arbitrary Unicode whitespace around `'reserved'` or blank
            # BEFORE updating task / closing goal so BOTH `remember_task` and `remember_goal_closed` fire on it!
            with st._tx() as conn:
                conn.execute(
                    "UPDATE attempts SET status='verified', usage_source=? WHERE attempt_id=?",
                    (raw_usrc, a_u["attempt_id"]),
                )
                conn.execute(
                    "UPDATE tasks SET status='verified' WHERE task_id=?",
                    (t_u["task_id"],),
                )
            g_cur = st.get_goal(g_u["goal_id"])
            st.update_goal_phase(
                g_u["goal_id"],
                expected_revision=g_cur["revision"],
                phase="aborted",
                blocked_code="cancelled",
                blocked_message="unicode ws trigger check",
            )
            with st._ro() as conn:
                ev_rows = conn.execute(
                    "SELECT kind, facts FROM remember_events WHERE goal_id=? AND kind IN ('task', 'goal') ORDER BY rowid ASC",
                    (g_u["goal_id"],),
                ).fetchall()
            assert len(ev_rows) >= 2, (tag, repr(raw_usrc))
            tc_payloads = [json.loads(r["facts"]) for r in ev_rows if r["kind"] == "task"]
            gc_payloads = [json.loads(r["facts"]) for r in ev_rows if r["kind"] == "goal"]
            assert tc_payloads[-1]["cost_unknown"] == 1, (tag, "task", repr(raw_usrc), tc_payloads[-1])
            assert gc_payloads[-1]["cost_unknown"] == 1, (tag, "goal", repr(raw_usrc), gc_payloads[-1])

            # Also verify `experience.audit_experiences` reconciles orphaned `'matched'` observation to `'uncertain'`
            # with `cost_usd IS NULL` (never `'loaded'` or billed as measured)!
            with st._tx() as conn:
                _exp_r37.ensure_tables(conn)
                conn.execute(
                    """INSERT INTO learn_experience_uses(
                         project, dispatch, experience_id, role, goal_id, task_id,
                         config, prompt_sha, phase, observably_used, outcome, cost_usd, created
                       ) VALUES (?,?,?,?,?,?,?,?, 'matched', 0, 'unknown', NULL, ?)""",
                    (
                        str(repo.resolve()),
                        a_u["attempt_id"],
                        "exp-r37-dummy",
                        "worker",
                        g_u["goal_id"],
                        t_u["task_id"],
                        "cfg-r37",
                        "sha-r37",
                        time.time(),
                    ),
                )
                _exp_r37.audit_experiences(conn, str(repo.resolve()))
                u_row = conn.execute(
                    "SELECT phase, cost_usd FROM learn_experience_uses WHERE project=? AND dispatch=?",
                    (str(repo.resolve()), a_u["attempt_id"]),
                ).fetchone()
            assert u_row["phase"] == "uncertain", (tag, repr(raw_usrc), dict(u_row))
            assert u_row["cost_usd"] is None, (tag, repr(raw_usrc), dict(u_row))

    # (a) Fresh DB
    db_r37_fresh = repo.parent / "r37_triggers_fresh.sqlite"
    store_r37_fresh = KapiStore(db_r37_fresh)
    _rem_r37.configure(store_r37_fresh, str(repo.resolve()), True)
    _assert_trigger_cost_unknown_and_audit(store_r37_fresh, "fresh")

    # (b) Upgraded DB: downgrade `remember_task` and `remember_goal_closed` to legacy pre-R37 trigger SQL,
    # run `remember.install(conn)` (plus reopen `KapiStore` & repeat `install` to assert idempotency), and verify migration!
    db_r37_upg = repo.parent / "r37_triggers_upgraded.sqlite"
    store_r37_upg = KapiStore(db_r37_upg)
    _rem_r37.configure(store_r37_upg, str(repo.resolve()), True)
    legacy_task_sql = _rem_r37._REMEMBER_TASK_TRIGGER_SQL.replace(
        f"LOWER(TRIM(COALESCE(usage_source,''),{_rem_r37._SQL_WS_LITERAL})) IN ('','reserved')",
        "usage_source='reserved'",
    )
    legacy_goal_sql = _rem_r37._REMEMBER_GOAL_CLOSED_TRIGGER_SQL.replace(
        f"LOWER(TRIM(COALESCE(usage_source,''),{_rem_r37._SQL_WS_LITERAL})) IN ('','reserved')",
        "usage_source='reserved'",
    )
    assert legacy_task_sql != _rem_r37._REMEMBER_TASK_TRIGGER_SQL
    assert legacy_goal_sql != _rem_r37._REMEMBER_GOAL_CLOSED_TRIGGER_SQL
    with store_r37_upg._tx() as conn:
        conn.execute("DROP TRIGGER IF EXISTS remember_task")
        conn.execute(legacy_task_sql)
        conn.execute("DROP TRIGGER IF EXISTS remember_goal_closed")
        conn.execute(legacy_goal_sql)
        _rem_r37.install(conn)
        sql_after_first = {
            r["name"]: r["sql"]
            for r in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN ('remember_task', 'remember_goal_closed')"
            ).fetchall()
        }
        # Repeat `install(conn)` MUST be idempotent and preserve trigger SQL identically!
        _rem_r37.install(conn)
        sql_after_second = {
            r["name"]: r["sql"]
            for r in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN ('remember_task', 'remember_goal_closed')"
            ).fetchall()
        }
    assert sql_after_first == sql_after_second
    assert "TRIM(COALESCE(usage_source,'')," in sql_after_first["remember_task"]
    assert "TRIM(COALESCE(usage_source,'')," in sql_after_first["remember_goal_closed"]
    store_r37_upg_reopened = KapiStore(db_r37_upg)
    _assert_trigger_cost_unknown_and_audit(store_r37_upg_reopened, "upgraded")

    # 28 (`R37-P1-04`): Write-to-projection provenance via real `KapiStore.fail_attempt` (without raw SQL updates):
    # (1) `fail_attempt(..., actual_usd=None, usage_source="reported")` on a running $0.20 reservation MUST persist
    #     `usage_source == 'reserved'` (never `'reported'`), mark `cost_complete=False` / `savings_eligible=False`,
    #     and be excluded from `learn._settled_delivery_usd_in_conn`!
    # (2) `fail_attempt(..., actual_usd=0.10, usage_source="\u3000")` MUST persist `usage_source == 'reserved'`,
    #     mark `cost_complete=False` / `savings_eligible=False`, and be excluded from `learn._settled_delivery_usd_in_conn`!
    for case_idx, (fa_actual, fa_usrc, exp_actual) in enumerate(
        (
            (None, "reported", 0.20),
            (0.10, "\u3000", 0.10),
        )
    ):
        proj_root_fa = repo.parent / f"r37_fa_proj_{case_idx}"
        proj_root_fa.mkdir(exist_ok=True)
        store_fa = KapiStore(repo.parent / f"r37_fail_attempt_{case_idx}.sqlite")
        g_fa = store_fa.create_goal(
            title=f"Fail attempt provenance {case_idx}",
            objective="Verify fail_attempt never tags reservation fallback or blank usage_source as reported",
            repo_root=str(proj_root_fa.resolve()),
            oracle_cmd="python3 judge.py",
            generator_profile=gen_prof.name,
            verifier_profile=ver_prof.name,
            total_budget_usd=5.0,
            daily_budget_usd=5.0,
        )
        t_fa = store_fa.add_task(g_fa["goal_id"], subject="Fix recovery", description="Persist receipt")
        a_fa = store_fa.reserve_attempt(
            goal_id=g_fa["goal_id"],
            task_id=t_fa["task_id"],
            provider="deepseek",
            model="deepseek-chat",
            estimated_max_usd=0.20,
        )
        store_fa.mark_attempt_running(a_fa["attempt_id"], a_fa["lease_token"])
        persisted_fa = store_fa.fail_attempt(
            attempt_id=a_fa["attempt_id"],
            reason="simulated worker failure",
            actual_usd=fa_actual,
            usage_source=fa_usrc,
        )
        assert persisted_fa["status"] == "failed"
        assert persisted_fa["actual_usd"] == pytest.approx(exp_actual)
        assert persisted_fa["usage_source"] == "reserved", (case_idx, persisted_fa)
        proj_fa = outcomes.project_goal_outcome(store_fa, g_fa["goal_id"])
        assert proj_fa["cost_complete"] is False, (case_idx, proj_fa)
        assert proj_fa["effective_cost_usd"] is None, (case_idx, proj_fa)
        assert proj_fa["savings_eligible"] is False, (case_idx, proj_fa)
        with store_fa._ro() as conn:
            assert learn._settled_delivery_usd_in_conn(conn, str(proj_root_fa.resolve())) == pytest.approx(0.0)

    # 29 (`R38-P1-01`): `record_attempt_usage(..., actual_usd=0.20, usage_source="reserved")` followed by
    # `fail_attempt(..., actual_usd=0.20)` (omitting `usage_source`) OR `record_attempt_committed(..., actual_usd=0.20, allow_expired_recovery=True)`
    # MUST preserve `usage_source == 'reserved'`, `cost_complete=False`, `savings_eligible=False`, and `$0.00` settled delivery spend!
    for mode_r38 in ("fail_attempt", "expired_commit_recovery"):
        proj_r38 = repo.parent / f"r38_reserved_Sticky_{mode_r38}"
        proj_r38.mkdir(exist_ok=True)
        store_r38 = KapiStore(repo.parent / f"r38_reserved_sticky_{mode_r38}.sqlite")
        g_r38 = store_r38.create_goal(
            title=f"Sticky reserved provenance ({mode_r38})",
            objective="Never promote persisted reserved usage_source to reported when usage_source is omitted",
            repo_root=str(proj_r38.resolve()),
            oracle_cmd="python3 judge.py",
            generator_profile=gen_prof.name,
            verifier_profile=ver_prof.name,
            total_budget_usd=5.0,
            daily_budget_usd=5.0,
        )
        t_r38 = store_r38.add_task(g_r38["goal_id"], subject="Fix recovery", description="Persist receipt")
        a_r38 = store_r38.reserve_attempt(
            goal_id=g_r38["goal_id"],
            task_id=t_r38["task_id"],
            provider="deepseek",
            model="deepseek-chat",
            estimated_max_usd=0.20,
        )
        store_r38.mark_attempt_running(a_r38["attempt_id"], a_r38["lease_token"])
        store_r38.record_attempt_usage(
            a_r38["attempt_id"],
            actual_usd=0.20,
            usage_source="reserved",
            input_tokens=1,
            output_tokens=1,
        )
        if mode_r38 == "fail_attempt":
            done_r38 = store_r38.fail_attempt(
                attempt_id=a_r38["attempt_id"],
                reason="scope_check_failed",
                actual_usd=0.20,
            )
            assert done_r38["status"] == "failed"
        else:
            done_r38 = store_r38.record_attempt_committed(
                attempt_id=a_r38["attempt_id"],
                lease_token=a_r38["lease_token"],
                candidate_commit="e" * 40,
                artifact_hash="h-r38-rec",
                actual_usd=0.20,
                allow_expired_recovery=True,
            )
            assert done_r38["status"] == "committed"
            with store_r38._tx() as conn:
                conn.execute("UPDATE attempts SET status='verified' WHERE attempt_id=?", (a_r38["attempt_id"],))
        persisted_r38 = store_r38.get_attempt(a_r38["attempt_id"])
        assert persisted_r38["usage_source"] == "reserved", (mode_r38, persisted_r38)
        proj_out_r38 = outcomes.project_goal_outcome(store_r38, g_r38["goal_id"])
        assert proj_out_r38["cost_complete"] is False, (mode_r38, proj_out_r38)
        assert proj_out_r38["effective_cost_usd"] is None, (mode_r38, proj_out_r38)
        assert proj_out_r38["savings_eligible"] is False, (mode_r38, proj_out_r38)
        with store_r38._ro() as conn:
            assert learn._settled_delivery_usd_in_conn(conn, str(proj_r38.resolve())) == pytest.approx(0.0)


def test_round70_learn_outcomes_cli_never_creates_or_migrates_sqlite_db(tmp_path: Path) -> None:
    """Verify `R70-P1-05`: `kapi learn outcomes` opens SQLite strictly read-only (`?mode=ro`, `query_only=ON`),
    never creating missing database files, never creating tables on empty databases, and never bumping `user_version`.
    """
    import json
    import sqlite3
    import subprocess
    import sys

    proj_dir = tmp_path / "ro_proj"
    proj_dir.mkdir()
    missing_db = tmp_path / "missing_report.db"
    res_missing = subprocess.run(
        [sys.executable, "-m", "kapi.cli", "learn", "--db", str(missing_db), "outcomes", "--repo", str(proj_dir)],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert not missing_db.exists()
    assert json.loads(res_missing.stdout)["goals"] == []

    empty_db = tmp_path / "empty_report.db"
    conn = sqlite3.connect(str(empty_db))
    conn.execute("PRAGMA user_version = 0")
    conn.close()
    empty_db.chmod(0o444)
    try:
        res_empty = subprocess.run(
            [sys.executable, "-m", "kapi.cli", "learn", "--db", str(empty_db), "outcomes", "--repo", str(proj_dir)],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        assert json.loads(res_empty.stdout)["goals"] == []
        conn_ro = sqlite3.connect(f"file:{empty_db}?mode=ro", uri=True)
        try:
            tables = [r[0] for r in conn_ro.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            uv = conn_ro.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn_ro.close()
        assert tables == [] and uv == 0
    finally:
        empty_db.chmod(0o644)

    # `R71-P1-06`: `file:` SQLite URI without `mode=ro` (or with `mode=rwc`) MUST never create missing files
    # and MUST rewrite existing URIs to `mode=ro`!
    uri_missing = tmp_path / "uri_missing_r71.sqlite"
    res_uri_missing = subprocess.run(
        [sys.executable, "-m", "kapi.cli", "learn", "--db", f"file:{uri_missing}", "outcomes", "--repo", str(proj_dir)],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert not uri_missing.exists()
    assert json.loads(res_uri_missing.stdout)["goals"] == []

    seen_uris: list[str] = []
    orig_connect = sqlite3.connect

    def _spy_connect(target, *a, **kw):
        seen_uris.append(str(target))
        return orig_connect(target, *a, **kw)

    sqlite3.connect = _spy_connect
    try:
        out_ro_uri = outcomes.project_repo_outcomes_readonly(f"file:{empty_db}?mode=rwc", proj_dir)
    finally:
        sqlite3.connect = orig_connect
    assert out_ro_uri["goals"] == []
    assert seen_uris and "mode=ro" in seen_uris[0] and "mode=rwc" not in seen_uris[0], seen_uris


from test_v4_store import chain as _v4_chain, clock as _v4_clock


def test_round71_late_parent_settlement_approval_not_double_counted_on_child(_v4_chain, _v4_clock) -> None:
    """Verify `R71-P1-05`: when a reclaimed parent auxiliary reservation settles late with `budget_violation=True`,
    the parent owns the `$7` settlement while the child receives the `budget_increase` approval; `project_repo_outcomes`
    MUST report `$7.0` total delivery spend (never double-counting `$14.0` across parent + child!).
    """
    from test_v3_continuity import _aux, _settle
    from test_v3_delivery import tick
    from test_v4_store import _deliver, _phase, _prepare

    store, gid, _ = _v4_chain
    repo_root = store.get_goal(gid)["repo_root"]
    res = _aux(store, gid, 2)
    _v4_clock[0] += 3600
    assert store.reclaim_expired_auxiliary_reservations(gid) == 1
    _phase(store, gid, "paused")
    child = store.create_goal(**_prepare(store, gid))
    tip = child["goal_id"]
    _deliver(store, tip, child["contract"]["scenario_ids"])

    _settle(store, gid, res, 7, budget_violation=True)
    assert store.get_goal(tip)["phase"] == "paused_budget"
    (approval,) = store.list_approvals(tip)
    store.decide_approval(
        approval["approval_id"],
        decision="approved",
        add_daily_budget_usd=1,
        resume_goal=True,
    )
    assert tick(store, tip)["action"] == "goal_verified"

    proj = outcomes.project_repo_outcomes(store, repo_root)
    by_gid = {g["goal_id"]: g for g in proj["goals"]}
    assert by_gid[gid]["settled_delivery_usd"] >= 7.0, by_gid[gid]
    child_own_usd = by_gid[tip]["settled_delivery_usd"]
    assert child_own_usd < 1.0, by_gid[tip]
    assert proj["summary"]["total_delivery_usd"] == pytest.approx(
        by_gid[gid]["settled_delivery_usd"] + child_own_usd
    )
    assert proj["summary"]["total_delivery_usd"] < 8.0, proj["summary"]


