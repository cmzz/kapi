import json

import pytest

from kapi.v3 import evolution, learning
from test_v3_contracts import repo as repo
from test_v42_learning import source


def test_recompile_existing_project_evidence_without_mutation(repo):
    store, _, _, key = source(repo, budget=0)
    root = str(repo)
    before = learning.status(store, root)
    plan = evolution.compose(store, root, key)
    assert plan == evolution.compose(store, root, key)
    assert set(plan["files"]) == {"tool.json", "SKILL.md"}
    assert "disconnected database" not in json.dumps(plan)
    assert root not in json.dumps(plan)
    tool = plan["files"]["tool.json"]
    assert tool["name"] == "check-recovery" and not tool["permissions"]
    counts = {r["field"]: r["target"] for r in tool["rules"]}

    def run(facts, digest=plan["digest"]):
        return evolution.compose(store, root, key, facts=facts, expect_digest=digest)

    assert run(counts)["result"] == "consistent"
    assert run({})["result"] == "incomplete"
    assert run({**counts, "effect_count": 2})["failed"] == ["effect_count"]
    with pytest.raises(ValueError, match="digest_mismatch"):
        run(counts, "stale")
    for bad in [True, -1, 0.5, "1", 2**55, None]:
        with pytest.raises(ValueError, match="invalid_observations"):
            run({"receipt_count": bad})
    with pytest.raises(ValueError, match="invalid_observations"):
        run({"expression": "unexpected"})
    assert learning.status(store, root) == before
    assert learning.describe(store, root, key)["state"] == "candidate"
    with store._tx() as conn:
        conn.execute("UPDATE learn_skills SET state='retired' WHERE id=?", (key,))
    with pytest.raises(ValueError, match="stale_candidate"):
        run(counts)


@pytest.mark.parametrize("method", sorted(learning._METHODS))
def test_each_method_compiles_with_independent_cases(method):
    c = dict(id="synthetic", method=method, actions=sorted(learning._MOVES),
             body="Synthetic", evidence=["a", "b"])
    tool = evolution._compile(c)["files"]["tool.json"]
    facts = {r["field"]: r["target"] for r in tool["rules"]}
    assert len(facts) == len(tool["rules"])
    for name in facts:
        changed = {**facts, name: 1 - facts[name]}
        assert evolution._check(tool, changed)["failed"] == [name]


def test_cli_rehearses_generated_tool_without_auto_promotion(repo):
    import subprocess
    import sys

    store, _, _, key = source(repo, budget=0)
    args = [sys.executable, "-m", "kapi.cli", "learn", "--db", str(store.db_path),
            "compose", "--repo", str(repo), "--candidate", key]

    def run(*extra, code=0):
        result = subprocess.run([*args, *extra], capture_output=True, text=True, timeout=20)
        assert result.returncode == code, result.stderr
        return json.loads(result.stdout)

    plan = run()
    assert plan["mode"] == "preview"
    pin = ("--expect-digest", plan["digest"], "--facts")
    bad = run(*pin, '{"effect_count":2}')
    assert bad["result"] == "failed" and bad["failed"] == ["effect_count"]
    assert bad["missing"] and not bad.get("promoted")
    assert run(*pin, "{}")["result"] == "incomplete"
    for payload in ['{"effect_count":2,"effect_count":1}', 'null', '[]', 'true']:
        assert not run(*pin, payload, code=1)["ok"]
    assert run()["digest"] == plan["digest"]


def test_disappearing_source_invalidates_prior_preview(repo, monkeypatch):
    store, _, _, key = source(repo, budget=0)
    root = str(repo)
    preview = evolution.compose(store, root, key)
    monkeypatch.setattr(learning.remember, "sources", lambda conn, project: [])
    with pytest.raises(ValueError, match="learning_evidence_changed"):
        evolution.compose(store, root, key, facts={}, expect_digest=preview["digest"])


def test_recovery_correlates_receipts_without_counting_http_retries(repo):
    store, _, _, key = source(repo, budget=0)
    root = str(repo)
    before = learning.status(store, root)
    plan = evolution.compose(store, root, key)
    assert plan["recovery_input"] == "request-effect-ledger.v1"
    facts = {r["field"]: r["target"] for r in plan["files"]["tool.json"]["rules"]
             if r["field"] not in ("effect_count", "receipt_count")}
    event = {"request": "private-request", "effect": "private-run"}
    other = dict(event, effect="other-run")
    ledger = dict(expected_request=event["request"], effects=[event],
                  receipts=[event, event], facts=facts)

    def run(**edits):
        result = evolution.compose(store, root, key, expect_digest=plan["digest"],
                                   recovery={**ledger, **edits})
        assert "private-" not in json.dumps(result)
        return result

    assert run()["result"] == "consistent"
    assert run(receipts=[other])["failed"] == ["request_effect_binding"]
    assert run(expected_request="unrelated")["failed"] == ["request_effect_binding"]
    assert run(receipts=[])["failed"] == ["receipt_count"]
    assert "effect_count" in run(effects=[event, event])["failed"]
    assert run(receipts=[event, other])["result"] == "failed"
    assert run(facts={})["result"] == "incomplete"
    assert run(facts=dict(facts, pending_count=1))["result"] == "failed"
    for edits in (dict(facts=dict(facts, effect_count=1)), dict(expected_request=" "),
                  dict(receipts=[{"effect":"x"}]), dict(effects=True), dict(receipts=[None])):
        with pytest.raises(ValueError):
            run(**edits)
    with pytest.raises(ValueError, match="ambiguous"):
        evolution.compose(store, root, key, expect_digest=plan["digest"], recovery=ledger, facts={})
    assert learning.status(store, root) == before


def test_recovery_cli_reads_only_a_pinned_pipe(repo):
    import subprocess
    import sys

    store, _, _, key = source(repo, budget=0)
    plan = evolution.compose(store, str(repo), key)
    args = [sys.executable, "-m", "kapi.cli", "learn", "--db", str(store.db_path),
            "compose", "--repo", str(repo), "--candidate", key,
            "--expect-digest", plan["digest"], "--recovery-stdin"]
    event = {"request": "private-id", "effect": "private-run"}
    ledger = dict(expected_request="private-id", effects=[event], receipts=[event, event],
                  facts={"pending_count": 0})
    for payload, expected in [(json.dumps(ledger), 0), ('{"private-id":', 1),
                              ("x" * 4097, 1), ('{"effects":[],"effects":[]}', 1)]:
        proc = subprocess.run(args, input=payload, capture_output=True, text=True, timeout=20)
        assert proc.returncode == expected
        assert "private-" not in proc.stdout + proc.stderr
        if not expected:
            assert not json.loads(proc.stdout)["failed"]
