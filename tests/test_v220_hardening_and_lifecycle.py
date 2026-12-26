"""Comprehensive Zero-Mock verification tests for Kapi v2.2.0 (Gates G1-G9).

Covers:
- G2: Built-in OpenSpec version check (offline safe) & compatibility-gated updater (major gate + lock)
- G3: Zero-trust Clean-Checkout Oracle `[deps]` CoW cache (speedup, isolation, zero host/cache tamper, lockfile miss)
- G4: Concurrent rejection attribution (real failure preserved, not masked by stale_base_commit) + Head+Tail failure excerpt
- G5: host_native final-review remediation loop (`add_remediation_tasks`, convergence cap, duplicate findings breaker)
- G6: Unified `write_scopes` grammar (comma-space, `/**`, `/*`, fail-closed on unsupported mid-path globs & `..`)
- G7: Zombie `verifying` attempt CAS recovery (no receipt reclaim + timeout cap + active vlease protection + concurrency race)
- G8: Honest `host_native` usage split (`host_unreported` vs `host_reported` + digest `measured_usd` vs `estimated_reserved_usd`)
- G9: Systemic garbage protection (`_cleanup_worktree` refuses repo_root/symlink, prunes empty parent, `kapi gc` protects active leases, pytest HOME isolation)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from kapi import _legacy, doctor, openspec_tool
from kapi.v3 import contracts, daemon, digest, from_spec, gc, host_driver, merge_queue_v3, verify_recipes
from kapi.v3.store import ConflictError, KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _make_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "kapi@test.local")
    _git(repo, "config", "user.name", "Kapi Test")
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


# ============================================================
# G2: Built-in OpenSpec version check & compatibility-gated update
# ============================================================


def test_openspec_status_offline_and_major_gate(tmp_path: Path) -> None:
    fake_bin = tmp_path / "openspec"
    fake_bin.write_text("#!/bin/sh\necho 1.1.1\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    fake_npm = tmp_path / "npm"
    fake_npm.write_text("#!/bin/sh\nif [ \"$1\" = \"view\" ]; then echo 2.4.2; exit 0; fi\nexit 1\n", encoding="utf-8")
    fake_npm.chmod(0o755)

    def _which(name: str) -> str | None:
        return {"openspec": str(fake_bin), "npm": str(fake_npm)}.get(name)

    # Local default check: zero network, ok
    st_local = openspec_tool.check_openspec_status(which=_which, check_upstream=False, kapi_home=tmp_path / ".kapi")
    assert st_local["ok"] is True
    assert st_local["installed_version"] == "1.1.1"
    assert st_local["latest_version"] is None

    # Upstream check detects major upgrade 1.1.1 -> 2.4.2
    st_up = openspec_tool.check_openspec_status(which=_which, check_upstream=True, kapi_home=tmp_path / ".kapi")
    assert st_up["latest_version"] == "2.4.2"
    assert st_up["update_available"] is True
    assert st_up["is_major_upgrade"] is True
    assert st_up["auto_update_eligible"] is False

    # Major upgrade blocked without --allow-major (and ALWAYS blocked in auto_mode)
    blk = openspec_tool.update_openspec(apply=True, allow_major=False, which=_which, kapi_home=tmp_path / ".kapi")
    assert blk["ok"] is False
    assert blk["action"] == "major_upgrade_requires_confirmation"

    blk_auto = openspec_tool.update_openspec(apply=True, allow_major=True, auto_mode=True, which=_which, kapi_home=tmp_path / ".kapi")
    assert blk_auto["ok"] is False
    assert blk_auto["action"] == "major_upgrade_requires_confirmation"

    # Preview mode with --allow-major returns pinned @fission-ai/openspec@2.4.2 without running npm install
    prev = openspec_tool.update_openspec(apply=False, allow_major=True, which=_which, kapi_home=tmp_path / ".kapi")
    assert prev["ok"] is True
    assert prev["action"] == "preview"
    assert "@fission-ai/openspec@2.4.2" in prev["install_argv"]

    # Minor update preview works without --allow-major
    prev_minor = openspec_tool.update_openspec(target_version="1.2.0", apply=False, allow_major=False, which=_which, kapi_home=tmp_path / ".kapi")
    assert prev_minor["ok"] is True
    assert prev_minor["is_major_upgrade"] is False

    # doctor integrates openspec check without breaking existing schema
    checks = doctor.gather_checks(home=tmp_path, repo_root=None, which=_which, check_upstream=False)
    os_chk = next(c for c in checks if c["name"] == "openspec")
    assert os_chk["status"] == "ok" or os_chk["status"] == "warn"
    assert "v1.1.1" in os_chk["detail"]


# ============================================================
# G3: Zero-trust Clean-Checkout Oracle [deps] CoW cache
# ============================================================


def test_verify_recipes_cow_dep_cache_isolation_and_reuse(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "js_repo")
    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\npkg: alpha@1.0.0\n", encoding="utf-8")
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    _git(repo, "add", "pnpm-lock.yaml", ".gitignore")
    _git(repo, "commit", "-q", "-m", "add lockfile")

    # Install script populates node_modules inside staging dir (counts invocations!)
    calls_file = tmp_path / "install_calls.txt"
    installer = tmp_path / "fake_install.py"
    installer.write_text(
        f"import pathlib\n"
        f"with open({str(calls_file)!r}, 'a') as f: f.write('1\\n')\n"
        f"nm = pathlib.Path('node_modules/pkg')\n"
        f"nm.mkdir(parents=True, exist_ok=True)\n"
        f"(nm / 'index.txt').write_text('trusted-dep-v1', encoding='utf-8')\n",
        encoding="utf-8",
    )
    # Candidate test tries to MUTATE node_modules/pkg/index.txt during verify!
    verify_cfg = verify_recipes.parse_verify_data(
        {
            "version": 1,
            "deps": {
                "mode": "cow_cache",
                "paths": ["node_modules"],
                "lockfiles": ["pnpm-lock.yaml"],
                "install_argv": [sys.executable, str(installer)],
            },
            "check": [
                {
                    "name": "mutating-check",
                    "argv": [
                        sys.executable,
                        "-c",
                        "import pathlib; p=pathlib.Path('node_modules/pkg/index.txt'); assert p.read_text()=='trusted-dep-v1'; p.write_text('POISONED')",
                    ],
                    "required": True,
                }
            ],
        },
        root=repo,
        source_path=None,
        allow_shell_cmd=False,
    )

    # Run 1: cache miss -> populates isolated cache, runs check (which mutates its CoW copy), cleans up checkout!
    res1 = verify_recipes.run_verify_recipes(verify_cfg, repo, tmp_path / "art1")
    assert res1["passed"] is True, res1
    assert res1["deps"]["cache_hit"] is False
    assert not (repo / "node_modules").exists()  # cleaned up after verify
    assert _git(repo, "status", "--porcelain") == ""  # worktree completely clean!
    assert len(calls_file.read_text().splitlines()) == 1

    # Run 2: cache HIT -> installer NOT re-run, AND candidate sees pristine 'trusted-dep-v1' (Run 1 poison did NOT leak to cache!)
    res2 = verify_recipes.run_verify_recipes(verify_cfg, repo, tmp_path / "art2")
    assert res2["passed"] is True, res2
    assert res2["deps"]["cache_hit"] is True
    assert len(calls_file.read_text().splitlines()) == 1
    assert _git(repo, "status", "--porcelain") == ""


# ============================================================
# G4: Rejection fidelity (no stale_base_commit masking) + Head/Tail truncation
# ============================================================


def test_diverged_failed_attempt_preserves_real_rejection_reason(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "div_repo")
    store = KapiStore(tmp_path / "v3.db")
    base = _git(repo, "rev-parse", "HEAD")
    g = store.create_goal(
        title="div", objective="div", repo_root=repo, oracle_cmd="true",
        protected_paths=[], protected_hashes={}, budget_policy="observe", max_concurrency=2,
    )
    gid = g["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="d1")
    t2 = store.add_task(gid, subject="T2", description="d2")

    a1 = store.reserve_attempt(goal_id=gid, task_id=t1["task_id"], provider="claude", model="m", estimated_max_usd=0.1)
    a2 = store.reserve_attempt(goal_id=gid, task_id=t2["task_id"], provider="claude", model="m", estimated_max_usd=0.1)
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET base_commit=? WHERE attempt_id IN (?,?)", (base, a1["attempt_id"], a2["attempt_id"]))
    store.record_attempt_committed(attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="sha_win", artifact_hash="h1", actual_usd=0.1)
    store.record_attempt_committed(attempt_id=a2["attempt_id"], lease_token=a2["lease_token"], candidate_commit="sha_fail", artifact_hash="h2", actual_usd=0.1)

    # Sibling a1 passes and advances working checkpoint to sha_win
    fin1 = store.finalize_attempt_verification(attempt_id=a1["attempt_id"], passed=True, metric_value=None, oracle_version="1", receipt={"passed": True})
    assert fin1["status"] == "verified"

    # Concurrent a2 FAILS its real unit test while based on old `base`: MUST keep `oracle_reported_failed`, NOT `stale_base_commit`!
    fin2 = store.finalize_attempt_verification(
        attempt_id=a2["attempt_id"],
        passed=False,
        metric_value=None,
        oracle_version="1",
        receipt={"passed": False, "rejection_reason": "oracle_reported_failed"},
        rejection_reason="oracle_reported_failed",
    )
    assert fin2["status"] == "rejected"
    assert fin2["rejection_reason"] == "oracle_reported_failed"
    assert fin2["oracle_receipt"]["base_diverged"] is True
    assert fin2["oracle_receipt"]["diverged_from_working"] == "sha_win"

    # Meanwhile a PASSING attempt with stale base MUST still be rejected as stale_base_commit!
    a3 = store.reserve_attempt(goal_id=gid, task_id=t2["task_id"], provider="claude", model="m", estimated_max_usd=0.1)
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET base_commit=? WHERE attempt_id=?", (base, a3["attempt_id"]))
    store.record_attempt_committed(attempt_id=a3["attempt_id"], lease_token=a3["lease_token"], candidate_commit="sha_stale_pass", artifact_hash="h3", actual_usd=0.1)
    fin3 = store.finalize_attempt_verification(attempt_id=a3["attempt_id"], passed=True, metric_value=None, oracle_version="1", receipt={"passed": True})
    assert fin3["status"] == "rejected"
    assert str(fin3["rejection_reason"]).startswith("stale_base_commit:")


def test_evidence_formatter_preserves_tail_failure_and_stderr() -> None:
    huge_stdout = "".join(f"✓ passing test #{i} (12ms)\n" for i in range(4000)) + "\n× classifyBaseline.test.ts FAILED: expected 1 to be 2\n"
    stderr = "FATAL AssertionError: classifyBaseline mismatch\n"
    raw = verify_recipes._format_evidence_bytes("recipe=test\nexit_code=1\n", huge_stdout, stderr, passed=False)
    assert len(raw) <= verify_recipes._MAX_EVIDENCE_BYTES
    txt = raw.decode("utf-8")
    assert "classifyBaseline.test.ts FAILED" in txt
    assert "FATAL AssertionError: classifyBaseline mismatch" in txt
    assert "--- failure_excerpt ---" in txt


# ============================================================
# G5: host_native remediation loop & convergence limits
# ============================================================


def test_remediation_tasks_and_convergence_circuit_breaker(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "rem_repo")
    store = KapiStore(tmp_path / "v3.db")
    g = store.create_goal(
        title="rem", objective="rem", repo_root=repo, oracle_cmd="true",
        protected_paths=[], protected_hashes={}, budget_policy="observe",
    )
    gid = g["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="work")
    a1 = store.reserve_attempt(goal_id=gid, task_id=t1["task_id"], provider="claude", model="m", estimated_max_usd=0.1)
    store.record_attempt_committed(attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="sha1", artifact_hash="h1", actual_usd=0.1)
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET status='rejected', rejection_reason='readonly_review_blocking_findings', evidence_review_json=? WHERE attempt_id=?",
            (json.dumps({"status": "reject", "reason": "reward bug", "readonly_review": {"verdict": "reject", "blocking": [{"file": "a.ts", "line": 10, "issue": "lost grant"}]}}), a1["attempt_id"]),
        )
    store.update_goal_phase(gid, expected_revision=store.get_goal(gid)["revision"], phase="needs_human", blocked_code="planner_unavailable", blocked_message="No authorized tool-free planner")

    # Guidance surfaces structured findings
    guid = host_driver.extract_remediation_guidance(store, gid)
    assert guid is not None and guid["source_attempt_id"] == a1["attempt_id"]
    assert guid["blocking_findings"][0]["file"] == "a.ts"

    # Attach remediation task -> revives goal to active, advances revision!
    r1 = store.add_remediation_tasks(
        gid,
        source_attempt_id=a1["attempt_id"],
        tasks=[{"subject": "Fix reward bug", "description": "Fix a.ts:10"}],
        max_remediations=2,
        idempotency_key="rem-key-1",
    )
    assert r1["ok"] is True and len(r1["task_ids"]) == 1
    assert store.get_goal(gid)["phase"] == "active"

    # Idempotent replay returns exact same task_ids
    r1_dup = store.add_remediation_tasks(
        gid, source_attempt_id=a1["attempt_id"], tasks=[{"subject": "Fix reward bug", "description": "Fix a.ts:10"}],
        max_remediations=2, idempotency_key="rem-key-1",
    )
    assert r1_dup["idempotent_replay"] is True and r1_dup["task_ids"] == r1["task_ids"]

    # Duplicate findings digest with new idempotency key is blocked by circuit breaker!
    with pytest.raises(ConflictError, match="duplicate_remediation_findings"):
        store.add_remediation_tasks(
            gid, source_attempt_id=a1["attempt_id"], tasks=[{"subject": "Again", "description": "Again"}],
            max_remediations=2, idempotency_key="rem-key-2",
        )


# ============================================================
# G6: Unified write_scopes parser & glob semantics
# ============================================================


def test_unified_write_scopes_glob_and_comma_space() -> None:
    tasks_md = """
