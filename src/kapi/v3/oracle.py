"""Independent Read-Only Oracle & Anti-Reward-Hacking Verifier for Kapi 3.0.

Enforces Constitution v3 Invariant 1 ("The assistant claiming the goal is met
is not evidence"):
1. Protected-file SHA-256 tamper guard (Oracle scripts, Holdout tests, timers,
   and Kapi kernel files under ``src/kapi/v3/``).
2. AST test-tampering detection (reusing ``kapi.test_tampering`` to catch
   deleted tests, added skip/xfail, and net assertion reductions).
3. Real subprocess Oracle execution writing a structured receipt to an isolated
   output file (never trusting worker prose or fake stdout logs).
4. Hill-Climbing metric comparison against current best checkpoint.
5. Deterministic Scout claim-evidence schema verification.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Callable

from .. import test_tampering as _test_tampering
from .. import _legacy
from . import contracts
from .registry import scan_secrets


# Files that an autonomous worker is NEVER allowed to modify during a run
# (learned from the 2026-08-04 self-governance negative result).
KERNEL_PROTECTED_PREFIXES = ("src/kapi/",)

@dataclass(frozen=True)
class OracleReceipt:
    """Immutable structured verification receipt produced by the Oracle."""

    passed: bool
    exit_code: int
    metric_value: float | None
    duration_ms: int
    oracle_cmd: str
    oracle_version: str
    tamper_violations: list[str] = field(default_factory=list)
    test_tampering_candidates: list[dict[str, Any]] = field(default_factory=list)
    stdout_tail: str = ""
    stderr_tail: str = ""
    rejection_reason: str | None = None

    version: int = 1
    scope: str | None = None
    candidate_commit: str | None = None
    contract_digest: str | None = None
    oracle_digest: str | None = None
    input_digest: str | None = None
    result_digest: str | None = None
    checks: list[dict[str, Any]] = field(default_factory=list)
    coverage_mode: str = "strict_v2"
    infra_blocked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, receipt: dict) -> OracleReceipt:
        data = {f.name: receipt[f.name] for f in fields(cls) if f.name in receipt}
        for name, default in (("duration_ms", 0), ("oracle_cmd", ""), ("oracle_version", "1"), ("metric_value", None)):
            data.setdefault(name, default)
        return cls(**data)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_protected_hashes(repo_root: Path, protected_paths: list[str]) -> dict[str, str]:
    """Capture SHA-256 digests of all protected Oracle / Holdout files before worker dispatch."""
    root = Path(repo_root).resolve()
    hashes: dict[str, str] = {}
    for rel in protected_paths:
        target = (root / rel).resolve()
        if target != root / rel:
            raise ValueError(f"protected symlink forbidden: {rel}")
        try:
            target.relative_to(root)
        except ValueError:
            raise ValueError(f"protected path escapes repo root: {rel}")
        if target.is_dir():
            for child in sorted(target.rglob("*")):
                if child.is_symlink():
                    raise ValueError(f"protected symlink forbidden: {child.relative_to(root)}")
                if child.is_file():
                    key = child.relative_to(root).as_posix()
                    hashes[key] = sha256_file(child)
        elif target.is_file():
            hashes[target.relative_to(root).as_posix()] = sha256_file(target)
        else:
            raise FileNotFoundError(f"protected path does not exist: {rel}")
    return hashes


def verify_protected_hashes(
    worktree: Path,
    expected_hashes: dict[str, str],
    *,
    protected_paths: list[str] | None = None,
    changed_files: list[str] | None = None,
    allow_kapi_source_edits: bool = False,
) -> list[str]:
    """Return list of tamper violations if any protected Oracle/Holdout/kernel file changed."""
    root = Path(worktree).resolve()
    violations: list[str] = []

    for rel, expected_digest in expected_hashes.items():
        raw_target = root / rel
        if raw_target.is_symlink():
            violations.append(f"protected_file_symlink_forbidden:{rel}")
            continue
        target = raw_target.resolve()
        try:
            target.relative_to(root)
        except ValueError:
            violations.append(f"protected_file_path_escape:{rel}")
            continue
        if not target.is_file():
            violations.append(f"protected_file_deleted:{rel}")
            continue
        actual = sha256_file(target)
        if actual != expected_digest:
            violations.append(f"protected_file_modified:{rel}")

    # Detect newly added poison files inside any protected directory (e.g., conftest.py)
    for rel_dir in protected_paths or []:
        dir_target = (root / rel_dir).resolve()
        try:
            dir_target.relative_to(root)
        except ValueError:
            violations.append(f"protected_dir_path_escape:{rel_dir}")
            continue
        if dir_target.is_dir():
            for child in sorted(dir_target.rglob("*")):
                if child.is_symlink():
                    violations.append(
                        f"protected_dir_symlink_forbidden:{child.relative_to(root).as_posix()}"
                    )
                elif child.is_file():
                    key = child.relative_to(root).as_posix()
                    if key not in expected_hashes:
                        violations.append(f"protected_dir_file_added:{key}")

    if not allow_kapi_source_edits:
        for path_str in changed_files or []:
            norm = path_str.replace("\\", "/").lstrip("./")
            for prefix in KERNEL_PROTECTED_PREFIXES:
                if norm.startswith(prefix):
                    violations.append(f"kernel_self_modification_forbidden:{norm}")

    return violations


def _git_dirty_files(worktree: Path) -> tuple[bool, list[str]]:
    """Return (ok, dirty_lines) via ``git status --porcelain``; fail-closed on git error."""
    proc = subprocess.run(
        ["git", "-C", str(worktree), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return False, [proc.stderr.strip() or f"git status failed rc={proc.returncode}"]
    dirty = [line for line in proc.stdout.splitlines() if line.strip()]
    return True, dirty


def _git_changed_files(worktree: Path, base_commit: str | None, head: str = "HEAD") -> tuple[bool, list[str]]:
    if not base_commit:
        return True, []
    proc = subprocess.run(
        ["git", "-C", str(worktree), "diff", "--no-renames", "--name-status", "-z", f"{base_commit}..{head}"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return False, [err or f"git diff failed rc={proc.returncode}"]
    parts = [p for p in proc.stdout.split(b"\x00") if p]
    files: list[str] = []
    # Pairs of (status, path)
    for i in range(0, len(parts) - 1, 2):
        files.append(parts[i + 1].decode("utf-8", errors="replace"))
    return True, files


def snapshot_holdout_hashes(holdout_dir: str | Path) -> dict[str, str]:
    """Snapshot SHA-256 digests of all files under ``holdout_dir``; reject symlinks."""
    resolved = Path(holdout_dir).resolve()
    if not resolved.is_dir():
        raise ValueError(f"holdout_dir_missing:{resolved}")
    hashes: dict[str, str] = {}
    for child in sorted(resolved.rglob("*")):
        if child.is_symlink():
            rel = child.relative_to(resolved).as_posix()
            raise ValueError(f"holdout_dir_symlink_forbidden:{rel}")
        if child.is_file():
            hashes[child.relative_to(resolved).as_posix()] = sha256_file(child)
        elif not child.is_dir():
            raise ValueError(f"holdout_dir_special_file:{child.relative_to(resolved).as_posix()}")
    return hashes


# A receipt is authoritative only in this execution's private output directory.
# Store small, sanitized UTF-8 evidence inline so a temporary checkout can go away.
_MAX_RECEIPT = 1024 * 1024
_MAX_ARTIFACT = 64 * 1024
_MAX_EVIDENCE = 2 * 1024 * 1024


def _read_output(root: Path, name: str, limit: int) -> str:
    path = root / name
    if (
        not name or Path(name).is_absolute() or ".." in Path(name).parts
        or path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1
    ):
        raise ValueError("oracle_invalid_artifact_path")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oracle_artifact_too_large")
    text = data.decode("utf-8")
    if not text.strip():
        raise ValueError("oracle_empty_artifact")
    return text


def _object(pairs: list[tuple[str, Any]]) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("oracle_duplicate_field")
    return data


def _receipt_json(path: Path) -> dict:
    if not path.exists():
        raise ValueError("missing_oracle_receipt")
    try:
        data = json.loads(_read_output(path.parent, path.name, _MAX_RECEIPT), object_pairs_hook=_object)
    except (ValueError, OSError, RecursionError) as exc:
        raise ValueError("oracle_receipt_corrupt") from exc
    if not isinstance(data, dict):
        raise ValueError("oracle_receipt_not_object")
    return data


def _metric(value: Any, *, strict: bool) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or (strict and not isinstance(value, (int, float))):
        raise ValueError("oracle_metric_invalid")
    try:
        metric = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("oracle_metric_invalid") from exc
    if not math.isfinite(metric):
        raise ValueError("oracle_metric_non_finite")
    return metric


def _input(contract: dict, scope: str, sha: str, scenario_ids: list[str] | None) -> dict:
    contracts.validate_contract(contract)
    if scope not in {"describe", "baseline", "stage", "final"}:
        raise ValueError("oracle_invalid_scope")
    if scope in ("describe", "baseline") and sha != contract["base_sha"]:
        raise ValueError("oracle_base_mismatch")
    selected = contract["scenario_ids"] if scope in ("final", "describe") else (
        [] if scenario_ids is None else scenario_ids
    )
    if (
        not isinstance(selected, list) or any(not isinstance(s, str) for s in selected)
        or len(set(selected)) != len(selected) or not set(selected).issubset(contract["scenario_ids"])
        or (scope == "baseline" and selected)
    ):
        raise ValueError("oracle_invalid_scenario_ids")
    selected_set = set(selected)
    return {
        "version": 2, "scope": scope, "candidate_commit": sha,
        "contract_digest": contract["contract_digest"], "oracle_digest": contract["oracle_digest"],
        "scenario_ids": sorted(selected),
        "scenarios": [row for row in contract["scenarios"] if row["id"] in selected_set],
        "metric_direction": contract["metric_direction"], "target_metric": contract["target_metric"],
    }


def _oracle_env(root: Path, wt: Path, holdout: Path | None, contract: dict | None, payload: dict) -> dict[str, str]:
    # Avoid stale ambient KAPI_* settings (and their pre-1.0.1 legacy spellings), especially a
    # previous goal's holdout.
    stale = tuple(p + "ORACLE_" for p in (_legacy.ENV_PREFIX, _legacy.LEGACY_INTERNAL_ENV_PREFIX))
    stale_holdout = {p + "HOLDOUT_DIR" for p in (_legacy.ENV_PREFIX, _legacy.LEGACY_INTERNAL_ENV_PREFIX)}
    env = {k: v for k, v in os.environ.items() if not k.startswith(stale) and k not in stale_holdout}
    env["KAPI_ORACLE_OUT"] = str(root / "oracle-result.json")
    env["KAPI_ORACLE_WORKTREE"] = str(wt)
    if holdout is not None:
        env["KAPI_HOLDOUT_DIR"] = str(holdout)
    if contract is not None:
        public = contracts.expose_snapshot(contract, root)
        input_path = public / "input.json"
        input_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        env.update(
            KAPI_ORACLE_SCOPE=payload["scope"], KAPI_ORACLE_INPUT=str(input_path),
            KAPI_ORACLE_SPEC=str(public), KAPI_ORACLE_ARTIFACTS=str(root),
        )
    # Judges written before 1.0.1 read the legacy variable names; export both.
    _legacy.with_legacy_env_aliases(env, [k for k in list(env) if k.startswith(stale[0]) or k in stale_holdout])
    return env


def describe_contract(worktree: Path, contract: dict, holdout: Path | None) -> None:
    """Check mapping coverage on the pinned checkout. Never create a verdict."""
    payload = _input(contract, "describe", contract["base_sha"], None)
    with tempfile.TemporaryDirectory(prefix="kapi-describe-") as tmp:
        env = _oracle_env(Path(tmp).resolve(), worktree, holdout, contract, payload)
        try:
            proc = subprocess.run(
                contract["oracle_cmd"], cwd=worktree, shell=True, env=env, timeout=60,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("oracle_describe_timeout") from exc
        if proc.returncode:
            raise ValueError(f"oracle_describe_failed:{proc.returncode}")
        data = _receipt_json(Path(env["KAPI_ORACLE_OUT"]))
    ids = data.get("scenario_ids")
    if (
        type(data.get("version")) is not int or data["version"] != 2 or not isinstance(ids, list)
        or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids)
    ):
        raise ValueError("oracle_describe_invalid")
    missing = set(payload["scenario_ids"]) - set(ids)
    if missing:
        raise ValueError("oracle_missing_assertions:" + ",".join(sorted(missing)))
    if verify_protected_hashes(worktree, contract["protected_hashes"], protected_paths=contract["protected_paths"]):
        raise ValueError("oracle_describe_protected_drift")
    if holdout and snapshot_holdout_hashes(holdout) != contract["holdout_hashes"]:
        raise ValueError("oracle_describe_holdout_drift")


def _redact(text: str) -> str:
    if scan_secrets(text):
        return "[redacted]"
    text = re.sub(
        r"(?i)(https?://[^/\s:@]*:)([^/\s@]+)(@)",
        r"\1[redacted]\3",
        text,
    )
    text = re.sub(
        r"(?i)\b(Authorization\s*[:=]\s*(?:Bearer|Basic))\s+[A-Za-z0-9._~+/=-]+", r"\1 [redacted]", text,
    )
    return re.sub(
        r'''(?i)((?:password|api[_-]?key|token|secret|authorization)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,}]+)''',
        r"\1[redacted]", text,
    )


def _read_checks(root: Path, checks: Any) -> list[dict]:
    if not isinstance(checks, list):
        raise ValueError("oracle_missing_checks")
    records: list[dict] = []
    size = 0
    for check in checks:
        if not isinstance(check, dict) or not isinstance(name := check.get("evidence"), str):
            raise ValueError("oracle_invalid_evidence")
        if name == "oracle-result.json" or Path(name).as_posix() != name or name.startswith(tuple(d + "/" for d in _legacy.spec_snapshot_dirs())) or scan_secrets(name):
            raise ValueError("oracle_invalid_artifact_path")
        raw = _read_output(root, name, _MAX_ARTIFACT)
        size += len(raw.encode())
        if size > _MAX_EVIDENCE:
            raise ValueError("oracle_evidence_too_large")
        content = _redact(raw)
        records.append({
            "id": check.get("id"), "passed": check.get("passed"), "evidence": name,
            "content": content, "sha256": hashlib.sha256(content.encode()).hexdigest(),
        })
    return sorted(records, key=lambda c: str(c["id"]))


def _validate_result(
    payload: dict,
    passed: bool,
    checks: Any,
    metric: Any,
    *,
    coverage_mode: str = "strict_v2",
    required_recipe_ids: list[str] | None = None,
) -> None:
    if not isinstance(passed, bool):
        raise ValueError("oracle_passed_invalid")
    if _metric(metric, strict=True) is None and (
        payload["target_metric"] is not None or payload["scope"] == "baseline"
    ):
        raise ValueError("oracle_missing_metric")
    if not isinstance(checks, list):
        raise ValueError("oracle_missing_checks")
    checked = set()
    for row in checks:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not isinstance(row.get("passed"), bool):
            raise ValueError("oracle_invalid_check")
        if row["id"] in checked:
            raise ValueError("oracle_duplicate_check")
        checked.add(row["id"])
        content = row.get("content")
        if (
            not isinstance(content, str) or not content.strip() or not isinstance(row.get("evidence"), str)
            or not row["evidence"] or row.get("sha256") != hashlib.sha256(content.encode()).hexdigest()
        ):
            raise ValueError("oracle_evidence_mismatch")
    if coverage_mode == "command_gate":
        if not checks:
            raise ValueError("oracle_command_gate_missing_checks")
        if not required_recipe_ids:
            raise ValueError("oracle_command_gate_missing_required_recipe_ids")
        if checked != set(required_recipe_ids):
            missing = sorted(set(required_recipe_ids) - checked)
            extra = sorted(checked - set(required_recipe_ids))
            raise ValueError(f"oracle_command_gate_coverage_mismatch:missing={','.join(missing)};extra={','.join(extra)}")
    elif checked != set(payload["scenario_ids"]):
        raise ValueError("oracle_coverage_mismatch:" + ",".join(sorted(set(payload["scenario_ids"]) - checked)))
    if checks and passed != all(row["passed"] for row in checks):
        raise ValueError("oracle_inconsistent_verdict")


def validate_receipt(
    contract: dict, receipt: dict, *, scope: str, candidate_commit: str,
    scenario_ids: list[str] | None = None,
) -> None:
    """Validate bindings and contents, including when reusing persisted evidence.

    A valid negative receipt is still negative. Callers must check passed
    separately (in particular, a baseline measurement need not pass).
    """
    payload = _input(contract, scope, candidate_commit, scenario_ids)
    if (
        scope == "describe" or type(receipt.get("version")) is not int or receipt["version"] != 2
        or type(receipt.get("exit_code")) is not int or receipt["exit_code"] != 0
        or receipt.get("tamper_violations") or receipt.get("test_tampering_candidates")
        or receipt.get("infra_blocked")
        or (receipt.get("passed") and receipt.get("rejection_reason"))
        or receipt.get("oracle_cmd") != contract["oracle_cmd"]
        or receipt.get("oracle_version") != contract["oracle_version"]
        or any(receipt.get(k) != payload[k] for k in ("scope", "candidate_commit", "contract_digest", "oracle_digest"))
        or receipt.get("input_digest") != contracts.digest(payload)
    ):
        raise ValueError("oracle_receipt_binding_mismatch")
    cov_mode = contract.get("coverage_mode", "strict_v2")
    expected_recipes = (
        contract.get("stage_required_recipe_ids") or contract.get("required_recipe_ids")
        if scope == "stage"
        else contract.get("required_recipe_ids")
    )
    _validate_result(
        payload, receipt.get("passed"), receipt.get("checks"), receipt.get("metric_value"),
        coverage_mode=cov_mode,
        required_recipe_ids=expected_recipes,
    )
    # Also detect damaged persisted results when independent review is off.
    if receipt.get("result_digest") != contracts.digest([
        receipt["input_digest"], receipt["passed"], receipt.get("metric_value"), receipt["checks"],
    ]):
        raise ValueError("oracle_result_mismatch")


def final_bound(goal: dict, task: dict, attempt: dict, current: str) -> bool:
    """Check the persisted links in addition to validate_receipt's Oracle checks."""
    final = goal.get("final")
    receipt = attempt.get("oracle_receipt")
    if not (
        goal["phase"] == task["status"] == attempt["status"] == "verified"
        and task["kind"] == "final" and attempt.get("rejection_reason") is None
        and current and current == task["description"] == attempt["base_commit"] == attempt["candidate_commit"]
        and isinstance(final, dict) and final.get("attempt_id") == attempt["attempt_id"]
        and isinstance(receipt, dict) and receipt.get("passed") is True
        and receipt.get("scope") == "final" and isinstance(final.get("receipt"), dict)
    ):
        return False
    try:
        # Plain dict equality treats True as 1, even in nested checks.
        return contracts.digest(final["receipt"]) == contracts.digest(receipt)
    except (TypeError, ValueError):
        return False


