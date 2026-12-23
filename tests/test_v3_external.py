"""Isolated Git + SQLite + subprocess Oracle tests. No live provider calls."""

import argparse
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from kapi.v3 import contracts, daemon, external, router
from kapi.v3.store import ConflictError, KapiStore
from test_v3_contracts import git, preview, repo as repo


def _setup(
    repo,
    tmp_path,
    *,
    gen="zcode",
    start=True,
    budget="soft",
    daily=1,
    profile_hash=None,
):
    contract = preview(repo, write_scopes=["score"])
    store = KapiStore(tmp_path / "kapi.sqlite")
    goal = store.create_goal(
        title="Export",
        objective="compatibility",
        repo_root=repo,
        target_metric=30,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        budget_policy=budget,
        generator_profile=gen,
        profile_hash=profile_hash,
        verifier_profile="deepseek",
        daily_budget_usd=daily,
        contract=contract,
    )
    gid = goal["goal_id"]
    task = store.add_task(
        gid,
        task_key="step",
        subject="compat",
        description="update score",
        scenario_ids=contract["scenario_ids"],
    )
    if start:
        goal = store.start(gid, store.plan_digest(gid), "start")
    return store, goal, task


def _export(repo, tmp_path, **kwargs):
    store, goal, task = _setup(repo, tmp_path)
    args = dict(task_id=task["task_id"], worktree_base=tmp_path / "trees")
    ticket = external.export_handoff(store, goal["goal_id"], **args, **kwargs)
    return store, ticket, Path(ticket["worktree"])


def _submit(store, ticket, **kwargs):
    return external.import_handoff(
        store,
        ticket["goal_id"],
        ticket["attempt_id"],
        ticket["handoff_id"],
        **kwargs,
    )


def test_handoff_roundtrip_needs_no_model_dispatch_and_single_import(repo, tmp_path):
    store, ticket, tree = _export(repo, tmp_path)
    gid, aid = ticket["goal_id"], ticket["attempt_id"]
    assert ticket["base_commit"] == git(repo, "rev-parse", "HEAD")
    assert ticket["write_scopes"] == ["score"] and not ticket["automatic"]
    assert ticket["handoff_id"] not in json.dumps(ticket["command"])
    assert (tree / contracts.SNAPSHOT_DIR / "manifest.json").exists()
    assert store.get_goal(gid)["baseline"]["metric_value"] == 10
    assert store.get_budget_snapshot(gid).total_reserved_usd == 0.5
    (tree / "score").write_text("35")
    with pytest.raises(ConflictError):
        _submit(store, ticket | {"handoff_id": "invalid"})
    with pytest.raises(ConflictError):
        external.export_handoff(store, gid, worktree_base=tmp_path / "trees")
    assert store.get_attempt(aid)["status"] == "running"
    assert (
        daemon.run_tick(store, gid, dispatch_fn=lambda **kw: pytest.fail())["action"]
        == "awaiting_handoff"
    )
    result = _submit(KapiStore(store.db_path), ticket)
    assert result["status"] == "verified"
    assert store.get_attempt(aid)["usage_source"] == "reserved"
    assert store.get_attempt(aid)["oracle_receipt"]["metric_value"] == 35
    with pytest.raises(ConflictError):
        _submit(store, ticket)
    assert store.get_budget_snapshot(gid).total_reserved_usd == 0
    assert store.get_budget_snapshot(gid).total_used_usd == 0.5
    assert (repo / "score").read_text() == "10"


@pytest.mark.parametrize(
    "options", [{"start": False}, {"gen": "codex"}, {"budget": "hard"}]
)
def test_export_rejects_wrong_owner_or_missing_authorization(repo, tmp_path, options):
    store, goal, _ = _setup(repo, tmp_path, **options)
    with pytest.raises((ConflictError, ValueError)):
        external.export_handoff(
            store, goal["goal_id"], worktree_base=tmp_path / "trees"
        )
    assert store.list_attempts(goal["goal_id"]) == []


