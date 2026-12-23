"""Offline regressions for T3 behavior observed on a live 0.1.16 server."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from kapi.v3 import daemon, external, router
from kapi.v3.store import KapiStore
from test_v3_contracts import git, repo as repo
from test_v3_external import _setup, _t3


def test_t3_discovery_distinguishes_isolated_runtime_directories(tmp_path, monkeypatch):
    """Run a local probe executable. This only exercises environment and caching."""
    executable = tmp_path / "probe"
    executable.write_text(
        "#!/bin/sh\n"
        'test "$*" = "thread start --help" || exit 1\n'
        'test -z "$UNRELATED_SETTING" || exit 1\n'
        'test -n "$T3CODE_HOME" || exit 1\n'
        'cat "$T3CODE_HOME/supported"\n'
    )
    executable.chmod(0o700)
    profile = replace(
        router.resolve_profile("t3code"),
        cli_bin=str(executable),
        model="gpt-6.3-astra",
        provider="codex",
    )
    monkeypatch.setenv("UNRELATED_SETTING", "not-needed")
    for name, help_text, ready in [
        ("one", "--provider --model --json", True),
        ("two", "--provider --model", False),
    ]:
        runtime = tmp_path / name
        runtime.mkdir()
        (runtime / "supported").write_text(help_text)
        monkeypatch.setenv("T3CODE_HOME", str(runtime))
        assert (
            router.check_profile_readiness(profile, budget_policy="soft")["ready"]
            is ready
        )
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "one"))
    limited = replace(profile, passthrough_env=())
    assert not router.check_profile_readiness(limited, budget_policy="soft")["ready"]


@pytest.mark.parametrize("state", ["interrupted", "cancelled", "stopped"])
def test_stop_preserves_partial_edit_for_operator_review(
    repo, tmp_path, monkeypatch, state
):
    """Exercise the native Stop terminal shape observed in T3 0.1.16."""
    store, goal, att, profiles, tree = _t3(repo, tmp_path)
    (tree / "score").write_text("40")
    resume = router.resume_t3
    calls = []

    def interrupted(argv, **kwargs):
        assert not calls, "an interrupted run must not be polled again"
        calls.append(argv[1:])
        data = {
            "thread": {
                "threadId": "original",
                "projectId": "bound",
                "providerInstanceId": "codex",
                "model": "gpt-5.4",
                "latestRunId": "initial",
                "activeRunId": None,
                "status": state,
            },
            "messages": [{"runId": "initial", "role": "assistant", "text": "partial"}],
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(data))

    monkeypatch.setattr(
        router, "resume_t3", lambda *a, **kw: resume(*a, runner=interrupted, **kw)
    )
    assert external.recover_thread(store, goal, att, profiles)
    assert calls == [["thread", "show", "original", "--json"]]
    gid = goal["goal_id"]
    assert store.get_goal(gid)["phase"] == "needs_human"
    assert store.get_attempt(att["attempt_id"])["rejection_reason"] == "thread_" + state
    assert not store.list_checkpoints(gid)
    assert (tree / "score").read_text() == "40"
    assert len(store.list_approvals(gid, status="pending")) == 1
    snapshot = store.get_budget_snapshot(gid)
    assert snapshot.total_committed_usd == 0.5 and snapshot.total_reserved_usd == 0


def test_no_dispatch_when_server_offline_but_local_projects_are_writable(tmp_path):
    """Metadata operations can succeed locally even if no server accepts threads."""
    gen = replace(
        router.resolve_profile("t3code"), model="gpt-6.3-astra", provider="codex"
    )
    tree = tmp_path / "tree"
    tree.mkdir()
    intent = tmp_path / "intent.json"
    calls = []

    def offline(argv, **kwargs):
        calls.append(argv[1:])
        if argv[1:3] == ["project", "add"]:
            return SimpleNamespace(
                returncode=0, stdout=f"Added project trial (bound) at {tree.resolve()}."
            )
        assert argv[1:] == ["thread", "list", "--project", "trial", "--json"]
        return SimpleNamespace(returncode=1, stdout="")

    result = router.dispatch_profile(
        gen,
        prompt="edit",
        cwd=tree,
        runner=offline,
        attempt_id="trial",
        session_path=intent,
        max_budget_usd=0.5,
    )
    assert len(calls) == 2
    assert not result.dispatched and not result.uncertain and not result.ok
    assert result.error == "thread_service_unavailable" and result.actual_usd == 0
    assert not intent.exists()


@pytest.mark.parametrize("status", ["failed", "error"])
def test_unsuccessful_thread_cannot_promote_its_own_commit(repo, tmp_path, status):
    """A partial Git commit is not a successful T3 response, even if it passes tests."""
    store, goal, _ = _setup(repo, tmp_path, gen="t3code")
    profiles = router.load_profiles()
    profiles["t3code"] = replace(profiles["t3code"], model="gpt-5.4", provider="codex")

    def worker(profile, *, cwd, **kwargs):
        (cwd / "score").write_text("40")
        git(cwd, "commit", "-am", "partial")
        return router.ExecutionResult(
            False,
            "",
            1,
            profile.name,
            profile.model,
            actual_usd=None,
            error="thread_" + status,
            usage_source="reserved",
        )

    gid = goal["goal_id"]
    outcome = daemon.run_tick(
        store,
        gid,
        profiles=profiles,
        dispatch_fn=worker,
        replan_fn=None,
        worktree_base=tmp_path / "trees",
    )
    assert outcome["action"] == "worker_failed", outcome
    assert not store.list_checkpoints(gid)
    assert git(repo, "rev-parse", goal["goal_branch"]) == goal["base_sha"]
    assert store.get_budget_snapshot(gid).total_reserved_usd == 0
    assert store.get_budget_snapshot(gid).total_committed_usd == 0.5


@pytest.mark.parametrize("recover_first", [True, False])
@pytest.mark.parametrize("state", ["interrupted", "cancelled", "stopped"])
def test_stop_keeps_worktree_regardless_of_who_records_it(
    repo, tmp_path, monkeypatch, state, recover_first
):
    store, goal, _ = _setup(repo, tmp_path, gen="t3code")
    profiles = router.load_profiles()
    profiles["t3code"] = replace(profiles["t3code"], model="gpt-5.4", provider="codex")
    gid = goal["goal_id"]
    partial = []

    def worker(profile, *, cwd, attempt_id, session_path, **kwargs):
        partial.append(cwd / "score")
        partial[0].write_text("40")
        result = router.ExecutionResult(
            False,
            "",
            1,
            profile.name,
            profile.model,
            error="thread_" + state,
            uncertain=True,
            actual_usd=None,
        )
        if recover_first:
            # A second daemon can acquire the thread lock after polling has
            # returned but before the original owner records its result.
            session_path.parent.mkdir(parents=True, exist_ok=True)
            session_path.write_text("{}")
            monkeypatch.setattr(router, "resume_t3", lambda *a, **kw: result)
            other = KapiStore(store.db_path)
            assert external.recover_thread(
                other, other.get_goal(gid), other.get_attempt(attempt_id), profiles
            )
        return result

    outcome = daemon.run_tick(
        store,
        gid,
        profiles=profiles,
        dispatch_fn=worker,
        replan_fn=None,
        worktree_base=tmp_path / "trees",
    )
    assert outcome["action"] == "needs_human"
    assert partial[0].read_text() == "40"
    attempt = store.get_attempt(outcome["attempt_id"])
    assert attempt["status"] == "failed"
    assert attempt["rejection_reason"] == "thread_" + state
    assert len(store.list_approvals(gid, status="pending")) == 1
    assert not store.list_checkpoints(gid)
    budget = store.get_budget_snapshot(gid)
    assert (budget.total_committed_usd, budget.total_reserved_usd) == (0.5, 0)
