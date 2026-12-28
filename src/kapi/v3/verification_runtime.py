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
) -> dict[str, Any]:
    """Execute one allow-listed, env-scrubbed empirical probe inside `scratch_dir` against read-only `checkout_dir`.

    Returns a structured Evidence Receipt:
    - `probe_status`: `"CONFIRMED"` (probe exited non-zero cleanly, confirming bug),
      `"REFUTED"` (probe exited 0, disproving suspected defect),
      `"INCONCLUSIVE"` (timeout or disallowed command), or `"MUTATED"` (checkout modified!).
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
        return {
            "ok": False,
            "finding_id": finding_id,
            "probe_status": "INCONCLUSIVE",
            "evidence_level": "E1",
            "reason": f"probe_timed_out:{timeout_sec}s",
            "checkout_immutable": post_hash == pre_hash,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }
    except OSError as exc:
        post_hash = _snapshot_tree_hash(co)
        return {
            "ok": False,
            "finding_id": finding_id,
            "probe_status": "INCONCLUSIVE",
            "evidence_level": "E1",
            "reason": f"probe_os_error:{exc}",
            "checkout_immutable": post_hash == pre_hash,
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
        "Traceback (most recent call last):",
    )
    is_pytest_cmd = exe_name == "pytest" or ("-m" in probe_cmd and "pytest" in probe_cmd)
    if rc == 0:
        status = "REFUTED"
        ev_level = "E1"
        reason = None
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
    else:
        status = "CONFIRMED"
        ev_level = "E3"
        reason = None
    return {
        "ok": status in ("CONFIRMED", "REFUTED"),
        "finding_id": finding_id,
        "probe_status": status,
        "evidence_level": ev_level,
        **({"reason": reason} if reason else {}),
        "exit_code": rc,
        "checkout_immutable": True,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    }
