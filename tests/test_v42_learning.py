"""End-to-end lifecycle from real Git acceptance to isolated synthetic A/B/C trials."""

import json
from dataclasses import replace
import pytest

from kapi.v3 import learning as learn, router
from kapi.v3.store import KapiStore
from test_v3_contracts import repo as repo
from test_v3_delivery import add, setup_goal, start, tick
from test_v42_skill_trial import RUNNER, JUDGE


def source(repo, budget=1):
    st, gid, ids = setup_goal(repo)
    prof = router.resolve_profile(
        st.get_goal(gid)["generator_profile"], router.load_goal_profiles(repo)
    )
    learn.configure(st, repo, profile=prof, total=budget)
    first = add(st, gid, "Recover a disconnected database write", ids[:1])
    add(st, gid, "Replay the pending queue", ids[1:], depends_on=[first["task_id"]])
    start(st, gid)
    tick(st, gid, score=20)
    assert not learn.drain(st)["created"]
    tick(st, gid, score=30)
    assert not learn.drain(st)["created"]
    tick(st, gid)
    st = KapiStore(st.db_path)
    data = learn.drain(st)
    assert len(data["created"]) == 1, data
    assert not learn.drain(st)["created"]
    return st, gid, prof, data["created"][0]


def suite_for(repo, c):
    suite = repo.parent / "holdouts"
    suite.mkdir()
    checks = ["operation", "probe", "pause"]
    (suite / "runner.py").write_text(
        RUNNER.replace("LOG", repr(str(repo.parent / "calls"))).replace(
            "先查回执", "Trace the last durable checkpoint"
        )
    )
    (suite / "judge.py").write_text(JUDGE)
    plan = dict(
        version=1,
        metric="quality",
        mode="trusted",
        role=c["role"],
        config=c["config"],
        neutral=("桌上有一个花瓶。" * len(c["body"]))[: len(c["body"])],
        max_usd_per_attempt=0.04,
        timeout_s=10,
        seed=31,
        positive=[
            dict(id="refunds", task="断网后恢复已提交的退款", checks=checks),
            dict(id="shipments", task="恢复未完成的包裹出库指令", checks=checks),
        ],
        negative=[
            dict(id="check", task="只读检查恢复进度"),
            dict(id="doc", task="只写一份说明书"),
        ],
    )
    (suite / "suite.json").write_text(json.dumps(plan))
    return suite


def test_automatic_candidate_private_until_independent_trial(repo):
    st, gid, prof, key = source(repo)
    root = str(repo)
    c = learn.describe(st, root, key)
    assert (
        sum(e["current_action"] == "candidate_source" for e in learn.history(st, root))
        == 2
    )
    assert c["state"] == "candidate" and "disconnected database" not in c["body"]
    suite = suite_for(repo, c)
    goal = st.get_goal(gid)
    new = {"task_id": "new", "subject": "恢复未完成的任务"}
    assert not learn.selection(st, goal, new, prof, "worker")
    preview = learn.trial(st, root, key, suite)
    assert preview["reason"] == "ready"
    result = learn.trial(st, root, key, suite, preview["digest"])
    assert result["passed"], result
    assert len(result["samples"]) == 12
    cold = KapiStore(st.db_path)
    assert learn.selection(cold, goal, new, prof, "worker") == key
    assert not learn.selection(cold, goal, new, replace(prof, model="other"), "worker")
    assert not learn.selection(cold, goal, new, prof, "verifier")
    assert not learn.selection(
        cold, goal, {**new, "subject": "只读检查恢复"}, prof, "worker"
    )
    text = learn.inject(cold, goal, new, prof, "worker", "sample", "new prompt", key)
    assert c["body"] in text
    assert (
        learn.inject(cold, goal, new, prof, "worker", "sample", "new prompt", key)
        == "new prompt"
    )
    learn.stop(cold, root, key)
    assert (
        learn.inject(cold, goal, new, prof, "worker", "other", "new prompt", key)
        == "new prompt"
    )
    report = learn.status(cold, root)
    assert report["held_usd"] == 0 and report["used_usd"] == pytest.approx(0.44)


def test_planner_offering_is_not_claimed_dispatch(repo):
    st, _, prof, _ = source(repo)
    root = str(repo)
    learn.configure(st, repo, profile=prof, role="planner", total=1)
    (key,) = learn.drain(st)["created"]
    c = learn.describe(st, root, key)
    suite = suite_for(repo, c)
    args = (st, root, key, suite)
    assert learn.trial(*args, learn.trial(*args)["digest"])["passed"]
    from test_v3_contracts import preview

    contract = preview(repo, write_scopes=["score"])
    gid = st.create_goal(
        title="Recover after power failure",
        objective="Preserve acknowledgement",
        repo_root=repo,
        contract=contract,
        target_metric=contract["target_metric"],
        oracle_cmd=contract["oracle_cmd"],
        generator_profile=prof.name,
        profile_hash=router.profile_fingerprint(prof),
        request_id="first-plan",
    )["goal_id"]
    assert "body" not in learn.initial_plan(st, root, gid, replace(prof, model="other"))
    assert learn.initial_plan(st, root, gid, prof)["body"] == c["body"]
    assert learn.initial_plan(st, root, gid, prof)["body"] == c["body"]
    (use,) = learn.status(st, root)["uses"]
    assert use["phase"] == "offered" and use["cost"] is None
    learn.stop(st, root, key)
    assert "body" not in learn.initial_plan(st, root, gid, prof)
