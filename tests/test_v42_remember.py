"""Learning events exercise production state transitions without paid workers."""

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import pytest

from kapi.v3 import challenge, contracts, remember
from kapi.v3.store import KapiStore
from test_v3_contracts import SCRIPT, git, repo as repo
from test_v3_delivery import add, setup_goal, start, tick
from test_v4_challenge import JUDGE, SPEC, SCENARIOS


def _sources(store, repo):
    with store._ro() as conn:
        conn.execute("BEGIN")
        return remember.sources(conn, str(repo))


def _abort(store, root):
    goal = store.create_goal(
        title="private", objective="private", repo_root=root, oracle_cmd="true"
    )
    gid = goal["goal_id"]
    store.add_task(gid, subject="private", description="private")
    store.update_goal_phase(gid, expected_revision=goal["revision"], phase="aborted")
    return gid


def test_opt_in_migration_drain_and_project_isolation(tmp_path):
    db = tmp_path / "goals.db"
    repo = tmp_path / "one" / "repo"
    other = tmp_path / "two" / "repo"
    store = KapiStore(db)
    _abort(store, repo)
    with store._ro() as conn:
        assert not remember.enabled(conn, str(repo))
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    remember.configure(store, repo, True)
    _abort(store, other)
    gid = _abort(store, repo)
    restarted = KapiStore(db)
    assert not remember.history(restarted, repo)
    assert remember.drain(restarted, limit=0)["pending"] == 1
    with ThreadPoolExecutor(max_workers=2) as workers:
        jobs = [workers.submit(remember.drain, item) for item in (store, restarted)]
    assert sum(job.result()["processed"] for job in jobs) == 1
    assert remember.drain(store)["processed"] == 0
    assert not remember.history(store, other)
    (event,) = remember.history(store, repo)
    assert event["goal_id"] == gid and event["unfinished"] == 1 and event["status"] == "aborted"
    assert "private" not in json.dumps(event)
    remember.configure(store, repo, False)
    _abort(store, repo)
    assert remember.drain(store)["pending"] == 0
    assert remember.history(store, repo) == [event]
    with store._tx() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == version
        for table in ("remember_events", "remember_summaries"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute(f"DELETE FROM {table}")
        conn.execute("UPDATE remember_projects SET schema_version=999")
    with pytest.raises(RuntimeError, match="unsupported Kapi remember schema"):
        KapiStore(db)


def test_summary_failure_and_expired_lease_are_recoverable(tmp_path, monkeypatch):
    store = KapiStore(tmp_path / "goals.db")
    remember.configure(store, tmp_path, True)
    gid = _abort(store, tmp_path)
    with monkeypatch.context() as scoped:

        def error(*args):
            raise ValueError("private failure")

        scoped.setattr(remember, "_summarize", error)
        assert remember.drain(store) == {"failed": 1, "pending": 1, "processed": 0}
    assert store.get_goal(gid)["phase"] == "aborted"
    token, batch = remember._claim(store, {"repo": None, "format": 1, "limit": 1})
    assert token and len(batch) == 1
    assert remember.drain(store)["processed"] == 0
    with store._tx() as conn:
        conn.execute("UPDATE remember_leases SET deadline=0")
    assert remember.drain(KapiStore(store.db_path))["processed"] == 1
    assert not store.list_ledger(gid)


def test_retry_pause_reopen_obsolete_and_terminal_costs(tmp_path):
    store = KapiStore(tmp_path / "goals.db")
    remember.configure(store, tmp_path, True)
    goal = store.create_goal(title="g", objective="g", repo_root=tmp_path, oracle_cmd="true")
    gid = goal["goal_id"]
    task = store.add_task(gid, subject="subject", description="private", max_retries=2)
    tid = task["task_id"]

    def fail():
        att = store.reserve_attempt(
            goal_id=gid, task_id=tid, provider="local", model="stub", estimated_max_usd=0.5
        )
        store.fail_attempt(attempt_id=att["attempt_id"], actual_usd=0.25, reason="private")
        return att["attempt_id"]

    fail()
    store.update_goal_phase(gid, phase="paused", expected_revision=goal["revision"])
    assert remember.drain(store)["processed"] == 0
    store.update_goal_phase(gid, phase="active", expected_revision=store.get_goal(gid)["revision"])
    first = fail()
    store.update_goal_phase(
        gid,
        phase="active",
        expected_revision=store.get_goal(gid)["revision"],
        retry_failed_tasks=True,
    )
    fail()
    second = fail()
    # A separate route is retired directly by the plan writer.
    other = store.add_task(gid, subject="optional", description="private")
    with store._tx() as conn:
        conn.execute("UPDATE tasks SET status='obsolete' WHERE task_id=?", (other["task_id"],))
    ledger = store.list_ledger(gid)
    assert remember.drain(store)["processed"] == 3
    a, b, obsolete = remember.history(store, tmp_path)
    assert (a["attempt_id"], a["cost_usd"], a["failure"]) == (first, 0.5, "execution")
    assert (b["attempt_id"], b["cost_usd"], b["previous_event_id"]) == (second, 1, a["event_id"])
    assert obsolete["status"] == "obsolete" and not obsolete["attempts"]
    assert "private" not in json.dumps([a, b, obsolete])
    assert not _sources(store, tmp_path) and store.list_ledger(gid) == ledger


def test_stages_require_full_coverage_and_current_final(repo):
    store, gid, ids = setup_goal(repo)
    remember.configure(store, repo, True)
    a = add(store, gid, "migration", [])
    b = add(store, gid, "Fix interrupted recovery", ids, depends_on=[a["task_id"]])
    start(store, gid)
    tick(store, gid, score=20)
    tick(store, gid, score=30)
    remember.drain(store)
    assert not _sources(store, repo)
    assert [e["disposition"] for e in remember.history(store, repo)] == ["no_scenarios", "stage"]
    tick(store, gid)
    remember.drain(store)
    (source,) = _sources(store, repo)
    assert source["task_id"] == b["task_id"] and source["method"] == "recovery"
    assert source["action"] == "verified-change" and not source["paired"]
    assert "Fix interrupted" not in json.dumps(source)
    assert len(remember.history(store, repo)) == 4
    remember.configure(store, repo, False)
    assert not _sources(store, repo)
    remember.configure(store, repo, True)
    assert _sources(store, repo) == [source]
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET oracle_receipt_json='{}' WHERE attempt_id=?",
            (source["attempt_id"],),
        )
    assert not _sources(store, repo)


