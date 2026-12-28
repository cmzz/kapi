"""Tests for Kapi v3.1.0 Daily Driver UX & Speed Upgrades.

Covers:
1. Parallel Oracle + Cross-Vendor Review execution (`parallel_review=True` default, `--sequential-review` opt-out).
2. Fast-track `--review-only` (advisory only, permanently `merge_eligible=False`, works without `verify.toml`) + `--focus` / `--focus-file`.
3. Clean Markdown formatters (`--format markdown` for `kapi gate` and `kapi converge`).
4. Built-in first-class fixer presets (`kapi converge --fixer codex|claude|agy`) with fail-fast anti-self-review.
5. MCP `kapi_gate_run` v3.1.0 schema security (allows `review_only`/`focus_text`/`parallel_review`, forbids `test_cmd`/`focus_file`).
"""

from __future__ import annotations

import json
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import convergence as _convergence
from kapi.v3 import gate as _gate
from kapi.v3 import gate_format as _gate_format
from kapi.v3 import gate_session as _gate_session
from kapi.v3 import mcp_server as _mcp_server


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _commit_all(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


# ============================================================
# 1. Parallel Oracle + Cross-Vendor Review
# ============================================================


def test_gate_parallel_oracle_and_review_execute_concurrently_and_return_both_failures(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "par_repo")
    (repo / "svc.py").write_text("def ok():\n    return True\n", encoding="utf-8")
    base = _commit_all(repo, "base")

    (repo / "svc.py").write_text("def ok():\n    return False\n", encoding="utf-8")
    _commit_all(repo, "break ok")

    # Use a sentinel file so we prove Oracle and Review overlap in wall-clock time!
    oracle_started = tmp_path / "oracle_started.txt"
    review_saw_overlap = {"yes": False}

    oracle_cmd = (
        f'{sys.executable} -c "import pathlib, time; '
        f"pathlib.Path({str(oracle_started)!r}).write_text('started'); "
        'time.sleep(0.35); raise SystemExit(1)"'
    )

    def _concurrent_review_runner(**kwargs: Any) -> str:
        t_start = time.monotonic()
        while time.monotonic() - t_start < 1.0:
            if oracle_started.is_file():
                review_saw_overlap["yes"] = True
                break
            time.sleep(0.02)
        return json.dumps(
            {
                "verdict": "reject",
                "summary": "Review caught return False bug",
                "findings": [
                    {
                        "severity": "high",
                        "defect_type": "bug",
                        "repo": repo.name,
                        "file": "svc.py",
                        "line": 2,
                        "issue": "ok() returns False instead of True",
                        "fix": "Return True",
                    }
                ],
            }
        )

    res = _gate.run_gate(
        repo,
        base_ref=base,
        test_cmd=oracle_cmd,
        review_engine="codex",
        author_vendor="google",
        review_runner=_concurrent_review_runner,
        parallel_review=True,
        record_session=False,
    )
    assert res["passed"] is False
    assert res["merge_eligible"] is False
    assert res["parallel_review"] is True
    assert review_saw_overlap["yes"] is True
    # BOTH Oracle failure AND Review blocking findings returned in ONE pass!
    assert any(not c["passed"] for c in res["checks"])
    assert res["review"] is not None
    assert len(res["review"]["blocking"]) == 1

    # With parallel_review=False (`--sequential-review`), review is skipped when Oracle fails!
    seq_called = {"n": 0}

    def _seq_runner(**kwargs: Any) -> str:
        seq_called["n"] += 1
        return json.dumps({"verdict": "approve", "summary": "ok", "findings": []})

    seq_res = _gate.run_gate(
        repo,
        base_ref=base,
        test_cmd=f'{sys.executable} -c "raise SystemExit(1)"',
        review_engine="codex",
        author_vendor="google",
        review_runner=_seq_runner,
        parallel_review=False,
        record_session=False,
    )
    assert seq_res["passed"] is False
    assert seq_res["parallel_review"] is False
    assert seq_called["n"] == 0
    assert seq_res["review"] is None


# ============================================================
# 2. Fast-Track --review-only + --focus / --focus-file
# ============================================================


def test_gate_review_only_with_focus_works_without_verify_toml_and_never_merge_eligible(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "ro_repo")
    # Intentionally NO `.kapi/verify.toml` and NO test suite at all!
    (repo / "handler.py").write_text("def handle(x):\n    return x\n", encoding="utf-8")
    base = _commit_all(repo, "base")

    (repo / "handler.py").write_text("def handle(x):\n    return x or 'default'\n", encoding="utf-8")
    c1 = _commit_all(repo, "change handler")

    focus_file = tmp_path / "checklist.md"
    focus_file.write_text("1. Check empty string fallback behavior.\n2. Check tenant isolation.", encoding="utf-8")
    captured_prompts: list[str] = []

    def _focus_runner(**kwargs: Any) -> str:
        captured_prompts.append(str(kwargs["prompt"]))
        return json.dumps({"verdict": "approve", "summary": "Checklist verified", "findings": []})

    gate_db = tmp_path / "ro_gate.db"
    res = _gate.run_gate(
        repo,
        base_ref=base,
        review_engine="codex",
        author_vendor="google",
        review_runner=_focus_runner,
        review_only=True,
        focus_text="Verify null-handling on handler.py",
        focus_file=focus_file,
        gate_db_path=gate_db,
    )
    assert res["passed"] is True
    assert res["review_only"] is True
    assert res["advisory_only"] is True
    assert res["merge_eligible"] is False
    assert res["checks"] == []
    assert res["coverage_receipt"]["verify_source"] == "review-only"
    assert len(captured_prompts) == 1
    assert "Directed Verification Checklist (--focus)" in captured_prompts[0]
    assert "Verify null-handling on handler.py" in captured_prompts[0]
    assert "Check tenant isolation." in captured_prompts[0]

    # A review_only pass MUST NEVER serve as `fixed_sha` for Ratchet drafting!
    (repo / "handler.py").write_text("def handle(x):\n    return x\n", encoding="utf-8")
    _commit_all(repo, "revert")
    _gate_session.record_gate_run(
        repo_root=repo,
        base_sha=base,
        head_sha=base,
        result={"passed": False, "review": {"blocking": [{"finding_id": "f1", "file": "handler.py", "line": 1, "issue": "bug"}]}},
        db_path=gate_db,
    )
    assert _gate_session.find_ratchet_candidate_pair(repo_root=repo, db_path=gate_db) is None
    assert c1 != base

    # --review-only requires a review engine
    with pytest.raises(ValueError, match="gate_review_only_requires_review_engine"):
        _gate.run_gate(repo, base_ref=base, review_engine="off", review_only=True)


# ============================================================
# 3. Markdown Formatters
# ============================================================


def test_markdown_formatters_render_clean_gate_and_converge_reports() -> None:
    gate_res: dict[str, Any] = {
        "passed": False,
        "preflight": False,
        "review_only": False,
        "parallel_review": True,
        "merge_eligible": False,
        "base_sha": "111111111111aaaa",
        "head_sha": "222222222222bbbb",
        "changed_files_count": 3,
        "risk_level": "high",
        "duration_ms": 4200,
        "oracle_duration_ms": 3100,
        "session_id": "gs-1234567890ab",
        "gate_digest": "abcdef123456",
        "rejection_reason": "readonly_review_blocking_findings",
        "checks": [
            {"id": "recipe:unit", "passed": True, "skipped": False, "exit_code": 0, "duration_ms": 800},
            {"id": "recipe:lint", "passed": False, "skipped": False, "exit_code": 1, "duration_ms": 200, "failure_tail": "E999 syntax error"},
        ],
        "coverage_receipt": {
            "full_suite_families": ["python"],
            "ratchet_checks_run": ["no-shell"],
            "auto_ran_changed_tests": ["tests/test_a.py"],
            "uncovered_changed_tests": [],
            "missing_runner_families": {},
        },
        "impact_map": {
            "changed_symbols": [{"file": "src/a.py", "symbol": "verify"}],
            "caller_files": ["src/api.py"],
            "sibling_implementations": [],
            "fail_open_hazards": [{"file": "src/a.py", "line": 10, "kind": "nullable_guard_branch", "snippet": "if store is not None:"}],
        },
        "review": {
            "verdict": "reject",
            "verifier_profile": "codex+claude",
            "panel_tier": "tier_b_heterogeneous",
            "reasoning_effort": "high",
            "duration_ms": 3800,
            "disputed_downgraded_count": 1,
            "refuted_count": 0,
            "summary": "Found critical fail-open",
            "blocking": [
                {
                    "severity": "critical",
                    "defect_type": "security",
                    "file": "src/a.py",
                    "line": 10,
                    "evidence_level": "E2",
                    "adjudication_status": "CONFIRMED",
                    "issue": "Fail-open when store is None",
                    "fix": "Raise PermissionError",
                }
            ],
            "escalation_findings": [],
            "non_blocking": [],
        },
    }
    md = _gate_format.format_gate_markdown(gate_res)
    assert "# Kapi Gate — REJECT (readonly_review_blocking_findings)" in md
    assert "parallel_review=`yes`" in md
    assert "`recipe:lint` | **FAIL**" in md
    assert "E999 syntax error" in md
    assert "CRITICAL" in md and "[E2/CONFIRMED]" in md
    assert "src/a.py:10" in md

    conv_md = _gate_format.format_converge_markdown(
        {
            "converged": True,
            "branch": "kapi/converge-abc12345",
            "start_sha": "111111111111",
            "final_sha": "333333333333",
            "rounds_used": 1,
            "max_rounds": 2,
            "fixer": "claude",
            "duration_ms": 5000,
            "rounds": [
                {"round": 0, "head_sha": "111111111111", "passed": False, "blocking_count": 1, "rejection_reason": "readonly_review_blocking_findings"},
                {"round": 1, "head_sha": "333333333333", "passed": True, "blocking_count": 0, "rejection_reason": None},
            ],
            "final_gate": {**gate_res, "passed": True, "merge_eligible": True, "rejection_reason": None},
        }
    )
    assert "# Kapi Converge — CONVERGED" in conv_md
    assert "kapi/converge-abc12345" in conv_md
    assert "PASS (merge_eligible=true)" in conv_md


# ============================================================
# 4. Built-In Fixer Presets (`kapi converge --fixer codex|claude|agy`)
# ============================================================


def test_converge_builtin_fixer_presets_and_fail_fast_anti_self_review(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "fix_preset")
    (repo / "m.py").write_text("def val():\n    return 42\n", encoding="utf-8")
    (repo / "test_m.py").write_text("from m import val\n\ndef test_v():\n    assert val() == 42\n", encoding="utf-8")
    base = _commit_all(repo, "base")

    (repo / "m.py").write_text("def val():\n    return 0\n", encoding="utf-8")
    _commit_all(repo, "break val")

    # Fail-fast cross-vendor check BEFORE Round 0: codex cannot fix AND review!
    with pytest.raises(ValueError, match="converge_fixer_verifier_conflict"):
        _convergence.run_convergence(
            repo,
            fixer="codex",
            review_engine="codex",
            max_rounds=2,
            base_ref=base,
            test_cmd=f"{sys.executable} -m pytest -q test_m.py",
        )

    # Cannot combine --fixer and --fixer-cmd
    with pytest.raises(ValueError, match="converge_cannot_combine_fixer_and_fixer_cmd"):
        _convergence.run_convergence(repo, fixer="claude", fixer_cmd="true", base_ref=base)

    # Verify CLI argv construction for all 3 built-in fixers
    pkt = tmp_path / "pkt.json"
    pkt.write_text("{}", encoding="utf-8")
    for fname, expected_flag in (("codex", "workspace-write"), ("claude", "acceptEdits"), ("agy", "--print")):
        argv, prompt = _convergence._build_builtin_fixer_invocation(
            fname,
            worktree=repo,
            packet_path=pkt,
            round_index=1,
            max_rounds=2,
            which_fn=lambda b: f"/usr/bin/{b}",
        )
        assert expected_flag in argv
        assert "--add-dir" in argv
        assert str(pkt.parent.resolve()) in argv
        assert "KAPI_REMEDIATION_FILE" in prompt

    # End-to-end execution with fake executable `claude` reading KAPI_REMEDIATION_FILE and fixing m.py!
    fake_claude = tmp_path / "fake_claude.py"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "pkt = json.loads(pathlib.Path(os.environ['KAPI_REMEDIATION_FILE']).read_text())\n"
        "assert pkt['round'] == 1\n"
        "prompt = sys.stdin.read()\n"
        "assert 'Kapi Converge Remediation' in prompt\n"
        "pathlib.Path('m.py').write_text('def val():\\n    return 42\\n')\n",
        encoding="utf-8",
    )
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)

    res = _convergence.run_convergence(
        repo,
        fixer="claude",
        max_rounds=2,
        base_ref=base,
        test_cmd=f"{sys.executable} -m pytest -q test_m.py",
        gate_db_path=tmp_path / "preset_gate.db",
        which_fn=lambda b: str(fake_claude) if b == "claude" else None,
    )
    assert res["converged"] is True
    assert res["fixer"] == "claude"
    assert res["rounds_used"] == 1