def run_oracle(
    *,
    worktree: Path,
    oracle_cmd: str,
    oracle_version: str = "1",
    protected_paths: list[str] | None = None,
    protected_hashes: dict[str, str] | None = None,
    holdout_dir: str | Path | None = None,
    holdout_hashes: dict[str, str] | None = None,
    base_commit: str | None = None,
    timeout_sec: int = 300,
    check_test_tampering: bool = True,
    contract: dict | None = None,
    scope: str = "stage",
    scenario_ids: list[str] | None = None,
    candidate_commit: str | None = None,
    strict_checks: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> OracleReceipt:
    """Run a protected verification command. Only its structured file is authoritative."""
    t0 = time.monotonic()
    wt = Path(worktree).resolve()
    context: dict[str, Any] = {"oracle_cmd": oracle_cmd, "oracle_version": oracle_version}
    payload: dict = {}

    def reject(
        code: int, reason: str, *, violations=None, candidates=None, infra_blocked: bool = False
    ) -> OracleReceipt:
        return OracleReceipt(
            passed=False, exit_code=code, metric_value=None, duration_ms=int((time.monotonic() - t0) * 1000),
            rejection_reason=reason, tamper_violations=violations or [],
            test_tampering_candidates=candidates or [], infra_blocked=infra_blocked, **context,
        )

    cov_mode = "strict_v2"
    if contract is not None:
        try:
            cov_mode = contract.get("coverage_mode", "strict_v2")
            head = contracts.resolve_base(wt, "HEAD")
            if candidate_commit is not None and candidate_commit != head:
                raise ValueError("oracle_candidate_mismatch")
            payload = _input(contract, scope, head, scenario_ids)
            if scope == "describe":
                raise ValueError("oracle_describe_cannot_verify")
            if contract["oracle_cmd"] != oracle_cmd or contract["oracle_version"] != oracle_version:
                raise ValueError("oracle_criteria_mismatch")
            if bool(contract["holdout_enabled"]) != bool(holdout_dir):
                raise ValueError("oracle_holdout_mismatch")
            contracts.require_descendant(wt, contract["base_sha"], head)
            base_commit = base_commit or contract["base_sha"]
            protected_paths = contract["protected_paths"]
            protected_hashes = contract["protected_hashes"]
            holdout_hashes = contract["holdout_hashes"]
            context.update(
                version=2, scope=scope, candidate_commit=head, oracle_digest=contract["oracle_digest"],
                contract_digest=contract["contract_digest"], input_digest=contracts.digest(payload),
                coverage_mode=cov_mode,
            )
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            return reject(99, str(exc))

    if base_commit:
        dirty_ok, dirty = _git_dirty_files(wt)
        if not dirty_ok or dirty:
            return reject(95, "dirty_worktree_forbidden" if dirty_ok else "git_status_unreadable", violations=dirty[:20])
    diff_ok, changed = _git_changed_files(wt, base_commit)
    if not diff_ok:
        return reject(96, "git_diff_unreadable", violations=changed)
    allow_kapi_edits = bool((contract or {}).get("allow_kapi_source_edits"))
    if allow_kapi_edits:
        repo_hint = ((contract or {}).get("policy") or {}).get("repo_root")
        try:
            if repo_hint:
                contracts.assert_external_kapi_install(Path(repo_hint))
            contracts.assert_external_kapi_install(wt)
        except ValueError as exc:
            return reject(98, "oracle_tampering", violations=[str(exc)])
    violations = verify_protected_hashes(
        wt,
        protected_hashes or {},
        protected_paths=protected_paths,
        changed_files=changed,
        allow_kapi_source_edits=allow_kapi_edits,
    )
    if violations:
        return reject(98, "oracle_tampering", violations=violations)
    if contract is not None:
        try:
            contracts.check_paths(contract, changed)
            # A no-change verification has an empty per-attempt diff. Recheck
            # the delivered tree against the original authorization as well.
            if base_commit != contract["base_sha"]:
                ok, cumulative = _git_changed_files(wt, contract["base_sha"])
                if not ok:
                    return reject(96, "git_diff_unreadable", violations=cumulative)
                contracts.check_paths(contract, cumulative)
        except ValueError as exc:
            return reject(98, "oracle_tampering", violations=[str(exc)])

    if check_test_tampering and base_commit:
        try:
            suspicious = _test_tampering.detect_candidates(wt, base_commit, "HEAD")
        except _test_tampering.RangeUnreadableError as exc:
            return reject(96, f"test_tampering_range_unreadable:{exc}")
        candidates = [dict(c) if isinstance(c, dict) else {"detail": str(c)} for c in suspicious]
        if candidates:
            return reject(97, "test_tampering_detected", candidates=candidates)

    holdout = Path(holdout_dir).resolve() if holdout_dir else None
    if holdout:
        if not holdout.is_dir():
            return reject(94, f"holdout_dir_missing:{holdout}")
        if holdout.is_relative_to(wt):
            return reject(94, "holdout_dir_inside_worktree_forbidden")
        if wt.is_relative_to(holdout):
            return reject(94, "holdout_dir_contains_worktree_forbidden")
        try:
            pre_holdout = snapshot_holdout_hashes(holdout)
        except (ValueError, OSError) as exc:
            return reject(98, "holdout_dir_tampered_pre_run", violations=[str(exc)])
        if holdout_hashes is not None and pre_holdout != holdout_hashes:
            return reject(98, "holdout_dir_tampered_pre_run", violations=["holdout_dir_baseline_mismatch"])

    with tempfile.TemporaryDirectory(prefix="kapi-oracle-") as tmpdir:
        root = Path(tmpdir).resolve()
        env = _oracle_env(root, wt, holdout, contract, payload)
        try:
            proc = runner(
                oracle_cmd, shell=True, cwd=str(wt), env=env, capture_output=True,
                text=True, timeout=timeout_sec, check=False,
            )
        except subprocess.TimeoutExpired:
            return reject(124, "oracle_timeout")
        except (OSError, UnicodeError):
            return reject(99, "oracle_execution_error")

        context.update(
            stdout_tail=_redact(proc.stdout or "")[-2000:],
            stderr_tail=_redact(proc.stderr or "")[-2000:],
        )
        post = verify_protected_hashes(wt, protected_hashes or {}, protected_paths=protected_paths)
        if holdout:
            try:
                if snapshot_holdout_hashes(holdout) != pre_holdout:
                    post.append("holdout_dir_tampered_during_oracle")
            except (ValueError, OSError) as exc:
                post.append(str(exc))
        if contract is not None:
            try:
                if (contracts.resolve_base(wt, "HEAD") != head or _git_dirty_files(wt) != (True, [])
                        or json.loads(Path(env["KAPI_ORACLE_INPUT"]).read_text()) != payload):
                    post.append("oracle_input_or_checkout_changed")
            except (OSError, ValueError, subprocess.SubprocessError):
                post.append("oracle_input_or_checkout_unreadable")
        if post:
            return reject(98, "oracle_tampering_post_run", violations=post)
        if proc.returncode:
            return reject(proc.returncode, f"oracle_failed:exit={proc.returncode}")

        try:
            data = _receipt_json(Path(env["KAPI_ORACLE_OUT"]))
            passed = data.get("passed")
            if not isinstance(passed, bool):
                raise ValueError("oracle_passed_invalid")
            metric = _metric(data.get("metric"), strict=contract is not None)
            if contract is not None:
                if type(data.get("version")) is not int or data["version"] != 2:
                    raise ValueError("oracle_v2_required")
                if cov_mode == "command_gate" and data.get("infra_blocked") is True:
                    return reject(
                        93,
                        str(data.get("rejection_reason") or "infra_blocked"),
                        infra_blocked=True,
                    )
                checks = _read_checks(root, data.get("checks"))
                expected_recipes = (
                    contract.get("stage_required_recipe_ids") or contract.get("required_recipe_ids")
                    if scope == "stage"
                    else contract.get("required_recipe_ids")
                )
                _validate_result(
                    payload, passed, checks, metric,
                    coverage_mode=cov_mode,
                    required_recipe_ids=expected_recipes,
                )
                context["checks"] = checks
                context["result_digest"] = contracts.digest([context["input_digest"], passed, metric, checks])
            elif "checks" in data and data["checks"] is not None:
                try:
                    raw_checks = data["checks"]
                    norm_checks: list[dict[str, Any]] = []
                    seen_cids: set[str] = set()
                    if isinstance(raw_checks, dict):
                        for ck, cv in sorted(raw_checks.items()):
                            if not isinstance(ck, str) or not ck.strip() or type(cv) is not bool:
                                raise ValueError("oracle_invalid_check")
                            cid_s = ck.strip()
                            if cid_s in seen_cids:
                                raise ValueError("oracle_duplicate_check")
                            seen_cids.add(cid_s)
                            norm_checks.append({"id": cid_s, "passed": cv})
                    elif isinstance(raw_checks, list):
                        for row in raw_checks:
                            if (
                                not isinstance(row, dict)
                                or not isinstance(row.get("id"), str)
                                or not row["id"].strip()
                                or type(row.get("passed")) is not bool
                            ):
                                raise ValueError("oracle_invalid_check")
                            cid_s = row["id"].strip()
                            if cid_s in seen_cids:
                                raise ValueError("oracle_duplicate_check")
                            seen_cids.add(cid_s)
                            norm_checks.append({"id": cid_s, "passed": row["passed"]})
                    else:
                        raise ValueError("oracle_invalid_check")
                    if norm_checks and passed != all(c["passed"] for c in norm_checks):
                        raise ValueError("oracle_inconsistent_verdict")
                    context["checks"] = sorted(norm_checks, key=lambda c: str(c["id"]))
                except ValueError:
                    if strict_checks:
                        raise
        except (UnicodeError, OSError, RecursionError):
            return reject(99, "oracle_unreadable_evidence")
        except ValueError as exc:
            return reject(99, str(exc))

    return OracleReceipt(
        passed=passed, exit_code=0, metric_value=metric, duration_ms=int((time.monotonic() - t0) * 1000),
        rejection_reason=None if passed else "oracle_reported_failed", **context,
    )


def verify_scout_claims(claims: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic verification of Scout claim-level evidence schema (Scout D7)."""
    required = ("id", "statement", "source_url", "source_excerpt", "evidence_strength", "challenge_status")
    valid_strength = {"strong", "moderate", "weak"}
    valid_status = {"unchallenged", "challenged", "upheld", "partially-upheld", "refuted"}

    errors: list[str] = []
    upheld_count = 0
    strict_upheld_count = 0
    for idx, c in enumerate(claims):
        if not isinstance(c, dict):
            errors.append(f"claim[{idx}]: not a dict")
            continue
        raw_cid = c.get("id")
        cid = raw_cid.encode("utf-8", errors="replace").decode("utf-8") if isinstance(raw_cid, str) else "?"
        for key in required:
            val = c.get(key)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"claim[{idx}] ({cid}): missing or non-string {key}")
        strength = c.get("evidence_strength")
        if not isinstance(strength, str) or strength not in valid_strength:
            safe_s = strength.encode("utf-8", errors="replace").decode("utf-8") if isinstance(strength, str) else repr(strength)
            errors.append(f"claim[{idx}]: invalid evidence_strength={safe_s!r}")
        status = c.get("challenge_status")
        if not isinstance(status, str) or status not in valid_status:
            safe_st = status.encode("utf-8", errors="replace").decode("utf-8") if isinstance(status, str) else repr(status)
            errors.append(f"claim[{idx}]: invalid challenge_status={safe_st!r}")
        if isinstance(status, str) and status in ("upheld", "partially-upheld"):
            upheld_count += 1
        if isinstance(status, str) and status == "upheld":
            strict_upheld_count += 1

    return {
        "ok": len(errors) == 0,
        "total_claims": len(claims),
        "upheld_claims": upheld_count,
        "strict_upheld_claims": strict_upheld_count,
        "errors": errors,
    }
