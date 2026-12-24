"""Tests for Kapi v1.3.0 Slice 5 — Host-Native Subagent / Swarm Driver (`kapi task checkout/submit/abort`)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kapi.v3 import daemon as _daemon
from kapi.v3 import host_driver as _hd
from kapi.v3 import oracle as _oracle
from kapi.v3.router import ModelProfile
from kapi.v3.store import ConflictError, KapiStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")
    (repo / "oracle.py").write_text(
        "import json, os, pathlib\n"
        "from src import a, b\n"
        "ok = (a.A >= 1 and b.B >= 1)\n"
        "pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps({'passed': ok, 'metric': float(a.A + b.B)}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def _profiles() -> dict[str, ModelProfile]:
    return {
        "agy": ModelProfile(
            name="agy",
            vendor="google",
            adapter="cli",
            tier="premium",
            model="gemini-4-neon-high",
            input_usd_per_1m=0.0,
            output_usd_per_1m=0.0,
            cli_bin="agy",
            cli_args=("--mode", "auto", "--sandbox", "--output-format", "json", "--print"),
            reservation_usd=0.5,
        ),
        "codex": ModelProfile(
            name="codex",
            vendor="openai",
            adapter="cli",
            tier="premium",
            model="gpt-6.3-astra",
            input_usd_per_1m=2.5,
            output_usd_per_1m=10.0,
            cli_bin="codex",
            cli_args=("exec", "--json", "--sandbox", "workspace-write", "-"),
            reservation_usd=0.36,
        ),
    }


def test_host_native_parallel_subagent_checkout_merge_queue_and_zero_trust_guards(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    store = KapiStore(tmp_path / "v3_hd.db")
    goal = store.create_goal(
        title="Host-Native Swarm Parallel Goal",
        objective="Update a.py and b.py via native subagents",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["oracle.py"]),
        total_budget_usd=30.0,
        daily_budget_usd=15.0,
        generator_profile="agy",
        verifier_profile="codex",
        budget_policy="soft",
        max_concurrency=2,
    )
    gid = goal["goal_id"]
    t_a = store.add_task(gid, subject="Update A", description="Set A=2", write_scopes=["src/a.py"])
    t_b = store.add_task(gid, subject="Update B", description="Set B=3", write_scopes=["src/b.py"])
    t_overlap = store.add_task(gid, subject="Overlap A", description="Touch A again", write_scopes=["src/a.py"])

    # 1. list_ready_tasks selects BOTH disjoint tasks for parallel subagent fan-out (excluding overlapping t_overlap)
    nxt = _hd.list_ready_tasks(store, gid)
    sel_ids = [t["task_id"] for t in nxt["selectable_tasks"]]
    assert set(sel_ids) == {t_a["task_id"], t_b["task_id"]}

    # 2. Checkout BOTH tasks concurrently into isolated worktrees + scratch dirs
    co_a = _hd.checkout_task(store, gid, task_id=t_a["task_id"], caller_host="agy", profiles=_profiles(), worktree_base=tmp_path / "wts")
    co_b = _hd.checkout_task(store, gid, task_id=t_b["task_id"], caller_host="agy", profiles=_profiles(), worktree_base=tmp_path / "wts")
    assert Path(co_a["worktree_path"]).is_dir() and Path(co_b["worktree_path"]).is_dir()
    assert Path(co_a["scratch_dir"]).is_dir() and Path(co_b["scratch_dir"]).is_dir()
    assert "kapi task submit" in co_a["submit_command"]

    # Overlapping task CANNOT be checked out while t_a is inflight
    with pytest.raises(ConflictError):
        _hd.checkout_task(store, gid, task_id=t_overlap["task_id"], caller_host="agy", profiles=_profiles(), worktree_base=tmp_path / "wts")

    # 3. Native subagent A edits src/a.py + leaves a scratch probe; subagent B edits src/b.py
    (Path(co_a["worktree_path"]) / "src" / "a.py").write_text("A = 2\n", encoding="utf-8")
    (Path(co_a["scratch_dir"]) / "probe.py").write_text("print('scratch')\n", encoding="utf-8")
    (Path(co_b["worktree_path"]) / "src" / "b.py").write_text("B = 3\n", encoding="utf-8")

    # Heartbeat renews lease cleanly
    hb = _hd.heartbeat_attempt(store, gid, co_a["attempt_id"], co_a["lease_token"])
    assert hb["ok"] is True and hb["renewed"] is True

    # Wrong lease token on submit MUST fail closed
    with pytest.raises(ConflictError):
        _hd.submit_attempt(store, gid, co_a["attempt_id"], "wrong-token", profiles=_profiles())

    # 4. Submit A -> scratch destroyed before Oracle, promoted onto goal_branch
    sub_a = _hd.submit_attempt(store, gid, co_a["attempt_id"], co_a["lease_token"], profiles=_profiles())
    assert sub_a["ok"] is True and sub_a["action"] == "promoted", sub_a
    assert not Path(co_a["scratch_dir"]).exists()

    # 5. Submit B -> automatically rebased over A via merge_queue_v3, re-verified by Oracle, and promoted!
    sub_b = _hd.submit_attempt(store, gid, co_b["attempt_id"], co_b["lease_token"], profiles=_profiles())
    assert sub_b["ok"] is True and sub_b["action"] == "promoted", sub_b
    assert not Path(co_b["scratch_dir"]).exists()

    # Verify BOTH A=2 AND B=3 exist together on goal_branch!
    a_content = _git(repo, "show", f"{goal['goal_branch']}:src/a.py")
    b_content = _git(repo, "show", f"{goal['goal_branch']}:src/b.py")
    assert "A = 2" in a_content and "B = 3" in b_content

    # 6. Zero-Trust guard: subagent violating write_scopes or touching oracle.py is REJECTED (never promoted!)
    co_bad = _hd.checkout_task(store, gid, task_id=t_overlap["task_id"], caller_host="codex", profiles=_profiles(), worktree_base=tmp_path / "wts")
    (Path(co_bad["worktree_path"]) / "src" / "b.py").write_text("B = 999\n", encoding="utf-8")
    sub_bad = _hd.submit_attempt(store, gid, co_bad["attempt_id"], co_bad["lease_token"], profiles=_profiles())
    assert sub_bad["ok"] is False
    assert "write_scope" in str(sub_bad.get("rejection_reason") or "").lower() or "forbidden" in str(sub_bad.get("rejection_reason") or "").lower()
    assert not Path(co_bad["scratch_dir"]).exists()

    # 7. Abort cleanly destroys scratch & worktree
    co_ab = _hd.checkout_task(store, gid, task_id=t_overlap["task_id"], caller_host="codex", profiles=_profiles(), worktree_base=tmp_path / "wts")
    ab = _hd.abort_attempt(store, gid, co_ab["attempt_id"], co_ab["lease_token"], reason="user_cancelled")
    assert ab["ok"] is True and ab["action"] == "aborted"
    assert not Path(co_ab["scratch_dir"]).exists()
    assert not Path(co_ab["worktree_path"]).exists()

    # 8. P1-2 & P1-3 & P1-4 regressions:
    # (a) Missing DB-dir scratch sidecar fails closed (never fail-open!)
    co_sc = _hd.checkout_task(store, gid, task_id=t_overlap["task_id"], caller_host="agy", profiles=_profiles(), worktree_base=tmp_path / "wts")
    sc_file = _hd._scratch_sidecar_path(store.db_path, co_sc["attempt_id"])
    assert sc_file.is_file()
    sc_file.unlink()
    sub_sc = _hd.submit_attempt(store, gid, co_sc["attempt_id"], co_sc["lease_token"], profiles=_profiles())
    assert sub_sc["ok"] is False and sub_sc["rejection_reason"] == "scratch_cleanup_failed"
    _daemon._destroy_scratch_dir(Path(co_sc["scratch_dir"]))

    # (b) budget_policy='hard' rejects host_native checkout
    goal_hard = store.create_goal(
        title="Hard budget goal",
        objective="Should reject host_native",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["oracle.py"]),
        generator_profile="agy",
        verifier_profile="codex",
        budget_policy="hard",
    )
    store.add_task(goal_hard["goal_id"], subject="T1", description="d")
    with pytest.raises(ValueError, match="budget-policy"):
        _hd.checkout_task(store, goal_hard["goal_id"], profiles=_profiles(), worktree_base=tmp_path / "wts")

    # (c) Expired host_native attempt cleans up tracked scratch during reconcile_goal
    t_exp = store.add_task(gid, subject="Expire me", description="d", write_scopes=["src/a.py"])
    co_exp = _hd.checkout_task(store, gid, task_id=t_exp["task_id"], caller_host="agy", profiles=_profiles(), worktree_base=tmp_path / "wts")
    assert Path(co_exp["scratch_dir"]).is_dir()
    _daemon.reconcile_goal(store, gid, now_ts=10**11, profiles=_profiles())
    assert not Path(co_exp["scratch_dir"]).exists()
