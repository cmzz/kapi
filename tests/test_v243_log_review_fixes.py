"""Regression & adversarial tests for Kapi v2.4.3 (Log-Review Core Fixes).

Locks down all 4 production friction points uncovered in the 2026-12-28 log audit AND
all Round-1 Buro + Codex security/concurrency findings:
1. Remediation-limit exhaustion surfaces `remediation_limit_reached` + pending `human_approvals`
   row in Hub/Inbox, requires AFFIRMATIVE approval (rejecting blocks expansion!), bumps revision,
   counts remediation events unbounded (>100 events), and is idempotent across default `resume_goal=True`.
2. `from_spec.parse_spec_tasks_dag` parses full explicit section-level `Depends on:` clauses
   (`Section 1 and Section 2`, `Sections 1, 2, and 3`, `Depends on: -`, completed upstream sections)
   and fails closed on ranges, unresolved refs, self-refs, and cycles.
3. Non-auth CLI worker failures redact secrets BEFORE truncation into separate `diagnostic_tail`
   (never polluting `ExecutionResult.error` or spoofing `budget_violation`), and surface redacted
   root-cause attempt failures inside `planner_unavailable` blocked messages.
4. `kapi gc --include-stale-active` rejects negative/NaN thresholds, atomically claims stale
   attempts in SQLite before deletion (closing lease-reclamation races), respects `--include-paused`
   for `.host-scratch`, and unconditionally protects `worktree_locked` (`fenced_unknown`) even
   after quarantine transitions the attempt to terminal `'failed'`.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from kapi.v3 import daemon, from_spec, gc, router
from kapi.v3.store import ConflictError, KapiStore


def _make_git_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "Kapi Test"],
        ["config", "user.email", "kapi@test.local"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"], check=True, capture_output=True)
    return repo


# ── Fix #1: Remediation Limit Exhaustion -> Real Hub/Inbox Approval ──────


def test_final_rejection_at_remediation_limit_requires_affirmative_approval_and_is_idempotent(
    tmp_path: Path,
) -> None:
    repo = _make_git_repo(tmp_path, "rem_limit_repo")
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        repo_root=repo, title="rem limit", objective="inbox visibility", oracle_cmd="true",
        base_branch="main", generator_profile="claude", verifier_profile="codex",
        budget_policy="observe", target_metric=10.0, request_id="req-rem-1",
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="code", description="work")
    t_fin_id = "final-rem-limit-test"
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, goal_id, goal_revision, kind, subject, description, depends_on_json, write_scopes_json, "
            "scenario_ids_json, priority, max_retries, retry_count, status, revision, created_at, updated_at) "
            "VALUES (?, ?, 1, 'final', 'Full acceptance', 'c1', '[]', '[]', '[]', 1000, 1, 0, 'pending', 1, ?, ?)",
            (t_fin_id, gid, time.time(), time.time()),
        )
    a_host = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="claude", model="claude",
        base_commit="abc", estimated_max_usd=0.0, lease_ttl_sec=600.0,
    )
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET external_kind='host_native' WHERE attempt_id=?", (a_host["attempt_id"],))
    store.record_attempt_committed(
        attempt_id=a_host["attempt_id"], lease_token=a_host["lease_token"],
        candidate_commit="c1", artifact_hash="h1", actual_usd=0.0,
    )
    store.finalize_attempt_verification(
        attempt_id=a_host["attempt_id"], passed=True, metric_value=1.0, oracle_version="1", receipt={"passed": True},
    )

    # Seed 3 prior remediation.added events PLUS >110 filler events to prove unbounded count_events!
    with store._tx() as conn:
        for i in range(1, 4):
            store._append_event(
                conn, gid, "remediation.added",
                {"source_attempt_id": f"att-old-{i}", "findings_digest": f"dig-{i}", "remediation_index": i, "max_remediations": 3, "task_ids": [f"t-{i}"]},
            )
        for j in range(115):
            store._append_event(conn, gid, "heartbeat.noop", {"i": j})

    # 4th final attempt rejected -> MUST set remediation_limit_reached + create pending blocked_escalation approval!
    a_fin = store.reserve_attempt(
        goal_id=gid, task_id=t_fin_id, provider="oracle", model="1",
        base_commit="c1", estimated_max_usd=0.0, lease_ttl_sec=600.0,
    )
    store.record_attempt_committed(
        attempt_id=a_fin["attempt_id"], lease_token=a_fin["lease_token"],
        candidate_commit="c1", artifact_hash="h1", actual_usd=0.0,
    )
    store.finalize_attempt_verification(
        attempt_id=a_fin["attempt_id"], passed=False, metric_value=None, oracle_version="1",
        receipt={"passed": False}, rejection_reason="readonly_review_blocking_findings",
    )
    g_after = store.get_goal(gid)
    assert g_after["phase"] == "needs_human"
    assert g_after["blocked_code"] == "remediation_limit_reached"
    pending_aprs = store.list_approvals(gid, status="pending")
    assert len(pending_aprs) == 1
    assert pending_aprs[0]["details"]["used_remediations"] == 3

    # Codex P1-01: REJECTING the escalation approval MUST forbid remediation expansion — EVEN after manual resume!
    store.decide_approval(pending_aprs[0]["approval_id"], decision="rejected", note="stop here", resume_goal=False)
    store.update_goal_phase(gid, expected_revision=int(store.get_goal(gid)["revision"]), phase="active")
    with pytest.raises(ConflictError, match="remediation_expansion_not_approved"):
        store.add_remediation_tasks(
            gid, source_attempt_id=a_fin["attempt_id"],
            tasks=[{"subject": "fix4", "description": "should fail even after manual resume"}],
            max_remediations=4,
        )

    # Codex P1-02 + P1-03: Daemon replan sees all 3 remediation events despite >110 newer events, creates
    # fresh escalation approval, and after human approves with default resume_goal=True, a subsequent
    # daemon tick does NOT recreate a duplicate pending approval!
    with store._tx() as conn:
        conn.execute(
            "UPDATE goals SET phase='active', blocked_code=NULL, contract_json=? WHERE goal_id=?",
            (json.dumps({"coverage_mode": "command_gate"}), gid),
        )
    prof = router.ModelProfile(
        name="claude-t", vendor="anthropic", adapter="cli", tier="premium",
        model="claude-sonnet-4-6", input_usd_per_1m=3.0, output_usd_per_1m=15.0,
    )
    res_esc = daemon._try_autonomous_replan(
        store, store.get_goal(gid), prof, "tasks_exhausted",
        known_task_ids={t1["task_id"], t_fin_id}, max_replans=1,
        replan_fn=lambda *_a, **_kw: [], dispatch_fn=router.dispatch_profile,
    )
    assert res_esc is not None and res_esc["reason"] == "remediation_limit_reached"
    apr2 = store.list_approvals(gid, status="pending")[0]
    store.decide_approval(apr2["approval_id"], decision="approved", note="allow 4th pass", resume_goal=True)
    # Simulate daemon tick firing before operator runs add-remediation: MUST NOT recreate pending approval!
    res_again = daemon._try_autonomous_replan(
        store, store.get_goal(gid), prof, "tasks_exhausted",
        known_task_ids={t1["task_id"], t_fin_id}, max_replans=1,
        replan_fn=lambda *_a, **_kw: [], dispatch_fn=router.dispatch_profile,
    )
    assert res_again is not None and res_again["reason"] == "remediation_limit_reached"
    assert store.list_approvals(gid, status="pending") == []

    # Operator can now add 4th remediation with --max-remediations 4 cleanly!
    with store._tx() as conn:
        conn.execute("UPDATE goals SET contract_json=NULL WHERE goal_id=?", (gid,))
    r4 = store.add_remediation_tasks(
        gid, source_attempt_id=a_fin["attempt_id"],
        tasks=[{"subject": "fix4", "description": "fix remaining 3 findings"}],
        max_remediations=4,
    )
    assert r4["ok"] is True and r4["remediation_index"] == 4
    assert store.get_goal(gid)["phase"] == "active"

    # Buro #2: Hitting max_remediations in add_remediation_tasks MUST bump goal revision!
    rev_before_lim = int(store.get_goal(gid)["revision"])
    with pytest.raises(ConflictError, match="remediation_limit_reached:4"):
        store.add_remediation_tasks(
            gid, source_attempt_id=a_fin["attempt_id"],
            tasks=[{"subject": "fix5", "description": "exceeds cap"}],
            max_remediations=4,
        )
    assert int(store.get_goal(gid)["revision"]) == rev_before_lim + 1


# ── Fix #2: Section-Level `Depends on: Section N` DAG Parsing ────────────


def test_from_spec_section_heading_depends_on_unlocks_parallel_waves_and_fails_closed() -> None:
    tasks_md = """
