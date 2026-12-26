"""Post-delivery comparisons use real Git revisions, a separate judge and the CLI."""

import json
import os

import pytest

from kapi.cli import main
from kapi.v3 import challenge, contracts
from kapi.v3.store import KapiStore
from test_v3_contracts import SCRIPT, git, repo as repo
from test_v3_delivery import add, start, tick
from test_v3_hosts import _create, cli as cli

_EXTRA_NAME = "names/file/unicode"


def root_version(cli, repo):
    call, db = cli
    judge = SCRIPT.replace('    assert Path("score").read_text() == "10"', "")
    judge = judge.replace(
        'if scope == "describe":',
        f'supported.append("{_EXTRA_NAME}")\nif scope == "describe":',
    )
    judge = judge.replace(
        "valid = label == supported[0] or metric >= 30",
        "valid = metric >= 30 and (label != supported[0] or metric != 31)",
    )
    (repo / "judge.py").write_text(judge)
    git(repo, "commit", "-am", "pin judge covering planned changes")
    first = _create(call)
    store = KapiStore(db)
    gid = first["goal_id"]
    add(store, gid, "speed", first["contract"]["scenario_ids"])
    start(store, gid)
    tick(store, gid, score=30)
    tick(store, gid)
    first = store.get_goal(gid)
    assert first["phase"] == "verified"
    return first


SCENARIOS = ["compat", "complete", "restore", "stable"]
SPEC = "openspec/changes/recheck/specs/recovery/spec.md"
JUDGE = """import json, os
from pathlib import Path

with Path(LOG).open("a") as trace:
    trace.write(Path("score").read_text() + "\\n")
request = json.loads(Path(os.environ["KAPI_ORACLE_INPUT"]).read_text())
assert request["version"] == 2 and request["scope"] == "final"
out = Path(os.environ["KAPI_ORACLE_OUT"])
score = int(Path("score").read_text())
results = {"compat": score != 31, "complete": score >= 32,
           "restore": score >= 31, "stable": score >= 30}
checks = []
for label in request["scenario_ids"]:
    name = label.split("/")[-1]
    artifact = out.parent / (name + ".txt")
    artifact.write_text(f"{label} score={score}")
    checks.append({"id": label, "passed": results[name], "evidence": artifact.name})
payload = {"version": 2, "passed": all(results.values()), "checks": checks}
# BEFORE_OUTPUT
out.write_text(json.dumps(payload))
"""


def commit_fix(repo, path, content):
    git(repo, "switch", "--quiet", "fix")
    (repo / path).write_text(content)
    git(repo, "add", path)
    git(repo, "commit", "-m", "candidate")
    git(repo, "switch", "--quiet", "main")


@pytest.fixture
def comparison(cli, repo, tmp_path):
    original = root_version(cli, repo)
    base = original["final"]["receipt"]["candidate_commit"]
    git(repo, "branch", "fix", base)
    commit_fix(repo, "score", "31")
    suite = tmp_path / "external suite"
    trace = tmp_path / "runs"
    spec = suite / SPEC
    spec.parent.mkdir(parents=True)
    spec.write_text(
        "## ADDED Requirements\n### Requirement: Replay\n"
        "The runner MUST restore interrupted work.\n"
        + "".join(
            f"\n#### Scenario: {name}\n- **WHEN** interrupted\n- **THEN** verify {name}\n"
            for name in SCENARIOS
        )
    )
    (suite / "judge.py").write_text(JUDGE.replace("LOG", repr(str(trace))))
    args = [
        "challenge",
        "--goal-id",
        original["goal_id"],
        "--candidate",
        "fix",
        "--suite",
        str(suite),
        "--change",
        "recheck",
    ]
    return original, args, suite, trace


@pytest.mark.parametrize("score", [31, 32])
def test_cross_host_comparison_preserves_delivery_and_costs(
    cli, repo, comparison, score, capsys
):
    call, db = cli
    original, args, _, trace = comparison
    gid = original["goal_id"]
    base = original["final"]["receipt"]["candidate_commit"]
    if score == 32:
        commit_fix(repo, "score", "32")
    store = KapiStore(db)
    ledger = store.list_ledger(gid)
    attempts = store.list_attempts(gid)
    before = call("show", "--goal-id", gid)
    preview = call(*args, "--preview", "--host", "codex")
    assert not trace.exists()
    assert preview["preview"]["base_sha"] == base != git(repo, "rev-parse", "HEAD")
    assert preview["preview"]["candidate_sha"] == git(repo, "rev-parse", "fix")
    ids = [f"recovery/replay/{name}" for name in SCENARIOS]
    compat, complete, restore, stable = ids
    assert sorted(preview["preview"]["scenario_ids"]) == ids
    confirm = [*args, "--expect-digest", preview["digest"], "--host", "agy"]
    if score == 31:
        with pytest.raises(SystemExit) as exit_info:
            main(["goal", "--db", str(db), *confirm])
        assert exit_info.value.code == 1
        result = json.loads(capsys.readouterr().out)
    else:
        result = call(*confirm)
    assert result["comparable"] is True
    assert result["ok"] is (score == 32)
    assert result["candidate_passed"] is (score == 32)
    assert sorted(trace.read_text().splitlines()) == ["30", str(score)]
    after = call("show", "--goal-id", gid, "--host", "claude")
    challenged_evs = [e["payload"] for e in store.list_events(gid) if e["kind"] == "goal.challenged"]
    (record,) = challenged_evs
    assert record["host"] == "agy" and record["digest"] == preview["digest"]
    for side in ("base", "candidate"):
        proof = result[side]
        assert proof["sha"] == preview["preview"][f"{side}_sha"]
        assert sorted(c["id"] for c in proof["checks"]) == ids
        assert all(len(c["sha256"]) == 64 for c in proof["checks"])
        assert record[side]["result_digest"] == proof["result_digest"]
    for data in (result, record):
        assert sorted(data["fixed"]) == (
            [complete, restore] if score == 32 else [restore]
        )
        assert data["regressed"] == ([] if score == 32 else [compat])
        assert data["still_failing"] == ([] if score == 32 else [complete])
        assert sorted(data["still_passing"]) == (
            [compat, stable] if score == 32 else [stable]
        )
    assert after["summary"]["delivery_sha"] == base and after["budget"] == before["budget"]
    assert after["goal"]["final"] == before["goal"]["final"]
    assert store.list_goals() == [original]
    assert store.list_ledger(gid) == ledger
    assert store.list_attempts(gid) == attempts


