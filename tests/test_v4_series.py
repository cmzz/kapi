"""Real SQLite, a disposable Git repository and separate Oracle. Worker output is controlled."""

import json

import pytest

from kapi.v3.store import KapiStore
from test_v3_contracts import SCRIPT, SPEC, git, repo as repo
from test_v3_delivery import add, start, tick
from test_v3_hosts import _create, cli as cli

NAME = "names/file/unicode"
LEGACY = "compat/export/legacy"
DELTA = """## ADDED Requirements
### Requirement: File
The reader MUST handle international file names.

#### Scenario: Unicode
- **WHEN** a file name contains Chinese
- **THEN** preserve Chinese names
"""


def write_change(repo, change, text):
    path = repo / "openspec/changes" / change / "specs/names/spec.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def root_version(cli, repo):
    call, db = cli
    judge = SCRIPT.replace('    assert Path("score").read_text() == "10"', "")
    judge = judge.replace(
        'if scope == "describe":',
        f'supported.append("{NAME}")\nif scope == "describe":',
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


def extend(gid, name):
    return ["create", "--change", name, "--continue-from", gid, "--request-id", name]


def test_three_revisions_and_redelivery(cli, repo):
    call, db = cli
    first = root_version(cli, repo)
    gid = first["goal_id"]
    initial_sha = first["final"]["receipt"]["candidate_commit"]
    assert initial_sha != git(repo, "rev-parse", "main")
    (repo / SPEC).unlink()  # the first change has since been archived
    path = write_change(repo, "names", DELTA)
    second = extend(gid, "names")
    preview = call(*second, "--host", "codex", "--preview")
    assert preview["preview"]["base_sha"] == initial_sha
    assert preview["preview"]["series"]["added"] == [NAME]
    assert preview["preview"]["series_budget"]["total_budget_usd"] == 5
    assert len(KapiStore(db).list_goals()) == 1
    confirm = [*second, "--expect-digest", preview["digest"]]
    child = call(*confirm, "--host", "claude")["goal"]
    cid = child["goal_id"]
    path.unlink()
    assert call(*confirm, "--host", "agy")["goal"]["goal_id"] == cid
    call(*confirm, "--title", "changed", failed=True)
    start(KapiStore(db), cid)
    tick(KapiStore(db), cid)
    assert KapiStore(db).get_goal(cid)["phase"] == "verified"
    patch = DELTA.replace("ADDED", "MODIFIED").replace(
        "Chinese names", "all Unicode names"
    )
    write_change(repo, "names-v2", patch)
    third = extend(cid, "names-v2")
    amend = call(*third, "--preview")
    impact = amend["preview"]["series"]
    assert impact["changed"] == impact["predicted"] == [NAME]
    assert "Chinese names" in impact["previous"][NAME]["text"]
    accept = [*third, "--expect-digest", amend["digest"]]
    assert "--accept-replacements" in call(*accept, failed=True)["message"]
    tip = call(*accept, "--accept-replacements", "--host", "agy")["goal"]
    tid = tip["goal_id"]
    call(*accept, failed=True)
    check = ["series", "--goal-id", gid, "--host", "codex"]
    report = call(*check)
    assert report["root"] == gid and report["latest"] == tid
    assert report["delivery_sha"] is None and report["versions"][-1]["finals"] == []
    assert [r["delivery_sha"] for r in report["versions"]] == [
        initial_sha,
        initial_sha,
        None,
    ]

    store = KapiStore(db)
    add(store, tid, "unicode", [NAME])
    start(store, tid)
    tick(store, tid, score=32)
    tick(KapiStore(db), tid)
    report = call(*check)
    last = report["versions"][-1]
    assert (
        report["delivery_sha"]
        == git(repo, "rev-parse", tip["goal_branch"])
        != initial_sha
    )
    assert git(repo, "rev-parse", "main") == first["base_sha"]
    assert [r["created_by"] for r in report["versions"]] == ["codex", "claude", "agy"]
    assert last["finals"][-1]["missed"] == []
    assert last["finals"][-1]["sha"] == report["delivery_sha"]
    assert {c["id"] for c in last["finals"][-1]["checks"]} == {
        NAME,
        LEGACY,
        "compat/export/rollback",
    }
    assert "lease_token" not in json.dumps(report) and "sources" not in json.dumps(
        report
    )
    assert call("series", "--goal-id", cid)["versions"] == report["versions"]


def test_full_verification_finds_missed_regression(cli, repo):
    call, db = cli
    root = root_version(cli, repo)
    gid = root["goal_id"]
    write_change(repo, "names", DELTA)
    second = extend(gid, "names")
    preview = call(*second, "--preview")
    assert preview["preview"]["series"]["predicted"] == [NAME]
    child = call(*second, "--expect-digest", preview["digest"])["goal"]
    cid = child["goal_id"]
    store = KapiStore(db)
    add(store, cid, "regress legacy", [NAME])
    start(store, cid)
    tick(store, cid, score=31)
    assert len(store.list_checkpoints(cid)) == 1
    tick(KapiStore(db), cid)
    assert store.get_goal(cid)["phase"] != "verified"
    report = call("series", "--goal-id", gid)
    assert report["delivery_sha"] is None
    (obs,) = report["versions"][-1]["finals"]
    assert obs["status"] == "measured"
    assert obs["missed"] == obs["failed"] == [LEGACY]
    assert obs["sha"] == store.get_latest_checkpoint(cid)["commit_sha"]
    assert len(obs["checks"]) == 3


@pytest.mark.parametrize(
    "option,value",
    [
        ("--oracle-cmd", "touch invalid"),
        ("--write-scope", "."),
        ("--target-metric", "5"),
        ("--budget-policy", "soft"),
        ("--daily-budget-usd", "8"),
        ("--base-branch", "main"),
    ],
)
def test_conflicting_previews_never_mutate_the_parent(cli, repo, option, value):
    call, db = cli
    first = _create(call)
    store = KapiStore(db)
    gid = first["goal_id"]
    parent = store.update_goal_phase(
        gid, expected_revision=first["revision"], phase="paused"
    )
    write_change(repo, "names", DELTA)
    call(*extend(gid, "names"), option, value, "--preview", failed=True)
    assert not (repo / "invalid").exists()
    assert store.list_goals() == [parent]


def test_missing_db_preview_does_not_initialize(cli, repo):
    call, db = cli
    call(*extend("missing", "names"), "--preview", failed=True)
    assert not db.exists()


@pytest.mark.parametrize(
    "damage,status",
    [
        ("result_digest", "invalid"),
        ("scope", "invalid"),
        ("remove", "unavailable"),
        ("budget", "revoked"),
    ],
)
def test_missing_damaged_or_revoked_is_not_a_zero_miss_result(
    cli, repo, damage, status
):
    call, db = cli
    first = root_version(cli, repo)
    gid = first["goal_id"]
    write_change(repo, "names", DELTA)
    second = extend(gid, "names")
    token = call(*second, "--preview")["digest"]
    cid = call(*second, "--expect-digest", token)["goal"]["goal_id"]
    store = KapiStore(db)
    start(store, cid)
    tick(store, cid)
    proof = store.get_goal(cid)["final"]
    if damage == "budget":
        store.fail_attempt(
            attempt_id=first["final"]["attempt_id"],
            reason="overrun",
            actual_usd=9,
            budget_violation=True,
        )
    else:
        receipt = proof["receipt"]
        receipt[damage] = "corrupted"
        with store._tx() as conn:
            conn.execute(
                "UPDATE attempts SET oracle_receipt_json=? WHERE attempt_id=?",
                (
                    None if damage == "remove" else json.dumps(receipt),
                    proof["attempt_id"],
                ),
            )
    report = call("series", "--goal-id", gid)
    assert report["delivery_sha"] is None
    (obs,) = report["versions"][-1]["finals"]
    assert obs["status"] == status and obs["missed"] is None


def test_paused_parent_consumed_only_after_successful_confirm(cli, repo):
    call, db = cli
    first = root_version(cli, repo)
    gid = first["goal_id"]
    write_change(repo, "names", DELTA)
    second = extend(gid, "names")
    token = call(*second, "--preview")["digest"]
    cid = call(*second, "--expect-digest", token)["goal"]["goal_id"]
    store = KapiStore(db)
    parent = store.get_goal(cid)
    store.update_goal_phase(cid, expected_revision=parent["revision"], phase="paused")
    path = write_change(repo, "adjust", DELTA.replace("ADDED", "MODIFIED"))
    third = extend(cid, "adjust")
    token = call(*third, "--preview")["digest"]
    path.write_text(path.read_text().replace("Chinese names", "all names"))
    call(*third, "--expect-digest", token, "--accept-replacements", failed=True)
    assert store.get_goal(cid)["phase"] == "paused"
    token = call(*third, "--preview")["digest"]
    confirm = [*third, "--expect-digest", token, "--accept-replacements"]
    tip = call(*confirm)["goal"]
    assert store.get_goal(cid)["phase"] == "aborted"
    assert call(*confirm, "--host", "claude")["goal"]["goal_id"] == tip["goal_id"]


@pytest.mark.parametrize("damage", [
    "missing", "wrong_type", "typed_copy", "attempt_id", "stale_base", "stale_task", "revoked",
])
def test_final_binding_required_across_views_and_continuation(cli, repo, damage):
    from kapi.v3.store import ConflictError

    call, db = cli
    first = root_version(cli, repo)
    store = KapiStore(db)
    gid = first["goal_id"]
    final = first["final"]
    aid = final["attempt_id"]
    args = ("--goal-id", gid, "--host", "codex")
    sha = store.series_parent(gid)["working_sha"]
    assert call("digest", *args)["summary"]["delivery_sha"] == sha
    assert call("series", *args)["delivery_sha"] == sha
    with store._tx() as conn:
        if damage == "stale_base":
            conn.execute("UPDATE attempts SET base_commit=? WHERE attempt_id=?", ("a"*40, aid))
        elif damage == "stale_task":
            conn.execute("UPDATE tasks SET description=? WHERE goal_id=? AND kind='final'", ("b"*40, gid))
        elif damage == "revoked":
            conn.execute("UPDATE attempts SET rejection_reason='revoked' WHERE attempt_id=?", (aid,))
        else:
            if damage == "missing":
                del final["receipt"]
            elif damage == "typed_copy":
                final["receipt"]["checks"][0]["passed"] = 1
            elif damage == "attempt_id":
                final["attempt_id"] = ["bad"]
            else:
                final = ["bad"]
            conn.execute("UPDATE goals SET final_json=? WHERE goal_id=?", (json.dumps(final), gid))
    before = store.get_goal(gid)
    summary = call("digest", *args)["summary"]
    assert summary["verification"] == "incomplete"
    assert summary["next_action"] == "inspect_receipt"
    assert summary["delivery_sha"] is None
    assert all(item["attempt_id"] != aid for item in summary["proof"].values())
    assert call("series", *args)["delivery_sha"] is None
    with pytest.raises(ConflictError):
        store.series_parent(gid)
    assert store.get_goal(gid) == before
