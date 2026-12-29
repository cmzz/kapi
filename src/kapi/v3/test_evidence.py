"""Typed test-execution evidence parser (pure stdlib, zero external dependencies).

Eliminates exit-code-0 "fake green" Oracle collapse by extracting structured
test counts (`collected`, `executed`, `passed_count`, `failed_count`,
`skipped_count`, `zero_executed`, `all_skipped`) from:
1. JUnit XML reports (`pytest --junitxml`, `go-junit-report`, etc.)
2. `go test -json` NDJSON event streams
3. Jest / Vitest JSON reports
4. Deterministic stdout/stderr summaries of `pytest`, `go test`, `vitest`,
   `jest`, `cargo test`, and Python `unittest`.
"""

from __future__ import annotations

import json
import re
import shlex
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

_TEST_RUNNER_RE = re.compile(
    r"(?:^|\s|/|\\)(?:pytest|py\.test|vitest|jest|mocha|unittest|go\s+test|cargo\s+test|npm\s+test|pnpm\s+test|yarn\s+test|bun\s+test)(?:\s|$)"
)
_NON_TEST_SUBCMD_RE = re.compile(
    r"(?:^|\s)(?:ruff|mypy|pyright|flake8|eslint|tsc|biome|golangci-lint|sg|ast-grep|gitleaks|semgrep|squawk|true|echo)(?:\s|$)"
)

# Pytest summary patterns
_PYTEST_COLLECTED_ZERO_RE = re.compile(r"\bcollected\s+0\s+items?\b", re.IGNORECASE)
_PYTEST_NO_TESTS_RAN_RE = re.compile(r"\bno\s+tests\s+ran\b", re.IGNORECASE)
_PYTEST_COUNT_RE = re.compile(
    r"\b(\d+)\s+(passed|failed|skipped|errors?|xfailed|xpassed|deselected)\b",
    re.IGNORECASE,
)

# Go test patterns
_GO_NO_TESTS_RE = re.compile(r"\[(?:no test files|no tests to run)\]", re.IGNORECASE)
_GO_PASS_LINE_RE = re.compile(r"^---\s+PASS:\s+", re.MULTILINE)
_GO_FAIL_LINE_RE = re.compile(r"^---\s+FAIL:\s+", re.MULTILINE)
_GO_SKIP_LINE_RE = re.compile(r"^---\s+SKIP:\s+", re.MULTILINE)
_GO_PKG_OK_RE = re.compile(r"^ok\s+\S+\s+(?:\d|[\d.]+s|\(cached\))", re.MULTILINE)

# Jest / Vitest patterns
_JS_TESTS_SUMMARY_RE = re.compile(r"^\s*Tests?:?\s+(.+)$", re.MULTILINE)
_JS_NO_TESTS_RE = re.compile(r"\b(?:No tests found|0 passed|0 total)\b", re.IGNORECASE)
_JS_TOKEN_RE = re.compile(r"\b(\d+)\s+(passed|failed|skipped|todo|pending|total)\b", re.IGNORECASE)

# Cargo test patterns
_CARGO_RESULT_RE = re.compile(
    r"test result:\s*(?:ok|FAILED)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed;\s*(\d+)\s+ignored",
    re.IGNORECASE,
)

# Python unittest patterns
_UNITTEST_RAN_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\s+", re.MULTILINE)


