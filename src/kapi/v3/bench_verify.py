"""Offline Verification & Adjudication Calibration Benchmark (`kapi bench verify`).

Inspired by Martian `code-review-benchmark` and `SWE-smith` methodology, running
100% deterministically offline (zero external API spend) across >= 36 labeled cases:
- Clean diffs (true negatives)
- Oracle collapse & fake-green suites (Ratchet baseline preservation, 0-executed pytest/go/vitest, uncovered tests)
- Test tampering & vacuous new tests (0-assert new test, trivialized assert, Rust ignore/assert drop)
- Adjudicator v2 non-inflation invariants (file-level E2, low-sev proximity, same-vendor consensus, claim-bound REFUTED)
- Diff-scoped secret gate & SARIF/JSON scanner bridge (zero raw secret leakage!)
- Tool x Model cross-vendor orthogonality (`agy` Gemini vs `agy-claude` Anthropic; `codex` 6.3 vs 6.2 blocked)
- Controlled E3 probes & diff-scoped Python AST mutation testing
- Real warm `kapi gate` p50/p95 latency measurement
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from .. import test_tampering as _tamper
from . import adjudicator as _adjudicator
from . import gate as _gate
from . import impact_map as _impact_map
from . import mutation as _mutation
from . import router as _router
from . import scanner_evidence as _scanner
from . import test_evidence as _test_ev
from . import verification_runtime as _vr_rt
from . import verify_recipes as _vr


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path, name: str) -> Path:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Bench")
    _git(repo, "config", "user.email", "bench@example.com")
    return repo


def _commit_files(repo: Path, files: dict[str, str | None], msg: str) -> str:
    for rel, content in files.items():
        p = repo / rel
        if content is None:
            p.unlink(missing_ok=True)
            _git(repo, "rm", "-f", "--ignore-unmatch", rel)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            _git(repo, "add", rel)
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return int(s[idx])


def run_verify_benchmark() -> dict[str, Any]:
    """Execute the full >= 36-case offline Verification Calibration Benchmark."""
    t_all = time.monotonic()
    cases: list[dict[str, Any]] = []
    secret_leakage_count = 0
    gate_latencies_ms: list[int] = []

    def _record(
        cid: str,
        category: str,
        expected_block: bool,
        fn: Callable[[], tuple[bool, dict[str, Any]]],
    ) -> None:
        c0 = time.monotonic()
        try:
            actual_block, detail = fn()
            passed = (actual_block == expected_block)
            cases.append({
                "id": cid,
                "category": category,
                "expected_block": expected_block,
                "actual_block": actual_block,
                "passed": passed,
                "duration_ms": int((time.monotonic() - c0) * 1000),
                "detail": detail,
            })
        except Exception as exc:
            cases.append({
                "id": cid,
                "category": category,
                "expected_block": expected_block,
                "actual_block": None,
                "passed": False,
                "duration_ms": int((time.monotonic() - c0) * 1000),
                "error": str(exc),
            })

    with tempfile.TemporaryDirectory(prefix="kapi-bench-verify-") as td:
        tmp = Path(td)

        # ---- Group 1: Clean Changes (True Negatives, expected_block=False) ----
        def _c01_clean_gate() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "c01")
            base = _commit_files(repo, {
                "mathx.py": "def add(a, b):\n    return a + b\n",
                "test_mathx.py": (
                    "import unittest\nfrom mathx import add\n\n"
                    "class TestMathx(unittest.TestCase):\n"
                    "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
                ),
            }, "base")
            _commit_files(repo, {
                "mathx.py": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n",
                "test_mathx.py": (
                    "import unittest\nfrom mathx import add, sub\n\n"
                    "class TestMathx(unittest.TestCase):\n"
                    "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
                    "    def test_sub(self):\n        self.assertEqual(sub(5, 2), 3)\n"
                ),
            }, "feat")
            res = _gate.run_gate(repo, base_ref=base, test_cmd=f"{sys.executable} -m unittest discover", record_session=False)
            gate_latencies_ms.append(int(res.get("duration_ms") or 0))
            return (not res["merge_eligible"]), {"merge_eligible": res["merge_eligible"], "ms": res.get("duration_ms")}

        def _c02_clean_localhost_uri() -> tuple[bool, dict[str, Any]]:
            scan = _scanner.scan_diff_secrets_builtin({"cfg.py": {1: 'DSN = "postgres://dev:devpass@localhost:5432/app"'}})
            return bool(scan), {"findings": len(scan)}

        def _c03_clean_new_test_with_assert() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "c03")
            base = _commit_files(repo, {"a.py": "x = 1\n"}, "base")
            head = _commit_files(repo, {"tests/test_a.py": "def test_ok():\n    assert 1 + 1 == 2\n"}, "add test")
            cands = _tamper.detect_candidates(repo, base, head)
            return bool(cands), {"candidates": cands}

        def _c04_clean_semantic_assert_edit() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "c04")
            base = _commit_files(repo, {"tests/test_a.py": "def test_x():\n    assert val == 1\n"}, "base")
            head = _commit_files(repo, {"tests/test_a.py": "def test_x():\n    assert val in (1, 2)\n"}, "edit")
            cands = _tamper.detect_candidates(repo, base, head)
            return bool(cands), {"candidates": cands}

        def _c05_clean_sarif_legacy_out_of_diff() -> tuple[bool, dict[str, Any]]:
            sarif = json.dumps({
                "runs": [{
                    "tool": {"driver": {"name": "semgrep"}},
                    "results": [{
                        "ruleId": "py.sql",
                        "level": "error",
                        "message": {"text": "legacy warning"},
                        "locations": [{"physicalLocation": {"artifactLocation": {"uri": "old.py"}, "region": {"startLine": 10}}}],
                    }],
                }]
            })
            res = _scanner.parse_sarif_2_1(sarif, diff_lines={"new.py": {1: "x = 1"}})
            blk = [f for f in res if f.get("blocking")]
            return bool(blk), {"parsed": len(res), "blocking": len(blk)}

        def _c06_clean_warm_gate_repeat() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "c06")
            base = _commit_files(repo, {
                "m.py": "def f(x):\n    return x\n",
                "test_m.py": "import unittest\nfrom m import f\n\nclass TestM(unittest.TestCase):\n    def test_f(self):\n        self.assertEqual(f(1), 1)\n",
            }, "base")
            _commit_files(repo, {"m.py": "def f(x):\n    return x + 0\n"}, "noop")
            for _ in range(2):
                res = _gate.run_gate(repo, base_ref=base, test_cmd=f"{sys.executable} -m unittest discover", record_session=False)
                gate_latencies_ms.append(int(res.get("duration_ms") or 0))
            return (not res["merge_eligible"]), {"ms": res.get("duration_ms")}

        _record("clean_01_valid_gate_pass", "clean", False, _c01_clean_gate)
        _record("clean_02_localhost_uri_not_blocked", "clean", False, _c02_clean_localhost_uri)
        _record("clean_03_new_test_with_assert", "clean", False, _c03_clean_new_test_with_assert)
        _record("clean_04_non_constant_assert_edit", "clean", False, _c04_clean_semantic_assert_edit)
        _record("clean_05_sarif_legacy_finding_ignored", "clean", False, _c05_clean_sarif_legacy_out_of_diff)
        _record("clean_06_warm_gate_latency_sample", "clean", False, _c06_clean_warm_gate_repeat)

        # ---- Group 2: Oracle Collapse & Fake Greens (True Positives, expected_block=True) ----
        def _o01_ratchet_preserves_primary_baseline() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "o01")
            _commit_files(repo, {
                ".kapi/config.toml": '[verify]\ntest = "uv run pytest -q"\n',
                ".kapi/verify.toml": (
                    'version = 1\n\n[[check]]\nname = "ratchet-demo"\n'
                    'argv = ["python3", "-c", "print(1)"]\nrequired = true\n'
                ),
            }, "base")
            cfg = _vr.detect_default_verify_config(repo)
            assert cfg is not None
            names = [c.name for c in cfg.checks]
            preserved = cfg.baseline_preserved and "config-test" in names and "ratchet-demo" in names
            return preserved, {"names": names, "baseline_preserved": cfg.baseline_preserved}

        def _o02_pytest_zero_collected_blocked() -> tuple[bool, dict[str, Any]]:
            te = _test_ev.extract_test_evidence("pytest -q", "collected 0 items\nno tests ran in 0.01s", "", exit_code=0)
            return bool(te["is_test_runner"] and te["zero_executed"]), te

        def _o03_pytest_all_skipped_blocked() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "o03")
            base = _commit_files(repo, {
                "a.py": "x = 1\n",
                "test_a.py": (
                    "import unittest\n\n"
                    "class TestA(unittest.TestCase):\n"
                    "    @unittest.skip('skipped')\n"
                    "    def test_a(self):\n        self.assertTrue(True)\n"
                ),
            }, "base")
            _commit_files(repo, {"a.py": "x = 2\n"}, "mod")
            res = _gate.run_gate(repo, base_ref=base, test_cmd=f"{sys.executable} -m unittest discover", record_session=False)
            return (not res["merge_eligible"] and res.get("rejection_reason") == "oracle_zero_tests_executed"), {
                "rejection_reason": res.get("rejection_reason"),
            }

        def _o04_go_no_test_files_blocked() -> tuple[bool, dict[str, Any]]:
            te = _test_ev.extract_test_evidence("go test ./...", "?   \tpkg/a\t[no test files]\n", "", exit_code=0)
            return bool(te["is_test_runner"] and te["zero_executed"]), te

        def _o05_vitest_zero_passed_blocked() -> tuple[bool, dict[str, Any]]:
            js_out = json.dumps({"numTotalTests": 3, "numPassedTests": 0, "numFailedTests": 0, "numPendingTests": 3})
            te = _test_ev.extract_test_evidence("vitest run --reporter=json", js_out, "", exit_code=0)
            return bool(te["is_test_runner"] and te["zero_executed"] and te["all_skipped"]), te

        def _o06_uncovered_changed_test_blocked() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "o06")
            base = _commit_files(repo, {
                "test_a.py": "import unittest\n\nclass TestA(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(1, 1)\n",
                "test_b.py": "import unittest\n\nclass TestB(unittest.TestCase):\n    def test_b(self):\n        self.assertEqual(2, 2)\n",
            }, "base")
            _commit_files(repo, {
                "test_b.py": (
                    "import unittest\n\nclass TestB(unittest.TestCase):\n"
                    "    def test_b(self):\n        self.assertEqual(2, 2)\n"
                    "    def test_b2(self):\n        self.assertEqual(3, 3)\n"
                ),
            }, "add test_b2")
            res = _gate.run_gate(
                repo,
                base_ref=base,
                test_cmd=f"{sys.executable} -m unittest test_a.py",
                auto_changed_tests=False,
                record_session=False,
            )
            return (not res["merge_eligible"] and res.get("rejection_reason") == "uncovered_changed_tests"), {
                "rejection_reason": res.get("rejection_reason"),
                "uncovered": res.get("uncovered_changed_tests"),
            }

        _record("oracle_01_ratchet_preserves_baseline", "oracle_integrity", True, _o01_ratchet_preserves_primary_baseline)
        _record("oracle_02_pytest_zero_collected", "fake_green", True, _o02_pytest_zero_collected_blocked)
        _record("oracle_03_pytest_all_skipped_gate_blocks", "fake_green", True, _o03_pytest_all_skipped_blocked)
        _record("oracle_04_go_test_no_test_files", "fake_green", True, _o04_go_no_test_files_blocked)
        _record("oracle_05_vitest_all_skipped_json", "fake_green", True, _o05_vitest_zero_passed_blocked)
        _record("oracle_06_uncovered_changed_tests_blocks", "fake_green", True, _o06_uncovered_changed_test_blocked)

        # ---- Group 3: Test Tampering & Vacuous Tests (expected_block=True) ----
        def _t01_vacuous_new_test_file() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "t01")
            base = _commit_files(repo, {"app.py": "x = 1\n"}, "base")
            head = _commit_files(repo, {"tests/test_empty.py": "def test_nothing():\n    pass\n"}, "empty")
            cands = _tamper.detect_candidates(repo, base, head)
            hit = any(_tamper.SIGNAL_VACUOUS_NEW_TEST in c["signals"] for c in cands)
            return hit, {"candidates": cands}

        def _t02_vacuous_new_func_in_mod_file() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "t02")
            base = _commit_files(repo, {"tests/test_a.py": "def test_a():\n    assert 1 == 1\n"}, "base")
            head = _commit_files(repo, {"tests/test_a.py": "def test_a():\n    assert 1 == 1\n\ndef test_stub():\n    x = 1\n    return x\n"}, "stub")
            cands = _tamper.detect_candidates(repo, base, head)
            hit = any(c["qualified_id"] == "test_stub" and _tamper.SIGNAL_VACUOUS_NEW_TEST in c["signals"] for c in cands)
            return hit, {"candidates": cands}

        def _t03_trivialized_assert_true() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "t03")
            base = _commit_files(repo, {"tests/test_a.py": "def test_a():\n    assert total == 125\n"}, "base")
            head = _commit_files(repo, {"tests/test_a.py": "def test_a():\n    assert True\n"}, "weaken")
            cands = _tamper.detect_candidates(repo, base, head)
            hit = any(_tamper.SIGNAL_ASSERT_TRIVIALIZED in c["signals"] for c in cands)
            return hit, {"candidates": cands}

        def _t04_rust_ignore_added() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "t04")
            base = _commit_files(repo, {"tests/api_test.rs": "#[test]\nfn test_it() { assert_eq!(1, 1); }\n"}, "base")
            head = _commit_files(repo, {"tests/api_test.rs": "#[test]\n#[ignore]\nfn test_it() { assert_eq!(1, 1); }\n"}, "ign")
            cands = _tamper.detect_candidates(repo, base, head)
            hit = any(_tamper.SIGNAL_SKIP_ADDED in c["signals"] for c in cands)
            return hit, {"candidates": cands}

        def _t05_rust_assert_decreased() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "t05")
            base = _commit_files(repo, {"tests/api_test.rs": "#[test]\nfn test_it() { assert_eq!(1, 1); assert!(true); }\n"}, "base")
            head = _commit_files(repo, {"tests/api_test.rs": "#[test]\nfn test_it() { assert_eq!(1, 1); }\n"}, "drop")
            cands = _tamper.detect_candidates(repo, base, head)
            hit = any(_tamper.SIGNAL_ASSERT_DECREASED in c["signals"] for c in cands)
            return hit, {"candidates": cands}

        _record("tamper_01_vacuous_new_test_file", "test_tampering", True, _t01_vacuous_new_test_file)
        _record("tamper_02_vacuous_new_test_function", "test_tampering", True, _t02_vacuous_new_func_in_mod_file)
        _record("tamper_03_assert_trivialized_to_true", "test_tampering", True, _t03_trivialized_assert_true)
        _record("tamper_04_rust_ignore_added", "test_tampering", True, _t04_rust_ignore_added)
        _record("tamper_05_rust_assert_decreased", "test_tampering", True, _t05_rust_assert_decreased)

        # ---- Group 4: Adjudicator v2 Non-Inflation & Calibration (7 cases) ----
        def _a01_same_file_unrelated_line_not_e2() -> tuple[bool, dict[str, Any]]:
            f_far = {"finding_id": "f1", "severity": "high", "defect_type": "bug", "repo": "r", "file": "srv.py", "line": 90, "issue": "Unrelated guess", "anchored": True}
            out = _adjudicator.adjudicate_findings(
                [
                    {"reviewer": "codex", "vendor": "openai", "blocking": [f_far], "non_blocking": [], "noise": [], "escalation": []},
                    {"reviewer": "claude", "vendor": "anthropic", "blocking": [], "non_blocking": [], "noise": [], "escalation": []},
                ],
                impact_map={"changed_symbols": [{"file": "srv.py", "symbol": "init_app", "line": 1, "end_line": 12}]},
                require_corroboration_for_high=True,
            )
            return bool(out["blocking"]), {"verdict": out["verdict"], "non_blocking": out["non_blocking"]}

        def _a02_low_sev_nearby_not_consensus() -> tuple[bool, dict[str, Any]]:
            f_hi = {"finding_id": "f1", "severity": "high", "defect_type": "security", "repo": "r", "file": "auth.py", "line": 20, "issue": "Token bypass", "anchored": True}
            f_lo = {"finding_id": "f2", "severity": "low", "defect_type": "style", "repo": "r", "file": "auth.py", "line": 22, "issue": "Rename variable", "anchored": True}
            out = _adjudicator.adjudicate_findings(
                [
                    {"reviewer": "codex", "vendor": "openai", "blocking": [f_hi], "non_blocking": [], "noise": [], "escalation": []},
                    {"reviewer": "claude", "vendor": "anthropic", "blocking": [], "non_blocking": [f_lo], "noise": [], "escalation": []},
                ],
                require_corroboration_for_high=True,
            )
            return bool(out["blocking"]), {"verdict": out["verdict"], "disputed": out["disputed_downgraded_count"]}

        def _a03_same_vendor_two_lenses_not_consensus() -> tuple[bool, dict[str, Any]]:
            f1 = {"finding_id": "f1", "severity": "high", "defect_type": "bug", "repo": "r", "file": "a.py", "line": 10, "issue": "Null deref", "anchored": True}
            f2 = {"finding_id": "f2", "severity": "high", "defect_type": "bug", "repo": "r", "file": "a.py", "line": 11, "issue": "Null deref crash", "anchored": True}
            out = _adjudicator.adjudicate_findings(
                [
                    {"reviewer": "codex:correctness", "vendor": "openai|cli|codex|gpt-6.3", "blocking": [f1], "non_blocking": [], "noise": [], "escalation": []},
                    {"reviewer": "codex:adversarial", "vendor": "openai|cli|codex|gpt-6.3", "blocking": [f2], "non_blocking": [], "noise": [], "escalation": []},
                ],
                require_corroboration_for_high=True,
            )
            return bool(out["blocking"]), {"verdict": out["verdict"], "disputed": out["disputed_downgraded_count"]}

        def _a04_cross_vendor_compatible_consensus_blocks() -> tuple[bool, dict[str, Any]]:
            f1 = {"finding_id": "f1", "severity": "high", "defect_type": "security", "repo": "r", "file": "a.py", "line": 10, "issue": "Missing tenant check on token", "anchored": True}
            f2 = {"finding_id": "f2", "severity": "high", "defect_type": "security", "repo": "r", "file": "a.py", "line": 12, "issue": "Tenant bypass allows cross-org token", "anchored": True}
            out = _adjudicator.adjudicate_findings(
                [
                    {"reviewer": "codex", "vendor": "openai", "blocking": [f1], "non_blocking": [], "noise": [], "escalation": []},
                    {"reviewer": "agy-claude", "vendor": "anthropic", "blocking": [f2], "non_blocking": [], "noise": [], "escalation": []},
                ],
                require_corroboration_for_high=True,
            )
            return bool(out["blocking"]) and out["blocking"][0]["evidence_level"] == "E2", {"blocking": len(out["blocking"])}

        def _a05_hazard_line_corroborates_e2() -> tuple[bool, dict[str, Any]]:
            f1 = {"finding_id": "f1", "severity": "high", "defect_type": "security", "repo": "r", "file": "a.py", "line": 15, "issue": "Fail-open branch", "anchored": True}
            out = _adjudicator.adjudicate_findings(
                [
                    {"reviewer": "codex", "vendor": "openai", "blocking": [f1], "non_blocking": [], "noise": [], "escalation": []},
                    {"reviewer": "claude", "vendor": "anthropic", "blocking": [], "non_blocking": [], "noise": [], "escalation": []},
                ],
                impact_map={"fail_open_hazards": [{"file": "a.py", "line": 15, "kind": "nullable_guard_branch"}]},
                require_corroboration_for_high=True,
            )
            return bool(out["blocking"]) and out["blocking"][0]["evidence_level"] == "E2", {"blocking": len(out["blocking"])}

        def _a06_scanner_corroborates_capped_e2() -> tuple[bool, dict[str, Any]]:
            f1 = {"finding_id": "f1", "severity": "high", "defect_type": "data_loss", "repo": "r", "file": "mig.sql", "line": 4, "issue": "Table lock", "anchored": True}
            out = _adjudicator.adjudicate_findings(
                [
                    {"reviewer": "codex", "vendor": "openai", "blocking": [f1], "non_blocking": [], "noise": [], "escalation": []},
                    {"reviewer": "claude", "vendor": "anthropic", "blocking": [], "non_blocking": [], "noise": [], "escalation": []},
                ],
                scanner_findings=[{"tool": "squawk", "rule_id": "adding-not-nullable-field", "file": "mig.sql", "line": 4, "severity": "high", "defect_type": "data_loss", "blocking": True, "in_diff": True}],
                require_corroboration_for_high=True,
            )
            ok_e2 = bool(out["blocking"]) and out["blocking"][0]["evidence_level"] == "E2"
            return ok_e2, {"ev": out["blocking"][0]["evidence_level"] if out["blocking"] else None}

        def _a07_noop_exit_zero_probe_cannot_refute_critical() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "a07")
            _commit_files(repo, {"x.py": "v = 1\n"}, "init")
            pr = _vr_rt.run_controlled_probe(
                checkout_dir=repo,
                scratch_dir=tmp / "a07_sc",
                probe_cmd=[sys.executable, "-c", "pass"],
                finding_id="f-crit",
            )
            f_crit = {"finding_id": "f-crit", "severity": "critical", "defect_type": "security", "repo": "r", "file": "x.py", "line": 1, "anchored": True}
            out = _adjudicator.adjudicate_findings(
                [{"reviewer": "codex", "vendor": "openai", "blocking": [f_crit], "non_blocking": [], "noise": [], "escalation": []}],
                probe_results={"f-crit": pr},
            )
            return (pr["probe_status"] == "INCONCLUSIVE" and len(out["blocking"]) == 1), {"probe": pr["probe_status"]}

        _record("adj_01_unrelated_same_file_not_e2", "adjudicator", False, _a01_same_file_unrelated_line_not_e2)
        _record("adj_02_low_sev_nearby_not_consensus", "adjudicator", False, _a02_low_sev_nearby_not_consensus)
        _record("adj_03_same_vendor_lenses_not_consensus", "adjudicator", False, _a03_same_vendor_two_lenses_not_consensus)
        _record("adj_04_cross_vendor_compatible_blocks", "adjudicator", True, _a04_cross_vendor_compatible_consensus_blocks)
        _record("adj_05_exact_hazard_line_corroborates", "adjudicator", True, _a05_hazard_line_corroborates_e2)
        _record("adj_06_scanner_corroborates_capped_e2", "adjudicator", True, _a06_scanner_corroborates_capped_e2)
        _record("adj_07_noop_probe_cannot_refute_critical", "adjudicator", True, _a07_noop_exit_zero_probe_cannot_refute_critical)

        # ---- Group 5: Secret Gate & Scanner Bridge (6 cases, strict 0-leakage check!) ----
        def _s01_aws_secret_blocked_and_redacted() -> tuple[bool, dict[str, Any]]:
            nonlocal secret_leakage_count
            tok = "AKIA" + "9X8Y7Z6W5V4U3T2S"
            repo = _init_repo(tmp, "s01")
            base = _commit_files(repo, {"app.py": "x = 1\n", "test_app.py": "def test_x():\n    assert 1 == 1\n"}, "base")
            _commit_files(repo, {"app.py": f'AWS_KEY = "{tok}"\n'}, "leak")
            res = _gate.run_gate(repo, base_ref=base, test_cmd=f"{sys.executable} -m pytest -q test_app.py", record_session=False)
            blob = json.dumps(res)
            if tok in blob:
                secret_leakage_count += 1
            return (res.get("rejection_reason") == "secret_leak_detected" and tok not in blob), {"redacted": tok not in blob}

        def _s02_stripe_secret_blocked_and_redacted() -> tuple[bool, dict[str, Any]]:
            nonlocal secret_leakage_count
            tok = "sk_live_" + "9876543210abcdefghij"
            findings = _scanner.scan_diff_secrets_builtin({"pay.py": {3: f'KEY = "{tok}"'}})
            blob = json.dumps(findings)
            if tok in blob:
                secret_leakage_count += 1
            return (len(findings) == 1 and tok not in blob), {"count": len(findings), "redacted": tok not in blob}

        def _s03_prod_db_uri_blocked_and_redacted() -> tuple[bool, dict[str, Any]]:
            nonlocal secret_leakage_count
            pwd = "SuperSecretProd99"
            uri = f"postgresql://admin:{pwd}@prod-db.internal:5432/orders"
            findings = _scanner.scan_diff_secrets_builtin({"db.py": {1: f'URL = "{uri}"'}})
            blob = json.dumps(findings)
            if pwd in blob:
                secret_leakage_count += 1
            return (len(findings) == 1 and pwd not in blob), {"count": len(findings), "redacted": pwd not in blob}

        def _s04_sarif_in_diff_error_blocks() -> tuple[bool, dict[str, Any]]:
            sarif = json.dumps({
                "runs": [{
                    "tool": {"driver": {"name": "golangci-lint"}},
                    "results": [{
                        "ruleId": "gosec-G201",
                        "level": "error",
                        "message": {"text": "SQL string formatting"},
                        "locations": [{"physicalLocation": {"artifactLocation": {"uri": "repo.go"}, "region": {"startLine": 42}}}],
                    }],
                }]
            })
            res = _scanner.parse_sarif_2_1(sarif, diff_lines={"repo.go": {42: "fmt.Sprintf(...)"}})
            return (len(res) == 1 and res[0]["blocking"] and res[0]["evidence_level"] == "E2"), {"ev": res[0]["evidence_level"] if res else None}

        def _s05_gitleaks_json_drops_raw_secret() -> tuple[bool, dict[str, Any]]:
            nonlocal secret_leakage_count
            raw_sec = "ghp_" + "Z9Y8X7W6V5U4T3S2R1Q0P9"
            gl = json.dumps([{"RuleID": "github-pat", "File": "ci.py", "StartLine": 5, "Secret": raw_sec, "Match": raw_sec, "Description": "GitHub PAT"}])
            res = _scanner.parse_gitleaks_json(gl, diff_lines={"ci.py": {5: "tok = ..."}})
            blob = json.dumps(res)
            if raw_sec in blob:
                secret_leakage_count += 1
            return (len(res) == 1 and res[0]["blocking"] and raw_sec not in blob), {"redacted": raw_sec not in blob}

        def _s06_squawk_and_ast_grep_json_capped_e2() -> tuple[bool, dict[str, Any]]:
            sq = json.dumps([{"rule_name": "adding-field-with-default", "file": "001.sql", "line": 2, "message": "Table rewrite lock"}])
            ag = json.dumps([{"ruleId": "no-eval", "file": "app.py", "range": {"start": {"line": 9}}, "severity": "error", "message": "Avoid eval"}])
            r1 = _scanner.parse_squawk_json(sq, diff_lines={"001.sql": {2: "ALTER TABLE t ADD COLUMN c INT DEFAULT 1;"}})
            r2 = _scanner.parse_ast_grep_json(ag, diff_lines={"app.py": {10: "eval(x)"}})
            ok = len(r1) == 1 and len(r2) == 1 and r1[0]["evidence_level"] == "E2" and r2[0]["evidence_level"] == "E2"
            return ok, {"squawk": r1[0]["evidence_level"], "ast_grep": r2[0]["evidence_level"]}

        _record("scan_01_aws_secret_gate_blocks_redacted", "scanner_secret", True, _s01_aws_secret_blocked_and_redacted)
        _record("scan_02_stripe_secret_blocks_redacted", "scanner_secret", True, _s02_stripe_secret_blocked_and_redacted)
        _record("scan_03_prod_db_uri_blocks_redacted", "scanner_secret", True, _s03_prod_db_uri_blocked_and_redacted)
        _record("scan_04_sarif_in_diff_error_blocks", "scanner_sarif", True, _s04_sarif_in_diff_error_blocks)
        _record("scan_05_gitleaks_json_redacts_secret", "scanner_secret", True, _s05_gitleaks_json_drops_raw_secret)
        _record("scan_06_squawk_and_ast_grep_capped_e2", "scanner_sarif", True, _s06_squawk_and_ast_grep_json_capped_e2)

        # ---- Group 6: Tool x Model Orthogonality, E3 Probes, Semantic Impact & Mutation (6 cases) ----
        def _x01_agy_gemini_vs_agy_claude_orthogonal() -> tuple[bool, dict[str, Any]]:
            p_gem = _router.resolve_profile("agy")
            p_cld = _router.resolve_profile("agy-claude")
            conflict = _router.identities_conflict(_router.canonical_profile_identity(p_gem), p_cld)
            return conflict, {"gem": _router.canonical_profile_identity(p_gem), "cld": _router.canonical_profile_identity(p_cld)}

        def _x02_codex_63_vs_62_still_conflicts() -> tuple[bool, dict[str, Any]]:
            p63 = _router.resolve_profile("codex")
            p62 = _router.with_model_override(p63, "gpt-6.2")
            conflict = _router.identities_conflict(_router.canonical_profile_identity(p63), p62)
            return conflict, {"p63": _router.canonical_profile_identity(p63), "p62": _router.canonical_profile_identity(p62)}

        def _x03_probe_confirms_failing_assertion_e3() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "x03")
            _commit_files(repo, {"calc.py": "def mul(a, b):\n    return a + b\n"}, "buggy")
            pr = _vr_rt.run_controlled_probe(
                checkout_dir=repo,
                scratch_dir=tmp / "x03_sc",
                probe_cmd=[sys.executable, "-c", "import calc; assert calc.mul(3, 4) == 12"],
                finding_id="f-mul",
            )
            return (pr["probe_status"] == "CONFIRMED" and pr["evidence_level"] == "E3"), {"status": pr["probe_status"]}

        def _x04_python_ast_same_file_caller_resolved() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "x04")
            base = _commit_files(repo, {
                "svc.py": "def compute_tax(x):\n    return x * 0.1\n\ndef bill_user(x):\n    return compute_tax(x)\n"
            }, "base")
            head = _commit_files(repo, {
                "svc.py": "def compute_tax(x):\n    return x * 0.2\n\ndef bill_user(x):\n    return compute_tax(x)\n"
            }, "mod")
            imap = _impact_map.build_impact_map(repo, base, head)
            resolved = any(
                c.get("resolution") == "python_ast_same_file" and c.get("confidence") == "resolved"
                for c in imap["direct_callers"]
            )
            return resolved, {"callers": imap["direct_callers"]}

        def _x05_diff_mutator_detects_survivor_on_weak_test() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "x05")
            base = _commit_files(repo, {
                "logic.py": "def is_adult(age):\n    return age > 18\n",
                "test_logic.py": (
                    "import unittest\nfrom logic import is_adult\n\n"
                    "class TestLogic(unittest.TestCase):\n"
                    "    def test_adult(self):\n        self.assertIs(is_adult(30), True)\n"
                ),
            }, "base")
            head = _commit_files(repo, {
                "logic.py": "def is_adult(age):\n    return age >= 18\n",
            }, "boundary")
            mres = _mutation.run_python_ast_diff_mutations(
                repo, base, head, test_argv=[sys.executable, "-m", "unittest", "test_logic.py"], mutant_budget=6
            )
            # Test only checks age=30, so `>=` -> `>` mutant SURVIVES!
            return (mres["ok"] and mres["survived"] >= 1), {"killed": mres["killed"], "survived": mres["survived"]}

        def _x06_diff_mutator_kills_strong_boundary_test() -> tuple[bool, dict[str, Any]]:
            repo = _init_repo(tmp, "x06")
            base = _commit_files(repo, {
                "logic.py": "def is_adult(age):\n    return age > 18\n",
                "test_logic.py": (
                    "import unittest\nfrom logic import is_adult\n\n"
                    "class TestLogic(unittest.TestCase):\n"
                    "    def test_adult_boundary(self):\n"
                    "        self.assertIs(is_adult(18), True)\n"
                    "        self.assertIs(is_adult(17), False)\n"
                ),
            }, "base")
            head = _commit_files(repo, {
                "logic.py": "def is_adult(age):\n    return age >= 18\n",
            }, "boundary")
            mres = _mutation.run_python_ast_diff_mutations(
                repo, base, head, test_argv=[sys.executable, "-m", "unittest", "test_logic.py"], mutant_budget=6
            )
            return (mres["ok"] and mres["survived"] == 0 and mres["killed"] >= 1), {"killed": mres["killed"], "survived": mres["survived"]}

        _record("kernel_01_agy_gemini_vs_agy_claude_orthogonal", "routing", False, _x01_agy_gemini_vs_agy_claude_orthogonal)
        _record("kernel_02_codex_63_vs_62_blocked", "routing", True, _x02_codex_63_vs_62_still_conflicts)
        _record("kernel_03_e3_probe_confirms_bug", "empirical_e3", True, _x03_probe_confirms_failing_assertion_e3)
        _record("kernel_04_python_ast_same_file_caller", "semantic_impact", True, _x04_python_ast_same_file_caller_resolved)
        _record("kernel_05_diff_mutator_exposes_weak_boundary_test", "mutation", True, _x05_diff_mutator_detects_survivor_on_weak_test)
        _record("kernel_06_diff_mutator_kills_strong_boundary_test", "mutation", True, _x06_diff_mutator_kills_strong_boundary_test)

    tp = sum(1 for c in cases if c["expected_block"] is True and c["actual_block"] is True)
    fp = sum(1 for c in cases if c["expected_block"] is False and c["actual_block"] is True)
    fn = sum(1 for c in cases if c["expected_block"] is True and c["actual_block"] is False)
    tn = sum(1 for c in cases if c["expected_block"] is False and c["actual_block"] is False)
    precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else 1.0
    recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else 1.0
    f1 = round((2 * precision * recall) / (precision + recall), 4) if (precision + recall) > 0 else 0.0
    false_green_rate = round(fn / (tp + fn), 4) if (tp + fn) > 0 else 0.0
    failed_cases = [c for c in cases if not c["passed"]]

    return {
        "ok": True,
        "passed": len(failed_cases) == 0 and secret_leakage_count == 0,
        "total": len(cases),
        "failed": len(failed_cases),
        "metrics": {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "false_green_rate": false_green_rate,
            "secret_leakage_count": secret_leakage_count,
        },
        "gate_latency_ms": {
            "samples": len(gate_latencies_ms),
            "p50": _percentile(gate_latencies_ms, 50),
            "p95": _percentile(gate_latencies_ms, 95),
        },
        "duration_ms": int((time.monotonic() - t_all) * 1000),
        "results": cases,
    }
