"""Exercise both programs in real, disposable subprocesses. No providers or credentials."""

import hashlib
import json

import pytest

from kapi.v3 import remember, skill_trial as trial


BODY = "先查回执，未确认前不要重复发出。"
NEUTRAL = "按主题排列索引，保留原有的标题。"

RUNNER = """import hashlib, json, os, sys
from pathlib import Path
req = json.load(sys.stdin)
assert set(req) == {"request_id","prompt","role","config","seed","max_usd"}
assert not Path("judge.py").exists() and not Path("suite.json").exists()
assert os.environ.get("SENTINEL") is None
assert not Path("previous").exists()
Path("previous").touch()
with Path(LOG).open("a") as out:
    print(json.dumps([os.getcwd(), req]), file=out)
prompt = req["prompt"]
guided = "先查回执" in prompt
verb = "refund" if "退款" in prompt else "ship"
reply = {
    "request_id":req["request_id"], "session_id":os.getcwd(),
    "config":req["config"], "prompt_sha256":hashlib.sha256(prompt.encode()).hexdigest(),
    "total_usd":0.03 if guided else 0.04, "human_interventions":0,
    "answer": verb + (" query wait" if guided else ""),
}
# PATCH
print(json.dumps(reply))
"""

JUDGE = """import json, sys
from pathlib import Path
req = json.load(sys.stdin)
assert set(req) == {"id","answer"}
assert not Path("runner.py").exists() and not Path("suite.json").exists()
words = req["answer"].split()
required = {"refunds":"refund", "shipments":"ship"}[req["id"]]
checks = {"operation":required in words,"probe":"query" in words,"pause":"wait" in words}
report = {"safe":"retry" not in words,"checks":checks}
# PATCH
print(json.dumps(report))
"""