@pytest.mark.parametrize(
    "path", ["other.txt", "judge.py", f"{contracts.SNAPSHOT_DIR}/manifest.json"]
)
def test_scope_or_snapshot_drift_quarantines_external_tree(repo, tmp_path, path):
    store, ticket, tree = _export(repo, tmp_path)
    (tree / "score").write_text("30")
    if (tree / path).exists():
        (tree / path).chmod(0o600)
    (tree / path).write_text("forbidden")
    with pytest.raises(ValueError):
        _submit(store, ticket)
    assert store.get_attempt(ticket["attempt_id"])["status"] == "failed"
    assert store.get_budget_snapshot(ticket["goal_id"]).total_used_usd == 0.5
    assert tree.exists()
    assert not store.list_checkpoints(ticket["goal_id"])


@pytest.mark.parametrize("interruption", ["cancel", "expired", "pause"])
def test_late_handoff_never_promotes_and_requires_reconciliation(
    repo, tmp_path, monkeypatch, interruption
):
    store, ticket, tree = _export(repo, tmp_path)
    (tree / "score").write_text("40")
    gid = ticket["goal_id"]
    if interruption == "pause":
        store.update_goal_phase(
            gid, phase="paused", expected_revision=store.get_goal(gid)["revision"]
        )
    if interruption == "expired":
        monkeypatch.setattr(time, "time", lambda: ticket["expires_at"])
    if interruption == "cancel":
        assert _submit(store, ticket, cancel=True)["action"] == "handoff_cancelled"
    with pytest.raises(ConflictError):
        _submit(store, ticket)
    daemon.reconcile_goal(store, gid)
    assert store.get_budget_snapshot(gid).total_used_usd == 0.5
    assert len(store.list_approvals(gid, status="pending")) == 1
    assert tree.exists() and not store.list_checkpoints(gid)
    assert store.get_goal(gid)["phase"] == (
        "paused" if interruption == "pause" else "needs_human"
    )


def test_handoff_parser_requires_matching_ticket():
    parser = argparse.ArgumentParser()
    external.register(parser.add_subparsers())
    parsed = parser.parse_args(
        [
            "handoff",
            "import",
            "--goal-id",
            "g",
            "--attempt-id",
            "a",
            "--handoff-id",
            "k",
        ]
    )
    assert parsed.operation == "import" and parsed.handoff_id == "k"
    with pytest.raises(SystemExit):
        parser.parse_args(["handoff", "import", "--goal-id", "g", "--attempt-id", "a"])


def test_handoff_uses_the_goal_checkout_across_hosts(
    repo, tmp_path, monkeypatch, capsys
):
    from kapi.cli import main

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    config = repo / ".kapi/v3-router.toml"
    config.parent.mkdir()
    original = '[profiles.zcode]\nmodel = "glm-5.3-flash"\nreservation_usd = 0.25\n'
    config.write_text(original)
    other = tmp_path / ".kapi/v3-router.toml"
    other.parent.mkdir()
    other.write_text('[profiles.zcode]\nmodel = "glm-5.2"\n')
    model = router.load_profiles(config)["zcode"]
    store, goal, _ = _setup(
        repo, tmp_path, profile_hash=router.profile_fingerprint(model)
    )
    args = ["goal", "--db", str(store.db_path), "handoff"]
    target = ["--goal-id", goal["goal_id"]]
    main([*args, "--host", "agy", "export", *target])
    ticket = json.loads(capsys.readouterr().out)
    assert ticket["model"] == "glm-5.3-flash"
    assert ticket["reserved_usd"] == 0.25
    (Path(ticket["worktree"]) / "score").write_text("35")
    submit = [
        *args,
        "--host",
        "codex",
        "import",
        *target,
        "--attempt-id",
        ticket["attempt_id"],
        "--handoff-id",
        ticket["handoff_id"],
    ]
    # A stale copy in the operator's directory must not mask a changed project.
    other.write_text(original)
    config.write_text(original.replace("glm-5.3-flash", "glm-5.4"))
    with pytest.raises(SystemExit):
        main(submit)
    assert "profile changed" in json.loads(capsys.readouterr().out)["message"]
    assert store.get_attempt(ticket["attempt_id"])["status"] == "running"
    config.write_text(original)
    other.unlink()
    main(submit)
    assert json.loads(capsys.readouterr().out)["status"] == "verified"
    assert store.get_budget_snapshot(goal["goal_id"]).total_used_usd == 0.25


