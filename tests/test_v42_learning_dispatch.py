"""Exercise automatic learning through real daemon attempts and oracle receipts."""

import hashlib
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from kapi.v3 import challenge, contracts, daemon, learning, router
from kapi.v3.store import KapiStore
from test_v3_contracts import SCRIPT, _claim, git, repo as repo
from test_v3_delivery import add, start
from test_v4_challenge import JUDGE, SPEC, commit_fix
from test_v42_learning import source, suite_for


@pytest.fixture(autouse=True)
def isolated_home(fake_home, monkeypatch):
    # run_daemon creates its worktrees relative to HOME.
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("KAPI_ENABLE_SELF_EVOLUTION", "1")


@pytest.fixture
def activated(repo):
    return _activate(repo)


def _activate(repo):
    store, source_id, profile, key = source(repo)
    root = str(repo)
    candidate = learning.describe(store, root, key)
    suite = suite_for(repo, candidate)
    proposal = learning.trial(store, root, key, suite)
    result = learning.trial(store, root, key, suite, proposal["digest"])
    assert result["passed"], result
    return KapiStore(store.db_path), source_id, profile, candidate


def _start_followup(
    repo, activated, *, change_model=False, base_branch="main", target=30
):
    store, source_id, profile, _ = activated
    profiles = router.load_goal_profiles(repo)
    if change_model:
        profile = replace(profile, model="different-worker-model")
        profiles[profile.name] = profile
    options = dict(
        base_branch=base_branch,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=target,
        verifier_review_mode="always",
    )
    contract = contracts.compile_contract(
        repo, "export", write_scopes=["score"], **options
    )
    gid = store.create_goal(
        title="Recover the interrupted export",
        objective="Restore the export and preserve compatibility",
        repo_root=repo,
        contract=contract,
        generator_profile=profile.name,
        profile_hash=router.profile_fingerprint(profile),
        verifier_profile="qwen",
        request_id="followup",
        **options,
    )["goal_id"]
    assert gid != source_id
    ids = contract["scenario_ids"]
    task = add(store, gid, "恢复中断的报表导出", ids)
    start(store, gid)
    return task, profiles


def _run_followup(repo, activated, scores, *, pause_before_final=False, **options):
    store = activated[0]
    task, profiles = _start_followup(repo, activated, **options)
    gid, ids = task["goal_id"], task["scenario_ids"]
    workers, reviews = [], []

    def dispatch(profile, *, prompt, cwd, enable_tools=True, **kwargs):
        if enable_tools:
            workers.append(prompt)
            (Path(cwd) / "score").write_text(str(scores[len(workers) - 1]))
            output = "ready"
        else:
            reviews.append(prompt)
            if pause_before_final and len(reviews) == 2:
                learning.stop(store, str(repo))
            output = json.dumps(
                {
                    "verdict": "approve",
                    "reason": "both scenarios verified",
                    "claims": [_claim(key, f"{key} verified=True") for key in ids],
                }
            )
        return router.ExecutionResult(
            True, output, 0, profile.name, profile.model, actual_usd=0.001
        )

    ticks = daemon.run_daemon(
        KapiStore(store.db_path),
        goal_id=gid,
        profiles=profiles,
        max_ticks=len(scores) + 1,
        dispatch_fn=dispatch,
        replan_fn=None,
    )
    assert store.get_goal(gid)["phase"] == "verified", ticks
    assert len(workers) == len(scores)
    assert len(reviews) == 2  # stage and final
    return task, workers, reviews


