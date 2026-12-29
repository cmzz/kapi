"""Kapi v2.5.0 regression & adversarial tests:

1. G-AUTH: Exact reproduced Claude OAuth `authentication_failed` / `login_expired` envelope
   triggers `pre_inference_auth_failure=True`, `$0.00` settlement, 0 retries, and 1 `switch_worker`
   approval identically across BOTH synchronous `daemon.run_tick` AND parallel `scheduler.py`
   (including parallel auth-storm deduplication). Anti-spoof checks reject positive tokens,
   positive cost, non-zero `duration_api_ms`, ordinary assistant output, tool use, and malformed JSON.
2. G-LEASE: Unified 1800s default lease + 1200s initial window, scheduler progress lease renewal
   via bounded content fingerprint (detecting edits to already-modified files), and closing
   the `heartbeat_attempt -> reclaim_host_native_lease` infinite-extension security hole
   (unchanged-progress ConflictError NEVER falls back to reclaim; lifetime cap 7200s;
   intervening-attempt history check).
3. G-REVIEW: Remediation-aware cumulative review (fingerprinted prior findings, remediation delta
   focus, untouched-file `high` downgraded to non_blocking advisory while untouched-file `critical`
   ALWAYS blocks!) + progressive risk-based checkpoints (`--verifier-review progressive`, capped at 2).
4. G-PROV: Execution provenance (`goal.provenance`), runtime resolution transparency
   (`runtime_resolution`), and `scheduler.funnel` events without changing DDL_31.
"""

from __future__ import annotations

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import (
    daemon,
    from_spec,
    host,
    host_driver,
    lease_policy,
    readonly_review,
    review_plan,
    router,
    scheduler,
)
from kapi.v3.store import ConflictError, KapiStore


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "src" / "legacy.py").write_text("LEGACY = 1\n", encoding="utf-8")
    (repo / "src" / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def _claude_expired_oauth_stream(*, init_model: str = "claude-opus-5-6") -> str:
    """Exact reproduced Claude CLI `stream-json` output when OAuth session has expired."""
    lines = [
        json.dumps(
            {
                "type": "system",
                "subtype": "init",
                "session_id": "sess-oauth-expired-1",
                "model": init_model,
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "is_api_error_message": True,
                "error": "authentication_failed",
                "api_error_params": {"login_expired": True},
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "text",
                            "text": "Failed to authenticate: OAuth session expired and could not be refreshed",
                        }
                    ],
                },
            }
        ),
        json.dumps(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "num_turns": 1,
                "duration_api_ms": 0,
                "total_cost_usd": 0,
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
                "result": "Failed to authenticate: OAuth session expired and could not be refreshed",
            }
        ),
    ]
    return "\n".join(lines) + "\n"


def _profiles() -> dict[str, router.ModelProfile]:
    profs = router.load_profiles()
    return {
        "claude": replace(profs["claude"], model="claude-sonnet-4-6", reservation_usd=0.48),
        "codex": replace(profs["codex"], model="gpt-5.4", reservation_usd=1.0),
    }


# ---------------------------------------------------------------------------
# 1. G-AUTH: Claude OAuth structured auth circuit breaker + Anti-spoof + Parity
# ---------------------------------------------------------------------------


def test_claude_expired_oauth_triggers_pre_inference_zero_token_auth_without_drift(tmp_path: Path) -> None:
    prof = _profiles()["claude"]
    raw_stream = _claude_expired_oauth_stream(init_model="claude-opus-5-6")

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout=raw_stream, stderr="")

    res = router.dispatch_profile(prof, prompt="implement feature", cwd=tmp_path, runner=fake_runner)
    assert res.ok is False
    assert res.provider_failure_code == "auth_required"
    assert res.pre_inference_auth_failure is True
    assert res.identity_drift is False
    assert res.actual_usd == 0.0
    assert res.usage_source == "zero_token_auth_error"
    assert res.input_tokens == 0
    assert res.output_tokens == 0


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "positive_input_tokens",
        "positive_cost",
        "positive_duration_api_ms",
        "ordinary_assistant_output",
        "tool_use_in_error_wrapper",
        "malformed_json_line",
        "positive_num_turns_2",
        "inference_model_drift",
    ],
)
def test_claude_auth_anti_spoof_disqualifies_zero_settlement(tmp_path: Path, tamper_kind: str) -> None:
    prof = _profiles()["claude"]
    events = [json.loads(ln) for ln in _claude_expired_oauth_stream().splitlines() if ln.strip()]
    extra_lines: list[str] = []

    if tamper_kind == "positive_input_tokens":
        events[2]["usage"]["input_tokens"] = 12
    elif tamper_kind == "positive_cost":
        events[2]["total_cost_usd"] = 0.02
    elif tamper_kind == "positive_duration_api_ms":
        events[2]["duration_api_ms"] = 450
    elif tamper_kind == "ordinary_assistant_output":
        events.insert(
            1,
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Here is partial code"}]},
            },
        )
    elif tamper_kind == "tool_use_in_error_wrapper":
        events[1]["message"]["content"].append({"type": "tool_use", "name": "Bash", "input": {"cmd": "ls"}})
    elif tamper_kind == "malformed_json_line":
        extra_lines.append("{not-valid-json")
    elif tamper_kind == "positive_num_turns_2":
        events[2]["num_turns"] = 2
    elif tamper_kind == "inference_model_drift":
        events[2]["modelUsage"] = {"rogue-model-9": {"inputTokens": 0, "outputTokens": 0}}

    raw_stream = "\n".join([json.dumps(e) for e in events] + extra_lines) + "\n"

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout=raw_stream, stderr="")

    res = router.dispatch_profile(prof, prompt="implement feature", cwd=tmp_path, runner=fake_runner)
    assert res.ok is False
    assert res.pre_inference_auth_failure is False
    assert res.usage_source != "zero_token_auth_error"
    if tamper_kind != "positive_cost":
        assert res.actual_usd is None