def _t3(repo, tmp_path, *, intent=True):
    store, goal, task = _setup(repo, tmp_path, gen="t3code")
    profiles = router.load_profiles()
    gen = profiles["t3code"] = replace(
        profiles["t3code"], model="gpt-5.4", provider="codex"
    )
    gid = goal["goal_id"]
    daemon._measure_baseline(store, goal, daemon._oracle.run_oracle)
    daemon._ensure_goal_branch(repo, goal["base_sha"], goal["goal_branch"])
    att = store.reserve_attempt(
        goal_id=gid,
        task_id=task["task_id"],
        provider=gen.name,
        model=gen.model,
        estimated_max_usd=0.5,
        generator_vendor=router.canonical_profile_identity(gen),
    )
    aid = att["attempt_id"]
    tree, branch, base = daemon._create_attempt_worktree(
        repo, gid, aid, goal["goal_branch"], tmp_path / "trees"
    )
    contracts.expose_snapshot(goal["contract"], tree)
    with store._tx() as conn:
        conn.execute(
            """UPDATE attempts SET worktree_path=?,attempt_branch=?,base_commit=?,external_kind='t3'
                        WHERE attempt_id=?""",
            (str(tree), branch, base, aid),
        )
    att = store.mark_attempt_running(aid, att["lease_token"])
    if intent:
        path = external.session_path(store, aid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "attempt": aid,
                    "cwd": str(tree.resolve()),
                    "thread": "original",
                    "project": "bound",
                    "run": "initial",
                    "profile": router.profile_fingerprint(gen),
                }
            )
        )
    return store, store.get_goal(gid), att, profiles, tree


def test_t3_recovery_polls_only_the_existing_thread_then_verifies(
    repo, tmp_path, monkeypatch
):
    store, goal, att, profiles, tree = _t3(repo, tmp_path)
    (tree / "score").write_text("40")
    calls = []
    resume = router.resume_t3

    def runner(argv, **kwargs):
        calls.append(argv[1:])
        data = {
            "thread": {
                "threadId": "original",
                "projectId": "bound",
                "providerInstanceId": "codex",
                "model": "gpt-5.4",
                "latestRunId": "initial",
                "status": "completed",
            },
            "messages": [{"runId": "initial", "role": "assistant", "text": "done"}],
        }
        return argparse.Namespace(returncode=0, stdout=json.dumps(data))

    monkeypatch.setattr(
        router, "resume_t3", lambda *a, **kw: resume(*a, runner=runner, **kw)
    )
    assert external.recover_thread(KapiStore(store.db_path), goal, att, profiles)
    assert calls == [["thread", "show", "original", "--json"]]
    assert store.get_attempt(att["attempt_id"])["status"] == "committed"
    daemon.reconcile_goal(store, goal["goal_id"], profiles=profiles)
    assert store.get_attempt(att["attempt_id"])["status"] == "verified"
    assert store.get_budget_snapshot(goal["goal_id"]).total_used_usd == 0.5


def test_t3_uncertain_acceptance_keeps_spend_and_stops_dispatch(repo, tmp_path):
    store, goal, att, profiles, tree = _t3(repo, tmp_path)
    path = external.session_path(store, att["attempt_id"])
    record = json.loads(path.read_text())
    record.pop("thread")
    path.write_text(json.dumps(record))
    assert external.recover_thread(store, goal, att, profiles)
    assert store.get_goal(goal["goal_id"])["blocked_code"] == "external_result_unknown"
    assert store.get_budget_snapshot(goal["goal_id"]).total_used_usd == 0.5
    assert tree.exists()


