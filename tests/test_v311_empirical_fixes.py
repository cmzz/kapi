"""Regression & end-to-end tests for Kapi v3.1.1 empirical fixes.

Covers all 5 issues surfaced by real afternoon runs (2026-12-28):
1. Same-file remediation convergence brake (stops 5-8 round single-file whack-a-mole).
2. POSIX leading `KEY=VAL` env prefix support in `verify_recipes` / `run_gate`.
3. `dep_cache_install_failed` combined stdout+stderr error extraction (strips Node DEP0169 noise).
4. Duplicate empty-goal auto-supersession in `from_spec` + rich remediation surface in `kapi inbox`.
5. `gate_sessions.db` timing/convergence persistence + unified `gate.run` telemetry emission.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from kapi import telemetry
from kapi.v3 import (
    cli_v3,
    from_spec,
    gate,
    gate_format,
    gate_session,
    hub,
    readonly_review,
    review_plan,
    verify_recipes,
)
from kapi.v3.store import KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "demo-repo") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "parser.py").write_text(
        "\n".join([f"def line_{i}(): return {i}" for i in range(1, 121)]) + "\n",
        encoding="utf-8",
    )
    (repo / "caller.py").write_text("from parser import line_1\n\ndef run():\n    return line_1()\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# Fix 1: Same-file remediation convergence brake
# ---------------------------------------------------------------------------


def test_extract_diff_changed_lines_and_convergence_filter(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path)
    lines = (repo / "parser.py").read_text(encoding="utf-8").splitlines()
    lines[9] = "def line_10(): return 100  # edited near line 10"
    (repo / "parser.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _git(repo, "add", "parser.py")
    _git(repo, "commit", "-m", "edit line 10")
    head_sha = _git(repo, "rev-parse", "HEAD")

    changed_lines = review_plan.extract_diff_changed_lines(repo, base_sha, head_sha)
    assert "parser.py" in changed_lines
    assert any(lo <= 10 <= hi for lo, hi in changed_lines["parser.py"])

    mounted = {"demo-repo": repo}
    # Round 2: finding at line 100 (far from edited line 10) is deferred; finding at line 12 (in hunk ±15) still blocks
    f_far = {
        "severity": "high",
        "defect_type": "bug",
        "repo": "demo-repo",
        "file": "parser.py",
        "line": 100,
        "issue": "speculative far-away edge case",
        "fix": "harden line 100",
    }
    verdict, blk, non_blk, _, _, rej = readonly_review.filter_readonly_findings(
        "reject",
        [f_far],
        mounted,
        "demo-repo",
        remediation_changed_files={"parser.py"},
        prior_finding_files={"parser.py"},
        remediation_round=2,
        remediation_changed_lines=changed_lines,
        prior_finding_ids=set(),
    )
    assert verdict == "approve"
    assert rej is None
    assert blk == []
    assert len(non_blk) == 1
    assert non_blk[0]["remediation_scope"] == "same_file_untouched_hunk_deferred"

    f_near = {**f_far, "line": 12, "issue": "direct regression in edited hunk"}
    verdict_n, blk_n, _, _, _, rej_n = readonly_review.filter_readonly_findings(
        "reject",
        [f_near],
        mounted,
        "demo-repo",
        remediation_changed_files={"parser.py"},
        prior_finding_files={"parser.py"},
        remediation_round=2,
        remediation_changed_lines=changed_lines,
        prior_finding_ids=set(),
    )
    assert verdict_n == "reject"
    assert rej_n == "readonly_review_blocking_findings"
    assert len(blk_n) == 1

    # Round 3: brand-new same-file speculative `bug` finding inside edited hunk is deferred via convergence_cap_deferred,
    # BUT critical / security / contract-break / missing-requirement / in-hunk regression / caller regression /
    # unresolved prior_finding_id / UNTOUCHED prior anchor (even with rephrased prose!) STILL BLOCK!
    verdict_r3, blk_r3, nb_r3, _, _, _ = readonly_review.filter_readonly_findings(
        "reject",
        [f_near],
        mounted,
        "demo-repo",
        remediation_changed_files={"parser.py"},
        prior_finding_files={"parser.py"},
        remediation_round=3,
        remediation_changed_lines=changed_lines,
        prior_finding_ids=set(),
        prior_finding_lines={"parser.py": [10]},
    )
    assert verdict_r3 == "approve"
    assert blk_r3 == []
    assert nb_r3[0]["remediation_scope"] == "convergence_cap_deferred"

    # Unfixed prior anchor at line 100 that remediation NEVER touched MUST still block on Round 2 AND Round 3
    # even when the reviewer completely rewords the issue text (prose-hash immunity)!
    f_reworded_unfixed = {
        **f_far,
        "line": 100,
        "issue": "completely rephrased description of the unfixed defect at line 100",
    }
    for rnd in (2, 3):
        v_unf, b_unf, _, _, _, _ = readonly_review.filter_readonly_findings(
            "reject",
            [f_reworded_unfixed],
            mounted,
            "demo-repo",
            remediation_changed_files={"parser.py"},
            prior_finding_files={"parser.py"},
            remediation_round=rnd,
            remediation_changed_lines=changed_lines,
            prior_finding_ids=set(),
            prior_finding_lines={"parser.py": [100]},
        )
        assert v_unf == "reject", f"untouched prior anchor must block on round {rnd}"
        assert len(b_unf) == 1

    # Direct in-hunk `regression`, `security`, and `contract-break` MUST still block on Round 3!
    for dtype in ("regression", "security", "contract-break"):
        f_prot = {**f_near, "defect_type": dtype, "issue": f"real {dtype} defect"}
        v_p, b_p, _, _, _, _ = readonly_review.filter_readonly_findings(
            "reject",
            [f_prot],
            mounted,
            "demo-repo",
            remediation_changed_files={"parser.py"},
            prior_finding_files={"parser.py"},
            remediation_round=3,
            remediation_changed_lines=changed_lines,
            prior_finding_ids=set(),
        )
        assert v_p == "reject", f"{dtype} must block on round 3"
        assert len(b_p) == 1

    # Brand-new / newly-touched file NOT in prior_files MUST still block on Round 3!
    f_new_file = {
        "severity": "high",
        "defect_type": "bug",
        "repo": "demo-repo",
        "file": "caller.py",
        "line": 4,
        "issue": "new bug introduced in newly edited file",
        "fix": "fix caller",
    }
    v_nf, b_nf, _, _, _, _ = readonly_review.filter_readonly_findings(
        "reject",
        [f_new_file],
        mounted,
        "demo-repo",
        remediation_changed_files={"parser.py", "caller.py"},
        prior_finding_files={"parser.py"},
        remediation_round=3,
        remediation_changed_lines=changed_lines,
        prior_finding_ids=set(),
    )
    assert v_nf == "reject"
    assert len(b_nf) == 1

    # Unresolved prior_finding_id MUST still block on Round 3!
    prior_fid = review_plan.fingerprint_finding(f_near, default_repo_key="demo-repo")
    verdict_unfixed, blk_unfixed, _, _, _, _ = readonly_review.filter_readonly_findings(
        "reject",
        [f_near],
        mounted,
        "demo-repo",
        remediation_changed_files={"parser.py"},
        prior_finding_files={"parser.py"},
        remediation_round=3,
        remediation_changed_lines=changed_lines,
        prior_finding_ids={prior_fid},
    )
    assert verdict_unfixed == "reject"
    assert len(blk_unfixed) == 1

    # Critical finding MUST still block on Round 3!
    f_crit = {**f_near, "severity": "critical", "defect_type": "security", "issue": "auth bypass"}
    verdict_crit, blk_crit, _, _, _, _ = readonly_review.filter_readonly_findings(
        "reject",
        [f_crit],
        mounted,
        "demo-repo",
        remediation_changed_files={"parser.py"},
        prior_finding_files={"parser.py"},
        remediation_round=3,
        remediation_changed_lines=changed_lines,
        prior_finding_ids=set(),
    )
    assert verdict_crit == "reject"
    assert len(blk_crit) == 1

    # Caller regression MUST still block on Round 3!
    f_caller = {
        "severity": "high",
        "defect_type": "regression",
        "repo": "demo-repo",
        "file": "caller.py",
        "line": 4,
        "issue": "caller broken by parser change",
        "fix": "fix caller",
    }
    verdict_cal, blk_cal, _, _, _, _ = readonly_review.filter_readonly_findings(
        "reject",
        [f_caller],
        mounted,
        "demo-repo",
        remediation_changed_files={"parser.py"},
        remediation_caller_files={"caller.py"},
        prior_finding_files={"parser.py"},
        remediation_round=3,
        remediation_changed_lines=changed_lines,
        prior_finding_ids=set(),
    )
    assert verdict_cal == "reject"
    assert len(blk_cal) == 1


def test_review_prompt_includes_convergence_discipline_on_round_2(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path)
    cand = readonly_review.RepoCandidate(
        repo_key="demo-repo",
        repo_root=repo,
        base_sha=base_sha,
        candidate_sha=base_sha,
    )
    prompt = readonly_review._build_review_prompt(
        title="Gate",
        objective="Audit",
        candidates=[cand],
        mounted={"demo-repo": repo},
        diff_stats={"demo-repo": "parser.py | 2 +-"},
        remediation_context={
            "prev_rejected_sha": base_sha,
            "remediation_round": 2,
            "prior_findings": [
                {"finding_id": "abc", "severity": "high", "defect_type": "bug", "file": "parser.py", "line": 10, "issue": "old"}
            ],
        },
    )
    assert "CONVERGENCE DISCIPLINE (Remediation Round 2)" in prompt


def test_gate_session_counts_distinct_rejected_commits_and_converges_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(tmp_path)
    gate_db = tmp_path / "gate_sessions.db"
    tel_dir = tmp_path / "telemetry"
    monkeypatch.setenv("KAPI_TELEMETRY_ROOT", str(tel_dir))

    call_idx = {"n": 0}

    def _fake_reviewer(**kwargs: Any) -> str:
        call_idx["n"] += 1
        # Every round invents a brand-new adversarial high finding at a different line of parser.py!
        payload = {
            "verdict": "reject",
            "summary": f"whack-a-mole round {call_idx['n']}",
            "findings": [
                {
                    "severity": "high",
                    "defect_type": "bug",
                    "repo": "demo-repo",
                    "file": "parser.py",
                    "line": 10 + call_idx["n"],
                    "issue": f"brand new synthetic micro-edge #{call_idx['n']}",
                    "fix": f"patch #{call_idx['n']}",
                }
            ],
        }
        return json.dumps(payload)

    def _commit_edit(line_idx: int, val: int) -> str:
        lines = (repo / "parser.py").read_text(encoding="utf-8").splitlines()
        lines[line_idx] = f"def line_{line_idx + 1}(): return {val}"
        (repo / "parser.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
        _git(repo, "add", "parser.py")
        _git(repo, "commit", "-m", f"fix {val}")
        return _git(repo, "rev-parse", "HEAD")

    test_cmd = f"{sys.executable} -c \"import parser; assert parser.line_1() == 1\""

    # Commit 1 -> Initial rejection (remediation_round=0)
    _commit_edit(10, 1001)
    r1 = gate.run_gate(
        repo,
        base_ref=base_sha,
        test_cmd=test_cmd,
        review_engine="codex",
        author_vendor="anthropic",
        review_runner=_fake_reviewer,
        gate_db_path=gate_db,
    )
    assert not r1["passed"]
    assert r1["remediation_round"] == 0

    # Re-run on the EXACT same commit -> must NOT advance remediation_round!
    r1_dup = gate.run_gate(
        repo,
        base_ref=base_sha,
        test_cmd=test_cmd,
        review_engine="codex",
        author_vendor="anthropic",
        review_runner=_fake_reviewer,
        gate_db_path=gate_db,
    )
    assert not r1_dup["passed"]
    assert r1_dup["remediation_round"] == 0

    # Commit 2 -> Remediation round 1 (still blocks same-file high)
    _commit_edit(11, 1002)
    r2 = gate.run_gate(
        repo,
        base_ref=base_sha,
        test_cmd=test_cmd,
        review_engine="codex",
        author_vendor="anthropic",
        review_runner=_fake_reviewer,
        gate_db_path=gate_db,
    )
    assert not r2["passed"]
    assert r2["remediation_round"] == 1

    # Commit 3 -> Remediation round 2 (edits line 12, finding at line 14 is within ±15 -> blocks)
    _commit_edit(12, 1003)
    r3 = gate.run_gate(
        repo,
        base_ref=base_sha,
        test_cmd=test_cmd,
        review_engine="codex",
        author_vendor="anthropic",
        review_runner=_fake_reviewer,
        gate_db_path=gate_db,
    )
    assert not r3["passed"]
    assert r3["remediation_round"] == 2

    # Commit 4 -> Remediation round 3 (brand-new synthetic high finding hits convergence_cap_deferred -> CONVERGES!)
    _commit_edit(13, 1004)
    r4 = gate.run_gate(
        repo,
        base_ref=base_sha,
        test_cmd=test_cmd,
        review_engine="codex",
        author_vendor="anthropic",
        review_runner=_fake_reviewer,
        gate_db_path=gate_db,
    )
    assert r4["passed"] is True
    assert r4["merge_eligible"] is True
    assert r4["remediation_round"] == 3
    assert r4["review"]["deferred_remediation_count"] == 1
    assert r4["review"]["non_blocking"][0]["remediation_scope"] == "convergence_cap_deferred"

    # Markdown formatter surfaces remediation round & deferred count
    md = gate_format.format_gate_markdown(r4)
    assert "Round 3" in md
    assert "deferred_advisories=1" in md

    # Fix 5: Verify gate_sessions.db persisted timing & convergence metrics
    con = sqlite3.connect(gate_db)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT summary_json FROM gate_runs ORDER BY created_at").fetchall()
    con.close()
    last_sum = json.loads(rows[-1]["summary_json"])
    assert last_sum["duration_ms"] >= 0
    assert last_sum["oracle_duration_ms"] >= 0
    assert last_sum["review_duration_ms"] >= 0
    assert last_sum["remediation_round"] == 3
    assert last_sum["deferred_count"] == 1
    assert last_sum["passed"] is True

    # Fix 5: Verify unified telemetry stream received valid `gate.run` events matching EMIT_FIELD_CONTRACT
    ev_file = tel_dir / "events.ndjson"
    assert ev_file.is_file()
    events = [json.loads(ln) for ln in ev_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    gate_events = [e for e in events if e.get("kind") == "gate.run"]
    assert len(gate_events) >= 4
    contract_keys = telemetry.EMIT_FIELD_CONTRACT["gate.run"]
    for ev in gate_events:
        assert contract_keys.issubset(ev.keys())


# ---------------------------------------------------------------------------
# Fix 2: POSIX leading `KEY=VAL` inline env prefix in verify_recipes & run_gate
# ---------------------------------------------------------------------------


def test_split_leading_env_argv_and_verify_recipes_execution(tmp_path: Path) -> None:
    env_map, cmd = verify_recipes.split_leading_env_argv(["PYTHONPATH=backend", "FOO=bar=baz", "pytest", "-q"])
    assert env_map == {"PYTHONPATH": "backend", "FOO": "bar=baz"}
    assert cmd == ("pytest", "-q")

    # Bare assignment without executable must NOT strip (stays fail-closed for preflight)
    env_bare, cmd_bare = verify_recipes.split_leading_env_argv(["PYTHONPATH=backend"])
    assert env_bare == {}
    assert cmd_bare == ("PYTHONPATH=backend",)

    repo, base_sha = _init_repo(tmp_path, name="env-prefix-repo")
    (repo / "backend").mkdir()
    (repo / "backend" / "mod_ok.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add backend pkg")

    # Real preflight + execution with `PYTHONPATH=backend` inline prefix!
    chk = verify_recipes.VerifyCheck(
        name="env-py",
        argv=("PYTHONPATH=backend", sys.executable, "-c", "import mod_ok; assert mod_ok.VALUE == 42"),
    )
    cfg = verify_recipes.VerifyConfig(version=1, source_path=None, checks=(chk,))
    pf = verify_recipes.run_preflight(cfg, repo)
    assert pf["ok"] is True
    assert pf["missing_bins"] == []

    res = verify_recipes.run_verify_recipes(cfg, repo, tmp_path / "artifacts")
    assert res["passed"] is True
    assert res["infra_blocked"] is False

    # End-to-end `kapi gate --test-cmd "PYTHONPATH=backend ..."` passes cleanly!
    gres = gate.run_gate(
        repo,
        base_ref=base_sha,
        test_cmd=f"PYTHONPATH=backend {sys.executable} -c \"import mod_ok; assert mod_ok.VALUE == 42\"",
        review_engine="off",
        gate_db_path=tmp_path / "env_gate.db",
    )
    assert gres["passed"] is True
    assert gres["infra_blocked"] is False

    # Security hardening: dangerous loader/override env vars & path-escaping PYTHONPATH MUST be rejected!
    for bad_argv in (
        ["LD_PRELOAD=/tmp/evil.so", "pytest"],
        ["DYLD_INSERT_LIBRARIES=/tmp/evil.dylib", "pytest"],
        ["PATH=/tmp/fakebin", "pytest"],
        ["NODE_OPTIONS=--require=/tmp/x.js", "node", "-v"],
        ["KAPI_INTERNAL_SUBPROCESS=1", "pytest"],
        ["PYTHONPATH=/etc", "pytest"],
        ["PYTHONPATH=../outside", "pytest"],
    ):
        with pytest.raises(verify_recipes.VerifyRecipeError):
            verify_recipes.split_leading_env_argv(bad_argv)

    # Protected-path pinning MUST NOT be evaded by `FOO=1 sh -c "python scripts/check.py"`!
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "check.py").write_text("print('ok')\n", encoding="utf-8")
    pinned = verify_recipes.discover_referenced_scripts(
        ["FOO=1", "sh", "-c", "python scripts/check.py"], repo, "."
    )
    assert "scripts/check.py" in pinned


def test_extract_diff_changed_lines_ignores_added_plus_plus_content_lines(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, name="diff-state-repo")
    # Add lines literally starting with `++ ` (which render as `+++ ...` in unified diff!)
    # and a non-ASCII filename to verify `-c core.quotepath=false`.
    (repo / "parser.py").write_text(
        (repo / "parser.py").read_text(encoding="utf-8") + "++ /dev/null\n++ b/fake.py\nx = 1\n",
        encoding="utf-8",
    )
    (repo / "中文模块.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add tricky diff lines")
    head_sha = _git(repo, "rev-parse", "HEAD")

    cl = review_plan.extract_diff_changed_lines(repo, base_sha, head_sha)
    assert "parser.py" in cl
    assert "fake.py" not in cl
    assert "中文模块.py" in cl


# ---------------------------------------------------------------------------
# Fix 3: `dep_cache_install_failed` error extraction strips Node DEP0169 noise & redacts secrets
# ---------------------------------------------------------------------------


def test_summarize_install_failure_filters_node_deprecation_noise() -> None:
    stdout = (
        "Scope: all 4 workspace projects\n"
        "ERR_PNPM_LOCKFILE_OUTDATED Cannot install with frozen-lockfile because package.json changed\n"
        "https://user:ghp_1234567890abcdefghijklmnopqrstuvwx@github.com/org/repo.git\n"
    )
    stderr = (
        "(node:33324) [DEP0169] DeprecationWarning: `url.parse()` behavior is not standardized and prone to errors.\n"
        "CVEs are not issued for `url.parse()` vulnerabilities.\n"
        "(Use `node --trace-deprecation ...` to show where the warning was created)\n"
    )
    summary = verify_recipes._summarize_install_failure(stdout, stderr, max_chars=1200)
    assert "ERR_PNPM_LOCKFILE_OUTDATED" in summary
    assert "DeprecationWarning" not in summary
    assert "ghp_1234567890" not in summary

    # Fallback: if ONLY deprecation warnings exist, do not return empty
    only_warn = verify_recipes._summarize_install_failure("", stderr, max_chars=1200)
    assert "DEP0169" in only_warn


# ---------------------------------------------------------------------------
# Fix 4: Duplicate empty-goal hygiene in from_spec + rich inbox remediation view
# ---------------------------------------------------------------------------


def test_from_spec_supersedes_untouched_empty_duplicate_goals(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path, name="spec-dup-repo")
    change_dir = repo / "openspec" / "changes" / "demo-fix"
    (change_dir / "specs" / "core").mkdir(parents=True)
    (change_dir / "proposal.md").write_text("# Proposal\nFix parser.\n", encoding="utf-8")
    (change_dir / "design.md").write_text("# Design\nUpdate parser.py.\n", encoding="utf-8")
    (change_dir / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: Parser\nParser SHALL return ok.\n\n#### Scenario: Works\n- **WHEN** called\n- **THEN** returns ok\n",
        encoding="utf-8",
    )
    (change_dir / "tasks.md").write_text("- [ ] 1.1 Update parser.py\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add openspec")

    db_path = tmp_path / "kapi-v3.db"
    r1 = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-fix",
        test_cmd=f"{sys.executable} -c 'print(1)'",
        yes=True,
        db_path=db_path,
    )
    g1_id = r1["goal"]["goal_id"]

    # Second launch with tweaked test_cmd on same (repo, base_branch, title) -> supersedes untouched g1!
    r2 = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-fix",
        test_cmd=f"{sys.executable} -c 'print(2)'",
        yes=True,
        db_path=db_path,
    )
    g2_id = r2["goal"]["goal_id"]
    assert g2_id != g1_id
    assert r2.get("superseded_empty_goals") == [g1_id]

    store = KapiStore(db_path)
    g1_after = store.get_goal(g1_id)
    assert g1_after["phase"] == "aborted"
    assert g1_after["blocked_code"] == "superseded_empty_goal"
    assert store.get_goal(g2_id)["phase"] == "active"

    # Replaying r1's exact idempotent request MUST NOT abort g2!
    r1_replay = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-fix",
        test_cmd=f"{sys.executable} -c 'print(1)'",
        yes=True,
        db_path=db_path,
    )
    assert r1_replay["goal"]["goal_id"] == g1_id
    assert store.get_goal(g2_id)["phase"] == "active"

    # If g2 has a reserved attempt, launching g3 MUST NOT abort g2 and must warn in active_sibling_goals!
    g2_tasks = store.list_tasks(g2_id)
    with store._tx() as conn:
        conn.execute(
            """
            INSERT INTO attempts (
                attempt_id, goal_id, task_id, goal_revision, lease_token, lease_expires_at,
                idempotency_key, provider, model, generator_vendor, worktree_path, attempt_branch,
                base_commit, candidate_commit, status, created_at, updated_at
            ) VALUES ('att-live-1', ?, ?, 1, 'tok', 9999999999, 'idem-live', 'claude', 'sonnet', 'anthropic',
                      ?, 'br', 'a', 'b', 'running', 100.0, 100.0)
            """,
            (g2_id, g2_tasks[0]["task_id"], str(repo)),
        )
    r3 = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-fix",
        test_cmd=f"{sys.executable} -c 'print(3)'",
        yes=True,
        db_path=db_path,
    )
    assert store.get_goal(g2_id)["phase"] == "active"
    assert g2_id in (r3.get("active_sibling_goals") or [])


def test_inbox_surfaces_final_review_remediation_findings(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path, name="inbox-rem-repo")
    db_path = tmp_path / "inbox-kapi-v3.db"
    store = KapiStore(db_path)
    g = store.create_goal(
        title="voice-fix",
        objective="Fix voice recording",
        repo_root=repo,
        oracle_cmd=f"{sys.executable} -c 'print(1)'",
        base_branch="main",
        verifier_review_mode="milestone",
    )
    gid = g["goal_id"]
    final_tid = "final-test-001"

    # Insert a final task + rejected final attempt with structured readonly_review blocking findings and move goal to needs_human
    er_payload = {
        "status": "reject",
        "rejection_reason": "readonly_review_blocking_findings",
        "readonly_review": {
            "verdict": "reject",
            "blocking": [
                {
                    "finding_id": "deadbeef1234",
                    "severity": "high",
                    "file": "parser.py",
                    "line": 42,
                    "issue": "Swallowed disk write error in checkpoint persist()",
                }
            ],
        },
    }
    with store._tx() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, goal_id, goal_revision, revision, subject, description, kind, status,
                depends_on_json, write_scopes_json, priority, retry_count, max_retries, created_at, updated_at
            ) VALUES (?, ?, 1, 1, 'Full acceptance', 'Verify', 'final', 'failed', '[]', '[]', 100, 1, 1, 99.0, 101.0)
            """,
            (final_tid, gid),
        )
        conn.execute(
            """
            INSERT INTO attempts (
                attempt_id, goal_id, task_id, goal_revision, lease_token, lease_expires_at,
                idempotency_key, provider, model, generator_vendor, worktree_path, attempt_branch,
                base_commit, candidate_commit, status, evidence_review_json, rejection_reason, created_at, updated_at
            ) VALUES (?, ?, ?, 1, 'tok', 9999999999, 'idem-1', 'oracle', '1', 'oracle', ?, 'br', 'abc', 'def',
                      'rejected', ?, 'readonly_review_blocking_findings', 100.0, 101.0)
            """,
            ("att-final-1", gid, final_tid, str(repo), json.dumps(er_payload)),
        )
        conn.execute(
            """
            UPDATE goals SET phase = 'needs_human', blocked_code = 'final_review_remediation_required',
                             blocked_message = 'Final verification rejected (readonly_review_blocking_findings)',
                             revision = revision + 1
            WHERE goal_id = ?
            """,
            (gid,),
        )

    inbox = hub.collect_inbox(local_stores=[db_path], include_remote=False)
    assert inbox["summary"]["needs_you"] == 1
    item = inbox["items"][0]
    assert item["blocked_code"] == "final_review_remediation_required"
    assert "add_remediation" in item["allowed_actions"]
    det = item["details"]
    assert det["source_attempt_id"] == "att-final-1"
    assert det["remediation_rounds_used"] == 0  # 0 remediation.added events so far
    assert det["blocking_count"] == 1
    assert det["blocking_findings"][0]["file"] == "parser.py"
    assert det["blocking_findings"][0]["line"] == 42
    assert "kapi task add-remediation" in det["suggested_command"]

    rendered = cli_v3._format_inbox_text(inbox)
    assert "blocking=1" in rendered
    assert "parser.py:42" in rendered

    # Also verify Priority-0 `remediation_limit_reached` approval surfaces blocking + escalation findings!
    with store._tx() as conn:
        conn.execute(
            """
            UPDATE goals SET blocked_code = 'remediation_limit_reached' WHERE goal_id = ?
            """,
            (gid,),
        )
        conn.execute(
            """
            INSERT INTO human_approvals (approval_id, goal_id, kind, title, details_json, status, created_at)
            VALUES ('apr-remlim', ?, 'blocked_escalation', 'Remediation limit reached',
                    '{"reason": "remediation_limit_reached"}', 'pending', 102.0)
            """,
            (gid,),
        )
    inbox_p0 = hub.collect_inbox(local_stores=[db_path], include_remote=False)
    p0_item = inbox_p0["items"][0]
    assert p0_item["priority"] == 0
    assert p0_item["details"]["blocking_count"] == 1
    assert p0_item["details"]["source_attempt_id"] == "att-final-1"


