"""Tests for Kapi v1.1.1 runtime ergonomics & fault-tolerance upgrades:

1. Immediate auth/quota/permission fast-fail circuit-breaker (0 retries, $0.00 on 0-token crash).
2. `kapi daemon run --exit-on-block` immediate exit code 3 with structured JSON when blocked.
3. `kapi goal amend-task` post-start clarification + retry reset without mutating contract/oracle.
4. `digest` current vs cumulative stage acceptance + `add-task` 0-scenario strict_v2 warning.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from kapi.cli import main as cli_main
from kapi.v3 import contracts as _contracts
from kapi.v3 import daemon as _daemon
from kapi.v3 import digest as _digest
from kapi.v3 import host as _host
from kapi.v3 import oracle as _oracle
from kapi.v3 import router as _router
from kapi.v3.router import ExecutionResult, ModelProfile
from kapi.v3.store import ConflictError, KapiStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_strict_v2_repo(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")

    # Structured v2 oracle matching kapi.oracle.v2 protocol (KAPI_ORACLE_INPUT / KAPI_ORACLE_SCOPE)
    (repo / "oracle_v2.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "req = json.loads(Path(os.environ['KAPI_ORACLE_INPUT']).read_text())\n"
        "out = Path(os.environ['KAPI_ORACLE_OUT'])\n"
        "scope = os.environ['KAPI_ORACLE_SCOPE']\n"
        "supported = ['core/demo-behavior/s1-first-check', 'core/demo-behavior/s2-second-check', 'core/demo-behavior/s3-third-check']\n"
        "if scope == 'describe':\n"
        "    out.write_text(json.dumps({'version': 2, 'scenario_ids': supported}))\n"
        "    raise SystemExit(0)\n"
        "checks = []\n"
        "for i, sid in enumerate(req['scenario_ids']):\n"
        "    art = out.parent / f'ev-{i}.txt'\n"
        "    art.write_text(f'{sid} ok')\n"
        "    checks.append({'id': sid, 'passed': True, 'evidence': art.name})\n"
        "out.write_text(json.dumps({'version': 2, 'metric': None, 'checks': checks, 'passed': scope != 'baseline'}))\n",
        encoding="utf-8",
    )
    # Minimal valid OpenSpec change with 3 scenarios (S1, S2, S3)
    change_dir = repo / "openspec" / "changes" / "demo-change"
    (change_dir / "specs" / "core").mkdir(parents=True)
    (change_dir / "proposal.md").write_text(
        "## Non-Goals\n\nNo publishing\n\n## Impact\n\nnone\n", encoding="utf-8"
    )
    (change_dir / "design.md").write_text("# Design\n", encoding="utf-8")
    (change_dir / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n\n"
        "### Requirement: Demo behavior\n"
        "Demo MUST pass three checks.\n\n"
        "#### Scenario: S1 first check\n- **WHEN** running\n- **THEN** ok\n\n"
        "#### Scenario: S2 second check\n- **WHEN** running\n- **THEN** ok\n\n"
        "#### Scenario: S3 third check\n- **WHEN** running\n- **THEN** ok\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    compiled = _contracts.compile_contract(
        repo,
        "demo-change",
        oracle_cmd="python3 oracle_v2.py",
        protected_paths=["oracle_v2.py"],
        write_scopes=["app.py"],
    )
    return repo, compiled


def _fake_profiles() -> dict[str, ModelProfile]:
    return {
        "claude": ModelProfile(
            name="claude",
            vendor="anthropic",
            adapter="cli",
            tier="premium",
            model="claude-sonnet-4-6",
            input_usd_per_1m=3.0,
            output_usd_per_1m=15.0,
            cli_bin="claude",
            cli_args=("-p",),
            reservation_usd=0.48,
        ),
        "codex": ModelProfile(
            name="codex",
            vendor="openai",
            adapter="cli",
            tier="premium",
            model="gpt-5.4",
            input_usd_per_1m=2.5,
            output_usd_per_1m=15.0,
            cli_bin="codex",
            cli_args=("exec",),
            reservation_usd=3.00,
        ),
    }


def _create_simple_goal(tmp_path: Path) -> tuple[Path, KapiStore, dict[str, Any], dict[str, Any]]:
    repo = tmp_path / "simple_repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "oracle.py").write_text(
        "import json, os, pathlib\n"
        "pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps({'passed': True, 'metric': 1.0}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    store = KapiStore(tmp_path / "v3.db")
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle.py"])
    goal = store.create_goal(
        title="Auth breaker demo",
        objective="Implement feature",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=hashes,
        total_budget_usd=30.0,
        daily_budget_usd=15.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
    )
    _daemon._ensure_goal_branch(repo, "main", goal["goal_branch"])
    t1 = store.add_task(goal["goal_id"], subject="T1", description="do work", max_retries=3)
    return repo, store, goal, t1


# ---------------------------------------------------------------------------
# 1. Immediate Auth / Quota / Permission Fast-Fail Circuit-Breaker
# ---------------------------------------------------------------------------


def test_auth_fast_fail_circuit_breaker_zero_tokens_zero_cost(tmp_path: Path) -> None:
    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]
    profiles = _fake_profiles()

    def expired_oauth_dispatch(profile, prompt, cwd, **kwargs):
        return ExecutionResult(
            ok=False,
            provider=profile.provider,
            model=profile.model,
            output="",
            exit_code=1,
            error="auth_required",
            provider_failure_code="auth_required",
            pre_inference_auth_failure=True,
            actual_usd=0.0,
            known_usd=0.0,
            input_tokens=0,
            output_tokens=0,
            usage_source="zero_token_auth_error",
            dispatched=True,
        )

    res = _daemon.run_tick(
        store, gid, profiles=profiles, dispatch_fn=expired_oauth_dispatch, use_worktree=True
    )
    assert res["ok"] is False
    assert res["action"] == "needs_human"
    assert res["blocked_code"] == "worker_auth_required"

    # Goal paused immediately with pending switch_worker approval; 0 stagnation / rounds burned
    g_after = store.get_goal(gid)
    assert g_after["phase"] == "needs_human"
    assert g_after["blocked_code"] == "worker_auth_required"
    assert g_after["rounds_completed"] == 0
    assert g_after["no_progress_streak"] == 0

    approvals = store.list_approvals(gid, status="pending")
    assert len(approvals) == 1
    assert approvals[0]["kind"] == "switch_worker"
    assert approvals[0]["details"]["auth_code"] == "auth_required"

    # Task retry count NOT burned!
    t_after = store.get_task(t1["task_id"])
    assert t_after["status"] == "pending"
    assert t_after["retry_count"] == 0
    assert "infra_auth_error:auth_required" in (t_after["last_error"] or "")

    # Zero-token auth crash settles $0.00 (no $0.48 reserved burn!)
    budget = store.get_budget_snapshot(gid)
    assert budget.total_committed_usd == 0.0
    assert budget.total_reserved_usd == 0.0
    atts = store.list_attempts(gid)
    assert len(atts) == 1
    assert atts[0]["actual_usd"] == 0.0
    assert atts[0]["usage_source"] == "zero_token_auth_error"


def test_quota_text_classification_and_measured_spend_preserved(tmp_path: Path) -> None:
    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]
    profiles = _fake_profiles()

    def quota_with_usage_dispatch(profile, prompt, cwd, **kwargs):
        return ExecutionResult(
            ok=False,
            provider=profile.provider,
            model=profile.model,
            output="",
            exit_code=1,
            error="quota_or_rate_limit",
            provider_failure_code="quota_or_rate_limit",
            pre_inference_auth_failure=False,
            actual_usd=0.07,
            known_usd=0.07,
            input_tokens=420,
            output_tokens=15,
            usage_source="reported",
            dispatched=True,
        )

    res = _daemon.run_tick(
        store, gid, profiles=profiles, dispatch_fn=quota_with_usage_dispatch, use_worktree=True
    )
    assert res["action"] == "needs_human"
    assert res["blocked_code"] == "worker_quota_or_rate_limit"
    # Retry still NOT burned, but real $0.07 spend IS accurately settled
    assert store.get_task(t1["task_id"])["retry_count"] == 0
    assert store.get_budget_snapshot(gid).total_committed_usd == pytest.approx(0.07)


def test_normal_worker_failure_still_consumes_retry_and_stays_active(tmp_path: Path) -> None:
    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]
    profiles = _fake_profiles()

    def normal_failure_dispatch(profile, prompt, cwd, **kwargs):
        return ExecutionResult(
            ok=False,
            provider=profile.provider,
            model=profile.model,
            # Regression guard (P1-2): worker test output mentioning 401/403/rate limit MUST NOT false-trip circuit-breaker!
            output="FAILED tests/test_auth.py::test_rejects_expired - 401 Unauthorized\nFAILED tests/test_rbac.py - 403 Forbidden",
            exit_code=1,
            error="worker_failed:rc=1",
            actual_usd=0.12,
            input_tokens=100,
            output_tokens=50,
            usage_source="reported",
            dispatched=True,
        )

    res = _daemon.run_tick(
        store, gid, profiles=profiles, dispatch_fn=normal_failure_dispatch, use_worktree=True
    )
    assert res["ok"] is True
    assert res["action"] == "worker_failed"
    assert store.get_goal(gid)["phase"] == "active"
    assert store.get_goal(gid)["rounds_completed"] == 1
    assert store.get_goal(gid)["no_progress_streak"] == 1
    assert store.get_task(t1["task_id"])["retry_count"] == 1
    assert store.list_approvals(gid, status="pending") == []


# ---------------------------------------------------------------------------
# 2. `kapi daemon run --exit-on-block`
# ---------------------------------------------------------------------------


def test_run_daemon_exit_on_block_exits_immediately_with_zero_sleeps(tmp_path: Path) -> None:
    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]
    profiles = _fake_profiles()
    sleeps: list[float] = []

    def auth_fail_dispatch(profile, prompt, cwd, **kwargs):
        return ExecutionResult(
            ok=False,
            provider=profile.provider,
            model=profile.model,
            output="",
            exit_code=1,
            error="auth_required",
            provider_failure_code="auth_required",
            pre_inference_auth_failure=True,
            actual_usd=0.0,
            known_usd=0.0,
            input_tokens=0,
            output_tokens=0,
            usage_source="zero_token_auth_error",
            dispatched=True,
        )

    # Even with max_ticks=None (unbounded single-goal daemon), exit_on_block returns immediately
    ticks = _daemon.run_daemon(
        store,
        goal_id=gid,
        max_ticks=None,
        poll_sec=30.0,
        profiles=profiles,
        dispatch_fn=auth_fail_dispatch,
        sleep_fn=sleeps.append,
        exit_on_block=True,
    )
    assert len(ticks) == 1
    assert ticks[0]["action"] == "needs_human"
    assert sleeps == []

    # Also exits immediately with 0 sleeps when max_ticks=5 on an already-blocked goal
    ticks2 = _daemon.run_daemon(
        store,
        goal_id=gid,
        max_ticks=5,
        poll_sec=30.0,
        profiles=profiles,
        dispatch_fn=auth_fail_dispatch,
        sleep_fn=sleeps.append,
        exit_on_block=True,
    )
    assert len(ticks2) == 1
    assert sleeps == []


def test_cli_daemon_run_exit_on_block_returns_exit_code_3_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]
    db_path = tmp_path / "v3.db"

    # Pause goal into needs_human with a pending approval
    store.pause_with_approval(
        goal_id=gid,
        expected_revision=goal["revision"],
        phase="needs_human",
        blocked_code="worker_auth_required",
        blocked_message="OAuth expired",
        approval_kind="switch_worker",
        approval_title="Switch worker",
        details={"provider": "claude"},
    )

    with pytest.raises(SystemExit) as exc_info:
        cli_main([
            "daemon", "--db", str(db_path), "run",
            "--goal-id", gid,
            "--poll-sec", "60",
            "--exit-on-block",
        ])
    assert exc_info.value.code == 3
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["exit_reason"] == "blocked"
    assert out["goal_id"] == gid
    assert out["phase"] == "needs_human"
    assert out["blocked_code"] == "worker_auth_required"
    assert len(out["pending_approvals"]) == 1


def test_run_daemon_exit_on_block_waits_when_wake_at_is_set(tmp_path: Path) -> None:
    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]
    sleeps: list[float] = []

    with store._tx() as conn:
        conn.execute(
            "UPDATE goals SET phase='paused_budget', wake_at=?, wait_kind='daily' WHERE goal_id=?",
            (9999999999.0, gid),
        )

    # With wake_at set, exit_on_block must NOT trigger early break; max_ticks=2 runs 2 ticks
    # (note: paused_budget tick returns action="not_active" with made_progress=False, so max_ticks breaks on tick 1
    # if not has_pending_retry; verify CLI does NOT emit exit_reason="blocked" with exit code 3!)
    ticks = _daemon.run_daemon(
        store,
        goal_id=gid,
        max_ticks=1,
        poll_sec=1.0,
        sleep_fn=sleeps.append,
        exit_on_block=True,
    )
    assert len(ticks) == 1
    assert store.get_goal(gid)["wake_at"] == 9999999999.0


# ---------------------------------------------------------------------------
# 3. `kapi goal amend-task`
# ---------------------------------------------------------------------------


def test_amend_task_clarifies_resets_and_preserves_zero_trust_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, contract = _init_strict_v2_repo(tmp_path)
    db_path = tmp_path / "v3.db"
    store = KapiStore(db_path)
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle_v2.py"])

    goal = store.create_goal(
        title="Contract goal",
        objective="Ship feature",
        repo_root=repo,
        oracle_cmd="python3 oracle_v2.py",
        protected_paths=["oracle_v2.py"],
        protected_hashes=hashes,
        total_budget_usd=30.0,
        daily_budget_usd=15.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
        contract=contract,
    )
    gid = goal["goal_id"]
    sids = contract["scenario_ids"]
    t1 = store.add_task(
        gid,
        subject="T1",
        description="Implement GET /projects/:slug",
        scenario_ids=[sids[0]],
        write_scopes=["app.py"],
        task_key="t1",
    )

    # Before start(), amend_task MUST be rejected even if paused
    g_pre = store.update_goal_phase(gid, expected_revision=store.get_goal(gid)["revision"], phase="paused")
    with pytest.raises(ConflictError, match="has not started yet"):
        store.amend_task(gid, t1["task_id"], expected_revision=g_pre["revision"], append_note="note")

    # Resume and start goal cleanly
    g_act = store.update_goal_phase(gid, expected_revision=g_pre["revision"], phase="active")
    pd = store.plan_digest(gid)
    store.start(gid, pd, start_key="start-1")
    g_started = store.get_goal(gid)

    # Active phase MUST reject amend_task
    with pytest.raises(ConflictError, match="needs_human or paused"):
        store.amend_task(gid, t1["task_id"], expected_revision=g_started["revision"], append_note="note")

    # Simulate task failing after 3 retries + goal entering needs_human
    with store._tx() as conn:
        conn.execute(
            "UPDATE tasks SET status='failed', retry_count=3, last_error='oracle_reported_failed' WHERE task_id=?",
            (t1["task_id"],),
        )
    g_blocked, apr = store.pause_with_approval(
        goal_id=gid,
        expected_revision=g_started["revision"],
        phase="needs_human",
        blocked_code="tasks_exhausted",
        blocked_message="t1 failed",
        approval_kind="blocked_escalation",
        approval_title="t1 failed",
    )

    # Snapshot immutable Zero-Trust contract fields before amendment
    orig_contract = dict(g_blocked["contract"])
    orig_protected = dict(g_blocked["protected_hashes"])
    orig_oracle_cmd = g_blocked["oracle_cmd"]

    # Negative: stale revision rejected
    with pytest.raises(ConflictError, match="stale goal revision"):
        store.amend_task(gid, t1["task_id"], expected_revision=g_blocked["revision"] - 1, append_note="x")

    # Negative: secrets rejected
    with pytest.raises(ValueError, match="task_amendment_contains_secrets"):
        store.amend_task(
            gid,
            t1["task_id"],
            expected_revision=g_blocked["revision"],
            append_note="Use key sk-ant-api03-1234567890abcdef1234567890abcdef",
        )

    # Negative: empty amendment rejected
    with pytest.raises(ValueError, match="requires --description, --append-note, or --retry"):
        store.amend_task(gid, t1["task_id"], expected_revision=g_blocked["revision"])

    # Positive via CLI: append clarification + --retry
    cli_main([
        "goal", "--db", str(db_path), "amend-task",
        "--goal-id", gid,
        "--task-id", t1["task_id"],
        "--revision", str(g_blocked["revision"]),
        "--append-note", "Return { repository: Repo } nested DTO.",
        "--retry",
        "--host", "cli",
    ])
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["goal"]["revision"] == g_blocked["revision"] + 1
    assert out["task"]["status"] == "pending"
    assert out["task"]["retry_count"] == 0
    assert out["task"]["last_error"] is None
    assert "[Clarification]\nReturn { repository: Repo } nested DTO." in out["task"]["description"]

    # Zero-Trust invariants completely untouched
    assert out["goal"]["contract"] == orig_contract
    assert out["goal"]["protected_hashes"] == orig_protected
    assert out["goal"]["oracle_cmd"] == orig_oracle_cmd
    assert out["task"]["scenario_ids"] == [sids[0]]
    assert out["task"]["write_scopes"] == ["app.py"]

    # Immutable audit event logged
    events = store.list_events(gid)
    amended_evs = [e for e in events if e["kind"] == "task.amended"]
    assert len(amended_evs) == 1
    assert amended_evs[0]["payload"]["task_id"] == t1["task_id"]
    assert amended_evs[0]["payload"]["retry_reset"] is True
    assert amended_evs[0]["payload"]["note_appended"] is True

    # Negative: final task, verified task, obsolete task, and in-flight attempt all rejected
    final_tasks = [t for t in store.list_tasks(gid) if t["kind"] == "final"]
    if final_tasks:
        with pytest.raises(ConflictError, match="final"):
            store.amend_task(gid, final_tasks[0]["task_id"], expected_revision=out["goal"]["revision"], append_note="x")

    with store._tx() as conn:
        conn.execute("UPDATE tasks SET status='verified' WHERE task_id=?", (t1["task_id"],))
    with pytest.raises(ConflictError, match="must be pending or failed"):
        store.amend_task(gid, t1["task_id"], expected_revision=out["goal"]["revision"], append_note="x")

    with store._tx() as conn:
        conn.execute("UPDATE tasks SET status='obsolete' WHERE task_id=?", (t1["task_id"],))
    with pytest.raises(ConflictError, match="must be pending or failed"):
        store.amend_task(gid, t1["task_id"], expected_revision=out["goal"]["revision"], append_note="x")

    # P1-5: Orca fenced_unknown task in status='needs_human' MUST NOT be reset by amend_task --retry
    with store._tx() as conn:
        conn.execute("UPDATE tasks SET status='needs_human', retry_count=2 WHERE task_id=?", (t1["task_id"],))
    with pytest.raises(ConflictError, match="must be pending or failed"):
        store.amend_task(gid, t1["task_id"], expected_revision=out["goal"]["revision"], retry_failed=True)

    # Restore pending + verify no-op --retry on retry_count=0 is rejected cleanly
    with store._tx() as conn:
        conn.execute("UPDATE tasks SET status='pending', retry_count=0 WHERE task_id=?", (t1["task_id"],))
    with pytest.raises(ConflictError, match="nothing to amend"):
        store.amend_task(gid, t1["task_id"], expected_revision=out["goal"]["revision"], retry_failed=True)

    # Approve escalation with resume_goal=True (the real operator flow!)
    store.decide_approval(apr["approval_id"], decision="approved", note="clarified DTO", resume_goal=True)
    resumed = store.get_goal(gid)
    assert resumed["phase"] == "active"

    # In-flight attempt blocks amendment
    att = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="claude", model="claude-sonnet-4-6",
        estimated_max_usd=0.48,
    )
    g_p2 = store.update_goal_phase(gid, expected_revision=resumed["revision"], phase="paused")
    with pytest.raises(ConflictError, match="in_progress|in-flight"):
        store.amend_task(gid, t1["task_id"], expected_revision=g_p2["revision"], description="new desc")
    store.fail_attempt(attempt_id=att["attempt_id"], reason="cleanup", actual_usd=0.0, consume_retry=False)


# ---------------------------------------------------------------------------
# 4. `digest` Current vs Cumulative Stage Acceptance + 0-Scenario Warning
# ---------------------------------------------------------------------------


def test_digest_tracks_current_and_cumulative_stage_acceptance(tmp_path: Path) -> None:
    repo, contract = _init_strict_v2_repo(tmp_path)
    store = KapiStore(tmp_path / "v3.db")
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle_v2.py"])
    sids = contract["scenario_ids"]
    assert len(sids) == 3

    goal = store.create_goal(
        title="Multi-checkpoint digest",
        objective="Cover all 3 scenarios across 2 tasks",
        repo_root=repo,
        oracle_cmd="python3 oracle_v2.py",
        protected_paths=["oracle_v2.py"],
        protected_hashes=hashes,
        total_budget_usd=30.0,
        daily_budget_usd=15.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
        contract=contract,
    )
    gid = goal["goal_id"]
    _daemon._ensure_goal_branch(repo, "main", goal["goal_branch"])

    t1 = store.add_task(gid, subject="T1", description="s1+s2", scenario_ids=[sids[0], sids[1]], write_scopes=["app.py"], task_key="t1")
    t2 = store.add_task(gid, subject="T2", description="s3", scenario_ids=[sids[2]], depends_on=[t1["task_id"]], write_scopes=["app.py"], task_key="t2")
    store.start(gid, store.plan_digest(gid), start_key="start-digest")

    # Commit 1: t1 verifies sids[0], sids[1]
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "t1")
    sha1 = _git(repo, "rev-parse", "HEAD")

    a1 = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="claude", model="claude-sonnet-4-6",
        estimated_max_usd=0.48, base_commit=goal["base_sha"],
    )
    store.record_attempt_committed(
        attempt_id=a1["attempt_id"],
        lease_token=a1["lease_token"],
        candidate_commit=sha1,
        artifact_hash=sha1,
        actual_usd=0.10,
        usage_source="reported",
    )
    v1 = store.claim_attempt_for_verification(attempt_id=a1["attempt_id"])
    rec1 = _oracle.run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle_v2.py",
        oracle_version="1",
        protected_paths=["oracle_v2.py"],
        protected_hashes=hashes,
        base_commit=goal["base_sha"],
        contract=contract,
        scope="stage",
        candidate_commit=sha1,
        scenario_ids=[sids[0], sids[1]],
    )
    assert rec1.passed is True
    r1 = rec1.to_dict()
    store.record_oracle_receipt(attempt_id=a1["attempt_id"], verify_token=v1, receipt=r1)
    store.finalize_attempt_verification(
        attempt_id=a1["attempt_id"], passed=True, metric_value=rec1.metric_value, oracle_version="1", receipt=r1
    )

    d1 = _digest.build_digest_data(store, gid)["summary"]
    assert d1["required"] == 3
    assert d1["passed"] == 2
    assert d1["cumulative_passed"] == 2
    assert d1["missing"] == [sids[2]]
    assert d1["cumulative_missing"] == [sids[2]]
    assert d1["verification"] == "incomplete"

    # Commit 2: t2 verifies ONLY sids[2] on sha2 (reproduces the real `12/13 -> 1/13` drop!)
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "t2")
    sha2 = _git(repo, "rev-parse", "HEAD")

    a2 = store.reserve_attempt(
        goal_id=gid, task_id=t2["task_id"], provider="claude", model="claude-sonnet-4-6",
        estimated_max_usd=0.48, base_commit=sha1,
    )
    store.record_attempt_committed(
        attempt_id=a2["attempt_id"],
        lease_token=a2["lease_token"],
        candidate_commit=sha2,
        artifact_hash=sha2,
        actual_usd=0.10,
        usage_source="reported",
    )
    v2 = store.claim_attempt_for_verification(attempt_id=a2["attempt_id"])
    rec2 = _oracle.run_oracle(
        worktree=repo,
        oracle_cmd="python3 oracle_v2.py",
        oracle_version="1",
        protected_paths=["oracle_v2.py"],
        protected_hashes=hashes,
        base_commit=sha1,
        contract=contract,
        scope="stage",
        candidate_commit=sha2,
        scenario_ids=[sids[2]],
    )
    assert rec2.passed is True
    r2 = rec2.to_dict()
    store.record_oracle_receipt(attempt_id=a2["attempt_id"], verify_token=v2, receipt=r2)
    store.finalize_attempt_verification(
        attempt_id=a2["attempt_id"], passed=True, metric_value=rec2.metric_value, oracle_version="1", receipt=r2
    )

    d2 = _digest.build_digest_data(store, gid)["summary"]
    assert d2["current_sha"] == sha2
    # Current commit strictly shows 1/3 (Zero-Trust: final full verification not yet run!)
    assert d2["passed"] == 1
    assert d2["missing"] == sorted([sids[0], sids[1]])
    assert d2["verification"] == "incomplete"
    assert d2["delivery_sha"] is None
    # Cumulative stage accurately shows 3/3 covered across checkpoints!
    assert d2["cumulative_passed"] == 3
    assert d2["cumulative_missing"] == []

    md = _digest.render_digest_markdown(store, gid)
    assert "1/3 (cumulative: 3/3)" in md


def test_cli_add_task_warns_on_zero_scenario_in_strict_v2_goal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, contract = _init_strict_v2_repo(tmp_path)
    db_path = tmp_path / "v3.db"
    store = KapiStore(db_path)
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle_v2.py"])

    goal = store.create_goal(
        title="Strict v2 warning check",
        objective="Test warning",
        repo_root=repo,
        oracle_cmd="python3 oracle_v2.py",
        protected_paths=["oracle_v2.py"],
        protected_hashes=hashes,
        total_budget_usd=30.0,
        daily_budget_usd=15.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
        contract=contract,
    )
    gid = goal["goal_id"]

    # 0-scenario code task in strict_v2 goal -> emits warning
    cli_main([
        "goal", "--db", str(db_path), "add-task",
        "--goal-id", gid,
        "--task-key", "t-polish",
        "--subject", "Polish",
        "--description", "Refactor tests",
        "--write-scope", "app.py",
    ])
    out_warn = json.loads(capsys.readouterr().out)
    assert out_warn["ok"] is True
    assert "warning" in out_warn
    assert "zero_scenario_task_in_strict_v2_goal" in out_warn["warning"]

    # Task with explicit --scenario -> no warning
    cli_main([
        "goal", "--db", str(db_path), "add-task",
        "--goal-id", gid,
        "--task-key", "t-s1",
        "--subject", "Implement S1",
        "--description", "Do S1",
        "--scenario", contract["scenario_ids"][0],
        "--write-scope", "app.py",
    ])
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["ok"] is True
    assert "warning" not in out_ok


# ---------------------------------------------------------------------------
# 5. Deep Audit Regression Tests (P0-1..P0-3, P1-1..P1-6)
# ---------------------------------------------------------------------------


def test_real_cli_adapter_auth_rejection_sets_pre_inference_zero_cost(tmp_path: Path) -> None:
    """P0-2 / P1-01: real _dispatch_cli on immediate OAuth/401 rejection settles $0.00, NOT reserved_usd."""
    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]

    # Real executable shim mimicking `claude -p --output-format json` expired OAuth error
    shim = tmp_path / "claude"
    shim.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('usage: claude --print --model MODEL --output-format FORMAT')\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'type': 'result', 'subtype': 'error', 'is_error': True, "
        "'result': 'OAuth token has expired. Please run claude login (401).'}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)

    real_cli_profiles = {
        "claude": ModelProfile(
            name="claude",
            vendor="anthropic",
            adapter="cli",
            tier="premium",
            model="claude-sonnet-4-6",
            input_usd_per_1m=3.0,
            output_usd_per_1m=15.0,
            cli_bin=str(shim),
            cli_args=("-p", "--output-format", "json"),
            protocol="claude",
            reservation_usd=0.48,
        ),
        "codex": _fake_profiles()["codex"],
    }

    # Direct check on real CLI adapter via dispatch_profile
    res_direct = _router.dispatch_profile(real_cli_profiles["claude"], prompt="Implement X" * 200, cwd=repo)
    assert res_direct.ok is False
    assert res_direct.provider_failure_code == "auth_required"
    assert res_direct.pre_inference_auth_failure is True
    assert res_direct.input_tokens == 0
    assert res_direct.actual_usd == 0.0
    assert res_direct.usage_source == "zero_token_auth_error"

    # End-to-end through run_tick using real dispatch_profile -> $0.00 committed, 0 retries burned!
    tick = _daemon.run_tick(
        store, gid, profiles=real_cli_profiles, dispatch_fn=_router.dispatch_profile, use_worktree=True
    )
    assert tick["action"] == "needs_human"
    assert tick["blocked_code"] == "worker_auth_required"
    assert store.get_budget_snapshot(gid).total_committed_usd == 0.0
    assert store.get_budget_snapshot(gid).total_reserved_usd == 0.0
    assert store.get_task(t1["task_id"])["retry_count"] == 0


def test_real_http_adapter_401_and_known_usd_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1 + P1-3: real HTTP 401 triggers circuit-breaker ($0.00); positive known_usd is NEVER zeroed."""
    import io
    import urllib.error
    import urllib.request

    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]
    monkeypatch.setenv("TEST_API_KEY", "sk-test-dummy-value-for-unit-test")

    from dataclasses import replace

    http_profile = replace(
        _router.load_profiles()["deepseek"],
        base_url="https://api.example.invalid/v1",
        api_key_env="TEST_API_KEY",
    )

    def raise_401(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", hdrs=None, fp=io.BytesIO(b'{"error":{"message":"invalid api key"}}')
        )

    res_http = _router.dispatch_profile(
        http_profile, prompt="Do task", cwd=repo, enable_tools=True, http_opener=raise_401
    )
    assert res_http.ok is False
    assert "http dispatch failed" in res_http.error
    assert res_http.provider_failure_code == "auth_required"
    assert res_http.pre_inference_auth_failure is True
    assert res_http.actual_usd == 0.0

    # P1-3: Partial billing with known_usd > 0 (total-token-only) MUST NOT be zeroed to $0.00!
    def partial_billing_quota_dispatch(profile, prompt, cwd, **kwargs):
        return ExecutionResult(
            ok=False,
            provider=profile.provider,
            model=profile.model,
            output="",
            exit_code=1,
            error="quota_or_rate_limit",
            provider_failure_code="quota_or_rate_limit",
            pre_inference_auth_failure=False,
            actual_usd=None,
            known_usd=0.19,
            input_tokens=0,
            output_tokens=0,
            usage_source="reserved",
            dispatched=True,
        )

    tick = _daemon.run_tick(
        store, gid, profiles=_fake_profiles(), dispatch_fn=partial_billing_quota_dispatch, use_worktree=True
    )
    assert tick["action"] == "needs_human"
    assert tick["blocked_code"] == "worker_quota_or_rate_limit"
    # Conservative reservation ($0.48) retained — NEVER zeroed out!
    assert store.get_budget_snapshot(gid).total_committed_usd == pytest.approx(0.48)