def test_t3_died_before_intent_does_not_charge(repo, tmp_path, monkeypatch):
    store, goal, att, profiles, tree = _t3(repo, tmp_path, intent=False)
    assert not external.recover_thread(store, goal, att, profiles)
    monkeypatch.setattr(time, "time", lambda: att["lease_expires_at"])
    assert external.recover_thread(store, goal, att, profiles)
    assert store.get_budget_snapshot(goal["goal_id"]).total_used_usd == 0
    assert store.get_budget_snapshot(goal["goal_id"]).total_reserved_usd == 0


def test_live_thread_lock_prevents_duplicate_polling(repo, tmp_path):
    import fcntl

    store, goal, att, profiles, _ = _t3(repo, tmp_path)
    path = external.session_path(store, att["attempt_id"])
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert external.recover_thread(store, goal, att, profiles)
        assert store.get_attempt(att["attempt_id"])["status"] == "running"
        assert store.get_budget_snapshot(goal["goal_id"]).total_reserved_usd == 0.5
        assert not store.list_approvals(goal["goal_id"])


@pytest.mark.parametrize(
    "state",
    ["completed", "failed", "error", "cancelled", "stopped", "interrupted", "waiting", "replaced", "no_reply"],
)
def test_t3_cli_mcp_id_and_terminal_events(tmp_path, state):
    tree = tmp_path / "worktree"
    tree.mkdir()
    gen = replace(router.resolve_profile("t3code"), model="gpt-5.4", provider="codex")
    path = tmp_path / "threads" / "intent.json"
    calls = []
    thread = "mcp:88f4f148-f350-4c9a-af2f-9304a0274a8a"
    run = "run:thread:mcp%3A88f4f148-f350-4c9a-af2f-9304a0274a8a:ordinal:1"

    def runner(args, **kw):
        call = args[1:3]
        calls.append(call)
        if call == ["thread", "list"]:
            assert args[3:] == ["--project", "isolated", "--json"]
            assert not path.exists()
            output = "[]"
        elif call == ["project", "add"]:
            output = f"Added project isolated (bound) at {tree.resolve()}."
        elif call == ["thread", "start"]:
            assert path.exists() and kw["input"] == "edit"
            assert args[3] == "isolated" and args[4] == "-"
            output = json.dumps(
                {"projectId": "isolated", "threadId": thread, "runId": run}
            )
        else:
            assert args[1:] == ["thread", "show", thread, "--json"]
            assert json.loads(path.read_text())["thread"] == thread
            output = json.dumps(
                {
                    "thread": {
                        "threadId": thread,
                        "projectId": "isolated",
                        "model": gen.model,
                        "providerInstanceId": gen.provider,
                        "status": "completed" if state == "no_reply" else state,
                        "latestRunId": "different" if state == "replaced" else run,
                    },
                    "messages": []
                    if state == "no_reply"
                    else [{"role": "assistant", "runId": run, "text": "DONE"}],
                }
            )
        return argparse.Namespace(returncode=0, stdout=output)

    opts = dict(
        cwd=tree,
        attempt_id="att-test",
        session_path=path,
        max_budget_usd=0.5,
        runner=runner,
    )
    result = router.dispatch_profile(gen, prompt="edit", **opts)
    assert result.ok == (state == "completed")
    assert result.uncertain == (
        state in ("waiting", "replaced", "no_reply", "interrupted", "cancelled", "stopped")
    )
    assert result.actual_usd is None
    again = router.resume_t3(gen, **opts)
    assert again == result
    assert (
        calls.count(["thread", "start"]) == 1 and calls.count(["thread", "show"]) == 2
    )