@pytest.mark.parametrize("changed", ["judge.py", SPEC, "helper.py", "candidate"])
def test_confirmation_rechecks_entire_suite_and_candidate(
    cli, repo, comparison, changed
):
    call, _ = cli
    _, args, suite, trace = comparison
    digest = call(*args, "--preview")["digest"]
    if changed == "candidate":
        commit_fix(repo, "score", "32")
    else:
        with (suite / changed).open("a") as file:
            file.write("\n# revision two\n")
    call(*args, "--expect-digest", digest, failed=True)
    assert not trace.exists()
    assert call(*args, "--preview")["digest"] != digest


def test_revoked_delivery_invalidates_preview(cli, comparison):
    call, db = cli
    original, args, _, trace = comparison
    digest = call(*args, "--preview")["digest"]
    KapiStore(db).fail_attempt(
        attempt_id=original["final"]["attempt_id"],
        reason="overrun",
        actual_usd=9,
        budget_violation=True,
    )
    assert call("show", "--goal-id", original["goal_id"])["summary"]["delivery_sha"] is None
    call(*args, "--expect-digest", digest, failed=True)
    call(*args, "--preview", failed=True)
    assert not trace.exists()


@pytest.mark.parametrize("invalid", ["unrelated", "protected", "out-of-scope"])
def test_disallowed_candidate_never_runs_either_judge(cli, repo, comparison, invalid):
    call, _ = cli
    _, args, _, trace = comparison
    if invalid == "unrelated":
        # Same tree and score, but no verified delivery in the commit's lineage.
        orphan = git(repo, "commit-tree", "fix^{tree}", "-m", "unrelated")
        git(repo, "branch", "-f", "fix", orphan)
    else:
        path = "judge.py" if invalid == "protected" else "unapproved.txt"
        commit_fix(repo, path, "# changed")
    call(*args, "--preview", failed=True)
    if invalid == "protected":
        call(*args, "--include-path", "judge.py", "--preview", failed=True)
    assert not trace.exists()


def test_exact_extra_path_is_for_review_only(cli, repo, comparison):
    call, db = cli
    original, args, _, trace = comparison
    commit_fix(repo, "score", "32")
    commit_fix(repo, "later.py", "# additional change")
    for wrong in (".", "other.py"):
        call(*args, "--include-path", wrong, "--preview", failed=True)
    args = [*args, "--include-path", "later.py"]
    preview = call(*args, "--preview")
    assert preview["preview"]["outside_original_scope"] == ["later.py"]
    assert not trace.exists()
    assert call(*args, "--expect-digest", preview["digest"])["candidate_passed"]
    assert KapiStore(db).get_goal(original["goal_id"]) == original


@pytest.mark.parametrize(
    "failure",
    ["raise SystemExit(7)", "checks.pop()", "artifact.unlink()"],
)
def test_invalid_candidate_result_is_not_a_regression(cli, comparison, failure):
    call, db = cli
    original, args, suite, _ = comparison
    judge = suite / "judge.py"
    judge.write_text(
        judge.read_text().replace("# BEFORE_OUTPUT", f"if score == 31: {failure}")
    )
    token = call(*args, "--preview")["digest"]
    result = call(*args, "--expect-digest", token, failed=True)
    assert result.get("comparable") is not True
    assert not result.get("regressed") and not result.get("fixed")
    assert KapiStore(db).list_goals() == [original]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFO")
def test_special_file_cannot_be_part_of_frozen_suite(cli, comparison):
    call, _ = cli
    _, args, suite, trace = comparison
    os.mkfifo(suite / "pipe")
    result = call(*args, "--preview", failed=True)
    assert "special_file" in result["message"]
    assert not trace.exists()


