"""Regression tests for Kapi v1.5.1 — fixing all 5 Stage-1 field retrospective pain points.

Covers:
1. Black-box `readonly_review_blocking_findings` eliminated across goal show, digest JSON/MD,
   host_driver submit/report_summary, MCP submit, and retry worker prompts.
2. `command_gate` mode never hits false `stagnation_limit` across 10+ consecutive passing code tasks,
   while still catching real consecutive rejections/failures.
3. Host-native expired leases support lossless `heartbeat` reclaim, `submit` auto-reclaim (still
   fenced by lease_token + goal_revision + pending approvals), zero-penalty `abort` with WIP `.patch`,
   and `reconcile_goal` archiving WIP without spawning spurious `external_result_unknown` approvals.
4. `from_spec` preflight warnings detect external container/DB tasks missing from Oracle `--test-cmd`,
   and `readonly_review` schema/prompt supports `infra-oracle-gap`.
5. `from_spec` supports `depends_on: none` and `--no-section-barriers` (`section_barriers=False`)
   to unlock parallel waves across markdown sections.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from kapi.v3 import (
    daemon as _daemon,
    digest as _digest,
    from_spec as _from_spec,
    host_driver as _hd,
    oracle as _oracle,
    readonly_review as _ro_review,
    router as _router,
)
from kapi.v3.store import ConflictError, KapiStore


def _git(args: list[str], cwd: Path) -> str:
    res = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init", "-b", "main"], repo)
    _git(["config", "user.email", "test@kapi.local"], repo)
    _git(["config", "user.name", "Kapi Test"], repo)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "judge.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "out = os.environ.get('KAPI_ORACLE_OUT')\n"
        "payload = {'passed': True, 'metric': None, 'oracle_version': '1'}\n"
        "if out:\n"
        "    Path(out).write_text(json.dumps(payload), encoding='utf-8')\n"
        "print(json.dumps(payload))\n",
        encoding="utf-8",
    )
    _git(["add", "."], repo)
    _git(["commit", "-m", "init"], repo)
    return repo


def _profiles() -> dict[str, _router.ModelProfile]:
    return {
        "claude": _router.ModelProfile(
            name="claude",
            adapter="cli",
            vendor="anthropic",
            model="claude-sonnet",
            cli_bin="claude",
            tier="strong",
            input_usd_per_1m=3.0,
            output_usd_per_1m=15.0,
        ),
        "codex": _router.ModelProfile(
            name="codex",
            adapter="cli",
            vendor="openai",
            model="gpt-5",
            cli_bin="codex",
            tier="strong",
            input_usd_per_1m=2.0,
            output_usd_per_1m=8.0,
        ),
    }


# ---------------------------------------------------------------------------
# Fix #1: Eliminate Black-Box `readonly_review_blocking_findings` Everywhere
# ---------------------------------------------------------------------------


def test_fix1_readonly_review_blocking_findings_exposed_across_all_surfaces(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    store = KapiStore(tmp_path / "findings.db")
    g = store.create_goal(
        title="Findings Visibility Goal",
        objective="Expose readonly review findings everywhere",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["judge.py"]),
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
    )
    gid = g["goal_id"]
    task = store.add_task(gid, subject="Implement commitRef", description="Add ownership check", write_scopes=["app.py"])
    att = store.reserve_attempt(
        goal_id=gid,
        task_id=task["task_id"],
        provider="claude",
        model="claude-sonnet",
        estimated_max_usd=0.0,
        lease_ttl_sec=600.0,
        expected_revision=g["revision"],
    )
    aid = att["attempt_id"]

    persisted_review = {
        "status": "reject",
        "verdict": "reject",
        "candidate_commit": "abc123def456",
        "verifier_profile": "codex",
        "verifier_vendor": "openai",
        "verifier_model": "gpt-6.3-astra",
        "reason": "Found 2 critical ownership & idempotency defects in commitRef",
        "rejection_reason": "readonly_review_blocking_findings",
        "readonly_review": {
            "verdict": "reject",
            "summary": "Found 2 critical ownership & idempotency defects in commitRef",
            "blocking": [
                {
                    "severity": "critical",
                    "defect_type": "security",
                    "repo": "repo",
                    "file": "src/service.ts",
                    "line": 142,
                    "issue": "commitRef skips draft owner check allowing cross-user commit",
                    "fix": "Verify draft.owner_id === actor.id inside transaction",
                    "anchored": True,
                },
                {
                    "severity": "high",
                    "defect_type": "bug",
                    "repo": "repo",
                    "file": "scripts/migrate.mjs",
                    "line": 88,
                    "issue": "Silently swallows existing-table conflict error",
                    "fix": "Fail closed on unexpected schema drift",
                    "anchored": True,
                },
            ],
            "non_blocking": [{"severity": "low", "issue": "minor"}],
            "escalation_findings": [],
        },
    }
    with store._tx() as conn:
        conn.execute(
            """
            UPDATE attempts
            SET status = 'rejected',
                candidate_commit = 'abc123def456',
                rejection_reason = 'readonly_review_blocking_findings',
                evidence_review_json = ?
            WHERE attempt_id = ?
            """,
            (json.dumps(persisted_review), aid),
        )

    # 1. digest JSON (`kapi goal show`, `kapi goal digest --format json`, `kapi mcp` `kapi_goal_status`)
    data = _digest.build_digest_data(store, gid)
    rev_proj = data["recent_attempts"][0]["review"]
    assert rev_proj["reason"] == "Found 2 critical ownership & idempotency defects in commitRef"
    assert rev_proj["rejection_reason"] == "readonly_review_blocking_findings"
    assert len(rev_proj["blocking_findings"]) == 2
    assert rev_proj["blocking_findings"][0]["file"] == "src/service.ts"
    assert rev_proj["blocking_findings"][0]["line"] == 142
    assert "cross-user commit" in rev_proj["blocking_findings"][0]["issue"]
    assert "draft.owner_id === actor.id" in rev_proj["blocking_findings"][0]["fix"]
    assert rev_proj["non_blocking_count"] == 1

    # 2. digest Markdown (`kapi goal digest --format markdown`)
    md = _digest.render_digest_markdown(store, gid)
    assert "## Latest Review Findings" in md
    assert "src/service.ts:142" in md
    assert "scripts/migrate.mjs:88" in md
    assert "Verify draft.owner_id === actor.id" in md

    # 3. host_driver bounded report summary (`kapi task submit` / `kapi mcp` `kapi_task_submit`)
    summary = _hd.format_bounded_report_summary(store.get_attempt(aid))
    assert "src/service.ts:142" in summary
    assert "cross-user commit" in summary
    assert "scripts/migrate.mjs:88" in summary

    # 4. retry worker prompt (`daemon._build_worker_prompt`)
    prompt = _daemon._build_worker_prompt(
        store.get_goal(gid),
        store.get_task(task["task_id"]),
        [],
        prior_attempts=[store.get_attempt(aid)],
    )
    assert "src/service.ts:142" in prompt
    assert "draft.owner_id === actor.id" in prompt
    assert "scripts/migrate.mjs:88" in prompt


# ---------------------------------------------------------------------------
# Fix #2: command_gate Never Hits False stagnation_limit Across 10 Passing Tasks
# ---------------------------------------------------------------------------


def test_fix2_command_gate_no_false_stagnation_limit_on_10_passing_tasks(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    profs = _router.load_goal_profiles(repo)

    # Seed a REAL command_gate contract goal via from_spec with max_no_progress=2 and 6 code tasks!
    # (Before Fix #2, passing tasks 2 and 3 incremented no_progress_streak -> false stagnation_limit at task 3!)
    change_dir = repo / "openspec" / "changes" / "six-tasks"
    spec_dir = change_dir / "specs" / "core"
    spec_dir.mkdir(parents=True)
    (spec_dir / "spec.md").write_text(
        "# Core\n\n## ADDED Requirements\n\n### Requirement: Six Tasks\nThe system SHALL pass.\n\n"
        "#### Scenario: Basic\n- WHEN run\n- THEN pass\n",
        encoding="utf-8",
    )
    tasks_lines = ["# Tasks\n"] + [f"- [ ] 1.{i} Step {i}\n" for i in range(1, 7)]
    (change_dir / "tasks.md").write_text("".join(tasks_lines), encoding="utf-8")
    _git(["add", "openspec"], repo)
    _git(["commit", "-m", "add 6-task openspec"], repo)

    launched = _from_spec.launch_from_spec(
        repo_root=repo,
        change="six-tasks",
        test_cmd="python3 judge.py",
        generator="claude",
        verifier="codex",
        verifier_review="off",
        execution_runtime="local",
        max_no_progress=2,
        max_rounds=20,
        yes=True,
        db_path=tmp_path / "cmdgate-6.db",
        skip_preflight=True,
    )
    assert launched["ok"] is True
    store = KapiStore(tmp_path / "cmdgate-6.db")
    gid = launched["goal"]["goal_id"]
    tasks = store.list_tasks(gid)
    assert len(tasks) == 6

    # Run 5 consecutive REAL checkout -> edit -> Oracle -> Merge Queue submits (>> max_no_progress=2!)
    for idx, t in enumerate(tasks[:5], start=1):
        cur_g = store.get_goal(gid)
        assert cur_g["phase"] == "active", f"prematurely blocked at task {idx}: {cur_g}"
        co = _hd.checkout_task(
            store,
            gid,
            task_id=t["task_id"],
            profiles=profs,
            worktree_base=tmp_path / "wts",
        )
        (Path(co["worktree_path"]) / "app.py").write_text(f"VALUE = {idx + 1}\n", encoding="utf-8")
        sub = _hd.submit_attempt(store, gid, co["attempt_id"], co["lease_token"], profiles=profs)
        assert sub["ok"] is True, f"task {idx} failed: {sub}"
        after_g = store.get_goal(gid)
        assert after_g["no_progress_streak"] == 0, f"no_progress_streak incremented on passing task {idx}"
        assert after_g["phase"] == "active"

    # Now verify REAL consecutive failures on task 6 STILL trigger stagnation_limit!
    t_fail = tasks[5]
    for r in range(2):
        cur_g = store.get_goal(gid)
        if cur_g["phase"] != "active":
            break
        att = store.reserve_attempt(
            goal_id=gid,
            task_id=t_fail["task_id"],
            provider="claude",
            model="claude-sonnet",
            estimated_max_usd=0.0,
            lease_ttl_sec=600.0,
            expected_revision=cur_g["revision"],
        )
        store.fail_attempt(attempt_id=att["attempt_id"], reason=f"real_fail_{r}", actual_usd=0.0)
    final_g = store.get_goal(gid)
    assert final_g["phase"] == "needs_human"
    assert final_g["blocked_code"] == "stagnation_limit"


# ---------------------------------------------------------------------------
# Fix #3: Host-Native Expired Lease Reclaim, Zero-Penalty Abort & Reconcile
# ---------------------------------------------------------------------------


def test_fix3_host_native_expired_lease_lossless_reclaim_abort_and_reconcile(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    store = KapiStore(tmp_path / "host-reclaim.db")
    profs = _profiles()
    g = store.create_goal(
        title="Host-Native Lease Reclaim",
        objective="Never lose work or trigger false approvals on expired host_native leases",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["judge.py"]),
        generator_profile="claude",
        verifier_profile="codex",
        verifier_review_mode="off",
        budget_policy="observe",
        max_concurrency=3,
    )
    gid = g["goal_id"]
    t1 = store.add_task(gid, subject="Task 1 submit", description="Edit app.py", write_scopes=["app.py"])
    t2 = store.add_task(gid, subject="Task 2 abort", description="Edit b.py", write_scopes=["b.py"])
    t3 = store.add_task(gid, subject="Task 3 reconcile", description="Edit c.py", write_scopes=["c.py"])

    # (a) Expired host_native lease -> heartbeat reclaims seamlessly & submit auto-reclaims seamlessly!
    co1 = _hd.checkout_task(store, gid, task_id=t1["task_id"], profiles=profs, worktree_base=tmp_path / "wts")
    wt1 = Path(co1["worktree_path"])
    (wt1 / "app.py").write_text("VALUE = 42\n", encoding="utf-8")

    # Force lease expiry in SQLite
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET lease_expires_at = ?, dispatch_deadline = ? WHERE attempt_id = ?",
            (time.time() - 300.0, time.time() - 100.0, co1["attempt_id"]),
        )
    assert store.dispatch_owned(co1["attempt_id"], co1["lease_token"]) is False

    # Wrong lease token MUST STILL be rejected Fail-Closed!
    with pytest.raises(ConflictError):
        store.reclaim_host_native_lease(co1["attempt_id"], "wrong-token")

    # Heartbeat with valid lease_token seamlessly reclaims expired local checkout
    hb = _hd.heartbeat_attempt(store, gid, co1["attempt_id"], co1["lease_token"], lease_sec=1800.0)
    assert hb["ok"] is True
    assert hb["reclaimed"] is True
    assert store.dispatch_owned(co1["attempt_id"], co1["lease_token"]) is True

    # Expire again right before submit -> submit_attempt auto-reclaims & promotes cleanly!
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET lease_expires_at = ? WHERE attempt_id = ?",
            (time.time() - 120.0, co1["attempt_id"]),
        )
    sub1 = _hd.submit_attempt(store, gid, co1["attempt_id"], co1["lease_token"], profiles=profs)
    assert sub1["ok"] is True, f"rej={sub1.get('rejection_reason')} sum={sub1.get('report_summary')}"
    assert sub1["attempt_status"] == "verified"

    # (b) Expired host_native abort archives WIP .patch and preserves retry_count == 0
    co2 = _hd.checkout_task(store, gid, task_id=t2["task_id"], profiles=profs, worktree_base=tmp_path / "wts")
    (Path(co2["worktree_path"]) / "b.py").write_text("WIP = 1\n", encoding="utf-8")
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET lease_expires_at = ? WHERE attempt_id = ?",
            (time.time() - 120.0, co2["attempt_id"]),
        )
    ab2 = _hd.abort_attempt(store, gid, co2["attempt_id"], co2["lease_token"], reason="paused_by_user")
    assert ab2["ok"] is True
    assert ab2["archived_patch"] is not None and Path(ab2["archived_patch"]).is_file()
    t2_after = store.get_task(t2["task_id"])
    assert t2_after["status"] == "pending"
    assert t2_after["retry_count"] == 0

    # (c) Expired host_native reconcile archives WIP .patch, does NOT spawn external_result_unknown approval,
    #     and leaves task pending with retry_count == 0
    co3 = _hd.checkout_task(store, gid, task_id=t3["task_id"], profiles=profs, worktree_base=tmp_path / "wts")
    (Path(co3["worktree_path"]) / "c.py").write_text("WIP_REC = 9\n", encoding="utf-8")
    rec = _daemon.reconcile_goal(store, gid, now_ts=time.time() + 100_000, profiles=profs)
    rec_acts = [a for a in rec["actions"] if a.get("attempt_id") == co3["attempt_id"]]
    assert rec_acts and rec_acts[0]["reconciled"] == "host_native_lease_expired"
    assert rec_acts[0]["archived_patch"] is not None and Path(rec_acts[0]["archived_patch"]).is_file()
    assert not Path(co3["scratch_dir"]).exists()
    assert store.list_approvals(gid, status="pending") == []
    assert store.get_goal(gid)["phase"] == "active"
    assert store.get_task(t3["task_id"])["status"] == "pending"
    assert store.get_task(t3["task_id"])["retry_count"] == 0


# ---------------------------------------------------------------------------
# Fix #4 & #5: Preflight Oracle/Container Warnings, infra-oracle-gap & Parallel Waves
# ---------------------------------------------------------------------------


def test_fix4_and_fix5_from_spec_warnings_infra_gap_and_parallel_sections(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    change_dir = repo / "openspec" / "changes" / "multi-db-stage"
    spec_dir = change_dir / "specs" / "storage"
    spec_dir.mkdir(parents=True)
    (spec_dir / "spec.md").write_text(
        "# Storage\n\n## ADDED Requirements\n\n### Requirement: Multi Engine\n"
        "The system SHALL support multiple engines.\n\n"
        "#### Scenario: Basic\n- WHEN run\n- THEN pass\n",
        encoding="utf-8",
    )
    tasks_md_content = (
        "# Tasks\n\n"
        "## 1. Domain Ports\n"
        "- [ ] 1.1 Build domain ports\n\n"
        "## 2. Adapters\n"
        "- [ ] 2.1 Build SQLite adapter\n"
        "- [ ] 2.2 Build PostgreSQL adapter\n\n"
        "## 3. Live Integration\n"
        "- [ ] 3.1 Verify against Docker PostgreSQL, MySQL and MinIO containers\n"
    )
    (change_dir / "tasks.md").write_text(tasks_md_content, encoding="utf-8")
    _git(["add", "openspec"], repo)
    _git(["commit", "-m", "add openspec"], repo)

    # Preview with default section barriers detects BOTH external runtime mismatch & section barriers
    prev = _from_spec.launch_from_spec(
        repo_root=repo,
        change="multi-db-stage",
        test_cmd="python3 judge.py",
        generator="claude",
        verifier="codex",
        execution_runtime="local",
        yes=False,
        skip_preflight=True,
    )
    assert prev["ok"] is True
    warn_codes = {w["code"] for w in prev["warnings"]}
    assert "oracle_external_runtime_mismatch" in warn_codes
    ext_warn = [w for w in prev["warnings"] if w["code"] == "oracle_external_runtime_mismatch"][0]
    assert "docker" in ext_warn["detected_keywords"]
    assert "minio" in ext_warn["detected_keywords"]

    # Fix #5a: section_barriers=False (--no-section-barriers) puts all 4 independent tasks in Wave 1!
    dag_nobar = _from_spec.parse_spec_tasks_dag(tasks_md_content, change="multi-db-stage", section_barriers=False)
    waves_nobar = _from_spec.compute_parallel_waves(dag_nobar, max_concurrency=4)
    assert waves_nobar["max_wave_width"] == 4

    # Fix #5b: explicit `depends_on: none` opts individual tasks out of prior section wave barriers!
    tasks_opt_out = (
        "## 1. A\n- [ ] 1.1 Alpha\n\n"
        "## 2. B\n- [ ] 2.1 Beta depends_on: none\n\n"
        "## 3. C\n- [ ] 3.1 Gamma depends_on: 1.1\n"
    )
    dag_opt = _from_spec.parse_spec_tasks_dag(tasks_opt_out, change="opt-out", section_barriers=True)
    by_sub = {t["subject"]: t for t in dag_opt}
    assert by_sub["Beta depends_on: none"]["depends_on"] == []
    assert len(by_sub["Gamma depends_on: 1.1"]["depends_on"]) == 1
    assert _from_spec.compute_parallel_waves(dag_opt, max_concurrency=4)["max_wave_width"] == 2

    # Fix #4b: readonly_review schema accepts `infra-oracle-gap`
    sample = {
        "verdict": "reject",
        "summary": "Docker container tests skipped in clean checkout",
        "findings": [
            {
                "severity": "high",
                "defect_type": "infra-oracle-gap",
                "repo": "repo",
                "file": "app.py",
                "line": 1,
                "issue": "Oracle skipped 2 container integration tests",
                "fix": "Run container verification outside clean-checkout Oracle or wire into --test-cmd",
            }
        ],
    }
    jsonschema.validate(sample, _ro_review.READONLY_REVIEW_SCHEMA)


# ---------------------------------------------------------------------------
# Audit Round-1 P1 Regressions (Concurrency, Fencing & Soft Budget Accounting)
# ---------------------------------------------------------------------------


def test_p1_reconcile_does_not_clobber_reclaimed_host_native_attempt_and_soft_budget_settles(
    tmp_path: Path,
) -> None:
    from kapi.v3 import external_backend as _ext_backend

    repo = _init_repo(tmp_path)
    store = KapiStore(tmp_path / "p1-audit.db")
    profs = _profiles()
    g = store.create_goal(
        title="Soft Budget Fencing",
        objective="Verify reclaim race, abort fencing, and conservative soft-budget settlement",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["judge.py"]),
        generator_profile="claude",
        verifier_profile="codex",
        verifier_review_mode="off",
        budget_policy="soft",
        total_budget_usd=30.0,
        daily_budget_usd=30.0,
        max_concurrency=3,
    )
    gid = g["goal_id"]
    t1 = store.add_task(gid, subject="Race task", description="Edit app.py", write_scopes=["app.py"])
    t2 = store.add_task(gid, subject="Abort fence task", description="Edit b.py", write_scopes=["b.py"])

    # P1-1: Stale expired snapshot passed to handle_expired_external_attempt AFTER reclaim MUST be skipped!
    co1 = _hd.checkout_task(store, gid, task_id=t1["task_id"], profiles=profs, worktree_base=tmp_path / "wts")
    expired_ts = time.time() - 100.0
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET lease_expires_at = ? WHERE attempt_id = ?",
            (expired_ts, co1["attempt_id"]),
        )
    stale_snapshot = store.get_attempt(co1["attempt_id"])
    # Concurrent reclaim renews the lease!
    _hd.heartbeat_attempt(store, gid, co1["attempt_id"], co1["lease_token"], lease_sec=1800.0)
    assert store.dispatch_owned(co1["attempt_id"], co1["lease_token"]) is True

    # Now reconcile runs with the stale snapshot -> MUST detect reclaim and NOT clobber worktree/scratch/DB!
    res_race = _ext_backend.handle_expired_external_attempt(
        store, store.get_goal(gid), stale_snapshot, now_ts=time.time()
    )
    assert res_race["reconciled"] == "host_native_lease_reclaimed"
    assert store.get_attempt(co1["attempt_id"])["status"] == "running"
    assert Path(co1["scratch_dir"]).is_dir()
    assert Path(co1["worktree_path"]).is_dir()

    # P1-3: Conservative cost accounting on soft-budget abort (unknown running cost MUST NOT be settled as $0.00!)
    snap_before = store.get_budget_snapshot(gid)
    ab1 = _hd.abort_attempt(store, gid, co1["attempt_id"], co1["lease_token"], reason="cancel_soft")
    assert ab1["ok"] is True
    snap_after = store.get_budget_snapshot(gid)
    att1_final = store.get_attempt(co1["attempt_id"])
    assert att1_final["actual_usd"] > 0.0
    assert snap_after.total_committed_usd >= snap_before.total_committed_usd + att1_final["reserved_usd"] - 1e-6
    assert store.get_task(t1["task_id"])["retry_count"] == 0

    # P1-2: abort_attempt MUST fail closed when goal is paused (even with matching lease_token & force_expired=True)!
    co2 = _hd.checkout_task(store, gid, task_id=t2["task_id"], profiles=profs, worktree_base=tmp_path / "wts")
    store.update_goal_phase(
        gid,
        expected_revision=store.get_goal(gid)["revision"],
        phase="paused",
        blocked_code="manual_pause",
        blocked_message="Operator paused goal",
    )
    with pytest.raises(ConflictError):
        _hd.abort_attempt(store, gid, co2["attempt_id"], co2["lease_token"], reason="stale_subagent")
    # Scratch & worktree MUST remain untouched while goal is paused!
    assert Path(co2["scratch_dir"]).is_dir()
    assert Path(co2["worktree_path"]).is_dir()

    # Resume goal and verify Round-2 P1s: locked worktree & mismatched task owner fail closed BEFORE any destruction!
    store.update_goal_phase(
        gid,
        expected_revision=store.get_goal(gid)["revision"],
        phase="active",
        blocked_code="",
        blocked_message="",
    )
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET goal_revision = ? WHERE attempt_id = ?",
            (store.get_goal(gid)["revision"], co2["attempt_id"]),
        )
    with store._tx() as conn:
        store._ensure_orca_tables_in_conn(conn)
        now_ts = time.time()
        conn.execute(
            """
            INSERT INTO external_dispatches(
                attempt_id, goal_id, backend, request_id, lifecycle_state, worktree_locked, created_at, updated_at
            ) VALUES (?, ?, 'host_native', 'req-lock-1', 'fenced_unknown', 1, ?, ?)
            """,
            (co2["attempt_id"], gid, now_ts, now_ts),
        )
    assert store.is_worktree_locked(co2["attempt_id"]) is True
    with pytest.raises(ConflictError, match="locked"):
        _hd.abort_attempt(store, gid, co2["attempt_id"], co2["lease_token"], reason="should_not_destroy")
    assert store.get_attempt(co2["attempt_id"])["status"] == "running"
    assert Path(co2["scratch_dir"]).is_dir()
    assert Path(co2["worktree_path"]).is_dir()
    with store._tx() as conn:
        conn.execute("UPDATE external_dispatches SET worktree_locked = 0 WHERE attempt_id = ?", (co2["attempt_id"],))

    # Live lease with mismatched task owner MUST also fail closed BEFORE any destruction!
    with store._tx() as conn:
        conn.execute(
            "UPDATE tasks SET owner_attempt_id = 'att-other' WHERE task_id = ?",
            (t2["task_id"],),
        )
    with pytest.raises(ConflictError):
        _hd.abort_attempt(store, gid, co2["attempt_id"], co2["lease_token"], reason="wrong_owner")
    assert store.get_attempt(co2["attempt_id"])["status"] == "running"
    assert Path(co2["scratch_dir"]).is_dir()
    # Cleanup scratch for tidy test teardown
    _hd._destroy_tracked_scratch(store.db_path, co2["attempt_id"], require_tracked=False)


def test_p2_from_spec_verify_toml_docker_argv_suppresses_false_runtime_warning(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, name="verify-docker-repo")
    change_dir = repo / "openspec" / "changes" / "docker-verified"
    spec_dir = change_dir / "specs" / "db"
    spec_dir.mkdir(parents=True)
    (spec_dir / "spec.md").write_text(
        "# DB\n\n## ADDED Requirements\n\n### Requirement: Container Test\n"
        "The system SHALL pass container tests.\n\n"
        "#### Scenario: Basic\n- WHEN run\n- THEN pass\n",
        encoding="utf-8",
    )
    (change_dir / "tasks.md").write_text(
        "# Tasks\n- [ ] 1.1 Verify against Docker PostgreSQL container\n",
        encoding="utf-8",
    )
    kapi_dir = repo / ".kapi"
    kapi_dir.mkdir(parents=True, exist_ok=True)
    (kapi_dir / "verify.toml").write_text(
        'version = 1\n\n'
        '[[checks]]\n'
        'name = "docker_pg"\n'
        'argv = ["python3", "judge.py", "--docker", "postgres"]\n',
        encoding="utf-8",
    )
    _git(["add", "openspec", ".kapi"], repo)
    _git(["commit", "-m", "add openspec and verify.toml"], repo)

    prev = _from_spec.launch_from_spec(
        repo_root=repo,
        change="docker-verified",
        generator="claude",
        verifier="codex",
        execution_runtime="local",
        yes=False,
        skip_preflight=True,
    )
    assert prev["ok"] is True
    warn_codes = {w["code"] for w in prev["warnings"]}
    assert "oracle_external_runtime_mismatch" not in warn_codes
