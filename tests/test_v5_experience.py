"""Tests for Phase 1 evidence-bound project experience extraction, unified budget ledger,
authoritative stage-gated transition matrix, shadow observation with active incumbent,
non-disruptive canary routing, planner rollout, and instant counterexample rollback.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from kapi.v3 import (
    contracts,
    evaluation,
    experience,
    experience_extract as extract,
    experience_retrieval as retrieval,
    learning as learn,
    remember,
    router,
)
from kapi.v3.store import KapiStore
from test_v3_contracts import repo as repo
from test_v3_delivery import add, setup_goal, start, tick


def _create_repair_delivery(repo: Path, *, budget: float = 2.0, role: str = "worker"):
    """Run a real Git goal where attempt 1 fails Oracle and attempt 2 repairs it and delivers."""
    store, gid, ids = setup_goal(repo)
    prof = router.resolve_profile(
        store.get_goal(gid)["generator_profile"], router.load_goal_profiles(repo)
    )
    learn.configure(store, repo, profile=prof, role=role, total=budget)
    t1 = add(
        store,
        gid,
        "Fix delivery intent outbox recovery on crash",
        ids[1:],
        write_scopes=["score"],
    )
    add(
        store,
        gid,
        "Verify remaining notification scenarios",
        ids[:1],
        depends_on=[t1["task_id"]],
        write_scopes=["migration"],
    )
    start(store, gid)
    rej = tick(store, gid, score=20)
    assert rej["action"] == "rejected"
    tick(store, gid, score=30)
    tick(store, gid, migration="done")
    tick(store, gid)
    assert store.get_goal(gid)["phase"] == "verified"
    return store, gid, prof


def _make_sealed_v5_trial(
    repo_root: str | Path,
    exp_payload: dict,
    *,
    recommended_arm: str = "skill",
    reserved_usd: float = 0.20,
    actual_usd: float = 0.04,
    worker_config: str | None = None,
    incumbent_id: str | None = None,
    incumbent_mode: str | None = None,
    incumbent_body_sha256: str | None = None,
    case_ids: list[str] | None = None,
    holdouts: list[str] | None = None,
    run_nonce: str = "fixture-nonce",
    passed: bool = True,
    reason: str = "passed",
    cost_complete: bool = True,
    usage_source: str = "reported",
    known_lower_bound_usd: float | None = None,
) -> tuple[str, dict]:
    """Build a canonical sealed `kapi-5-builtin-eval-v3` trial receipt matching `evaluation.py`."""
    proj = str(Path(repo_root).resolve())
    exp_id = str(exp_payload["id"])
    c_list = list(case_ids or [contracts.digest(["case-1", exp_id, run_nonce])])
    h_list = list(holdouts or [contracts.digest(["holdout-1", exp_id, run_nonce])])
    neg_c = contracts.digest(["neg-case", exp_id, run_nonce])
    neg_h = contracts.digest(["neg-holdout", exp_id, run_nonce])
    full_cases = [*c_list, neg_c]
    full_holdouts = [*h_list, neg_h]
    g1_body = {
        "passed": True,
        "model_cost_usd": 0.0,
        "historical_git": {"passed": True, "prior_sha": "a" * 40, "verified_sha": "b" * 40},
        "capability_replay": None,
    }
    g1_digest = contracts.digest(g1_body)
    gate1_doc = {**g1_body, "digest": g1_digest}
    cold_start = incumbent_id is None
    has_tool = isinstance(exp_payload.get("capability_binding"), dict)
    arms = (
        (["none", "skill", "skill_tool"] if cold_start else ["none", "previous", "skill", "skill_tool"])
        if has_tool
        else (["none", "skill"] if cold_start else ["none", "previous", "skill"])
    )
    eff_w_cfg = str(worker_config if worker_config is not None else exp_payload["config"])
    plan_doc = {
        "protocol": learn.BUILTIN_EVAL_PROTOCOL,
        "run_nonce": run_nonce,
        "project": proj,
        "config": str(exp_payload["config"]),
        "worker_config": eff_w_cfg,
        "role": str(exp_payload["role"]),
        "experience_id": exp_id,
        "experience_body_sha256": hashlib.sha256(exp_payload["body"].encode("utf-8")).hexdigest(),
        "capability_binding": exp_payload.get("capability_binding"),
        "incumbent_id": incumbent_id,
        "incumbent_mode": incumbent_mode if incumbent_id is not None else None,
        "incumbent_body_sha256": incumbent_body_sha256 if incumbent_id is not None else None,
        "gate1_digest": g1_digest,
        "cold_start": cold_start,
        "arms": arms,
        "cases_manifest": [
            {"case_id_sha256": c, "holdout_sha256": h} for c, h in zip(c_list, h_list)
        ],
        "negative_manifest": [{"case_id_sha256": neg_c, "holdout_sha256": neg_h}],
        "case_ids": full_cases,
        "holdouts": full_holdouts,
        "attempts": 4,
        "max_usd": round(float(reserved_usd), 8),
        "timeout_s": 30,
        "mode": "trusted",
        "metric": "aggregate_effectiveness",
        "max_delivery_spend_ratio": learn.MAX_DELIVERY_SPEND_RATIO,
        "bootstrap_allowance_usd": learn.MAX_BOOTSTRAP_ALLOWANCE_USD,
    }
    plan_digest = contracts.digest(plan_doc)
    lb_val = round(float(known_lower_bound_usd if known_lower_bound_usd is not None else actual_usd), 8)
    rec_arm_eff = recommended_arm if passed else None
    per_case_outcomes = []
    for idx_case, c_sha in enumerate(c_list):
        arm_obs: dict[str, dict] = {
            "none": {"passed": False, "repair_cycles": 2, "cost_usd": 0.04, "duration_sec": 1.0, "critical_regression": False},
        }
        if not cold_start:
            arm_obs["previous"] = {"passed": False, "repair_cycles": 2, "cost_usd": 0.04, "duration_sec": 1.0, "critical_regression": False}
        if passed:
            arm_obs["skill"] = {"passed": True, "repair_cycles": 1, "cost_usd": 0.02, "duration_sec": 0.6, "critical_regression": False}
            if has_tool:
                if recommended_arm == "skill_tool":
                    arm_obs["skill_tool"] = {"passed": True, "repair_cycles": 0, "cost_usd": 0.01, "duration_sec": 0.4, "critical_regression": False}
                else:
                    arm_obs["skill_tool"] = {"passed": True, "repair_cycles": 1, "cost_usd": 0.02, "duration_sec": 0.6, "critical_regression": False}
        else:
            arm_obs["skill"] = {"passed": False, "repair_cycles": 2, "cost_usd": 0.04, "duration_sec": 1.0, "critical_regression": False}
            if has_tool:
                arm_obs["skill_tool"] = {"passed": False, "repair_cycles": 2, "cost_usd": 0.04, "duration_sec": 1.0, "critical_regression": False}
        per_case_outcomes.append({"case_id": f"case-{idx_case}-{c_sha[:8]}", "arms": arm_obs})
    eff_doc = evaluation._evaluate_arm_matrix(
        per_case_outcomes,
        arms=tuple(arms),
        cold_start=cold_start,
        has_tool_arm=has_tool,
        evaluation_cost_usd=max(0.0, round(float(actual_usd), 8)),
    )
    full_doc = {
        **plan_doc,
        "digest": plan_digest,
        "passed": passed,
        "reason": reason,
        "preempted": False,
        "exposed_case_ids": sorted(set(full_cases)),
        "exposed_holdouts": sorted(set(full_holdouts)),
        "total_usd": round(float(actual_usd), 8),
        "known_lower_bound_usd": lb_val,
        "cost_complete": cost_complete,
        "usage_source": usage_source,
        "recommended_arm": rec_arm_eff,
        "effectiveness": eff_doc,
        "gate1": gate1_doc,
    }
    full_doc["terminal_digest"] = learn.compute_terminal_eval_digest(full_doc)
    return plan_digest, full_doc


def _qualify_experience_with_trusted_trial(
    store: KapiStore, repo: Path, exp_id: str, *, mode: str = "skill"
) -> None:
    """Record a settled passing trusted trial bound to the current active incumbent and qualify inside one transaction."""
    repo_root = str(repo.resolve())
    now = time.time()
    with store._tx() as conn:
        erow = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?",
            (repo_root, exp_id),
        ).fetchone()
        exp_payload = experience._read_experience(erow)
        inc_id, inc_mode, inc_sha = experience._incumbent_signature_in_conn(
            conn, repo_root, str(erow["family"]), exp_id
        )
        digest, trial_doc = _make_sealed_v5_trial(
            repo_root,
            exp_payload,
            recommended_arm=mode,
            reserved_usd=0.20,
            actual_usd=0.08,
            worker_config=str(exp_payload["config"]),
            incumbent_id=inc_id,
            incumbent_mode=inc_mode,
            incumbent_body_sha256=inc_sha,
            run_nonce=f"qualify-{exp_id}-{mode}-{inc_id}",
        )
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.20,0.08,?,?,?)",
            (repo_root, digest, exp_id, now, now + 60.0, json.dumps(trial_doc)),
        )
        experience._apply_transition_in_conn(
            conn,
            repo_root,
            exp_id,
            target_state="qualified",
            reason=f"verified_{mode}",
            allow_candidate_qualify=True,
            deployed_mode=mode,
        )


def _record_verified_worker_canary_hit(
    store: KapiStore,
    repo: Path,
    exp_id: str,
    prof: router.ModelProfile,
    probe_task: dict,
    stage_label: str,
) -> None:
    """Drive genuine canary routing traffic backed by a verified settled attempt row."""
    repo_str = str(repo.resolve())
    with store._ro() as conn:
        erow = conn.execute(
            "SELECT canary_percent FROM learn_experiences WHERE project=? AND id=?",
            (repo_str, exp_id),
        ).fetchone()
    pct = int(erow["canary_percent"]) if erow is not None else 100
    g_hit = store.create_goal(
        title=f"Canary worker delivery {stage_label}",
        objective=str(probe_task.get("description") or "Verify canary stage"),
        repo_root=repo_str,
        generator_profile=prof.name,
        verifier_profile="qwen" if prof.name != "qwen" else "deepseek",
        oracle_cmd="true",
        request_id=f"req-canary-hit-{stage_label}-{exp_id[:8]}",
    )
    gid_hit = g_hit["goal_id"]
    for idx in range(400):
        cand_tid_probe = f"{stage_label}-{idx}"
        if retrieval._canary_bucket(repo_str, exp_id, gid_hit, cand_tid_probe) >= pct:
            continue
        cand_task = {**probe_task, "task_id": cand_tid_probe}
        preview_hit = retrieval.retrieve_experience(
            store,
            repo,
            cand_task,
            role="worker",
            profile=prof,
            goal_id=gid_hit,
            dispatch_id="",
        )
        if not (preview_hit["inject"] and preview_hit["selected"] == exp_id):
            continue
        t_hit = store.add_task(
            gid_hit,
            subject=str(probe_task.get("subject") or "Canary repair task"),
            description=str(probe_task.get("description") or "Apply repair"),
            kind=str(probe_task.get("kind") or "code"),
            write_scopes=list(probe_task.get("write_scopes") or ["score"]),
            task_id=cand_tid_probe,
        )
        att_hit = store.reserve_attempt(
            goal_id=gid_hit,
            task_id=t_hit["task_id"],
            provider=prof.name,
            model=prof.model,
            estimated_max_usd=0.05,
            idempotency_key=f"idem-canary-{stage_label}-{idx}",
        )
        disp_id = att_hit["attempt_id"]
        hit = retrieval.retrieve_experience(
            store,
            repo,
            cand_task,
            role="worker",
            profile=prof,
            goal_id=gid_hit,
            dispatch_id=disp_id,
        )
        if hit["inject"] and hit["selected"] == exp_id:
            us_val = "openai_compat" if prof.adapter == "openai_compat" else f"{prof.name}:usage"
            with store._tx() as conn:
                row_a = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (disp_id,)).fetchone()
                store._release_reservation_in_conn(conn, row_a, "settled on commit")
                conn.execute(
                    """INSERT INTO budget_ledger (
                           entry_id, goal_id, attempt_id, utc_day, entry_type,
                           amount_usd, provider, model, note, created_at
                       ) VALUES (?, ?, ?, strftime('%Y-%m-%d', 'now'), 'settle', 0.01, ?, ?, ?, ?)""",
                    (f"led-{disp_id}", gid_hit, disp_id, prof.name, prof.model, f"actual attempt cost:{us_val}", time.time()),
                )
                conn.execute(
                    "UPDATE attempts SET status='verified', actual_usd=0.01, usage_source=? WHERE attempt_id=?",
                    (us_val, disp_id),
                )
                conn.execute(
                    "UPDATE tasks SET status='verified' WHERE goal_id=? AND task_id=?",
                    (gid_hit, t_hit["task_id"]),
                )
                conn.execute(
                    "UPDATE goals SET phase='verified' WHERE goal_id=?",
                    (gid_hit,),
                )
            experience.observe_experience_dispatch(
                store,
                repo,
                disp_id,
                dispatched=True,
                observably_used=(hit.get("deployed_mode") == "skill_tool"),
                actual_usd=0.01,
                outcome="verified",
            )
            return
    with store._tx() as conn:
        conn.execute("UPDATE goals SET phase='aborted' WHERE goal_id=?", (gid_hit,))
    raise AssertionError(f"failed to hit canary bucket for {stage_label}")


def test_experience_extracts_only_verified_repairs_and_shares_unified_budget_ledger(repo: Path) -> None:
    store, gid, prof = _create_repair_delivery(repo, budget=0.50)

    # 1. Paid model extractor failure leaves status='unknown', actual_usd=NULL and exposes ID via status()
    def crashing_extractor(det_doc: dict, max_usd: float):
        raise RuntimeError("network_disconnected_mid_call")

    with pytest.raises(ValueError, match="learning_reconciliation_required"):
        experience.extract_experiences(store, repo, extractor_fn=crashing_extractor, max_call_usd=0.02)

    st_blocked = learn.status(store, repo)
    assert st_blocked["held_usd"] == pytest.approx(0.02)
    # Operator discovers exact extraction_id directly from status()['unresolved_reservations'] (no SQLite digging!)
    assert len(st_blocked["unresolved_reservations"]) == 1
    unres = st_blocked["unresolved_reservations"][0]
    assert unres["kind"] == "extraction"
    ext_id = unres["id"]

    with pytest.raises(ValueError, match="learning_reconciliation_required"):
        experience.extract_experiences(store, repo, extractor_fn=crashing_extractor, max_call_usd=0.02)

    rec_out = learn.reconcile(store, repo, ext_id, 0.015)
    assert rec_out["passed"] is False
    st_after_rec = learn.status(store, repo)
    assert st_after_rec["held_usd"] == pytest.approx(0.0)
    assert st_after_rec["used_usd"] == pytest.approx(0.015)
    assert st_after_rec["unresolved_reservations"] == []

    # 2. Deterministic ($0) extraction creates 1 verified repair experience (skipping trivial 1st-pass task 2)
    res = experience.extract_experiences(store, repo)
    assert res["enabled"] is True
    assert len(res["created"]) == 1
    exp_id = res["created"][0]

    assert experience.extract_experiences(store, repo)["created"] == []

    items = experience.list_experiences(store, repo)
    assert len(items) == 1
    item = items[0]
    assert item["id"] == exp_id
    assert item["state"] == "candidate"
    assert item["write_scopes"] == ["score"]
    assert item["declared_write_scopes"] == ["score"]
    assert len(item["evidence_refs"]) == 1
    assert item["token_estimate"] <= extract.MAX_CARD_TOKENS
    assert len(item["body"].encode("utf-8")) <= extract.MAX_CARD_BYTES
    assert str(repo) not in item["body"]

    cleaned = extract.sanitize_claim_text(
        "Failed with sk-proj-1234567890abcdef token for alice@example.com at /Users/alice/secret/key.pem"
    )
    assert "sk-proj" not in cleaned
    assert "alice@example.com" not in cleaned
    assert "/Users/alice" not in cleaned

    with pytest.raises(ValueError, match="missing_project_anchor"):
        extract.validate_experience_payload(
            {**item, "write_scopes": [], "scenario_ids": []},
            allowed_evidence_refs=set(item["evidence_refs"]),
        )
    with pytest.raises(ValueError, match="unverified_evidence_reference"):
        extract.validate_experience_payload(
            {**item, "evidence_refs": ["f" * 64]},
            allowed_evidence_refs=set(item["evidence_refs"]),
        )


def test_authoritative_stage_gates_shadow_with_incumbent_canary_and_single_counterexample_rollback(
    repo: Path,
) -> None:
    store, gid, prof = _create_repair_delivery(repo)
    (exp_a,) = experience.extract_experiences(store, repo)["created"]
    (exp_b,) = experience.extract_experiences(
        store,
        repo,
        capability_binding={
            "capability": "recovery.ledger.v1",
            "spec": {"require_intent_before_effect": True, "max_pending_intents": 0},
        },
    )["created"]
    assert exp_a != exp_b

    # 1. Unevaluated candidate CANNOT jump to shadow/canary/active without a passing trusted trial!
    with pytest.raises(ValueError, match="missing_trusted_trial"):
        experience.transition_experience(store, repo, exp_a, target_state="shadow")
    with pytest.raises(ValueError, match="missing_trusted_trial"):
        experience.transition_experience(store, repo, exp_a, target_state="active")

    _qualify_experience_with_trusted_trial(store, repo, exp_a, mode="skill")
    # Authoritative transition_experience CANNOT bypass shadow or canary stage observations!
    with pytest.raises(ValueError, match="illegal_experience_state_transition"):
        experience.transition_experience(store, repo, exp_a, target_state="canary", canary_percent=10)
    with pytest.raises(ValueError, match="illegal_experience_state_transition"):
        experience.transition_experience(store, repo, exp_a, target_state="active")

    multi_task = {
        "task_id": "t-multi",
        "kind": "code",
        "subject": "Fix recovery regression and retry delivery migration in score",
        "description": "查询持久化回执表并修复重启后重复投递",
        "write_scopes": ["score"],
    }

    experience.transition_experience(store, repo, exp_a, target_state="shadow", reason="shadow_start")
    # Even public transition_experience rejects advancing shadow -> canary without a real shadow observation!
    with pytest.raises(ValueError, match="insufficient_shadow_observations"):
        experience.transition_experience(store, repo, exp_a, target_state="canary", canary_percent=10)

    shadow_hit = retrieval.retrieve_experience(
        store, repo, multi_task, role="worker", profile=prof, goal_id="goal-shadow-obs", dispatch_id="disp-shadow"
    )
    assert shadow_hit["selected"] == exp_a
    assert shadow_hit["inject"] is False
    assert shadow_hit["phase"] == "shadow"

    with store._ro() as conn:
        assert "goal-shadow-obs" not in learn._assisted_goals(conn, str(repo.resolve()))

    # Walk incumbent A through every mandatory canary stage (10 -> 25 -> 50 -> active) with real observations!
    c10_a = evaluation.advance_experience_rollout(store, repo, exp_a)
    assert c10_a["state"] == "canary" and c10_a["canary_percent"] == 10
    # Cannot jump 10% -> active directly even via transition_experience!
    with pytest.raises(ValueError, match="invalid_canary_step_progression"):
        experience.transition_experience(store, repo, exp_a, target_state="active")
    with pytest.raises(ValueError, match="insufficient_canary_observations"):
        experience.transition_experience(store, repo, exp_a, target_state="canary", canary_percent=25)

    _record_verified_worker_canary_hit(store, repo, exp_a, prof, multi_task, "a10")
    assert evaluation.advance_experience_rollout(store, repo, exp_a)["canary_percent"] == 25
    _record_verified_worker_canary_hit(store, repo, exp_a, prof, multi_task, "a25")
    assert evaluation.advance_experience_rollout(store, repo, exp_a)["canary_percent"] == 50
    _record_verified_worker_canary_hit(store, repo, exp_a, prof, multi_task, "a50")
    assert evaluation.advance_experience_rollout(store, repo, exp_a)["state"] == "active"

    hit_a = retrieval.retrieve_experience(
        store, repo, multi_task, role="worker", profile=prof, goal_id="goal-future-1", dispatch_id="disp-a1"
    )
    assert hit_a["selected"] == exp_a and hit_a["inject"] is True

    with store._ro() as conn:
        assert "goal-future-1" in learn._assisted_goals(conn, str(repo.resolve()))

    # 2. Strict zero-injection on verifier/judge, wrong model, multiline read-only directives, and sibling files!
    assert (
        retrieval.retrieve_experience(store, repo, multi_task, role="verifier", profile=prof, goal_id=gid)["reason"]
        == "prohibited_role"
    )
    assert (
        retrieval.retrieve_experience(
            store, repo, multi_task, role="worker", profile=replace(prof, model="other-model"), goal_id=gid
        )["reason"]
        == "policy_role_or_config_mismatch"
    )
    assert (
        retrieval.retrieve_experience(
            store,
            repo,
            {
                "task_id": "t-ro-multiline",
                "kind": "code",
                "subject": "Check score recovery status",
                "description": "Summarize outbox metrics.\nDo not edit files during this diagnostic pass.",
                "write_scopes": ["score"],
            },
            role="worker",
            profile=prof,
            goal_id=gid,
        )["reason"]
        == "readonly_excluded"
    )
    score_sibling = retrieval.score_experience_for_task(
        {**experience.list_experiences(store, repo)[0], "write_scopes": ["src/a.py"]},
        {
            "task_id": "t-sibling",
            "kind": "code",
            "subject": "Fix recovery regression in sibling module",
            "description": "Persist delivery intent",
            "write_scopes": ["src/b.py"],
        },
    )
    assert score_sibling["score"] == 0.0 and score_sibling["reason"] == "disjoint_write_scopes"

    # 3. Shadow observation WITH active incumbent A (`P1-06`):
    # Challenger B enters shadow while incumbent A is active. Normal production selection()
    # serves incumbent A AND records shadow observation for challenger B so B is never stuck!
    _qualify_experience_with_trusted_trial(store, repo, exp_b, mode="skill_tool")
    experience.transition_experience(store, repo, exp_b, target_state="shadow", reason="shadow_b")

    chosen_live = learn.selection(
        store,
        {"goal_id": "goal-incumbent-plus-shadow", "repo_root": str(repo.resolve())},
        multi_task,
        prof,
        "worker",
    )
    assert chosen_live == f"exp:{exp_a}"
    # Because shadow observation was recorded alongside incumbent A, B now unlocks canary(10%)!
    c10_b = evaluation.advance_experience_rollout(store, repo, exp_b)
    assert c10_b["state"] == "canary" and c10_b["canary_percent"] == 10

    # Re-advancing already-active incumbent A is idempotent (`P2-07`) and MUST NOT retire canary B!
    act_a_again = evaluation.advance_experience_rollout(store, repo, exp_a)
    assert act_a_again["state"] == "active"
    states_by_id = {x["id"]: x for x in experience.list_experiences(store, repo)}
    assert states_by_id[exp_a]["state"] == "active"
    assert states_by_id[exp_b]["state"] == "canary" and states_by_id[exp_b]["canary_percent"] == 10

    # Non-disruptive canary routing across 200 tasks: every task gets either B or fallback A, NEVER None!
    selected_across_200 = {
        retrieval.retrieve_experience(
            store,
            repo,
            {**multi_task, "task_id": f"task-{i}"},
            role="worker",
            profile=prof,
            goal_id=f"goal-bucket-{i}",
        )["selected"]
        for i in range(200)
    }
    assert selected_across_200 == {exp_a, exp_b}

    # 4. Walk challenger B through canary(10 -> 25 -> 50 -> active), retiring incumbent A
    _record_verified_worker_canary_hit(store, repo, exp_b, prof, multi_task, "b10")
    assert evaluation.advance_experience_rollout(store, repo, exp_b)["canary_percent"] == 25
    _record_verified_worker_canary_hit(store, repo, exp_b, prof, multi_task, "b25")
    assert evaluation.advance_experience_rollout(store, repo, exp_b)["canary_percent"] == 50
    _record_verified_worker_canary_hit(store, repo, exp_b, prof, multi_task, "b50")
    assert evaluation.advance_experience_rollout(store, repo, exp_b)["state"] == "active"

    states_after_prom = {x["id"]: x for x in experience.list_experiences(store, repo)}
    assert states_after_prom[exp_b]["state"] == "active"
    assert states_after_prom[exp_b]["parent"] == exp_a
    assert states_after_prom[exp_a]["state"] == "retired"
    assert states_after_prom[exp_a]["prior_state"] == "active"

    # 5. A SINGLE confirmed runtime counterexample on active B immediately disables B and rolls A back to active!
    hit_b = retrieval.retrieve_experience(
        store, repo, multi_task, role="worker", profile=prof, goal_id="goal-b-live", dispatch_id="disp-b-bad"
    )
    assert hit_b["selected"] == exp_b
    experience.observe_experience_dispatch(
        store, repo, "disp-b-bad", dispatched=True, actual_usd=0.02, outcome="counterexample"
    )

    states_after_rb = {x["id"]: x for x in experience.list_experiences(store, repo)}
    assert states_after_rb[exp_b]["state"] == "disabled"
    assert states_after_rb[exp_b]["reason"] == "runtime_counterexample"
    assert states_after_rb[exp_a]["state"] == "active"
    assert states_after_rb[exp_a]["reason"] == "rollback"

    with pytest.raises(ValueError, match="disabled_experience_terminal"):
        experience.transition_experience(store, repo, exp_b, target_state="active")


def test_planner_canary_naturally_advances_via_verified_goals_and_offers_initial_plan(repo: Path) -> None:
    store, source_gid, prof = _create_repair_delivery(repo, role="planner")
    # Planner role strictly forbids capability_binding / skill_tool deployment (`P1-04`)!
    with pytest.raises(ValueError, match="planner_role_forbids_capability_binding"):
        experience.extract_experiences(
            store,
            repo,
            capability_binding={
                "capability": "recovery.ledger.v1",
                "spec": {"require_intent_before_effect": True, "max_pending_intents": 0},
            },
        )
    (exp_id,) = experience.extract_experiences(store, repo)["created"]
    _qualify_experience_with_trusted_trial(store, repo, exp_id, mode="skill")
    experience.transition_experience(store, repo, exp_id, target_state="shadow")

    options = dict(
        base_branch="main",
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=30,
        verifier_review_mode="always",
    )
    contract = contracts.compile_contract(repo, "export", write_scopes=["score"], **options)

    def _create_planner_goal(req_tag: str) -> dict:
        return store.create_goal(
            title=f"Fix delivery intent outbox recovery on crash in score ({req_tag})",
            objective="Persist delivery intent atomically and reconcile outbox score recovery on crash",
            repo_root=str(repo.resolve()),
            contract=contract,
            generator_profile=prof.name,
            profile_hash=router.profile_fingerprint(prof),
            verifier_profile="qwen" if prof.name != "qwen" else "deepseek",
            request_id=f"req-{req_tag}",
            **options,
        )

    # 1. Shadow observation via initial_plan unlocks canary(10%)
    g_shadow = _create_planner_goal("shadow")
    assert learn.initial_plan(store, repo, g_shadow["goal_id"], prof)["reason"] == "no_eligible_version"
    c10 = evaluation.advance_experience_rollout(store, repo, exp_id)
    assert c10["state"] == "canary" and c10["canary_percent"] == 10

    # 2. At each canary stage (10 -> 25 -> 50), find a planner goal hitting the canary bucket,
    # start and mark that goal verified, and verify audit_experiences upgrades the planner use!
    # Unstarted offered drafts (`start_key IS NULL`) MUST remain unconfirmed and not advance canary (`P1-05`).
    unstarted_gid = None
    for attempt_i in range(400):
        g_unstarted = _create_planner_goal(f"unstarted-{attempt_i}")
        if learn.initial_plan(store, repo, g_unstarted["goal_id"], prof)["reason"] == "offered":
            unstarted_gid = g_unstarted["goal_id"]
            break
    assert unstarted_gid is not None
    with store._tx() as conn:
        conn.execute(
            "UPDATE goals SET phase='verified', final_json=? WHERE goal_id=?",
            (json.dumps({"receipt": {"passed": True}}), unstarted_gid),
        )
    with pytest.raises(ValueError, match="insufficient_canary_observations"):
        evaluation.advance_experience_rollout(store, repo, exp_id)

    for stage_idx, expected_next in enumerate((25, 50, 100)):
        offered_gid = None
        for attempt_i in range(400):
            g_cand = _create_planner_goal(f"s{stage_idx}-{attempt_i}")
            res = learn.initial_plan(store, repo, g_cand["goal_id"], prof)
            if res["reason"] == "offered":
                offered_gid = g_cand["goal_id"]
                assert res["skill"] == f"exp:{exp_id}"
                break
        assert offered_gid is not None
        with store._tx() as conn:
            conn.execute(
                "UPDATE goals SET start_key='started', phase='verified', final_json=? WHERE goal_id=?",
                (json.dumps({"receipt": {"passed": True}}), offered_gid),
            )
        advanced = evaluation.advance_experience_rollout(store, repo, exp_id)
        if expected_next == 100:
            assert advanced["state"] == "active" and advanced["canary_percent"] == 100
        else:
            assert advanced["state"] == "canary" and advanced["canary_percent"] == expected_next

    g_final = _create_planner_goal("active-final")
    offered = learn.initial_plan(store, repo, g_final["goal_id"], prof)
    assert offered["reason"] == "offered"
    assert offered["skill"] == f"exp:{exp_id}"
    assert "Project Experience" in offered["body"]

    # 3. Planner contract write_scopes disjointness (`P1-04`): identical title/objective with disjoint
    # authorized contract write_scopes=['migration'] MUST NOT offer an experience scoped to ['score']!
    disjoint_contract = contracts.compile_contract(repo, "export", write_scopes=["migration"], **options)
    g_disjoint = store.create_goal(
        title="Fix delivery intent outbox recovery on crash in score (disjoint)",
        objective="Persist delivery intent atomically and reconcile outbox score recovery on crash",
        repo_root=str(repo.resolve()),
        contract=disjoint_contract,
        generator_profile=prof.name,
        profile_hash=router.profile_fingerprint(prof),
        verifier_profile="qwen" if prof.name != "qwen" else "deepseek",
        request_id="req-disjoint-planner",
        **options,
    )
    assert learn.initial_plan(store, repo, g_disjoint["goal_id"], prof)["reason"] == "no_eligible_version"

    # 3b. Read-only contract (`write_scopes=[]`, `R7-P1-02`): MUST NOT offer an experience even when
    # title/objective share overlapping component tokens (`score`, `outbox`, `recovery`)!
    ro_contract = contracts.compile_contract(repo, "export", write_scopes=[], **options)
    g_ro = store.create_goal(
        title="Fix delivery intent outbox recovery on crash in score (readonly contract)",
        objective="Persist delivery intent atomically and reconcile outbox score recovery on crash",
        repo_root=str(repo.resolve()),
        contract=ro_contract,
        generator_profile=prof.name,
        profile_hash=router.profile_fingerprint(prof),
        verifier_profile="qwen" if prof.name != "qwen" else "deepseek",
        request_id="req-readonly-planner",
        **options,
    )
    assert learn.initial_plan(store, repo, g_ro["goal_id"], prof)["reason"] == "no_eligible_version"

    # 4. Symmetric planner failure rollback (`P1-05`): 2 started planner goals that abort immediately disable the experience!
    for abort_i in range(2):
        g_ab = _create_planner_goal(f"aborted-{abort_i}")
        assert learn.initial_plan(store, repo, g_ab["goal_id"], prof)["reason"] == "offered"
        with store._tx() as conn:
            conn.execute(
                "UPDATE goals SET start_key='started', phase='aborted' WHERE goal_id=?",
                (g_ab["goal_id"],),
            )
    with store._tx() as conn:
        experience.audit_experiences(conn, str(repo.resolve()))
    assert experience.list_experiences(store, repo)[0]["state"] == "disabled"
    assert experience.list_experiences(store, repo)[0]["reason"] == "consecutive_failures"


def test_stdin_capability_three_state_snapshot_and_pending_dispatch_failure_detection(repo: Path) -> None:
    """Verify non-declarative stdin capability 3-state gate (`SB P1-1`, `Codex P1-01..P1-03`)
    and pending dispatch non-masking of consecutive failures (`Codex P1-06`).
    """
    import subprocess
    import sys

    store, source_gid, prof = _create_repair_delivery(repo)
    # Bind non-declarative stdin capability (NO observation_file!)
    (exp_id,) = experience.extract_experiences(
        store,
        repo,
        capability_binding={
            "capability": "recovery.ledger.v1",
            "spec": {"require_intent_before_effect": True, "max_pending_intents": 0},
        },
    )["created"]
    _qualify_experience_with_trusted_trial(store, repo, exp_id, mode="skill_tool")
    experience.transition_experience(store, repo, exp_id, target_state="shadow")

    task = {
        "task_id": "t-stdin",
        "kind": "code",
        "subject": "Fix recovery regression in score",
        "description": "Persist delivery intent atomically",
        "write_scopes": ["score"],
    }
    retrieval.retrieve_experience(
        store, repo, task, role="worker", profile=prof, goal_id="g-s", dispatch_id="d-s"
    )
    evaluation.advance_experience_rollout(store, repo, exp_id)
    _record_verified_worker_canary_hit(store, repo, exp_id, prof, task, "stdin10")
    evaluation.advance_experience_rollout(store, repo, exp_id)
    _record_verified_worker_canary_hit(store, repo, exp_id, prof, task, "stdin25")
    evaluation.advance_experience_rollout(store, repo, exp_id)
    _record_verified_worker_canary_hit(store, repo, exp_id, prof, task, "stdin50")
    evaluation.advance_experience_rollout(store, repo, exp_id)

    goal_stub = {"goal_id": "g-stdin-live", "repo_root": str(repo.resolve())}
    frozen = f"exp:{exp_id}"

    # 1. Unassisted worker (never injected -> no use row) MUST NOT be rejected even if frozen_skill was set (`Codex P1-03`)!
    assert learn.verify_worktree_capability(store, repo, frozen, "disp-never-injected", repo, "HEAD") is None

    # 2. Injected stdin skill_tool where worker NEVER invokes check-capability (`observably_used == 0`) MUST fail!
    p1 = learn.inject(store, goal_stub, task, prof, "worker", "disp-uninvoked", "base", frozen)
    assert "check-capability" in p1
    learn.observe(
        store,
        str(repo.resolve()),
        "disp-uninvoked",
        router.ExecutionResult(ok=True, output="ok", exit_code=0, provider=prof.name, model=prof.model, actual_usd=0.01),
    )
    assert (
        learn.verify_worktree_capability(store, repo, frozen, "disp-uninvoked", repo, "HEAD")
        == "tool_incomplete:cli_capability_not_invoked"
    )

    # 3. Failed CLI check-capability (`observably_used == -1`) followed by `learn.observe` MUST preserve -1 and reject!
    learn.inject(store, goal_stub, task, prof, "worker", "disp-cli-fail", "base", frozen)
    cli_base = [sys.executable, "-m", "kapi.cli", "learn", "--db", str(store.db_path)]
    bad_proc = subprocess.run(
        [*cli_base, "check-capability", "--repo", str(repo), "--experience", exp_id, "--dispatch", "disp-cli-fail"],
        input=json.dumps(
            {
                "expected_requests": ["r1"],
                "intents": [],
                "effects": [{"request": "r1", "effect": "e1"}],
                "receipts": [{"request": "r1", "effect": "e1"}],
                "pending_requests": [],
            }
        ),
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert json.loads(bad_proc.stdout)["result"] == "failed"
    learn.observe(
        store,
        str(repo.resolve()),
        "disp-cli-fail",
        router.ExecutionResult(ok=True, output="ok", exit_code=0, provider=prof.name, model=prof.model, actual_usd=0.01),
    )
    assert (
        learn.verify_worktree_capability(store, repo, frozen, "disp-cli-fail", repo, "HEAD")
        == "tool_failed:cli_capability_check_failed"
    )

    # 4. Pending/running dispatch C MUST NOT mask 2 completed failures A & B (`Codex P1-06`)!
    experience.observe_experience_dispatch(store, repo, "disp-uninvoked", dispatched=True, outcome="failed")
    # Create an in-flight dispatch C (outcome='unknown') BEFORE B settles as 'failed'
    learn.inject(store, goal_stub, task, prof, "worker", "disp-inflight-c", "base", frozen)
    learn.observe(
        store,
        str(repo.resolve()),
        "disp-inflight-c",
        router.ExecutionResult(ok=True, output="ok", exit_code=0, provider=prof.name, model=prof.model, actual_usd=0.01),
    )
    experience.observe_experience_dispatch(store, repo, "disp-cli-fail", dispatched=True, outcome="failed")
    assert experience.list_experiences(store, repo)[0]["state"] == "disabled"
    assert experience.list_experiences(store, repo)[0]["reason"] == "consecutive_failures"

    # 5. Post-injection rollback continuity (`Codex P1-02`) + custom `--db` resolution (`R61-P1-04`):
    # already-injected in-flight `disp-inflight-c` completes its `check-capability` diagnostic check using the
    # EXACT rendered command (no `--db` flag, scrubbed worker env without `KAPI_DB_PATH`), while non-inflight calls are blocked!
    ok_inflight = subprocess.run(
        [sys.executable, "-m", "kapi.cli", "learn", "check-capability", "--repo", ".", "--experience", exp_id, "--dispatch", "disp-inflight-c"],
        cwd=str(repo),
        env=router._scrubbed_worker_env(prof),
        input=json.dumps(
            {
                "expected_requests": ["r1"],
                "intents": ["r1"],
                "effects": [{"request": "r1", "effect": "e1"}],
                "receipts": [{"request": "r1", "effect": "e1"}],
                "pending_requests": [],
            }
        ),
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert json.loads(ok_inflight.stdout)["result"] == "consistent"
    assert learn.verify_worktree_capability(store, repo, frozen, "disp-inflight-c", repo, "HEAD") is None

    blocked_new = subprocess.run(
        [*cli_base, "check-capability", "--repo", str(repo), "--experience", exp_id, "--dispatch", "disp-unknown"],
        input=json.dumps({"expected_requests": ["r1"]}),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert blocked_new.returncode == 1
    assert json.loads(blocked_new.stdout)["message"] == "disabled_experience_terminal"

    # 6. Terminal `-2` duplicate-effect CLI check cannot be overwritten by a subsequent clean check,
    # and retires an active experience even while the dispatch is in `matched`/`uncertain` (`Codex P1-02`, `P1-04`)!
    (exp_dup,) = experience.extract_experiences(
        store,
        repo,
        capability_binding={
            "capability": "recovery.ledger.v1",
            "spec": {"require_intent_before_effect": False, "max_pending_intents": 0},
        },
    )["created"]
    _qualify_experience_with_trusted_trial(store, repo, exp_dup, mode="skill_tool")
    experience.transition_experience(store, repo, exp_dup, target_state="shadow")
    retrieval.retrieve_experience(
        store, repo, task, role="worker", profile=prof, goal_id="g-s2", dispatch_id="d-s2"
    )
    evaluation.advance_experience_rollout(store, repo, exp_dup)
    _record_verified_worker_canary_hit(store, repo, exp_dup, prof, task, "dup10")
    evaluation.advance_experience_rollout(store, repo, exp_dup)
    _record_verified_worker_canary_hit(store, repo, exp_dup, prof, task, "dup25")
    evaluation.advance_experience_rollout(store, repo, exp_dup)
    _record_verified_worker_canary_hit(store, repo, exp_dup, prof, task, "dup50")
    evaluation.advance_experience_rollout(store, repo, exp_dup)

    frozen_dup = f"exp:{exp_dup}"
    learn.inject(store, goal_stub, task, prof, "worker", "disp-term-dup", "base", frozen_dup)
    # First check detects duplicate_durable_effect while dispatch is still in phase='matched' -> immediate retirement!
    subprocess.run(
        [*cli_base, "check-capability", "--repo", str(repo), "--experience", exp_dup, "--dispatch", "disp-term-dup"],
        input=json.dumps(
            {
                "expected_requests": ["r1"],
                "effects": [{"request": "r1", "effect": "e1"}, {"request": "r1", "effect": "e2"}],
                "receipts": [{"request": "r1", "effect": "e1"}],
                "pending_requests": [],
            }
        ),
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    exp_dup_doc = [x for x in experience.list_experiences(store, repo) if x["id"] == exp_dup][0]
    assert exp_dup_doc["state"] == "disabled"
    assert exp_dup_doc["reason"] == "runtime_counterexample"

    # Second check on the same dispatch passes clean JSON -> MUST NOT overwrite terminal -2!
    subprocess.run(
        [*cli_base, "check-capability", "--repo", str(repo), "--experience", exp_dup, "--dispatch", "disp-term-dup"],
        input=json.dumps(
            {
                "expected_requests": ["r1"],
                "effects": [{"request": "r1", "effect": "e1"}],
                "receipts": [{"request": "r1", "effect": "e1"}],
                "pending_requests": [],
            }
        ),
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert (
        learn.verify_worktree_capability(store, repo, frozen_dup, "disp-term-dup", repo, "HEAD")
        == "tool_failed:duplicate_durable_effect"
    )

    # 7. Post-completion dispatch immutability (`R7-P1-03`): once an attempt has finished in `attempts`
    # (even while `learn_experience_uses` still has `phase='loaded', outcome='unknown'`), `check-capability --dispatch`
    # MUST fail closed (`dispatch_not_inflight`) without mutating historical `observably_used` or retiring the experience!
    (exp_comp,) = experience.extract_experiences(
        store,
        repo,
        capability_binding={
            "capability": "recovery.ledger.v1",
            "spec": {"require_intent_before_effect": False, "max_pending_intents": 1},
        },
    )["created"]
    _qualify_experience_with_trusted_trial(store, repo, exp_comp, mode="skill_tool")
    experience.transition_experience(store, repo, exp_comp, target_state="shadow")
    retrieval.retrieve_experience(
        store, repo, task, role="worker", profile=prof, goal_id="g-s3", dispatch_id="d-s3"
    )
    evaluation.advance_experience_rollout(store, repo, exp_comp)
    _record_verified_worker_canary_hit(store, repo, exp_comp, prof, task, "cmp10")
    evaluation.advance_experience_rollout(store, repo, exp_comp)
    _record_verified_worker_canary_hit(store, repo, exp_comp, prof, task, "cmp25")
    evaluation.advance_experience_rollout(store, repo, exp_comp)
    _record_verified_worker_canary_hit(store, repo, exp_comp, prof, task, "cmp50")
    evaluation.advance_experience_rollout(store, repo, exp_comp)

    g_done = store.create_goal(
        title="Completed dispatch immutability goal",
        objective="Ensure completed attempts cannot be mutated via check-capability",
        repo_root=str(repo),
        oracle_cmd="pytest -q",
        generator_profile=prof.name,
        verifier_profile="qwen" if prof.name != "qwen" else "deepseek",
    )
    t_done = store.add_task(g_done["goal_id"], subject="Fix score recovery", description="Desc", write_scopes=["score"])
    a_done = store.reserve_attempt(
        goal_id=g_done["goal_id"],
        task_id=t_done["task_id"],
        provider=prof.provider,
        model=prof.model,
        estimated_max_usd=0.05,
    )
    store.mark_attempt_running(a_done["attempt_id"], a_done["lease_token"])
    learn.inject(
        store,
        {"goal_id": g_done["goal_id"], "repo_root": str(repo.resolve())},
        task,
        prof,
        "worker",
        a_done["attempt_id"],
        "base",
        f"exp:{exp_comp}",
    )
    learn.observe(
        store,
        str(repo.resolve()),
        a_done["attempt_id"],
        router.ExecutionResult(ok=True, output="ok", exit_code=0, provider=prof.name, model=prof.model, actual_usd=0.01),
    )
    # Complete attempt in `attempts` while `learn_experience_uses` STILL has `phase='loaded', outcome='unknown'`!
    store.fail_attempt(attempt_id=a_done["attempt_id"], reason="no_changes_committed", actual_usd=0.01)

    late_dup_call = subprocess.run(
        [*cli_base, "check-capability", "--repo", str(repo), "--experience", exp_comp, "--dispatch", a_done["attempt_id"]],
        input=json.dumps(
            {
                "expected_requests": ["r1"],
                "effects": [{"request": "r1", "effect": "e1"}, {"request": "r1", "effect": "e2"}],
                "receipts": [{"request": "r1", "effect": "e1"}],
                "pending_requests": [],
            }
        ),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert late_dup_call.returncode == 1
    assert json.loads(late_dup_call.stdout)["message"] == "dispatch_not_inflight"
    exp_comp_doc = [x for x in experience.list_experiences(store, repo) if x["id"] == exp_comp][0]
    assert exp_comp_doc["state"] == "active"

    # 8. Deterministic extraction rejects 1-to-1 lossy git paths (`" score"` / `"score\\sub"`) and invalid declared write_scopes (`R7-P2-01`)!
    orig_git_raw = extract._git_raw_changed_paths
    try:
        extract._git_raw_changed_paths = lambda *_a, **_kw: [" score"]
        assert (
            extract.build_deterministic_experience(
                repo_root=str(repo.resolve()),
                role="worker",
                config=router.profile_fingerprint(prof),
                source={"candidate_sha": "a" * 40, "evidence_digest": "b" * 64, "goal_id": "g1", "task_id": "t1"},
                task_row={"subject": "Fix recovery", "description": "Persist intent", "write_scopes": ["score"], "base_commit": "c" * 40},
                rejected_attempt=None,
                challenge_pair=None,
            )
            is None
        )
        extract._git_raw_changed_paths = lambda *_a, **_kw: ["score"]
        assert (
            extract.build_deterministic_experience(
                repo_root=str(repo.resolve()),
                role="worker",
                config=router.profile_fingerprint(prof),
                source={"candidate_sha": "a" * 40, "evidence_digest": "b" * 64, "goal_id": "g1", "task_id": "t1"},
                task_row={"subject": "Fix recovery", "description": "Persist intent", "write_scopes": [":invalid"], "base_commit": "c" * 40},
                rejected_attempt=None,
                challenge_pair=None,
            )
            is None
        )
    finally:
        extract._git_raw_changed_paths = orig_git_raw

    # 9. Lossless scope validation across whitespace, backslashes, traversal, and mixed valid/invalid lists (`R8-P1-05`)!
    active_exp_doc = [x for x in experience.list_experiences(store, repo) if x["id"] == exp_comp][0]
    for bad_scopes in ([" score"], ["score "], ["score\\sub"], ["x/../score"], ["./score"], ["score", " other"]):
        bad_hit = retrieval.score_experience_for_task(
            active_exp_doc,
            {
                "task_id": "t-bad-scope",
                "kind": "code",
                "subject": "Fix recovery regression in score",
                "description": "Persist delivery intent atomically",
                "write_scopes": bad_scopes,
            },
        )
        assert bad_hit["score"] == 0.0 and bad_hit["reason"] == "invalid_task_write_scopes", bad_scopes
        orig_git_raw2 = extract._git_raw_changed_paths
        try:
            extract._git_raw_changed_paths = lambda *_a, **_kw: ["score"]
            assert (
                extract.build_deterministic_experience(
                    repo_root=str(repo.resolve()),
                    role="worker",
                    config=router.profile_fingerprint(prof),
                    source={"candidate_sha": "a" * 40, "evidence_digest": "b" * 64, "goal_id": "g1", "task_id": "t1"},
                    task_row={"subject": "Fix recovery", "description": "Persist intent", "write_scopes": bad_scopes, "base_commit": "c" * 40},
                    rejected_attempt=None,
                    challenge_pair=None,
                )
                is None
            )
        finally:
            extract._git_raw_changed_paths = orig_git_raw2

    # 10. Batched consecutive-failure retirement (`[failed, failed, verified]`, `R8-P1-03`):
    # Two consecutive failures followed by a concurrent third verified completion BEFORE audit MUST still retire!
    for idx_u, out_u in enumerate(("failed", "failed", "verified")):
        experience.record_experience_use(
            store,
            repo=repo,
            dispatch=f"batch-u-{idx_u}",
            experience_id=exp_comp,
            role="worker",
            goal_id=g_done["goal_id"],
            task_id=t_done["task_id"],
            config=router.profile_fingerprint(prof),
            prompt_text="body",
            phase="loaded",
            outcome=out_u,
            deployed_mode="skill_tool",
        )
    experience.audit_repo_experiences(store, repo)
    exp_comp_after_batch = [x for x in experience.list_experiences(store, repo) if x["id"] == exp_comp][0]
    assert exp_comp_after_batch["state"] == "disabled"
    assert exp_comp_after_batch["reason"] == "consecutive_failures"


def test_concurrent_cold_start_candidates_require_reevaluation_when_incumbent_changes(repo: Path) -> None:
    """Two cold-start candidates A and B in the same family qualify against empty baseline (`incumbent_id=None`).
    Once A reaches `active`, B is automatically demoted to `candidate` (`stale_incumbent_reevaluation_required`)
    and CANNOT advance without re-evaluation against A (`R8-P1-01`).
    """
    store, _gid, prof = _create_repair_delivery(repo)
    (exp_a,) = experience.extract_experiences(store, repo)["created"]
    (exp_b,) = experience.extract_experiences(
        store,
        repo,
        capability_binding={
            "capability": "recovery.ledger.v1",
            "spec": {"require_intent_before_effect": True, "max_pending_intents": 0},
        },
    )["created"]

    # Both A and B qualify at cold start (no active incumbent yet -> incumbent_id=None)!
    _qualify_experience_with_trusted_trial(store, repo, exp_a, mode="skill")
    _qualify_experience_with_trusted_trial(store, repo, exp_b, mode="skill")
    experience.transition_experience(store, repo, exp_a, target_state="shadow")
    experience.transition_experience(store, repo, exp_b, target_state="shadow")

    task = {
        "task_id": "t-race",
        "kind": "code",
        "subject": "Fix recovery regression in score",
        "description": "Persist delivery intent atomically",
        "write_scopes": ["score"],
    }
    retrieval.retrieve_experience(store, repo, task, role="worker", profile=prof, goal_id="g-r1", dispatch_id="d-r1")
    # Note: g-r1 ALSO recorded a Generation-1 shadow observation for exp_b!
    evaluation.advance_experience_rollout(store, repo, exp_a)
    _record_verified_worker_canary_hit(store, repo, exp_a, prof, task, "ra10")
    evaluation.advance_experience_rollout(store, repo, exp_a)
    _record_verified_worker_canary_hit(store, repo, exp_a, prof, task, "ra25")
    evaluation.advance_experience_rollout(store, repo, exp_a)
    _record_verified_worker_canary_hit(store, repo, exp_a, prof, task, "ra50")
    # Now A promotes to active! B's cold-start trial is immediately stale!
    evaluation.advance_experience_rollout(store, repo, exp_a)

    states = {x["id"]: x for x in experience.list_experiences(store, repo)}
    assert states[exp_a]["state"] == "active"
    assert states[exp_b]["state"] == "candidate"
    assert states[exp_b]["reason"] == "stale_incumbent_reevaluation_required"

    with pytest.raises(ValueError, match="stale_incumbent_comparison|illegal_experience_state_transition"):
        experience.transition_experience(store, repo, exp_b, target_state="shadow")

    # `R9-P1-01`: Incomplete trial record omitting `recommended_arm` / `experience_body_sha256` / incumbent fields MUST be rejected!
    repo_root = str(repo.resolve())
    with store._tx() as conn:
        bad_digest = contracts.digest(["incomplete-trial", exp_b])
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.20,0.05,?,?,?)",
            (repo_root, bad_digest, exp_b, time.time(), time.time() + 60.0, json.dumps({"mode": "trusted", "passed": True, "incumbent_id": exp_a})),
        )
        with pytest.raises(ValueError, match="missing_trusted_trial|stale_incumbent_comparison"):
            experience._apply_transition_in_conn(
                conn, repo_root, exp_b, target_state="qualified", allow_candidate_qualify=True, deployed_mode="skill"
            )

    # `R9-P1-02`: Requalifying B against active incumbent A and re-entering `shadow` MUST NOT reuse Generation-1 shadow observations!
    time.sleep(0.01)
    _qualify_experience_with_trusted_trial(store, repo, exp_b, mode="skill")
    experience.transition_experience(store, repo, exp_b, target_state="shadow")
    with pytest.raises(ValueError, match="insufficient_shadow_observations"):
        evaluation.advance_experience_rollout(store, repo, exp_b)

    # Only after earning a fresh Generation-2 shadow observation can B advance to 10% canary!
    retrieval.retrieve_experience(store, repo, task, role="worker", profile=prof, goal_id="g-r2", dispatch_id="d-r2")
    c10_b = evaluation.advance_experience_rollout(store, repo, exp_b)
    assert c10_b["state"] == "canary" and c10_b["canary_percent"] == 10

    # `R10-P1-06`: Linked Git worktree project isolation — `kapi learn stop --repo <linked_wt>`
    # MUST operate ONLY on `<linked_wt>` and NEVER disable learning on the main repository!
    import subprocess
    import sys
    from test_v3_contracts import git

    linked_wt = repo.parent / "linked_project_wt"
    git(repo, "worktree", "add", "-b", "linked-proj-branch", str(linked_wt), "HEAD")
    # Keep the CLI's default goal database out of the real home directory.
    iso_env = {**os.environ, "HOME": str(repo.parent / "linked_home")}
    subprocess.run(
        [sys.executable, "-m", "kapi.cli", "learn", "enable", "--repo", str(linked_wt), "--profile", prof.name, "--total", "1.0"],
        capture_output=True,
        text=True,
        timeout=15,
        env=iso_env,
        check=True,
    )
    subprocess.run(
        [sys.executable, "-m", "kapi.cli", "learn", "stop", "--repo", str(linked_wt)],
        capture_output=True,
        text=True,
        timeout=15,
        env=iso_env,
        check=True,
    )
    # Main repo learning MUST still be active!
    assert learn.status(store, str(repo.resolve()))["enabled"] is True
    linked_status = subprocess.run(
        [sys.executable, "-m", "kapi.cli", "learn", "status", "--repo", str(linked_wt)],
        capture_output=True,
        text=True,
        timeout=15,
        env=iso_env,
        check=True,
    )
    assert json.loads(linked_status.stdout)["enabled"] is False


def test_raising_worker_rollback_multiple_initial_plan_offers_and_incumbent_drift_resilience(repo: Path) -> None:
    """Verify Round 13 invariants (`R13-P1-03`, `R13-P1-04`, `R13-P1-05`):
    1. `R13-P1-03`: Worker dispatches that raise an exception after `learning.inject` (`phase='matched'`)
       are observed/recovered and trigger `consecutive_failures` rollback after two terminal failed attempts.
    2. `R13-P1-04`: Multiple `learning.initial_plan` previews across advancing `goal.revision` values on ONE
       contract-bound goal supersede earlier drafts (`phase='not_sent'`) so aborting that single goal NEVER
       manufactures `consecutive_failures` (nor double-counts verified canary usage).
    3. `R13-P1-05`: Active incumbent content-digest drift does NOT abort `audit_experiences` when a same-family
       challenger exists; the drifted incumbent is cleanly retired and the stale challenger is demoted.
    """
    import hashlib
    from kapi.v3 import daemon
    from test_v3_delivery import add, start

    store, _gid, prof = _create_repair_delivery(repo)
    (exp_w,) = experience.extract_experiences(store, repo)["created"]
    _qualify_experience_with_trusted_trial(store, repo, exp_w, mode="skill")
    with store._tx() as conn:
        conn.execute(
            "UPDATE learn_experiences SET state='active', canary_percent=100, activated=? WHERE project=? AND id=?",
            (time.time(), str(repo.resolve()), exp_w),
        )

    # 1. `R13-P1-03`: Two worker dispatches raising RuntimeError after injection -> immediate `consecutive_failures`!
    def raising_worker(profile, *, prompt: str, cwd: Path, **kw):
        assert "Project Experience" in prompt
        raise RuntimeError("adapter transport disconnected mid-stream")

    for r_idx in range(2):
        gw = store.create_goal(
            title=f"Fix recovery outbox raising worker {r_idx}",
            objective="Persist delivery intent atomically in score",
            repo_root=str(repo.resolve()),
            oracle_cmd="python3 judge.py",
            generator_profile=prof.name,
            verifier_profile="qwen" if prof.name != "qwen" else "deepseek",
        )
        store.add_task(
            gw["goal_id"],
            subject="Fix recovery regression in score",
            description="Persist delivery intent atomically in score",
            write_scopes=["score"],
        )
        with pytest.raises(RuntimeError, match="adapter transport disconnected"):
            daemon.run_tick(
                store,
                gw["goal_id"],
                dispatch_fn=raising_worker,
                replan_fn=None,
                use_worktree=False,
            )

    w_after = [x for x in experience.list_experiences(store, repo) if x["id"] == exp_w][0]
    assert w_after["state"] == "disabled"
    assert w_after["reason"] == "consecutive_failures"

    # 2. `R13-P1-04`: Multiple `initial_plan` offers across revisions on ONE goal -> at most ONE planner observation!
    store_p, prof_p = store, prof
    learn.configure(store_p, repo, profile=prof_p, role="planner", total=2.0)
    (exp_p,) = experience.extract_experiences(store_p, repo)["created"]
    _qualify_experience_with_trusted_trial(store_p, repo, exp_p, mode="skill")
    with store_p._tx() as conn:
        conn.execute(
            "UPDATE learn_experiences SET state='active', canary_percent=100, activated=? WHERE project=? AND id=?",
            (time.time(), str(repo.resolve()), exp_p),
        )

    options = dict(
        base_branch="main",
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=30,
    )
    contract = contracts.compile_contract(repo, "export", write_scopes=["score"], **options)
    gp = store_p.create_goal(
        title="Fix delivery intent outbox recovery on crash in score (multi-preview)",
        objective="Persist delivery intent atomically and reconcile outbox score recovery on crash",
        repo_root=str(repo.resolve()),
        contract=contract,
        generator_profile=prof_p.name,
        profile_hash=router.profile_fingerprint(prof_p),
        verifier_profile="qwen" if prof_p.name != "qwen" else "deepseek",
        request_id="req-multi-preview",
        **options,
    )
    off1 = learn.initial_plan(store_p, repo, gp["goal_id"], prof_p)
    assert off1["reason"] == "offered"
    add(store_p, gp["goal_id"], "Fix score outbox step 1", contract["scenario_ids"][1:], write_scopes=["score"])
    off2 = learn.initial_plan(store_p, repo, gp["goal_id"], prof_p)
    assert off2["reason"] == "offered"
    start(store_p, gp["goal_id"])
    g_fresh = store_p.get_goal(gp["goal_id"])
    store_p.update_goal_phase(
        gp["goal_id"],
        expected_revision=g_fresh["revision"],
        phase="aborted",
        blocked_code="cancelled",
        blocked_message="single aborted goal",
    )
    experience.audit_repo_experiences(store_p, repo)
    p_after = [x for x in experience.list_experiences(store_p, repo) if x["id"] == exp_p][0]
    assert p_after["state"] == "active", p_after
    with store_p._ro() as conn:
        phases = [
            (r["phase"], r["outcome"])
            for r in conn.execute(
                "SELECT phase, outcome FROM learn_experience_uses WHERE project=? AND goal_id=? ORDER BY rowid ASC",
                (str(repo.resolve()), gp["goal_id"]),
            )
        ]
    assert phases == [("not_sent", "unknown"), ("loaded", "failed")]

    # 3. `R13-P1-05`: Corrupted active incumbent payload + same-family challenger MUST NOT crash `audit_experiences`!
    base_p_doc = [x for x in experience.list_experiences(store_p, repo) if x["id"] == exp_p][0]
    chal_raw = {
        **base_p_doc,
        "remedy": "Challenger planner decomposition for `score` outbox recovery",
    }
    for k_drop in ("id", "family", "body", "estimated_tokens", "state", "canary_percent", "deployed_mode", "reason", "parent"):
        chal_raw.pop(k_drop, None)
    chal_doc = extract.validate_experience_payload(chal_raw, allowed_evidence_refs=set(chal_raw["evidence_refs"]))
    chal_id = chal_doc["id"]
    now_c = time.time()
    chal_tr_dig, chal_trial = _make_sealed_v5_trial(
        repo,
        chal_doc,
        recommended_arm="skill",
        reserved_usd=0.20,
        actual_usd=0.05,
        worker_config=router.profile_fingerprint(prof_p),
        incumbent_id=exp_p,
        incumbent_mode="skill",
        incumbent_body_sha256=hashlib.sha256(base_p_doc["body"].encode("utf-8")).hexdigest(),
        case_ids=["c-drift-1"],
        holdouts=["h-drift-1"],
        run_nonce="drift-chal",
    )
    with store_p._tx() as conn:
        conn.execute(
            """INSERT INTO learn_experiences(
                   project, id, family, kind, payload, state, canary_percent,
                   deployed_mode, parent, prior_state, prior_canary_percent,
                   created, activated, reason
               ) VALUES (?,?,?,?,?,'canary',10,'skill',?,NULL,0,?,?,'')""",
            (str(repo.resolve()), chal_id, chal_doc["family"], chal_doc["kind"], json.dumps(chal_doc, sort_keys=True), exp_p, now_c, now_c),
        )
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.20,0.05,?,?,?)",
            (str(repo.resolve()), chal_tr_dig, chal_id, now_c, now_c + 60.0, json.dumps(chal_trial)),
        )
        # Tamper active incumbent payload in SQLite to trigger `experience_content_drift`
        drifted = {**base_p_doc, "body": base_p_doc["body"] + "\nTAMPERED"}
        conn.execute(
            "UPDATE learn_experiences SET payload=? WHERE project=? AND id=?",
            (json.dumps(drifted), str(repo.resolve()), exp_p),
        )

    audit_actions = experience.audit_repo_experiences(store_p, repo)
    assert any(a["id"] == exp_p and a["reason"] == "experience_content_drift" for a in audit_actions), audit_actions
    by_id = {x["id"]: x for x in experience.list_experiences(store_p, repo)}
    assert by_id[exp_p]["state"] == "disabled"
    assert by_id[exp_p]["reason"] == "experience_content_drift"
    assert by_id[chal_id]["state"] == "candidate"

    # 4. `R14-P1-02`: Re-offering an experience at the SAME `goal.revision` after temporary `not_sent` supersession
    # MUST reactivate the row to `phase='offered'` via conditional UPSERT!
    _qualify_experience_with_trusted_trial(store_p, repo, chal_id, mode="skill")
    with store_p._tx() as conn:
        conn.execute(
            "UPDATE learn_experiences SET state='active', canary_percent=100, activated=? WHERE project=? AND id=?",
            (time.time(), str(repo.resolve()), chal_id),
        )
    gp_re = store_p.create_goal(
        title="Fix delivery intent outbox recovery on crash in score (same-rev reoffer)",
        objective="Persist delivery intent atomically and reconcile outbox score recovery on crash",
        repo_root=str(repo.resolve()),
        contract=contract,
        generator_profile=prof_p.name,
        profile_hash=router.profile_fingerprint(prof_p),
        verifier_profile="qwen" if prof_p.name != "qwen" else "deepseek",
        request_id="req-same-rev-reoffer",
        **options,
    )
    assert learn.initial_plan(store_p, repo, gp_re["goal_id"], prof_p)["reason"] == "offered"
    with store_p._tx() as conn:
        conn.execute("UPDATE learn_experiences SET state='qualified' WHERE project=? AND id=?", (str(repo.resolve()), chal_id))
    assert learn.initial_plan(store_p, repo, gp_re["goal_id"], prof_p)["reason"] == "no_eligible_version"
    with store_p._tx() as conn:
        conn.execute("UPDATE learn_experiences SET state='active' WHERE project=? AND id=?", (str(repo.resolve()), chal_id))
    assert learn.initial_plan(store_p, repo, gp_re["goal_id"], prof_p)["reason"] == "offered"
    with store_p._ro() as conn:
        re_phase = conn.execute(
            "SELECT phase FROM learn_experience_uses WHERE project=? AND goal_id=? AND experience_id=?",
            (str(repo.resolve()), gp_re["goal_id"], chal_id),
        ).fetchone()["phase"]
    assert re_phase == "offered"

    # 5. `R14-P1-05` & `R14-P2-02`: Trusted-trial validation rejects explicit incomplete billing / floor > reserved,
    # AND rollback skips a retired parent whose trusted trial was invalidated!
    bad_inc_raw = {
        **chal_doc,
        "remedy": "Parent planner variant with invalidated incomplete billing trial on `score`",
    }
    for k_drop in ("id", "family", "body", "estimated_tokens"):
        bad_inc_raw.pop(k_drop, None)
    bad_inc_doc = extract.validate_experience_payload(bad_inc_raw, allowed_evidence_refs=set(bad_inc_raw["evidence_refs"]))
    bad_inc_id = bad_inc_doc["id"]
    bad_trial_doc = {
        "mode": "trusted",
        "passed": True,
        "reason": "passed",
        "recommended_arm": "skill",
        "worker_config": router.profile_fingerprint(prof_p),
        "experience_id": bad_inc_id,
        "experience_body_sha256": hashlib.sha256(bad_inc_doc["body"].encode("utf-8")).hexdigest(),
        "incumbent_id": None,
        "incumbent_mode": None,
        "incumbent_body_sha256": None,
        "cost_complete": False,
        "usage_source": "reserved",
        "known_lower_bound_usd": 0.90,
        "case_ids": ["c-bad-tb"],
        "holdouts": ["h-bad-tb"],
    }
    with store_p._tx() as conn:
        conn.execute(
            """INSERT INTO learn_experiences(
                   project, id, family, kind, payload, state, canary_percent,
                   deployed_mode, parent, prior_state, prior_canary_percent,
                   created, activated, reason
               ) VALUES (?,?,?,?,?,'retired',0,'skill',NULL,'active',100,?,?,'replaced')""",
            (str(repo.resolve()), bad_inc_id, bad_inc_doc["family"], bad_inc_doc["kind"], json.dumps(bad_inc_doc, sort_keys=True), now_c, now_c),
        )
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.40,0.02,?,?,?)",
            (str(repo.resolve()), contracts.digest(["bad-tb", bad_inc_id]), bad_inc_id, now_c, now_c + 60.0, json.dumps(bad_trial_doc)),
        )
        bad_row = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?", (str(repo.resolve()), bad_inc_id)
        ).fetchone()
        assert experience._trusted_trial_status_in_conn(conn, str(repo.resolve()), bad_row, check_incumbent=False) == "missing_trusted_trial"
        assert experience.evaluated_worker_config_in_conn(conn, str(repo.resolve()), bad_row) is None
        conn.execute(
            "UPDATE learn_experiences SET parent=? WHERE project=? AND id=?",
            (bad_inc_id, str(repo.resolve()), chal_id),
        )

    # Trigger rollback on `chal_id` -> invalidated retired parent `bad_inc_id` MUST NOT be restored to `active`!
    experience.transition_experience(store_p, repo, chal_id, target_state="disabled", reason="manual_test_rollback")
    by_id_rb = {x["id"]: x for x in experience.list_experiences(store_p, repo)}
    assert by_id_rb[chal_id]["state"] == "disabled"
    assert by_id_rb[bad_inc_id]["state"] == "disabled"
    assert by_id_rb[bad_inc_id]["reason"] == "missing_trusted_trial"

    # 6. `R14-P2-01`: Orphaned `phase='matched'` worker rows from preflight skips (`missing required API key env var`)
    # MUST convert to `not_sent` rather than `loaded/failed` and MUST NOT retire a healthy active experience!
    learn.configure(store_p, repo, profile=prof, role="worker", total=2.0)
    healthy_raw = {
        **chal_doc,
        "role": "worker",
        "remedy": "Healthy worker recovery variant on `score` protected against preflight skips",
    }
    for k_drop in ("id", "family", "body", "estimated_tokens"):
        healthy_raw.pop(k_drop, None)
    healthy_doc = extract.validate_experience_payload(healthy_raw, allowed_evidence_refs=set(healthy_raw["evidence_refs"]))
    healthy_id = healthy_doc["id"]
    h_tr_dig, h_trial = _make_sealed_v5_trial(
        repo,
        healthy_doc,
        recommended_arm="skill",
        reserved_usd=0.20,
        actual_usd=0.04,
        case_ids=["c-hlth"],
        holdouts=["h-hlth"],
        run_nonce="hlth",
    )
    with store_p._tx() as conn:
        conn.execute(
            """INSERT INTO learn_experiences(
                   project, id, family, kind, payload, state, canary_percent,
                   deployed_mode, parent, prior_state, prior_canary_percent,
                   created, activated, reason
               ) VALUES (?,?,?,?,?,'active',100,'skill',NULL,NULL,0,?,?,'')""",
            (str(repo.resolve()), healthy_id, healthy_doc["family"], healthy_doc["kind"], json.dumps(healthy_doc, sort_keys=True), now_c, now_c),
        )
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.20,0.04,?,?,?)",
            (str(repo.resolve()), h_tr_dig, healthy_id, now_c, now_c + 60.0, json.dumps(h_trial)),
        )
    for pf_i in range(2):
        g_pf = store_p.create_goal(
            title=f"Preflight skip orphan probe {pf_i}",
            objective="Ensure preflight skip orphan matched row becomes not_sent",
            repo_root=str(repo.resolve()),
            oracle_cmd="python3 judge.py",
            generator_profile=prof.name,
            verifier_profile="qwen" if prof.name != "qwen" else "deepseek",
        )
        t_pf = store_p.add_task(g_pf["goal_id"], subject="Fix score", description="Desc", write_scopes=["score"])
        att_pf = store_p.reserve_attempt(
            goal_id=g_pf["goal_id"],
            task_id=t_pf["task_id"],
            provider=prof.name,
            model=prof.model,
            estimated_max_usd=0.05,
            generator_vendor=router.canonical_profile_identity(prof),
        )
        store_p.fail_attempt(
            attempt_id=att_pf["attempt_id"],
            reason="missing required API key env var: TEST_KEY",
            actual_usd=0.0,
        )
        experience.record_experience_use(
            store_p,
            repo=repo,
            dispatch=att_pf["attempt_id"],
            experience_id=healthy_id,
            role="worker",
            goal_id=g_pf["goal_id"],
            task_id=t_pf["task_id"],
            config=router.profile_fingerprint(prof),
            prompt_text=healthy_doc["body"],
            phase="matched",
        )
    experience.audit_repo_experiences(store_p, repo)
    by_id_pf = {x["id"]: x for x in experience.list_experiences(store_p, repo)}
    assert by_id_pf[healthy_id]["state"] == "active"
    with store_p._ro() as conn:
        pf_phases = [
            r["phase"]
            for r in conn.execute(
                "SELECT phase FROM learn_experience_uses WHERE project=? AND experience_id=?",
                (str(repo.resolve()), healthy_id),
            )
        ]
    assert pf_phases == ["not_sent", "not_sent"]

    # 7. `R15-P2-02`: Preventive turn-stop message `"stopped before next turn to stay within budget ..."`
    # (`budget_violation=False`) is an ordinary `'failed'` attempt, NEVER a single-attempt `runtime_cost_overrun`!
    g_prev = store_p.create_goal(
        title="Preventive budget stop probe",
        objective="Ensure stay within budget stop does not trigger runtime_cost_overrun",
        repo_root=str(repo.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=prof.name,
        verifier_profile="qwen" if prof.name != "qwen" else "deepseek",
    )
    t_prev = store_p.add_task(g_prev["goal_id"], subject="Fix score", description="Desc", write_scopes=["score"])
    att_prev = store_p.reserve_attempt(
        goal_id=g_prev["goal_id"],
        task_id=t_prev["task_id"],
        provider=prof.name,
        model=prof.model,
        estimated_max_usd=0.05,
        generator_vendor=router.canonical_profile_identity(prof),
    )
    store_p.fail_attempt(
        attempt_id=att_prev["attempt_id"],
        reason="stopped before next turn to stay within budget (0.040000 / 0.050000 USD)",
        actual_usd=0.04,
    )
    experience.record_experience_use(
        store_p,
        repo=repo,
        dispatch=att_prev["attempt_id"],
        experience_id=healthy_id,
        role="worker",
        goal_id=g_prev["goal_id"],
        task_id=t_prev["task_id"],
        config=router.profile_fingerprint(prof),
        prompt_text=healthy_doc["body"],
        phase="loaded",
    )
    experience.audit_repo_experiences(store_p, repo)
    by_id_prev = {x["id"]: x for x in experience.list_experiences(store_p, repo)}
    assert by_id_prev[healthy_id]["state"] == "active"
    with store_p._ro() as conn:
        prev_out = conn.execute(
            "SELECT outcome FROM learn_experience_uses WHERE project=? AND dispatch=?",
            (str(repo.resolve()), att_prev["attempt_id"]),
        ).fetchone()["outcome"]
    assert prev_out == "failed"

    # 8. `R15-P1-03`: Un-adopted `initial_plan` offer across task additions (or superseded when `initial_plan`
    # returns `no_eligible_version`) MUST transition to `phase='not_sent'` and NOT advance canary rollout,
    # whereas passing `adopted_offer=off["offer_id"]` binds the adopted offer and advances canary on verification!
    from kapi.v3 import policy as _policy

    learn.configure(store_p, repo, profile=prof_p, role="planner", total=2.0)
    adopt_raw = {
        **chal_doc,
        "role": "planner",
        "remedy": "Adopted-offer planner canary variant for `score` outbox recovery",
    }
    for k_drop in ("id", "family", "body", "estimated_tokens"):
        adopt_raw.pop(k_drop, None)
    adopt_doc = extract.validate_experience_payload(adopt_raw, allowed_evidence_refs=set(adopt_raw["evidence_refs"]))
    adopt_id = adopt_doc["id"]
    ad_tr_dig, ad_trial = _make_sealed_v5_trial(
        repo,
        adopt_doc,
        recommended_arm="skill",
        reserved_usd=0.20,
        actual_usd=0.04,
        worker_config=router.profile_fingerprint(prof_p),
        case_ids=["c-adpt"],
        holdouts=["h-adpt"],
        run_nonce="adpt",
    )
    with store_p._tx() as conn:
        conn.execute(
            """INSERT INTO learn_experiences(
                   project, id, family, kind, payload, state, canary_percent,
                   deployed_mode, parent, prior_state, prior_canary_percent,
                   created, activated, reason
               ) VALUES (?,?,?,?,?,'canary',10,'skill',NULL,NULL,0,?,?,'')""",
            (str(repo.resolve()), adopt_id, adopt_doc["family"], adopt_doc["kind"], json.dumps(adopt_doc, sort_keys=True), now_c, now_c),
        )
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.20,0.04,?,?,?)",
            (str(repo.resolve()), ad_tr_dig, adopt_id, now_c, now_c + 60.0, json.dumps(ad_trial)),
        )

    def _find_offered_planner_goal(prefix: str) -> tuple[str, dict]:
        for idx_o in range(400):
            g_o = store_p.create_goal(
                title=f"Fix delivery intent outbox recovery on crash in score ({prefix}-{idx_o})",
                objective="Persist delivery intent atomically and reconcile outbox score recovery on crash",
                repo_root=str(repo.resolve()),
                contract=contract,
                generator_profile=prof_p.name,
                profile_hash=router.profile_fingerprint(prof_p),
                verifier_profile="qwen" if prof_p.name != "qwen" else "deepseek",
                request_id=f"req-{prefix}-{idx_o}",
                **options,
            )
            off_o = learn.initial_plan(store_p, repo, g_o["goal_id"], prof_p)
            if off_o.get("reason") == "offered" and off_o.get("skill") == f"exp:{adopt_id}":
                return g_o["goal_id"], off_o
        raise AssertionError("failed to hit 10% planner canary bucket")

    # 8a. Offer generated at rev=0, tasks added (rev -> 1), goal started WITHOUT `adopted_offer` and verified ->
    # offer becomes `not_sent` and CANNOT advance canary!
    gid_unad, off_unad = _find_offered_planner_goal("unadopted")
    assert off_unad["offer_id"].startswith("plan-")
    add(store_p, gid_unad, "Unadopted manual plan step", contract["scenario_ids"][1:], write_scopes=["score"])
    start(store_p, gid_unad)
    with store_p._tx() as conn:
        conn.execute(
            "UPDATE goals SET phase='verified', final_json=? WHERE goal_id=?",
            (json.dumps({"receipt": {"passed": True}}), gid_unad),
        )
    with pytest.raises(ValueError, match="insufficient_canary_observations"):
        evaluation.advance_experience_rollout(store_p, repo, adopt_id)
    with store_p._ro() as conn:
        unad_phase = conn.execute(
            "SELECT phase FROM learn_experience_uses WHERE project=? AND dispatch=?",
            (str(repo.resolve()), off_unad["offer_id"]),
        ).fetchone()["phase"]
    assert unad_phase == "not_sent"

    # 8b. Offer generated at rev=0, tasks added (rev -> 1), goal started WITH `adopted_offer=off_ad["offer_id"]`
    # and verified -> offer upgrades to `loaded/verified` and advances canary from 10% to 25%!
    gid_ad, off_ad = _find_offered_planner_goal("adopted")
    add(store_p, gid_ad, "Adopted plan step", contract["scenario_ids"][1:], write_scopes=["score"])
    with store_p._ro() as conn:
        ad_digest = _policy.plan_digest(conn, gid_ad)
    store_p.start(gid_ad, ad_digest, "seal-adopted", adopted_offer=off_ad["offer_id"])
    with store_p._tx() as conn:
        conn.execute(
            "UPDATE goals SET phase='verified', final_json=? WHERE goal_id=?",
            (json.dumps({"receipt": {"passed": True}}), gid_ad),
        )
    adv_ad = evaluation.advance_experience_rollout(store_p, repo, adopt_id)
    assert adv_ad["state"] == "canary" and adv_ad["canary_percent"] == 25

    # 9. `R16-P2-01`: Legacy `learn_uses` planner offers are superseded symmetrically when replaced by a 5.0
    # experience offer or rejected via `adopted_offer="none"`, blocking stale adoption and clearing assisted-goal attribution!
    from kapi.v3 import outcomes as _outcomes
    from kapi.v3.store import ConflictError as _ConflictError

    g_leg_sup = store_p.create_goal(
        title="Legacy planner offer supersession probe",
        objective="Ensure superseded legacy planner offer cannot be adopted or attributed",
        repo_root=str(repo.resolve()),
        contract=contract,
        generator_profile=prof_p.name,
        profile_hash=router.profile_fingerprint(prof_p),
        verifier_profile="qwen" if prof_p.name != "qwen" else "deepseek",
        request_id="req-leg-sup-r16",
        **options,
    )
    leg_disp_id = "plan-" + contracts.digest([g_leg_sup["goal_id"], "legacy-sk-1", g_leg_sup["revision"]])
    with store_p._tx() as conn:
        for stmt_t in learn._TABLES:
            conn.execute(stmt_t)
        conn.execute(
            "INSERT INTO learn_matches VALUES (?,?,?,'planner',?,'recovery','matched','legacy-sk-1',?)",
            (str(repo.resolve()), g_leg_sup["goal_id"], "", router.profile_fingerprint(prof_p), now_c),
        )
        conn.execute(
            "INSERT INTO learn_uses VALUES (?,?,?,'planner',?,NULL,?,'sha-leg','offered','unknown',NULL,?)",
            (str(repo.resolve()), leg_disp_id, "legacy-sk-1", g_leg_sup["goal_id"], router.profile_fingerprint(prof_p), now_c),
        )
    add(store_p, g_leg_sup["goal_id"], "Manual unassisted step", contract["scenario_ids"][1:], write_scopes=["score"])
    with store_p._ro() as conn:
        leg_sup_digest = _policy.plan_digest(conn, g_leg_sup["goal_id"])
    store_p.start(g_leg_sup["goal_id"], leg_sup_digest, "seal-leg-none", adopted_offer="none")
    with store_p._ro() as conn:
        leg_phase = conn.execute(
            "SELECT phase FROM learn_uses WHERE project=? AND dispatch=?",
            (str(repo.resolve()), leg_disp_id),
        ).fetchone()["phase"]
        assert leg_phase == "not_sent"
        assert g_leg_sup["goal_id"] not in learn._assisted_goals(conn, str(repo.resolve()))
    assert _outcomes.project_goal_outcome(store_p, g_leg_sup["goal_id"])["artifacts_selected"] == []

    # Also verify a legacy offer superseded when a 5.0 active planner experience is subsequently offered CANNOT be adopted!
    with store_p._tx() as conn:
        conn.execute(
            "UPDATE learn_experiences SET state='active', canary_percent=100 WHERE project=? AND id=?",
            (str(repo.resolve()), adopt_id),
        )
    g_leg_exp = store_p.create_goal(
        title="Fix delivery intent outbox recovery on crash in score (legacy superseded by exp)",
        objective="Persist delivery intent atomically and reconcile outbox score recovery on crash",
        repo_root=str(repo.resolve()),
        contract=contract,
        generator_profile=prof_p.name,
        profile_hash=router.profile_fingerprint(prof_p),
        verifier_profile="qwen" if prof_p.name != "qwen" else "deepseek",
        request_id="req-leg-exp-sup-r16",
        **options,
    )
    leg_disp_2 = "plan-" + contracts.digest([g_leg_exp["goal_id"], "legacy-sk-1", g_leg_exp["revision"]])
    with store_p._tx() as conn:
        conn.execute(
            "INSERT INTO learn_uses VALUES (?,?,?,'planner',?,NULL,?,'sha-leg2','offered','unknown',NULL,?)",
            (str(repo.resolve()), leg_disp_2, "legacy-sk-1", g_leg_exp["goal_id"], router.profile_fingerprint(prof_p), now_c),
        )
    exp_off_new = learn.initial_plan(store_p, repo, g_leg_exp["goal_id"], prof_p)
    assert exp_off_new["reason"] == "offered"
    add(store_p, g_leg_exp["goal_id"], "Adopted exp step", contract["scenario_ids"][1:], write_scopes=["score"])
    with store_p._ro() as conn:
        leg_exp_digest = _policy.plan_digest(conn, g_leg_exp["goal_id"])
    with pytest.raises(_ConflictError, match="unknown or superseded adopted_offer"):
        store_p.start(g_leg_exp["goal_id"], leg_exp_digest, "seal-stale-leg", adopted_offer=leg_disp_2)

    # 10. `R16-P2-02`: A restored incumbent whose last historical dispatch occurred >30 days ago MUST use its
    # fresh reactivation timestamp (`activated`) so the next audit does NOT immediately disable it as `'idle'`!
    old_parent_raw = {
        **adopt_doc,
        "remedy": "Restored incumbent planner experience with 45-day-old historical dispatch on `score`",
    }
    for k_drop in ("id", "family", "body", "estimated_tokens"):
        old_parent_raw.pop(k_drop, None)
    old_parent_doc = extract.validate_experience_payload(old_parent_raw, allowed_evidence_refs=set(old_parent_raw["evidence_refs"]))
    old_parent_id = old_parent_doc["id"]
    old_ts = time.time() - 45 * learn.DAY
    op_tr_dig, op_trial = _make_sealed_v5_trial(
        repo,
        old_parent_doc,
        recommended_arm="skill",
        reserved_usd=0.20,
        actual_usd=0.04,
        worker_config=router.profile_fingerprint(prof_p),
        case_ids=["c-old-p"],
        holdouts=["h-old-p"],
        run_nonce="old-p",
    )
    with store_p._tx() as conn:
        conn.execute(
            """INSERT INTO learn_experiences(
                   project, id, family, kind, payload, state, canary_percent,
                   deployed_mode, parent, prior_state, prior_canary_percent,
                   created, activated, reason
               ) VALUES (?,?,?,?,?,'retired',0,'skill',NULL,'active',100,?,?,'replaced')""",
            (str(repo.resolve()), old_parent_id, old_parent_doc["family"], old_parent_doc["kind"], json.dumps(old_parent_doc, sort_keys=True), old_ts, old_ts),
        )
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.20,0.04,?,?,?)",
            (str(repo.resolve()), op_tr_dig, old_parent_id, old_ts, old_ts + 60.0, json.dumps(op_trial)),
        )
        conn.execute(
            """INSERT INTO learn_experience_uses(
                   project, dispatch, experience_id, role, goal_id, task_id,
                   config, prompt_sha, phase, observably_used, outcome,
                   cost_usd, created, deployed_mode
               ) VALUES (?,'disp-45d-ago',?,'planner',?,NULL,?,'sha','loaded',0,'verified',0.01,?,'skill')""",
            (str(repo.resolve()), old_parent_id, gid_ad, router.profile_fingerprint(prof_p), old_ts + 10.0),
        )
        conn.execute(
            "UPDATE learn_experiences SET parent=? WHERE project=? AND id=?",
            (old_parent_id, str(repo.resolve()), adopt_id),
        )
    experience.transition_experience(store_p, repo, adopt_id, target_state="disabled", reason="manual_child_rollback")
    experience.audit_repo_experiences(store_p, repo)
    by_id_restored = {x["id"]: x for x in experience.list_experiences(store_p, repo)}
    assert by_id_restored[old_parent_id]["state"] == "active"
    assert by_id_restored[old_parent_id]["reason"] == "rollback"

    # 11. `R17-P1-01` & `SB-P2-01`: Legacy `learning._retire_reason` consults `trial_billing_summary` so
    # untrusted/conflicted billing (`total_usd=None`, `-1`, or `0.09` vs `actual=0.02, reserved=0.05`)
    # retires the legacy skill with `'missing_trial'`; and adopting a clean legacy planner offer keeps
    # `learn.status()["observed_unsettled"] == 0`!
    for idx_lb, bad_leg_res in enumerate(
        (
            {"mode": "trusted", "passed": True, "total_usd": None},
            {"mode": "trusted", "passed": True, "total_usd": -1},
            {"mode": "trusted", "passed": True, "total_usd": 0.09},
        )
    ):
        leg_sk_id = f"leg-untrusted-{idx_lb}"
        leg_tr_dig = f"dig-leg-untrusted-{idx_lb}"
        with store_p._tx() as conn:
            conn.execute(
                "INSERT INTO learn_skills VALUES (?,?,?,'{}','active',NULL,?,?,NULL)",
                (str(repo.resolve()), leg_sk_id, f"fam-leg-{idx_lb}", now_c, now_c),
            )
            conn.execute(
                "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.05,0.02,?,?,?)",
                (
                    str(repo.resolve()),
                    leg_tr_dig,
                    leg_sk_id,
                    now_c,
                    now_c + 60.0,
                    json.dumps({**bad_leg_res, "digest": leg_tr_dig}),
                ),
            )
            sk_row = conn.execute(
                "SELECT * FROM learn_skills WHERE project=? AND id=?",
                (str(repo.resolve()), leg_sk_id),
            ).fetchone()
            assert learn._retire_reason(conn, str(repo.resolve()), sk_row) == "missing_trial", bad_leg_res
        learn.reconcile(store_p, repo, leg_tr_dig, 0.09)

    g_leg_adopt = store_p.create_goal(
        title="Clean legacy planner offer adoption observed_unsettled check",
        objective="Ensure adopted legacy planner offer keeps observed_unsettled at 0",
        repo_root=str(repo.resolve()),
        contract=contract,
        generator_profile=prof_p.name,
        profile_hash=router.profile_fingerprint(prof_p),
        verifier_profile="qwen" if prof_p.name != "qwen" else "deepseek",
        request_id="req-leg-adopt-clean-r17",
        **options,
    )
    leg_adopt_disp = "plan-" + contracts.digest([g_leg_adopt["goal_id"], "legacy-sk-clean", g_leg_adopt["revision"]])
    with store_p._tx() as conn:
        conn.execute(
            "INSERT INTO learn_uses VALUES (?,?,?,'planner',?,NULL,?,'sha-clean','offered','unknown',NULL,?)",
            (str(repo.resolve()), leg_adopt_disp, "legacy-sk-clean", g_leg_adopt["goal_id"], router.profile_fingerprint(prof_p), now_c),
        )
    add(store_p, g_leg_adopt["goal_id"], "Adopted legacy plan step", contract["scenario_ids"][1:], write_scopes=["score"])
    with store_p._ro() as conn:
        leg_ad_dig = _policy.plan_digest(conn, g_leg_adopt["goal_id"])
    store_p.start(g_leg_adopt["goal_id"], leg_ad_dig, "seal-leg-adopted", adopted_offer=leg_adopt_disp)
    assert learn.status(store_p, repo)["observed_unsettled"] == 0

    # 12. `R17-P1-02`: Deterministic experience extraction derives `trigger` strictly from structured categories
    # and validated paths — NEVER leaking personal names, customer labels, or custom tokens from `task_row`!
    import shutil
    from kapi.v3 import skill_trial as _skill_trial

    ver_c = base_p_doc["counterexample"]["verified_sha"]
    base_c = base_p_doc["counterexample"]["base_sha"]
    det_priv = extract.build_deterministic_experience(
        repo_root=str(repo.resolve()),
        role="worker",
        config=router.profile_fingerprint(prof),
        source={
            "source_id": "src-priv-1",
            "goal_id": "goal-priv-1",
            "candidate_sha": ver_c,
            "evidence_digest": "e" * 64,
        },
        task_row={
            "subject": "Recover outbox crash for customer AliceZhang VIPCorpToken99 api_key=my_custom_cred_99",
            "description": "Internal ticket for BobLi PrivateOrgMarker88",
            "scenario_ids": ["export_01"],
            "write_scopes": ["score", "migration"],
            "base_commit": base_c,
        },
        rejected_attempt={
            "candidate_commit": base_c,
            "oracle_receipt_json": '{"checks":{"s1":false},"reason":"SingleTokenCustomerSecret"}',
            "rejection_reason": "AliceZhang",
        },
        challenge_pair=None,
    )
    assert det_priv is not None
    rendered_priv_prompt = _skill_trial.render_prompt("Execute next task", det_priv["body"])
    for forbidden_marker in (
        "AliceZhang",
        "VIPCorpToken99",
        "my_custom_cred_99",
        "BobLi",
        "PrivateOrgMarker88",
        "SingleTokenCustomerSecret",
    ):
        assert forbidden_marker not in det_priv["trigger"]
        assert forbidden_marker not in det_priv["body"]
        assert forbidden_marker not in rendered_priv_prompt
        assert forbidden_marker not in json.dumps(det_priv)

    # 12b. `R18-P1-04` & `R19-P1-02`: Explicit inline, parenthetical, and Unicode-hyphen (`U+2011`) read-only
    # directives MUST block BOTH 5.0 experience retrieval AND 4.2 legacy method routing / selection / injection!
    from kapi.v3 import remember as _remember
    from kapi.v3.capabilities import sandbox as _cap_sb

    for ro_subj in (
        "Review recovery (read-only)",
        "Recovery (read\u2011only)",
        "Recovery (read\u2011only检查)",
        "Recovery (no code changes)",
        "Recovery (no source code changes)",
        "Recovery (do not make any changes)",
        "Recovery (without making any source file edits)",
        "Leave the files unchanged during recovery check",
        "Don\u2019t modify files when checking recovery",
        "Do not\nmodify files during recovery check",
        "Only review recovery",
        "Review recovery, leave the working tree unchanged",
        "Review recovery, don\u2019t make any further changes",
        "Recovery (zero file modifications)",
        "Recovery (audit only)",
        "Recovery (no changes)",
        "Check outbox state [readonly]",
        "Audit score recovery — review only",
        "检查投递回执状态（只读）",
    ):
        ro_t = {"kind": "code", "subject": ro_subj, "write_scopes": ["score"]}
        assert retrieval.is_readonly_task(ro_t) is True, ro_subj
        elig_ro, diag_ro = retrieval.task_is_eligible_for_experience(det_priv, ro_t)
        assert elig_ro is False and diag_ro["reason"] == "readonly_excluded", ro_subj
        assert _remember.method_for(ro_t) is None, ro_subj
        assert (
            learn._matches(
                {"role": "worker", "config": router.profile_fingerprint(prof), "method": "recovery"},
                ro_t,
                "worker",
                router.profile_fingerprint(prof),
            )
            is False
        ), ro_subj
        assert learn.selection(store_p, {"goal_id": "g-ro-chk", "repo_root": str(repo.resolve())}, ro_t, prof, "worker") is None, ro_subj
        assert (
            learn.inject(
                store_p,
                {"goal_id": "g-ro-chk", "repo_root": str(repo.resolve())},
                ro_t,
                prof,
                "worker",
                f"disp-ro-{hash(ro_subj)}",
                "base prompt",
                f"exp:{healthy_id}",
            )
            == "base prompt"
        ), ro_subj

    # Scope-preservation wording ("leave other files unchanged") on a real write task MUST remain eligible!
    non_ro_scope_task = {
        "kind": "code",
        "subject": "Fix recovery regression in score and leave other files unchanged",
        "write_scopes": ["score"],
    }
    assert retrieval.is_readonly_task(non_ro_scope_task) is False
    elig_non_ro, _ = retrieval.task_is_eligible_for_experience(det_priv, non_ro_scope_task)
    assert elig_non_ro is True

    # 12d. `R20-P2-01`: Direct `retrieve_experience(..., dispatch_id=...)` on a `skill_tool` experience
    # records `deployed_mode='skill_tool'` in `learn_experience_uses`!
    tool_ret_raw = {
        **healthy_doc,
        "remedy": "Direct retrieve_experience skill_tool deployed_mode persistence on `score`",
        "capability_binding": {
            "capability": "recovery.ledger.v1",
            "spec": {"require_intent_before_effect": True, "max_pending_intents": 0},
        },
        "deployed_mode": "skill_tool",
    }
    for k_drop in ("id", "family", "body", "estimated_tokens"):
        tool_ret_raw.pop(k_drop, None)
    tool_ret_doc = extract.validate_experience_payload(tool_ret_raw, allowed_evidence_refs=set(tool_ret_raw["evidence_refs"]))
    tool_ret_id = tool_ret_doc["id"]
    tr_ret_dig, tr_ret_trial = _make_sealed_v5_trial(
        repo,
        tool_ret_doc,
        recommended_arm="skill_tool",
        reserved_usd=0.20,
        actual_usd=0.04,
        case_ids=["c-tr-ret"],
        holdouts=["h-tr-ret"],
        run_nonce="tr-ret",
    )
    with store_p._tx() as conn:
        conn.execute("UPDATE learn_experiences SET state='retired' WHERE project=? AND id=?", (str(repo.resolve()), healthy_id))
        conn.execute(
            """INSERT INTO learn_experiences(
                   project, id, family, kind, payload, state, canary_percent,
                   deployed_mode, parent, prior_state, prior_canary_percent,
                   created, activated, reason
               ) VALUES (?,?,?,?,?,'active',100,'skill_tool',NULL,NULL,0,?,?,'')""",
            (str(repo.resolve()), tool_ret_id, tool_ret_doc["family"], tool_ret_doc["kind"], json.dumps(tool_ret_doc, sort_keys=True), now_c, now_c),
        )
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.20,0.04,?,?,?)",
            (str(repo.resolve()), tr_ret_dig, tool_ret_id, now_c, now_c + 60.0, json.dumps(tr_ret_trial)),
        )
    learn.configure(store_p, repo, profile=prof, role="worker", total=2.0)
    direct_hit = retrieval.retrieve_experience(
        store_p,
        repo,
        {"kind": "code", "subject": "Fix recovery regression in score", "write_scopes": ["score"]},
        role="worker",
        profile=prof,
        goal_id="g-direct-tool",
        dispatch_id="disp-direct-tool-r20",
    )
    assert direct_hit["selected"] == tool_ret_id
    with store_p._ro() as conn:
        dm_row = conn.execute(
            "SELECT deployed_mode FROM learn_experience_uses WHERE project=? AND dispatch='disp-direct-tool-r20'",
            (str(repo.resolve()),),
        ).fetchone()
    assert dm_row is not None and dm_row["deployed_mode"] == "skill_tool"
    with store_p._tx() as conn:
        conn.execute("UPDATE learn_experiences SET state='disabled', reason='cleanup' WHERE project=? AND id=?", (str(repo.resolve()), tool_ret_id))
        conn.execute("UPDATE learn_experiences SET state='active' WHERE project=? AND id=?", (str(repo.resolve()), healthy_id))

    # 12c. `R19-P2-01`: Lazy OS sandbox probing — `detect_os_sandbox` is NOT invoked during worker retrieval or
    # injection when only `skill`-mode experiences exist or when a `skill_tool` experience is irrelevant to the task!
    sb_calls = {"n": 0}
    orig_detect_sb = _cap_sb.detect_os_sandbox

    def _counting_detect_sb(*a, **kw):
        sb_calls["n"] += 1
        return orig_detect_sb(*a, **kw)

    _cap_sb.detect_os_sandbox = _counting_detect_sb
    try:
        learn.configure(store_p, repo, profile=prof, role="worker", total=2.0)
        # `healthy_id` on `store_p` is `deployed_mode='skill'` -> 0 sandbox probes even on matching task!
        hit_skill_only = retrieval.retrieve_experience(
            store_p,
            repo,
            {"kind": "code", "subject": "Fix recovery regression in score", "write_scopes": ["score"]},
            role="worker",
            profile=prof,
            goal_id="g-lazy-sb",
        )
        assert hit_skill_only["selected"] == healthy_id
        assert sb_calls["n"] == 0
        # Irrelevant disjoint task on `learn.inject` also exits before any sandbox probe!
        inj_disjoint = learn.inject(
            store_p,
            {"goal_id": "g-lazy-sb", "repo_root": str(repo.resolve())},
            {"kind": "code", "subject": "Adjust CSS button", "write_scopes": ["ui/btn.css"]},
            prof,
            "worker",
            "disp-lazy-sb",
            "base prompt",
            f"exp:{healthy_id}",
        )
        assert inj_disjoint == "base prompt"
        assert sb_calls["n"] == 0
    finally:
        _cap_sb.detect_os_sandbox = orig_detect_sb

    # 13. `R17-P1-03`: Model `extractor_fn` receives a deep copy of `det` so in-place mutation of nested lists
    # (`write_scopes.append(...)`, `source_task_shas.clear()`) CANNOT alter provenance or weaken pool isolation!
    mut_sandbox = repo.parent / "mut_extract_sandbox"
    mut_sandbox.mkdir()
    repo_m = mut_sandbox / "repo"
    shutil.copytree(repo, repo_m)
    store_m, _gid_m, _prof_m = _create_repair_delivery(repo_m)

    def mutating_extractor(det_arg: dict, _budget: float):
        det_arg["write_scopes"].append("hijacked_scope")
        det_arg["source_task_shas"].clear()
        det_arg["counterexample"]["verified_sha"] = "0" * 40
        return {"remedy": "Model-refined atomic outbox replay check on `score`"}, 0.01

    ext_mut_res = experience.extract_experiences(store_m, repo_m, extractor_fn=mutating_extractor)
    assert len(ext_mut_res["created"]) == 1
    mut_exp_doc = [x for x in experience.list_experiences(store_m, repo_m) if x["id"] == ext_mut_res["created"][0]][0]
    assert "hijacked_scope" not in mut_exp_doc["write_scopes"]
    assert len(mut_exp_doc["source_task_shas"]) >= 2
    assert mut_exp_doc["counterexample"]["verified_sha"] != "0" * 40

    # 14. `R22-P1-05`: Pre-5.0 (`4.2.2`) `goal.started` events omitted `adopted_offer` (`{"host": "cli", "digest": "..."}`).
    # Refreshing `learn_uses` or `learn_experience_uses` MUST preserve `'offered'` planner attribution so upgraded
    # assisted goals never become eligible independent extraction sources!
    with store_m._tx() as conn:
        for st_sql in learn._TABLES:
            conn.execute(st_sql)
        conn.execute(
            "DELETE FROM events WHERE goal_id=? AND kind='goal.started'",
            (_gid_m,),
        )
        store_m._append_event(conn, _gid_m, "goal.started", {"host": "cli", "digest": "legacy-422-plan-digest"})
        conn.execute(
            """INSERT INTO learn_uses(
                   project, dispatch, skill, role, goal, task, config, prompt_sha, phase, outcome, cost, created
               ) VALUES (?, 'plan-legacy-422', 'sk-legacy-plan', 'planner', ?, '', '', '', 'offered', 'unknown', NULL, ?)""",
            (str(repo_m.resolve()), _gid_m, time.time()),
        )
    learn.drain(store_m, repo_m)
    experience.audit_repo_experiences(store_m, repo_m)
    with store_m._ro() as conn:
        leg_phase = conn.execute(
            "SELECT phase FROM learn_uses WHERE project=? AND goal=? AND dispatch='plan-legacy-422'",
            (str(repo_m.resolve()), _gid_m),
        ).fetchone()["phase"]
        assert leg_phase == "offered"
        assert _gid_m in learn._assisted_goals(conn, str(repo_m.resolve()))
        assert experience._eligible_repair_sources(conn, str(repo_m.resolve())) == []
    with store_m._tx() as conn:
        conn.execute("DELETE FROM learn_uses WHERE project=? AND dispatch='plan-legacy-422'", (str(repo_m.resolve()),))

    # 15. `R23-P1-02`: Settled, financially consistent trial receipts (`passed: True, mode: 'trusted'`) with
    # corrupted exposure/manifest or mismatched reservation `digest` are rejected by `trusted_trial_receipt_doc`,
    # `_trusted_trial_status_in_conn`, `evaluated_worker_config_in_conn`, and legacy `_retire_reason`!
    bad_ev_exp_id = ext_mut_res["created"][0]
    with store_m._tx() as conn:
        bad_ev_row = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?",
            (str(repo_m.resolve()), bad_ev_exp_id),
        ).fetchone()
        bad_ev_doc = experience._read_experience(bad_ev_row)
        bad_ev_sha = hashlib.sha256(bad_ev_doc["body"].encode("utf-8")).hexdigest()
        _, valid_base_bev = _make_sealed_v5_trial(
            repo_m,
            bad_ev_doc,
            recommended_arm="skill",
            reserved_usd=0.20,
            actual_usd=0.04,
            worker_config="wcfg-r23",
            case_ids=["c1"],
            holdouts=["h1"],
            run_nonce="bev-valid-base",
        )
        omitted_manifest_bev = dict(valid_base_bev)
        omitted_manifest_bev.pop("cases_manifest", None)
        omitted_manifest_bev.pop("negative_manifest", None)
        omitted_manifest_bev.pop("exposed_case_ids", None)
        omitted_manifest_bev.pop("exposed_holdouts", None)
        mutated_wcfg_bev = {**valid_base_bev, "worker_config": "hijacked-unsealed-wcfg"}
        for idx_bev, (tr_d, bev_payload) in enumerate(
            (
                ("dig-bev-r23-0", {**valid_base_bev, "digest": "wrong-digest-value"}),
                (
                    "dig-bev-r23-1",
                    {
                        **valid_base_bev,
                        "case_ids": ["c1", "c2"],
                        "holdouts": ["h1", "h2"],
                        "exposed_case_ids": ["c1"],
                        "exposed_holdouts": ["h1"],
                    },
                ),
                (valid_base_bev["digest"], omitted_manifest_bev),
                (contracts.digest(["forged-row-dig", idx_bev := 3]), {**mutated_wcfg_bev, "digest": contracts.digest(["forged-row-dig", 3])}),
            )
        ):
            conn.execute(
                "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.20,0.04,?,?,?)",
                (str(repo_m.resolve()), tr_d, bad_ev_exp_id, time.time(), time.time() + 60.0, json.dumps(bev_payload)),
            )
        assert experience._trusted_trial_status_in_conn(conn, str(repo_m.resolve()), bad_ev_row, check_incumbent=False) == "missing_trusted_trial"
        assert experience.evaluated_worker_config_in_conn(conn, str(repo_m.resolve()), bad_ev_row) is None

    # 16. `R23-P2-02`, `R23-P2-03`, `R24-P1-03` & `R24-P1-04`:
    # - Reclaimed autonomous-replan reservations reconcile into `uncertain/failed` BOTH when crashing at `matched/unknown`
    #   AND when crashing after `observe` before `apply_replan` at `loaded/unknown` (`R24-P1-04`)!
    # - Applied autonomous replans (`store.apply_replan(..., reservation_id=...)` -> `goal.replanned`) resolve from
    #   `loaded/unknown` to `loaded/verified` when the goal verifies, interrupting consecutive-failure rollback (`R24-P1-03`)!
    # - Mutable `goals.updated_at` touches AFTER resolution CANNOT reorder historical planner outcomes (`R23-P2-03`)!
    prof_plan_r23 = router.resolve_profile(
        store_m.get_goal(_gid_m)["generator_profile"], router.load_goal_profiles(repo_m)
    )
    learn.configure(store_m, repo_m, profile=prof_plan_r23, role="planner", total=5.0)
    plan_exp_raw = {
        **bad_ev_doc,
        "role": "planner",
        "config": router.profile_fingerprint(prof_plan_r23),
        "remedy": "Planner recovery decomposition invariant on `score`",
    }
    for k_drop in ("id", "family", "body", "estimated_tokens"):
        plan_exp_raw.pop(k_drop, None)
    plan_exp_doc = extract.validate_experience_payload(plan_exp_raw, allowed_evidence_refs=set(plan_exp_raw["evidence_refs"]))
    plan_exp_id = plan_exp_doc["id"]
    plan_tr_dig, plan_tr_doc = _make_sealed_v5_trial(
        repo_m,
        plan_exp_doc,
        recommended_arm="skill",
        reserved_usd=0.20,
        actual_usd=0.04,
        worker_config=router.profile_fingerprint(prof_plan_r23),
        case_ids=["c-pr23"],
        holdouts=["h-pr23"],
        run_nonce="plan-r23-trial",
    )
    now_pr23 = time.time()
    with store_m._tx() as conn:
        conn.execute(
            """INSERT INTO learn_experiences(
                   project, id, family, kind, payload, state, canary_percent,
                   deployed_mode, parent, prior_state, prior_canary_percent,
                   created, activated, reason
               ) VALUES (?,?,?,?,?,'active',100,'skill',NULL,NULL,0,?,?,'')""",
            (str(repo_m.resolve()), plan_exp_id, plan_exp_doc["family"], plan_exp_doc["kind"], json.dumps(plan_exp_doc, sort_keys=True), now_pr23, now_pr23),
        )
        conn.execute(
            "INSERT INTO learn_trials VALUES (?,?,?,'settled',0.20,0.04,?,?,?)",
            (str(repo_m.resolve()), plan_tr_dig, plan_exp_id, now_pr23, now_pr23 + 60.0, json.dumps(plan_tr_doc)),
        )
    g_rep = store_m.create_goal(
        title="Reclaimed planner crash recovery probe",
        objective="Ensure reclaimed replan dispatches resolve and count toward rollback",
        repo_root=str(repo_m.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=prof_plan_r23.name,
        verifier_profile="qwen" if prof_plan_r23.name != "qwen" else "deepseek",
    )
    g_rep_early = store_m.create_goal(
        title="Earlier planner goal whose updated_at will be mutated later",
        objective="Test immutable resolved_at ordering",
        repo_root=str(repo_m.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=prof_plan_r23.name,
        verifier_profile="qwen" if prof_plan_r23.name != "qwen" else "deepseek",
    )
    r1 = store_m.reserve_auxiliary_budget(
        goal_id=g_rep_early["goal_id"],
        provider=prof_plan_r23.name,
        model=prof_plan_r23.model,
        estimated_max_usd=0.02,
        note="autonomous_replan:stall",
        require_dispatch_mark=True,
    )
    assert store_m.is_auxiliary_reservation_active(g_rep_early["goal_id"], r1["reservation_id"], mark_dispatched=True)
    experience.record_experience_use(
        store_m,
        repo=repo_m,
        dispatch=r1["reservation_id"],
        experience_id=plan_exp_id,
        role="planner",
        goal_id=g_rep_early["goal_id"],
        task_id=None,
        config=router.profile_fingerprint(prof_plan_r23),
        prompt_text="replan 1",
        phase="matched",
    )
    assert store_m.reclaim_expired_auxiliary_reservations(g_rep_early["goal_id"], ttl_sec=0.0, now_ts=time.time()) == 1
    experience.audit_repo_experiences(store_m, repo_m)
    with store_m._ro() as conn:
        u_r1 = conn.execute(
            "SELECT phase, outcome, resolved_at FROM learn_experience_uses WHERE project=? AND dispatch=?",
            (str(repo_m.resolve()), r1["reservation_id"]),
        ).fetchone()
        assert u_r1["phase"] == "uncertain" and u_r1["outcome"] == "failed" and u_r1["resolved_at"] is not None

    # Interleaved REAL applied autonomous replan (`loaded/unknown` -> `apply_replan` -> goal verified -> `loaded/verified`)
    time.sleep(0.02)
    g_mid_ok = store_m.create_goal(
        title="Applied replan goal that reaches verified delivery",
        objective="Interrupt consecutive failures via real goal.replanned linkage",
        repo_root=str(repo_m.resolve()),
        oracle_cmd="python3 judge.py",
        generator_profile=prof_plan_r23.name,
        verifier_profile="qwen" if prof_plan_r23.name != "qwen" else "deepseek",
        target_metric=10.0,
    )
    r_mid = store_m.reserve_auxiliary_budget(
        goal_id=g_mid_ok["goal_id"],
        provider=prof_plan_r23.name,
        model=prof_plan_r23.model,
        estimated_max_usd=0.02,
        note="autonomous_replan:mid_ok",
        require_dispatch_mark=True,
    )
    assert store_m.is_auxiliary_reservation_active(g_mid_ok["goal_id"], r_mid["reservation_id"], mark_dispatched=True)
    experience.record_experience_use(
        store_m,
        repo=repo_m,
        dispatch=r_mid["reservation_id"],
        experience_id=plan_exp_id,
        role="planner",
        goal_id=g_mid_ok["goal_id"],
        task_id=None,
        config=router.profile_fingerprint(prof_plan_r23),
        prompt_text="replan mid real",
        phase="matched",
    )
    experience.observe_experience_dispatch(
        store_m,
        repo_m,
        r_mid["reservation_id"],
        dispatched=True,
        uncertain=False,
        actual_usd=0.01,
        outcome=None,
    )
    created_mid = store_m.apply_replan(
        g_mid_ok["goal_id"],
        expected_revision=g_mid_ok["revision"],
        new_tasks=[{"subject": "Replanned recovery step", "description": "Apply fix", "kind": "code", "priority": 10}],
        max_replans=3,
        reason="autonomous_replan:mid_ok",
        reservation_id=r_mid["reservation_id"],
    )
    store_m.settle_auxiliary_budget(
        goal_id=g_mid_ok["goal_id"],
        provider=prof_plan_r23.name,
        model=prof_plan_r23.model,
        reserved_usd=r_mid["reserved_usd"],
        reserve_utc_day=r_mid["utc_day"],
        actual_usd=0.01,
        reservation_id=r_mid["reservation_id"],
        note="autonomous_replan:mid_ok",
    )
    att_mid = store_m.reserve_attempt(
        goal_id=g_mid_ok["goal_id"],
        task_id=created_mid[0]["task_id"],
        provider=prof_plan_r23.name,
        model=prof_plan_r23.model,
        estimated_max_usd=0.02,
        base_commit="sha-mid-0",
        generator_vendor=router.canonical_profile_identity(prof_plan_r23),
    )
    store_m.mark_attempt_running(att_mid["attempt_id"], att_mid["lease_token"])
    store_m.record_attempt_committed(
        attempt_id=att_mid["attempt_id"],
        lease_token=att_mid["lease_token"],
        candidate_commit="sha-mid-1",
        artifact_hash="art-mid-1",
        actual_usd=0.01,
    )
    store_m.finalize_attempt_verification(
        attempt_id=att_mid["attempt_id"],
        passed=True,
        metric_value=20.0,
        oracle_version="v1",
        receipt={"passed": True, "metric_value": 20.0},
    )
    experience.audit_repo_experiences(store_m, repo_m)
    with store_m._ro() as conn:
        u_mid = conn.execute(
            "SELECT phase, outcome, resolved_at FROM learn_experience_uses WHERE project=? AND dispatch=?",
            (str(repo_m.resolve()), r_mid["reservation_id"]),
        ).fetchone()
        assert u_mid["phase"] == "loaded" and u_mid["outcome"] == "verified" and u_mid["resolved_at"] is not None

    # Crash AFTER `observe` (`loaded/unknown`, before `apply_replan`, `R24-P1-04`) strictly AFTER r_mid's resolution
    time.sleep(0.02)
    r2 = store_m.reserve_auxiliary_budget(
        goal_id=g_rep["goal_id"],
        provider=prof_plan_r23.name,
        model=prof_plan_r23.model,
        estimated_max_usd=0.02,
        note="autonomous_replan:stall2",
        require_dispatch_mark=True,
    )
    assert store_m.is_auxiliary_reservation_active(g_rep["goal_id"], r2["reservation_id"], mark_dispatched=True)
    experience.record_experience_use(
        store_m,
        repo=repo_m,
        dispatch=r2["reservation_id"],
        experience_id=plan_exp_id,
        role="planner",
        goal_id=g_rep["goal_id"],
        task_id=None,
        config=router.profile_fingerprint(prof_plan_r23),
        prompt_text="replan 2",
        phase="matched",
    )
    experience.observe_experience_dispatch(
        store_m,
        repo_m,
        r2["reservation_id"],
        dispatched=True,
        uncertain=False,
        actual_usd=0.01,
        outcome=None,
    )
    assert store_m.reclaim_expired_auxiliary_reservations(g_rep["goal_id"], ttl_sec=0.0, now_ts=time.time()) == 1
    # Mutate `g_rep_early.updated_at` AND `g_mid_ok.updated_at` far into the future: immutable `resolved_at` prevents reordering!
    with store_m._tx() as conn:
        conn.execute("UPDATE goals SET updated_at=? WHERE goal_id=?", (time.time() + 9999.0, g_rep_early["goal_id"]))
    experience.audit_repo_experiences(store_m, repo_m)
    with store_m._ro() as conn:
        u_r2 = conn.execute(
            "SELECT phase, outcome, resolved_at FROM learn_experience_uses WHERE project=? AND dispatch=?",
            (str(repo_m.resolve()), r2["reservation_id"]),
        ).fetchone()
        assert u_r2["phase"] == "uncertain" and u_r2["outcome"] == "failed" and u_r2["resolved_at"] is not None
    assert [x for x in experience.list_experiences(store_m, repo_m) if x["id"] == plan_exp_id][0]["state"] == "active"

    # Second crash AFTER `observe` (`loaded/unknown` -> reclaimed) directly after `r2` -> 2 consecutive failures -> disables!
    time.sleep(0.02)
    r3 = store_m.reserve_auxiliary_budget(
        goal_id=g_rep["goal_id"],
        provider=prof_plan_r23.name,
        model=prof_plan_r23.model,
        estimated_max_usd=0.02,
        note="autonomous_replan:stall3",
        require_dispatch_mark=True,
    )
    assert store_m.is_auxiliary_reservation_active(g_rep["goal_id"], r3["reservation_id"], mark_dispatched=True)
    experience.record_experience_use(
        store_m,
        repo=repo_m,
        dispatch=r3["reservation_id"],
        experience_id=plan_exp_id,
        role="planner",
        goal_id=g_rep["goal_id"],
        task_id=None,
        config=router.profile_fingerprint(prof_plan_r23),
        prompt_text="replan 3",
        phase="matched",
    )
    experience.observe_experience_dispatch(
        store_m,
        repo_m,
        r3["reservation_id"],
        dispatched=True,
        uncertain=False,
        actual_usd=0.01,
        outcome=None,
    )
    assert store_m.reclaim_expired_auxiliary_reservations(g_rep["goal_id"], ttl_sec=0.0, now_ts=time.time() + 20.0) == 1
    experience.audit_repo_experiences(store_m, repo_m)
    plan_after_r3 = [x for x in experience.list_experiences(store_m, repo_m) if x["id"] == plan_exp_id][0]
    assert plan_after_r3["state"] == "disabled"
    assert plan_after_r3["reason"] == "consecutive_failures"

    # 18. `R25-P1-03`, `R25-P1-05` & `R25-P2-02`:
    # - `trusted_trial_receipt_doc(..., for_experience=True)` rejects incomplete or contradictory `effectiveness`
    #   documents (`{}` or `recommended_arm != effectiveness['recommended_arm']` or failed primary effect) and
    #   forged `terminal_digest`!
    with store_m._ro() as conn_r25:
        plan_exp_payload_r25 = experience._read_experience(
            conn_r25.execute(
                "SELECT * FROM learn_experiences WHERE project=? AND id=?",
                (str(repo_m.resolve()), plan_exp_id),
            ).fetchone()
        )
    base_dig_r25, base_doc_r25 = _make_sealed_v5_trial(
        repo_m,
        plan_exp_payload_r25,
        recommended_arm="skill",
        actual_usd=0.08,
        run_nonce="r25-eff-validation",
    )
    assert (
        learn.trusted_trial_receipt_doc(
            {
                "project": str(repo_m.resolve()),
                "digest": base_dig_r25,
                "skill": plan_exp_id,
                "status": "settled",
                "reserved": 0.20,
                "actual": 0.08,
                "result": json.dumps(base_doc_r25),
            },
            for_experience=True,
        )
        is not None
    )
    for bad_eff_mut in (
        {"effectiveness": {}},
        {
            "effectiveness": {
                "recommended_arm": None,
                "decisions": {"skill": {"primary_effect_met": False}},
            }
        },
        {
            "effectiveness": {
                **base_doc_r25["effectiveness"],
                "recommended_arm": "skill_tool",
            }
        },
        {
            "effectiveness": {
                **base_doc_r25["effectiveness"],
                "arms": {
                    "none": {"passed": 1, "repair_cycles": 0, "cost_usd": 0.02, "duration_sec": 0.5, "critical_regression": False, "critical_regressions": 0, "regressions": 0},
                    "skill": {"passed": 1, "repair_cycles": 0, "cost_usd": 0.02, "duration_sec": 0.5, "critical_regression": False, "critical_regressions": 0, "regressions": 0},
                },
            }
        },
    ):
        mut_doc = {**base_doc_r25, **bad_eff_mut}
        mut_doc["terminal_digest"] = learn.compute_terminal_eval_digest(mut_doc)
        assert (
            learn.trusted_trial_receipt_doc(
                {
                    "project": str(repo_m.resolve()),
                    "digest": base_dig_r25,
                    "skill": plan_exp_id,
                    "status": "settled",
                    "reserved": 0.20,
                    "actual": 0.08,
                    "result": json.dumps(mut_doc),
                },
                for_experience=True,
            )
            is None
        )
    # Tampering with `terminal_digest` while keeping `digest` intact MUST also be rejected!
    tampered_term = {**base_doc_r25, "terminal_digest": "f" * 64}
    assert (
        learn.trusted_trial_receipt_doc(
            {
                "project": str(repo_m.resolve()),
                "digest": base_dig_r25,
                "skill": plan_exp_id,
                "status": "settled",
                "reserved": 0.20,
                "actual": 0.08,
                "result": json.dumps(tampered_term),
            },
            for_experience=True,
        )
        is None
    )

    # - `R25-P1-05`: `extract.build_deterministic_experience` rejects mixing two different counterexamples
    #   (`rejected_attempt` B->C and `challenge_pair` A->C with `B != A`)!
    with pytest.raises(ValueError, match="mixed_counterexample_evidence"):
        extract.build_deterministic_experience(
            repo_root=str(repo_m.resolve()),
            role="worker",
            config=router.profile_fingerprint(prof_plan_r23),
            source={"source_id": "s1", "goal_id": "g1", "candidate_sha": "c" * 40, "evidence_digest": "e" * 64},
            task_row={"subject": "Fix recovery", "description": "Desc", "write_scopes": ["score"], "scenario_ids": ["s/a/b"], "base_commit": "a" * 40},
            rejected_attempt={"candidate_commit": "b" * 40, "oracle_receipt_json": "{}"},
            challenge_pair={"base_sha": "a" * 40, "fixed": ["s/a/b"]},
        )

    # - `R25-P2-02`: `contracts.verify_and_remove_exposed_snapshot` raises `SnapshotCleanupError` (not tamper ValueError)
    #   when all snapshot contents verify intact and post-check `unlink()` fails with `OSError`, and `daemon.run_tick`
    #   records `outcome='failed'` instead of `outcome='counterexample'`!
    wt_snap = repo.parent / "r25_snap_cleanup_wt"
    wt_snap.mkdir(exist_ok=True)
    snap_contract = contracts.compile_contract(
        repo, "export", write_scopes=["score"], oracle_cmd="python3 judge.py", protected_paths=["judge.py"], target_metric=30
    )
    contracts.expose_snapshot(snap_contract, wt_snap)
    orig_unlink = Path.unlink

    def _fail_snap_unlink(self, *a, **kw):
        if contracts.SNAPSHOT_DIR in self.parts:
            raise PermissionError("simulated post-verification unlink EACCES")
        return orig_unlink(self, *a, **kw)

    Path.unlink = _fail_snap_unlink  # type: ignore[method-assign]
    try:
        with pytest.raises(contracts.SnapshotCleanupError):
            contracts.verify_and_remove_exposed_snapshot(snap_contract, wt_snap)
    finally:
        Path.unlink = orig_unlink  # type: ignore[method-assign]
    contracts.verify_and_remove_exposed_snapshot(snap_contract, wt_snap)

    # Also verify live `daemon.run_tick` keeps an active worker experience `'active'` (recording `outcome='failed'`,
    # NEVER `outcome='counterexample'`) when post-verification snapshot cleanup raises `SnapshotCleanupError`!
    # First clear the assisted goal row in `store` so `live_evidence_digests` remains active in `store`
    with store._tx() as conn:
        conn.execute("DELETE FROM learn_uses")
        conn.execute("DELETE FROM learn_experience_uses")
        conn.execute("UPDATE learn_experiences SET state='disabled', canary_percent=0 WHERE project=? AND state IN ('active', 'canary', 'shadow')", (str(repo.resolve()),))
    exp_sc_src = [x for x in experience.list_experiences(store, repo) if x["id"] == exp_w][0]
    raw_sc_p = {
        k: v
        for k, v in exp_sc_src.items()
        if k not in ("id", "family", "body", "estimated_tokens", "state", "canary_percent", "deployed_mode", "reason", "parent")
    }
    raw_sc_p["remedy"] = "Keep snapshot cleanup I/O faults non-counterexample in `score`"
    sc_cand_doc = extract.validate_experience_payload(raw_sc_p, allowed_evidence_refs=set(raw_sc_p["evidence_refs"]))
    exp_sc_id = sc_cand_doc["id"]
    with store._tx() as conn:
        conn.execute(
            """INSERT INTO learn_experiences(
                   project, id, family, kind, payload, state, canary_percent,
                   deployed_mode, parent, prior_state, prior_canary_percent,
                   created, activated, reason
               ) VALUES (?,?,?,?,?,'candidate',0,'skill',NULL,NULL,0,?,NULL,'')""",
            (str(repo.resolve()), exp_sc_id, sc_cand_doc["family"], sc_cand_doc["kind"], json.dumps(sc_cand_doc, sort_keys=True), time.time()),
        )
    _qualify_experience_with_trusted_trial(store, repo, exp_sc_id, mode="skill")
    for tgt_s in ("shadow", "canary", "active"):
        with store._tx() as conn:
            conn.execute(
                "UPDATE learn_experiences SET state=?, canary_percent=?, activated=? WHERE project=? AND id=?",
                (tgt_s, 100 if tgt_s == "active" else (10 if tgt_s == "canary" else 0), time.time() if tgt_s == "active" else None, str(repo.resolve()), exp_sc_id),
            )
    g_sc = store.create_goal(
        title="Snapshot cleanup fault goal",
        objective="Recover crashed score delivery",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=30,
        contract=snap_contract,
        request_id="r25-snap-cleanup-goal",
    )
    add(store, g_sc["goal_id"], "Recover crashed outbox score delivery", snap_contract["scenario_ids"], write_scopes=["score"])
    start(store, g_sc["goal_id"])
    orig_verify_rm = contracts.verify_and_remove_exposed_snapshot

    def _raise_cleanup_err(c, w):
        raise contracts.SnapshotCleanupError("contract_snapshot_cleanup_failed:simulated")

    contracts.verify_and_remove_exposed_snapshot = _raise_cleanup_err  # type: ignore[assignment]
    try:
        tick_sc = daemon.run_tick(
            store,
            g_sc["goal_id"],
            dispatch_fn=lambda p, *, cwd, **kw: (
                (Path(cwd) / "score").write_text("30\n", encoding="utf-8"),
                router.ExecutionResult(True, "ok", 0, p.name, p.model, actual_usd=0.01),
            )[1],
            replan_fn=None,
            worktree_base=repo.parent / "r25_sc_wt",
        )
    finally:
        contracts.verify_and_remove_exposed_snapshot = orig_verify_rm  # type: ignore[assignment]
    assert tick_sc["action"] == "worker_failed", tick_sc
    experience.audit_repo_experiences(store, repo)
    assert [x for x in experience.list_experiences(store, repo) if x["id"] == exp_sc_id][0]["state"] == "active"
    with store._ro() as conn:
        use_sc = conn.execute(
            "SELECT outcome FROM learn_experience_uses WHERE project=? AND experience_id=?",
            (str(repo.resolve()), exp_sc_id),
        ).fetchone()
        assert use_sc is not None and use_sc["outcome"] == "failed"

    # 18b. `R62-P1-07`: Confirmed runtime budget overrun (`actual_usd` > attempt cap with a generic HTTP error)
    # coinciding with `SnapshotCleanupError` during early-exit capability auditing MUST record `outcome='cost_overrun'`
    # and trigger immediate 1-hit rollback (`reason='runtime_cost_overrun'`), never degrading to ordinary `'failed'`!
    g_sc_over = store.create_goal(
        title="Snapshot cleanup budget overrun goal",
        objective="Recover crashed score delivery under strict budget",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=30,
        contract=snap_contract,
        request_id="r62-snap-cleanup-overrun",
    )
    add(
        store,
        g_sc_over["goal_id"],
        "Recover crashed outbox score delivery",
        snap_contract["scenario_ids"],
        write_scopes=["score"],
    )
    start(store, g_sc_over["goal_id"])
    contracts.verify_and_remove_exposed_snapshot = _raise_cleanup_err  # type: ignore[assignment]
    try:
        tick_sc_over = daemon.run_tick(
            store,
            g_sc_over["goal_id"],
            dispatch_fn=lambda p, *, cwd, **kw: router.ExecutionResult(
                False,
                "",
                1,
                p.name,
                p.model,
                actual_usd=99.0,
                usage_source="openai_compat:usage",
                error="HTTP dispatch failed: 500 Internal Server Error",
            ),
            replan_fn=None,
            worktree_base=repo.parent / "r62_sc_over_wt",
        )
    finally:
        contracts.verify_and_remove_exposed_snapshot = orig_verify_rm  # type: ignore[assignment]
    assert tick_sc_over["action"] == "worker_failed", tick_sc_over
    experience.audit_repo_experiences(store, repo)
    exp_sc_after_over = [x for x in experience.list_experiences(store, repo) if x["id"] == exp_sc_id][0]
    assert exp_sc_after_over["state"] == "disabled", exp_sc_after_over
    assert exp_sc_after_over["reason"] == "runtime_cost_overrun", exp_sc_after_over

    # 19. `R26-P2-03`: Worst-case punctuation-dense long paths, long scenario IDs, CJK UTF-8 text, and deployed
    # `skill_tool` + 44-char `--dispatch` ID strictly satisfy `<= 400` conservative BPE tokens and `<= 800` UTF-8 bytes!
    long_paths = [
        "services/a/b/c/d/e/f/g/h/i/j/k/l/m/n/recovery_outbox_dispatcher_alpha.py",
        "services/a/b/c/d/e/f/g/h/i/j/k/l/m/n/recovery_outbox_dispatcher_beta.py",
        "services/a/b/c/d/e/f/g/h/i/j/k/l/m/n/recovery_outbox_dispatcher_gamma.py",
        "services/a/b/c/d/e/f/g/h/i/j/k/l/m/n/recovery_outbox_dispatcher_delta.py",
    ]
    long_scenarios = [
        "compat/export/deep/nested/sub/scenario/one/idempotent_replay_check",
        "compat/export/deep/nested/sub/scenario/two/duplicate_effect_guard",
        "compat/export/deep/nested/sub/scenario/three/pending_intent_drain",
    ]
    heavy_raw = {
        **raw_sc_p,
        "declared_write_scopes": long_paths,
        "write_scopes": long_paths,
        "scenario_ids": long_scenarios,
        "domain": "recovery_outbox_dispatcher_alpha · 幂等恢复与回执对账模块",
        "trigger": "a/b/c/d/e/f/g/h/i/j/k/l/m/n 断网重启后回执未确认与重复外部动作防护 " * 3,
        "failure_signature": "x.y.z.1.2.3.4.5.6.7.8.9 duplicate_durable_effect & unresolved_pending_intents " * 3,
        "invariant": "先持久化意图再执行外部动作并在重启重放前核对唯一回执 outbox_dispatcher " * 3,
        "remedy": "在 recovery_outbox_dispatcher_alpha 中原子落盘意图并清空挂起队列 " * 3,
        "capability_binding": {
            "capability": "recovery.ledger.v1",
            "spec": {"require_intent_before_effect": True, "max_pending_intents": 0},
        },
    }
    heavy_doc = extract.validate_experience_payload(heavy_raw, allowed_evidence_refs=set(heavy_raw["evidence_refs"]))
    assert len(heavy_doc["body"].encode("utf-8")) <= extract.MAX_CARD_BYTES
    assert extract.estimate_tokens(heavy_doc["body"]) <= extract.MAX_CARD_TOKENS
    deployed_heavy = extract.effective_experience_body(
        heavy_doc,
        deployed_mode="skill_tool",
        dispatch_id="att-" + ("9" * 40),
    )
    assert len(deployed_heavy.encode("utf-8")) <= extract.MAX_CARD_BYTES
    assert extract.estimate_tokens(deployed_heavy) <= extract.MAX_CARD_TOKENS
    with pytest.raises(ValueError, match="experience_card_too_large"):
        extract.effective_experience_body(
            heavy_doc,
            deployed_mode="skill_tool",
            dispatch_id="att-" + ("x" * 120),
        )


def test_round27_disabled_challenge_bundle_multi_challenge_evidence_query_readonly_and_audit_commit(
    repo: Path,
) -> None:
    """Cover Round 27 experience/remember/challenge invariants (`R27-P1-01`, `R27-P1-04`, `R27-P1-05`, `R27-P2-01`, `R27-P2-05`):
    1. `R27-P1-01` & `R27-P2-05`: After learning/remember was once enabled (historical `kind='goal'` rows exist) and is
       subsequently disabled (`learning.stop`), `challenge.compare` still records the lightweight `remember_events`
       correction row while persisting ZERO `challenge_replay_bundles` external holdout snapshots; oversized files
       short-circuit via `stat().st_size` before reading file bytes.
    2. `R27-P1-04`: Filing a second valid `challenge.compare` observation against the same delivered commit SHA NEVER
       displaces the first challenge's `evidence_digest` from `live_evidence_digests()` (no false `evidence_invalidated`).
    3. `R27-P1-05`: Pure top-level query tasks (`查询 score 的恢复与回归状态`, `Query score recovery status`) are classified
       as read-only even with non-empty `write_scopes`, whereas compound read-then-fix tasks (`查询持久化回执表并修复重启后重复投递`)
       remain eligible for retrieval and injection.
    4. `R27-P2-01`: When `transition_experience` or `evaluation.advance_experience_rollout` triggers `audit_experiences`
       safety disablement and subsequently raises `ValueError`, the safety disablement remains committed in SQLite.
    """
    from kapi.v3 import challenge, evaluation, learning as learn, remember
    from test_v3_contracts import git

    store, gid, prof = _create_repair_delivery(repo)
    (exp_id,) = experience.extract_experiences(store, repo)["created"]
    exp_doc = [x for x in experience.list_experiences(store, repo) if x["id"] == exp_id][0]

    # 1 (`R27-P1-05`): Pure query directive vs compound query-and-fix directive
    pure_query_zh = {
        "task_id": "t-query-zh",
        "kind": "code",
        "subject": "查询 score 的恢复与回归状态",
        "description": "输出当前恢复账本摘要",
        "write_scopes": ["score"],
    }
    pure_query_en = {
        "task_id": "t-query-en",
        "kind": "code",
        "subject": "Query score recovery status",
        "description": "Summarize current receipt state",
        "write_scopes": ["score"],
    }
    compound_fix_zh = {
        "task_id": "t-fix-zh",
        "kind": "code",
        "subject": "查询持久化回执表并修复重启后重复投递",
        "description": "避免重复副作用",
        "write_scopes": ["score"],
    }
    assert retrieval.is_readonly_task(pure_query_zh) is True
    assert retrieval.is_readonly_task(pure_query_en) is True
    assert retrieval.score_experience_for_task(exp_doc, pure_query_zh)["reason"] == "readonly_excluded"
    assert retrieval.retrieve_experience(store, repo, pure_query_zh, role="worker", profile=prof)["reason"] == "readonly_excluded"
    assert retrieval.is_readonly_task(compound_fix_zh) is False
    assert retrieval.score_experience_for_task(exp_doc, compound_fix_zh)["score"] >= retrieval.MIN_RETRIEVAL_SCORE

    # 1b (`R28-P1-03`): Querying past modification history & explicit `请勿修改` prohibitions are excluded as read-only,
    # while compound read-then-modify directives in both Chinese and English remain eligible!
    for ro_subj in (
        "查询 score 的修改记录",
        "查看 score 最近的代码变更历史",
        "查看 score 最近修改了什么",
        "查询 score 是否已经修复",
        "说明如何修复 score 恢复流程",
        "查看 score 的修复方案",
        "Show recent changes to score",
        "Please show recent changes to score",
        "Could you please check score regression status",
        "Check score regression status and list commits",
        "Explain how to fix worker recovery",
        "Check whether to clear stale receipts",
        "Summarize the steps to migrate the ledger",
        "检查 score 的回归状态，请勿修改",
        "核查 score 当前内容，不可改动任何文件",
    ):
        ro_t = {"task_id": f"ro-{abs(hash(ro_subj))}", "kind": "code", "subject": ro_subj, "write_scopes": ["score"]}
        assert retrieval.is_readonly_task(ro_t) is True, ro_subj
        assert retrieval.score_experience_for_task(exp_doc, ro_t)["reason"] == "readonly_excluded", ro_subj

    # `R30-P1-04` & `R31-P1-05`: Separate neutral `subject` + read-only query/interrogative `description`
    # (including standalone `How to ...?`, `如何...？`, and coordinated explanatory `Explain whether to update or delete files`)
    # MUST be excluded as read-only, while `检查日志并删除记录` and mutation `subject`/`description` pairs stay eligible!
    for ro_desc in (
        "Could you please inspect the recovery logs?",
        "How to fix retries?",
        "如何修复重试？",
        "如何安全地修复重试？",
        "怎么在不中断业务的情况下清理或删除过期回执？",
        "Explain whether to update or delete files",
        "Explain whether to update or to delete files",
        "Explain how to clean, rebuild, or to restore the ledger",
        "说明是否更新或删除文件",
        "When did we fix duplicate replay?",
        "Where is the outbox ledger updated?",
        "Do we need to fix or update score?",
        "Should we update or delete stale records?",
        "如何修复重试并删除旧回执？",
        "如何恢复并持久化旧回执？",
        "说明如何修复重试并删除旧回执",
        "How do I fix retries and then update score?",
        "How do I fix retries in router.py and then update score?",
        "Explain how to fix retries in src/router.py and then update score",
        "Explain how router.py needs to update and delete stale records",
        "Inspect router.py and update.py",
        "Inspect router.py and update-config.py",
        "Inspect router.py and update/retries.py",
        "Inspect router.py and update/retries",
        "Inspect router.py and update@2x.png",
        "Inspect router.py and update+config.py",
        "Inspect router.py and update按钮.tsx",
        "Inspect router.py and 更新按钮.tsx",
        "查看 router.py 和 更新按钮.tsx",
        "Inspect ./更新按钮.tsx",
        "Inspect ./score/更新按钮.tsx",
        "Inspect ../score/ui/更新按钮.tsx",
        "Inspect ./score/更新目录",
        "Inspect score/更新按钮",
        "Inspect src/ui/更新目录",
        "Inspect /score/更新目录",
        "查看/score/更新目录",
        "查看 /更新目录",
        "Inspect ./score/合并更新目录",
        "Inspect 合并更新按钮.tsx",
        "Inspect ./score/并发更新目录",
        "查看合并更新按钮.tsx",
        "读取合并更新按钮.tsx",
        "查看router.py和合并更新按钮.tsx",
        "Inspect src/数据合并更新.tsx",
        "Inspect ./代码合并更新目录",
        "Inspect ./score/自动合并更新目录",
        "Inspect ./score/合并和更新目录",
        "查看`自动合并更新的按钮.tsx`",
        "查看自动合并更新的按钮.tsx",
        "查看 更新按钮2.tsx",
        "查看 更新_按钮.tsx",
        "Inspect `更新按钮_v2.tsx`",
        "读取./更新按钮.tsx",
        "查看 ../更新按钮.tsx",
        "查看 ./score/更新按钮.tsx",
        "查看update.py的内容",
        "恢复功能有没有回归？",
        "回执逻辑是不是有问题？",
        "离线队列为什么会重复投递？",
        "回执是在哪里落盘的？",
        "回执在哪落盘？",
        "回执何时落盘？",
        "回执何时写入并落盘？",
        "回执在哪生成并落盘？",
        "请问回执何时写入并落盘？",
        "请问回执在哪生成并落盘？",
        "请问回执何时可以写入并落盘？",
        "请教一下回执在哪可以生成并落盘？",
        "请问回执何时可以写入并落盘",
        "回执可以自动写入并落盘吗？",
        "请教一下回执落盘逻辑",
        "说明回执何时写入并落盘",
        "回执哪里落盘了？",
        "回执什么时候落盘？",
        "回执落盘正常吗？",
        "回执落盘对不对？",
        "只看一下恢复逻辑，别改代码",
        "只看一下回执落盘逻辑",
        "只看一下重启后恢复逻辑",
        "只看一下重启后自动恢复逻辑",
        "只看一下重启后自动写入回执的逻辑",
        "只看一下重启后自动写入回执和日志的逻辑",
        "只看一下重启后自动写入回执和日志的逻辑和流程",
        "查看重启后自动写入回执和日志的逻辑和流程",
        "只看一下重启后自动写入回执和日志的时机和流程",
        "只看一下重启后自动写入回执和日志的逻辑及其流程",
        "只看一下重启后自动写入回执和日志的顺序",
        "只看一下重启后自动写入回执和日志的先后顺序",
        "只看一下重启后自动写入回执和日志的具体流程",
        "只看一下重启后自动写入回执和日志的详细执行步骤和触发时机",
        "会话回执不能自动恢复并落盘吗？",
        "会话回执无法自动恢复并落盘吗？",
        "回执没法自动写入并落盘吗？",
        "回执不会自动写入并落盘吗？",
        "检查回执有没有写入并落盘吗？",
        "确认服务有没有重启并恢复正常吗？",
        "确认服务有没有重启并恢复到正常状态吗？",
        "检查回执有没有写入并持久化成功吗？",
        "查看配置是否已经加载并更新成功吗？",
        "确认服务有没有重启并恢复正常？",
        "检查回执有没有写入并持久化成功？",
        "查看配置是否已经加载并更新成功？",
        "确认服务有没有重启并恢复正常",
        "检查回执有没有写入并持久化成功",
        "查看配置是否已经加载并更新成功",
        "检查回执有没有写入并落盘？",
        "会话回执无法自动恢复并落盘？",
        "会话回执不能自动恢复并落盘？",
        "回执已经写入并落盘了？",
        "查看重启后自动恢复的详细流程",
        "确认服务是否已经重启并恢复正常运行？",
        "检查回执有没有写入并持久化到磁盘？",
        "查看服务有没有重启并恢复了流量？",
        "查看重启后默认的恢复策略",
        "检查回执有没有漏发并落盘",
        "检查数据有没有写入并落盘成功？",
        "请问回执有没有重新写入并落盘？",
        "只看一下服务是否已经重启并恢复所有连接？",
        "确认服务是否已经重启并恢复正常对外服务？",
        "确认服务是否已经重启并恢复所有连接？",
        "请问服务是否自动恢复正常运行？",
        "请问数据能否自动持久化到磁盘？",
        "只看一下服务是否已经重启并恢复了所有连接？",
        "只看一下服务是否已经重启，并恢复了所有连接？",
        "只看一下服务是否已经重启，并且恢复了所有连接？",
        "确认服务是否已经重启，并恢复了所有连接？",
        "检查回执有没有写入并保存到磁盘？",
        "只看一下服务是否已经重启，并将回执保存到了磁盘？",
        "只看一下服务是否已经重启，并将回执保存了？",
        "确认服务是否已经重启，并将回执保存到了磁盘？",
        "确认服务是否已经重启，并将回执保存了？",
        "查看回执保存了什么",
        "检查缓存写回了哪些数据",
        "看看日志刷盘了没有",
        "查看数据存入了哪里",
        "查看数据写到了哪里",
        "查看回执导出到了哪里",
        "如何定位漏发原因，并修复重复投递？",
        "Explain the load/save logic in score",
        "Explain the load and save flow for score",
        "Explain the read and write flow for score",
        "Explain how to save and restore score",
        "查看日志，禁止保存任何文件",
        "查看日志，请不要保存文件",
        "查看日志，不要写回配置",
        "查看日志，不要保存任何文件",
        "查看日志，禁止导出任何文件",
        "查看日志，不要把回执保存到磁盘",
        "查看日志，请不要将结果导出为 score.json",
        "查看日志，别存文件",
        "Inspect logs, do not save any files",
        "Review score without saving changes",
        "Explain the load and save operations in score",
        "Explain the load and save functions in score",
        "Explain the load and save methods in score",
        "Explain the read and save operations for score",
        "Explain the load and save sequence for score",
        "Explain the load and save steps for score",
        "Explain the retry and save logic in score",
        "Review the load and save handler in score",
        "Review the load and save functions in score",
        "Explain the load, validate, and save functions in score",
        "Explain the load/save and add/remove functions in score",
        "Clarify how we load and save stale records",
        "Explain how we read and write score",
        "Explain how we load and export receipts to score.json",
        "查看回执保存的位置",
        "查看回执的保存位置",
        "确认服务是否已经重启，并将回执导出到了磁盘？",
        "确认回执是否已经导出为文件了？",
        "检查回执有没有写入并导出到磁盘？",
        "查看回执修改过什么",
        "回执保存过吗？",
        "查看日志，禁止在磁盘上保存任何文件",
        "查看日志，禁止向磁盘写入任何数据",
        "查看日志，不要将 JSON 回执保存到磁盘",
        "查看日志，不要在本地保存任何文件",
        "查看日志，禁止在本地磁盘上将 JSON 回执保存到任何文件",
        "查看日志，不要保存任何其他文件",
        "Review score without saving other files",
        "Explain the load and save functionality in score",
        "Explain the load and save code in score",
        "Explain the load and save commands in score",
        "Explain the load and save buttons in score",
        "Explain the load and save subsystem in score",
        "Review the load and save functionality in score",
        "如何检查日志并 export the receipt to score.json？",
        "说明如何读取配置并 export results to disk",
        "Explain the read and export to disk flow",
        "Explain the read and export to disk feature in score",
        "Explain the read and export to disk subsystem in score",
        "Explain the read and export to disk file format in score",
        "Explain the load and save file format in score",
        "Explain the load, transform, and export to disk feature in score",
        "Explain the import from disk and export to disk feature in score",
        "Check logs and export status and compare results to baseline",
        "Explain the import and export flow in score and how it maps to disk",
        "Explain the import and export of receipts to disk",
        "Explain the import and export flow from memory to disk in score",
        "Explain the import and export flow in score and its relation to disk",
        "Explain the import and export process to disk",
        "Explain the import and export flow to disk",
        "Explain the read and export pipeline to disk",
        "Review the import and export logic to S3",
        "Describe the import and export behavior into the database",
        "Check the import and export path to storage",
        "Inspect the read and export handler to disk",
        "Walk through the import and export process into score.json",
        "Summarize the import and export workflow to external storage",
        "Explain the import, transform, and export pipeline to S3",
        "Explain the import and export format as JSON",
        "Explain the import and export schema to the user",
        "Compare the import and export logic in v4 to v5",
        "Compare the read and export latency to baseline",
        "Compare the read and write latency to baseline",
        "Compare the import and export throughput to baseline",
        "Compare the import and export schema as JSON",
        "Explain the load and save flow to disk",
        "Explain the load and save logs in score",
        "Explain the import/export flow to disk",
        "Explain the load/save and import/export flows to disk",
        "Review the import and export logs and trace writes to disk",
        "Review the import and export status and check connection to db",
        "Inspect the import and export history and report latency to user",
        "Check logs and export status and show differences to user",
        "Check logs and export history and print output as json",
        "Check logs and export status and check the connection to db",
        "Check logs and export status and review the changes to score",
        "Check logs and export status and trace all writes to disk",
        "Check logs and export status and report its latency to user",
        "Compare the read and write schema as JSON",
        "查看score.py和配置文件.json",
        "查看回执.json和摘要.json",
        "Review the build and export to json pipeline",
        "查看导出到磁盘的日志",
        "检查回执导出到文件的记录",
        "查看导出为JSON的结果",
        "查看导出成CSV的详情",
        "查看写入到磁盘的日志",
        "查看保存到文件的记录",
        "查看导出回执到 score.json 的记录",
        "查看保存到 score.json 的日志",
        "查看重启后清理过期回执的逻辑",
        "性能日志可以自动写入并落盘吗？",
        "会话回执能自动恢复并落盘吗？",
        "查看重启后自动写入回执和日志的逻辑",
        "查看重启后自动恢复队列与回执的流程",
        "只看一下自动写入回执和日志的逻辑",
        "回执已经写入并落盘了吗？",
        "回执写入并落盘了吗？",
        "检查日志并看看回执落盘正常吗？",
        "查看配置并确认回执写入正常吗？",
        "查看重启后自动恢复队列的逻辑",
        "查看断电后异步落盘数据的流程",
        "只看一下自动写入回执的逻辑",
        "查看自动恢复队列的逻辑",
        "查看掉电后异步落盘机制",
        "查看OOM后自动恢复状态",
        "只看一下重启后自动恢复逻辑？",
        "查看断电后写入流程？",
        "查看崩溃后恢复流程",
        "确认一下断网后持久化机制",
        "查看重启后恢复的状态",
        "只看一下重启后落盘逻辑",
        "查看崩溃后写入流程",
        "确认一下崩溃后清理机制",
        "查看崩溃后更新的状态",
        "只看一下重启后恢复逻辑和写入流程",
        "确认一下回执落盘逻辑",
        "确认一下回执落盘的逻辑",
        "梳理一下缓存更新流程",
        "梳理一下缓存更新的流程",
        "只看一下修改之后的状态",
        "查看用来落盘的逻辑",
        "定位一下重复写入原因",
        "只做检查，不许改代码",
        "只看一下恢复逻辑",
        "看一下回执状态，千万别动代码",
        "查看只读模式下的恢复状态",
        "Explain how to create/update/delete score",
        "Explain the create/update flow for score",
        "Review the add/remove logic in score",
        "Explain the create/update and add/remove flows for score",
        "Explain the create/update flow and add/remove flow for score",
        "Explain the create/update flow in router.py and add/remove flow in score",
        "Review the create/update flow in router.py and add/remove flow in score",
        "Explain the append and truncate logic in score",
        "Explain the insert and upsert flow in score",
        "Explain the overwrite and restore behavior in score",
        "Explain the prepend and append mechanism in score",
        "Check the table and record count in db",
        "Check the table and record count in the database",
        "Check the audit and log entries in sqlite",
        "Inspect the table and log rows in sqlite",
        "Review the wal and log structure in database",
        "Review the crash and dump files in disk",
        "只读模式，排查恢复和回归问题",
        "[只读模式] 排查恢复和回归问题",
        "以只读模式排查恢复和回归问题",
        "在只读模式下，排查恢复和回归问题",
        "请在只读模式下排查问题",
        "请在只读模式下运行",
        "Run in read-only mode",
        "Please run in read-only mode",
        "Read-only mode: investigate recovery and regression",
        "Check the audit log and record count in db",
        "Explain the audit trail and log format in sqlite",
        "Review the user table, audit trail, and record schema in db",
        "Inspect the user table, schema, and log entries in sqlite",
        "Check tables and record count in db",
        "Compare schema and record types in database",
        "Find tables and dump files in disk",
        "Look at tables and record counts in sqlite",
        "Explain the create/update flow in the score module and add/remove flow in the score module",
        "Review the create/update handler in the score module and add/remove handler in the score module",
        "Review the create/update handler in `score.py` and add/remove handler in `score.py`",
        "Review the create/update handler in `score.py:42` and add/remove handler in `score.py:42`",
        'Review the create/update handler in "src/my score.py:42" and add/remove handler in "src/my score.py:42"',
        'Review the create/update handler in "my score.py:42" and add/remove handler in "my score.py:42"',
        'Review the create/update handler in "src/foo and bar.py:42" and add/remove handler in "src/foo and bar.py:42"',
        'Review the create/update handler in "foo and bar.py:42" and add/remove handler in "foo and bar.py:42"',
        'Inspect "update button.tsx"',
        "Explain the create/update flow during crash recovery and add/remove flow during crash recovery",
        "Clarify how we update and delete stale records",
        "Confirm whether router.py updates score on retry",
        "Walk through the create/update flow for score",
        "Review the create/update handler and add/remove handler in score",
        "Explain the create/update path and add/remove path in score",
        "Review the add/remove logic and create/update logic in score",
        "Explain the create flow and delete flow for score",
        "Compare create/update logic, add/remove logic, and delete logic",
        "Review the add/remove and create/update logic in score",
        "Explain the create, update, and delete flows for score",
        "Review the patch, update, and delete flows for score",
        "Explain create/update and add/remove flows for score",
        "Explain the create/update and add/remove of score",
        "如何修复 router.py 的重试并删除旧回执？",
        "如何检查日志并update配置？",
        "说明如何检查日志并update配置文件",
        "Explain how to safely update and then delete files",
        "Explain how to update files in order to fix retries",
        "Check logs and export status, trace writes to disk",
        "Check logs and export status, trace all writes to disk",
        "Check logs and export status and review changes to score",
        "Check logs and export status and review the changes to score",
        "Check logs and export status, track changes to score",
        "Check logs and export status, monitor writes to disk",
        "Check logs and export status and check the results to baseline",
        "Track changes to score",
        "Monitor writes to disk",
        "Watch changes to score",
    ):
        ro_desc_task = {
            "task_id": f"ro-desc-{abs(hash(ro_desc))}",
            "kind": "code",
            "subject": "Recovery regression",
            "description": ro_desc,
            "write_scopes": ["score"],
            "scenario_ids": list(exp_doc.get("scenario_ids") or ["retry"]),
        }
        assert retrieval.is_readonly_task(ro_desc_task) is True, ro_desc
        assert retrieval.task_is_eligible_for_experience(exp_doc, ro_desc_task)[0] is False, ro_desc
        assert retrieval.score_experience_for_task(exp_doc, ro_desc_task)["reason"] == "readonly_excluded", ro_desc

    for r44_ro_q in (
        "请问回执何时可以写入并落盘？",
        "请教一下回执在哪可以生成并落盘？",
        "只看一下重启后恢复逻辑",
        "只看一下重启后自动恢复逻辑",
        "查看断电后写入流程",
        "查看崩溃后写入流程",
    ):
        r44_ro_task = {
            "task_id": f"r44-ro-{abs(hash(r44_ro_q))}",
            "kind": "code",
            "subject": "Recovery regression",
            "description": r44_ro_q,
            "write_scopes": ["score"],
            "scenario_ids": ["retry"],
        }
        assert retrieval.is_readonly_task(r44_ro_task) is True, r44_ro_q
        ok_r44, diag_r44 = retrieval.task_is_eligible_for_experience(exp_doc, r44_ro_task)
        assert ok_r44 is False and diag_r44["score"] == 0.0, (r44_ro_q, diag_r44)

    for rw_desc in (
        "检查日志并删除记录",
        "检查是否漏发回执，修复重复投递",
        "检查是否漏发回执，并修复重复投递",
        "检查回执是否丢失然后修复重复投递",
        "Inspect logs, update配置文件",
        "Inspect logs and update配置文件",
        "查看日志，请update score",
        "检查日志并update配置",
        "查看回执然后fix重复投递",
        "检查日志并create/update配置",
        "检查日志并修改router.py",
        "检查日志并修改配置.json",
        "查看日志，修改配置.json",
        "查看router.py并修改更新按钮.tsx",
        "检查score并修改配置.json",
        "查看v3然后删除旧日志.log",
        "检查api并更新文档.md",
        "Review the patch and update score",
        "Check score and fix logic",
        "Review the commit and update schemas",
        "Inspect the patch and delete records",
        "Check the change and update rules",
        "Review the patch and fix callbacks",
        "Inspect the commit and clear logs",
        "Check the patch and remove hooks",
        "Inspect the patch and restore state of score",
        "Inspect the patch and fix flow in score",
        "Review the create/update flow and fix callbacks",
        "Inspect the restore flow and delete records",
        "Explain the create flow and then delete handlers from score",
        "Explain the create/update flow and please add/remove handlers",
        "修复只读模式下的恢复回归",
        "Fix read-only mode recovery regression in score",
        "修复识别改动的逻辑",
        "不要只看表面，修复恢复回归",
        "恢复功能有没有回归？如果有，请修复",
        "检查集合并修改配置.json",
        "查看组合并更新配置.json",
        "检查聚合并且修改配置.json",
        "检查耦合并且删除旧日志.log",
        "修改回执落盘逻辑",
        "定位并修复重复写入",
        "确认回执有没有落盘后修复恢复逻辑",
        "检查日志后恢复队列",
        "确认回执有没有落盘后恢复队列",
        "检查日志后持久化回执",
        "检查日志后恢复队列并检查是否正常",
        "检查日志后持久化回执并检查是否成功",
        "检查日志后恢复队列并检查是否正常？",
        "检查日志后持久化回执并检查是否成功？",
        "恢复队列并检查是否正常？",
        "修复回执并确认正常吗？",
        "先修复回执并确认正常吗？",
        "直接更新配置并确认正常吗？",
        "把旧文件删除并确认干净吗？",
        "先恢复队列并确认正常吗？",
        "先检查日志并删除过期记录，可以吗？",
        "先检查日志并删除过期记录吗？",
        "先检查性能日志并删除过期记录吗？",
        "检查性能并删除过期记录吗？",
        "核对已部署配置并更新白名单吗？",
        "查看会话日志并清理旧文件吗？",
        "输出已过期日志并清理旧文件吗？",
        "打印已失效记录并删除旧文件吗？",
        "导出已部署配置并更新白名单吗？",
        "备份已过期数据并清理旧文件吗？",
        "检查回执有没有漏发并修复重复投递吗？",
        "请问能否先检查性能日志并删除过期记录？",
        "请问可以先检查已部署配置并更新白名单吗？",
        "请问是否可以先检查日志并删除过期记录？",
        "请问是否可以先检查已部署配置并更新白名单吗？",
        "是否可以先检查日志并删除过期记录？",
        "请问可不可以先检查性能日志并删除过期记录？",
        "请问是否可以删除过期记录？",
        "检查队列有没有断开并恢复队列吗？",
        "检查回执有没有丢失并持久化回执吗？",
        "检查崩溃后更新默认的策略",
        "检查崩溃后删除原有的规则",
        "检查崩溃后清理默认的日志",
        "删除已过期记录并更新配置吗？",
        "清理已经失效的日志并确认正常吗？",
        "检查崩溃后删除过时的规则",
        "检查崩溃后更新过时的策略",
        "检查崩溃后删除之前的规则",
        "检查崩溃后清理之前的日志",
        "检查配置有没有缺失并写入默认配置",
        "检查回执有没有漏发并落盘回执",
        "定位配置在哪加载并提交新配置",
        "查明为什么重复投递并重新修复回执",
        "排查为什么队列堆积并彻底清理旧文件",
        "检查连接是否断开并自动恢复待发队列",
        "排查待发回执有没有丢失并强制持久化回执",
        "请问能否先检查日志并彻底清理旧文件？",
        "请问能否检查回执并重新修复重复投递？",
        "请问可以检查连接并自动恢复待发队列吗？",
        "请问能否一并删除过期记录？",
        "请问是否可以重新写入默认配置？",
        "检查令牌有没有过期并清理到期令牌",
        "检查配置有没有缺失并立即写入到配置文件中",
        "排查待发回执有没有丢失并强制持久化到磁盘",
        "查看日志，把回执持久化到磁盘",
        "检查状态并把待发队列恢复",
        "检查回执有没有丢失并把回执持久化到磁盘",
        "排查崩溃原因并将待发回执持久化",
        "请问能否把待发回执持久化到磁盘？",
        "请问能否自动恢复待发队列？",
        "请问能否同步持久化待发回执？",
        "请问可以自动持久化未发回执吗？",
        "先检查日志。自动恢复待发队列。",
        "查看日志，将回执保存到 score 文件中",
        "查看日志，把回执保存到配置文件中",
        "检查配置有没有缺失并保存默认配置",
        "检查日志有没有报错并删除正常记录",
        "排查回执有没有异常并覆盖正常配置",
        "检查状态有没有漂移并恢复正常配置",
        "请问能否自动更新正常连接配置？",
        "请问能否自动清理正常日志？",
        "检查队列是否已经断开并恢复待发队列吗？",
        "检查主库是否已经宕机并恢复备库流量吗？",
        "Review the logs and save the receipt to score.json",
        "Read the logs and save the receipt to score.json",
        "查看日志，将回执导出到 score 文件中",
        "查看日志，把回执写到配置文件中",
        "查看日志，把回执存到配置文件中",
        "回执为什么丢失，并修复重复投递",
        "为什么回执会漏发，并修复重复投递",
        "队列在哪卡死，并清理积压任务",
        "回执何时超时，并恢复待发队列",
        "检查./score和保存配置.json",
        "检查router.py 和 保存配置.json",
        "查看./log和刷盘数据.json",
        "查看./log和写到配置.json",
        "查看./log和导出到结果.json",
        "查看./log和导出为结果.json",
        "查看./log和导出回执到结果.json",
        "查看日志，并导出回执到 score.json",
        "查看日志，并将回执导出为 score.json",
        "查看日志，并把回执导出为 score.json 文件",
        "查看日志，并导出回执到磁盘文件中",
        "查看日志，并将回执导出到 score.json",
        "查看日志，将回执导出成 score.json",
        "查看日志，并把回执导出",
        "Review the logs and export the receipt to score.json",
        "Inspect logs, export the receipt to score.json",
        "Check the load and clear logs",
        "Inspect the load and delete records",
        "Check the sync and update schemas",
        "Review the sync and fix callbacks",
        "Inspect the fetch and restore state of score",
        "Check the sync and fix logic in score",
        "Check the load and update functions in score",
        "检查流水并修复过账逻辑",
        "排查账单并更新过账状态",
        "检查配置并删除过渡字段",
        "查看缓存并清理过剩连接",
        "排查内存并清理过量缓存",
        "检查队列并移除过限请求",
        "Fix recovery regression in score and do not save other files",
        "Fix recovery regression in score without saving other files",
        "Fix recovery regression in score without saving any other files",
        "Fix recovery regression in score and do not save any other files",
        "修复恢复回归，不要保存其他文件",
        "修复恢复回归，不要保存任何其他文件",
        "修复恢复回归，不要在磁盘上保存任何其他文件",
        "修复恢复回归，不要把属于其他模块的文件删除",
        "查看日志，并导出 JSON 回执到 score.json",
        "查看日志，并导出 score.json 到磁盘",
        "查看日志，并导出score.json到磁盘",
        "Review logs and export the full receipt for this request to score.json",
        "Review logs and export the receipt and the summary to score.json",
        "Review logs and export receipts, logs, and summaries to score.json",
        "Review logs and export snapshot to backup records",
        "Inspect state and export data to local logs",
        "Check score and export audit to json report",
        "Review logs and export the receipt to score module",
        "Check the sync and restore modules in score",
        "Inspect the load and write code in score",
        "Check the fetch and save endpoints in score",
        "Explain the retry and fix duplicate replay",
        "Explain the build and delete stale artifacts",
        "Explain the release and update version tags",
        "Explain the lock and clear pending tasks",
        "Explain the dump and fix broken records",
        "Explain the sync and repair outbox receipts",
        "Explain the retry and fix score",
        "Explain the build and clear cache",
        "Explain the load and save pending receipts",
        "Explain the load and save stale records in score",
        "查看日志，并导出回执和摘要到 score.json",
        "查看日志，并导出回执和摘要到score.json",
        "查看日志并将回执和摘要导出到score.json",
        "查看日志并把配置和状态保存到config.json",
        "查看日志并把配置与参数写入到config.yaml",
        "检查状态并将回执与结果落盘到out.json",
        "查看日志，把回执和摘要写到score.json",
        "查看日志，将配置和状态存到config.json",
        "Review logs and export the receipt and audit logs to score.json",
        "Review logs and export receipts, logs, metrics, traces, and summaries to score.json",
        "Review logs and export the latest receipt for the most recent request to score.json",
        "Review logs and export the receipt for that request to score.json",
        "Explain the load and save logs to disk",
        "Explain the load and save records to score.json",
        "Explain the load and write report to score.json",
        "Explain the load and save state as JSON",
        "Explain the load and save logs as CSV",
        "Explain the load and save summary as markdown",
        "Explain the load and write report as PDF",
        "Explain the load and save results as JSON",
        "Review logs and export status and summary to score.json",
        "Inspect logs and import/export receipts to score.json",
        "Check status and read/export logs to score.json",
        "Review logs and export flow to score.json",
        "Explain the read and export receipts to score.json",
        "Explain the load and save the receipt to score.json",
        "Explain the bug and fix score",
        "Check the load and update code in score",
        "检查崩溃后清理保存到磁盘的日志",
        "检查崩溃后删除导出到磁盘的记录",
        "Explain the read flow and then export results to disk",
        "查看日志，不要忘记更新配置",
        "查看./log和删除记录.json",
        "检查崩溃后删除失效的规则",
        "检查崩溃后删除已失效的规则",
        "检查崩溃后清理已过期的策略",
        "检查崩溃后清理所有已经过期的策略",
        "核对配置并更新白名单吗？",
        "输出摘要并清理旧文件吗？",
        "显示状态并删除失效记录吗？",
        "检查崩溃后清理过期的日志",
        "检查崩溃后删除过期的日志",
        "排查报错后更新错误的状态",
        "排查报错后更新错误的策略",
        "检查断网后删除失效的记录",
        "排查超时后清空残留的列表",
        "检查失败后回填缺失的内容",
        "排查异常后覆盖损坏的记录",
        "检查然后删除过期的记录",
        "检查崩溃后清理旧日志",
        "检查是否漏发回执并修复重复投递？",
        "恢复队列并检查是否正常",
        "持久化回执并检查是否成功",
        "检查./score和删除旧文件.log",
        "检查./score和更新配置.json",
        "检查./score和恢复队列",
        "可以修复一下回执吗？",
        "请问可以更新一下配置吗？",
        "更新一下配置可以吗？",
        "排查后清理日志",
        "检查日志后更新逻辑",
        "检查崩溃后恢复队列",
        "查看崩溃后修复逻辑",
        "定位回执在哪生成并修复漏发",
        "找出回执何时写入并修复落盘问题",
        "查明为什么重复投递并修复回执",
        "检查./score和删除旧文件",
        "检查./score和更新代码",
        "检查./目录和删除旧文件",
        "检查./目录和更新代码",
        'Inspect logs, "update score.py"',
        'Inspect logs, "Fix src/my score.py"',
        '查看日志，"修改配置.json"',
        "检查日志后修改代码",
        "排查问题后修复逻辑",
        "分析原因以修复实现",
        "排查异常之后修改模块",
        "当连接断开时（无论何时）恢复待发队列",
        "不管什么时候崩溃，恢复待发回执",
        "不论在哪里失败都清理临时文件",
        "无论哪里报错都清理临时文件",
        "检查是否漏发回执并修复重复投递",
        "查看/更新按钮",
        "Check whether outbox lost receipts, fix duplicate replay",
        "Check whether outbox lost receipts and fix duplicate replay",
        "Inspect whether score drifted and update ledger",
        "Confirm whether outbox crashed and restore pending intents",
        "Check score recovery ledger and then fix duplicate replay",
        "Inspect router.py. Fix duplicate replay in score.",
        "Inspect logs and update/delete stale receipts",
        "Check logs and add/remove stale entries",
        "Inspect score ledger to safely update files",
        "When outbox crashes, fix duplicate replay",
        "When restarting the worker, restore pending intents",
        "Where stale receipts exist, delete them",
        "Do the schema migration and update score",
        "Have the worker persist intents and clear the queue",
        "Should a crash occur, restore pending intents",
        "Export trace, diff, and report to out.json",
        "Export status and report to out.json",
        "Export receipts and audit logs to out.json",
        "Check logs and export status to out.json",
        "Check logs and export receipts and trace logs to out.json",
        "Check logs and export receipts and query results to out.json",
        "Review logs and export the receipt and query results to score.json",
        "Review logs and export the receipt and trace logs to score.json",
        "Review logs and export the receipt and diff report to score.json",
        "Review logs and export the receipt and check results to score.json",
        "Review logs and export the receipt and review summary to score.json",
        "Review logs and export the receipt and report summary to score.json",
        "Review logs and export receipts, trace logs, and query results to out.json",
        "Review logs and export receipts and query results from yesterday to out.json",
        "Monitor writes to disk and append counts to score.json",
        "Track changes to score and record them in score.json",
        "Track changes to score and record them in the database",
        "Track changes to score and log them to the file score.json",
        "Track changes to score and dump them into the ledger",
        "Track changes to score and record the counts in a file",
        "Watch changes to score and append them to score.log",
    ):
        rw_desc_task = {
            "task_id": f"rw-desc-{abs(hash(rw_desc))}",
            "kind": "code",
            "subject": "Recovery regression",
            "description": rw_desc,
            "write_scopes": ["score"],
        }
        assert retrieval.is_readonly_task(rw_desc_task) is False, rw_desc
        assert retrieval.task_is_eligible_for_experience(exp_doc, rw_desc_task)[0] is True, rw_desc

    # `SB-R41-P1-01`: Linear-time O(n) prepositional qualifier matching (zero catastrophic backtracking at n=200)!
    t0_redos = time.perf_counter()
    assert (
        remember.is_readonly_directive_text("Explain the create flow" + " in a" * 200 + " and update score")
        is False
    )
    assert (time.perf_counter() - t0_redos) < 0.05

    # `SB-R31-P1-01`: Deterministic extraction succeeds when `task_row["write_scopes"] == ["."]` (root wildcard contract),
    # anchoring `payload["write_scopes"]` to the concrete modified files (`["score"]`, never `["."]`)!
    atts_r31 = store.list_attempts(gid)
    rej_att_r31 = [a for a in atts_r31 if a["status"] == "rejected"][0]
    ver_att_r31 = [a for a in atts_r31 if a["status"] == "verified" and a["task_id"] == rej_att_r31["task_id"]][0]
    det_from_root_scope = extract.build_deterministic_experience(
        repo_root=str(repo.resolve()),
        role="worker",
        config=router.profile_fingerprint(prof),
        source={
            "source_id": "src-root-sc",
            "candidate_sha": ver_att_r31["candidate_commit"],
            "evidence_digest": exp_doc["evidence_refs"][0],
            "goal_id": gid,
            "task_id": ver_att_r31["task_id"],
        },
        task_row={
            "subject": "Fix delivery intent recovery in score",
            "description": "Persist receipt atomically",
            "write_scopes": ["."],
            "scenario_ids": ["retry"],
            "base_commit": ver_att_r31["base_commit"],
        },
        rejected_attempt={
            "candidate_commit": rej_att_r31["candidate_commit"],
            "oracle_receipt_json": json.dumps(rej_att_r31["oracle_receipt"]),
            "rejection_reason": rej_att_r31["rejection_reason"],
        },
        challenge_pair=None,
    )
    assert det_from_root_scope is not None
    assert det_from_root_scope["declared_write_scopes"] == ["."]
    assert det_from_root_scope["write_scopes"] == ["score"]

    rw_split_subj_mut = {
        "task_id": "rw-split-1",
        "kind": "code",
        "subject": "Fix recovery regression in score",
        "description": "Could you please inspect the recovery logs first?",
        "write_scopes": ["score"],
    }
    rw_split_desc_mut = {
        "task_id": "rw-split-2",
        "kind": "code",
        "subject": "Inspect recovery regression in score",
        "description": "Repair duplicate receipt delivery on restart.",
        "write_scopes": ["score"],
    }
    for split_rw in (rw_split_subj_mut, rw_split_desc_mut):
        assert retrieval.is_readonly_task(split_rw) is False, split_rw
        assert retrieval.score_experience_for_task(exp_doc, split_rw)["score"] >= retrieval.MIN_RETRIEVAL_SCORE, split_rw

    for sl_subj, sl_desc in (
        ("Inspect recovery", "Create/update score"),
        ("Review outbox", "Fix/repair duplicate replay"),
        ("Inspect recovery logs", "update配置文件"),
        ("查看恢复日志", "update配置文件"),
        ("查看恢复日志", "请update score"),
    ):
        sl_t = {
            "task_id": f"rw-slash-{abs(hash(sl_subj + sl_desc))}",
            "kind": "code",
            "subject": sl_subj,
            "description": sl_desc,
            "write_scopes": ["score"],
        }
        assert retrieval.is_readonly_task(sl_t) is False, (sl_subj, sl_desc)
        assert retrieval.task_is_eligible_for_experience(exp_doc, sl_t)[0] is True, (sl_subj, sl_desc)

    for rw_subj in (
        "Check score recovery ledger and fix duplicate replay",
        "Inspect score recovery ledger and fix duplicate replay",
        "Investigate score outbox crash and repair pending receipt",
        "Query pending intents in score to repair restart delivery",
        "检查 score 的回执状态并更新挂起队列",
    ):
        rw_t = {"task_id": f"rw-{abs(hash(rw_subj))}", "kind": "code", "subject": rw_subj, "write_scopes": ["score"]}
        assert retrieval.is_readonly_task(rw_t) is False, rw_subj
        assert retrieval.score_experience_for_task(exp_doc, rw_t)["score"] >= retrieval.MIN_RETRIEVAL_SCORE, rw_subj

    # 1b2 (`R29-P1-05` & `R30-P1-05`): `skill_tool` experience requiring `observation_file="src/ledger.json"` is INELIGIBLE
    # when the task's effective `write_scopes` (either explicit OR inherited from `contract` when `task` omits `write_scopes`!)
    # only authorize `"src/worker.py"` (while `"skill"` mode and broad `"."` contract scopes remain eligible)!
    obs_exp_probe = {
        "write_scopes": ["src"],
        "scenario_ids": ["retry"],
        "signature_tokens": ["delivery", "recovery"],
        "capability_binding": {
            "capability": "recovery.ledger.v1",
            "observation_file": "src/ledger.json",
            "spec": {},
        },
    }
    narrow_contract = {"write_scopes": ["src/worker.py"], "sources": [], "protected_paths": []}
    narrow_worker_task = {"subject": "Fix delivery recovery", "scenario_ids": ["retry"], "write_scopes": ["src/worker.py"]}
    inherited_narrow_task = {"kind": "code", "subject": "Fix delivery recovery", "scenario_ids": ["retry"]}
    ok_tool_narrow, diag_tool_narrow = retrieval.task_is_eligible_for_experience(
        obs_exp_probe, narrow_worker_task, deployed_mode="skill_tool", contract=narrow_contract
    )
    assert ok_tool_narrow is False
    assert diag_tool_narrow["reason"] == "incompatible_observation_file_write_scope"
    ok_tool_inh, diag_tool_inh = retrieval.task_is_eligible_for_experience(
        obs_exp_probe, inherited_narrow_task, deployed_mode="skill_tool", contract=narrow_contract
    )
    assert ok_tool_inh is False
    assert diag_tool_inh["reason"] == "incompatible_observation_file_write_scope"
    ok_skill_inh, diag_skill_inh = retrieval.task_is_eligible_for_experience(
        obs_exp_probe, inherited_narrow_task, deployed_mode="skill", contract=narrow_contract
    )
    assert ok_skill_inh is True
    assert diag_skill_inh["matched_scopes"] == ["src"]
    # Inherited empty contract scope -> read-only excluded!
    ro_contract = {"write_scopes": [], "sources": [], "protected_paths": []}
    assert retrieval.is_readonly_task(inherited_narrow_task, contract=ro_contract) is True
    assert retrieval.score_experience_for_task(obs_exp_probe, inherited_narrow_task, contract=ro_contract)["reason"] == "readonly_excluded"
    # Broad root `"."` contract scope authorizes `src/ledger.json` without inflating unrelated tasks' scope score!
    root_contract = {"write_scopes": ["."], "sources": [], "protected_paths": ["judge.py"]}
    ok_tool_root, _ = retrieval.task_is_eligible_for_experience(
        obs_exp_probe, inherited_narrow_task, deployed_mode="skill_tool", contract=root_contract
    )
    assert ok_tool_root is True
    ok_skill_narrow, _ = retrieval.task_is_eligible_for_experience(
        obs_exp_probe, narrow_worker_task, deployed_mode="skill"
    )
    assert ok_skill_narrow is True
    ok_tool_wide, _ = retrieval.task_is_eligible_for_experience(
        obs_exp_probe,
        {"subject": "Fix delivery recovery", "scenario_ids": ["retry"], "write_scopes": ["src/worker.py", "src/ledger.json"]},
        deployed_mode="skill_tool",
    )
    assert ok_tool_wide is True

    # 1c (`R28-P1-04` full checker-to-rollout path): Active `skill_tool` experience observing duplicate durable effects
    # alongside malformed `"receipts": null` immediately triggers `duplicate_effect` rollback to `disabled`!
    if retrieval.sandbox.detect_os_sandbox().get("available"):
        cap_bind_r28 = {
            "capability": "recovery.ledger.v1",
            "spec": {"require_intent_before_effect": True, "max_pending_intents": 0},
            "observation_file": "score_ledger.json",
        }
        (exp_r28_cap,) = experience.extract_experiences(
            store, repo, capability_binding=cap_bind_r28
        )["created"]
        _qualify_experience_with_trusted_trial(store, repo, exp_r28_cap, mode="skill_tool")
        experience.transition_experience(store, repo, exp_r28_cap, target_state="shadow")
        probe_task_r28 = {
            "task_id": "t-r28-probe",
            "kind": "code",
            "subject": "Fix delivery intent outbox recovery in score",
            "description": "Prevent duplicate replay on crash",
            "write_scopes": ["score", "score_ledger.json"],
        }
        retrieval.retrieve_experience(
            store, repo, probe_task_r28, role="worker", profile=prof, goal_id="g-sh-r28", dispatch_id="sh-r28"
        )
        for pct_r28 in (10, 25, 50):
            experience.transition_experience(store, repo, exp_r28_cap, target_state="canary", canary_percent=pct_r28)
            _record_verified_worker_canary_hit(store, repo, exp_r28_cap, prof, probe_task_r28, f"r28-c{pct_r28}")
        experience.transition_experience(store, repo, exp_r28_cap, target_state="active")
        assert [x for x in experience.list_experiences(store, repo) if x["id"] == exp_r28_cap][0]["state"] == "active"

        wt_r28 = repo.parent / "r28_malformed_receipt_wt"
        wt_r28.mkdir(exist_ok=True)
        (wt_r28 / "score_ledger.json").write_text(
            json.dumps(
                {
                    "expected_requests": ["a"],
                    "intents": ["a"],
                    "effects": [{"request": "a", "effect": "1"}, {"request": "a", "effect": "2"}],
                    "receipts": None,
                }
            ),
            encoding="utf-8",
        )
        live_hit_r28 = retrieval.retrieve_experience(
            store, repo, {**probe_task_r28, "task_id": "t-live-dup"}, role="worker", profile=prof, goal_id="g-live-r28", dispatch_id="live-r28-dup"
        )
        assert live_hit_r28["inject"] is True and live_hit_r28["selected"] == exp_r28_cap
        experience.observe_experience_dispatch(
            store, repo, "live-r28-dup", dispatched=True, observably_used=None, actual_usd=0.01, outcome="unknown"
        )
        cap_verdict_err = learn.verify_worktree_capability(
            store, repo, f"exp:{exp_r28_cap}", "live-r28-dup", wt_r28, None
        )
        assert cap_verdict_err is not None and "duplicate_durable_effect" in cap_verdict_err
        after_dup_malformed = [x for x in experience.list_experiences(store, repo) if x["id"] == exp_r28_cap][0]
        assert after_dup_malformed["state"] == "disabled"

    # 2 (`R27-P2-05`): Oversized file in `_capture_suite_files` exits via `stat().st_size` before reading bytes
    big_suite = repo.parent / "r27_big_suite"
    big_suite.mkdir()
    big_file = big_suite / "huge.bin"
    with big_file.open("wb") as fh:
        fh.seek(challenge._MAX_REPLAY_BUNDLE_BYTES + 1024)
        fh.write(b"x")
    assert challenge._capture_suite_files(big_suite) is None

    # 3 (`R27-P1-04`): Two real `challenge.compare` suites (`suite_a`, then `suite_b`) against a `G1 -> G2` delivery pair
    # preserve ALL earlier valid `evidence_digest`s so an active experience extracted after `suite_a` is NEVER invalidated by `suite_b`!
    from test_v3_contracts import SCRIPT

    (repo / "judge.py").write_text(
        SCRIPT.replace('    assert Path("score").read_text() == "10"\n', ""),
        encoding="utf-8",
    )
    git(repo, "commit", "-am", "fixture: r27 flexible describe baseline")
    store_mc = KapiStore(repo.parent / "r27_multi_challenge.db")
    opts_mc = dict(oracle_cmd="python3 judge.py", protected_paths=["judge.py"], target_metric=30, metric_direction="higher")
    c_mc1 = contracts.compile_contract(repo, "export", write_scopes=["score"], **opts_mc)
    g_mc1 = store_mc.create_goal(title="MC1", objective="O1", repo_root=repo, **opts_mc, contract=c_mc1, request_id="r27-mc1", max_rounds=6)
    learn.configure(store_mc, repo, profile=prof, role="worker", total=3.0)
    add(store_mc, g_mc1["goal_id"], "Initial delivery score 30", c_mc1["scenario_ids"], write_scopes=["score"])
    start(store_mc, g_mc1["goal_id"])
    tick(store_mc, g_mc1["goal_id"], score=30)
    tick(store_mc, g_mc1["goal_id"])
    mc1_sha = store_mc.get_goal(g_mc1["goal_id"])["final"]["receipt"]["candidate_commit"]

    git(repo, "checkout", "--quiet", "-B", "r27-mc2-branch", mc1_sha)
    c_mc2 = contracts.compile_contract(repo, "export", base_branch="r27-mc2-branch", write_scopes=["score"], **opts_mc)
    g_mc2 = store_mc.create_goal(title="MC2", objective="O2", repo_root=repo, base_branch="r27-mc2-branch", **opts_mc, contract=c_mc2, request_id="r27-mc2", max_rounds=6)
    add(store_mc, g_mc2["goal_id"], "Repair watermark recovery to 45", c_mc2["scenario_ids"], write_scopes=["score"])
    start(store_mc, g_mc2["goal_id"])
    tick(store_mc, g_mc2["goal_id"], score=45)
    tick(store_mc, g_mc2["goal_id"])
    mc2_sha = store_mc.get_goal(g_mc2["goal_id"])["final"]["receipt"]["candidate_commit"]
    git(repo, "checkout", "--quiet", "main")

    def _make_ext_suite(name: str, threshold: int) -> Path:
        sdir = repo.parent / name
        sp = sdir / "openspec/changes/recheck/specs/recovery/spec.md"
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(
            f"## ADDED Requirements\n### Requirement: Score{threshold}\nScore MUST reach {threshold}.\n"
            f"\n#### Scenario: Check{threshold}\n- **WHEN** score >= {threshold}\n- **THEN** check passes\n",
            encoding="utf-8",
        )
        (sdir / "judge.py").write_text(
            "import json, os, pathlib\n"
            "req = json.loads(pathlib.Path(os.environ['KAPI_ORACLE_INPUT']).read_text())\n"
            "out = pathlib.Path(os.environ['KAPI_ORACLE_OUT'])\n"
            f"ok = int(float(pathlib.Path('score').read_text().strip())) >= {threshold}\n"
            "checks = []\n"
            "for idx, sid in enumerate(req['scenario_ids']):\n"
            "    art = out.parent / f'ev-{idx}.txt'\n"
            "    art.write_text(f'{sid}:{ok}')\n"
            "    checks.append({'id': sid, 'passed': ok, 'evidence': art.name})\n"
            "out.write_text(json.dumps({'version': 2, 'passed': all(c['passed'] for c in checks), 'checks': checks}))\n",
            encoding="utf-8",
        )
        return sdir

    suite_mc_a = _make_ext_suite("r27_suite_mc_a", 35)
    suite_mc_b = _make_ext_suite("r27_suite_mc_b", 40)

    prev_mca = challenge.compare(
        store_mc, goal_id=g_mc1["goal_id"], candidate=mc2_sha, suite=suite_mc_a, change="recheck", expect_digest=None, include_paths=[]
    )
    assert challenge.compare(
        store_mc, goal_id=g_mc1["goal_id"], candidate=mc2_sha, suite=suite_mc_a, change="recheck", expect_digest=prev_mca["digest"], include_paths=[]
    )["ok"] is True

    (exp_mca_id,) = experience.extract_experiences(store_mc, repo)["created"]
    _qualify_experience_with_trusted_trial(store_mc, repo, exp_mca_id, mode="skill")
    with store_mc._ro() as conn:
        digests_after_first = experience.live_evidence_digests(conn, str(repo.resolve()))
        assert len(digests_after_first) == 1

    # Now run a SECOND distinct challenge suite (`suite_mc_b`) comparing the exact same `mc1_sha -> mc2_sha`!
    prev_mcb = challenge.compare(
        store_mc, goal_id=g_mc1["goal_id"], candidate=mc2_sha, suite=suite_mc_b, change="recheck", expect_digest=None, include_paths=[]
    )
    assert challenge.compare(
        store_mc, goal_id=g_mc1["goal_id"], candidate=mc2_sha, suite=suite_mc_b, change="recheck", expect_digest=prev_mcb["digest"], include_paths=[]
    )["ok"] is True
    remember.drain(store_mc, str(repo.resolve()))
    with store_mc._ro() as conn:
        digests_after_second = experience.live_evidence_digests(conn, str(repo.resolve()))
    assert digests_after_first < digests_after_second
    assert len(digests_after_second) == 2
    experience.audit_repo_experiences(store_mc, repo)
    assert [x for x in experience.list_experiences(store_mc, repo) if x["id"] == exp_mca_id][0]["state"] == "qualified"

    # 4 (`R27-P2-01`): Safety disablement inside `transition_experience` / `advance_experience_rollout` commits even on ValueError!
    _qualify_experience_with_trusted_trial(store, repo, exp_id, mode="skill")
    experience.transition_experience(store, repo, exp_id, target_state="shadow")
    with store._tx() as conn:
        erow = conn.execute(
            "SELECT payload FROM learn_experiences WHERE project=? AND id=?",
            (str(repo.resolve()), exp_id),
        ).fetchone()
        bad_payload = {**json.loads(erow["payload"]), "evidence_refs": ["f" * 64]}
        conn.execute(
            "UPDATE learn_experiences SET payload=? WHERE project=? AND id=?",
            (json.dumps(bad_payload, sort_keys=True), str(repo.resolve()), exp_id),
        )
    with pytest.raises(ValueError, match="illegal_experience_state_transition|disabled_experience_terminal"):
        evaluation.advance_experience_rollout(store, repo, exp_id)
    after_rollout_err = [x for x in experience.list_experiences(store, repo) if x["id"] == exp_id][0]
    assert after_rollout_err["state"] == "disabled"
    assert after_rollout_err["reason"] in ("evidence_invalidated", "experience_content_drift")

    # Also verify `transition_experience` commits safety disablement when delivery evidence is invalidated (`evidence_invalidated`)!
    experience.transition_experience(store_mc, repo, exp_mca_id, target_state="shadow")
    with store_mc._tx() as conn:
        conn.execute("UPDATE goals SET phase='aborted' WHERE goal_id=?", (g_mc2["goal_id"],))
    with pytest.raises(ValueError, match="disabled_experience_terminal"):
        experience.transition_experience(store_mc, repo, exp_mca_id, target_state="canary", canary_percent=10)
    after_trans_err = [x for x in experience.list_experiences(store_mc, repo) if x["id"] == exp_mca_id][0]
    assert after_trans_err["state"] == "disabled"
    assert after_trans_err["reason"] == "evidence_revoked_or_challenged"

    # 5 (`R27-P1-01`): Disable learning after historical delivery -> `challenge.compare` records correction WITHOUT bundle!
    deliv_base_sha = store.get_goal(gid)["final"]["receipt"]["candidate_commit"]
    git(repo, "checkout", "--quiet", "--detach", deliv_base_sha)
    (repo / "score").write_text("45\n", encoding="utf-8")
    git(repo, "add", "score")
    git(repo, "commit", "-m", "candidate challenge bump 45")
    cand_45_sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "--quiet", "main")

    ext_suite_1 = repo.parent / "r27_ext_suite_1"
    spec_ext_1 = ext_suite_1 / "openspec/changes/recheck/specs/recovery/spec.md"
    spec_ext_1.parent.mkdir(parents=True, exist_ok=True)
    spec_ext_1.write_text(
        "## ADDED Requirements\n### Requirement: Score45\nScore MUST reach 45.\n"
        "\n#### Scenario: Check45\n- **WHEN** score >= 45\n- **THEN** check passes\n",
        encoding="utf-8",
    )
    (ext_suite_1 / "judge.py").write_text(
        "import json, os, pathlib\n"
        "req = json.loads(pathlib.Path(os.environ['KAPI_ORACLE_INPUT']).read_text())\n"
        "out = pathlib.Path(os.environ['KAPI_ORACLE_OUT'])\n"
        "ok = int(float(pathlib.Path('score').read_text().strip())) >= 45\n"
        "checks = []\n"
        "for idx, sid in enumerate(req['scenario_ids']):\n"
        "    art = out.parent / f'ev-{idx}.txt'\n"
        "    art.write_text(f'{sid}:{ok}')\n"
        "    checks.append({'id': sid, 'passed': ok, 'evidence': art.name})\n"
        "out.write_text(json.dumps({'version': 2, 'passed': all(c['passed'] for c in checks), 'checks': checks}))\n",
        encoding="utf-8",
    )
    learn.stop(store, repo)
    with store._ro() as conn:
        assert remember.enabled(conn, str(repo.resolve())) is False
    prev_disabled = challenge.compare(
        store,
        goal_id=gid,
        candidate=cand_45_sha,
        suite=ext_suite_1,
        change="recheck",
        expect_digest=None,
        include_paths=[],
    )
    comp_disabled = challenge.compare(
        store,
        goal_id=gid,
        candidate=cand_45_sha,
        suite=ext_suite_1,
        change="recheck",
        expect_digest=prev_disabled["digest"],
        include_paths=[],
    )
    assert comp_disabled["ok"] is True
    with store._ro() as conn:
        corr_cnt = conn.execute(
            "SELECT COUNT(*) FROM remember_events WHERE repo=? AND goal_id=? AND kind='correction' AND status='challenged'",
            (str(repo.resolve()), gid),
        ).fetchone()[0]
        assert corr_cnt == 1
        assert challenge.load_replay_bundle_in_conn(
            conn,
            repo_root=repo,
            comparison_digest=prev_disabled["digest"],
        ) is None