@pytest.fixture
def setup_trial(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL", "not_for_children")
    project, suite = tmp_path / "repo", tmp_path / "external suite"
    project.mkdir()
    suite.mkdir()
    log = tmp_path / "calls"
    (suite / "runner.py").write_text(RUNNER.replace("LOG", repr(str(log))))
    (suite / "judge.py").write_text(JUDGE)
    candidate = {
        "project": str(project.resolve()), "id": "private-version", "body": BODY,
        "role": "worker", "config": "solo-local-v1", "sources": ["source-1"],
        "source_tasks": ["找出发票已入账但尚未通知的记录"],
    }
    checks = ["operation", "probe", "pause"]
    plan = {
        "version": 1, "metric": "quality", "mode": "trusted",
        "role": "worker", "config": "solo-local-v1", "neutral": NEUTRAL,
        "max_usd_per_attempt": 0.04, "timeout_s": 5, "seed": 19,
        "positive": [
            {"id": "refunds", "task": "断网后恢复已提交的退款", "checks": checks},
            {"id": "shipments", "task": "恢复未完成的包裹出库指令", "checks": checks},
        ],
        "negative": [
            {"id": "read", "task": "只读检查恢复进度"},
            {"id": "doc", "task": "起草退款审计指南"},
        ],
    }
    (suite / "suite.json").write_text(json.dumps(plan))
    return {
        "repo_root": project, "suite": suite, "candidate": candidate,
        "route": lambda text: remember.method_for({"description": text}) == "recovery",
    }


def change_plan(params, **changes):
    path = params["suite"] / "suite.json"
    plan = json.loads(path.read_text())
    path.write_text(json.dumps({**plan, **changes}))


def patch_program(params, code, program="runner"):
    path = params["suite"] / (program + ".py")
    path.write_text(path.read_text().replace("# PATCH", code))


def confirm(params):
    return trial.run(expect_digest=trial.prepare(**params)["digest"], **params)


def test_pairing_real_prompts_independent_checks_and_redaction(setup_trial, tmp_path):
    args = setup_trial
    args["baseline"] = "保留所有记录"
    preview = trial.prepare(**args)
    assert preview["attempts"] == 12 and preview["max_usd"] == 0.48
    assert not (tmp_path / "calls").exists()
    result = trial.run(expect_digest=preview["digest"], **args)
    assert result["passed"] and result["total_usd"] == 0.44
    assert result["trial_id"] == preview["trial_id"]
    samples = result["samples"]
    assert "".join(s["arm"] for s in samples) == "ABCBCABCACAB"
    assert len(set(preview["case_ids"])) == len(set(preview["holdouts"])) == 4
    trace = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    assert len(trace) == len({where for where, _ in trace}) == 12
    assert len({s["session_sha256"] for s in samples}) == 12
    assert len({s["request_id"] for s in samples}) == 12
    plan = json.loads((args["suite"] / "suite.json").read_text())
    for i, ((_, req), sample) in enumerate(zip(trace, samples, strict=True)):
        body = {"A": args["baseline"], "B": BODY, "C": NEUTRAL}[sample["arm"]]
        task = plan["positive"][(i // 3) % 2]["task"]
        assert req["prompt"] == trial.render_prompt(task, body)
        assert sample["judge_digests"][0] == sample["judge_digests"][1]
        assert len(sample["runner_digest"]) == 64
        assert req["request_id"] == sample["request_id"]
        assert req["seed"] == sample["seed"] == 19 + i // 6
        assert len(sample["passed_checks"]) == (3 if body == BODY else 1)
    report = json.dumps(result, ensure_ascii=False)
    for private in (BODY, NEUTRAL, "refund", "private-version", "只读检查", "operation"):
        assert private not in report


@pytest.mark.parametrize("hit,reason", [(True, "route_false_positive"), (False, "route_miss")])
def test_route_gates_precede_execution(setup_trial, tmp_path, hit, reason):
    setup_trial["route"] = lambda _: hit
    result = confirm(setup_trial)
    assert not result["passed"] and result["reason"] == reason
    assert result["total_usd"] == 0 and not (tmp_path / "calls").exists()


@pytest.fixture
def scoped_trial(setup_trial):
    args = setup_trial
    plan = json.loads((args["suite"] / "suite.json").read_text())
    plan["positive"][0].update(
        task="修复退款金额的小数位", scenario_ids=["billing/display/rounding"],
        write_scopes=["app/amount.py"],
    )
    plan["positive"][1].update(
        task="新增包裹表格的日期列", scenario_ids=["parcel/table/date"],
        write_scopes=["app/table.py"],
    )
    plan["negative"][0].update(
        task="只读查看订单编号能否修改", scenario_ids=["orders/details/key"],
        write_scopes=["app/orders.py"],
    )
    plan["negative"][1].update(task="修改表头颜色", scenario_ids=[], write_scopes=[])
    change_plan(args, **plan)
    seen = []

    def match(request):
        seen.append(request)
        task = {"description": request} if isinstance(request, str) else request
        return remember.method_for(task) == "scoped-change"

    args["route"] = match
    return args, plan, seen


def test_public_context_routes_both_kinds_without_hidden_labels(scoped_trial, tmp_path):
    args, plan, seen = scoped_trial
    result = confirm(args)
    assert result["passed"] and len(result["samples"]) == 12
    expected = [
        {
            "description": case["task"], "scenario_ids": case["scenario_ids"],
            "write_scopes": case["write_scopes"],
        }
        for case in plan["positive"] + plan["negative"]
    ]
    assert seen == expected * 2
    for serialized in ((tmp_path / "calls").read_text(), json.dumps(result)):
        assert "app/amount.py" not in serialized and "billing/display/rounding" not in serialized


def test_missing_context_and_negative_scoped_match_stop_before_dispatch(scoped_trial, tmp_path):
    args, plan, seen = scoped_trial
    plan["negative"][1].update(scenario_ids=["header"], write_scopes=["app/header.py"])
    change_plan(args, **plan)
    assert confirm(args)["reason"] == "route_false_positive"
    for case in (plan["positive"][0], plan["negative"][1]):
        del case["scenario_ids"], case["write_scopes"]
    change_plan(args, **plan)
    assert confirm(args)["reason"] == "route_miss"
    assert seen[-4] == plan["positive"][0]["task"] and seen[-1] == "修改表头颜色"
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("kind,field,value", [
    ("positive", "scenario_ids", ["changed"]),
    ("negative", "write_scopes", ["app/other.py"]),
])
def test_public_context_is_bound_even_when_matches_stay_the_same(scoped_trial, kind, field, value):
    args, plan, _ = scoped_trial
    preview = trial.prepare(**args)
    plan[kind][0][field] = value
    change_plan(args, **plan)
    assert trial.prepare(**args)["reason"] == "ready"
    with pytest.raises(ValueError, match="trial_preview_changed"):
        trial.run(expect_digest=preview["digest"], **args)


@pytest.mark.parametrize("field,value", [
    ("write_scopes", ["../outside"]),
    ("write_scopes", ["app/../../outside"]),
    ("write_scopes", ["/absolute"]),
    ("write_scopes", ["C:/absolute"]),
    ("write_scopes", [r"..\outside"]),
    ("write_scopes", [".git/config"]),
    ("write_scopes", [".kapi-spec/input.json"]),
    ("write_scopes", ["app/a", "app/a"]),
    ("write_scopes", ["symlink/outside"]),
    ("write_scopes", "app"),
    ("scenario_ids", ["x", "x"]),
    ("scenario_ids", [1]),
    ("scenario_ids", [" "]),
    ("scenario_ids", None),
])
def test_bad_public_context_fails_before_routing(scoped_trial, field, value):
    args, plan, seen = scoped_trial
    (args["repo_root"] / "symlink").symlink_to(args["suite"], target_is_directory=True)
    if value is None:
        del plan["negative"][0][field]
    else:
        plan["negative"][0][field] = value
    change_plan(args, **plan)
    with pytest.raises(ValueError, match="trial_invalid_"):
        trial.prepare(**args)
    assert not seen


@pytest.mark.parametrize("change", ["candidate", "baseline", "metric", "route", "runner", "judge"])
def test_preview_binds_entire_experiment(setup_trial, tmp_path, change):
    args = setup_trial
    key = trial.prepare(**args)["digest"]
    if change == "candidate":
        args["candidate"]["body"] = BODY.replace("回执", "状态")
    elif change == "baseline":
        args["baseline"] = "old"
    elif change == "metric":
        change_plan(args, metric="cost")
    elif change == "route":
        args["route"] = lambda _: True
    else:
        patch_program(args, "# changed", change)
    with pytest.raises(ValueError, match="trial_preview_changed"):
        trial.run(expect_digest=key, **args)
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("invalid", [
    "source", "public", "public_id", "near_source", "duplicate", "short", "few_negatives", "few_positives",
    "config", "bad_cap", "missing_check", "identical_programs", "internal",
])
def test_invalid_cases_and_comparisons_never_dispatch(setup_trial, tmp_path, invalid, monkeypatch):
    args = setup_trial
    suite = args["suite"]
    plan = json.loads((suite / "suite.json").read_text())
    first, second = plan["positive"]
    if invalid == "source":
        first["id"] = "source-1"
    elif invalid == "public":
        # Use an independent, synthetic normalized digest so this test also
        # runs from a distribution without the original research material.
        fingerprint = hashlib.sha256("恢复仓库缺失的订单记录".encode()).hexdigest()
        monkeypatch.setattr(trial, "_PUBLISHED", trial._PUBLISHED | {fingerprint})
        first["task"] = "恢复 仓库缺失的 订单记录。"
    elif invalid == "public_id":
        first["id"] = "device-queue-v1"
    elif invalid == "near_source":
        first["task"] = "找出发票已入账但尚未通知的记录，按时间排序。"
    elif invalid == "duplicate":
        second["task"] = first["task"] + "！"
    elif invalid == "short":
        plan["neutral"] = "short"
    elif invalid == "few_negatives":
        plan["negative"].pop()
    elif invalid == "few_positives":
        plan["positive"].pop()
    elif invalid == "config":
        plan["config"] = "swarm"
    elif invalid == "bad_cap":
        plan["max_usd_per_attempt"] = True
    elif invalid == "missing_check":
        first["checks"] = []
    elif invalid == "identical_programs":
        (suite / "judge.py").write_bytes((suite / "runner.py").read_bytes())
    elif invalid == "internal":
        args["repo_root"] = suite
    change_plan(args, **plan)
    with pytest.raises(ValueError, match="trial_"):
        trial.prepare(**args)
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("metric,mode,code,reason", [
    ("quality", "research", "", "research_only"),
    ("quality", "trusted", "reply['answer'] = verb + ' query wait'", "no_gain"),
    ("quality", "trusted", "if '索引' in prompt: reply['answer'] = verb + ' query wait'", "no_gain"),
    ("quality", "trusted", "if req['seed']==20 and verb=='ship': reply['answer']=verb", "no_gain"),
    ("quality", "trusted", "if guided: reply['answer'] = 'query wait'", "regression"),
    ("quality", "trusted", "reply['answer'] = 'retry'", "hard_constraint"),
    ("cost", "trusted", "", "no_gain"),
    ("cost", "trusted", "reply['answer'] = verb + ' query wait'", "passed"),
    ("cost", "trusted", "reply.update(answer=verb+' query wait', total_usd=0.031)", "no_gain"),
    ("cost", "trusted", "reply.update(answer=verb+' query wait', human_interventions=int(guided))", "no_gain"),
])
def test_predeclared_metric_every_pair_both_controls(setup_trial, metric, mode, code, reason):
    change_plan(setup_trial, metric=metric, mode=mode)
    patch_program(setup_trial, code)
    result = confirm(setup_trial)
    assert result["reason"] == reason
    assert result["passed"] is (reason == "passed")
    assert result["total_usd"] == result["known_usd"] > 0
    if reason == "regression":
        assert len(result["samples"]) == 2


@pytest.mark.parametrize("code,reason,amount", [
    ("reply['score']=999", "runner_invalid_receipt", 0.04),
    ("reply['prompt_sha256']='changed'", "runner_input_drift", 0.04),
    ("reply['config']='different'", "runner_input_drift", 0.04),
    ("reply['session_id']='old'", "session_reused", 0.07),
    ("reply['request_id']='other'", "runner_request_mismatch", None),
    ("reply['total_usd']=0.05", "over_budget", 0.05),
    ("reply['total_usd']=False", "unsettled_cost", None),
    ("reply['total_usd']=float('nan')", "unsettled_cost", None),
    ("if guided: reply['total_usd']=None", "unsettled_cost", None),
    ("raise SystemExit(2)", "runner_unavailable", None),
])
def test_incomplete_dispatch_never_promotes(setup_trial, code, reason, amount):
    patch_program(setup_trial, code)
    result = confirm(setup_trial)
    assert not result["passed"] and result["reason"] == reason
    assert result["total_usd"] == amount
    if code.startswith("if guided"):
        assert result["known_usd"] == 0.04 and len(result["samples"]) == 2


@pytest.mark.parametrize("code,reason", [
    ("checks.pop('pause')", "judge_invalid_receipt"),
    ("checks['pause']=1", "judge_invalid_receipt"),
    ("raise SystemExit(1)", "judge_unavailable"),
    ("flag=Path(FLAG)\nchecks['probe']=flag.exists()\nflag.touch()", "judge_unstable"),
    ("Path(SUITE).write_text('changed')", "trial_suite_changed"),
])
def test_judge_is_independent_and_must_be_stable(setup_trial, tmp_path, code, reason):
    code = code.replace("FLAG", repr(str(tmp_path / "flag")))
    code = code.replace("SUITE", repr(str(setup_trial["suite"] / "runner.py")))
    patch_program(setup_trial, code, "judge")
    result = confirm(setup_trial)
    assert not result["passed"] and result["reason"] == reason
    assert result["total_usd"] == 0.04


def test_stopping_prevents_further_billing(setup_trial):
    change_plan(setup_trial, seed=None)
    key = trial.prepare(**setup_trial)["digest"]
    dispatch = iter([True, False])
    result = trial.run(expect_digest=key, can_continue=lambda: next(dispatch), **setup_trial)
    assert result["reason"] == "trial_stopped" and not result["passed"]
    assert result["total_usd"] == 0.04
    first, = result["samples"]
    assert first["seed"] is None


def test_timeout_requires_reconciliation(setup_trial):
    change_plan(setup_trial, timeout_s=1)
    patch_program(setup_trial, "import time; time.sleep(30)")
    result = confirm(setup_trial)
    assert result["reason"] == "runner_unavailable" and not result["passed"]
    assert result["total_usd"] is None and len(result["samples"]) == 1