## 1. Three-Dialect Schema & Ports
- [ ] 1.1 Define schema contracts

## 2. Portable Repositories (Depends on: Section 1)
- [ ] 2.1 Implement repositories

## 3. REST API Routes (Depends on: Section 2)
- [ ] 3.1 Wire routes

## 4. Bounded MCP Expansion (Depends on: Section 3; parallelizable with Section 5)
- [ ] 4.1 Expand MCP tools

## 5. Linear-Grade Web UI (Depends on: Section 3, parallelizable with Section 4)
- [ ] 5.1 Build IssuesPage UI

## 6. Comprehensive Test Suites (Depends on: Section 4; Depends on: Section 5)
- [ ] 6.1 Run 3-dialect parity tests

## 7. Release Polish (Depends on: Sections 1, 2, and Section 6)
- [ ] 7.1 Final polish
"""
    batched = from_spec.parse_spec_tasks_dag(tasks_md, change="linear-loop", batch_by_section=True)
    by_prefix = {t["section"].split(".", 1)[0].strip(): t for t in batched}
    k1, k2, k3, k4, k5, k6 = (by_prefix[str(i)]["task_key"] for i in range(1, 7))
    assert by_prefix["1"]["depends_on"] == []
    assert by_prefix["2"]["depends_on"] == [k1]
    assert by_prefix["3"]["depends_on"] == [k2]
    assert by_prefix["4"]["depends_on"] == [k3]
    assert by_prefix["5"]["depends_on"] == [k3]
    assert set(by_prefix["6"]["depends_on"]) == {k4, k5}
    assert set(by_prefix["7"]["depends_on"]) == {k1, k2, k6}

    # Explicit `Depends on: -` and all-done upstream Section 1 preserve parallelism!
    indep_md = """
