"""A deferred seal can recover only the exact Git tree observed under its lease."""

import json
import subprocess
import time
from pathlib import Path

import pytest

from kapi.v3 import daemon
from kapi.v3.router import ExecutionResult
from kapi.v3.store import KapiStore
from test_v3_daemon_and_cli import _git, _init_git_repo


def _interrupt(tmp_path, monkeypatch, *, real_lock=False):
    repo = _init_git_repo(tmp_path)
    _git(repo, "config", "core.fileMode", "true")
    store = KapiStore(tmp_path / "state.db")
    goal = store.create_goal(
        title="Labels",
        objective="Improve score",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="qwen",
    )
    gid = goal["goal_id"]
    store.add_task(gid, subject="Raise score", description="Raise score")

    def edit(profile, *, cwd, **kwargs):
        (cwd / "score.txt").write_text("63\n")
        (cwd / "new.txt").write_text("new\n")
        (cwd / "link").symlink_to("new.txt")
        if real_lock:
            (cwd / _git(cwd, "rev-parse", "--git-path", "index.lock")).touch()
        return ExecutionResult(
            True, "done", 0, profile.name, profile.model, actual_usd=0.02
        )

    original = daemon._git_hermetic_worktree

    def busy(args, *a, **kw):
        if "commit" in args:
            return subprocess.CompletedProcess(args, 128, "", "index.lock")
        return original(args, *a, **kw)

    with monkeypatch.context() as patch:
        if not real_lock:
            patch.setattr(daemon, "_git_hermetic_worktree", busy)
        outcome = daemon.run_tick(
            store, gid, dispatch_fn=edit, worktree_base=tmp_path / "worktrees"
        )
        assert outcome["action"] == "git_lookup_retry"
    att = store.get_attempt(outcome["attempt_id"])
    tree = Path(att["worktree_path"])
    if real_lock:
        (tree / _git(tree, "rev-parse", "--git-path", "index.lock")).unlink()
    proof = json.loads(att["seal_json"])["snapshot"]
    assert proof["tree"] and proof["head"] == att["base_commit"]
    monkeypatch.setattr(time, "time", lambda: att["lease_expires_at"] + 10)
    return KapiStore(store.db_path), goal, att, tree, proof


@pytest.mark.parametrize("real_lock", [False, True])
def test_unchanged_tree_survives_restart_and_expiry(tmp_path, monkeypatch, real_lock):
    store, goal, att, tree, proof = _interrupt(
        tmp_path, monkeypatch, real_lock=real_lock
    )
    result = daemon.reconcile_goal(store, goal["goal_id"])
    assert any(a["reconciled"] == "seal_recovered" for a in result["actions"])
    committed = store.get_attempt(att["attempt_id"])
    assert committed["status"] == "verified"
    sha = committed["candidate_commit"]
    assert _git(Path(goal["repo_root"]), "rev-parse", sha + "^{tree}") == proof["tree"]
    assert store.get_budget_snapshot(goal["goal_id"]).total_used_usd == 0.02


@pytest.mark.parametrize(
    "change",
    ["mode", "content", "link", "new", "delete", "old_digest", "during_commit"],
)
def test_expired_edits_cannot_change_sealed_git_tree(tmp_path, monkeypatch, change):
    store, goal, att, tree, proof = _interrupt(tmp_path, monkeypatch)
    gid, aid = goal["goal_id"], att["attempt_id"]
    score = tree / "score.txt"
    if change == "mode":
        score.chmod(0o755)
    elif change == "content":
        score.write_text("90\n")
    elif change == "link":
        (tree / "link").unlink()
        (tree / "link").symlink_to("score.txt")
    elif change == "new":
        (tree / "late.txt").write_text("late")
    elif change == "delete":
        (tree / "new.txt").unlink()
    elif change == "old_digest":
        with store._tx() as conn:
            conn.execute(
                "UPDATE attempts SET seal_json=? WHERE attempt_id=?",
                (json.dumps({"digest": "a" * 64}), aid),
            )
    else:
        original = daemon._seal_uncommitted_worktree_candidate

        def change_between_check_and_commit(*a, **kw):
            score.chmod(0o755)
            return original(*a, **kw)

        monkeypatch.setattr(
            daemon,
            "_seal_uncommitted_worktree_candidate",
            change_between_check_and_commit,
        )
    result = daemon.reconcile_goal(store, gid)
    assert any(
        a["reconciled"] == "seal_snapshot_unconfirmed" for a in result["actions"]
    )
    daemon.reconcile_goal(store, gid)
    assert store.get_attempt(aid)["status"] == "failed"
    assert store.get_goal(gid)["phase"] == "needs_human"
    assert (
        _git(Path(goal["repo_root"]), "rev-parse", goal["goal_branch"])
        == att["base_commit"]
    )
    assert not store.list_checkpoints(gid)
    assert len(store.list_approvals(gid, status="pending")) == 1
    budget = store.get_budget_snapshot(gid)
    assert budget.total_used_usd == 0.02 and budget.total_reserved_usd == 0