# ============================================================
# 5. MCP --gate v3.1.0 Schema Security
# ============================================================


def test_mcp_gate_v310_schema_allows_review_only_and_focus_text_but_forbids_focus_file() -> None:
    gate_tool = next(t for t in _mcp_server.GATE_TOOLS if t["name"] == "kapi_gate_run")
    props = gate_tool["inputSchema"]["properties"]
    assert "review_only" in props
    assert "focus_text" in props
    assert "parallel_review" in props
    assert "test_cmd" not in props
    assert "focus_file" not in props
    assert threading.active_count() >= 1


def test_v310_audit_hardening_regressions(tmp_path: Path) -> None:
    """Regressions for dogfooding + Codex/Buro Round-1 findings."""
    from kapi.v3 import review_plan as _rp

    # 1. Production modules under `src/` with no test defs are NOT auto-run, while colocated tests & unittest.TestCase ARE!
    src_prod = tmp_path / "test_tampering_prod.py"
    src_prod.write_text("def detect_candidates():\n    return []\n", encoding="utf-8")
    assert _gate._has_collectible_python_tests(src_prod) is False

    tc_file = tmp_path / "test_parser.py"
    tc_file.write_text("import unittest\n\nclass ParserChecks(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n", encoding="utf-8")
    assert _gate._has_collectible_python_tests(tc_file) is True
    assert _rp._classify_test_file_family("src/pkg/parser_test.py") == "python"

    # 1b. Pre-Round-0 convergence rejects author-only conflict with primary reviewer BEFORE running fixer!
    auth_repo = _init_repo(tmp_path, "auth_conf")
    (auth_repo / "x.py").write_text("x = 1\n", encoding="utf-8")
    b_auth = _commit_all(auth_repo, "base")
    (auth_repo / "x.py").write_text("x = 2\n", encoding="utf-8")
    _commit_all(auth_repo, "edit")
    with pytest.raises(ValueError, match="converge_fixer_verifier_conflict"):
        _convergence.run_convergence(
            auth_repo,
            fixer="claude",
            review_engine="codex",
            author_vendor="openai",
            max_rounds=2,
            base_ref=b_auth,
            test_cmd=f"{sys.executable} -c 'print(1)'",
        )

    # 2. Narrowed/collection-only pytest flags are NOT full-suite!
    gaps_ign = _rp.detect_test_coverage_gaps(["tests/integration/test_db.py"], ["pytest --ignore=tests/integration"])
    assert "python" not in gaps_ign["full_suite_families"]
    gaps_co = _rp.detect_test_coverage_gaps(["tests/test_a.py"], ["pytest --collect-only"])
    assert "python" not in gaps_co["full_suite_families"]

    # 3. `review_only` pass MUST NOT clear an unresolved authoritative rejection in remediation lineage!
    repo = _init_repo(tmp_path, "lineage_ro")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    base = _commit_all(repo, "base")
    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    c1 = _commit_all(repo, "c1")
    (repo / "a.py").write_text("x = 3\n", encoding="utf-8")
    c2 = _commit_all(repo, "c2")
    (repo / "a.py").write_text("x = 4\n", encoding="utf-8")
    c3 = _commit_all(repo, "c3")

    db = tmp_path / "ro_lin.db"
    _gate_session.record_gate_run(
        repo_root=repo,
        base_sha=base,
        head_sha=c1,
        result={"passed": False, "review": {"blocking": [{"finding_id": "f1", "file": "a.py", "line": 1, "issue": "bug1"}]}},
        db_path=db,
    )
    _gate_session.record_gate_run(
        repo_root=repo,
        base_sha=base,
        head_sha=c2,
        result={"passed": True, "review_only": True, "merge_eligible": False},
        db_path=db,
    )
    rem = _gate_session.load_gate_remediation_context(repo_root=repo, base_sha=base, head_sha=c3, db_path=db)
    assert rem is not None
    assert rem["prev_rejected_sha"] == c1

    # 4. Fixer branch drift is cleanly rejected by convergence!
    (repo / "test_a.py").write_text("import a\n\ndef test_a():\n    assert a.x == 99\n", encoding="utf-8")
    base2 = _commit_all(repo, "add test")
    (repo / "a.py").write_text("x = 5\n", encoding="utf-8")
    _commit_all(repo, "still wrong")

    def _drift_fixer(*, worktree: Path, remediation_file: Path, packet: dict[str, Any], round_index: int) -> int:
        _git(worktree, "checkout", "-b", "rogue-branch")
        (worktree / "a.py").write_text("x = 99\n", encoding="utf-8")
        return 0

    drift_res = _convergence.run_convergence(
        repo,
        fixer_runner=_drift_fixer,
        max_rounds=1,
        base_ref=base2,
        test_cmd=f"{sys.executable} -m pytest -q test_a.py",
        gate_db_path=tmp_path / "drift.db",
    )
    assert drift_res["converged"] is False
    assert "fixer_branch_drift" in str(drift_res["escalation_reason"])

