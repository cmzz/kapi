"""Project policy, trial authorization and settlement across real SQLite transactions."""

import json
from types import SimpleNamespace

import pytest

from kapi.v3 import learning as learn
from kapi.v3.store import KapiStore
from test_v3_contracts import repo as repo
from test_v42_learning import source, suite_for


@pytest.fixture
def experiment(repo):
    store, _, profile, skill = source(repo)
    root = str(repo)
    suite = suite_for(repo, learn.describe(store, root, skill))
    return (store, root, skill, suite), profile


def launch(args):
    preview = learn.trial(*args)
    assert preview["reason"] == "ready"
    return learn.trial(*args, preview["digest"])


def fresh_suite(suite, **options):
    """Use disjoint IDs and prompts so the old holdout guard cannot mask a failure."""
    path = suite / "suite.json"
    plan = json.loads(path.read_text())
    plan.update(options)
    tasks = [
        "恢复已提交的供应商退款申请",
        "重试仓库的延迟交接请求",
        "只读检查断点状态",
        "整理出库单填写说明",
    ]
    judge = suite / "judge.py"
    script = judge.read_text()
    for case, task in zip(plan["positive"] + plan["negative"], tasks, strict=True):
        new_id = "alternate-" + case["id"]
        script = script.replace(json.dumps(case["id"]), json.dumps(new_id))
        case.update(id=new_id, task=task)
    judge.write_text(script)
    path.write_text(json.dumps(plan))


def test_stop_and_reenable_cannot_revive_inflight_authorization(experiment, monkeypatch):
    args, profile = experiment
    store, root, skill, _ = args
    live = []

    def late_result(*, can_continue, expect_digest, **kwargs):
        operator = KapiStore(store.db_path)
        live.append(can_continue())
        learn.stop(operator, root)
        live.append(can_continue())
        learn.configure(operator, root, profile=profile, total=0)
        live.append(can_continue())
        # The already issued request can return a positive verdict and a bill.
        return {
            "digest": expect_digest, "passed": True, "reason": "passed",
            "total_usd": 0.04,
        }

    monkeypatch.setattr(learn.skill_trial, "run", late_result)
    outcome = launch(args)
    assert live == [True, False, False]
    assert not outcome["passed"] and outcome["total_usd"] == 0.04
    report = learn.status(KapiStore(store.db_path), root)
    assert report["enabled"] and report["total"] == 0
    assert report["used_usd"] == 0.04 and report["held_usd"] == 0
    assert report["trials"][0]["status"] == "settled"
    assert learn.describe(store, root, skill)["state"] != "active"


def test_settled_quality_trial_cannot_switch_to_cost_on_new_holdouts(experiment):
    args, _ = experiment
    store, root, skill, suite = args
    # Same quality everywhere. B still costs exactly 25% less than both controls.
    runner = suite / "runner.py"
    runner.write_text(
        runner.read_text().replace("# PATCH", "reply['answer'] = verb + ' query wait'")
    )
    first = launch(args)
    assert not first["passed"] and first["reason"] == "no_gain"
    assert first["mode"] == "trusted" and first["metric"] == "quality"
    assert first["total_usd"] == pytest.approx(0.44)
    calls = suite.parent / "calls"
    before = calls.read_bytes()
    fresh_suite(suite, metric="cost")
    cold = KapiStore(store.db_path)
    with pytest.raises(ValueError, match="^(candidate_trial_closed|stale_candidate)$"):
        launch((cold, root, skill, suite))
    assert calls.read_bytes() == before
    assert len(learn.status(cold, root)["trials"]) == 1
    assert learn.describe(cold, root, skill)["state"] != "active"