def test_sync_daemon_and_parallel_scheduler_auth_circuit_breaker_parity(tmp_path: Path) -> None:
    """Both daemon.run_tick AND parallel scheduler settle Claude OAuth expiry at $0, 0 retries, 1 approval."""
    profs = _profiles()
    raw_stream = _claude_expired_oauth_stream()

    def auth_fail_dispatch(profile: router.ModelProfile, **kwargs: Any) -> router.ExecutionResult:
        def fake_runner(cmd: list[str], **rkw: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, stdout=raw_stream, stderr="")

        return router.dispatch_profile(profile, prompt=kwargs["prompt"], cwd=kwargs["cwd"], runner=fake_runner)

    # A. Synchronous daemon.run_tick
    repo_sync = _init_repo(tmp_path, "repo-sync")
    store_sync = KapiStore(tmp_path / "sync.db")
    g_sync = store_sync.create_goal(
        repo_root=repo_sync,
        title="sync auth",
        objective="test",
        oracle_cmd="true",
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
        max_concurrency=1,
    )
    t_sync = store_sync.add_task(g_sync["goal_id"], subject="t1", description="do t1")
    res_sync = daemon.run_tick(
        store_sync,
        g_sync["goal_id"],
        profiles=profs,
        worktree_base=tmp_path / "wt-sync",
        dispatch_fn=auth_fail_dispatch,
    )
    assert res_sync["action"] == "needs_human"
    assert res_sync["blocked_code"] == "worker_auth_required"
    assert store_sync.get_goal(g_sync["goal_id"])["phase"] == "needs_human"
    assert store_sync.get_task(t_sync["task_id"])["retry_count"] == 0
    assert store_sync.get_budget_snapshot(g_sync["goal_id"]).total_used_usd == 0.0
    apprs_sync = store_sync.list_approvals(g_sync["goal_id"], status="pending")
    assert len(apprs_sync) == 1 and apprs_sync[0]["kind"] == "switch_worker"

    # B. Parallel scheduler with 3 concurrent tasks hitting auth storm simultaneously
    repo_par = _init_repo(tmp_path, "repo-par")
    store_par = KapiStore(tmp_path / "par.db")
    g_par = store_par.create_goal(
        repo_root=repo_par,
        title="par auth",
        objective="test",
        oracle_cmd="true",
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
        max_concurrency=3,
    )
    t1 = store_par.add_task(g_par["goal_id"], subject="t1", description="do t1", write_scopes=["."])
    t2 = store_par.add_task(g_par["goal_id"], subject="t2", description="do t2", write_scopes=["."])
    t3 = store_par.add_task(g_par["goal_id"], subject="t3", description="do t3", write_scopes=["."])

    inflight: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        dispatched = scheduler.dispatch_local_parallel_batch(
            store_par,
            g_par["goal_id"],
            executor=pool,
            inflight_futures=inflight,
            dispatch_fn=auth_fail_dispatch,
            profiles=profs,
            worktree_base=tmp_path / "wt-par",
        )
        assert len(dispatched) == 3
        for fut in list(inflight.values()):
            fut.result(timeout=15)

    assert store_par.get_goal(g_par["goal_id"])["phase"] == "needs_human"
    assert store_par.get_goal(g_par["goal_id"])["blocked_code"] == "worker_auth_required"
    # Parallel storm deduplicated to EXACTLY 1 switch_worker approval!
    apprs_par = store_par.list_approvals(g_par["goal_id"], status="pending")
    assert len(apprs_par) == 1 and apprs_par[0]["kind"] == "switch_worker"
    # Zero retries consumed & $0.00 settled across ALL 3 parallel attempts!
    for tid in (t1["task_id"], t2["task_id"], t3["task_id"]):
        assert store_par.get_task(tid)["retry_count"] == 0
    assert store_par.get_budget_snapshot(g_par["goal_id"]).total_used_usd == 0.0
    # Scheduler funnel provenance event recorded
    funnel_evs = [e for e in store_par.list_events(g_par["goal_id"], limit=50) if e["kind"] == "scheduler.funnel"]
    assert funnel_evs and funnel_evs[0]["payload"]["selected_count"] == 3


# ---------------------------------------------------------------------------
# 2. G-LEASE: Heartbeat security hardening + content fingerprint + 1800s default
# ---------------------------------------------------------------------------


