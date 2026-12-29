"""Shared Read-Only L2 Empirical Verification Runtime & Controlled Probe Runner (`verification_runtime.py`).

Closes the Oracle-vs-Reviewer runtime gap without compromising zero-trust checkout immutability:
1. Detects reusable read-only Python (`.venv` / `uv`) and Node (`node_modules`) runtimes from
   the repository or materialized Oracle cache without exposing writable host directories or secrets.
2. Provides `run_controlled_probe(...)` for executing allow-listed, timeout-bounded, env-scrubbed
   empirical verification probes inside an isolated scratchpad against an immutable read-only checkout.
3. Verifies checkout immutability before and after every probe and emits a structured receipt.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import oracle as _oracle
from . import readonly_review as _ro_review

_ALLOWED_PROBE_BINS: frozenset[str] = frozenset(
    {
        "python",
        "python3",
        "pytest",
        "ruff",
        "pyright",
        "mypy",
        "rg",
        "node",
        "vitest",
        "jest",
        "go",
        "cargo",
    }
)
_STRICT_PY_BIN_RE = re.compile(r"^python(?:3(?:\.\d+)?)?$")

_FORBIDDEN_SUBSTRINGS: tuple[str, ...] = (
    "rm -rf",
    "git push",
    "git reset",
    "git commit",
    "chmod ",
    "chown ",
    "curl ",
    "wget ",
)

_SECRET_ENV_SUBSTRINGS: tuple[str, ...] = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "AUTH",
    "COOKIE",
    "PRIVATE",
)


def _scrubbed_probe_env(
    *,
    checkout_dir: Path,
    scratch_dir: Path,
    python_site_packages: str = "",
    node_path: str = "",
) -> dict[str, str]:
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(s in ku for s in _SECRET_ENV_SUBSTRINGS):
            continue
        if ku in ("PATH", "LANG", "LC_ALL", "TERM", "USER", "SHELL", "VIRTUAL_ENV"):
            env[k] = v
    # Buro P1-5: Isolate HOME inside scratch_dir so probes never read ~/.ssh, ~/.aws, ~/.netrc, ~/.codex
    env["HOME"] = str(scratch_dir)
    env["TMPDIR"] = str(scratch_dir)
    env["KAPI_VERIFIER_SCRATCH_DIR"] = str(scratch_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    py_parts = [str(checkout_dir)]
    src_dir = checkout_dir / "src"
    if src_dir.is_dir():
        py_parts.insert(0, str(src_dir))
    if python_site_packages:
        py_parts.append(python_site_packages)
    env["PYTHONPATH"] = os.pathsep.join(py_parts)
    if node_path:
        env["NODE_PATH"] = node_path
    return env


def _find_site_packages(venv_dir: Path) -> str:
    if not venv_dir.is_dir():
        return ""
    for cand in sorted(venv_dir.glob("lib/python*/site-packages")):
        if cand.is_dir():
            return str(cand.resolve())
    win_cand = venv_dir / "Lib" / "site-packages"
    if win_cand.is_dir():
        return str(win_cand.resolve())
    return ""


def prepare_shared_readonly_runtime(
    repo_root: Path,
    checkout_dir: Path,
    scratch_dir: Path,
) -> dict[str, Any]:
    """Discover read-only Python/Node runtime bindings for an isolated detached reviewer checkout."""
    root = Path(repo_root).resolve()
    co = Path(checkout_dir).resolve()
    sc = Path(scratch_dir).resolve()
    sc.mkdir(parents=True, exist_ok=True)

    python_bin = ""
    site_packages = ""
    for venv_name in (".venv", "venv"):
        vdir = root / venv_name
        py_cand = vdir / "bin" / "python"
        if py_cand.is_file():
            python_bin = str(py_cand.resolve())
            site_packages = _find_site_packages(vdir)
            break
    if not python_bin:
        python_bin = sys.executable

    node_path = ""
    nm = root / "node_modules"
    if nm.is_dir():
        node_path = str(nm.resolve())

    return {
        "available": bool(python_bin or node_path),
        "readonly": True,
        "checkout_dir": str(co),
        "scratch_dir": str(sc),
        "python_bin": python_bin,
        "python_site_packages": site_packages,
        "node_path": node_path,
        "has_uv": bool(shutil.which("uv")),
        "has_pyright": bool(shutil.which("pyright")),
        "has_ruff": bool(shutil.which("ruff")),
    }


def _snapshot_tree_hash(checkout_dir: Path) -> tuple[str, str, str]:
    """Fail-closed content-sensitive snapshot reusing `readonly_review._snapshot_checkout`."""
    return _ro_review._snapshot_checkout(checkout_dir)


def _is_allowed_probe_executable(
    raw_exe: str,
    *,
    checkout_dir: Path,
    scratch_dir: Path,
    runtime_info: dict[str, Any],
) -> tuple[bool, str]:
    exe_p = Path(raw_exe)
    exe_name = exe_p.name.lower()
    if exe_name not in _ALLOWED_PROBE_BINS and not _STRICT_PY_BIN_RE.match(exe_name):
        return False, f"disallowed_probe_binary:{exe_name}"
    if "/" in raw_exe or "\\" in raw_exe:
        res_exe = exe_p.resolve()
        if not res_exe.is_file():
            return False, f"probe_binary_missing:{raw_exe}"
        for forbidden_root in (checkout_dir.resolve(), scratch_dir.resolve()):
            try:
                res_exe.relative_to(forbidden_root)
                return False, f"probe_binary_inside_untrusted_dir:{exe_name}"
            except ValueError:
                pass
        allowed_explicit = {Path(sys.executable).resolve()}
        rt_py = str(runtime_info.get("python_bin") or "").strip()
        if rt_py:
            allowed_explicit.add(Path(rt_py).resolve())
        which_sys = shutil.which(exe_name)
        if which_sys:
            allowed_explicit.add(Path(which_sys).resolve())
        if res_exe not in allowed_explicit:
            return False, f"untrusted_probe_binary_path:{exe_name}"
    return True, ""


def run_controlled_probe(
    *,
    checkout_dir: Path,
    scratch_dir: Path,
    probe_cmd: list[str],
    finding_id: str = "",
    timeout_sec: int = 30,
    runtime_info: dict[str, Any] | None = None,
    claim_bound: bool = False,
    allow_refute_on_pass: bool = True,
) -> dict[str, Any]:
    """Execute one allow-listed, env-scrubbed empirical probe inside `scratch_dir` against read-only `checkout_dir`.

    Returns a structured Evidence Receipt:
    - `probe_status`: `"CONFIRMED"` (probe exited non-zero with positive assertion/test failure),
      `"REFUTED"` (only when `allow_refute_on_pass=True` AND exit 0 is backed by actual executed
      assertions/tests — NEVER from a bare no-op exit 0 or 0-test pytest run!),
      `"INCONCLUSIVE"` (timeout, disallowed command, infra error, or unverified exit 0),
      or `"MUTATED"` (checkout modified!).
    """
    t0 = time.monotonic()
    co = Path(checkout_dir).resolve()
    sc = Path(scratch_dir).resolve()
    sc.mkdir(parents=True, exist_ok=True)

    if not probe_cmd or not isinstance(probe_cmd, list):
        return {
            "ok": False,
            "finding_id": finding_id,
            "probe_status": "INCONCLUSIVE",
            "evidence_level": "E1",
            "reason": "empty_probe_cmd",
            "checkout_immutable": True,
            "duration_ms": 0,
        }

    rt = runtime_info or prepare_shared_readonly_runtime(co, co, sc)
    raw_exe = str(probe_cmd[0])
    exe_name = Path(raw_exe).name.lower()
    joined = " ".join(str(x) for x in probe_cmd).lower()
    ok_bin, bin_err = _is_allowed_probe_executable(
        raw_exe, checkout_dir=co, scratch_dir=sc, runtime_info=rt
    )
    if not ok_bin:
        return {
            "ok": False,
            "finding_id": finding_id,
            "probe_status": "INCONCLUSIVE",
            "evidence_level": "E1",
            "reason": bin_err,
            "checkout_immutable": True,
            "duration_ms": 0,
        }
    if any(bad in joined for bad in _FORBIDDEN_SUBSTRINGS):
        return {
            "ok": False,
            "finding_id": finding_id,
            "probe_status": "INCONCLUSIVE",
            "evidence_level": "E1",
            "reason": "forbidden_probe_operation",
            "checkout_immutable": True,
            "duration_ms": 0,
        }

    env = _scrubbed_probe_env(
        checkout_dir=co,
        scratch_dir=sc,
        python_site_packages=str(rt.get("python_site_packages") or ""),
        node_path=str(rt.get("node_path") or ""),
    )
    try:
        pre_hash = _snapshot_tree_hash(co)
    except _ro_review.ReadonlyReviewError as exc:
        return {
            "ok": False,
            "finding_id": finding_id,
            "probe_status": "INCONCLUSIVE",
            "evidence_level": "E1",
            "reason": f"probe_snapshot_failed:{exc}",
            "checkout_immutable": False,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }
    try:
        proc = subprocess.run(
            [str(x) for x in probe_cmd],
            cwd=str(sc),
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=max(1, min(int(timeout_sec), 120)),
            check=False,
        )
        rc = int(proc.returncode)
        stdout_tail = _oracle._redact((proc.stdout or "")[-1200:])
        stderr_tail = _oracle._redact((proc.stderr or "")[-800:])
    except subprocess.TimeoutExpired:
        post_hash = _snapshot_tree_hash(co)
        immutable = post_hash == pre_hash
        return {
            "ok": False,
            "finding_id": finding_id,
            "probe_status": "MUTATED" if not immutable else "INCONCLUSIVE",
            "evidence_level": "E0" if not immutable else "E1",
            "reason": "probe_mutated_checkout_before_timeout" if not immutable else f"probe_timed_out:{timeout_sec}s",
            "checkout_immutable": immutable,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }
    except OSError as exc:
        post_hash = _snapshot_tree_hash(co)
        immutable = post_hash == pre_hash
        return {
            "ok": False,
            "finding_id": finding_id,
            "probe_status": "MUTATED" if not immutable else "INCONCLUSIVE",
            "evidence_level": "E0" if not immutable else "E1",
            "reason": "probe_mutated_checkout_before_os_error" if not immutable else f"probe_os_error:{exc}",
            "checkout_immutable": immutable,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    try:
        post_hash = _snapshot_tree_hash(co)
        immutable = post_hash == pre_hash
    except _ro_review.ReadonlyReviewError:
        immutable = False
    if not immutable:
        return {
            "ok": False,
            "finding_id": finding_id,
            "probe_status": "MUTATED",
            "evidence_level": "E0",
            "exit_code": rc,
            "checkout_immutable": False,
            "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    # Require positive reproduction/assertion failure evidence before assigning E3 CONFIRMED!
    combined_out = f"{stdout_tail}\n{stderr_tail}"
    _INFRA_ERR_MARKERS = (
        "ModuleNotFoundError:",
        "ImportError:",
        "No module named ",
        "can't open file",
        "Unknown option:",
        "unrecognized arguments:",
        "SyntaxError:",
        "IndentationError:",
        "FileNotFoundError:",
        "PermissionError:",
        "NameError:",
        "command not found",
        "No such file or directory",
        "ERROR collecting ",
        "INTERNALERROR>",
        "usage: ",
    )
    _POSITIVE_REPRO_MARKERS = (
        "AssertionError",
        "assert ",
        "FAILED",
        "FAIL:",
        "Assertion failed",
        "Expected ",
        "KAPI_PROBE_REPRODUCED",
    )
    is_pytest_cmd = exe_name == "pytest" or ("-m" in probe_cmd and "pytest" in probe_cmd)
    cmd_str = " ".join(str(x) for x in probe_cmd)
    has_inline_assert = ("assert " in cmd_str) or ("KAPI_PROBE_REFUTED" in combined_out)

    from . import test_evidence as _test_ev

    te = _test_ev.extract_test_evidence(cmd_str, stdout_tail, stderr_tail, exit_code=rc)
    eff_claim_bound = bool(claim_bound)

    if rc == 0:
        if not allow_refute_on_pass:
            status = "INCONCLUSIVE"
            ev_level = "E1"
            reason = "probe_pass_does_not_refute_claim"
            eff_claim_bound = False
        elif te.get("is_test_runner") and te.get("zero_executed"):
            status = "INCONCLUSIVE"
            ev_level = "E1"
            reason = "probe_exit_zero_no_tests_executed"
            eff_claim_bound = False
        elif not (has_inline_assert or (te.get("is_test_runner") and (te.get("executed") or 0) > 0)):
            status = "INCONCLUSIVE"
            ev_level = "E1"
            reason = "probe_exit_zero_unverified_claim"
            eff_claim_bound = False
        else:
            status = "REFUTED"
            ev_level = "E1"
            reason = None
            eff_claim_bound = bool(claim_bound or ("KAPI_PROBE_REFUTED" in combined_out) or has_inline_assert)
    elif (
        rc < 0
        or rc >= 126
        or (is_pytest_cmd and rc in (2, 3, 4, 5))
        or any(m in combined_out for m in _INFRA_ERR_MARKERS)
        or not any(m in combined_out for m in _POSITIVE_REPRO_MARKERS)
    ):
        status = "INCONCLUSIVE"
        ev_level = "E1"
        reason = f"probe_infra_or_unverified_exit:rc={rc}"
        eff_claim_bound = False
    else:
        status = "CONFIRMED"
        ev_level = "E3"
        reason = None
        eff_claim_bound = True
    return {
        "ok": status in ("CONFIRMED", "REFUTED"),
        "finding_id": finding_id,
        "probe_status": status,
        "evidence_level": ev_level,
        "claim_bound": eff_claim_bound,
        **({"reason": reason} if reason else {}),
        "exit_code": rc,
        "checkout_immutable": True,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    }


def _find_related_python_tests(checkout_dir: Path, target_rel: str) -> list[str]:
    """Find trusted existing pytest test file(s) matching a target source file."""
    stem = Path(target_rel).stem
    if not stem or stem == "__init__":
        return []
    candidates: list[str] = []
    for pattern in (f"test_{stem}.py", f"{stem}_test.py"):
        for hit in sorted(checkout_dir.rglob(pattern)):
            if hit.is_file() and ".git" not in hit.parts:
                candidates.append(hit.relative_to(checkout_dir).as_posix())
                if len(candidates) >= 2:
                    return candidates
    return candidates


def run_disputed_finding_probes(
    *,
    repo_root: Path,
    checkout_dir: Path,
    scratch_dir: Path,
    findings: list[dict[str, Any]],
    max_probes: int = 2,
    timeout_sec: int = 20,
) -> dict[str, dict[str, Any]]:
    """Run bounded trusted test-selector probes for disputed uncorroborated high-impact findings.

    NEVER executes arbitrary reviewer-supplied command strings. Only runs trusted existing
    test files mapped from the finding's anchored file path. Existing passing tests return
    `INCONCLUSIVE` (`allow_refute_on_pass=False`) so they NEVER silently erase an unexercised bug!
    """
    if not findings or max_probes <= 0:
        return {}
    co = Path(checkout_dir).resolve()
    sc = Path(scratch_dir).resolve()
    sc.mkdir(parents=True, exist_ok=True)
    rt = prepare_shared_readonly_runtime(Path(repo_root).resolve(), co, sc)
    py_bin = str(rt.get("python_bin") or "")
    if not py_bin:
        return {}

    receipts: dict[str, dict[str, Any]] = {}
    ran = 0
    seen_targets: set[str] = set()
    for f in findings:
        if ran >= max_probes:
            break
        if not isinstance(f, dict):
            continue
        rel = str(f.get("file") or "").strip()
        if not rel or not rel.endswith(".py") or rel in seen_targets:
            continue
        tests = _find_related_python_tests(co, rel)
        if not tests:
            continue
        seen_targets.add(rel)
        fid = str(f.get("finding_id") or "")
        test_paths = [str((co / t).resolve()) for t in tests]
        rec = run_controlled_probe(
            checkout_dir=co,
            scratch_dir=sc,
            probe_cmd=[py_bin, "-m", "pytest", "-q", *test_paths],
            finding_id=fid,
            timeout_sec=timeout_sec,
            runtime_info=rt,
            claim_bound=True,
            allow_refute_on_pass=False,
        )
        key = fid or f"{rel}:{f.get('line', 0)}"
        receipts[key] = rec
        ran += 1
    return receipts