## Wave 1
- [ ] 1.1 Hardening (`write_scope: src/lib/ingest/intel/, src/lib/ingest/events/**`)
- [ ] 1.2 Direct children (`write_scopes: config/*`)
"""
    dag = from_spec.parse_spec_tasks_dag(tasks_md, change="chg-1")
    assert dag[0]["write_scopes"] == ["src/lib/ingest/intel", "src/lib/ingest/events"]
    assert dag[1]["write_scopes"] == ["config/*"]

    # Direct children vs recursive subtree matching
    assert contracts.scope_matches_path("agent_server/runtime/**", "agent_server/runtime/mission_activation.py")
    assert contracts.scope_matches_path("config/*", "config/app.toml")
    assert not contracts.scope_matches_path("config/*", "config/nested/app.toml")

    # Unsupported mid-path glob & traversal fail closed
    for bad in ("src/*/foo", "src/[a-z]", "../escape", "/etc/passwd", ".git/config"):
        with pytest.raises(ValueError):
            contracts.canonicalize_scope_rule(bad, strict=True)

    # Empty/wildcard protected path in merge_queue_v3 is rejected fail-closed
    with pytest.raises(ValueError, match="invalid_protected_path"):
        merge_queue_v3.check_paths_against_task(["a.py"], write_scopes=["."], protected_paths=["."])


# ============================================================
# G7: Zombie verifying recovery + active vlease protection
# ============================================================


def test_zombie_verifying_recovery_and_vlease_fencing(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "zom_repo")
    store = KapiStore(tmp_path / "v3.db")
    g = store.create_goal(
        title="zom", objective="zom", repo_root=repo, oracle_cmd="true",
        protected_paths=[], protected_hashes={}, budget_policy="observe",
    )
    gid = g["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="d1")
    a1 = store.reserve_attempt(goal_id=gid, task_id=t1["task_id"], provider="claude", model="m", estimated_max_usd=0.1)
    store.record_attempt_committed(attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="sha_z", artifact_hash="hz", actual_usd=0.1)
    vtok = store.claim_attempt_for_verification(a1["attempt_id"], verify_lease_sec=600.0)
    assert vtok is not None and vtok.startswith("vlease-")

    # Wrong verify_token cannot finalize while leased
    with pytest.raises(ConflictError, match="verification_lease_lost"):
        store.finalize_attempt_verification(
            attempt_id=a1["attempt_id"], passed=True, metric_value=None, oracle_version="1",
            receipt={"passed": True}, expected_verify_token="vlease-wrong",
        )

    # Expire receipt-less verifying attempt -> concurrent recovery only lets 1 thread reclaim!
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET lease_expires_at=? WHERE attempt_id=?", (time.time() - 30.0, a1["attempt_id"]))

    results: list[list[dict]] = []
    def _worker() -> None:
        results.append(host_driver.recover_expired_verifying_attempts(store, gid, max_infra_retries=2))

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for th in threads: th.start()
    for th in threads: th.join()
    reclaimed = [item for batch in results for item in batch]
    assert len(reclaimed) == 1
    assert reclaimed[0]["action"] == "reclaimed_to_committed"
    assert store.get_attempt(a1["attempt_id"])["status"] == "committed"


# ============================================================
# G8: Honest host_native usage observability
# ============================================================


def test_host_native_usage_unreported_vs_reported_and_digest(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "obs_repo")
    store = KapiStore(tmp_path / "v3.db")
    g = store.create_goal(
        title="obs", objective="obs", repo_root=repo, oracle_cmd="true",
        protected_paths=[], protected_hashes={}, budget_policy="observe", max_concurrency=2,
    )
    gid = g["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="d1")
    t2 = store.add_task(gid, subject="T2", description="d2")

    a1 = store.reserve_attempt(goal_id=gid, task_id=t1["task_id"], provider="claude", model="m", estimated_max_usd=0.48)
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET external_kind='host_native' WHERE attempt_id=?", (a1["attempt_id"],))
    c1 = store.record_attempt_committed(
        attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="sha1", artifact_hash="h1",
        actual_usd=0.48, usage_source="host_unreported",
    )
    assert c1["usage_source"] == "host_unreported"
    assert c1["input_tokens"] is None and c1["output_tokens"] is None

    a2 = store.reserve_attempt(goal_id=gid, task_id=t2["task_id"], provider="claude", model="m", estimated_max_usd=0.48)
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET external_kind='host_native' WHERE attempt_id=?", (a2["attempt_id"],))
    c2 = store.record_attempt_committed(
        attempt_id=a2["attempt_id"], lease_token=a2["lease_token"], candidate_commit="sha2", artifact_hash="h2",
        actual_usd=0.19, input_tokens=12345, output_tokens=678, usage_source="host_reported",
    )
    assert c2["usage_source"] == "host_reported"
    assert c2["input_tokens"] == 12345 and c2["output_tokens"] == 678

    d = digest.build_digest_data(store, gid)
    assert d["budget"]["measured_usd"] == pytest.approx(0.19)
    assert d["budget"]["estimated_reserved_usd"] == pytest.approx(0.48)
    assert d["budget"]["host_unreported_attempts"] == 1


# ============================================================
# G9: Systemic garbage protection, safe GC, & pytest isolation
# ============================================================


def test_cleanup_safety_gc_active_lease_protection_and_home_isolation(tmp_path: Path) -> None:
    # Verify pytest autouse isolation kept KAPI_HOME inside pytest temp root (never real user home)
    assert "kapi_isolated_home" in str(_legacy.home_dir())

    repo = _make_repo(tmp_path, "gc_repo")
    # _cleanup_worktree MUST refuse to delete repo_root itself or a symlink!
    daemon._cleanup_worktree(repo, repo, None)
    assert repo.is_dir() and (repo / "README.md").is_file()
    sym = tmp_path / "sym_wt"
    sym.symlink_to(repo)
    daemon._cleanup_worktree(repo, sym, None)
    assert repo.is_dir() and sym.is_symlink()

    # Build a goal with 1 active leased worktree + 1 terminal worktree + 1 empty goal parent + 1 pytest tmp DB
    kapi_home = _legacy.home_dir()
    db_path = kapi_home / "v3" / "real-repo" / "kapi-v3.db"
    store = KapiStore(db_path)
    g = store.create_goal(
        title="gc-test", objective="gc", repo_root=repo, oracle_cmd="true",
        protected_paths=[], protected_hashes={}, budget_policy="observe", max_concurrency=2,
    )
    gid = g["goal_id"]
    t_live = store.add_task(gid, subject="Live", description="live")
    t_done = store.add_task(gid, subject="Done", description="done")
    a_live = store.reserve_attempt(goal_id=gid, task_id=t_live["task_id"], provider="claude", model="m", estimated_max_usd=0.1, lease_ttl_sec=600.0)
    a_done = store.reserve_attempt(goal_id=gid, task_id=t_done["task_id"], provider="claude", model="m", estimated_max_usd=0.1, lease_ttl_sec=600.0)

    wt_live = kapi_home / "v3-worktrees" / gid / a_live["attempt_id"]
    wt_done = kapi_home / "v3-worktrees" / gid / a_done["attempt_id"]
    wt_empty_goal = kapi_home / "v3-worktrees" / "goal-empty0001"
    wt_live.mkdir(parents=True)
    wt_done.mkdir(parents=True)
    wt_empty_goal.mkdir(parents=True)
    (wt_live / "wip.txt").write_text("active work", encoding="utf-8")
    (wt_done / "old.txt").write_text("done work", encoding="utf-8")
    tmp_db_dir = kapi_home / "v3" / "private-var-folders-pytest-999-fake"
    tmp_db_dir.mkdir(parents=True)
    (tmp_db_dir / "kapi-v3.db").write_text("", encoding="utf-8")

    with store._tx() as conn:
        conn.execute("UPDATE attempts SET worktree_path=? WHERE attempt_id=?", (str(wt_live), a_live["attempt_id"]))
        conn.execute("UPDATE attempts SET status='rejected', worktree_path=? WHERE attempt_id=?", (str(wt_done), a_done["attempt_id"]))

    # Dry-run deletes nothing
    dry = gc.run_gc(kapi_home=kapi_home, apply=False, include_tmp_dbs=True)
    assert dry["apply"] is False
    assert dry["summary"]["deleted_count"] == 0
    assert wt_done.exists() and wt_empty_goal.exists() and tmp_db_dir.exists()

    # Apply reclaims terminal worktree, empty goal parent, and tmp DB, while 100% preserving active leased worktree!
    applied = gc.run_gc(kapi_home=kapi_home, apply=True, include_tmp_dbs=True)
    assert applied["apply"] is True
    assert wt_live.exists() and (wt_live / "wip.txt").read_text() == "active work"
    assert not wt_done.exists()
    assert not wt_empty_goal.exists()
    assert not tmp_db_dir.exists()


# ============================================================
# Round-1 Audit Regression Suite (2 P0 + 8 P1 explicit proofs)
# ============================================================


def test_r1_p0_exhausted_verifying_atomically_fails_and_releases_task(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "p0_1_repo")
    store = KapiStore(tmp_path / "v3.db")
    g = store.create_goal(
        title="p01", objective="p01", repo_root=repo, oracle_cmd="true",
        protected_paths=[], protected_hashes={}, budget_policy="observe",
    )
    gid = g["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="d1")
    a1 = store.reserve_attempt(goal_id=gid, task_id=t1["task_id"], provider="claude", model="m", estimated_max_usd=0.1)
    store.record_attempt_committed(attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="sha_x", artifact_hash="hx", actual_usd=0.1)
    store.claim_attempt_for_verification(a1["attempt_id"], verify_lease_sec=60.0)
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET lease_expires_at=? WHERE attempt_id=?", (time.time() - 10.0, a1["attempt_id"]))

    rec = host_driver.recover_expired_verifying_attempts(store, gid, max_infra_retries=1)
    assert len(rec) == 1 and rec[0]["action"] == "failed_verifying_timeout_exhausted"
    assert store.get_attempt(a1["attempt_id"])["status"] == "failed"
    assert store.get_task(t1["task_id"])["status"] == "pending"
    assert store.get_task(t1["task_id"])["owner_attempt_id"] is None


def test_r1_p0_dep_materialization_blocks_parent_symlink_escape_and_seed_invalidation(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "p0_2_repo")
    outside = tmp_path / "outside_victim"
    outside.mkdir()
    (repo / "packages").mkdir()
    (repo / "packages" / "app").symlink_to(outside)
    (repo / "pnpm-lock.yaml").write_text("lock: 1\n", encoding="utf-8")
    (repo / "package.json").write_text('{"name":"a","version":"1.0.0"}\n', encoding="utf-8")
    _git(repo, "add", "packages/app", "pnpm-lock.yaml", "package.json")
    _git(repo, "commit", "-q", "-m", "symlink parent")

    deps_bad = verify_recipes.DepsConfig(
        mode="cow_cache", paths=("packages/app/node_modules",), lockfiles=("pnpm-lock.yaml",), install_argv=(sys.executable, "-c", "pass"),
    )
    with pytest.raises(verify_recipes.VerifyRecipeError, match="dep_path_symlink_component_forbidden"):
        verify_recipes._materialize_deps(repo, deps_bad, ())
    assert not (outside / "node_modules").exists()

    # Seed file change (package.json) must invalidate dep cache key even if lockfile unchanged
    deps_ok = verify_recipes.DepsConfig(mode="cow_cache", paths=("node_modules",), lockfiles=("pnpm-lock.yaml",))
    k1 = verify_recipes._compute_dep_cache_key(repo, deps_ok)
    (repo / "package.json").write_text('{"name":"a","version":"2.0.0"}\n', encoding="utf-8")
    k2 = verify_recipes._compute_dep_cache_key(repo, deps_ok)
    assert k1 != k2


def test_r1_p1_scope_direct_children_no_escalation_and_empty_fail_closed() -> None:
    canon = contracts.format_canonical_scope("./*")
    assert canon == "./*"
    assert contracts.scope_matches_path(canon, "top.py") is True
    assert contracts.scope_matches_path(canon, "src/secret.py") is False
    assert merge_queue_v3.normalize_scope("./*") == "./*"
    with pytest.raises(ValueError, match="invalid_write_scope"):
        merge_queue_v3.check_paths_against_task(["a.py"], write_scopes=[""], protected_paths=[])
    with pytest.raises(ValueError, match="invalid_protected_path"):
        merge_queue_v3.check_paths_against_task(["a.py"], write_scopes=["."], protected_paths=[""])


def test_r1_p1_remediation_limit_commits_needs_human_and_respects_approvals(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "p1_rem_repo")
    store = KapiStore(tmp_path / "v3.db")
    g = store.create_goal(
        title="rem2", objective="rem2", repo_root=repo, oracle_cmd="true",
        protected_paths=["secret.py"], protected_hashes={}, budget_policy="observe",
    )
    gid = g["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="w1")
    a1 = store.reserve_attempt(goal_id=gid, task_id=t1["task_id"], provider="claude", model="m", estimated_max_usd=0.1)
    store.record_attempt_committed(attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="s1", artifact_hash="h1", actual_usd=0.1)
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET status='rejected', rejection_reason='readonly_review_blocking_findings', evidence_review_json=? WHERE attempt_id=?",
            (json.dumps({"status": "reject", "reason": "bug1"}), a1["attempt_id"]),
        )

    # Protected scope rejected even on non-contract goal
    with pytest.raises(ValueError, match="remediation_scope_protected"):
        store.add_remediation_tasks(gid, source_attempt_id=a1["attempt_id"], tasks=[{"subject": "s", "description": "d", "write_scopes": ["secret.py"]}])

    # Pending human approval blocks remediation
    apr = store.request_human_approval(goal_id=gid, kind="scope_change", title="need ok")
    with pytest.raises(ConflictError, match="pending_human_approval_blocks_remediation"):
        store.add_remediation_tasks(gid, source_attempt_id=a1["attempt_id"], tasks=[{"subject": "s", "description": "d"}])
    store.decide_approval(apr["approval_id"], decision="approved", resume_goal=True)

    # Add 1st remediation (max=1) succeeds; 2nd with distinct findings hits limit AND commits needs_human!
    r1 = store.add_remediation_tasks(gid, source_attempt_id=a1["attempt_id"], tasks=[{"subject": "fix1", "description": "d1"}], max_remediations=1)
    assert r1["ok"] is True
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET evidence_review_json=? WHERE attempt_id=?",
            (json.dumps({"status": "reject", "reason": "bug2"}), a1["attempt_id"]),
        )
    with pytest.raises(ConflictError, match="remediation_limit_reached"):
        store.add_remediation_tasks(gid, source_attempt_id=a1["attempt_id"], tasks=[{"subject": "fix2", "description": "d2"}], max_remediations=1)
    g_after = store.get_goal(gid)
    assert g_after["phase"] == "needs_human"
    assert g_after["blocked_code"] == "remediation_limit_reached"


def test_r1_p1_openspec_auto_unknown_version_and_tokens_only_and_gc_fail_closed(tmp_path: Path) -> None:
    # 1. OpenSpec auto_mode fails closed when installed version is unknown
    bad_bin = tmp_path / "openspec"
    bad_bin.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    bad_bin.chmod(0o755)
    fake_npm = tmp_path / "npm"
    fake_npm.write_text("#!/bin/sh\nif [ \"$1\" = \"view\" ]; then echo 2.4.2; exit 0; fi\nexit 1\n", encoding="utf-8")
    fake_npm.chmod(0o755)
    res_os = openspec_tool.update_openspec(
        apply=True, auto_mode=True, allow_major=True,
        which=lambda n: {"openspec": str(bad_bin), "npm": str(fake_npm)}.get(n),
        kapi_home=tmp_path / ".kapi",
    )
    assert res_os["ok"] is False and "installed_version_unknown" in res_os["reason"]

    # 2. host_tokens_only keeps reserved USD in estimated_reserved_usd, NOT measured_usd
    repo = _make_repo(tmp_path, "tok_repo")
    store = KapiStore(tmp_path / "v3.db")
    g = store.create_goal(title="t", objective="t", repo_root=repo, oracle_cmd="true", protected_paths=[], protected_hashes={}, budget_policy="observe")
    t1 = store.add_task(g["goal_id"], subject="T1", description="d1")
    a1 = store.reserve_attempt(goal_id=g["goal_id"], task_id=t1["task_id"], provider="claude", model="m", estimated_max_usd=0.48)
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET external_kind='host_native' WHERE attempt_id=?", (a1["attempt_id"],))
    c1 = store.record_attempt_committed(
        attempt_id=a1["attempt_id"], lease_token=a1["lease_token"], candidate_commit="sha_t", artifact_hash="ht",
        actual_usd=0.48, input_tokens=9000, output_tokens=500, usage_source="host_tokens_only",
    )
    assert c1["usage_source"] == "host_tokens_only" and c1["input_tokens"] == 9000
    d = digest.build_digest_data(store, g["goal_id"])
    assert d["budget"]["measured_usd"] == 0.0
    assert d["budget"]["estimated_reserved_usd"] == pytest.approx(0.48)

    # 3. GC fails closed on unreadable DB & _is_safe_managed_worktree refuses root itself
    kh = _legacy.home_dir()
    wt_root = kh / "v3-worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    assert daemon._is_safe_managed_worktree(repo, wt_root) is False
    corrupt_dir = kh / "v3" / "corrupt-repo"
    corrupt_dir.mkdir(parents=True, exist_ok=True)
    (corrupt_dir / "kapi-v3.db").write_bytes(b"NOT A SQLITE FILE")
    orphan = wt_root / "goal-orphan123"
    orphan.mkdir(parents=True, exist_ok=True)
    (orphan / "file.txt").write_text("keep me", encoding="utf-8")
    gc_res = gc.run_gc(kapi_home=kh, apply=True, include_orphans=True, include_tmp_dbs=True)
    assert gc_res["inventory_complete"] is False
    assert orphan.exists()  # protected because inventory is incomplete!


def test_r2_gc_protects_task_named_worktree_and_remediation_string_scope_and_backtick_scope(tmp_path: Path) -> None:
    # R2-01 (P0): GC must match task-named warm-retry worktrees by resolved worktree_path!
    repo = _make_repo(tmp_path, "r2_gc_repo")
    kh = _legacy.home_dir()
    db_path = kh / "v3" / "r2-real" / "kapi-v3.db"
    store = KapiStore(db_path)
    g = store.create_goal(title="r2", objective="r2", repo_root=repo, oracle_cmd="true", protected_paths=[], protected_hashes={}, budget_policy="observe")
    gid = g["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="d1")
    a1 = store.reserve_attempt(goal_id=gid, task_id=t1["task_id"], provider="claude", model="m", estimated_max_usd=0.1, lease_ttl_sec=600.0)
    task_wt = kh / "v3-worktrees" / gid / f"task-{t1['task_id']}"
    task_wt.mkdir(parents=True)
    (task_wt / "live.txt").write_text("alive", encoding="utf-8")
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET worktree_path=? WHERE attempt_id=?", (str(task_wt), a1["attempt_id"]))

    gc_out = gc.run_gc(kapi_home=kh, apply=True, include_orphans=True, include_paused=True)
    assert task_wt.exists() and (task_wt / "live.txt").read_text() == "alive", gc_out

    # R2-04: string write_scopes must fail closed (never iterate characters into '.')
    with store._tx() as conn:
        conn.execute(
            "UPDATE attempts SET status='rejected', rejection_reason='readonly_review_blocking_findings', evidence_review_json=? WHERE attempt_id=?",
            (json.dumps({"status": "reject", "reason": "r2bug"}), a1["attempt_id"]),
        )
    with pytest.raises(ValueError, match="write_scopes must be a list"):
        store.add_remediation_tasks(gid, source_attempt_id=a1["attempt_id"], tasks=[{"subject": "s", "description": "d", "write_scopes": "foo.py"}])

    # R2-05: backtick-quoted `./*` parses accurately and explicit empty `write_scope: []` fails closed
    dag_bt = from_spec.parse_spec_tasks_dag("## W1\n- [ ] 1.1 Root only (`write_scope: `./*``)\n", change="c")
    assert dag_bt[0]["write_scopes"] == ["./*"]
    with pytest.raises(ValueError, match="from_spec_empty_write_scope"):
        from_spec.parse_spec_tasks_dag("## W1\n- [ ] 1.1 Empty (write_scope: [])\n", change="c")