@pytest.mark.parametrize("change_model", [False, True], ids=["matched", "wrong-model"])
def test_new_goal_only_loads_skill_for_matching_worker(repo, activated, change_model):
    store, _, _, candidate = activated
    task, workers, reviews = _run_followup(
        repo, activated, [30], change_model=change_model
    )
    (prompt,) = workers
    body = candidate["body"]
    assert task["subject"] in prompt
    assert all(body not in review for review in reviews)
    uses = learning.status(store, str(repo))["uses"]
    if change_model:
        assert body not in prompt
        assert not uses
        return

    assert prompt.count(body) == 1
    (attempt,) = store.list_task_attempts(task["task_id"])
    (use,) = uses
    assert use["dispatch"] == attempt["attempt_id"]
    assert use["goal"] == task["goal_id"] and use["task"] == task["task_id"]
    assert use["skill"] == candidate["id"] and use["role"] == "worker"
    assert use["prompt_sha"] == hashlib.sha256(prompt.encode()).hexdigest()
    assert use["phase"] == "loaded" and use["outcome"] == "verified"


def test_two_rejected_attempts_disable_skill_before_third_dispatch(repo, activated):
    store, _, _, candidate = activated
    # The worker reports success each time. The real rollback scenario fails below 30.
    task, workers, _ = _run_followup(repo, activated, [15, 20, 30])
    assert [prompt.count(candidate["body"]) for prompt in workers] == [1, 1, 0]
    attempts = store.list_task_attempts(task["task_id"])
    rejected = {a["attempt_id"] for a in attempts if a["status"] == "rejected"}
    uses = learning.status(store, str(repo))["uses"]
    assert len(uses) == 2
    assert {u["dispatch"] for u in uses} == rejected
    assert all(u["phase"] == "loaded" and u["outcome"] == "failed" for u in uses)
    skill = learning.describe(store, str(repo), candidate["id"])
    assert skill["state"] == "disabled" and skill["reason"] == "consecutive_failures"


def _compare(store, gid, tmp_path, scenario, candidate="fix"):
    suite = tmp_path / scenario
    spec = suite / SPEC
    spec.parent.mkdir(parents=True)
    spec.write_text(
        "## ADDED Requirements\n### Requirement: Replay\n"
        "The runner MUST restore interrupted work.\n"
        f"\n#### Scenario: {scenario}\n"
        f"- **WHEN** interrupted\n- **THEN** verify {scenario}\n"
    )
    # The shared judge normally evaluates four scenarios. Here we isolate one.
    judge = JUDGE.replace("LOG", repr(str(tmp_path / "trace"))).replace(
        "# BEFORE_OUTPUT", 'payload["passed"] = all(c["passed"] for c in checks)'
    )
    (suite / "judge.py").write_text(judge)
    args = dict(
        goal_id=gid,
        candidate=candidate,
        suite=suite,
        change="recheck",
        include_paths=[],
    )
    plan = challenge.compare(store, expect_digest=None, **args)
    return challenge.compare(store, expect_digest=plan["digest"], **args)


def _assert_counterexample(activated, task, goal):
    store, _, profile, candidate = activated
    cold = KapiStore(store.db_path)
    root, frozen = goal["repo_root"], candidate["id"]
    (use,) = learning.status(cold, root)["uses"]
    assert use["goal"] == goal["goal_id"] and use["outcome"] == "verified"
    # The correction has committed but no summarizer has run yet.
    assert learning.describe(cold, root, frozen)["state"] == "active"
    assert learning.selection(cold, goal, task, profile, "worker") is None
    text = learning.inject(
        cold, goal, task, profile, "worker", "pending", "run", frozen
    )
    assert text == "run"
    assert learning.status(cold, root)["uses"] == [use]

    learning.drain(cold, root)
    (updated,) = learning.status(cold, root)["uses"]
    assert updated["dispatch"] == use["dispatch"]
    assert updated["outcome"] == "counterexample"
    skill = learning.describe(cold, root, frozen)
    assert skill["state"] == "disabled" and skill["reason"] == "counterexample"
    assert cold.get_goal(goal["goal_id"])["final"] == goal["final"]