def test_negative_stage_proof_is_one_repair_and_retraction_is_immediate(repo):
    store, gid, ids = setup_goal(repo)
    remember.configure(store, repo, True)
    task = add(store, gid, "migration", ids)
    start(store, gid)
    tick(store, gid, score=20)
    assert store.get_task(task["task_id"])["status"] == "pending"
    assert remember.drain(store)["processed"] == 0
    tick(store, gid, score=30)
    tick(store, gid)
    remember.drain(store)
    (source,) = _sources(store, repo)
    assert source["action"] == "verified-repair"
    before = remember.history(store, repo)
    assert before[0]["attempts"] == 2
    store.fail_attempt(
        attempt_id=source["attempt_id"], reason="late cost", budget_violation=True, actual_usd=2
    )
    assert not _sources(store, repo)
    remember.drain(store)
    history = remember.history(store, repo)
    assert history[: len(before)] == before
    (correction,) = [e for e in history if e["status"] == "revoked"]
    assert correction["corrects"] == before[-1]["event_id"]
    assert correction["result_digest"] == before[-1]["result_digest"]
    assert sum(e.get("cost_delta_usd", 0) for e in history) == 2
    assert store.get_goal(gid)["phase"] == "paused_budget"


def test_veto_rejects_sources_without_changing_delivery(repo):
    store, gid, ids = setup_goal(repo)
    remember.configure(store, repo, True)
    add(store, gid, "Fix regression", ids)
    start(store, gid)
    tick(store, gid, score=30)
    tick(store, gid)
    remember.drain(store)
    assert _sources(store, repo)
    old = store.get_goal(gid)["final"]
    approval = store.request_human_approval(goal_id=gid, kind="learning_veto", title="private")
    store.decide_approval(approval["approval_id"], decision="rejected", note="private")
    assert not _sources(store, repo)
    remember.drain(store)
    assert remember.history(store, repo)[-1]["status"] == "vetoed"
    assert old == store.get_goal(gid)["final"]