def detect_test_runner(cmd_desc: str) -> str | None:
    """Identify the test runner family from a command string, or None if not a test runner."""
    text = (cmd_desc or "").strip()
    if not text:
        return None
    low = text.lower()
    if "pytest" in low or "py.test" in low:
        return "pytest"
    if re.search(r"\bgo\s+test\b", low):
        return "go_test"
    if "vitest" in low:
        return "vitest"
    if "jest" in low:
        return "jest"
    if re.search(r"\bcargo\s+test\b", low):
        return "cargo_test"
    if "unittest" in low:
        return "unittest"
    if re.search(r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test\b", low):
        return "js_test"
    if _TEST_RUNNER_RE.search(low) and not _NON_TEST_SUBCMD_RE.search(low):
        return "generic_test"
    return None


def is_test_command(cmd_desc: str) -> bool:
    return detect_test_runner(cmd_desc) is not None


def _extract_junit_xml_path(cmd_desc: str, cwd: Path | None) -> Path | None:
    """Find `--junitxml=<path>` or `--junitxml <path>` in command string."""
    if not cmd_desc or "--junitxml" not in cmd_desc or cwd is None:
        return None
    try:
        tokens = shlex.split(cmd_desc)
    except ValueError:
        return None
    for idx, tok in enumerate(tokens):
        raw: str | None = None
        if tok.startswith("--junitxml="):
            raw = tok.split("=", 1)[1].strip()
        elif tok == "--junitxml" and idx + 1 < len(tokens):
            raw = tokens[idx + 1].strip()
        if raw:
            p = Path(raw)
            cand = p if p.is_absolute() else (cwd / p)
            if cand.is_file():
                return cand
    return None


def parse_junit_xml(xml_path: Path) -> dict[str, Any] | None:
    """Parse JUnit XML test counts cleanly using stdlib ElementTree."""
    try:
        tree = ET.parse(xml_path)
    except (OSError, ET.ParseError):
        return None
    root = tree.getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
    if not suites and root.tag == "testsuites":
        suites = list(root)
    if not suites:
        return None
    total = 0
    failures = 0
    errors = 0
    skipped = 0
    saw_attr = False
    for s in suites:
        if "tests" in s.attrib:
            saw_attr = True
            total += int(s.attrib.get("tests") or 0)
            failures += int(s.attrib.get("failures") or 0)
            errors += int(s.attrib.get("errors") or 0)
            skipped += int(s.attrib.get("skipped") or s.attrib.get("disabled") or 0)
        else:
            cases = list(s.findall("testcase"))
            if cases:
                saw_attr = True
                total += len(cases)
                for tc in cases:
                    if tc.find("failure") is not None:
                        failures += 1
                    elif tc.find("error") is not None:
                        errors += 1
                    elif tc.find("skipped") is not None:
                        skipped += 1
    if not saw_attr:
        return None
    executed = max(0, total - skipped)
    passed = max(0, executed - failures - errors)
    return {
        "source": "junit_xml",
        "collected": total,
        "executed": executed,
        "passed_count": passed,
        "failed_count": failures + errors,
        "skipped_count": skipped,
        "zero_executed": executed == 0,
        "all_skipped": total > 0 and executed == 0,
    }


def parse_go_test_json(output: str) -> dict[str, Any] | None:
    """Parse `go test -json` NDJSON lines into structured test counts."""
    passed = 0
    failed = 0
    skipped = 0
    pkg_events = 0
    test_events = 0
    for line in (output or "").splitlines():
        s = line.strip()
        if not s.startswith("{") or not s.endswith("}"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or "Action" not in obj:
            continue
        act = str(obj.get("Action") or "").lower()
        has_test = bool(obj.get("Test"))
        if has_test:
            if act == "pass":
                passed += 1
                test_events += 1
            elif act == "fail":
                failed += 1
                test_events += 1
            elif act == "skip":
                skipped += 1
                test_events += 1
        elif act in ("pass", "fail", "skip", "run", "output"):
            pkg_events += 1
    if test_events == 0 and pkg_events == 0:
        return None
    executed = passed + failed
    collected = executed + skipped
    return {
        "source": "go_test_json",
        "collected": collected,
        "executed": executed,
        "passed_count": passed,
        "failed_count": failed,
        "skipped_count": skipped,
        "zero_executed": executed == 0,
        "all_skipped": collected > 0 and executed == 0,
    }


def parse_js_test_json(output: str) -> dict[str, Any] | None:
    """Parse Jest/Vitest JSON reporter output when present."""
    text = (output or "").strip()
    if "numTotalTests" not in text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "numTotalTests" not in data:
        return None
    total = int(data.get("numTotalTests") or 0)
    passed = int(data.get("numPassedTests") or 0)
    failed = int(data.get("numFailedTests") or 0)
    skipped = int(data.get("numPendingTests") or 0) + int(data.get("numTodoTests") or 0)
    executed = passed + failed
    return {
        "source": "js_test_json",
        "collected": total,
        "executed": executed,
        "passed_count": passed,
        "failed_count": failed,
        "skipped_count": skipped,
        "zero_executed": executed == 0,
        "all_skipped": total > 0 and executed == 0,
    }


def _parse_pytest_stdout(output: str) -> dict[str, Any] | None:
    text = output or ""
    # 1. Inspect the pytest summary tail FIRST so earlier test logs mentioning
    #    "no tests ran" or "collected 0 items" NEVER override a real passing summary!
    tail_lines = [ln.strip() for ln in text.splitlines()[-15:] if ln.strip()]
    for ln in reversed(tail_lines):
        if _PYTEST_NO_TESTS_RAN_RE.search(ln):
            counts: dict[str, int] = {}
            for m in _PYTEST_COUNT_RE.finditer(ln):
                k = m.group(2).lower().rstrip("s")
                counts[k] = counts.get(k, 0) + int(m.group(1))
            skipped = counts.get("skipped", 0)
            deselected = counts.get("deselected", 0)
            return {
                "source": "pytest_stdout",
                "collected": skipped + deselected,
                "executed": 0,
                "passed_count": 0,
                "failed_count": 0,
                "skipped_count": skipped,
                "zero_executed": True,
                "all_skipped": skipped > 0,
            }
        matches = list(_PYTEST_COUNT_RE.finditer(ln))
        if not matches:
            continue
        if not (" in " in ln or "===" in ln or re.match(r"^\d+\s+(?:passed|failed|skipped|error|xfailed|xpassed)", ln)):
            continue
        counts = {}
        for m in matches:
            key = m.group(2).lower()
            if key.startswith("error"):
                key = "error"
            counts[key] = int(m.group(1))
        passed = counts.get("passed", 0) + counts.get("xpassed", 0) + counts.get("xfailed", 0)
        failed = counts.get("failed", 0) + counts.get("error", 0)
        skipped = counts.get("skipped", 0)
        executed = passed + failed
        collected = executed + skipped
        return {
            "source": "pytest_stdout",
            "collected": collected,
            "executed": executed,
            "passed_count": passed,
            "failed_count": failed,
            "skipped_count": skipped,
            "zero_executed": executed == 0,
            "all_skipped": collected > 0 and executed == 0,
        }
    # 2. Only fall back to whole-output `collected 0 items` when no pytest summary line was found
    if _PYTEST_COLLECTED_ZERO_RE.search(text):
        return {
            "source": "pytest_stdout",
            "collected": 0,
            "executed": 0,
            "passed_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "zero_executed": True,
            "all_skipped": False,
        }
    return None


def _parse_go_test_stdout(output: str) -> dict[str, Any] | None:
    text = output or ""
    p_cnt = len(_GO_PASS_LINE_RE.findall(text))
    f_cnt = len(_GO_FAIL_LINE_RE.findall(text))
    s_cnt = len(_GO_SKIP_LINE_RE.findall(text))
    if p_cnt or f_cnt or s_cnt:
        executed = p_cnt + f_cnt
        collected = executed + s_cnt
        return {
            "source": "go_test_verbose",
            "collected": collected,
            "executed": executed,
            "passed_count": p_cnt,
            "failed_count": f_cnt,
            "skipped_count": s_cnt,
            "zero_executed": executed == 0,
            "all_skipped": collected > 0 and executed == 0,
        }
    has_no_tests = bool(_GO_NO_TESTS_RE.search(text))
    # Exclude `ok <pkg> 0.002s [no tests to run]` lines from positive executed package counts!
    real_ok_pkgs = [
        ln for ln in text.splitlines()
        if _GO_PKG_OK_RE.match(ln) and not _GO_NO_TESTS_RE.search(ln)
    ]
    if has_no_tests and not real_ok_pkgs:
        return {
            "source": "go_test_stdout",
            "collected": 0,
            "executed": 0,
            "passed_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "zero_executed": True,
            "all_skipped": False,
        }
    if real_ok_pkgs:
        ok_pkgs = len(real_ok_pkgs)
        return {
            "source": "go_test_pkg_summary",
            "collected": ok_pkgs,
            "executed": ok_pkgs,
            "passed_count": ok_pkgs,
            "failed_count": 0,
            "skipped_count": 0,
            "zero_executed": False,
            "all_skipped": False,
        }
    return None


def _parse_js_test_stdout(output: str) -> dict[str, Any] | None:
    text = output or ""
    for m in reversed(list(_JS_TESTS_SUMMARY_RE.finditer(text))):
        seg = m.group(1)
        counts: dict[str, int] = {}
        for tm in _JS_TOKEN_RE.finditer(seg):
            counts[tm.group(2).lower()] = int(tm.group(1))
        if counts:
            passed = counts.get("passed", 0)
            failed = counts.get("failed", 0)
            skipped = counts.get("skipped", 0) + counts.get("pending", 0) + counts.get("todo", 0)
            executed = passed + failed
            total = counts.get("total", executed + skipped)
            return {
                "source": "js_test_stdout",
                "collected": total,
                "executed": executed,
                "passed_count": passed,
                "failed_count": failed,
                "skipped_count": skipped,
                "zero_executed": executed == 0,
                "all_skipped": total > 0 and executed == 0,
            }
    if _JS_NO_TESTS_RE.search(text):
        return {
            "source": "js_test_stdout",
            "collected": 0,
            "executed": 0,
            "passed_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "zero_executed": True,
            "all_skipped": False,
        }
    return None


def _parse_cargo_test_stdout(output: str) -> dict[str, Any] | None:
    matches = list(_CARGO_RESULT_RE.finditer(output or ""))
    if not matches:
        return None
    passed = sum(int(m.group(1)) for m in matches)
    failed = sum(int(m.group(2)) for m in matches)
    skipped = sum(int(m.group(3)) for m in matches)
    executed = passed + failed
    collected = executed + skipped
    return {
        "source": "cargo_test_stdout",
        "collected": collected,
        "executed": executed,
        "passed_count": passed,
        "failed_count": failed,
        "skipped_count": skipped,
        "zero_executed": executed == 0,
        "all_skipped": collected > 0 and executed == 0,
    }


def _parse_unittest_stdout(output: str) -> dict[str, Any] | None:
    m = _UNITTEST_RAN_RE.search(output or "")
    if not m:
        return None
    total = int(m.group(1))
    sk_m = re.search(r"skipped=(\d+)", output or "")
    skipped = int(sk_m.group(1)) if sk_m else 0
    executed = max(0, total - skipped)
    return {
        "source": "unittest_stdout",
        "collected": total,
        "executed": executed,
        "passed_count": executed if "OK" in (output or "") else 0,
        "failed_count": 0 if "OK" in (output or "") else executed,
        "skipped_count": skipped,
        "zero_executed": executed == 0,
        "all_skipped": total > 0 and executed == 0,
    }


def extract_test_evidence(
    cmd_desc: str,
    stdout_text: str,
    stderr_text: str,
    *,
    exit_code: int = 0,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Extract structured test execution evidence for a recipe run.

    Never fails or raises; returns `is_test_runner=False` for non-test commands.
    """
    runner = detect_test_runner(cmd_desc)
    if runner is None:
        return {
            "is_test_runner": False,
            "runner": None,
            "source": "not_a_test_runner",
            "collected": None,
            "executed": None,
            "passed_count": None,
            "failed_count": None,
            "skipped_count": None,
            "zero_executed": False,
            "all_skipped": False,
        }

    combined = f"{stdout_text or ''}\n{stderr_text or ''}"
    parsed: dict[str, Any] | None = None

    # 1. Prefer structured artifact/JSON outputs first
    junit_path = _extract_junit_xml_path(cmd_desc, cwd)
    if junit_path is not None:
        parsed = parse_junit_xml(junit_path)
    if parsed is None and runner == "go_test" and "-json" in cmd_desc:
        parsed = parse_go_test_json(stdout_text or "")
    if parsed is None and runner in ("vitest", "jest", "js_test"):
        parsed = parse_js_test_json(stdout_text or "")

    # 2. Fallback to deterministic runner stdout parsers
    if parsed is None:
        if runner == "pytest":
            parsed = _parse_pytest_stdout(combined)
        elif runner == "go_test":
            parsed = _parse_go_test_stdout(combined)
        elif runner in ("vitest", "jest", "js_test"):
            parsed = _parse_js_test_stdout(combined)
        elif runner == "cargo_test":
            parsed = _parse_cargo_test_stdout(combined)
        elif runner == "unittest":
            parsed = _parse_unittest_stdout(combined)
        else:
            parsed = (
                _parse_pytest_stdout(combined)
                or _parse_js_test_stdout(combined)
                or _parse_go_test_stdout(combined)
                or _parse_cargo_test_stdout(combined)
                or _parse_unittest_stdout(combined)
            )

    if parsed is None:
        # Pytest exit code 5 specifically means "no tests were collected"
        if runner == "pytest" and exit_code == 5:
            return {
                "is_test_runner": True,
                "runner": runner,
                "source": "pytest_exit_code_5",
                "collected": 0,
                "executed": 0,
                "passed_count": 0,
                "failed_count": 0,
                "skipped_count": 0,
                "zero_executed": True,
                "all_skipped": False,
            }
        return {
            "is_test_runner": True,
            "runner": runner,
            "source": "unparsed",
            "collected": None,
            "executed": None,
            "passed_count": None,
            "failed_count": None,
            "skipped_count": None,
            "zero_executed": False,
            "all_skipped": False,
        }

    return {
        "is_test_runner": True,
        "runner": runner,
        **parsed,
    }