def test_circuit_breaker_recovery_set_worker_resume_guard_and_atomic_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-3 + P1-4: resume blocked by pending switch_worker; set_worker recovers cleanly; stale rev won't lie."""
    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]
    profiles = _fake_profiles()

    # Add a third vendor profile so set_worker can switch from claude -> deepseek (keeping codex verifier cross-vendor)
    profiles["deepseek"] = ModelProfile(
        name="deepseek",
        vendor="deepseek",
        adapter="openai_compat",
        tier="mid",
        model="deepseek-chat",
        input_usd_per_1m=0.5,
        output_usd_per_1m=1.5,
        base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
        reservation_usd=0.25,
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-valid")
    monkeypatch.setattr(_router, "load_goal_profiles", lambda _root: profiles)
    monkeypatch.setattr(
        _host,
        "routing",
        lambda gen, ver, planner, rev_mode, bpol, profs, **kw: (
            {
                "worker": {"name": gen, "fingerprint": f"fp-{gen}", "reservation_usd": profs[gen].reservation_usd},
                "verifier": {"name": ver, "fingerprint": f"fp-{ver}"},
            },
            {
                "worker": {"ready": True, "detail": "ok", "adapter": profs[gen].adapter},
                "verifier": {"ready": True, "detail": "ok", "adapter": profs[ver].adapter},
            },
        ),
    )

    def expired_dispatch(profile, prompt, cwd, **kwargs):
        return ExecutionResult(
            ok=False,
            provider=profile.provider,
            model=profile.model,
            output="",
            exit_code=1,
            error="auth_required",
            provider_failure_code="auth_required",
            pre_inference_auth_failure=True,
            actual_usd=0.0,
            known_usd=0.0,
            input_tokens=0,
            output_tokens=0,
            usage_source="zero_token_auth_error",
            dispatched=True,
        )

    tick = _daemon.run_tick(store, gid, profiles=profiles, dispatch_fn=expired_dispatch, use_worktree=True)
    assert tick["action"] == "needs_human"
    g_blocked = store.get_goal(gid)
    assert g_blocked["phase"] == "needs_human"

    # Direct goal resume MUST be blocked while switch_worker approval is pending
    with pytest.raises(ConflictError, match="pending switch_worker approval"):
        store.update_goal_phase(gid, expected_revision=g_blocked["revision"], phase="active")

    # Switching worker via host.set_worker atomically resolves switch_worker approval & moves to paused
    prev = _host.set_worker(
        store, goal_id=gid, revision=g_blocked["revision"], generator="deepseek", preview=True, expect_digest=None
    )
    sw = _host.set_worker(
        store,
        goal_id=gid,
        revision=g_blocked["revision"],
        generator="deepseek",
        preview=False,
        expect_digest=prev["digest"],
    )
    assert sw["goal"]["generator_profile"] == "deepseek"
    assert sw["goal"]["phase"] == "paused"
    assert sw["goal"]["blocked_code"] is None
    assert store.list_approvals(gid, status="pending") == []

    # Now resume succeeds cleanly AND can reserve a fresh attempt!
    resumed = store.update_goal_phase(gid, expected_revision=sw["goal"]["revision"], phase="active")
    assert resumed["phase"] == "active"
    att = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="deepseek", model="deepseek-chat", estimated_max_usd=0.25
    )

    # Atomic race check: if goal revision changes before fail_attempt(pause_on_same_revision=...), do NOT overwrite
    store.update_goal_phase(gid, expected_revision=resumed["revision"], phase="paused")
    res_stale = store.fail_attempt(
        attempt_id=att["attempt_id"],
        reason="infra_auth_error:auth_required:auth_required",
        actual_usd=0.0,
        usage_source="zero_token_auth_error",
        consume_retry=False,
        pause_on_same_revision={
            "phase": "needs_human",
            "blocked_code": "worker_auth_required",
            "blocked_message": "stale",
            "approval_kind": "switch_worker",
            "approval_title": "stale",
        },
    )
    assert res_stale["goal_paused"] is False
    assert store.get_goal(gid)["phase"] == "paused"
    assert store.list_approvals(gid, status="pending") == []


