"""Honest `command_gate` Oracle adapter for Kapi v1.1.

Runs via an isolated Python interpreter (`python -I <trusted_abs_script>`) so a
candidate checkout can NEVER shadow the `kapi` package via CWD or `PYTHONPATH`.

Key invariants:
- Emits `coverage_mode = "command_gate"` explicitly in the receipt JSON.
- Every authoritative entry in `checks` corresponds to an executed REQUIRED
  recipe (`recipe:<name>`) with real non-empty SHA-256 evidence (NEVER forged
  OpenSpec scenario IDs and NEVER rewritten optional-check passes).
- Optional check outcomes are preserved honestly in `optional_checks`.
- Fail-Closed: missing required binaries or failed required preflight probes
  return `passed=False, infra_blocked=True, rejection_reason="infra_blocked:..."`.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

# When launched directly under `python -I <abs_path>/oracle_adapter.py`, add ONLY
# the trusted Kapi installation's `src/` root (never the candidate CWD!).
if __name__ == "__main__" and (__package__ is None or __package__ == ""):
    _trusted_src = str(Path(__file__).resolve().parents[2])
    if _trusted_src not in sys.path:
        sys.path.insert(0, _trusted_src)
    from kapi.v3 import verify_recipes  # type: ignore[no-redef]
else:
    from . import verify_recipes


def build_adapter_command(
    *,
    verify_config: str | None = None,
    test_cmd: str | None = None,
    checks_json: str | None = None,
    requires_bin: list[str] | None = None,
    use_shell: bool = False,
    auto_deps: bool = False,
    python_exe: str | None = None,
) -> str:
    """Build an isolated (`python -I <trusted_script>`) command invoking this Oracle adapter."""
    modes = sum(1 for x in (verify_config, test_cmd, checks_json) if x)
    if modes != 1:
        raise ValueError("build_adapter_command requires exactly one of verify_config, test_cmd, or checks_json")
    py = python_exe or sys.executable
    trusted_script = str(Path(__file__).resolve())
    parts: list[str] = [py, "-I", trusted_script]
    if verify_config:
        parts.extend(["--verify-config", verify_config])
    elif checks_json:
        parts.extend(["--checks-json", checks_json])
    else:
        assert test_cmd is not None
        parts.extend(["--test-cmd", test_cmd])
        if use_shell:
            parts.append("--shell")
    if auto_deps:
        parts.append("--auto-deps")
    for b in requires_bin or []:
        parts.extend(["--requires-bin", b])
    return shlex.join(parts)


def parse_adapter_command_args(oracle_cmd: str) -> argparse.Namespace | None:
    """Extract adapter flags from an `oracle_adapter` command string for contract pinning."""
    try:
        tokens = shlex.split(oracle_cmd)
    except ValueError:
        return None
    trusted_script = str(Path(__file__).resolve())
    idx = None
    for i, tok in enumerate(tokens):
        if tok == trusted_script or tok.endswith("/kapi/v3/oracle_adapter.py") or tok == "kapi.v3.oracle_adapter":
            idx = i + 1
            break
    if idx is None:
        return None
    parser = _build_arg_parser()
    try:
        return parser.parse_args(tokens[idx:])
    except SystemExit:
        return None


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kapi-oracle-adapter")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--verify-config", help="Repo-relative path to `.kapi/verify.toml`")
    group.add_argument("--test-cmd", help="Direct test command (executed with shell=False unless --shell)")
    group.add_argument("--checks-json", help="Serialized shell-free VerifyConfig JSON checks list")
    parser.add_argument("--requires-bin", action="append", default=[], help="Required binary prerequisite")
    parser.add_argument("--shell", action="store_true", help="Allow shell execution for --test-cmd")
    parser.add_argument("--auto-deps", action="store_true", help="Auto-detect isolated JS/TS CoW dep cache when no [deps] configured")
    return parser


def resolve_config_for_adapter(
    wt: Path,
    *,
    verify_config_rel: str | None = None,
    test_cmd: str | None = None,
    checks_json: str | None = None,
    requires_bin: list[str] | None = None,
    use_shell: bool = False,
    auto_deps: bool = False,
) -> verify_recipes.VerifyConfig:
    cfg: verify_recipes.VerifyConfig
    if verify_config_rel:
        cfg = verify_recipes.load_verify_config(wt, verify_config_rel)
    elif checks_json:
        cfg = verify_recipes.parse_checks_spec(checks_json, wt)
    elif test_cmd:
        if use_shell:
            chk = verify_recipes.VerifyCheck(
                name="command-gate",
                shell_cmd=test_cmd,
                requires_bin=tuple(requires_bin or ()),
            )
            tokens = verify_recipes.tokenize_shell_for_discovery(test_cmd)
        else:
            argv = tuple(shlex.split(test_cmd))
            if not argv:
                raise verify_recipes.VerifyRecipeError("empty_test_cmd")
            chk = verify_recipes.VerifyCheck(
                name="command-gate",
                argv=argv,
                requires_bin=tuple(requires_bin or ()),
            )
            tokens = list(argv)
        scripts = verify_recipes.discover_referenced_scripts(tokens, wt, ".")
        cfg = verify_recipes.VerifyConfig(
            version=1,
            source_path=None,
            checks=(chk,),
            preflight_requires_bin=tuple(requires_bin or ()),
            protected_paths=tuple(sorted(scripts)),
        )
    else:
        raise ValueError("oracle_adapter requires --verify-config, --checks-json, or --test-cmd")
    if auto_deps and cfg.deps is None:
        detected = verify_recipes.detect_auto_deps(wt)
        if detected is not None:
            cfg = verify_recipes.VerifyConfig(
                version=cfg.version,
                source_path=cfg.source_path,
                checks=cfg.checks,
                preflight_requires_bin=cfg.preflight_requires_bin,
                preflight_checks=cfg.preflight_checks,
                prepare_checks=cfg.prepare_checks,
                protected_paths=cfg.protected_paths,
                detected_stack=cfg.detected_stack,
                deps=detected,
            )
    return cfg


def run_adapter(
    *,
    worktree: Path,
    artifacts_dir: Path,
    out_path: Path,
    verify_config_rel: str | None = None,
    test_cmd: str | None = None,
    checks_json: str | None = None,
    requires_bin: list[str] | None = None,
    use_shell: bool = False,
    auto_deps: bool = False,
    scope: str | None = None,
) -> dict[str, Any]:
    """Execute recipes or test command and write an honest command_gate receipt."""
    wt = Path(worktree).resolve()
    art = Path(artifacts_dir).resolve()
    out = Path(out_path).resolve()

    cfg = resolve_config_for_adapter(
        wt,
        verify_config_rel=verify_config_rel,
        test_cmd=test_cmd,
        checks_json=checks_json,
        requires_bin=requires_bin,
        use_shell=use_shell,
        auto_deps=auto_deps,
    )
    res = verify_recipes.run_verify_recipes(cfg, wt, art, scope=scope)
    # Authoritative `checks` includes ONLY required checks with their real boolean verdicts.
    # Optional checks are recorded honestly under `optional_checks` (never rewritten to passed=True).
    required_checks = [
        {
            "id": row["id"],
            "passed": bool(row["passed"]),
            "evidence": row["evidence"],
        }
        for row in res["checks"]
        if row.get("required", True)
    ]
    optional_checks = [
        {
            "id": row["id"],
            "passed": bool(row["passed"]),
            "skipped": bool(row.get("skipped", False)),
            "exit_code": int(row.get("exit_code", 0)),
            "evidence": row["evidence"],
        }
        for row in res["checks"]
        if not row.get("required", True)
    ]
    receipt: dict[str, Any] = {
        "version": 2,
        "coverage_mode": "command_gate",
        "passed": bool(res["passed"]),
        "infra_blocked": bool(res["infra_blocked"]),
        "rejection_reason": res["rejection_reason"],
        "checks": required_checks,
        "optional_checks": optional_checks,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    out_raw = os.environ.get("KAPI_ORACLE_OUT")
    wt_raw = os.environ.get("KAPI_ORACLE_WORKTREE") or os.getcwd()
    art_raw = os.environ.get("KAPI_ORACLE_ARTIFACTS")
    scope_raw = (os.environ.get("KAPI_ORACLE_SCOPE") or "").strip() or None
    if not out_raw:
        sys.stderr.write("KAPI_ORACLE_OUT is required\n")
        return 2
    out_path = Path(out_raw)
    art_dir = Path(art_raw) if art_raw else out_path.parent

    try:
        run_adapter(
            worktree=Path(wt_raw),
            artifacts_dir=art_dir,
            out_path=out_path,
            verify_config_rel=args.verify_config,
            test_cmd=args.test_cmd,
            checks_json=args.checks_json,
            requires_bin=args.requires_bin,
            use_shell=args.shell,
            auto_deps=args.auto_deps,
            scope=scope_raw,
        )
    except verify_recipes.VerifyRecipeError as exc:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "coverage_mode": "command_gate",
                    "passed": False,
                    "infra_blocked": True,
                    "rejection_reason": f"infra_blocked:{exc}",
                    "checks": [],
                    "optional_checks": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return 0
    except Exception as exc:
        sys.stderr.write(f"oracle_adapter error: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