## 1. Completed Foundation
- [x] 1.1 Done

## 2. Track A (Depends on: Section 1)
- [ ] 2.1 Do A

## 3. Track B (Depends on: Section 1)
- [ ] 3.1 Do B

## 4. Track C (Depends on: -)
- [ ] 4.1 Do C
"""
    indep = from_spec.parse_spec_tasks_dag(indep_md, change="indep", batch_by_section=True)
    assert all(t["depends_on"] == [] for t in indep)

    # Invalid range, unresolved ref, self-ref, and cyclic headings MUST fail closed!
    for bad_md, err_pat in (
        ("## 1. A\n- [ ] 1.1 a\n## 2. B\n- [ ] 2.1 b\n## 3. C (Depends on: Sections 1-2)\n- [ ] 3.1 c\n", "from_spec_invalid_section_dependency"),
        ("## 1. A\n- [ ] 1.1 a\n## 2. B (Depends on: Section 1 & 99)\n- [ ] 2.1 b\n", "from_spec_unresolved_section_dependency"),
        ("## 1. A\n- [ ] 1.1 a\n## 2. B (Depends on: Section 2)\n- [ ] 2.1 b\n", "from_spec_self_section_dependency"),
        ("## 1. A (Depends on: Section 2)\n- [ ] 1.1 a\n## 2. B (Depends on: Section 1)\n- [ ] 2.1 b\n", "from_spec_dependency_cycle"),
    ):
        with pytest.raises(ValueError, match=err_pat):
            from_spec.parse_spec_tasks_dag(bad_md, change="bad", batch_by_section=True)


# ── Fix #3: Redacted Separate Diagnostic Channel + No Budget Spoofing ────


def test_cli_failure_redacts_secrets_and_never_spoofs_budget_violation_classifier(tmp_path: Path) -> None:
    secret_val = "sk-proj-SECRETTOKEN1234567890ABCDEF123456"
    fake_cli = tmp_path / "fake-claude"
    fake_cli.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"--help\" ]; then\n"
        "  echo 'usage: fake-claude --print --model --output-format'\n"
        "  exit 0\n"
        "fi\n"
        "echo '{\"type\":\"result\",\"is_error\":true,\"result\":\"generic worker fail\"}'\n"
        f"echo 'budget cap exceeded Authorization: Bearer {secret_val}' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    prof = router.ModelProfile(
        name="claude-diag", vendor="anthropic", adapter="cli", tier="premium",
        model="claude-sonnet-4-6", input_usd_per_1m=3.0, output_usd_per_1m=15.0,
        cli_bin=str(fake_cli), cli_args=("--output-format", "stream-json"), protocol="claude",
    )
    exec_res = router.dispatch_profile(prof, prompt="hi", cwd=tmp_path, timeout_sec=10)
    assert exec_res.ok is False
    # Codex P1-07 / Buro #7: ExecutionResult.error stays machine-readable (no budget phrase injection!)
    assert exec_res.error == "worker_reported_failure"
    assert "budget cap exceeded" not in exec_res.error.lower()
    # Codex P1-06 / Buro #6: diagnostic_tail is redacted BEFORE truncation/persistence!
    assert secret_val not in exec_res.diagnostic_tail
    assert "[redacted]" in exec_res.diagnostic_tail

    # Verify daemon._try_autonomous_replan surfaces redacted root-cause attempt failure
    repo = _make_git_repo(tmp_path, "planner_msg_repo")
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        repo_root=repo, title="diag", objective="surface root cause", oracle_cmd="true",
        base_branch="main", generator_profile="claude", verifier_profile="codex",
        budget_policy="observe", request_id="req-diag-1",
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="work", max_retries=1)
    att = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="claude", model="claude",
        base_commit="abc", estimated_max_usd=0.0, lease_ttl_sec=600.0,
    )
    store.fail_attempt(
        attempt_id=att["attempt_id"],
        reason=f"worker_reported_failure: upstream 503 api_key={secret_val}",
        actual_usd=0.0,
    )
    with store._tx() as conn:
        conn.execute("UPDATE goals SET contract_json=? WHERE goal_id=?", (json.dumps({"coverage_mode": "command_gate"}), gid))
    replan_res = daemon._try_autonomous_replan(
        store, store.get_goal(gid), prof, "tasks_exhausted",
        known_task_ids={t1["task_id"]}, max_replans=1,
        replan_fn=lambda *_a, **_kw: [], dispatch_fn=router.dispatch_profile,
    )
    assert replan_res is not None and replan_res["reason"] == "planner_unavailable"
    msg = str(store.get_goal(gid)["blocked_message"])
    assert att["attempt_id"] in msg and secret_val not in msg


# ── Fix #4: GC --include-stale-active Fail-Closed Guards & Atomic Claim ──


def test_gc_include_stale_active_atomic_claim_threshold_validation_and_fenced_lock(tmp_path: Path) -> None:
    kapi_home = tmp_path / "kapi_home"
    # Codex P1-10 / Buro #8: reject NaN, negative, and zero stale_lease_hours / negative older_than_hours!
    for bad_s in (float("nan"), -1.0, 0.0):
        with pytest.raises(ValueError):
            gc.run_gc(kapi_home=kapi_home, stale_lease_hours=bad_s)
    for bad_o in (float("nan"), -2.0):
        with pytest.raises(ValueError):
            gc.run_gc(kapi_home=kapi_home, older_than_hours=bad_o)

    v3_root = kapi_home / "v3" / "repo-slug"
    v3_root.mkdir(parents=True)
    db_path = v3_root / "custom-store.db"
    repo = _make_git_repo(tmp_path, "gc_repo")
    store = KapiStore(db_path)
    goal = store.create_goal(
        repo_root=repo, title="gc stale", objective="zombie cleanup", oracle_cmd="true",
        base_branch="main", generator_profile="claude", verifier_profile="codex",
        budget_policy="observe", max_concurrency=4, request_id="req-gc-1",
    )
    gid = goal["goal_id"]
    t_zombie = store.add_task(gid, subject="zombie", description="old expired lease", write_scopes=["z.py"])
    t_live = store.add_task(gid, subject="live", description="active lease", write_scopes=["l.py"])
    t_cand = store.add_task(gid, subject="cand", description="expired but has candidate", write_scopes=["c.py"])
    t_fenced = store.add_task(gid, subject="fenced", description="real quarantined fenced_unknown", write_scopes=["k.py"])

    # Second goal in paused phase to verify --include-stale-active does NOT delete paused scratch!
    g_paused = store.create_goal(
        repo_root=repo, title="paused goal", objective="keep paused", oracle_cmd="true",
        base_branch="main", generator_profile="claude", verifier_profile="codex",
        budget_policy="observe", request_id="req-gc-paused",
    )
    t_paused = store.add_task(g_paused["goal_id"], subject="p1", description="paused work")

    now = time.time()
    old_exp = now - 36 * 3600.0

    def _seed_att(
        target_gid: str, task_id: str, *, exp: float, has_cand: bool = False, real_quarantine: bool = False, reserve_usd: float = 0.0
    ) -> tuple[str, Path, Path]:
        att = store.reserve_attempt(
            goal_id=target_gid, task_id=task_id, provider="claude", model="claude",
            base_commit="abc", estimated_max_usd=reserve_usd, lease_ttl_sec=600.0,
        )
        aid = att["attempt_id"]
        wt = kapi_home / "v3-worktrees" / target_gid / aid
        wt.mkdir(parents=True)
        (wt / "dummy.txt").write_text("payload", encoding="utf-8")
        sc_dir = v3_root / ".host-scratch"
        sc_dir.mkdir(parents=True, exist_ok=True)
        sc_file = sc_dir / f"{aid}.json"
        sc_file.write_text(json.dumps({"scratch_dir": str(tmp_path / f"sc-{aid}")}), encoding="utf-8")
        with store._tx() as conn:
            conn.execute(
                "UPDATE attempts SET status='running', lease_expires_at=?, worktree_path=?, candidate_commit=? WHERE attempt_id=?",
                (exp, str(wt), "deadbeef" if has_cand else None, aid),
            )
        if real_quarantine:
            store.create_external_dispatch(
                attempt_id=aid, goal_id=target_gid, backend="orca",
                request_id=f"req-lock-{aid}", run_id="run-1", coordinator_handle="term-1",
            )
            # Real quarantine transitions attempt to TERMINAL 'failed' while setting worktree_locked=1!
            store.quarantine_external_attempt(
                goal_id=target_gid, attempt_id=aid, reason="stop_unknown", stop_evidence="stop_unknown", timed_out=False,
            )
            # Restore goal to active for the rest of the test
            with store._tx() as conn:
                conn.execute("UPDATE goals SET phase='active', blocked_code=NULL WHERE goal_id=?", (target_gid,))
                conn.execute("UPDATE human_approvals SET status='approved' WHERE goal_id=?", (target_gid,))
        return aid, wt, sc_file

    aid_zombie, wt_zombie, sc_zombie = _seed_att(gid, t_zombie["task_id"], exp=old_exp, reserve_usd=2.5)
    _, wt_live, sc_live = _seed_att(gid, t_live["task_id"], exp=now + 600.0)
    _, wt_cand, sc_cand = _seed_att(gid, t_cand["task_id"], exp=old_exp, has_cand=True)
    aid_fenced, wt_fenced, sc_fenced = _seed_att(gid, t_fenced["task_id"], exp=old_exp, real_quarantine=True)
    _, wt_paused, sc_paused = _seed_att(g_paused["goal_id"], t_paused["task_id"], exp=old_exp)
    store.update_goal_phase(g_paused["goal_id"], expected_revision=int(store.get_goal(g_paused["goal_id"])["revision"]), phase="paused", blocked_code="manual_pause")

    # Confirm real quarantine set terminal status='failed' AND worktree_locked=1
    assert store.get_attempt(aid_fenced)["status"] == "failed"
    assert store.is_worktree_locked(aid_fenced) is True

    # 1. Dry-run with include_stale_active=True MUST NOT list locked fenced_unknown in candidates!
    dry_stale = gc.run_gc(kapi_home=kapi_home, apply=False, include_stale_active=True, stale_lease_hours=24.0)
    cand_paths = {c["path"] for c in dry_stale["candidates"]}
    assert str(wt_fenced) not in cand_paths and str(sc_fenced) not in cand_paths
    assert str(wt_zombie) in cand_paths

    # 2. Apply with include_stale_active=True reclaims zombie, transitions it to timed_out,
    #    releases task ownership back to pending, AND releases its $2.50 budget reservation!
    res = gc.run_gc(kapi_home=kapi_home, apply=True, include_stale_active=True, stale_lease_hours=24.0)
    assert res["summary"]["deleted_count"] >= 1
    assert not wt_zombie.exists() and not sc_zombie.exists()
    z_att = store.get_attempt(aid_zombie)
    assert z_att["status"] == "timed_out" and z_att["rejection_reason"] == "gc_stale_lease_reclaimed"
    z_task = store.get_task(t_zombie["task_id"])
    assert z_task["status"] == "pending" and z_task["owner_attempt_id"] is None
    assert store.get_budget_snapshot(gid).total_reserved_usd == 0.0

    # Live, preserved-candidate, real terminal-failed fenced_unknown, AND paused scratch MUST all survive!
    assert wt_live.exists() and sc_live.exists()
    assert wt_cand.exists() and sc_cand.exists()
    assert wt_fenced.exists() and sc_fenced.exists()
    assert wt_paused.exists() and sc_paused.exists()
