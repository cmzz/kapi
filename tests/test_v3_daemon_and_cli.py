"""Crash-recovery (3 fault points), E2E daemon Hill-Climbing, Zero-Token Waiter & CLI tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from kapi import __version__
from kapi.cli import main as cli_main
from kapi.v3 import daemon as _daemon
from kapi.v3 import digest as _digest
from kapi.v3 import oracle as _oracle
from kapi.v3.router import ExecutionResult
from kapi.v3.store import KapiStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "score.txt").write_text("10.0\n", encoding="utf-8")
    (repo / "oracle.py").write_text(
        "import json, os, pathlib\n"
        "val = float(pathlib.Path('score.txt').read_text().strip())\n"
        "pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps({'passed': True, 'metric': val}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_crash_recovery_all_three_fault_points(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    store = KapiStore(tmp_path / "v3.db")
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle.py"])
    goal = store.create_goal(
        title="Hill climb score",
        objective="Raise score.txt",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=hashes,
        target_metric=50.0,
        total_budget_usd=20.0,
        daily_budget_usd=10.0,
        generator_profile="deepseek",
        verifier_profile="codex",
    )
    gid = goal["goal_id"]
    _daemon._ensure_goal_branch(repo, "main", goal["goal_branch"])

    # --- Fault Point 1: Crash after dispatch (expired lease, no commit) ---
    t1 = store.add_task(gid, subject="T1", description="try 1")
    a1 = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="deepseek", model="deepseek-chat",
        estimated_max_usd=1.0, lease_ttl_sec=1.0,
    )
    rec1 = _daemon.reconcile_goal(store, gid, now_ts=a1["lease_expires_at"] + 10.0)
    assert any(x["reconciled"] == "fault_point_1_lease_reclaimed" for x in rec1["actions"])
    assert store.get_attempt(a1["attempt_id"])["status"] == "timed_out"
    assert store.get_task(t1["task_id"])["status"] == "pending"
    assert store.get_budget_snapshot(gid).total_used_usd == 0.0  # reservation released!

    # --- Fault Point 2: Crash AFTER worker git commit, BEFORE receipt recorded ---
    a2 = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="deepseek", model="deepseek-chat",
        estimated_max_usd=0.5, lease_ttl_sec=600.0,
    )
    wt, abranch, base_sha = _daemon._create_attempt_worktree(
        repo, gid, a2["attempt_id"], goal["goal_branch"], worktree_base=tmp_path / "wts"
    )
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET worktree_path=?, attempt_branch=?, base_commit=? WHERE attempt_id=?",
            (str(wt), abranch, base_sha, a2["attempt_id"]),
        )
    # Worker makes a real git commit and then daemon crashes before recording receipt
    (wt / "score.txt").write_text("25.0\n", encoding="utf-8")
    _git(wt, "add", "score.txt")
    _git(wt, "commit", "-m", "improve to 25")

    # Active (non-expired) lease must NOT be stolen by reconcile_goal
    rec2_early = _daemon.reconcile_goal(store, gid, now_ts=a2["lease_expires_at"] - 10.0)
    assert rec2_early["actions"] == []

    # Once lease expires, Fault Point 2 recovers the commit idempotently & verifies on clean checkout
    rec2 = _daemon.reconcile_goal(store, gid, now_ts=a2["lease_expires_at"] + 10.0)
    assert any(x["reconciled"] == "fault_point_2_recovered_commit" for x in rec2["actions"])
    assert store.get_goal(gid)["best_metric"] == 25.0
    assert store.get_task(t1["task_id"])["status"] == "verified"

    # --- Fault Point 3: Crash AFTER Oracle receipt persisted, BEFORE promotion ---
    t2 = store.add_task(gid, subject="T2", description="try 2")
    a3 = store.reserve_attempt(
        goal_id=gid, task_id=t2["task_id"], provider="deepseek", model="deepseek-chat",
        estimated_max_usd=0.5, lease_ttl_sec=600.0,
    )
    wt3, abranch3, base_sha3 = _daemon._create_attempt_worktree(
        repo, gid, a3["attempt_id"], goal["goal_branch"], worktree_base=tmp_path / "wts"
    )
    (wt3 / "score.txt").write_text("40.0\n", encoding="utf-8")
    _git(wt3, "add", "score.txt")
    _git(wt3, "commit", "-m", "improve to 40")
    cand_sha3 = _git(wt3, "rev-parse", "HEAD")
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET worktree_path=?, attempt_branch=?, base_commit=? WHERE attempt_id=?",
            (str(wt3), abranch3, base_sha3, a3["attempt_id"]),
        )
    store.record_attempt_committed(
        attempt_id=a3["attempt_id"],
        lease_token=a3["lease_token"],
        candidate_commit=cand_sha3,
        artifact_hash="h3",
        actual_usd=0.1,
    )
    store.record_oracle_receipt(
        attempt_id=a3["attempt_id"],
        receipt={"passed": True, "metric_value": 40.0, "oracle_version": "1"},
    )
    oracle_called = {"n": 0}

    def fail_if_called(**kwargs):
        oracle_called["n"] += 1
        raise AssertionError("Oracle must NOT be re-run on Fault Point 3")

    rec3 = _daemon.reconcile_goal(store, gid, oracle_runner=fail_if_called)
    assert oracle_called["n"] == 0
    assert any(x["reconciled"] == "fault_point_3_finalized" for x in rec3["actions"])
    assert store.get_goal(gid)["best_metric"] == 40.0
    assert _git(repo, "rev-parse", goal["goal_branch"]) == cand_sha3


def test_daemon_hill_climbing_and_main_branch_untouched(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    main_head_before = _git(repo, "rev-parse", "main")
    store = KapiStore(tmp_path / "v3.db")
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle.py"])
    goal = store.create_goal(
        title="Auto climb",
        objective="Reach 50",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=hashes,
        target_metric=50.0,
        total_budget_usd=20.0,
        daily_budget_usd=10.0,
        generator_profile="deepseek",
        verifier_profile="codex",
    )
    gid = goal["goal_id"]
    store.add_task(gid, subject="Step 1", description="Raise score to 30", priority=1)
    store.add_task(gid, subject="Step 2", description="Bad attempt (20)", priority=2, max_retries=1)
    store.add_task(gid, subject="Step 3", description="Reach 55", priority=3)

    scores = iter([30.0, 20.0, 55.0])

    def fake_dispatch(profile, *, prompt, cwd, **kwargs):
        val = next(scores)
        (cwd / "score.txt").write_text(f"{val}\n", encoding="utf-8")
        _git(cwd, "add", "score.txt")
        _git(cwd, "commit", "-m", f"set score {val}")
        return ExecutionResult(
            ok=True, output="ok", exit_code=0, provider=profile.name, model=profile.model, actual_usd=0.02
        )

    ticks = _daemon.run_daemon(store, goal_id=gid, max_ticks=3, dispatch_fn=fake_dispatch)
    assert [t["action"] for t in ticks] == ["promoted", "rejected", "promoted"]
    g_final = store.get_goal(gid)
    assert g_final["phase"] == "verified"
    assert g_final["best_metric"] == 55.0
    # Falsified route recorded for the 20.0 regression!
    assert len(store.list_evidence(gid, kind="falsified_route")) == 1
    # Main branch is NEVER touched without human sign-off!
    assert _git(repo, "rev-parse", "main") == main_head_before


def test_zero_token_waiter() -> None:
    calls = {"n": 0}

    def cond() -> bool:
        calls["n"] += 1
        return calls["n"] >= 3

    assert _daemon.wait_until(cond, timeout_sec=10.0, poll_interval_sec=0.01, sleep_fn=lambda _: None) is True
    assert calls["n"] == 3


def test_cli_v3_and_dashboard_render(tmp_path: Path, capsys) -> None:
    db = tmp_path / "cli-v3.db"
    repo = _init_git_repo(tmp_path)

    cli_main(["router", "list"])
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert any(p["name"] == "deepseek" for p in out["profiles"])

    cli_main(
        [
            "goal",
            "--db",
            str(db),
            "create",
            "--title",
            "CLI Goal",
            "--objective",
            "Test CLI",
            "--repo",
            str(repo),
            "--oracle-cmd",
            "python3 oracle.py",
            "--generator",
            "qwen",
            "--verifier",
            "codex",
        ]
    )
    created = json.loads(capsys.readouterr().out)
    assert created["ok"] is True
    gid = created["goal"]["goal_id"]

    cli_main(["goal", "--db", str(db), "digest", "--goal-id", gid, "--format", "markdown"])
    md = capsys.readouterr().out
    assert f"Kapi {__version__} Executive Digest" in md

    html_page = _digest.render_dashboard_html(KapiStore(db), gid)
    assert f"Kapi {__version__} · Mission Control" in html_page
    assert "CLI Goal" in html_page
    empty = _digest.render_dashboard_html(KapiStore(tmp_path / "empty.sqlite"))
    assert f"Kapi {__version__} · Mission Control" in empty

    # Dashboard must reject non-loopback host binding
    import pytest

    with pytest.raises(ValueError, match="loopback"):
        _digest.make_dashboard_server(KapiStore(db), host="0.0.0.0", port=0)

    # Oracle verify failure must exit non-zero
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["oracle", "verify", "--worktree", str(repo), "--oracle-cmd", "python3 -c 'import sys; sys.exit(1)'"])
    assert exc_info.value.code == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_cli_default_db_consistent_without_db_flag(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = _init_git_repo(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(repo)

    cli_main(
        [
            "goal",
            "create",
            "--title",
            "Default DB Goal",
            "--objective",
            "Verify unified DB path",
            "--oracle-cmd",
            "python3 oracle.py",
            "--generator",
            "deepseek",
            "--verifier",
            "codex",
        ]
    )
    gid = json.loads(capsys.readouterr().out)["goal"]["goal_id"]

    # Subsequent commands without --db must find the exact same goal!
    cli_main(["goal", "add-task", "--goal-id", gid, "--subject", "T1", "--description", "Do work"])
    assert json.loads(capsys.readouterr().out)["ok"] is True

    cli_main(["ledger", "show", "--goal-id", gid])
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_daemon_intermediate_refactor_chain_and_autonomous_replan(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    store = KapiStore(tmp_path / "replan.db")
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle.py"])
    goal = store.create_goal(
        title="Refactor + Autonomous Replan",
        objective="Reach 50 via refactor then replanned optimization",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=hashes,
        target_metric=50.0,
        total_budget_usd=20.0,
        daily_budget_usd=10.0,
        max_no_progress_rounds=5,
        generator_profile="deepseek",
        verifier_profile="codex",
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="Step 1: baseline 30", description="Raise score to 30", priority=1)
    store.add_task(gid, subject="Step 2: refactor", description="Add helper.py at score 30", depends_on=[t1["task_id"]], priority=2)

    step = {"i": 0}

    def fake_dispatch(profile, *, prompt, cwd, **kwargs):
        if "Autonomous Replanner" in prompt:
            # Must run in an isolated scratch dir, NEVER in goal["repo_root"]!
            assert Path(cwd).resolve() != repo.resolve()
            return ExecutionResult(
                ok=True,
                output=json.dumps(
                    {"tasks": [{"subject": "Step 3: replanned optimize", "description": "Use helper.py to reach 55", "kind": "code", "priority": 10}]}
                ),
                exit_code=0,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.02,
            )
        step["i"] += 1
        if step["i"] == 1:
            (cwd / "score.txt").write_text("30.0\n", encoding="utf-8")
            _git(cwd, "add", "score.txt")
            _git(cwd, "commit", "-m", "baseline 30")
        elif step["i"] == 2:
            # Refactor task: keeps score=30.0, adds helper.py
            (cwd / "helper.py").write_text("BONUS = 25.0\n", encoding="utf-8")
            _git(cwd, "add", "helper.py")
            _git(cwd, "commit", "-m", "add helper.py refactor")
        elif step["i"] == 3:
            # Must see helper.py from Step 2 on goal_branch!
            assert (cwd / "helper.py").exists(), "downstream worktree must inherit verified refactor commit"
            (cwd / "score.txt").write_text("55.0\n", encoding="utf-8")
            _git(cwd, "add", "score.txt")
            _git(cwd, "commit", "-m", "optimize to 55 using helper")
            # Simulate post-commit tool-loop failure (e.g. max_tool_turns or timeout after git commit):
            # daemon MUST still verify and promote the commit!
            return ExecutionResult(
                ok=False,
                output="",
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.02,
                error="exceeded max_tool_turns=12",
            )
        return ExecutionResult(
            ok=True, output="ok", exit_code=0, provider=profile.name, model=profile.model, actual_usd=0.02
        )

    ticks = _daemon.run_daemon(store, goal_id=gid, max_ticks=6, dispatch_fn=fake_dispatch)
    assert [t["action"] for t in ticks[:4]] == ["promoted", "verified", "replanned", "promoted"]
    g_final = store.get_goal(gid)
    assert g_final["phase"] == "verified"
    assert g_final["best_metric"] == 55.0
    # Replanner spend was accounted for in budget_ledger!
    assert store.get_budget_snapshot(gid).total_committed_usd == 0.02 * 4


def test_cli_verifier_alias_and_approval_recovery_flags(tmp_path: Path, capsys) -> None:
    db = tmp_path / "cli-alias.db"
    repo = _init_git_repo(tmp_path)

    # 1. kapi goal create --verifier-cmd (alias for --oracle-cmd)
    cli_main(
        [
            "goal",
            "--db",
            str(db),
            "create",
            "--title",
            "Verifier Alias Goal",
            "--objective",
            "Test --verifier-cmd",
            "--repo",
            str(repo),
            "--verifier-cmd",
            "python3 oracle.py",
            "--generator",
            "deepseek",
            "--verifier",
            "codex",
        ]
    )
    created = json.loads(capsys.readouterr().out)
    assert created["ok"] is True
    gid = created["goal"]["goal_id"]

    # 2. kapi verifier verify --verifier-cmd (alias for kapi oracle verify)
    cli_main(["verifier", "verify", "--worktree", str(repo), "--verifier-cmd", "python3 oracle.py"])
    ver_out = json.loads(capsys.readouterr().out)
    assert ver_out["ok"] is True
    assert ver_out["receipt"]["metric_value"] == 10.0

    # 3. kapi goal approve --add-rounds --retry-failed
    store = KapiStore(db)
    t1 = store.add_task(gid, subject="T1", description="d", max_retries=1)
    a1 = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.1
    )
    store.record_attempt_committed(
        attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="c1", artifact_hash="h1", actual_usd=0.01
    )
    store.finalize_attempt_verification(
        attempt_id=a1["attempt_id"], passed=False, metric_value=None, oracle_version="1", receipt={"passed": False}
    )
    _, apr = store.pause_with_approval(
        goal_id=gid,
        expected_revision=store.get_goal(gid)["revision"],
        phase="needs_human",
        blocked_code="tasks_exhausted",
        blocked_message="failed",
        approval_kind="blocked_escalation",
        approval_title="Need human",
    )
    cli_main(
        [
            "goal",
            "--db",
            str(db),
            "approve",
            "--approval-id",
            apr["approval_id"],
            "--decision",
            "approved",
            "--resume-goal",
            "--add-rounds",
            "10",
            "--retry-failed",
        ]
    )
    apr_out = json.loads(capsys.readouterr().out)
    assert apr_out["ok"] is True
    assert store.get_goal(gid)["max_rounds"] == 110
    assert store.get_task(t1["task_id"])["status"] == "pending"


def test_wrapped_dispatch_preserves_stricter_limits_and_uncapped_paid_cli_escalates(tmp_path: Path) -> None:
    """Wrapped/cyclic/NaN limits are enforced; uncapped paid CLI escalates; per-attempt overruns are rejected."""
    import functools
    from kapi.v3.daemon import _dispatch_accepts_kw, _extract_bound_kw
    from kapi.v3.router import dispatch_profile

    inner = functools.partial(dispatch_profile, max_budget_usd=0.0, timeout_sec=10)

    @functools.wraps(inner)
    def wrapped(*args, **kwargs):
        return inner(*args, **kwargs)

    assert _extract_bound_kw(wrapped, "max_budget_usd") == 0.0
    assert _extract_bound_kw(wrapped, "timeout_sec") == 10.0

    # Cyclic __wrapped__ fails closed; decorated outer-only wrapper (profile, prompt, cwd) fails closed
    def cyclic(*args, **kwargs):
        return inner(*args, **kwargs)

    cyclic.__wrapped__ = cyclic  # type: ignore[attr-defined]
    assert _daemon._has_wrapped_cycle(cyclic) is True
    assert _dispatch_accepts_kw(cyclic, "max_budget_usd") is False

    @functools.wraps(dispatch_profile)
    def bad_decorated(profile, prompt, cwd):
        return dispatch_profile(profile, prompt=prompt, cwd=cwd)

    assert _dispatch_accepts_kw(bad_decorated, "max_budget_usd") is False

    @functools.wraps(bad_decorated)
    def nested_bad(*args, **kwargs):
        return bad_decorated(*args, **kwargs)

    assert _dispatch_accepts_kw(nested_bad, "max_budget_usd") is False

    # Non-finite bound must be ignored rather than disabling caps
    nan_partial = functools.partial(dispatch_profile, max_budget_usd=float("nan"))
    assert _extract_bound_kw(nan_partial, "max_budget_usd") is None

    repo = _init_git_repo(tmp_path)
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        title="Uncapped CLI worker guard",
        objective="Should escalate instead of running uncapped paid CLI",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="codex",
        verifier_profile="deepseek",
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    store.add_task(goal["goal_id"], subject="Work", description="Do work")
    dispatched = {"count": 0}

    def fake_dispatch(profile, prompt, cwd, **kwargs):
        dispatched["count"] += 1
        return ExecutionResult(ok=True, output="ok", exit_code=0, provider=profile.name, model=profile.model)

    tick = _daemon.run_tick(store, goal["goal_id"], dispatch_fn=fake_dispatch, use_worktree=False)
    assert tick["action"] == "needs_human"
    assert tick["reason"] == "unsupported_hard_budget_worker"
    assert dispatched["count"] == 0
    assert store.get_goal(goal["goal_id"])["phase"] == "needs_human"

    # Per-attempt overrun reported by an injected dispatcher (even with a real commit & ok=True) MUST fail & pause_budget
    goal2 = store.create_goal(
        title="Per-attempt overrun reject",
        objective="Reject ok=True when actual_usd exceeds effective attempt cap",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="codex",
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    store.add_task(goal2["goal_id"], subject="Overrun", description="Spend too much")

    def overrun_dispatch(profile, prompt, cwd, **kwargs):
        (cwd / "score.txt").write_text("99.0\n", encoding="utf-8")
        _git(cwd, "add", "score.txt")
        _git(cwd, "commit", "-m", "overrun commit")
        return ExecutionResult(
            ok=True, output="done", exit_code=0, provider=profile.name, model=profile.model, actual_usd=0.05
        )

    tick2 = _daemon.run_tick(
        store,
        goal2["goal_id"],
        dispatch_fn=overrun_dispatch,
        use_worktree=False,
    )
    assert tick2["action"] == "worker_failed"
    assert store.get_goal(goal2["goal_id"])["phase"] == "paused_budget"
    assert any(a["kind"] == "budget_increase" for a in store.list_approvals(goal2["goal_id"]))

    # Cyclic __wrapped__ dispatcher MUST fail closed without dispatching
    goal3 = store.create_goal(
        title="Cyclic wrapper fail closed",
        objective="Do not dispatch cyclic wrappers",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="codex",
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    store.add_task(goal3["goal_id"], subject="Cyclic", description="Should fail closed")
    tick3 = _daemon.run_tick(store, goal3["goal_id"], dispatch_fn=cyclic, use_worktree=False)
    assert tick3["action"] == "config_error"
    assert tick3["error"] == "cyclic_dispatch_wrapper"
    # run_daemon must stop cleanly (no busy-loop) on config_error
    daemon_ticks = _daemon.run_daemon(store, goal_id=goal3["goal_id"], max_ticks=5, dispatch_fn=cyclic, use_worktree=False)
    assert len(daemon_ticks) == 1

    # Paid dispatcher that cannot accept max_budget_usd MUST fail closed with config_error
    def no_cap_dispatch(profile, prompt, cwd):
        raise AssertionError("must not invoke paid dispatcher without max_budget_usd")

    tick_nocap = _daemon.run_tick(store, goal3["goal_id"], dispatch_fn=no_cap_dispatch, use_worktree=False)
    assert tick_nocap["action"] == "config_error"
    assert tick_nocap["error"] == "dispatch_missing_max_budget_usd"

    # Decorated built-in replanner MUST still enforce hard-cap eligibility on an active goal
    @functools.wraps(_daemon._autonomous_replan)
    def wrapped_replan(*args, **kwargs):
        return _daemon._autonomous_replan(*args, **kwargs)

    from kapi.v3.router import resolve_profile

    assert wrapped_replan(store, store.get_goal(goal3["goal_id"]), resolve_profile("codex"), "test", dispatch_fn=fake_dispatch) == []
    assert dispatched["count"] == 0

    # Explicit budget_violation=False is authoritative even if reason contains "budget cap exceeded";
    # explicit budget_violation=True pauses even a manually paused goal (both worker & auxiliary).
    goal4 = store.create_goal(
        title="Explicit budget flag authority",
        objective="Check budget_violation flag precedence",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        target_metric=100.0,
        generator_profile="deepseek",
        verifier_profile="codex",
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    t4 = store.add_task(goal4["goal_id"], subject="T4", description="d")
    a4 = store.reserve_attempt(
        goal_id=goal4["goal_id"], task_id=t4["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.04
    )
    store.record_attempt_committed(
        attempt_id=a4["attempt_id"], lease_token=a4["lease_token"], candidate_commit="c4", artifact_hash="h4", actual_usd=0.01
    )
    store.finalize_attempt_verification(
        attempt_id=a4["attempt_id"], passed=True, metric_value=12.0, oracle_version="1", receipt={"passed": True}
    )
    store.fail_attempt(attempt_id=a4["attempt_id"], reason="budget cap exceeded", actual_usd=0.01, budget_violation=False)
    assert store.get_attempt(a4["attempt_id"])["status"] == "verified"
    assert store.get_goal(goal4["goal_id"])["phase"] == "active"

    # Auxiliary replan overrun while manually paused MUST lock into paused_budget with approval
    aux_res = store.reserve_auxiliary_budget(
        goal_id=goal4["goal_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.04, note="autonomous_replan:test"
    )
    store.update_goal_phase(goal4["goal_id"], expected_revision=store.get_goal(goal4["goal_id"])["revision"], phase="paused")
    store.settle_auxiliary_budget(
        goal_id=goal4["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        reserved_usd=0.04,
        reserve_utc_day=aux_res["utc_day"],
        actual_usd=0.05,
        reservation_id=aux_res["reservation_id"],
        budget_violation=True,
    )
    assert store.get_goal(goal4["goal_id"])["phase"] == "paused_budget"
    pending_aprs = [a for a in store.list_approvals(goal4["goal_id"]) if a["status"] == "pending" and a["kind"] == "budget_increase"]
    assert len(pending_aprs) == 1
    # Approve & resume, then replay identical auxiliary settlement -> MUST stay active with zero new approvals
    store.decide_approval(pending_aprs[0]["approval_id"], decision="approved", resume_goal=True, add_total_budget_usd=1.0)
    assert store.get_goal(goal4["goal_id"])["phase"] == "active"
    store.settle_auxiliary_budget(
        goal_id=goal4["goal_id"],
        provider="deepseek",
        model="deepseek-chat",
        reserved_usd=0.04,
        reserve_utc_day=aux_res["utc_day"],
        actual_usd=0.05,
        reservation_id=aux_res["reservation_id"],
        budget_violation=True,
    )
    assert store.get_goal(goal4["goal_id"])["phase"] == "active"
    assert len([a for a in store.list_approvals(goal4["goal_id"]) if a["status"] == "pending"]) == 0


def test_pending_violation_spool_replay_isolation_and_late_tokens(tmp_path: Path) -> None:
    """Durable spool replays worker/auxiliary violations, blocks malformed/cross-goal records, preserves late tokens."""
    repo = _init_git_repo(tmp_path)
    store = KapiStore(tmp_path / "spool.db")
    g_a = store.create_goal(
        title="Goal A",
        objective="Test spool A",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="codex",
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    g_b = store.create_goal(
        title="Goal B",
        objective="Test spool B",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="codex",
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    t_a = store.add_task(g_a["goal_id"], subject="TA", description="d")
    t_b = store.add_task(g_b["goal_id"], subject="TB", description="d")
    a_a = store.reserve_attempt(
        goal_id=g_a["goal_id"], task_id=t_a["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.04
    )
    a_b = store.reserve_attempt(
        goal_id=g_b["goal_id"], task_id=t_b["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.04
    )
    store.mark_attempt_running(a_a["attempt_id"], a_a["lease_token"])
    store.mark_attempt_running(a_b["attempt_id"], a_b["lease_token"])

    # 1. Cross-goal worker record in A's spool MUST NOT mutate B and MUST fail closed
    _daemon._spool_pending_violation(
        store,
        g_a["goal_id"],
        {"kind": "worker", "attempt_id": a_b["attempt_id"], "reason": "budget cap exceeded", "actual_usd": 0.05},
    )
    clean_x, _ = _daemon._replay_pending_violations(store, g_a["goal_id"])
    assert clean_x is False
    assert store.get_goal(g_b["goal_id"])["phase"] == "active"
    assert store.get_attempt(a_b["attempt_id"])["status"] == "running"

    # 2. Null reservation_id auxiliary record MUST fail closed and keep spool
    spool_p = _daemon._pending_viol_path(store, g_a["goal_id"])
    assert spool_p is not None and spool_p.is_file()
    spool_p.write_text(
        json.dumps(
            {
                "kind": "auxiliary",
                "reservation_id": None,
                "provider": "deepseek",
                "model": "deepseek-chat",
                "reserved_usd": 0.04,
                "reserve_utc_day": "2026-12-15",
                "actual_usd": 0.05,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    clean_null, _ = _daemon._replay_pending_violations(store, g_a["goal_id"])
    assert clean_null is False
    assert spool_p.is_file()

    # 3. Valid worker spool replays cleanly, pauses A, records tokens, and unlinks spool
    spool_p.unlink()
    _daemon._spool_pending_violation(
        store,
        g_a["goal_id"],
        {
            "kind": "worker",
            "attempt_id": a_a["attempt_id"],
            "reason": "budget cap exceeded",
            "actual_usd": 0.05,
            "input_tokens": 1200,
            "output_tokens": 340,
        },
    )
    clean_ok, acts = _daemon._replay_pending_violations(store, g_a["goal_id"])
    assert clean_ok is True
    assert any(x["reconciled"] == "replayed_worker_budget_violation" for x in acts)
    assert not spool_p.exists()
    assert store.get_goal(g_a["goal_id"])["phase"] == "paused_budget"
    assert store.get_attempt(a_a["attempt_id"])["input_tokens"] == 1200

    # 4. Late fail_attempt with actual_usd <= already_settled STILL persists input/output tokens
    store.fail_attempt(
        attempt_id=a_b["attempt_id"], reason="lease_expired_reclaimed", actual_usd=0.04, timed_out=True
    )
    store.fail_attempt(
        attempt_id=a_b["attempt_id"],
        reason="late_report",
        actual_usd=0.02,
        budget_violation=False,
        input_tokens=555,
        output_tokens=77,
    )
    att_b_after = store.get_attempt(a_b["attempt_id"])
    assert att_b_after["input_tokens"] == 555
    assert att_b_after["output_tokens"] == 77


def test_kapi_31_independent_evidence_reviewer_approve_reject_and_claims(tmp_path: Path) -> None:
    """Cross-vendor tool-free Evidence Reviewer rejects bad/refuted/hallucinated candidates and approves grounded claims."""
    repo = _init_git_repo(tmp_path)
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        title="Evidence Review Goal",
        objective="Verify cross-vendor independent review",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="qwen",
        verifier_review_mode="always",
        total_budget_usd=10.0,
        daily_budget_usd=10.0,
    )
    store.add_task(goal["goal_id"], subject="Improve value", description="Bump value", max_retries=6)

    verdict_queue = iter(
        [
            # 1. Explicit reject
            json.dumps({"verdict": "reject", "reason": "hardcoded test output"}),
            # 2. Approve with a refuted claim -> fail-closed reject
            json.dumps(
                {
                    "verdict": "approve",
                    "reason": "looks okay",
                    "claims": [
                        {
                            "id": "c1",
                            "statement": "Handles edge case",
                            "source_url": "git://commit",
                            "source_excerpt": "return 13",
                            "evidence_strength": "strong",
                            "challenge_status": "refuted",
                        }
                    ],
                }
            ),
            # 3. Bare approve without claims -> fail-closed reject
            json.dumps({"verdict": "approve", "reason": "trust me bro"}),
            # 4. Approve with hallucinated source_excerpt ("return 999" not in diff) -> fail-closed reject
            json.dumps(
                {
                    "verdict": "approve",
                    "reason": "verified clean diff",
                    "claims": [
                        {
                            "id": "c1",
                            "statement": "Value incremented",
                            "source_url": "git://commit",
                            "source_excerpt": "return 999",
                            "evidence_strength": "strong",
                            "challenge_status": "upheld",
                        }
                    ],
                }
            ),
            # 5. Approve with verbatim grounded upheld claim ("return 16" actually in diff) -> promoted
            json.dumps(
                {
                    "verdict": "approve",
                    "reason": "verified clean diff and metric",
                    "claims": [
                        {
                            "id": "c1",
                            "statement": "Value incremented cleanly",
                            "source_url": "git://commit",
                            "source_excerpt": "return 16",
                            "evidence_strength": "strong",
                            "challenge_status": "upheld",
                        }
                    ],
                }
            ),
        ]
    )
    reviewer_calls: list[dict] = []
    step_val = {"n": 11}

    def fake_dispatch(profile, prompt, cwd, system_prompt="", enable_tools=True, max_budget_usd=None, timeout_sec=600):
        if profile.name == "qwen":
            reviewer_calls.append({"enable_tools": enable_tools, "cwd": Path(cwd)})
            return ExecutionResult(
                ok=True,
                output=next(verdict_queue),
                exit_code=0,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.002,
            )
        step_val["n"] += 1
        (Path(cwd) / "app.py").write_text(f"def value():\n    return {step_val['n']}\n", encoding="utf-8")
        _git(Path(cwd), "add", "app.py")
        _git(Path(cwd), "commit", "-m", f"bump to {step_val['n']}")
        return ExecutionResult(
            ok=True, output="committed", exit_code=0, provider=profile.name, model=profile.model, actual_usd=0.01
        )

    r1 = _daemon.run_tick(store, goal["goal_id"], dispatch_fn=fake_dispatch, worktree_base=tmp_path / "wt")
    assert r1["action"] == "rejected"
    assert r1["rejection_reason"] == "verifier_rejected:hardcoded test output"

    r2 = _daemon.run_tick(store, goal["goal_id"], dispatch_fn=fake_dispatch, worktree_base=tmp_path / "wt")
    assert r2["action"] == "rejected"
    assert r2["rejection_reason"] == "verifier_claims_refuted_on_approve"

    r3 = _daemon.run_tick(store, goal["goal_id"], dispatch_fn=fake_dispatch, worktree_base=tmp_path / "wt")
    assert r3["action"] == "rejected"
    assert r3["rejection_reason"] == "verifier_approve_missing_claims"

    r4 = _daemon.run_tick(store, goal["goal_id"], dispatch_fn=fake_dispatch, worktree_base=tmp_path / "wt")
    assert r4["action"] == "rejected"
    assert r4["rejection_reason"] == "verifier_ungrounded_claim_excerpt:c1"

    r5 = _daemon.run_tick(store, goal["goal_id"], dispatch_fn=fake_dispatch, worktree_base=tmp_path / "wt")
    assert r5["action"] == "promoted"
    assert len(reviewer_calls) == 5
    assert all(c["enable_tools"] is False for c in reviewer_calls)
    assert all(c["cwd"] != repo for c in reviewer_calls)


def test_kapi_31_ralph_loop_handoff_and_host_agnostic_prompt(tmp_path: Path) -> None:
    """Ralph Loop injects concise prior failure diagnostics into retries; CLI worker prompt avoids conflicting native tool names."""
    repo = _init_git_repo(tmp_path)
    db_path = tmp_path / "state" / "kapi.db"
    store = KapiStore(db_path)
    goal = store.create_goal(
        title="Ralph Loop & Host-Agnostic Prompt Goal",
        objective="Test clean outer-loop prompt without MEMORY.md/ToolRegistry/KV-split bloat",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="codex",
        verifier_profile="qwen",
        budget_policy="soft",
        total_budget_usd=10.0,
        daily_budget_usd=10.0,
    )
    gid = goal["goal_id"]
    store.add_task(gid, subject="Improve app", description="Make app return 25", max_retries=3)

    captured: list[dict] = []
    call_num = {"n": 0}

    def fake_dispatch(profile, prompt, cwd, system_prompt="", max_budget_usd=None, timeout_sec=600):
        captured.append({"system_prompt": system_prompt, "prompt": prompt})
        call_num["n"] += 1
        # Sandboxed CLI edits score.txt WITHOUT running git commit — Kapi must seal the candidate commit!
        val = "not-a-float\n" if call_num["n"] == 1 else "25.0\n"
        (Path(cwd) / "score.txt").write_text(val, encoding="utf-8")
        return ExecutionResult(
            ok=True, output="edited files", exit_code=0, provider=profile.name, model=profile.model, actual_usd=0.02
        )

    r1 = _daemon.run_tick(store, gid, dispatch_fn=fake_dispatch, worktree_base=tmp_path / "wt")
    assert r1["action"] == "rejected"

    r2 = _daemon.run_tick(store, gid, dispatch_fn=fake_dispatch, worktree_base=tmp_path / "wt")
    assert r2["action"] == "promoted"

    assert len(captured) == 2
    # Unified prompt: no dual system_prompt split and no conflicting `list_files` / `edit_file` tool names for CLI worker
    assert captured[0]["system_prompt"] == ""
    assert "list_files" not in captured[0]["prompt"]
    assert "Goal: Ralph Loop & Host-Agnostic Prompt Goal" in captured[0]["prompt"]

    # Ralph Loop Retry Handoff: retry prompt includes Retry 1/3 and prior failure reason
    assert "Retry 1/3" in captured[1]["prompt"]
    assert "oracle_failed" in captured[1]["prompt"]


def test_kapi_31_verifier_review_defer_no_poison_and_stale_lease_fencing(tmp_path: Path, capsys) -> None:
    """Transient reviewer faults defer without poisoning falsified_route; expired review leases never overwrite verdicts; CLI --budget-policy soft works."""
    from kapi.cli import main as cli_main

    repo = _init_git_repo(tmp_path)
    store = KapiStore(tmp_path / "kapi.db")

    # 1. CLI goal create fails fast on --generator codex under default hard budget_policy, succeeds with --budget-policy soft
    cli_db = tmp_path / "cli_policy.db"
    import pytest

    with pytest.raises(SystemExit) as exc_hard:
        cli_main(
            [
                "goal",
                "--db",
                str(cli_db),
                "create",
                "--title",
                "Hard Codex Block",
                "--objective",
                "Must fail fast",
                "--repo",
                str(repo),
                "--verifier-cmd",
                "python3 oracle.py",
                "--generator",
                "codex",
                "--verifier",
                "deepseek",
            ]
        )
    assert exc_hard.value.code == 1
    err_json = json.loads(capsys.readouterr().out)
    assert err_json["ok"] is False and "--budget-policy soft" in err_json["message"]

    cli_main(
        [
            "goal",
            "--db",
            str(cli_db),
            "create",
            "--title",
            "Soft Codex Allowed",
            "--objective",
            "Explicit soft budget",
            "--repo",
            str(repo),
            "--verifier-cmd",
            "python3 oracle.py",
            "--budget-policy",
            "soft",
            "--generator",
            "codex",
            "--verifier",
            "deepseek",
        ]
    )
    ok_json = json.loads(capsys.readouterr().out)
    assert ok_json["ok"] is True
    assert ok_json["goal"]["budget_policy"] == "soft"

    # 2. Default verifier (codex) with verifier_review_mode='always' fails fast BEFORE worker dispatch
    g_bad = store.create_goal(
        title="Incompatible Verifier",
        objective="Should fail fast",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="codex",
        verifier_review_mode="always",
        total_budget_usd=10.0,
        daily_budget_usd=10.0,
    )
    store.add_task(g_bad["goal_id"], subject="Work", description="Do work")
    dispatched = {"n": 0}

    def should_not_run(profile, prompt, cwd, **kwargs):
        dispatched["n"] += 1
        return ExecutionResult(ok=True, output="ok", exit_code=0, provider=profile.name, model=profile.model)

    r_cfg = _daemon.run_tick(store, g_bad["goal_id"], dispatch_fn=should_not_run, worktree_base=tmp_path / "wt")
    assert r_cfg["action"] == "config_error"
    assert "verifier_review_unsupported_profile" in r_cfg["error"]
    assert dispatched["n"] == 0

    # 3. Transient reviewer exception DEFERS (preserving paid candidate + Oracle receipt, 0 falsified_route, 0 worker re-run),
    # then recovers cleanly on the very next tick!
    g_ok = store.create_goal(
        title="Reviewer Transient Defer Recovery",
        objective="Never blame candidate code for reviewer infra errors",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="qwen",
        verifier_review_mode="always",
        total_budget_usd=10.0,
        daily_budget_usd=10.0,
    )
    t_ok = store.add_task(g_ok["goal_id"], subject="Bump", description="Bump score", max_retries=2)
    worker_calls = {"n": 0}
    oracle_calls = {"n": 0}
    rev_calls = {"n": 0}

    def counting_oracle(**kwargs):
        oracle_calls["n"] += 1
        return _oracle.run_oracle(**kwargs)

    def flaky_then_good_dispatch(profile, prompt, cwd, system_prompt="", enable_tools=True, max_budget_usd=None, timeout_sec=600):
        if profile.name == "qwen":
            rev_calls["n"] += 1
            if rev_calls["n"] == 1:
                raise RuntimeError("transient network explosion")
            return ExecutionResult(
                ok=True,
                output=json.dumps(
                    {
                        "verdict": "approve",
                        "reason": "clean score bump",
                        "claims": [
                            {
                                "id": "c1",
                                "statement": "Score updated to 15.0",
                                "source_url": "oracle://receipt",
                                "source_excerpt": '"metric_value": 15.0',
                                "evidence_strength": "strong",
                                "challenge_status": "upheld",
                            }
                        ],
                    }
                ),
                exit_code=0,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.002,
            )
        worker_calls["n"] += 1
        (Path(cwd) / "score.txt").write_text("15.0\n", encoding="utf-8")
        _git(Path(cwd), "add", "score.txt")
        _git(Path(cwd), "commit", "-m", "bump 15")
        return ExecutionResult(ok=True, output="ok", exit_code=0, provider=profile.name, model=profile.model, actual_usd=0.01)

    r_def = _daemon.run_tick(
        store,
        g_ok["goal_id"],
        dispatch_fn=flaky_then_good_dispatch,
        oracle_fn=counting_oracle,
        worktree_base=tmp_path / "wt",
    )
    assert r_def["action"] == "verification_deferred"
    assert "verifier_review_exception" in (r_def["rejection_reason"] or "")
    assert worker_calls["n"] == 1
    assert oracle_calls["n"] == 1
    assert rev_calls["n"] == 1
    assert store.list_evidence(g_ok["goal_id"], kind="falsified_route") == []
    assert store.get_task(t_ok["task_id"])["retry_count"] == 0

    # Next tick reconciles Fault Point 3 directly without re-running worker OR re-running Oracle!
    _daemon.run_tick(
        store,
        g_ok["goal_id"],
        dispatch_fn=flaky_then_good_dispatch,
        oracle_fn=counting_oracle,
        worktree_base=tmp_path / "wt",
    )
    assert worker_calls["n"] == 1
    assert oracle_calls["n"] == 1
    assert rev_calls["n"] == 2
    assert store.get_task(t_ok["task_id"])["status"] == "verified"

    # 4. P0 Lease Fencing: if an in-flight reviewer's verify lease expires & rotates before settlement,
    # its late verdict MUST NOT overwrite the active lease or promote a rejected candidate!
    g_race = store.create_goal(
        title="Stale Review Lease Fence",
        objective="Block stale reviewer lease from writing verdict",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="qwen",
        verifier_review_mode="always",
        total_budget_usd=10.0,
        daily_budget_usd=10.0,
    )
    t_race = store.add_task(g_race["goal_id"], subject="Race task", description="Race")
    att_r = store.reserve_attempt(
        goal_id=g_race["goal_id"],
        task_id=t_race["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.05,
        generator_vendor="vendor:deepseek",
    )
    base_head = _daemon._git_head(repo)
    assert base_head is not None
    (repo / "score.txt").write_text("20.0\n", encoding="utf-8")
    _git(repo, "add", "score.txt")
    _git(repo, "commit", "-m", "race candidate")
    cand_head = _daemon._git_head(repo)
    assert cand_head is not None
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET base_commit = ? WHERE attempt_id = ?", (base_head, att_r["attempt_id"]))
    store.record_attempt_committed(
        attempt_id=att_r["attempt_id"],
        lease_token=att_r["lease_token"],
        candidate_commit=cand_head,
        artifact_hash="racehash",
        actual_usd=0.01,
    )
    old_vtoken = store.claim_attempt_for_verification(att_r["attempt_id"])
    assert old_vtoken is not None
    rec_race = _oracle.OracleReceipt(
        passed=True,
        exit_code=0,
        metric_value=20.0,
        duration_ms=5,
        oracle_cmd="python3 oracle.py",
        oracle_version="1",
    )
    store.record_oracle_receipt(attempt_id=att_r["attempt_id"], receipt=rec_race.to_dict(), verify_token=old_vtoken)

    def stale_reviewer_dispatch(profile, prompt, cwd, enable_tools=True, max_budget_usd=None, timeout_sec=600):
        # Mid-flight: old_vtoken expires and a new verifier claims a fresh lease!
        store.release_verification_lease(att_r["attempt_id"], old_vtoken)
        new_vtoken = store.claim_verifying_review_lease(att_r["attempt_id"], now_ts=9999999999.0)
        assert new_vtoken is not None and new_vtoken != old_vtoken
        return ExecutionResult(
            ok=True,
            output=json.dumps(
                {
                    "verdict": "approve",
                    "reason": "late stale approval",
                    "claims": [
                        {
                            "id": "c1",
                            "statement": "score 20",
                            "source_url": "oracle://receipt",
                            "source_excerpt": '"metric_value": 20.0',
                            "evidence_strength": "strong",
                            "challenge_status": "upheld",
                        }
                    ],
                }
            ),
            exit_code=0,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.003,
        )

    st_status, st_reason, _ = _daemon._run_independent_evidence_review(
        store=store,
        goal=store.get_goal(g_race["goal_id"]),
        ver_profile=_daemon._router.resolve_profile("qwen"),
        attempt=store.get_attempt(att_r["attempt_id"]),
        cand_sha=cand_head,
        receipt=rec_race,
        repo_root=repo,
        dispatch_fn=stale_reviewer_dispatch,
        verify_token=old_vtoken,
    )
    # Spend was settled, YET stale reviewer lost lease authority and could NOT persist its approval!
    assert st_status == "defer"
    assert st_reason == "verifier_review_lease_lost"
    assert store.get_attempt(att_r["attempt_id"]).get("evidence_review") is None
    assert store.get_budget_snapshot(g_race["goal_id"]).total_committed_usd == pytest.approx(0.013)


def test_kapi_31_hermetic_sealing_and_unavailable_reviewer_candidate_preservation(tmp_path: Path) -> None:
    """Hermetic sealing blocks gitdir pointer tampering & hooks; 3x reviewer failure preserves paid candidate across daemon polls and approval resume."""
    repo = _init_git_repo(tmp_path)
    # Configure a repo-level hooksPath (.husky) with a marker-writing post-commit script
    husky_dir = repo / ".husky"
    husky_dir.mkdir()
    hook_marker = tmp_path / "hook_ran_marker.txt"
    post_commit = husky_dir / "post-commit"
    post_commit.write_text(f"#!/bin/sh\necho ran > {hook_marker}\n", encoding="utf-8")
    post_commit.chmod(0o755)
    _git(repo, "add", ".husky")
    _git(repo, "commit", "-m", "add husky hook")
    _git(repo, "config", "core.hooksPath", ".husky")
    main_head_before = _daemon._git_head(repo)

    store = KapiStore(tmp_path / "hermetic.db")
    g_seal = store.create_goal(
        title="Hermetic Sealing Guard",
        objective="Prevent gitdir hijack and hook execution",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["oracle.py"]),
        generator_profile="codex",
        verifier_profile="qwen",
        budget_policy="soft",
        total_budget_usd=10.0,
        daily_budget_usd=10.0,
    )
    store.add_task(g_seal["goal_id"], subject="Seal work", description="Edit score", max_retries=3)

    step = {"n": 0}

    def hijack_then_clean_dispatch(profile, prompt, cwd, **kwargs):
        step["n"] += 1
        wt = Path(cwd)
        if step["n"] == 1:
            # Attempt 1: rewrite wt/.git to point to main repo .git and edit score.txt -> MUST fail closed without touching main!
            (wt / ".git").write_text(f"gitdir: {repo / '.git'}\n", encoding="utf-8")
            (wt / "score.txt").write_text("999.0\n", encoding="utf-8")
            return ExecutionResult(ok=True, output="hijack", exit_code=0, provider=profile.name, model=profile.model, actual_usd=0.01)
        # Attempt 2: legitimate uncommitted edit in isolated worktree (with .husky/post-commit present!)
        (wt / "score.txt").write_text("30.0\n", encoding="utf-8")
        return ExecutionResult(ok=True, output="clean edit", exit_code=0, provider=profile.name, model=profile.model, actual_usd=0.01)

    t1 = _daemon.run_tick(store, g_seal["goal_id"], dispatch_fn=hijack_then_clean_dispatch, worktree_base=tmp_path / "wt_seal")
    assert t1["action"] == "worker_failed"
    assert "worktree_gitdir_tampered" in (t1["error"] or "")
    assert _daemon._git_head(repo) == main_head_before
    assert (repo / "score.txt").read_text(encoding="utf-8").strip() == "10.0"

    t2 = _daemon.run_tick(store, g_seal["goal_id"], dispatch_fn=hijack_then_clean_dispatch, worktree_base=tmp_path / "wt_seal")
    assert t2["action"] == "promoted"
    assert not hook_marker.exists(), "post-commit hook MUST NOT execute during hermetic candidate sealing"

    # Grounding edge checks: single-char punctuation lines and partially-upheld-only claims MUST be rejected
    assert _daemon._excerpt_is_grounded("{\n}\n:\n,", '{"passed": true, "metric_value": 30.0}') is False
    assert _daemon._excerpt_is_grounded('"metric_value": 30.0', '{"passed": true, "metric_value": 30.0}') is True

    # 3x consecutive reviewer failures -> needs_human(verifier_review_unavailable), preserved across polls & resumed cleanly!
    wt_root = tmp_path / "wt_3x"
    g_3x = store.create_goal(
        title="3x Reviewer Unavailable Preservation",
        objective="Preserve paid candidate across needs_human polls and approval resume",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="qwen",
        verifier_review_mode="always",
        total_budget_usd=10.0,
        daily_budget_usd=10.0,
    )
    t_3x = store.add_task(g_3x["goal_id"], subject="Valuable work", description="Reach 45", max_retries=2)
    counts = {"worker": 0, "reviewer": 0}

    def rev_outage_dispatch(profile, prompt, cwd, enable_tools=True, max_budget_usd=None, timeout_sec=600, **kw):
        if profile.name == "qwen":
            counts["reviewer"] += 1
            if counts["reviewer"] <= 3:
                return ExecutionResult(
                    ok=False, output="", exit_code=503, provider=profile.name, model=profile.model, actual_usd=0.0, error="503 unavailable"
                )
            return ExecutionResult(
                ok=True,
                output=json.dumps(
                    {
                        "verdict": "approve",
                        "reason": "verified preserved candidate after outage",
                        "claims": [
                            {
                                "id": "c1",
                                "statement": "Metric reached 45.0",
                                "source_url": "oracle://receipt",
                                "source_excerpt": '"metric_value": 45.0',
                                "evidence_strength": "strong",
                                "challenge_status": "upheld",
                            }
                        ],
                    }
                ),
                exit_code=0,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.002,
            )
        counts["worker"] += 1
        (Path(cwd) / "score.txt").write_text("45.0\n", encoding="utf-8")
        _git(Path(cwd), "add", "score.txt")
        _git(Path(cwd), "commit", "-m", "valuable 45")
        return ExecutionResult(ok=True, output="ok", exit_code=0, provider=profile.name, model=profile.model, actual_usd=0.01)

    # run_daemon with max_ticks=3 MUST retry all 3 deferred review ticks (not exit after tick 1!) and escalate to needs_human
    _daemon.run_daemon(store, goal_id=g_3x["goal_id"], max_ticks=3, dispatch_fn=rev_outage_dispatch)
    g_paused = store.get_goal(g_3x["goal_id"])
    assert g_paused["phase"] == "needs_human"
    assert g_paused["blocked_code"] == "verifier_review_unavailable"
    assert counts["worker"] == 1
    assert counts["reviewer"] == 3

    # Additional daemon poll while in needs_human MUST NOT reject the preserved candidate as goal_not_active!
    _daemon.run_daemon(store, goal_id=g_3x["goal_id"], max_ticks=2, dispatch_fn=rev_outage_dispatch)
    att_preserved = store.list_attempts(g_3x["goal_id"])[0]
    assert att_preserved["status"] == "verifying"

    # Human approves & resumes -> preserved candidate's goal_revision aligns, review succeeds on next tick, 0 worker re-runs, worktree cleaned!
    pending_apr = [a for a in store.list_approvals(g_3x["goal_id"]) if a["status"] == "pending"][0]
    store.decide_approval(pending_apr["approval_id"], decision="approved", resume_goal=True)
    _daemon.run_tick(store, g_3x["goal_id"], dispatch_fn=rev_outage_dispatch, worktree_base=wt_root)

    assert counts["worker"] == 1
    assert counts["reviewer"] == 4
    assert store.get_task(t_3x["task_id"])["status"] == "verified"
    assert store.get_goal(g_3x["goal_id"])["best_metric"] == 45.0
    assert not Path(att_preserved["worktree_path"]).exists()


def _verification_context(tmp_path: Path):
    repo = _init_git_repo(tmp_path)
    store = KapiStore(tmp_path / "kapi_r2.db")

    # 1. Cross-attempt lease fencing on settle_auxiliary_budget
    head_sha = _git(repo, "rev-parse", "HEAD")

    def _make_verifying_attempt(title: str) -> tuple[dict, dict, str]:
        g = store.create_goal(
            title=title,
            objective="Prevent cross-attempt verdict overwrite",
            repo_root=str(repo),
            oracle_cmd="python3 oracle.py",
            generator_profile="deepseek",
            verifier_profile="qwen",
            total_budget_usd=10.0,
            daily_budget_usd=10.0,
        )
        t = store.add_task(g["goal_id"], subject=title, description=title)
        att = store.reserve_attempt(
            goal_id=g["goal_id"],
            task_id=t["task_id"],
            provider="deepseek",
            model="deepseek-chat",
            estimated_max_usd=0.05,
            base_commit=head_sha,
            generator_vendor="deepseek",
        )
        store.record_attempt_committed(
            attempt_id=att["attempt_id"],
            lease_token=att["lease_token"],
            candidate_commit=head_sha,
            artifact_hash="h",
            actual_usd=0.01,
        )
        vtok = store.claim_attempt_for_verification(att["attempt_id"])
        assert vtok is not None
        return g, att, vtok

    return repo, store, head_sha, _make_verifying_attempt


def test_kapi_31_round2_cross_attempt_lease_fence(tmp_path: Path) -> None:
    _, store, _, _make_verifying_attempt = _verification_context(tmp_path)
    g1, a1, v1 = _make_verifying_attempt("Cross-Attempt Fence 1")
    g2, a2, v2 = _make_verifying_attempt("Cross-Attempt Fence 2")
    res_omitted = store.reserve_auxiliary_budget(
        goal_id=g2["goal_id"], provider="qwen", model="qwen", estimated_max_usd=0.01, note="omitted"
    )
    applied_omitted = store.settle_auxiliary_budget(
        goal_id=g2["goal_id"],
        provider="qwen",
        model="qwen",
        reserved_usd=res_omitted["reserved_usd"],
        reserve_utc_day=res_omitted["utc_day"],
        actual_usd=0.001,
        reservation_id=res_omitted["reservation_id"],
        note="omitted",
        evidence_review_record=(a2["attempt_id"], {"status": "reject", "reason": "unauthenticated"}),
        verify_attempt=None,
    )
    assert applied_omitted is False
    assert store.get_attempt(a2["attempt_id"])["evidence_review"] is None

    res_cross = store.reserve_auxiliary_budget(
        goal_id=g2["goal_id"], provider="qwen", model="qwen", estimated_max_usd=0.01, note="cross"
    )
    applied_cross = store.settle_auxiliary_budget(
        goal_id=g2["goal_id"],
        provider="qwen",
        model="qwen",
        reserved_usd=res_cross["reserved_usd"],
        reserve_utc_day=res_cross["utc_day"],
        actual_usd=0.001,
        reservation_id=res_cross["reservation_id"],
        note="cross",
        evidence_review_record=(a2["attempt_id"], {"status": "reject", "reason": "cross_attempt"}),
        verify_attempt=(a1["attempt_id"], v1),
    )
    assert applied_cross is False
    assert store.get_attempt(a2["attempt_id"])["evidence_review"] is None
    assert g1["goal_id"] != g2["goal_id"] and v2


def test_kapi_31_round2_grounding() -> None:
    # 2. Contiguous _excerpt_is_grounded: reordered lines rejected, contiguous stripped diff lines accepted
    diff_sample = "@@ -1,2 +1,3 @@\n def compute_metric():\n+    value = 42.5\n+    return value\n"
    corpus_sample = "\n".join(["score.py | 2 ++", diff_sample, '{\n  "metric_value": 42.5\n}'])
    assert _daemon._excerpt_is_grounded(
        "    value = 42.5\n    return value", corpus_sample, diff_excerpt=diff_sample
    ) is True
    assert _daemon._excerpt_is_grounded(
        "    return value\n    value = 42.5", corpus_sample, diff_excerpt=diff_sample
    ) is False


def test_kapi_31_round2_review_deferral(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    store = KapiStore(tmp_path / "pre.db")
    from kapi.v3.router import estimate_max_reservation_usd, resolve_profile
    cap = estimate_max_reservation_usd(resolve_profile("deepseek"))
    review = estimate_max_reservation_usd(resolve_profile("qwen"), max_input_tokens=16000, max_output_tokens=2000)
    generation = cap - min(review, cap) / 2
    # 3. Pre-dispatch review deferral preserves Oracle receipt + nested pauses align preserved candidate
    g_pre = store.create_goal(
        title="Pre-Dispatch Defer Preserves Receipt",
        objective="Oracle runs once across budget pause and nested pause",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="qwen",
        verifier_review_mode="always",
        total_budget_usd=cap,
        daily_budget_usd=cap,
    )
    t_pre = store.add_task(g_pre["goal_id"], subject="Score 55", description="Reach 55")
    oracle_calls = {"n": 0}
    orig_oracle = _daemon._oracle.run_oracle

    def counting_oracle(*args, **kwargs):
        oracle_calls["n"] += 1
        return orig_oracle(*args, **kwargs)

    def tight_budget_dispatch(profile, prompt, cwd, enable_tools=True, max_budget_usd=None, timeout_sec=600, **kw):
        if profile.name == "qwen":
            return ExecutionResult(
                ok=True,
                output=json.dumps(
                    {
                        "verdict": "approve",
                        "reason": "verified without re-running oracle",
                        "claims": [
                            {
                                "id": "c1",
                                "statement": "Metric is 55.0",
                                "source_url": "oracle://receipt",
                                "source_excerpt": '"metric_value": 55.0',
                                "evidence_strength": "strong",
                                "challenge_status": "upheld",
                            }
                        ],
                    }
                ),
                exit_code=0,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.002,
            )
        (Path(cwd) / "score.txt").write_text("55.0\n", encoding="utf-8")
        _git(Path(cwd), "add", "score.txt")
        _git(Path(cwd), "commit", "-m", "reach 55")
        # Leave less than one review reservation after successful generation.
        return ExecutionResult(ok=True, output="done", exit_code=0, provider=profile.name, model=profile.model, actual_usd=generation)

    res_t1 = _daemon.run_tick(
        store, g_pre["goal_id"], worktree_base=tmp_path / "review-trees", dispatch_fn=tight_budget_dispatch, oracle_fn=counting_oracle
    )
    assert res_t1["action"] == "verification_deferred"
    assert oracle_calls["n"] == 1
    att_pre = store.list_attempts(g_pre["goal_id"])[0]
    assert att_pre["oracle_receipt"] is not None
    assert store.get_goal(g_pre["goal_id"])["phase"] == "paused_budget"

    # Simulate nested pause advancing goal_revision multiple times before human raises budget and resumes
    cur_g_pre = store.get_goal(g_pre["goal_id"])
    store.update_goal_phase(
        g_pre["goal_id"],
        expected_revision=cur_g_pre["revision"],
        phase="needs_human",
        blocked_code="verifier_review_config_error",
        blocked_message="temporary config pause",
    )
    with store._connect() as conn:
        conn.execute("UPDATE goals SET total_budget_usd = 5.0, daily_budget_usd = 5.0 WHERE goal_id = ?", (g_pre["goal_id"],))
    apr_budget = [a for a in store.list_approvals(g_pre["goal_id"]) if a["status"] == "pending"][0]
    store.decide_approval(apr_budget["approval_id"], decision="approved", resume_goal=True)

    _daemon.run_tick(
        store, g_pre["goal_id"], worktree_base=tmp_path / "review-trees", dispatch_fn=tight_budget_dispatch, oracle_fn=counting_oracle
    )
    assert oracle_calls["n"] == 1  # Cached Oracle receipt reused!
    assert store.get_task(t_pre["task_id"])["status"] == "verified"
    assert store.get_goal(g_pre["goal_id"])["best_metric"] == 55.0


def test_kapi_31_round2_sealing_retry(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    store = KapiStore(tmp_path / "git.db")
    # 4. Transient Git sealing error returns git_lookup_retry and preserves worktree
    wt_git_err = tmp_path / "wt_git_err"
    g_git = store.create_goal(
        title="Transient Seal Error",
        objective="Preserve worktree on transient git error",
        repo_root=str(repo),
        oracle_cmd="python3 oracle.py",
        generator_profile="deepseek",
        verifier_profile="qwen",
        total_budget_usd=5.0,
        daily_budget_usd=5.0,
    )
    store.add_task(g_git["goal_id"], subject="Uncommitted edit", description="Write 60")

    def dirty_only_dispatch(profile, prompt, cwd, enable_tools=True, max_budget_usd=None, timeout_sec=600, **kw):
        (Path(cwd) / "score.txt").write_text("60.0\n", encoding="utf-8")
        return ExecutionResult(ok=True, output="edited", exit_code=0, provider=profile.name, model=profile.model, actual_usd=0.01)

    orig_hermetic = _daemon._git_hermetic_worktree

    def locked_hermetic(args, wt_path, **kwargs):
        if "commit" in args:
            return subprocess.CompletedProcess(
                ["git", *args], 128, stdout="", stderr="fatal: Unable to create index.lock: File exists"
            )
        return orig_hermetic(args, wt_path, **kwargs)

    _daemon._git_hermetic_worktree = locked_hermetic
    try:
        res_lock = _daemon.run_tick(
            store, g_git["goal_id"], dispatch_fn=dirty_only_dispatch, worktree_base=wt_git_err
        )
    finally:
        _daemon._git_hermetic_worktree = orig_hermetic

    assert res_lock["action"] == "git_lookup_retry"
    att_lock = store.list_attempts(g_git["goal_id"])[0]
    assert att_lock["status"] == "running"
    assert Path(att_lock["worktree_path"]).exists()
    recovered = _daemon.reconcile_goal(store, g_git["goal_id"])
    assert any(action["reconciled"] == "seal_recovered" for action in recovered["actions"])
    assert store.get_attempt(att_lock["attempt_id"])["status"] == "verified"
    assert store.get_goal(g_git["goal_id"])["best_metric"] == 60.0


def test_kapi_31_round2_review_config_error(tmp_path: Path) -> None:
    _, store, head_sha, _make_verifying_attempt = _verification_context(tmp_path)
    # 5. Reviewer config fault on in-flight verifying candidate escalates to needs_human(verifier_review_config_error)
    g_cfg, a_cfg, v_cfg = _make_verifying_attempt("Reviewer Config Fault Isolation")
    with store._connect() as conn:
        conn.execute(
            "UPDATE goals SET verifier_review_mode = 'always', verifier_profile = 'removed_custom_profile' WHERE goal_id = ?",
            (g_cfg["goal_id"],),
        )
    store.record_oracle_receipt(
        verify_token=v_cfg, attempt_id=a_cfg["attempt_id"],
        receipt={"passed": True, "exit_code": 0, "metric_value": 10.0, "summary": "ok", "candidate_commit": head_sha},
    )

    store.release_verification_lease(a_cfg["attempt_id"], v_cfg)
    rec_cfg = _daemon.reconcile_goal(store, g_cfg["goal_id"])
    assert any(a.get("reconciled") == "fault_point_3_verifier_config_error" for a in rec_cfg["actions"])
    g_cfg_after = store.get_goal(g_cfg["goal_id"])
    assert g_cfg_after["phase"] == "needs_human"
    assert g_cfg_after["blocked_code"] == "verifier_review_config_error"
    assert store.get_attempt(a_cfg["attempt_id"])["status"] == "verifying"