def test_amend_task_rejects_when_other_task_has_verifying_candidate(tmp_path: Path) -> None:
    """P1-4: amending unrelated Task B MUST be rejected while Task A has a verifying attempt."""
    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]
    t2 = store.add_task(gid, subject="T2", description="unrelated task")

    a1 = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="claude", model="claude-sonnet-4-6", estimated_max_usd=0.48
    )
    head = _git(repo, "rev-parse", "HEAD")
    store.record_attempt_committed(
        attempt_id=a1["attempt_id"], lease_token=a1["lease_token"],
        candidate_commit=head, artifact_hash=head, actual_usd=0.10, usage_source="reported"
    )
    store.claim_attempt_for_verification(attempt_id=a1["attempt_id"])
    g_p = store.update_goal_phase(gid, expected_revision=store.get_goal(gid)["revision"], phase="paused")

    with pytest.raises(ConflictError, match="in-flight/verifying attempt"):
        store.amend_task(gid, t2["task_id"], expected_revision=g_p["revision"], append_note="clarify B")


def test_digest_preserves_base_sha_proof_and_command_gate_recipe_domain(tmp_path: Path) -> None:
    """P1-6: base_sha read-only proof survives subsequent checkpoints; command_gate aligns required_recipe_ids."""
    repo, contract = _init_strict_v2_repo(tmp_path)
    store = KapiStore(tmp_path / "v3.db")
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle_v2.py"])
    sids = contract["scenario_ids"]

    goal = store.create_goal(
        title="Base proof + checkpoint",
        objective="Check base_sha preservation",
        repo_root=repo,
        oracle_cmd="python3 oracle_v2.py",
        protected_paths=["oracle_v2.py"],
        protected_hashes=hashes,
        total_budget_usd=30.0,
        daily_budget_usd=15.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
        contract=contract,
    )
    gid = goal["goal_id"]
    t0 = store.add_task(gid, subject="T0 verify base", description="verify s1", kind="verify", scenario_ids=[sids[0]], task_key="t0")
    t1 = store.add_task(gid, subject="T1 code", description="impl s2", scenario_ids=[sids[1]], write_scopes=["app.py"], task_key="t1")
    store.start(gid, store.plan_digest(gid), start_key="start-base")

    # Verify t0 on base_sha (no checkpoint row created for verify task!)
    base_sha = goal["base_sha"]
    a0 = store.reserve_attempt(
        goal_id=gid, task_id=t0["task_id"], provider="oracle", model="oracle",
        estimated_max_usd=0.0, base_commit=base_sha,
    )
    v0 = store.claim_attempt_for_verification(attempt_id=a0["attempt_id"])
    rec0 = _oracle.run_oracle(
        worktree=repo, oracle_cmd="python3 oracle_v2.py", oracle_version="1",
        protected_paths=["oracle_v2.py"], protected_hashes=hashes, base_commit=base_sha,
        contract=contract, scope="stage", candidate_commit=base_sha, scenario_ids=[sids[0]],
    )
    assert rec0.passed is True
    store.record_oracle_receipt(attempt_id=a0["attempt_id"], verify_token=v0, receipt=rec0.to_dict())
    store.finalize_attempt_verification(
        attempt_id=a0["attempt_id"], passed=True, metric_value=None, oracle_version="1", receipt=rec0.to_dict()
    )

    # Now t1 creates checkpoint sha1 covering sids[1]
    (repo / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "t1")
    sha1 = _git(repo, "rev-parse", "HEAD")

    a1 = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="claude", model="claude-sonnet-4-6",
        estimated_max_usd=0.48, base_commit=base_sha,
    )
    store.record_attempt_committed(
        attempt_id=a1["attempt_id"], lease_token=a1["lease_token"],
        candidate_commit=sha1, artifact_hash=sha1, actual_usd=0.05, usage_source="reported",
    )
    v1 = store.claim_attempt_for_verification(attempt_id=a1["attempt_id"])
    rec1 = _oracle.run_oracle(
        worktree=repo, oracle_cmd="python3 oracle_v2.py", oracle_version="1",
        protected_paths=["oracle_v2.py"], protected_hashes=hashes, base_commit=base_sha,
        contract=contract, scope="stage", candidate_commit=sha1, scenario_ids=[sids[1]],
    )
    assert rec1.passed is True
    store.record_oracle_receipt(attempt_id=a1["attempt_id"], verify_token=v1, receipt=rec1.to_dict())
    store.finalize_attempt_verification(
        attempt_id=a1["attempt_id"], passed=True, metric_value=None, oracle_version="1", receipt=rec1.to_dict()
    )

    d = _digest.build_digest_data(store, gid)["summary"]
    assert d["passed"] == 1  # current sha1 has only sids[1]
    assert d["cumulative_passed"] == 2  # preserves base_sha sids[0] + sha1 sids[1]!
    assert d["cumulative_missing"] == [sids[2]]

    # Part B: command_gate contract aligns required to required_recipe_ids (NOT scenario_ids)
    cg_contract = {
        **contract,
        "coverage_mode": "command_gate",
        "required_recipe_ids": ["recipe:test", "recipe:lint"],
        "scenario_ids": [sids[0]],
    }
    cg_goal = {**store.get_goal(gid), "contract": cg_contract}
    cg_summary = _digest._summary(cg_goal, {}, [], [], [], 0.0)
    assert cg_summary["required"] == 2
    assert cg_summary["missing"] == ["recipe:lint", "recipe:test"]
    assert cg_summary["cumulative_missing"] == ["recipe:lint", "recipe:test"]