@pytest.mark.parametrize("paused", [False, True], ids=["enabled", "paused-at-delivery"])
def test_only_challenging_the_delivered_commit_blocks_pending_injection(
    repo, activated, tmp_path, paused
):
    store, _, profile, candidate = activated
    task, _, _ = _run_followup(repo, activated, [30], pause_before_final=paused)
    root, gid = str(repo), task["goal_id"]
    goal = store.get_goal(gid)
    delivered = goal["final"]["receipt"]["candidate_commit"]
    git(repo, "branch", "fix", delivered)
    commit_fix(repo, "score", "31")
    if paused:
        assert not learning.status(store, root)["enabled"]
        with store._ro() as conn:
            assert not conn.execute(
                "SELECT 1 FROM remember_events WHERE goal_id=? AND kind='goal'", (gid,)
            ).fetchone()

    # Only the proposed replacement regresses compatibility.
    other = _compare(store, gid, tmp_path, "compat")
    assert other["base"]["sha"] == delivered != other["candidate"]["sha"]
    assert other["regressed"] and not other["candidate_passed"]
    if paused:
        learning.configure(store, repo, profile=profile, total=1)
    args = store, goal, task, profile, "worker"
    assert learning.selection(*args) == candidate["id"]
    learning.drain(store, root)
    assert learning.selection(*args) == candidate["id"]

    # The same pair of commits now exposes a missing restore step in the delivery.
    if paused:
        learning.stop(store, root)
    correction = _compare(store, gid, tmp_path, "restore")
    assert correction["base"]["sha"] == delivered
    assert correction["fixed"] and correction["candidate_passed"]
    if paused:
        learning.configure(store, repo, profile=profile, total=1)
        assert learning.status(store, root)["enabled"]
    _assert_counterexample(activated, task, goal)


def test_challenge_on_earlier_goal_identifies_later_delivery_by_commit(repo, tmp_path):
    # Permit the independent second goal to start from the first delivery.
    (repo / "judge.py").write_text(
        SCRIPT.replace('== "10"', 'in ("10", "30")')
    )
    git(repo, "commit", "-am", "allow a delivered base")
    activated = _activate(repo)
    store, source_id, profile, candidate = activated
    earlier = store.get_goal(source_id)
    task, _, _ = _run_followup(
        repo, activated, [31], base_branch=earlier["goal_branch"], target=31
    )
    later = store.get_goal(task["goal_id"])
    assert learning.selection(store, later, task, profile, "worker") == candidate["id"]
    outcome = _compare(store, source_id, tmp_path, "compat", later["goal_branch"])
    assert outcome["base"]["sha"] == earlier["final"]["receipt"]["candidate_commit"]
    assert outcome["candidate"]["sha"] == later["final"]["receipt"]["candidate_commit"]
    assert outcome["regressed"] and not outcome["candidate_passed"]
    _assert_counterexample(activated, task, later)


def test_loaded_workers_that_outlive_their_leases_count_as_failures(
    repo, activated, monkeypatch
):
    store, _, profile, candidate = activated
    task, profiles = _start_followup(repo, activated)
    gid = task["goal_id"]
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])

    def expire(worker, *, prompt, **kwargs):
        assert candidate["body"] in prompt
        (running,) = store.list_task_attempts(task["task_id"], limit=1)
        now[0] = running["lease_expires_at"] + 1
        return router.ExecutionResult(
            True, "late", 0, worker.name, worker.model, actual_usd=0.001
        )

    for _ in range(2):
        result = daemon.run_tick(
            store, gid, profiles=profiles, dispatch_fn=expire, replan_fn=None
        )
        assert store.get_attempt(result["attempt_id"])["status"] == "timed_out", result
    goal = store.get_goal(gid)
    assert learning.selection(store, goal, task, profile, "worker") is None
    learning.drain(store, str(repo))
    uses = learning.status(store, str(repo))["uses"]
    assert len(uses) == 2
    assert all(u["phase"] == "loaded" and u["outcome"] == "failed" for u in uses)
    skill = learning.describe(store, str(repo), candidate["id"])
    assert skill["state"] == "disabled" and skill["reason"] == "consecutive_failures"