@pytest.mark.parametrize("limit", ["total", "daily", "per_skill"])
def test_each_budget_counts_settled_spend_plus_full_reservation(experiment, monkeypatch, limit):
    args, profile = experiment
    store, root, _, suite = args
    # Keep both starts in the same billing day, even during a midnight run.
    now = learn.time.time()
    monkeypatch.setattr(learn, "time", SimpleNamespace(time=lambda: now))
    caps = dict(total=1, daily=1, per_skill=1)
    caps[limit] = 0.55
    learn.configure(store, root, profile=profile, **caps)
    path = suite / "suite.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "mode": "research"}))
    calls = []

    def run(*, expect_digest, can_continue, **kwargs):
        calls.append(expect_digest)
        return {
            **learn.skill_trial.prepare(**kwargs), "passed": False,
            "reason": "research_only", "total_usd": 0.08,
        }

    monkeypatch.setattr(learn.skill_trial, "run", run)
    assert launch(args)["total_usd"] == 0.08
    fresh_suite(suite)
    assert learn.trial(*args)["max_usd"] == 0.48
    with pytest.raises(ValueError, match="insufficient_learning_budget"):
        launch(args)
    report = learn.status(store, root)
    assert len(calls) == len(report["trials"]) == 1
    assert report["used_usd"] == 0.08 and report["held_usd"] == 0
    # The exact limit is inclusive. A rejected reservation must not consume it.
    caps[limit] = 0.56
    learn.configure(store, root, profile=profile, **caps)
    assert launch(args)["total_usd"] == 0.08
    assert len(calls) == 2


@pytest.mark.parametrize("interrupted", [True, False], ids=["exception", "missing-bill"])
def test_unknown_bill_blocks_until_reconciled_without_promotion(
    experiment, monkeypatch, interrupted
):
    args, _ = experiment
    store, root, skill, suite = args
    preview = learn.trial(*args)
    calls = []

    def incomplete(*, expect_digest, **kwargs):
        calls.append(expect_digest)
        if interrupted:
            raise InterruptedError
        return {**preview, "passed": True, "reason": "passed", "total_usd": None}

    monkeypatch.setattr(learn.skill_trial, "run", incomplete)
    outcome = learn.trial(*args, preview["digest"])
    assert not outcome["passed"] and outcome["total_usd"] is None
    cold = KapiStore(store.db_path)
    report = learn.status(cold, root)
    assert report["held_usd"] == preview["max_usd"] and report["used_usd"] == 0
    assert report["trials"][0]["status"] == "unknown"
    fresh_suite(suite)
    with pytest.raises(ValueError, match="learning_reconciliation_required"):
        launch((cold, root, skill, suite))
    assert calls == [preview["digest"]]
    result = learn.reconcile(cold, root, preview["digest"], 0.15)
    assert result["passed"] is False
    with pytest.raises(ValueError, match="not_reconcilable"):
        learn.reconcile(cold, root, preview["digest"], 0)
    report = learn.status(store, root)
    assert report["used_usd"] == 0.15 and report["held_usd"] == 0
    assert report["trials"][0]["status"] == "reconciled"
    assert learn.describe(store, root, skill)["state"] != "active"
    # A new research request is now admissible, but the past verdict stays closed.
    monkeypatch.setattr(
        learn.skill_trial, "run",
        lambda **kw: {"passed": False, "reason": "research_only", "total_usd": 0.04},
    )
    path = suite / "suite.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "mode": "research"}))
    assert launch(args)["reason"] == "research_only"
    assert learn.status(store, root)["used_usd"] == pytest.approx(0.19)
    assert learn.describe(store, root, skill)["state"] != "active"


def test_unfinished_lease_survives_restart_and_requires_manual_settlement(experiment):
    args, _ = experiment
    store, root, skill, suite = args
    preview = learn.trial(*args)
    key = preview["digest"]
    # Simulate process loss between committing the reservation and finishing the runner.
    with store._tx() as conn:
        learn.reserve(conn, root, learn._active(conn, root), skill, preview)
    cold = KapiStore(store.db_path)
    with pytest.raises(ValueError, match="not_reconcilable"):
        learn.reconcile(cold, root, key, 0)
    with cold._tx() as conn:
        conn.execute(
            "UPDATE learn_trials SET expires=0 WHERE project=? AND digest=?", (root, key)
        )
    learn.drain(cold, root)
    report = learn.status(cold, root)
    assert report["trials"][0]["status"] == "unknown"
    assert report["held_usd"] == preview["max_usd"]
    fresh_suite(suite)
    with pytest.raises(ValueError, match="learning_reconciliation_required"):
        launch((cold, root, skill, suite))
    assert not (suite.parent / "calls").exists()
    assert not learn.reconcile(cold, root, key, 0.12)["passed"]
    assert learn.status(store, root)["used_usd"] == 0.12
    assert learn.describe(store, root, skill)["state"] != "active"