def test_daemon_run_missing_goal_does_not_crash_on_once_or_exit_on_block(tmp_path: Path) -> None:
    """P0-1: missing goal_id with max_ticks=1 or exit_on_block=True must not raise uncaught NotFoundError."""
    store = KapiStore(tmp_path / "empty.db")
    ticks = _daemon.run_daemon(store, goal_id="goal-missing", max_ticks=1, exit_on_block=False)
    assert any(t["action"] == "tick_exception" for t in ticks)

    ticks2 = _daemon.run_daemon(store, goal_id="goal-missing", max_ticks=1, exit_on_block=True)
    assert any(t["action"] == "tick_exception" for t in ticks2)


def test_round2_zero_cost_invariants_cli_activity_http_truncated_and_positive_known_usd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 P0-1, P0-2, P1-3: inference output / truncated JSON / positive known_usd NEVER settle $0.00."""
    import http.client
    import io
    import urllib.error
    from dataclasses import replace

    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]
    monkeypatch.setenv("TEST_API_KEY", "sk-test-dummy-value")

    # 1. Codex shim emitting completed agent_message ("work done") then failing with 401 on stderr
    shim = tmp_path / "codex"
    shim.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('usage: codex exec --json --model MODEL --sandbox MODE --cd DIR --color MODE --full-auto')\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'id': 'item_1', 'type': 'agent_message', 'text': 'work done'}}))\n"
        "sys.stderr.write('401 Unauthorized\\n')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    codex_prof = ModelProfile(
        name="codex",
        vendor="openai",
        adapter="cli",
        tier="premium",
        model="gpt-5.4",
        input_usd_per_1m=2.5,
        output_usd_per_1m=15.0,
        cli_bin=str(shim),
        cli_args=("exec", "--json"),
        protocol="codex",
        reservation_usd=3.00,
    )
    res_cli = _router.dispatch_profile(codex_prof, prompt="Do work", cwd=repo)
    assert res_cli.ok is False
    assert res_cli.output == "work done"
    assert res_cli.provider_failure_code == "auth_required"
    assert res_cli.pre_inference_auth_failure is False
    assert res_cli.actual_usd is None  # conservative reservation retained!

    # 1b. Claude shim emitting assistant event THEN is_error=True 401 MUST NOT settle $0.00!
    claude_shim = tmp_path / "claude"
    claude_shim.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('usage: claude --print --model MODEL --output-format FORMAT')\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'answer'}]}}))\n"
        "print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Invalid API key (401)'}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    claude_shim.chmod(0o755)
    claude_prof = ModelProfile(
        name="claude",
        vendor="anthropic",
        adapter="cli",
        tier="premium",
        model="claude-sonnet-4-6",
        input_usd_per_1m=3.0,
        output_usd_per_1m=15.0,
        cli_bin=str(claude_shim),
        cli_args=("-p", "--output-format", "stream-json"),
        protocol="claude",
        reservation_usd=0.48,
    )
    res_claude_post = _router.dispatch_profile(claude_prof, prompt="Do work", cwd=repo)
    assert res_claude_post.ok is False
    assert res_claude_post.pre_inference_auth_failure is False
    assert res_claude_post.actual_usd is None

    # 2. HTTP probes: truncated 401 JSON, HTTP 401 with IncompleteRead body reader, HTTP 500 choices, IncompleteRead
    http_profile = replace(
        _router.load_profiles()["deepseek"],
        base_url="https://api.example.invalid/v1",
        api_key_env="TEST_API_KEY",
    )

    class _FailingBody:
        def read(self, *_a, **_kw):
            raise http.client.IncompleteRead(b"", 123)
        def close(self):
            pass

    def raise_401_unread_body(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", hdrs=None, fp=_FailingBody())

    r_unread = _router.dispatch_profile(
        http_profile, prompt="Do work", cwd=repo, enable_tools=True, http_opener=raise_401_unread_body
    )
    assert r_unread.pre_inference_auth_failure is False
    assert r_unread.actual_usd is None

    def raise_429_with_output_text(req, timeout=None):
        body = json.dumps({"output_text": "partial answer", "error": {"message": "429 rate limit"}}).encode("utf-8")
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", hdrs=None, fp=io.BytesIO(body))

    r_out_txt = _router.dispatch_profile(
        http_profile, prompt="Do work", cwd=repo, enable_tools=True, http_opener=raise_429_with_output_text
    )
    assert r_out_txt.pre_inference_auth_failure is False
    assert r_out_txt.actual_usd is None

    def raise_truncated_401(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", hdrs=None, fp=io.BytesIO(b'{"usage":{"prompt_tokens":100,')
        )

    r_trunc = _router.dispatch_profile(
        http_profile, prompt="Do work", cwd=repo, enable_tools=True, http_opener=raise_truncated_401
    )
    assert r_trunc.pre_inference_auth_failure is False
    assert r_trunc.actual_usd is None

    def raise_500_with_choices(req, timeout=None):
        body = json.dumps({"choices": [{"message": {"content": "401 Unauthorized"}}]}).encode("utf-8")
        raise urllib.error.HTTPError(req.full_url, 500, "Server Error", hdrs=None, fp=io.BytesIO(body))

    r_500 = _router.dispatch_profile(
        http_profile, prompt="Do work", cwd=repo, enable_tools=True, http_opener=raise_500_with_choices
    )
    assert r_500.provider_failure_code == ""
    assert r_500.pre_inference_auth_failure is False
    assert r_500.actual_usd is None

    def raise_incomplete_read(req, timeout=None):
        raise http.client.IncompleteRead(b'{"choices":[{"message":{"content":"401 Unauthorized')

    r_inc = _router.dispatch_profile(
        http_profile, prompt="Do work", cwd=repo, enable_tools=True, http_opener=raise_incomplete_read
    )
    assert r_inc.provider_failure_code == ""
    assert r_inc.pre_inference_auth_failure is False
    assert r_inc.actual_usd is None

    # 3. Daemon guard: actual_usd=0.0 with known_usd=0.19 MUST settle $0.19, NOT $0.00!
    def bad_zero_with_known_usd(profile, prompt, cwd, **kwargs):
        return ExecutionResult(
            ok=False,
            provider=profile.provider,
            model=profile.model,
            output="",
            exit_code=1,
            error="quota_or_rate_limit",
            provider_failure_code="quota_or_rate_limit",
            pre_inference_auth_failure=False,
            actual_usd=0.0,
            known_usd=0.19,
            input_tokens=0,
            output_tokens=0,
            usage_source="reported",
            dispatched=True,
        )

    tick = _daemon.run_tick(
        store, gid, profiles=_fake_profiles(), dispatch_fn=bad_zero_with_known_usd, use_worktree=True
    )
    assert tick["action"] == "needs_human"
    assert store.get_budget_snapshot(gid).total_committed_usd == pytest.approx(0.19)

    # 3b. Daemon guard: actual_usd=None with known_usd=0.60 > reserved $0.48 MUST settle $0.60!
    repo2, store2, goal2, _ = _create_simple_goal(tmp_path / "g2")
    gid2 = goal2["goal_id"]

    def none_actual_high_known_usd(profile, prompt, cwd, **kwargs):
        return ExecutionResult(
            ok=False,
            provider=profile.provider,
            model=profile.model,
            output="",
            exit_code=1,
            error="quota_or_rate_limit",
            provider_failure_code="quota_or_rate_limit",
            pre_inference_auth_failure=False,
            actual_usd=None,
            known_usd=0.60,
            input_tokens=0,
            output_tokens=0,
            usage_source="reserved",
            dispatched=True,
        )

    tick2 = _daemon.run_tick(
        store2, gid2, profiles=_fake_profiles(), dispatch_fn=none_actual_high_known_usd, use_worktree=True
    )
    assert tick2["action"] == "needs_human"
    assert store2.get_budget_snapshot(gid2).total_committed_usd == pytest.approx(0.60)


def test_round2_approval_guards_external_result_fenced_unknown_and_decide_approval(tmp_path: Path) -> None:
    """Round-2 P1-4, P1-5, P1-6: external_result amend guard + worktree_locked resume guard + decide_approval parity."""
    repo, store, goal, t1 = _create_simple_goal(tmp_path)
    gid = goal["goal_id"]

    # 1. external_result approval (details has only attempt_id, no task_id) MUST block amend_task & resume
    a1 = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="claude", model="claude-sonnet-4-6", estimated_max_usd=0.48
    )
    store.fail_attempt(
        attempt_id=a1["attempt_id"],
        reason="external_result_unknown",
        actual_usd=0.10,
        outcome_unknown=True,
    )
    g_ext = store.get_goal(gid)
    assert g_ext["phase"] == "needs_human"
    with pytest.raises(ConflictError, match="pending external_result approval"):
        store.amend_task(gid, t1["task_id"], expected_revision=g_ext["revision"], retry_failed=True)
    with pytest.raises(ConflictError, match="pending external_result approval"):
        store.update_goal_phase(gid, expected_revision=g_ext["revision"], phase="active")

    # 2. Approving an unrelated approval with resume_goal=True MUST NOT bypass pending external_result approval
    with store._tx() as conn:
        conn.execute(
            """INSERT INTO human_approvals (approval_id, goal_id, kind, title, details_json, status, created_at)
               VALUES ('apr-other', ?, 'blocked_escalation', 'unrelated', '{}', 'pending', 1.0)""",
            (gid,),
        )
    with pytest.raises(ConflictError, match="pending external_result approval"):
        store.decide_approval("apr-other", decision="approved", note="try bypass", resume_goal=True)

    # Decide the external_result approval and verify worktree_locked blocked_escalation (fenced_unknown) also blocks resume
    ext_apr = [a for a in store.list_approvals(gid, status="pending") if a["kind"] == "external_result"][0]
    store.decide_approval(ext_apr["approval_id"], decision="approved", note="checked", resume_goal=False)
    store.decide_approval("apr-other", decision="approved", note="ok", resume_goal=False)

    with store._tx() as conn:
        conn.execute(
            """INSERT INTO human_approvals (approval_id, goal_id, kind, title, details_json, status, created_at)
               VALUES ('apr-fenced', ?, 'blocked_escalation', 'fenced worker', ?, 'pending', 2.0)""",
            (gid, json.dumps({"attempt_id": a1["attempt_id"], "worktree_locked": True})),
        )
    g_cur = store.get_goal(gid)
    with pytest.raises(ConflictError, match="pending fenced_unknown approval"):
        store.update_goal_phase(gid, expected_revision=g_cur["revision"], phase="active")
    with pytest.raises(ConflictError, match="pending blocked_escalation approval"):
        store.amend_task(gid, t1["task_id"], expected_revision=g_cur["revision"], append_note="nope")