def test_round2_audit_hardening_line_shift_ancestry_and_completed_approval(tmp_path: Path) -> None:
    # 1. Line shift projection across 30 inserted lines keeps untouched prior anchor blocking on Round 3!
    repo, sha0 = _init_repo(tmp_path, name="shift-repo")
    old_lines = (repo / "parser.py").read_text(encoding="utf-8").splitlines()
    # Insert 30 lines at top -> old line 100 shifts to line 130
    new_lines = [f"# header {i}" for i in range(30)] + old_lines
    (repo / "parser.py").write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    _git(repo, "add", "parser.py")
    _git(repo, "commit", "-m", "insert 30 header lines")
    sha1 = _git(repo, "rev-parse", "HEAD")

    proj = review_plan.project_lines_across_diff(repo, sha0, sha1, {"parser.py": [100]})
    assert proj["parser.py"] == [130]

    # Editing line 90 MUST NOT mark an untouched prior blocker at line 100 as edited on Round 3!
    mounted = {"shift-repo": repo}
    f_100 = {
        "severity": "high",
        "defect_type": "bug",
        "repo": "shift-repo",
        "file": "parser.py",
        "line": 100,
        "issue": "rephrased unfixed defect at line 100",
        "fix": "fix 100",
    }
    v_90, b_90, _, _, _, _ = readonly_review.filter_readonly_findings(
        "reject",
        [f_100],
        mounted,
        "shift-repo",
        remediation_changed_files={"parser.py"},
        prior_finding_files={"parser.py"},
        remediation_round=3,
        remediation_changed_lines={"parser.py": [(90, 90)]},
        prior_finding_ids=set(),
        prior_finding_lines={"parser.py": [100]},
    )
    assert v_90 == "reject"
    assert len(b_90) == 1

    # 2. gate_session ancestry ordering: re-running older passing commit sha0 AFTER rejected descendant sha1
    # must NOT discard sha1's unresolved rejection when evaluating descendant sha2!
    (repo / "parser.py").write_text("\n".join(new_lines) + "\n# sha2\n", encoding="utf-8")
    _git(repo, "add", "parser.py")
    _git(repo, "commit", "-m", "sha2")
    sha2 = _git(repo, "rev-parse", "HEAD")

    gdb = tmp_path / "ancestry.db"
    gate_session.record_gate_run(
        repo_root=repo,
        base_sha=sha0,
        head_sha=sha1,
        result={"passed": False, "review": {"blocking": [f_100]}},
        db_path=gdb,
    )
    # Re-run older passing commit sha0 AFTER sha1 was rejected
    gate_session.record_gate_run(
        repo_root=repo,
        base_sha=sha0,
        head_sha=sha0,
        result={"passed": True, "review": {"blocking": []}},
        db_path=gdb,
    )
    ctx = gate_session.load_gate_remediation_context(repo_root=repo, base_sha=sha0, head_sha=sha2, db_path=gdb)
    assert ctx is not None
    assert ctx["prev_rejected_sha"] == sha1

    # 3. Completed (approved) human_approvals row protects a 0-attempt goal from auto-supersession!
    db_path = tmp_path / "apr-protect.db"
    store = KapiStore(db_path)
    g1 = store.create_goal(title="demo", objective="obj", repo_root=repo, oracle_cmd="true", base_branch="main")
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO human_approvals (approval_id, goal_id, kind, title, details_json, status, created_at) "
            "VALUES ('apr-done', ?, 'budget_increase', 'Approved', '{}', 'approved', 100.0)",
            (g1["goal_id"],),
        )
    g2 = store.create_goal(title="demo", objective="obj", repo_root=repo, oracle_cmd="true", base_branch="main")
    sup, sibs = store.supersede_empty_goals_for_replacement(
        replacement_goal_id=g2["goal_id"], repo_root=repo, base_branch="main", title="demo"
    )
    assert sup == []
    assert any(s["goal_id"] == g1["goal_id"] for s in sibs)
    assert store.get_goal(g1["goal_id"])["phase"] == "active"