def test_repeat_is_bounded_and_bound_to_confirmation(cli, comparison):
    call, db = cli
    original, args, suite, trace = comparison
    default = call(*args, "--preview")
    assert default["preview"]["repeat"] == 1
    assert call(*args, "--repeat", "1", "--preview") == default
    _, contract, _ = challenge._plan(
        KapiStore(db), original["goal_id"], "fix", suite, "recheck", []
    )
    # Existing approvals hashed the entire contract without a repeat field.
    legacy = {
        k: v for k, v in contract.items() if k not in ("contract_digest", "repeat")
    }
    assert contracts.digest(legacy) == default["digest"]
    five = call(*args, "--repeat", "5", "--preview")
    assert five["preview"]["repeat"] == 5
    assert five["digest"] != default["digest"]
    for n in ("0", "6"):
        call(*args, "--repeat", n, "--preview", failed=True)
    call(*args, "--repeat", "2", "--expect-digest", default["digest"], failed=True)
    call(*args, "--repeat", "4", "--expect-digest", five["digest"], failed=True)
    call(*args, "--expect-digest", five["digest"], failed=True)
    assert not trace.exists()


def vary_judge(suite, action):
    judge = suite / "judge.py"
    hook = (
        """
log = Path(trace.name)
turn = log.read_text().splitlines().count(str(score))
with log.with_suffix(".paths").open("a") as paths:
    paths.write(str(Path.cwd()) + "\\n")
"""
        + action
    )
    judge.write_text(judge.read_text().replace("# BEFORE_OUTPUT", hook))


def test_repeat_compares_verdicts_across_isolated_pairs(cli, repo, comparison):
    call, db = cli
    original, args, suite, trace = comparison
    commit_fix(repo, "score", "32")
    vary_judge(suite, 'artifact.write_text(f"private evidence {turn}")')
    args = [*args, "--repeat", "3"]
    preview = call(*args, "--host", "codex", "--preview")
    assert not trace.exists()
    result = call(*args, "--host", "agy", "--expect-digest", preview["digest"])
    assert result["comparable"] and result["candidate_passed"]
    assert result["fixed"] == ["recovery/replay/complete", "recovery/replay/restore"]
    assert trace.read_text().splitlines() == ["30", "32"] * 3
    assert len(set(trace.with_suffix(".paths").read_text().splitlines())) == 6
    (record,) = [e["payload"] for e in KapiStore(db).list_events(original["goal_id"]) if e["kind"] == "goal.challenged"]
    assert record["repeat"] == result["repeat"] == 3
    assert record["rounds"] == result["rounds"]
    assert len(record["rounds"]) == 3
    assert "private evidence" not in json.dumps([result, record])
    for side in ("base", "candidate"):
        assert record[side] == result["rounds"][0][side]
        assert len({pair[side]["result_digest"] for pair in record["rounds"]}) == 3
        for pair in record["rounds"]:
            assert pair[side]["sha"] == preview["preview"][f"{side}_sha"]
            assert all(
                set(check) == {"id", "passed", "sha256"}
                for check in pair[side]["checks"]
            )


@pytest.mark.parametrize("side,score", [("base", 30), ("candidate", 32)])
def test_one_unstable_scenario_invalidates_entire_comparison(
    cli, repo, comparison, side, score
):
    call, db = cli
    original, args, suite, trace = comparison
    commit_fix(repo, "score", "32")
    # On the base side the overall verdict stays false. Check each scenario.
    vary_judge(
        suite,
        f"""if score == {score} and turn == 2:
    checks[-1]["passed"] = False
    payload["passed"] = False
""",
    )
    args = [*args, "--repeat", "3"]
    token = call(*args, "--preview")["digest"]
    result = call(*args, "--expect-digest", token, failed=True)
    assert result["comparable"] is False and result["error"] == "challenge_unstable"
    expected = {"base": [], "candidate": []}
    expected[side] = ["recovery/replay/stable"]
    assert result["unstable"] == expected
    assert len(result["rounds"]) == 3
    assert trace.read_text().splitlines() == ["30", "32"] * 3
    assert not {
        "candidate_passed",
        "fixed",
        "regressed",
        "still_passing",
        "still_failing",
    }.intersection(result)
    assert [e for e in KapiStore(db).list_events(original["goal_id"]) if e["kind"] == "goal.challenged"] == []


def test_repeat_execution_error_does_not_publish_a_partial_comparison(
    cli, repo, comparison
):
    call, db = cli
    original, args, suite, trace = comparison
    commit_fix(repo, "score", "32")
    vary_judge(suite, "if score == 32 and turn == 2: raise SystemExit(7)")
    args = [*args, "--repeat", "3"]
    token = call(*args, "--preview")["digest"]
    result = call(*args, "--expect-digest", token, failed=True)
    assert result["error"] == "challenge_failed" and result["comparable"] is False
    assert "fixed" not in result and "candidate_passed" not in result
    assert trace.read_text().splitlines() == ["30", "32"] * 2
    assert [e for e in KapiStore(db).list_events(original["goal_id"]) if e["kind"] == "goal.challenged"] == []
    assert KapiStore(db).list_goals() == [original]
