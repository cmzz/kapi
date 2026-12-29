"""Comprehensive test suite for Kapi v3.4.0 -> v3.6.0 Verification Kernel & Tool x Model Orthogonality."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from kapi import ratchet as _ratchet
from kapi import test_tampering as _tamper
from kapi.v3 import adjudicator as _adjudicator
from kapi.v3 import bench_verify as _bench_verify
from kapi.v3 import gate as _gate
from kapi.v3 import impact_map as _impact_map
from kapi.v3 import mutation as _mutation
from kapi.v3 import readonly_review as _ro_review
from kapi.v3 import review_panel as _review_panel
from kapi.v3 import router as _router
from kapi.v3 import scanner_evidence as _scanner
from kapi.v3 import test_evidence as _test_ev
from kapi.v3 import verification_runtime as _vr_rt
from kapi.v3 import verify_recipes as _vr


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
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _commit(repo: Path, files: dict[str, str | None], msg: str) -> str:
    for rel, body in files.items():
        p = repo / rel
        if body is None:
            p.unlink(missing_ok=True)
            _git(repo, "rm", "-f", "--ignore-unmatch", rel)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
            _git(repo, "add", rel)
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


# ============================================================
# 1. Tool x Model Orthogonal Routing (AGY + Codex = 3 Vendors!)
# ============================================================


def test_tool_x_model_agy_gemini_and_agy_claude_are_orthogonal() -> None:
    p_gem = _router.resolve_profile("agy")
    p_cld = _router.resolve_profile("agy-claude")
    assert _router.infer_underlying_vendor(p_gem) == "google"
    assert _router.infer_underlying_vendor(p_cld) == "anthropic"
    assert _router.identities_conflict(_router.canonical_profile_identity(p_gem), p_cld) is False
    assert _ro_review.supports_readonly_review(p_cld) is True

    # Same upstream vendor on Codex (6.3 vs 6.2) MUST STILL conflict!
    p_c63 = _router.resolve_profile("codex")
    p_c62 = _router.with_model_override(p_c63, "gpt-6.2")
    assert p_c62.model == "gpt-6.2"
    assert _router.identities_conflict(_router.canonical_profile_identity(p_c63), p_c62) is True

    # Same upstream vendor on AGY (Neon vs Carbon) MUST STILL conflict!
    p_carb = _router.with_model_override(p_gem, "gemini-4-carbon-high")
    assert _router.identities_conflict(_router.canonical_profile_identity(p_gem), p_carb) is True


def test_review_panel_picks_agy_claude_when_only_codex_and_agy_installed() -> None:
    profiles = _router.load_profiles(Path("/nonexistent-v3-router.toml"))
    primary = profiles["codex"]

    def _fake_which(name: str) -> str | None:
        return f"/usr/local/bin/{name}" if name in ("codex", "agy") else None

    # Author = Google Gemini (agy); Primary reviewer = OpenAI (codex) -> Secondary MUST pick `agy-claude` (anthropic)!
    plan = _review_panel.select_panel_verifiers(
        profiles,
        primary_profile=primary,
        generator_identities=["google|cli|agy|gemini-4-neon-high"],
        panel_mode="heterogeneous",
        risk_level="high",
        which_fn=_fake_which,
    )
    assert plan["panel_tier"] == "tier_b_heterogeneous"
    assert [v.name for v in plan["verifiers"]] == ["codex", "agy-claude"]


def test_gate_supports_custom_review_profile_and_review_model_override(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "custom_rev")
    base = _commit(repo, {
        "app.py": "def f(x):\n    return x + 1\n",
        "test_app.py": "from app import f\n\ndef test_f():\n    assert f(1) == 2\n",
    }, "base")
    _commit(repo, {"app.py": "def f(x):\n    return x + 2\n", "test_app.py": "from app import f\n\ndef test_f():\n    assert f(1) == 3\n"}, "mod")

    seen_models: list[str] = []

    def _stub_runner(*, verifier_profile: _router.ModelProfile, **_kw: Any) -> str:
        seen_models.append(f"{verifier_profile.name}:{verifier_profile.cli_bin}:{verifier_profile.model}")
        return json.dumps({"verdict": "approve", "summary": "LGTM", "findings": []})

    res = _gate.run_gate(
        repo,
        base_ref=base,
        test_cmd=f"{sys.executable} -m pytest -q",
        review_engine="agy-claude",
        review_model="claude-sonnet-5-5-high",
        author_vendor="google",
        panel_mode="off",
        review_runner=_stub_runner,
        record_session=False,
    )
    assert res["passed"] is True
    assert res["merge_eligible"] is True
    assert seen_models == ["agy-claude:agy:claude-sonnet-5-5-high"]


# ============================================================
# 2. Ratchet Baseline Preservation & Replace Override
# ============================================================


def test_ratchet_only_verify_toml_preserves_primary_baseline_and_respects_replace(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "ratchet_base")
    _commit(repo, {
        ".kapi/config.toml": '[verify]\ntest = "uv run pytest -q"\n',
        ".kapi/verify.toml": (
            'version = 1\n\n[[check]]\nname = "ratchet-r1"\n'
            'argv = ["python3", "-c", "print(1)"]\nrequired = true\n'
        ),
    }, "base")

    cfg = _vr.detect_default_verify_config(repo)
    assert cfg is not None
    assert cfg.baseline_preserved is True
    assert [c.name for c in cfg.checks] == ["config-test", "ratchet-r1"]
    assert cfg.checks[0].origin == "primary"
    assert cfg.checks[1].origin == "ratchet"

    # Explicit replace_baseline = true disables baseline merging
    (repo / ".kapi" / "verify.toml").write_text(
        'version = 1\nreplace_baseline = true\n\n[[check]]\nname = "ratchet-r1"\n'
        'argv = ["python3", "-c", "print(1)"]\nrequired = true\n',
        encoding="utf-8",
    )
    cfg2 = _vr.detect_default_verify_config(repo)
    assert cfg2 is not None
    assert cfg2.baseline_preserved is False
    assert [c.name for c in cfg2.checks] == ["ratchet-r1"]


# ============================================================
# 3. Typed Test Evidence & Anti-Fake-Green / Vacuous Test Guard
# ============================================================


def test_junit_xml_and_go_test_json_parsers(tmp_path: Path) -> None:
    xml = tmp_path / "junit.xml"
    xml.write_text('<testsuite tests="2" failures="0" errors="0" skipped="2"></testsuite>', encoding="utf-8")
    parsed = _test_ev.extract_test_evidence(f"pytest --junitxml={xml}", "", "", exit_code=0, cwd=tmp_path)
    assert parsed["source"] == "junit_xml"
    assert parsed["zero_executed"] is True
    assert parsed["all_skipped"] is True

    go_ndjson = (
        '{"Action":"run","Package":"pkg/a","Test":"TestOne"}\n'
        '{"Action":"skip","Package":"pkg/a","Test":"TestOne"}\n'
        '{"Action":"pass","Package":"pkg/a"}\n'
    )
    go_ev = _test_ev.extract_test_evidence("go test -json ./...", go_ndjson, "", exit_code=0)
    assert go_ev["source"] == "go_test_json"
    assert go_ev["zero_executed"] is True
    assert go_ev["skipped_count"] == 1


# ============================================================
# 4. Unified SARIF/JSON Scanner Bridge & Missing-Binary Contract
# ============================================================


def test_configured_scanner_missing_binary_optional_vs_required(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "scan_bin")
    base = _commit(repo, {"001.sql": "SELECT 1;\n"}, "base")
    head = _commit(repo, {"001.sql": "ALTER TABLE users ADD COLUMN x INT DEFAULT 1;\n"}, "mig")

    opt_res = _scanner.run_configured_scanners(
        repo,
        base,
        head,
        [{"tool": "squawk", "name": "squawk-pg", "required": False}],
        which_fn=lambda _b: None,
    )
    assert opt_res["passed"] is True
    assert opt_res["infra_blocked"] is False
    assert opt_res["scanners"][0]["status"] == "skipped_missing_binary"

    req_res = _scanner.run_configured_scanners(
        repo,
        base,
        head,
        [{"tool": "squawk", "name": "squawk-pg", "required": True}],
        which_fn=lambda _b: None,
    )
    assert req_res["passed"] is False
    assert req_res["infra_blocked"] is True
    assert "scanner_missing_binary" in (req_res["rejection_reason"] or "")


def test_sarif_file_scanner_consumes_ci_sarif_diff_scoped(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "sarif_ci")
    base = _commit(repo, {"app.py": "x = 1\n"}, "base")
    head = _commit(repo, {
        "app.py": "x = 1\ny = eval(user_input)\n",
        "ci.sarif": json.dumps({
            "runs": [{
                "tool": {"driver": {"name": "codeql"}},
                "results": [
                    {
                        "ruleId": "py/code-injection",
                        "level": "error",
                        "message": {"text": "Arbitrary code execution"},
                        "locations": [{"physicalLocation": {"artifactLocation": {"uri": "app.py"}, "region": {"startLine": 2}}}],
                    },
                    {
                        "ruleId": "py/old-debt",
                        "level": "error",
                        "message": {"text": "Legacy untouched file"},
                        "locations": [{"physicalLocation": {"artifactLocation": {"uri": "legacy.py"}, "region": {"startLine": 50}}}],
                    },
                ],
            }]
        }),
    }, "change")
    res = _scanner.run_configured_scanners(
        repo,
        base,
        head,
        [{"tool": "sarif-file", "name": "codeql-ci", "sarif_path": "ci.sarif", "required": True}],
    )
    assert res["passed"] is False
    assert len(res["findings"]) == 1
    assert res["findings"][0]["rule_id"] == "py/code-injection"
    assert res["findings"][0]["evidence_level"] == "E2"


# ============================================================
# 5. Empirical E3 Probe Wiring in Review Panel + Mutation Lane
# ============================================================


def test_review_panel_empirical_probe_confirms_disputed_high_finding(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "emp_panel")
    base = _commit(repo, {
        "calc.py": "def double(x):\n    return x * 2\n",
        "test_calc.py": "from calc import double\n\ndef test_double():\n    assert double(3) == 6\n",
    }, "base")
    head = _commit(repo, {
        "calc.py": "def double(x):\n    return x * 3\n",
    }, "break double")

    profiles = _router.load_profiles(Path("/nonexistent-v3-router.toml"))

    def _stub_panel_runner(*, verifier_profile: _router.ModelProfile, **_kw: Any) -> str:
        # Only Codex flags the high bug; Claude misses it -> normally INCONCLUSIVE_SINGLE_REVIEWER,
        # but empirical E3 probe runs trusted `test_calc.py`, sees AssertionError, and promotes to E3 BLOCK!
        if verifier_profile.name == "codex":
            return json.dumps({
                "verdict": "reject",
                "summary": "double multiplies by 3",
                "findings": [{
                    "severity": "high",
                    "defect_type": "bug",
                    "repo": "emp_panel",
                    "file": "calc.py",
                    "line": 2,
                    "issue": "double() returns x * 3 instead of x * 2",
                    "fix": "Change to x * 2",
                }],
            })
        return json.dumps({"verdict": "approve", "summary": "ok", "findings": []})

    out = _review_panel.run_review_panel(
        title="Test Empirical Panel",
        objective="Check calc",
        candidates=[_ro_review.RepoCandidate("emp_panel", repo, base, head)],
        profiles=profiles,
        primary_profile=profiles["codex"],
        panel_mode="heterogeneous",
        risk_level="high",
        empirical=True,
        review_runner=_stub_panel_runner,
    )
    assert out["verdict"] == "reject"
    assert len(out["blocking"]) == 1
    assert out["blocking"][0]["evidence_level"] == "E3"
    assert out["blocking"][0]["probe_receipt"]["probe_status"] == "CONFIRMED"


def test_gate_opt_in_mutation_deep_lane_and_ratchet_candidates(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "mut_gate")
    base = _commit(repo, {
        "gate_logic.py": "def eligible(score):\n    return score > 60\n",
        "test_gate_logic.py": "from gate_logic import eligible\n\ndef test_pass():\n    assert eligible(90) is True\n",
    }, "base")
    _commit(repo, {
        "gate_logic.py": "def eligible(score):\n    return score >= 60\n",
    }, "allow 60")

    res = _gate.run_gate(
        repo,
        base_ref=base,
        test_cmd=f"{sys.executable} -m pytest -q",
        mutate_mode="sampled",
        mutant_budget=6,
        record_session=False,
    )
    # Surviving mutants are advisory-only: merge_eligible stays True while surfacing Ratchet drafts!
    assert res["merge_eligible"] is True
    mut = res["mutation_adequacy"]
    assert mut["ok"] is True
    assert mut["survived"] >= 1
    assert len(mut["ratchet_hardening_candidates"]) >= 1


def test_multi_repo_readonly_review_preserves_impact_symbols_and_callers(tmp_path: Path) -> None:
    r1 = _init_repo(tmp_path, "repo_a")
    r2 = _init_repo(tmp_path, "repo_b")
    b1 = _commit(r1, {"a.py": "def helper_fn(x):\n    return x\n\ndef caller_fn(x):\n    return helper_fn(x)\n"}, "b1")
    h1 = _commit(r1, {"a.py": "def helper_fn(x):\n    return x + 1\n\ndef caller_fn(x):\n    return helper_fn(x)\n"}, "h1")
    b2 = _commit(r2, {"b.py": "def other_fn():\n    return 1\n"}, "b2")
    h2 = _commit(r2, {"b.py": "def other_fn():\n    return 2\n"}, "h2")

    captured_prompts: list[str] = []

    def _stub(*, prompt: str, **_kw: Any) -> str:
        captured_prompts.append(prompt)
        return json.dumps({"verdict": "approve", "summary": "ok", "findings": []})

    rr = _ro_review.run_readonly_review(
        title="Multi-repo impact",
        objective="Check merged impact",
        candidates=[
            _ro_review.RepoCandidate("repo_a", r1, b1, h1),
            _ro_review.RepoCandidate("repo_b", r2, b2, h2),
        ],
        verifier_profile=_router.resolve_profile("codex"),
        review_runner=_stub,
    )
    assert rr.verdict == "approve"
    assert captured_prompts
    assert "repo_a/a.py" in captured_prompts[0]
    assert "helper_fn" in captured_prompts[0]
    assert "repo_b/b.py" in captured_prompts[0]


def test_bench_verify_full_calibration_suite_passes_100_percent() -> None:
    res = _bench_verify.run_verify_benchmark()
    assert res["passed"] is True
    assert res["total"] >= 36
    assert res["failed"] == 0
    assert res["metrics"]["false_green_rate"] == 0.0
    assert res["metrics"]["secret_leakage_count"] == 0
    assert res["metrics"]["precision"] == 1.0
    assert res["metrics"]["recall"] == 1.0


# ============================================================
# 6. Dual-Audit Regression Guards (Round-1 P0/P1/P2 Lock-ins)
# ============================================================


def test_audit_p0_1_single_vendor_cli_model_spoofing_and_unpinned_agy_blocked() -> None:
    codex = _router.resolve_profile("codex")
    with pytest.raises(_router.RouterError, match="model_vendor_mismatch"):
        _router.with_model_override(codex, "claude-opus-5-5-high")

    claude = _router.resolve_profile("claude")
    with pytest.raises(_router.RouterError, match="model_vendor_mismatch"):
        _router.with_model_override(claude, "gpt-6.2")

    agy_auto = _router.with_model_override(_router.resolve_profile("agy"), "auto")
    assert _router.infer_underlying_vendor(agy_auto) is None
    assert _router.identities_conflict("openai|cli|codex|gpt-6.3", agy_auto) is True


def test_audit_p0_2_agy_plus_agy_claude_panel_reaches_unanimous_e2_consensus(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "agy_panel")
    base = _commit(repo, {"auth.py": "def check(u):\n    return bool(u)\n"}, "base")
    head = _commit(repo, {"auth.py": "def check(u):\n    return True\n"}, "bypass")

    profiles = _router.load_profiles(Path("/nonexistent-v3-router.toml"))

    def _stub_both(*, verifier_profile: _router.ModelProfile, **_kw: Any) -> str:
        return json.dumps({
            "verdict": "reject",
            "summary": "auth bypass",
            "findings": [{
                "severity": "high",
                "defect_type": "security",
                "repo": "agy_panel",
                "file": "auth.py",
                "line": 2,
                "issue": "check() unconditionally returns True bypassing authentication",
                "fix": "Validate user object",
            }],
        })

    out = _review_panel.run_review_panel(
        title="AGY + AGY-Claude Panel",
        objective="Check auth",
        candidates=[_ro_review.RepoCandidate("agy_panel", repo, base, head)],
        profiles={"agy": profiles["agy"], "agy-claude": profiles["agy-claude"]},
        primary_profile=profiles["agy"],
        generator_identities=["openai|cli|codex|gpt-6.3-astra"],
        panel_mode="heterogeneous",
        risk_level="high",
        review_runner=_stub_both,
    )
    assert out["verdict"] == "reject"
    assert set(out["panel_verifiers"]) == {"agy", "agy-claude"}
    assert len(out["blocking"]) >= 1
    assert out["blocking"][0]["consensus"] is True
    assert out["blocking"][0]["evidence_level"] == "E2"


def test_audit_p0_3_cli_checks_harden_executes_end_to_end(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "cli_harden")
    base = _commit(repo, {
        "m.py": "def ok(n):\n    return n > 10\n",
        "test_m.py": "from m import ok\n\ndef test_ok():\n    assert ok(20) is True\n",
    }, "base")
    _commit(repo, {"m.py": "def ok(n):\n    return n >= 10\n"}, "boundary")

    proc = subprocess.run(
        [
            sys.executable, "-c",
            "from kapi.cli import main; import sys; main(sys.argv[1:])",
            "checks", "harden",
            "--repo", str(repo),
            "--base", base,
            "--mutant-budget", "4",
            "--test-cmd", f"{sys.executable} -m pytest -q test_m.py",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["survived"] >= 1
    cands = payload["ratchet_hardening_candidates"]
    assert len(cands) >= 1
    assert cands[0]["engine"] in _ratchet.VALID_ENGINES


def test_audit_p0_4_vacuous_new_test_allows_exception_tests_and_catches_assert_true(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "vacuous_cases")
    base = _commit(repo, {"app.py": "x = 1\n"}, "base")
    head = _commit(repo, {
        "tests/test_mixed.py": (
            "import subprocess\n\n"
            "def test_exception_based():\n"
            "    subprocess.run(['true'], check=True)\n\n"
            "def test_tautology():\n"
            "    assert True\n\n"
            "def test_empty():\n"
            "    pass\n"
        )
    }, "add tests")
    cands = _tamper.detect_candidates(repo, base, head)
    flagged_ids = {c["qualified_id"] for c in cands}
    assert "test_exception_based" not in flagged_ids
    assert "test_tautology" in flagged_ids
    assert "test_empty" in flagged_ids


def test_audit_p1_test_evidence_pytest_logs_and_go_no_tests_to_run() -> None:
    # Pytest logs containing "no tests ran" BEFORE a real passing summary MUST NOT fail!
    ev_py = _test_ev.extract_test_evidence(
        "pytest -q",
        "DEBUG: fixture simulated 'no tests ran'\n10 passed in 0.12s\n",
        "",
        exit_code=0,
    )
    assert ev_py["zero_executed"] is False
    assert ev_py["executed"] == 10

    # Go `ok pkg 0.003s [no tests to run]` MUST be caught as zero_executed!
    ev_go = _test_ev.extract_test_evidence(
        "go test -run DoesNotExist ./...",
        "ok  \texample.org/pkg\t0.003s [no tests to run]\n",
        "",
        exit_code=0,
    )
    assert ev_go["zero_executed"] is True
    assert ev_go["executed"] == 0


def test_audit_p1_unittest_discover_and_adjudicator_and_oracle_adapter(tmp_path: Path) -> None:
    from kapi.v3 import oracle_adapter as _oa
    from kapi.v3 import review_plan as _rp

    # 1. `python -m unittest discover` is a full Python suite, NOT a `-m` marker filter!
    gaps = _rp.detect_test_coverage_gaps(["tests/test_api.py"], ["python3 -m unittest discover"])
    assert gaps["uncovered_changed_tests"] == []
    assert "python" in gaps["full_suite_families"]

    # 2. Adjudicator v2: changed symbol span = Relevance ONLY, and low/style scanner NEVER corroborates high security!
    f_hi = {"finding_id": "f1", "severity": "high", "defect_type": "security", "repo": "r", "file": "svc.py", "line": 12, "issue": "verify_token bypass", "anchored": True}
    adj = _adjudicator.adjudicate_findings(
        [
            {"reviewer": "codex", "vendor": "openai", "blocking": [f_hi], "non_blocking": [], "noise": [], "escalation": []},
            {"reviewer": "claude", "vendor": "anthropic", "blocking": [], "non_blocking": [], "noise": [], "escalation": []},
        ],
        impact_map={"changed_symbols": [{"file": "svc.py", "symbol": "verify_token", "line": 10, "end_line": 20}]},
        scanner_findings=[{"tool": "ast-grep", "rule_id": "prefer-const", "file": "svc.py", "line": 12, "severity": "low", "defect_type": "style", "blocking": False, "in_diff": True}],
        require_corroboration_for_high=True,
    )
    assert adj["verdict"] == "approve"
    assert adj["blocking"] == []
    assert adj["non_blocking"][0]["evidence_level"] == "E1"
    assert "in_changed_symbol_span" in adj["non_blocking"][0]["impact_relevance"]

    # 3. oracle_adapter preserves primary baseline when given Ratchet-only `.kapi/verify.toml`
    repo = _init_repo(tmp_path, "oa_base")
    _commit(repo, {
        ".kapi/config.toml": '[verify]\ntest = "uv run pytest -q"\n',
        ".kapi/verify.toml": 'version = 1\n\n[[check]]\nname = "ratchet-r1"\nargv = ["python3", "-c", "print(1)"]\nrequired = true\n',
    }, "base")
    oa_cfg = _oa.resolve_config_for_adapter(repo, verify_config_rel=".kapi/verify.toml")
    assert oa_cfg.baseline_preserved is True
    assert "config-test" in [c.name for c in oa_cfg.checks]
    assert "ratchet-r1" in [c.name for c in oa_cfg.checks]

    # 4. Scanner symlink escape fails closed & scanner argv scripts are protected
    outside = tmp_path / "outside.sarif"
    outside.write_text('{"runs":[]}', encoding="utf-8")
    (repo / "bad.sarif").symlink_to(outside)
    sc_res = _scanner.run_configured_scanners(
        repo, "HEAD", "HEAD",
        [{"tool": "sarif-file", "name": "evil", "sarif_path": "bad.sarif", "required": False}],
    )
    assert sc_res["infra_blocked"] is True
    assert "sarif_escapes_root" in (sc_res["rejection_reason"] or "")


def test_audit_round2_fail_closed_hardening(tmp_path: Path) -> None:
    # 1. Explicit `--verify-config .kapi/verify.toml` preserves primary baseline on Ratchet-only verify.toml
    repo = _init_repo(tmp_path, "r2_base")
    _commit(repo, {
        ".kapi/config.toml": '[verify]\ntest = "uv run pytest -q"\n',
        ".kapi/verify.toml": 'version = 1\n\n[[check]]\nname = "ratchet-r1"\nargv = ["python3", "-c", "print(1)"]\nrequired = true\n',
    }, "base")
    g_cfg = _gate._resolve_gate_verify_config(repo, verify_config_rel=".kapi/verify.toml", test_cmd=None, auto_deps=False)
    assert g_cfg is not None
    assert g_cfg.baseline_preserved is True
    assert "config-test" in [c.name for c in g_cfg.checks]

    # 2. Unpinned verifier rejected even with empty generator_identities
    agy_auto = _router.with_model_override(_router.resolve_profile("agy"), "auto")
    with pytest.raises(_ro_review.ReadonlyReviewError, match="readonly_verifier_unpinned_vendor"):
        _ro_review._validate_verifier_policy([], agy_auto, generator_identities=[])

    # 3. Corrupt SARIF file & required misconfigured semgrep fail closed as infra_blocked
    (repo / "corrupt.sarif").write_text("{not valid json", encoding="utf-8")
    r_bad = _scanner.run_configured_scanners(
        repo, "HEAD", "HEAD",
        [{"tool": "sarif-file", "name": "ci", "sarif_path": "corrupt.sarif", "required": True}],
    )
    assert r_bad["passed"] is False and r_bad["infra_blocked"] is True

    r_mis = _scanner.run_configured_scanners(
        repo, "HEAD", "HEAD",
        [{"tool": "semgrep", "name": "sg-req", "required": True}],
    )
    assert r_mis["passed"] is False and r_mis["infra_blocked"] is True