def test_heartbeat_unchanged_progress_cannot_bypass_via_reclaim_and_detects_content_edits(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-lease")
    store = KapiStore(tmp_path / "lease.db")
    profs = _profiles()
    g = store.create_goal(
        repo_root=repo,
        title="lease test",
        objective="test",
        oracle_cmd="true",
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
        max_concurrency=2,
    )
    t1 = store.add_task(g["goal_id"], subject="t1", description="edit src/app.py")
    co = host_driver.checkout_task(
        store,
        g["goal_id"],
        task_id=t1["task_id"],
        caller_host="agy",
        profiles=profs,
        worktree_base=tmp_path / "wts",
    )
    aid = co["attempt_id"]
    tok = co["lease_token"]
    wt = Path(co["worktree_path"])

    # Edit file once -> heartbeat succeeds via normal renew_lease (reclaimed=False)
    (wt / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    hb1 = host_driver.heartbeat_attempt(store, g["goal_id"], aid, tok, lease_sec=1800.0)
    assert hb1["ok"] is True and hb1["reclaimed"] is False

    # Repeat heartbeat with ZERO edits -> MUST raise ConflictError (unchanged progress) and NEVER fall back to reclaim!
    with pytest.raises(ConflictError, match="lease_unchanged_progress"):
        host_driver.heartbeat_attempt(store, g["goal_id"], aid, tok, lease_sec=1800.0, reclaim=True)

    # Edit the ALREADY-MODIFIED file again (same `git status` filename!) -> content fingerprint MUST detect progress!
    (wt / "src" / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
    hb2 = host_driver.heartbeat_attempt(store, g["goal_id"], aid, tok, lease_sec=1800.0)
    assert hb2["ok"] is True and hb2["reclaimed"] is False
    assert hb2["progress_digest"] != hb1["progress_digest"]

    # Direct reclaim on an UNEXPIRED lease MUST fail closed!
    with pytest.raises(ConflictError, match="host_native_lease_not_expired"):
        store.reclaim_host_native_lease(aid, tok, extend_sec=1800.0)

    # Lifetime cap enforcement: if created_at is >7200s ago and expired, reclaim MUST fail closed!
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET created_at = ?, lease_expires_at = ? WHERE attempt_id = ?",
            (time.time() - 7300.0, time.time() - 60.0, aid),
        )
    with pytest.raises(ConflictError, match="host_native_lifetime_cap_reached"):
        store.reclaim_host_native_lease(aid, tok, extend_sec=1800.0)


def test_scheduler_parallel_worker_receives_progress_renewing_callback(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-sched-cb")
    store = KapiStore(tmp_path / "sched_cb.db")
    g = store.create_goal(
        repo_root=repo,
        title="sched lease renew",
        objective="test",
        oracle_cmd="true",
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
        max_concurrency=2,
    )
    store.add_task(g["goal_id"], subject="t1", description="edit app")
    renew_events_before = 0

    # Verify 1800s default hard deadline / 1200s initial window arithmetic
    att_1800 = store.reserve_attempt(
        goal_id=g["goal_id"],
        task_id=store.list_tasks(g["goal_id"])[0]["task_id"],
        provider="claude",
        model="claude-sonnet-4-6",
        estimated_max_usd=0.48,
        lease_ttl_sec=1800.0,
        initial_lease_sec=1200.0,
        generator_vendor="anthropic:claude",
    )
    assert att_1800["dispatch_deadline"] - att_1800["created_at"] >= 1795.0
    assert 1195.0 <= att_1800["lease_expires_at"] - att_1800["created_at"] <= 1205.0
    store.mark_attempt_running(att_1800["attempt_id"], att_1800["lease_token"])
    # Bring lease_expires_at close to now (4s window, 60s deadline) so 1.05s later progress extends it!
    now_t = time.time()
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET lease_expires_at = ?, dispatch_deadline = ? WHERE attempt_id = ?",
            (now_t + 4.0, now_t + 60.0, att_1800["attempt_id"]),
        )
    att = store.get_attempt(att_1800["attempt_id"])
    cb = lease_policy.make_local_progress_callback(store, att, repo, _git(repo, "rev-parse", "HEAD"), window=4.0)
    assert cb() is True
    (repo / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    time.sleep(1.05)
    assert cb() is True
    evs = [e for e in store.list_events(g["goal_id"], limit=50) if e["kind"] == "attempt.renewed"]
    assert len(evs) > renew_events_before


# ---------------------------------------------------------------------------
# 3. G-REVIEW: Remediation-aware convergence + Progressive checkpoints
# ---------------------------------------------------------------------------


def test_remediation_aware_filter_defers_untouched_high_but_blocks_untouched_critical(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-rem")
    mounted = {"repo-rem": repo}

    # Case A: Remediation touched `src/app.py`; reviewer raises a new `high` finding on untouched `src/legacy.py`.
    # MUST downgrade to non_blocking (`untouched_file_deferred`) and APPROVE to stop Big-Bang whack-a-mole!
    verdict, blocking, non_blocking, _noise, _esc, rej = readonly_review.filter_readonly_findings(
        "reject",
        [
            {
                "severity": "high",
                "defect_type": "bug",
                "repo": "repo-rem",
                "file": "src/legacy.py",
                "line": 1,
                "issue": "Nitpicky edge case in untouched legacy file",
                "fix": "Refactor legacy",
            }
        ],
        mounted,
        "repo-rem",
        remediation_changed_files={"src/app.py"},
        prior_finding_files={"src/app.py"},
    )
    assert verdict == "approve"
    assert blocking == []
    assert rej is None
    assert len(non_blocking) == 1
    assert non_blocking[0]["remediation_scope"] == "untouched_file_deferred"
    assert non_blocking[0]["finding_id"]

    # Case B: Reviewer finds a genuine anchored `critical` security bug in untouched `src/legacy.py`.
    # MUST STILL BLOCK (zero compromise on critical/security cumulative authority)!
    verdict2, blocking2, _, _, _, rej2 = readonly_review.filter_readonly_findings(
        "reject",
        [
            {
                "severity": "critical",
                "defect_type": "security",
                "repo": "repo-rem",
                "file": "src/legacy.py",
                "line": 1,
                "issue": "Auth bypass allows cross-tenant write",
                "fix": "Verify tenant ownership",
            }
        ],
        mounted,
        "repo-rem",
        remediation_changed_files={"src/app.py"},
        prior_finding_files={"src/app.py"},
    )
    assert verdict2 == "reject"
    assert rej2 == "readonly_review_blocking_findings"
    assert len(blocking2) == 1

    # Case C: Reviewer finds a `high` regression inside the remediation-touched file `src/app.py`.
    # MUST STILL BLOCK!
    verdict3, blocking3, _, _, _, rej3 = readonly_review.filter_readonly_findings(
        "reject",
        [
            {
                "severity": "high",
                "defect_type": "regression",
                "repo": "repo-rem",
                "file": "src/app.py",
                "line": 1,
                "issue": "Remediation broke null check",
                "fix": "Handle None",
            }
        ],
        mounted,
        "repo-rem",
        remediation_changed_files={"src/app.py"},
        prior_finding_files={"src/other.py"},
    )
    assert verdict3 == "reject"
    assert rej3 == "readonly_review_blocking_findings"
    assert len(blocking3) == 1


def test_progressive_checkpoint_skips_small_changes_and_triggers_on_high_risk_surface(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-prog")
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
    ch = repo / "openspec" / "changes" / "prog-demo"
    (ch / "specs" / "core").mkdir(parents=True, exist_ok=True)
    (ch / "proposal.md").write_text("# Progressive Demo\n", encoding="utf-8")
    (ch / "tasks.md").write_text(
        "## 1. Wave 1\n- [ ] 1.1 Wave 1 core\n\n## 2. Wave 2\n- [ ] 2.1 Wave 2 follow-up\n",
        encoding="utf-8",
    )
    (ch / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n### Requirement: Core\nSystem SHALL work.\n\n#### Scenario: Works\n- WHEN run\n- THEN ok\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add progressive spec")
    base_sha = _git(repo, "rev-parse", "HEAD")

    db_path = tmp_path / "prog.db"
    launched = from_spec.launch_from_spec(
        repo_root=repo,
        change="prog-demo",
        test_cmd="true",
        generator="claude",
        verifier="codex",
        verifier_review="progressive",
        execution_runtime="local",
        yes=True,
        db_path=db_path,
        skip_preflight=True,
    )
    assert launched["ok"] is True
    store = KapiStore(db_path)
    g = launched["goal"]
    tasks = store.list_tasks(g["goal_id"])
    t1 = tasks[0]
    digest = g["contract"]["contract_digest"]

    # Small change in ordinary file -> should NOT trigger progressive checkpoint
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "small edit")
    small_sha = _git(repo, "rev-parse", "HEAD")

    should_small, reason_small, _ = review_plan.should_run_progressive_checkpoint(
        store, store.get_goal(g["goal_id"]), t1["task_id"], repo, small_sha
    )
    assert should_small is False
    assert reason_small == "below_threshold"

    # High-risk migration file with >=150 lines while wave 2 remains -> MUST trigger progressive checkpoint!
    (repo / "migrations").mkdir(exist_ok=True)
    (repo / "migrations" / "0001_schema.sql").write_text(
        "\n".join(f"CREATE TABLE t_{i} (id INTEGER PRIMARY KEY);" for i in range(170)) + "\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add schema migration")
    mig_sha = _git(repo, "rev-parse", "HEAD")

    should_mig, reason_mig, rev_base = review_plan.should_run_progressive_checkpoint(
        store, store.get_goal(g["goal_id"]), t1["task_id"], repo, mig_sha
    )
    assert should_mig is True
    assert reason_mig.startswith("high_risk_surface:")
    assert rev_base == base_sha

    # After 2 approved checkpoints, cap MUST prevent a 3rd intermediate checkpoint!
    for i in range(review_plan.MAX_PROGRESSIVE_CHECKPOINTS):
        store.record_event(
            g["goal_id"],
            "review.checkpoint_completed",
            {
                "contract_digest": digest,
                "candidate_sha": mig_sha,
                "verdict": "approve",
                "idx": i,
            },
        )
    should_capped, reason_capped, _ = review_plan.should_run_progressive_checkpoint(
        store, store.get_goal(g["goal_id"]), t1["task_id"], repo, mig_sha
    )
    assert should_capped is False
    assert reason_capped == "checkpoint_cap_reached"


# ---------------------------------------------------------------------------
# 4. G-PROV: Runtime resolution transparency & goal.provenance event
# ---------------------------------------------------------------------------


def test_from_spec_emits_runtime_resolution_and_goal_provenance_and_supports_progressive(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-prov")
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
    ch = repo / "openspec" / "changes" / "demo-v250"
    (ch / "specs" / "core").mkdir(parents=True, exist_ok=True)
    (ch / "proposal.md").write_text("# Demo v2.5.0\n", encoding="utf-8")
    (ch / "tasks.md").write_text("## 1. Core\n- [ ] 1.1 Implement core\n", encoding="utf-8")
    (ch / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n### Requirement: Core\nSystem SHALL work.\n\n#### Scenario: Works\n- WHEN run\n- THEN ok\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add spec")

    prev = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-v250",
        test_cmd="true",
        generator="claude",
        verifier="codex",
        verifier_review="progressive",
        execution_runtime="auto",
        yes=False,
        skip_preflight=True,
    )
    assert prev["ok"] is True
    assert prev["preview"]["verifier_review"] == "progressive"
    rt_res = prev["preview"]["runtime_resolution"]
    assert rt_res["requested_runtime"] == "auto"
    assert rt_res["resolved_runtime"] in ("local", "orca")
    assert rt_res["resolution_reason"]

    db_path = tmp_path / "prov.db"
    launched = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-v250",
        test_cmd="true",
        generator="claude",
        verifier="codex",
        verifier_review="progressive",
        execution_runtime="local",
        yes=True,
        db_path=db_path,
        skip_preflight=True,
    )
    assert launched["ok"] is True
    gid = launched["goal"]["goal_id"]
    assert launched["goal"]["verifier_review_mode"] == "milestone"
    assert launched["goal"]["contract"]["policy"]["verifier_review"] == "progressive"

    store = KapiStore(db_path)
    prov_evs = [e for e in store.list_events(gid, limit=50) if e["kind"] == "goal.provenance"]
    assert len(prov_evs) == 1
    p = prov_evs[0]["payload"]
    assert p["entrypoint"] == "goal.from_spec"
    assert p["kapi_version"]
    assert p["resolved_runtime"] == "local"
    assert p["resolution_reason"] == "explicit_local"
    assert p["verifier_review"] == "progressive"


def test_host_detect_environment_reports_orca_available_when_cli_installed() -> None:
    env = host.detect_environment(
        {"ANTIGRAVITY_CONVERSATION_ID": "conv-1"},
        which_fn=lambda exe: f"/usr/local/bin/{exe}" if exe in ("orca", "orca-ide") else None,
    )
    assert env["orca_cli_available"] is True
    assert env["orca_terminal_present"] is False
    assert env["available_runtimes"] == ["local", "orca"]
    assert env["recommended_runtime"] == "local"


# ---------------------------------------------------------------------------
# 5. Round-1 Audit Hardening & Surpass Upgrades (Buro + Codex Verified)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spoof_case",
    [
        "earlier_billable_error_overwritten_by_zero_result",
        "system_event_with_hidden_cost",
        "system_non_init_model",
        "assistant_thinking_block",
        "assistant_non_synthetic_model",
    ],
)
def test_claude_auth_anti_spoof_blocks_raw_stream_pre_dedup_bypass(tmp_path: Path, spoof_case: str) -> None:
    prof = _profiles()["claude"]
    events = [json.loads(ln) for ln in _claude_expired_oauth_stream().splitlines() if ln.strip()]
    if spoof_case == "earlier_billable_error_overwritten_by_zero_result":
        events[2]["session_id"] = "sess-1"
        events.insert(
            1,
            {
                "type": "error",
                "session_id": "sess-1",
                "total_cost_usd": 0.25,
                "usage": {"input_tokens": 5000, "output_tokens": 100},
                "error": "authentication_failed",
            },
        )
    elif spoof_case == "system_event_with_hidden_cost":
        events[0]["total_cost_usd"] = 0.05
    elif spoof_case == "system_non_init_model":
        events[0]["subtype"] = "status"
    elif spoof_case == "assistant_thinking_block":
        events[1]["message"]["content"].append({"type": "thinking", "thinking": "secret reasoning"})
    elif spoof_case == "assistant_non_synthetic_model":
        events[1]["message"]["model"] = "claude-opus-5-6"

    raw_stream = "\n".join(json.dumps(e) for e in events) + "\n"

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout=raw_stream, stderr="")

    res = router.dispatch_profile(prof, prompt="implement", cwd=tmp_path, runner=fake_runner)
    assert res.ok is False
    assert res.pre_inference_auth_failure is False
    assert res.usage_source != "zero_token_auth_error"


def test_remediation_history_picks_newest_final_ignores_intermediate_and_unreachable_sha(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-rem-hist")
    sha0 = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("VALUE = 10\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "c1")
    sha1 = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "other.py").write_text("OTHER = 20\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "c2")
    sha2 = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "legacy.py").write_text("LEGACY = 30\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "c3")
    sha3 = _git(repo, "rev-parse", "HEAD")

    store = KapiStore(tmp_path / "rem_hist.db")
    g = store.create_goal(
        repo_root=repo,
        title="rem hist",
        objective="test",
        oracle_cmd="true",
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
    )
    t_code = store.add_task(g["goal_id"], subject="wave1", description="code", kind="code")
    now_t = time.time()
    t_fin1 = {"task_id": "final-1"}
    t_fin2 = {"task_id": "final-2"}
    with store._tx() as conn:
        for tid, subj, desc in ((t_fin1["task_id"], "final1", sha1), (t_fin2["task_id"], "final2", sha2)):
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, goal_id, goal_revision, subject, description, kind, depends_on_json, write_scopes_json,
                    status, priority, retry_count, max_retries, created_at, updated_at
                ) VALUES (?, ?, 1, ?, ?, 'final', '[]', '["."]', 'pending', 100, 0, 3, ?, ?)
                """,
                (tid, g["goal_id"], subj, desc, now_t, now_t),
            )

    # Insert an intermediate code rejection FIRST (should NEVER be picked for final remediation!)
    a_code = store.reserve_attempt(
        goal_id=g["goal_id"],
        task_id=t_code["task_id"],
        provider="claude",
        model="claude-sonnet-4-6",
        estimated_max_usd=0.0,
        generator_vendor="anthropic:claude",
    )
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET status='rejected', candidate_commit=?, rejection_reason='readonly_review_blocking_findings', "
            "evidence_review_json=?, created_at=? WHERE attempt_id=?",
            (
                sha0,
                json.dumps({"status": "reject", "readonly_review": {"blocking": [{"file": "src/app.py", "line": 1, "issue": "code cp"}]}}),
                100.0,
                a_code["attempt_id"],
            ),
        )
    # Before any final rejection exists, extract_remediation_context MUST return None (ignoring code rejection!)
    assert review_plan.extract_remediation_context(store, g["goal_id"], repo, sha3) is None

    # Insert older final rejection (sha1) AND newer final rejection (sha2)
    a_f1 = store.reserve_attempt(
        goal_id=g["goal_id"],
        task_id=t_fin1["task_id"],
        provider="oracle",
        model="1",
        estimated_max_usd=0.0,
        generator_vendor="anthropic:claude",
    )
    a_f2 = store.reserve_attempt(
        goal_id=g["goal_id"],
        task_id=t_fin2["task_id"],
        provider="oracle",
        model="1",
        estimated_max_usd=0.0,
        generator_vendor="anthropic:claude",
    )
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET status='rejected', candidate_commit=?, rejection_reason='readonly_review_blocking_findings', "
            "evidence_review_json=?, created_at=? WHERE attempt_id=?",
            (
                sha1,
                json.dumps({"status": "reject", "readonly_review": {"blocking": [{"file": "src/app.py", "line": 1, "issue": "old final"}]}}),
                200.0,
                a_f1["attempt_id"],
            ),
        )
        conn.execute(
            "UPDATE attempts SET status='rejected', candidate_commit=?, rejection_reason='readonly_review_blocking_findings', "
            "evidence_review_json=?, created_at=? WHERE attempt_id=?",
            (
                sha2,
                json.dumps({"status": "reject", "readonly_review": {"blocking": [{"file": "src/other.py", "line": 1, "issue": "new final"}]}}),
                300.0,
                a_f2["attempt_id"],
            ),
        )

    ctx = review_plan.extract_remediation_context(store, g["goal_id"], repo, sha3)
    assert ctx is not None
    # MUST select NEWEST final rejection (sha2), NOT oldest (sha1)!
    assert ctx["prev_rejected_sha"] == sha2
    assert ctx["prior_finding_files"] == {"src/other.py"}
    assert ctx["remediation_changed_files"] == {"src/legacy.py"}

    # Unreachable prev SHA -> MUST return None so prompt and filter stay consistent!
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET candidate_commit=? WHERE attempt_id=?", ("deadbeef" * 5, a_f2["attempt_id"]))
    assert review_plan.extract_remediation_context(store, g["goal_id"], repo, sha3) is None


def test_remediation_filter_handles_mixed_medium_and_unnormalized_paths(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-norm")
    mounted = {"repo-norm": repo}

    # Mixed: 1 untouched-file `high` (deferred) + 1 normal `medium` advisory + raw_verdict="reject" -> MUST APPROVE!
    v1, b1, nb1, _, _, r1 = readonly_review.filter_readonly_findings(
        "reject",
        [
            {"severity": "high", "defect_type": "bug", "repo": "repo-norm", "file": "src/legacy.py", "line": 1, "issue": "untouched high", "fix": "x"},
            {"severity": "medium", "defect_type": "bug", "repo": "repo-norm", "file": "src/app.py", "line": 1, "issue": "minor suggestion", "fix": "y"},
        ],
        mounted,
        "repo-norm",
        remediation_changed_files={"src/app.py"},
        prior_finding_files=set(),
    )
    assert v1 == "approve" and b1 == [] and r1 is None and len(nb1) == 2

    # Unnormalized path `././src//app.py` with mismatched repo label -> MUST resolve to `src/app.py` and BLOCK!
    v2, b2, _, _, _, r2 = readonly_review.filter_readonly_findings(
        "reject",
        [
            {"severity": "high", "defect_type": "regression", "repo": "wrong", "file": "repo-norm/./src//app.py", "line": 1, "issue": "real regression", "fix": "fix"},
        ],
        mounted,
        "repo-norm",
        remediation_changed_files={"src/app.py"},
        prior_finding_files=set(),
    )
    assert v2 == "reject" and r2 == "readonly_review_blocking_findings" and len(b2) == 1


def test_progressive_checkpoint_unbounded_over_520_events_and_fails_safe_on_bad_sha(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-520")
    sha0 = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "c1")
    sha1 = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "c2")
    sha2 = _git(repo, "rev-parse", "HEAD")

    store = KapiStore(tmp_path / "ev520.db")
    g = store.create_goal(
        repo_root=repo,
        title="520 ev",
        objective="test",
        oracle_cmd="true",
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
    )
    gid = g["goal_id"]
    store.record_event(gid, "review.checkpoint_completed", {"contract_digest": "d1", "candidate_sha": sha1, "verdict": "approve"})
    store.record_event(gid, "review.checkpoint_completed", {"contract_digest": "d1", "candidate_sha": sha2, "verdict": "approve"})
    # Insert 520 unrelated noise events AFTER the checkpoints
    with store._tx() as conn:
        for i in range(520):
            store._append_event(conn, gid, "host.viewed", {"i": i})

    # Unbounded query MUST still see BOTH checkpoints and return NEWEST sha2!
    last_sha, count = store.get_progressive_checkpoint_state(gid, contract_base_sha=sha0, contract_digest="d1")
    assert count == 2
    assert last_sha == sha2

    # Failed git diff --numstat (nonexistent SHA) MUST return None (fail-safe)
    assert review_plan._diff_numstat_metrics(repo, "0" * 40, sha2) is None


def test_reclaim_monotonic_tiebreak_and_large_file_tail_digest_and_missing_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-tie")
    big = repo / "src" / "big.py"
    big.write_text("A" * 70_000 + "TAIL_V1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add big")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Editing past 64 KiB with identical total byte length MUST change digest!
    d1 = lease_policy.compute_worktree_content_digest(repo, base_sha, attempt_id="att-1")
    big.write_text("A" * 70_000 + "TAIL_V2\n", encoding="utf-8")
    d2 = lease_policy.compute_worktree_content_digest(repo, base_sha, attempt_id="att-1")
    assert d1 is not None and d2 is not None and d1 != d2

    # Missing worktree MUST raise worktree_progress_unavailable on heartbeat_attempt!
    store = KapiStore(tmp_path / "tie.db")
    g = store.create_goal(
        repo_root=repo,
        title="tie",
        objective="test",
        oracle_cmd="true",
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
    )
    t1 = store.add_task(g["goal_id"], subject="t1", description="work")
    co1 = host_driver.checkout_task(
        store, g["goal_id"], task_id=t1["task_id"], caller_host="agy", profiles=_profiles(), worktree_base=tmp_path / "wts"
    )
    # Fail first attempt and create a second attempt with IDENTICAL created_at timestamp
    store.fail_attempt(attempt_id=co1["attempt_id"], reason="retry", actual_usd=0.0)
    co2 = host_driver.checkout_task(
        store, g["goal_id"], task_id=t1["task_id"], caller_host="agy", profiles=_profiles(), worktree_base=tmp_path / "wts"
    )
    same_ts = time.time() - 50.0
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET created_at=? WHERE attempt_id IN (?, ?)", (same_ts, co1["attempt_id"], co2["attempt_id"]))
        conn.execute("UPDATE attempts SET lease_expires_at=? WHERE attempt_id=?", (time.time() - 10.0, co2["attempt_id"]))

    # Newer attempt (higher rowid) with identical created_at MUST reclaim cleanly!
    rec = store.reclaim_host_native_lease(co2["attempt_id"], co2["lease_token"], extend_sec=1800.0)
    assert rec["attempt_id"] == co2["attempt_id"]

    # Point worktree_path to nonexistent dir -> heartbeat_attempt MUST fail closed!
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET worktree_path=? WHERE attempt_id=?", (str(tmp_path / "does-not-exist"), co2["attempt_id"]))
    with pytest.raises(ConflictError, match="worktree_progress_unavailable"):
        host_driver.heartbeat_attempt(store, g["goal_id"], co2["attempt_id"], co2["lease_token"])


def test_surpass_changed_test_coverage_guard_and_gate_auto_runs_uncovered_pytest(tmp_path: Path) -> None:
    from kapi.v3 import gate

    # Pure detector matches Luna's exact failure mode
    uncov = review_plan.detect_uncovered_changed_tests(
        ["agent_server/tools/kb_retrieve/browse.py", "tests/test_kb_l0_l1_scoped_and_sleep_obs.py"],
        ["uv run --extra dev pytest -q tests/test_luna_secretary_phase1.py tests/test_luna_secretary_phase2.py"],
    )
    assert uncov == ["tests/test_kb_l0_l1_scoped_and_sleep_obs.py"]
    # Broad pytest run covers all tests
    assert review_plan.detect_uncovered_changed_tests(["tests/test_new.py"], ["uv run pytest -q"]) == []

    # End-to-end kapi gate: `.kapi/verify.toml` pins only `tests/test_old.py`, PR adds FAILING `tests/test_new_feature.py`.
    # Kapi gate MUST auto-execute `tests/test_new_feature.py` in clean checkout and REJECT the PR!
    repo = _init_repo(tmp_path, "repo-luna-gate")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_old.py").write_text("def test_old(): assert True\n", encoding="utf-8")
    (repo / ".kapi").mkdir(exist_ok=True)
    (repo / ".kapi" / "verify.toml").write_text(
        '[verify]\ntest = "pytest -q tests/test_old.py"\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base with narrow verify.toml")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "tests" / "test_new_feature.py").write_text("def test_new_broken(): assert 1 == 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add broken new test omitted by verify.toml")

    res_fail = gate.run_gate(repo, base_ref=base_sha)
    assert res_fail["passed"] is False
    assert res_fail["auto_ran_changed_tests"] == ["tests/test_new_feature.py"]
    assert any(c["id"] == "recipe:auto-changed-tests" and c["passed"] is False for c in res_fail["checks"])

    # Fix the new test -> kapi gate auto-runs it and PASSES!
    (repo / "tests" / "test_new_feature.py").write_text("def test_new_fixed(): assert 1 == 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fix new test")
    res_pass = gate.run_gate(repo, base_ref=base_sha)
    assert res_pass["passed"] is True
    assert res_pass["auto_ran_changed_tests"] == ["tests/test_new_feature.py"]
    assert any(c["id"] == "recipe:auto-changed-tests" and c["passed"] is True for c in res_pass["checks"])


def test_surpass_risk_adaptive_effort_sibling_prompt_and_dual_lens_deep_review(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-surpass-rev")
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "browse.py").write_text("def get_doc():\n    return 1\n\ndef get_outline():\n    return 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add browse.py")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    profs = _profiles()
    seen_prompts: list[str] = []

    def dual_lens_runner(*, prompt: str, **kwargs: Any) -> str:
        seen_prompts.append(prompt)
        if "Defensive Authorization, Fail-Open & Sibling-Invariant Sweep" in prompt:
            return json.dumps(
                {
                    "verdict": "reject",
                    "summary": "Found sibling fail-open",
                    "findings": [
                        {
                            "severity": "high",
                            "defect_type": "security",
                            "repo": "repo-surpass-rev",
                            "file": "src/browse.py",
                            "line": 4,
                            "issue": "Sibling get_outline fails open when rev_store is None",
                            "fix": "Fail closed on None rev_store",
                        }
                    ],
                }
            )
        return json.dumps(
            {
                "verdict": "approve",
                "summary": "Spec logic looks fine",
                "findings": [],
            }
        )

    rr = readonly_review.run_readonly_review(
        title="Surpass Deep Review",
        objective="Check browse.py",
        candidates=[
            readonly_review.RepoCandidate(
                repo_key="repo-surpass-rev",
                repo_root=repo,
                base_sha=base_sha,
                candidate_sha=cand_sha,
            )
        ],
        verifier_profile=profs["codex"],
        generator_profile=profs["claude"],
        review_runner=dual_lens_runner,
        reasoning_effort="auto",
        deep_review=True,
    )
    # Auto-escalated to high effort because `browse.py` is a high-risk retrieval/access surface!
    assert rr.reasoning_effort == "high"
    assert "src/browse.py" in rr.high_risk_files
    assert rr.lenses_run == ["correctness", "adversarial_security"]
    assert len(seen_prompts) == 2
    assert all("Sibling-Invariant Sweep" in p and "Fail-Open & Silent-Fallback Audit" in p for p in seen_prompts)
    # Fail-closed merge: Lens 1 approved, Lens 2 caught sibling security bug -> FINAL VERDICT = REJECT!
    assert rr.verdict == "reject"
    assert len(rr.blocking) == 1
    assert rr.blocking[0]["lens"] == "adversarial_security"


# ---------------------------------------------------------------------------
# 6. Round-2 Audit Regression Suite (Every Codex & Buro P1 Verified)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "r2_spoof",
    [
        "earlier_tokens_input",
        "earlier_billing_cost",
        "earlier_error_usage",
        "earlier_num_turns_3",
    ],
)
def test_round2_pre_inference_auth_blocks_nested_tokens_billing_and_turns(tmp_path: Path, r2_spoof: str) -> None:
    prof = _profiles()["claude"]
    events = [json.loads(ln) for ln in _claude_expired_oauth_stream().splitlines() if ln.strip()]
    events[2]["session_id"] = "sess-r2"
    extra_ev: dict[str, Any] = {"type": "error", "session_id": "sess-r2", "error": "authentication_failed"}
    if r2_spoof == "earlier_tokens_input":
        extra_ev["tokens"] = {"input": 1200, "output": 20}
    elif r2_spoof == "earlier_billing_cost":
        extra_ev["billing"] = {"total_cost_usd": 0.10}
    elif r2_spoof == "earlier_error_usage":
        extra_ev["error"] = {"message": "authentication_failed", "usage": {"input_tokens": 123}}
    elif r2_spoof == "earlier_num_turns_3":
        extra_ev["num_turns"] = 3
    events.insert(1, extra_ev)
    raw_stream = "\n".join(json.dumps(e) for e in events) + "\n"

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout=raw_stream, stderr="")

    res = router.dispatch_profile(prof, prompt="implement", cwd=tmp_path, runner=fake_runner)
    assert res.ok is False
    assert res.pre_inference_auth_failure is False
    assert res.usage_source != "zero_token_auth_error"


def test_round2_invalid_prior_review_excluded_and_canonical_paths_persist_across_rounds(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-r2-rem")
    sha1 = _git(repo, "rev-parse", "HEAD")
    store = KapiStore(tmp_path / "r2_rem.db")
    g = store.create_goal(
        repo_root=repo,
        title="r2 rem",
        objective="test",
        oracle_cmd="true",
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
    )
    now_t = time.time()
    with store._tx() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, goal_id, goal_revision, subject, description, kind, depends_on_json, write_scopes_json,
                status, priority, retry_count, max_retries, created_at, updated_at
            ) VALUES ('final-mut', ?, 1, 'final', ?, 'final', '[]', '["."]', 'pending', 100, 0, 3, ?, ?)
            """,
            (g["goal_id"], sha1, now_t, now_t),
        )
    att = store.reserve_attempt(
        goal_id=g["goal_id"],
        task_id="final-mut",
        provider="oracle",
        model="1",
        estimated_max_usd=0.0,
        generator_vendor="anthropic:claude",
    )
    # Prior rejection due to checkout mutation (no trustworthy blocking findings) MUST NOT activate remediation mode!
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET status='rejected', candidate_commit=?, rejection_reason='readonly_review_checkout_mutated', "
            "evidence_review_json=? WHERE attempt_id=?",
            (sha1, json.dumps({"status": "reject", "rejection_reason": "readonly_review_checkout_mutated", "readonly_review": {"blocking": []}}), att["attempt_id"]),
        )
    assert review_plan.extract_remediation_context(store, g["goal_id"], repo, sha1) is None

    # Canonical path persistence across 2 rounds: mismatched repo + messy path stored canonically -> blocks on round 2!
    mounted = {"repo-r2-rem": repo}
    v1, b1, _, _, _, _ = readonly_review.filter_readonly_findings(
        "reject",
        [{"severity": "high", "defect_type": "bug", "repo": "wrong-label", "file": "repo-r2-rem/./src//app.py", "line": 1, "issue": "bug1", "fix": "fix1"}],
        mounted,
        "repo-r2-rem",
    )
    assert v1 == "reject" and len(b1) == 1
    assert b1[0]["repo"] == "repo-r2-rem"
    assert b1[0]["file"] == "src/app.py"
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET rejection_reason='readonly_review_blocking_findings', evidence_review_json=? WHERE attempt_id=?",
            (json.dumps({"status": "reject", "rejection_reason": "readonly_review_blocking_findings", "readonly_review": {"blocking": b1}}), att["attempt_id"]),
        )
    ctx = review_plan.extract_remediation_context(store, g["goal_id"], repo, sha1)
    assert ctx is not None
    assert ctx["prior_finding_files"] == {"src/app.py"}


def test_round2_changed_test_detector_per_language_node_selector_conftest_and_deep_guard(tmp_path: Path) -> None:
    from kapi.v3 import gate

    # 1. Supporting fixture/conftest files MUST NOT be classified as collectible test modules (avoids pytest exit 5!)
    assert review_plan.detect_uncovered_changed_tests(
        ["tests/conftest.py", "tests/__init__.py", "tests/helpers.py"],
        ["pytest -q tests/test_a.py"],
    ) == []
    # 2. Broad `npm test` MUST NOT mask uncovered Python test `tests/test_b.py`!
    assert review_plan.detect_uncovered_changed_tests(
        ["tests/test_b.py"],
        ["pytest tests/test_a.py", "npm test"],
    ) == ["tests/test_b.py"]
    # 3. Pytest node selector `tests/test_b.py::test_a` MUST NOT claim whole-file coverage!
    assert review_plan.detect_uncovered_changed_tests(
        ["tests/test_b.py"],
        ["pytest tests/test_b.py::test_a"],
    ) == ["tests/test_b.py"]
    # 4. Leading `./` prefix normalized cleanly
    assert review_plan.detect_uncovered_changed_tests(
        ["tests/test_b.py"],
        ["pytest ./tests/test_a.py"],
    ) == ["tests/test_b.py"]
    assert review_plan.detect_uncovered_changed_tests(
        ["tests/test_a.py"],
        ["pytest ./tests/test_a.py"],
    ) == []

    # 5. `kapi gate --deep` with `--review off` MUST fail closed!
    repo = _init_repo(tmp_path, "repo-deep-guard")
    with pytest.raises(ValueError, match="gate_deep_review_requires_review_engine"):
        gate.run_gate(repo, review_engine="off", deep_review=True)

    # 6. Parallel dual-lens review MUST pass distinct `schema_path` to each concurrent lens!
    (repo / "src" / "auth.py").write_text("AUTH = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add auth")
    base_sha = _git(repo, "rev-parse", "HEAD~1")
    cand_sha = _git(repo, "rev-parse", "HEAD")
    seen_schemas: list[Path] = []

    def lens_spy(*, schema_path: Path, **kwargs: Any) -> str:
        seen_schemas.append(schema_path)
        return json.dumps({"verdict": "approve", "summary": "ok", "findings": []})

    rr = readonly_review.run_readonly_review(
        title="iso schemas",
        objective="check isolation",
        candidates=[readonly_review.RepoCandidate(repo_key="repo-deep-guard", repo_root=repo, base_sha=base_sha, candidate_sha=cand_sha)],
        verifier_profile=_profiles()["codex"],
        generator_profile=_profiles()["claude"],
        review_runner=lens_spy,
        deep_review=True,
    )
    assert rr.verdict == "approve"
    assert len(seen_schemas) == 2
    assert seen_schemas[0] != seen_schemas[1]