def test_real_after_delivery_comparison_requires_a_second_valid_delivery(repo, tmp_path):
    # Permit describe on the second goal's higher-scoring base.
    (repo / "judge.py").write_text(
        SCRIPT.replace('    assert Path("score").read_text() == "10"', "")
    )
    git(repo, "commit", "-am", "judge supports different bases")
    store, gid, ids = setup_goal(repo)
    remember.configure(store, repo, True)
    add(store, gid, "recovery", ids)
    start(store, gid)
    tick(store, gid, score=30)
    tick(store, gid)
    remember.drain(store)
    original = store.get_goal(gid)
    (before,) = _sources(store, repo)
    options = dict(
        base_branch=original["goal_branch"],
        target_metric=32,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
    )
    contract = contracts.compile_contract(repo, "export", write_scopes=["score"], **options)
    successor = store.create_goal(
        title="repair", objective="new task", repo_root=repo, contract=contract, **options
    )
    new_gid = successor["goal_id"]
    add(store, new_gid, "recovery", ids)
    start(store, new_gid)
    tick(store, new_gid, score=32)
    tick(store, new_gid)
    remember.drain(store)
    first, second = _sources(store, repo)
    assert first == before and not second["paired"]

    suite = tmp_path / "suite"
    spec = suite / SPEC
    spec.parent.mkdir(parents=True)
    spec.write_text(
        "## ADDED Requirements\n### Requirement: Replay\n"
        "The runner MUST restore interrupted work.\n"
        + "".join(
            f"\n#### Scenario: {s}\n- **WHEN** interrupted\n- **THEN** verify {s}\n"
            for s in SCENARIOS
        )
    )
    (suite / "judge.py").write_text(JUDGE.replace("LOG", repr(str(tmp_path / "trace"))))
    args = dict(
        goal_id=gid,
        candidate=successor["goal_branch"],
        suite=suite,
        change="recheck",
        include_paths=[],
    )
    preview = challenge.compare(store, expect_digest=None, **args)
    result = challenge.compare(store, expect_digest=preview["digest"], **args)
    assert result["fixed"] and result["candidate_passed"]
    assert store.get_goal(gid) == original
    assert _sources(store, repo) == [second]  # negative effective before summary
    remember.drain(store)
    (paired,) = _sources(store, repo)
    assert paired["source_id"] == second["source_id"] and paired["paired"]
    assert paired["action"] == "verified-comparison"
    assert paired["evidence_digest"] != second["evidence_digest"]
    correction = remember.history(store, repo)[-1]
    assert correction["status"] == "challenged" and correction["fixed"] == 2
    assert "recovery/replay" not in json.dumps(correction)
    store.fail_attempt(attempt_id=second["attempt_id"], reason="late", budget_violation=True)
    assert not _sources(store, repo)


def test_legacy_clues_and_anonymous_matching():
    archive = remember.legacy_summary(
        {
            "ok": True,
            "seq": 2,
            "change_id": "private",
            "archive_commit": "a" * 40,
            "total_rounds": 3,
        }
    )
    final = remember.legacy_summary(
        {
            "ok": True,
            "final_status": "completed-with-issues",
            "archived": 2,
            "failed": 1,
            "skipped": 0,
            "total": 3,
        }
    )
    assert not archive["independent"] and not final["independent"]
    assert "private" not in json.dumps(archive)
    assert remember.method_for({"description": "只读查询恢复状态"}) is None
    assert remember.method_for({"description": "Implement recovery and migration"}) is None
    assert remember.method_for({"description": "Resume interrupted work"}) == "recovery"
    assert remember.path_types({"write_scopes": ["private/a.py", "private/b.ts"]}) == [
        "python",
        "typescript",
    ]


def test_multiple_verified_tasks_bind_to_one_final_without_counting_verifier(repo):
    store, gid, ids = setup_goal(repo)
    remember.configure(store, repo, True)
    first = add(store, gid, "Recover interrupted work", ids[:1])
    second = add(store, gid, "Replay the pending queue", ids[1:], depends_on=[first["task_id"]])
    add(store, gid, "recovery checks", ids, kind="verify", depends_on=[second["task_id"]])
    start(store, gid)
    tick(store, gid, score=20)
    tick(store, gid, score=30)
    tick(store, gid)
    tick(store, gid)
    remember.drain(store)
    events = remember.history(store, repo)
    assert [e["disposition"] for e in events] == [
        "stage",
        "stage",
        "verification_only",
        "acceptance",
        "acceptance",
    ]
    a, b = _sources(store, repo)
    assert a["source_id"] != b["source_id"]
    assert a["candidate_sha"] != b["candidate_sha"] == a["delivery_sha"] == b["delivery_sha"]
    with store._tx() as conn:
        conn.execute(
            "UPDATE tasks SET subject='migrate',description='migrate' WHERE task_id=?",
            (a["task_id"],),
        )
    assert _sources(store, repo) == [b]
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET oracle_receipt_json='{}' WHERE attempt_id=?",
            (events[-1]["attempt_id"],),
        )
    assert not _sources(store, repo)
