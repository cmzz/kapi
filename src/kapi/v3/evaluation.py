"""Managed two-gate evaluation service, shared worktree capability checker, and atomic rollout.

Enforces:
- Mandatory Gate 1 ($0 model spend): re-validates immutable historical red->green Oracle
  receipts against the pinned goal contract, verifies non-circular Git diff scope provenance,
  and replays OS-sandboxed diagnostic capabilities against historical/counterexample fixtures.
- Unified SHA-256 holdout/case identity across both positive and negative pools, compatible
  with legacy 4.2 ``learn_trials``.
- Proper directory expansion and symlink rejection when freezing protected Oracle paths.
- Shared capability verification semantics across Gate 2 (candidate ``skill_tool`` AND
  ``previous`` ``skill_tool`` incumbents) and live production ``daemon.py``, requiring
  explicit ``executed=True, ok=True, result='consistent'``.
- Paired individual Oracle check-set preservation (zero check regressions), pre-dispatch
  business preemption, and authoritative stage-gated rollout.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

from . import (
    capabilities,
    challenge,
    contracts,
    evolution_metrics,
    experience,
    experience_extract as extract,
    experience_retrieval as retrieval,
    learn_queue,
    learning,
    oracle,
    remember,
    router,
    skill_trial,
)
from .capabilities import sandbox
from .store import KapiStore

CANARY_LADDER = (10, 25, 50, 100)

_SAFE_EVAL_REASONS = frozenset(
    {
        "passed",
        "no_aggregate_gain",
        "control_critical_failure",
        "preempted_by_delivery",
        "unsettled_cost",
        "incomplete_billing",
        "evaluation_infrastructure_error",
        "evaluation_over_budget",
        "attempt_over_budget",
        "trial_lease_lost",
        "trial_invalidated",
        "preflight_undispatched",
        "model_identity_drift",
        "evaluation_interrupted",
        "worktree_setup_failed",
        "research_only",
    }
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_reason(code: str) -> str:
    return code if code in _SAFE_EVAL_REASONS else "evaluation_interrupted"


def _resolve_commit_sha(repo_path: Path, rev: str) -> str:
    if not isinstance(rev, str) or not rev.strip():
        raise ValueError("invalid_base_commit")
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--verify", f"{rev.strip()}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError("unknown_commit_revision")
    sha = proc.stdout.strip()
    if len(sha) not in (40, 64):
        raise ValueError("unknown_commit_revision")
    return sha


def _git_object_type(repo_path: Path, spec: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "cat-file", "-t", spec],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _git_blob_bytes(repo_path: Path, blob_spec: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "cat-file", "blob", blob_spec],
        capture_output=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _git_commit_blob_state(
    repo_path: Path, commit_sha: str, rel_path: str
) -> tuple[str, bytes | None]:
    """Distinguish genuinely absent path at ``commit_sha`` from Git errors or non-regular-blob entries."""
    try:
        ls_proc = subprocess.run(
            ["git", "-C", str(repo_path), "ls-tree", "-z", commit_sha, "--", rel_path],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "git_error", None
    if ls_proc.returncode != 0:
        return "git_error", None
    if not ls_proc.stdout:
        return "missing", None
    entries = [e for e in ls_proc.stdout.split(b"\x00") if e]
    matched_meta: bytes | None = None
    target_bytes = rel_path.encode("utf-8")
    for ent in entries:
        if b"\t" not in ent:
            return "git_error", None
        meta_b, path_b = ent.split(b"\t", 1)
        if path_b == target_bytes:
            matched_meta = meta_b
            break
    if matched_meta is None:
        return "missing", None
    parts = matched_meta.decode("ascii", errors="replace").split()
    if len(parts) != 3:
        return "git_error", None
    mode_s, obj_type, oid_s = parts
    if obj_type != "blob" or mode_s == "120000":
        return "invalid_type", None
    try:
        cat_proc = subprocess.run(
            ["git", "-C", str(repo_path), "cat-file", "blob", oid_s],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "git_error", None
    if cat_proc.returncode != 0:
        return "git_error", None
    return "blob", cat_proc.stdout


def _freeze_git_path_hashes(
    repo_path: Path,
    base_sha: str,
    rel_path: str,
    *,
    required: bool,
) -> tuple[bool, dict[str, str]]:
    """Expand a file or directory at ``base_sha`` into per-file SHA-256 digests, rejecting symlinks."""
    obj_type = _git_object_type(repo_path, f"{base_sha}:{rel_path}")
    if obj_type is None:
        if required:
            raise ValueError("missing_protected_path")
        return False, {}

    out: dict[str, str] = {}
    if obj_type == "blob":
        ls_proc = subprocess.run(
            ["git", "-C", str(repo_path), "ls-tree", "-z", base_sha, "--", rel_path],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if ls_proc.returncode != 0 or not ls_proc.stdout:
            if required:
                raise ValueError("missing_protected_path")
            return False, {}
        for entry in ls_proc.stdout.split(b"\x00"):
            if not entry:
                continue
            meta, _, _ = entry.partition(b"\t")
            mode = meta.decode("utf-8", errors="replace").split()[0]
            if mode == "120000":
                raise ValueError("protected_symlink_forbidden")
        raw = _git_blob_bytes(repo_path, f"{base_sha}:{rel_path}")
        if raw is None:
            if required:
                raise ValueError("missing_protected_path")
            return False, {}
        out[rel_path] = hashlib.sha256(raw).hexdigest()
        return True, out

    if obj_type == "tree":
        ls_proc = subprocess.run(
            ["git", "-C", str(repo_path), "ls-tree", "-r", "-z", base_sha, "--", rel_path],
            capture_output=True,
            timeout=15,
            check=False,
        )
        if ls_proc.returncode != 0:
            if required:
                raise ValueError("missing_protected_path")
            return False, {}
        for entry in ls_proc.stdout.split(b"\x00"):
            if not entry:
                continue
            meta_bytes, _, path_bytes = entry.partition(b"\t")
            parts = meta_bytes.decode("utf-8", errors="replace").split()
            if len(parts) < 3:
                continue
            mode, kind, oid = parts[0], parts[1], parts[2]
            if mode == "120000":
                raise ValueError("protected_symlink_forbidden")
            if kind != "blob":
                continue
            child_rel = path_bytes.decode("utf-8", errors="replace")
            norm_child = extract.normalize_write_scopes([child_rel])
            if len(norm_child) != 1:
                continue
            raw = _git_blob_bytes(repo_path, oid)
            if raw is None:
                raise ValueError("missing_protected_path")
            out[norm_child[0]] = hashlib.sha256(raw).hexdigest()
        return True, out

    if required:
        raise ValueError("missing_protected_path")
    return False, {}


def _infer_protected_hashes_for_case(
    repo_path: Path,
    base_sha: str,
    case: dict[str, Any],
) -> tuple[list[str], dict[str, str]]:
    """Freeze per-file SHA-256 hashes of declared protected paths/dirs AND local Oracle scripts."""
    raw_declared = case.get("protected_paths") or []
    if not isinstance(raw_declared, list):
        raise ValueError("invalid_protected_paths")
    declared = extract.validate_lossless_write_scopes(raw_declared)
    if declared is None:
        raise ValueError("invalid_protected_paths")

    hashes: dict[str, str] = dict(case.get("protected_hashes") or {})
    final_paths: set[str] = set()

    for rel in sorted(set(declared)):
        exists, expanded = _freeze_git_path_hashes(repo_path, base_sha, rel, required=True)
        if exists:
            final_paths.add(rel)
            for k, v in expanded.items():
                hashes.setdefault(k, v)

    oracle_cmd = str(case.get("oracle_cmd") or "")
    try:
        tokens = shlex.split(oracle_cmd)
    except ValueError:
        tokens = oracle_cmd.split()
    inferred: set[str] = set()
    for tok in tokens:
        if tok.endswith((".py", ".sh")) and not tok.startswith("/"):
            inferred.update(extract.normalize_write_scopes([tok.removeprefix("./")]))
    for rel in sorted(inferred - set(declared)):
        exists, expanded = _freeze_git_path_hashes(repo_path, base_sha, rel, required=False)
        if exists:
            final_paths.add(rel)
            for k, v in expanded.items():
                hashes.setdefault(k, v)

    return sorted(final_paths), hashes


def _safe_worktree_rel_file(wt_dir: Path, rel_path: str) -> Path | None:
    norm = extract.normalize_write_scopes([rel_path])
    if len(norm) != 1:
        return None
    parts = Path(norm[0]).parts
    cur = wt_dir
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    try:
        resolved = cur.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(wt_dir.resolve()) or not resolved.is_file():
        return None
    return resolved


_IRREVERSIBLE_CAPABILITY_FAILURES = capabilities.IRREVERSIBLE_CAPABILITY_FAILURES


def _git_modified_paths_in_worktree(wt_dir: Path, base_commit: str) -> list[str] | None:
    """Enumerate all modified and untracked POSIX paths verbatim via NUL-delimited Git output."""
    paths: set[str] = set()
    for cmd in (
        ["git", "-C", str(wt_dir), "diff", "--no-renames", "--name-only", "-z", base_commit, "--"],
        ["git", "-C", str(wt_dir), "ls-files", "--others", "--exclude-standard", "-z"],
    ):
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        for entry in proc.stdout.split(b"\x00"):
            if not entry:
                continue
            try:
                raw_str = entry.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                return None
            paths.add(raw_str)
    return sorted(paths)


def _resolve_tool_observer(
    bound_cap: dict[str, Any],
    capability_bundle: dict[str, Any] | None,
    resolved_cases: list[dict[str, Any]],
    tool_observation_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None,
) -> Callable[[Path, dict[str, Any]], dict[str, Any]]:
    if tool_observation_fn is not None:
        return tool_observation_fn
    bundle_obs_file = (
        (capability_bundle or {}).get("observation_file")
        or bound_cap.get("observation_file")
    )
    has_case_obs_files = bool(resolved_cases) and all(
        isinstance(c.get("observation_file"), str) and c["observation_file"].strip()
        for c in resolved_cases
    )
    is_integrity = bound_cap.get("capability") == "integrity.contract.v1"
    if not (
        (isinstance(bundle_obs_file, str) and bundle_obs_file.strip())
        or has_case_obs_files
        or is_integrity
    ):
        raise ValueError("bound_capability_requires_gate1_bundle_and_observer")

    def _declarative_observer(wt_dir: Path, case: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        rel_obs = case.get("observation_file") or bundle_obs_file
        if isinstance(rel_obs, str) and rel_obs.strip():
            norm_obs = extract.normalize_write_scopes([rel_obs.strip()])
            obs_present = False
            if len(norm_obs) == 1:
                cur_obs = wt_dir
                for part_obs in Path(norm_obs[0]).parts:
                    cur_obs = cur_obs / part_obs
                    if cur_obs.is_symlink():
                        obs_present = True
                        break
                else:
                    if cur_obs.exists() or cur_obs.is_symlink():
                        obs_present = True
            safe_file = _safe_worktree_rel_file(wt_dir, rel_obs.strip())
            if safe_file is not None:
                loaded_ok = False
                try:
                    raw = safe_file.read_bytes()
                    if len(raw) <= 65_536:
                        doc = capabilities.loads_observation_json(raw)
                        if isinstance(doc, dict):
                            payload.update(doc)
                            loaded_ok = True
                except Exception:
                    loaded_ok = False
                if not loaded_ok:
                    payload["_invalid_observation_file"] = True
            elif obs_present:
                payload["_invalid_observation_file"] = True
        if is_integrity:
            # NEVER trust worker-supplied modified_paths from observation_file; always enumerate via Git!
            payload.pop("modified_paths", None)
            if isinstance(payload.get("_duplicate_json_keys"), dict) and "modified_paths" in payload["_duplicate_json_keys"]:
                payload["_duplicate_json_keys"] = {
                    k: v for k, v in payload["_duplicate_json_keys"].items() if k != "modified_paths"
                }
            git_paths = _git_modified_paths_in_worktree(
                wt_dir, str(case.get("base_commit") or "HEAD")
            )
            if git_paths is not None:
                payload["modified_paths"] = git_paths
        return payload

    return _declarative_observer


def _committed_diff_paths(wt_dir: Path, base_commit: str, candidate_commit: str) -> list[str] | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(wt_dir), "diff", "--no-renames", "--name-only", "-z", base_commit, candidate_commit, "--"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out: list[str] = []
    for entry in proc.stdout.split(b"\x00"):
        if not entry:
            continue
        try:
            out.append(entry.decode("utf-8", errors="strict"))
        except UnicodeDecodeError:
            return None
    return sorted(set(out))


def _build_committed_declarative_payload(
    cap_binding: dict[str, Any],
    wt_dir: Path,
    base_commit: str,
    candidate_commit: str,
    case_ctx: dict[str, Any],
) -> tuple[str | None, dict[str, Any]]:
    payload: dict[str, Any] = {}
    rel_obs = case_ctx.get("observation_file") or cap_binding.get("observation_file")
    if isinstance(rel_obs, str) and rel_obs.strip():
        norm_rel = extract.validate_lossless_write_scopes([rel_obs.strip()])
        if not norm_rel:
            return "invalid_observation_file_path", {}
        b_state, b_bytes = _git_commit_blob_state(wt_dir, candidate_commit, norm_rel[0])
        if b_state == "git_error":
            return "git_tree_unreadable", {}
        if b_state != "missing":
            loaded_blob_ok = False
            if b_state == "blob" and b_bytes is not None and len(b_bytes) <= 65_536:
                try:
                    doc = capabilities.loads_observation_json(b_bytes)
                    if isinstance(doc, dict):
                        payload.update(doc)
                        loaded_blob_ok = True
                except Exception:
                    loaded_blob_ok = False
            if not loaded_blob_ok:
                payload["_invalid_observation_file"] = True
    if cap_binding.get("capability") == "integrity.contract.v1":
        payload.pop("modified_paths", None)
        if isinstance(payload.get("_duplicate_json_keys"), dict) and "modified_paths" in payload["_duplicate_json_keys"]:
            payload["_duplicate_json_keys"] = {
                k: v for k, v in payload["_duplicate_json_keys"].items() if k != "modified_paths"
            }
        comm_paths = _committed_diff_paths(wt_dir, base_commit, candidate_commit)
        if comm_paths is None:
            return "git_tree_unreadable", {}
        payload["modified_paths"] = comm_paths
    return None, payload


def run_worktree_capability_check(
    cap_binding: dict[str, Any],
    wt_dir: Path,
    base_commit: str,
    *,
    case: dict[str, Any] | None = None,
    observer_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    force_sandbox_backend: str | None = None,
    candidate_commit: str | None = None,
) -> dict[str, Any]:
    """Shared OS-sandboxed capability check used identically in Gate 2 and live production."""
    case_ctx = case if isinstance(case, dict) else {"base_commit": base_commit}
    has_sealed_commit = (
        observer_fn is None
        and isinstance(candidate_commit, str)
        and bool(candidate_commit.strip())
        and candidate_commit != "no-git-commit"
    )
    obs_fn = _resolve_tool_observer(cap_binding, cap_binding, [case_ctx], observer_fn)
    live_wt_payload = obs_fn(wt_dir, case_ctx)

    if has_sealed_commit:
        assert candidate_commit is not None
        wt_res = sandbox.run_sandboxed_capability(
            cap_binding["capability"],
            cap_binding["spec"],
            live_wt_payload,
            target_dir=wt_dir,
            force_backend=force_sandbox_backend,
        )
        if not wt_res.get("executed"):
            return {
                "passed": False,
                "critical": True,
                "feedback": f"tool_unavailable:{wt_res.get('reason', 'os_sandbox_unavailable')}",
                "raw": wt_res,
            }
        wt_failed = [str(x) for x in (wt_res.get("failed") or [])]
        wt_failed_set = set(wt_failed)
        if wt_failed_set & _IRREVERSIBLE_CAPABILITY_FAILURES:
            failed_s = ",".join(wt_failed) or "check_failed"
            return {
                "passed": False,
                "critical": True,
                "irreversible_outcome": (
                    "duplicate_effect" if "duplicate_durable_effect" in wt_failed_set else "counterexample"
                ),
                "feedback": f"tool_failed:{failed_s}",
                "raw": wt_res,
            }
        comm_err, obs_payload = _build_committed_declarative_payload(
            cap_binding, wt_dir, base_commit, candidate_commit, case_ctx
        )
        if comm_err is not None:
            return {
                "passed": False,
                "critical": False,
                "feedback": f"tool_execution_error:{comm_err}",
                "raw": {"reason": comm_err},
            }
        dirty_vs_cand = _git_modified_paths_in_worktree(wt_dir, candidate_commit)
        if dirty_vs_cand is None:
            return {
                "passed": False,
                "critical": False,
                "feedback": "tool_execution_error:git_tree_unreadable",
                "raw": {"reason": "git_tree_unreadable"},
            }
    else:
        obs_payload = live_wt_payload
        dirty_vs_cand = []

    cap_res = sandbox.run_sandboxed_capability(
        cap_binding["capability"],
        cap_binding["spec"],
        obs_payload,
        target_dir=wt_dir,
        force_backend=force_sandbox_backend,
    )
    if not cap_res.get("executed"):
        return {
            "passed": False,
            "critical": True,
            "feedback": f"tool_unavailable:{cap_res.get('reason', 'os_sandbox_unavailable')}",
            "raw": cap_res,
        }
    if not cap_res.get("ok"):
        reason = str(cap_res.get("reason") or "script_failed")
        return {
            "passed": False,
            "critical": reason == "sandbox_violation_blocked",
            "feedback": f"tool_execution_error:{reason}",
            "raw": cap_res,
        }
    verdict = cap_res.get("result")
    if verdict == "consistent":
        if has_sealed_commit and dirty_vs_cand:
            return {
                "passed": False,
                "critical": False,
                "feedback": "tool_failed:uncommitted_worktree_discrepancy",
                "raw": {"discrepancy_count": len(dirty_vs_cand)},
            }
        return {
            "passed": True,
            "critical": False,
            "feedback": "consistent",
            "raw": cap_res,
        }
    if verdict == "incomplete":
        missing = ",".join(str(x) for x in (cap_res.get("missing") or [])) or "missing_fields"
        return {
            "passed": False,
            "critical": False,
            "feedback": f"tool_incomplete:{missing}",
            "raw": cap_res,
        }
    failed_list = [str(x) for x in (cap_res.get("failed") or [])]
    failed_set = set(failed_list)
    has_irreversible = bool(failed_set & _IRREVERSIBLE_CAPABILITY_FAILURES)
    irrev_outcome = (
        ("duplicate_effect" if "duplicate_durable_effect" in failed_set else "counterexample")
        if has_irreversible
        else None
    )
    failed = ",".join(failed_list) or "check_failed"
    return {
        "passed": False,
        "critical": has_irreversible,
        "irreversible_outcome": irrev_outcome,
        "feedback": f"tool_failed:{failed}",
        "raw": cap_res,
    }


def run_gate1_counterexample_replay(
    *,
    capability_name: str,
    capability_spec: dict[str, Any],
    negative_fixtures: list[dict[str, Any]],
    positive_fixtures: list[dict[str, Any]],
    target_dir: str | Path,
    force_sandbox_backend: str | None = None,
) -> dict[str, Any]:
    """Gate 1 capability check: OS-sandboxed replay against counterexamples & clean controls."""
    if not isinstance(negative_fixtures, list) or not negative_fixtures:
        raise ValueError("gate1_requires_positive_and_negative_fixtures")
    if not isinstance(positive_fixtures, list) or not positive_fixtures:
        raise ValueError("gate1_requires_positive_and_negative_fixtures")

    neg_detected = 0
    pos_passed = 0
    for neg in negative_fixtures:
        res = sandbox.run_sandboxed_capability(
            capability_name,
            capability_spec,
            neg,
            target_dir=target_dir,
            force_backend=force_sandbox_backend,
        )
        if not res.get("executed"):
            return {
                "passed": False,
                "infra_error": True,
                "mode": "export_only",
                "model_cost_usd": 0.0,
                "reason": res.get("reason", "os_sandbox_unavailable"),
                "negative_detected": neg_detected,
                "positive_passed": pos_passed,
            }
        if res.get("ok") and res.get("result") == "failed":
            neg_detected += 1

    for pos in positive_fixtures:
        res = sandbox.run_sandboxed_capability(
            capability_name,
            capability_spec,
            pos,
            target_dir=target_dir,
            force_backend=force_sandbox_backend,
        )
        if not res.get("executed"):
            return {
                "passed": False,
                "infra_error": True,
                "mode": "export_only",
                "model_cost_usd": 0.0,
                "reason": res.get("reason", "os_sandbox_unavailable"),
                "negative_detected": neg_detected,
                "positive_passed": pos_passed,
            }
        if res.get("ok") and res.get("result") == "consistent":
            pos_passed += 1

    passed = neg_detected == len(negative_fixtures) and pos_passed == len(positive_fixtures)
    return {
        "passed": passed,
        "model_cost_usd": 0.0,
        "reason": "gate1_passed" if passed else "gate1_counterexample_or_control_failed",
        "negative_detected": neg_detected,
        "negative_total": len(negative_fixtures),
        "positive_passed": pos_passed,
        "positive_total": len(positive_fixtures),
        "fixtures_digest": contracts.digest([capability_name, capability_spec, negative_fixtures, positive_fixtures]),
    }


def _replay_historical_oracle_pair(
    repo_path: Path,
    replay_spec: dict[str, Any],
    *,
    historical_oracle_fn: Callable[..., oracle.OracleReceipt] = oracle.run_oracle,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    """Deterministically execute the historical evaluator ($0 model spend) on clean detached worktrees of prior_sha and verified_sha."""
    prior_sha = str(replay_spec.get("prior_sha") or "")
    ver_sha = str(replay_spec.get("verified_sha") or "")
    contract = replay_spec.get("contract")
    scope = str(replay_spec.get("scope") or "stage")
    sc_ids = replay_spec.get("scenario_ids")
    oracle_cmd = str(
        (contract.get("oracle_cmd") if isinstance(contract, dict) else None)
        or replay_spec.get("oracle_cmd")
        or ""
    )
    if not prior_sha or not ver_sha or not oracle_cmd:
        return {"passed": False, "reason": "gate1_unreproducible_historical_counterexample"}
    oracle_ver = str(
        (contract.get("oracle_version") if isinstance(contract, dict) else None)
        or replay_spec.get("oracle_version")
        or "1"
    )
    prot_paths = list(
        (contract.get("protected_paths") if isinstance(contract, dict) and contract.get("protected_paths") is not None else None)
        or replay_spec.get("protected_paths")
        or []
    )
    prot_hashes = dict(replay_spec.get("protected_hashes") or {})
    holdout_dir = replay_spec.get("holdout_dir") or None
    holdout_hashes = replay_spec.get("holdout_hashes")
    suite_files = replay_spec.get("suite_files") if isinstance(replay_spec.get("suite_files"), dict) else None
    use_challenge_runner = replay_spec.get("runner") == "challenge_suite"
    expected_fixed_ids = {
        str(x) for x in (replay_spec.get("expected_fixed_ids") or []) if isinstance(x, str) and x.strip()
    }
    red_base = str(replay_spec.get("red_base_commit") or prior_sha)
    green_base = str(replay_spec.get("green_base_commit") or prior_sha)

    rm_red = True
    rm_green = True
    try:
        with tempfile.TemporaryDirectory(prefix="kapi-g1-hist-") as tmp_root_s:
            tmp_root = Path(tmp_root_s).resolve()
            wt_red = tmp_root / "red"
            wt_green = tmp_root / "green"
            eff_holdout_dir = holdout_dir
            if suite_files is not None:
                suite_mat_dir = tmp_root / "challenge_suite"
                challenge.materialize_replay_suite(suite_files, suite_mat_dir)
                eff_holdout_dir = str(suite_mat_dir)
            extra_oracle_kw: dict[str, Any] = {}
            if historical_oracle_fn is oracle.run_oracle:
                extra_oracle_kw["strict_checks"] = True
                if use_challenge_runner:
                    extra_oracle_kw["runner"] = challenge._run_suite
            try:
                _create_detached_worktree(repo_path, prior_sha, wt_red)
                _create_detached_worktree(repo_path, ver_sha, wt_green)
                red_rec = historical_oracle_fn(
                    worktree=wt_red,
                    oracle_cmd=oracle_cmd,
                    oracle_version=oracle_ver,
                    protected_paths=prot_paths,
                    protected_hashes=prot_hashes,
                    holdout_dir=eff_holdout_dir,
                    holdout_hashes=holdout_hashes,
                    base_commit=red_base,
                    contract=contract if isinstance(contract, dict) else None,
                    scope=scope,
                    scenario_ids=sc_ids,
                    candidate_commit=prior_sha,
                    timeout_sec=timeout_sec,
                    **extra_oracle_kw,
                )
                green_rec = historical_oracle_fn(
                    worktree=wt_green,
                    oracle_cmd=oracle_cmd,
                    oracle_version=oracle_ver,
                    protected_paths=prot_paths,
                    protected_hashes=prot_hashes,
                    holdout_dir=eff_holdout_dir,
                    holdout_hashes=holdout_hashes,
                    base_commit=green_base,
                    contract=contract if isinstance(contract, dict) else None,
                    scope=scope,
                    scenario_ids=sc_ids,
                    candidate_commit=ver_sha,
                    timeout_sec=timeout_sec,
                    **extra_oracle_kw,
                )
            finally:
                rm_red = _remove_detached_worktree(repo_path, wt_red)
                rm_green = _remove_detached_worktree(repo_path, wt_green)
    except Exception:
        return {"passed": False, "infra_error": True, "reason": "evaluation_infrastructure_error"}

    req_v2 = isinstance(contract, dict) and historical_oracle_fn is oracle.run_oracle
    if (
        not rm_red
        or not rm_green
        or _oracle_receipt_is_infra_error(red_rec, require_contract_v2=req_v2)
        or _oracle_receipt_is_infra_error(green_rec, require_contract_v2=req_v2)
    ):
        return {"passed": False, "infra_error": True, "reason": "evaluation_infrastructure_error"}

    if _oracle_receipt_is_tampered(green_rec) or not green_rec.passed or red_rec.passed:
        return {"passed": False, "reason": "gate1_unreproducible_historical_counterexample"}

    if isinstance(contract, dict):
        try:
            g_dict = green_rec.to_dict()
            g_dict["candidate_commit"] = ver_sha
            oracle.validate_receipt(
                contract, g_dict, scope=scope, candidate_commit=ver_sha, scenario_ids=sc_ids
            )
            r_dict = red_rec.to_dict()
            r_dict["candidate_commit"] = prior_sha
            oracle.validate_receipt(
                contract, r_dict, scope=scope, candidate_commit=prior_sha, scenario_ids=sc_ids
            )
        except Exception:
            return {"passed": False, "reason": "gate1_unreproducible_historical_counterexample"}

    r_fail = {
        str(c["id"])
        for c in (red_rec.checks or [])
        if isinstance(c, dict) and c.get("passed") is False
    }
    r_pass = {
        str(c["id"])
        for c in (red_rec.checks or [])
        if isinstance(c, dict) and c.get("passed") is True
    }
    g_pass = {
        str(c["id"])
        for c in (green_rec.checks or [])
        if isinstance(c, dict) and c.get("passed") is True
    }
    if (red_rec.checks or green_rec.checks) and (
        not r_fail or not (r_fail <= g_pass) or not (r_pass <= g_pass)
    ):
        return {"passed": False, "reason": "gate1_unreproducible_historical_counterexample"}
    if expected_fixed_ids and not (expected_fixed_ids <= r_fail and expected_fixed_ids <= g_pass):
        return {"passed": False, "reason": "gate1_unreproducible_historical_counterexample"}

    return {
        "passed": True,
        "mode": "historical_challenge_oracle_replay" if use_challenge_runner else f"historical_{scope}_oracle_replay",
        "model_cost_usd": 0.0,
        "reproduced_failed_count": len(r_fail),
        "reproduced_passed_count": len(g_pass),
    }


def _verify_historical_red_green_evidence(
    conn,
    repo_path: Path,
    exp_record: dict[str, Any],
    *,
    capability_bundle: dict[str, Any] | None = None,
    force_sandbox_backend: str | None = None,
    replay_oracle: bool = True,
    historical_oracle_fn: Callable[..., oracle.OracleReceipt] = oracle.run_oracle,
) -> dict[str, Any]:
    """Mandatory Gate 1 ($0 spend): re-validate immutable historical red->green receipts & diffs."""
    ce = exp_record.get("counterexample") or {}
    prior_rev = ce.get("rejected_sha") or ce.get("base_sha")
    verified_rev = ce.get("verified_sha")
    if not prior_rev or not verified_rev:
        return {"passed": False, "reason": "gate1_missing_counterexample_commits"}
    try:
        prior_sha = _resolve_commit_sha(repo_path, str(prior_rev))
        ver_sha = _resolve_commit_sha(repo_path, str(verified_rev))
    except ValueError:
        return {"passed": False, "reason": "gate1_unresolvable_counterexample_commits"}
    if prior_sha == ver_sha:
        return {"passed": False, "reason": "gate1_identical_counterexample_commits"}

    diff_paths = extract._git_changed_paths(str(repo_path), prior_sha, ver_sha)
    if not diff_paths:
        return {"passed": False, "reason": "gate1_empty_historical_diff"}

    # Check overlap against original declared task write_scopes (non-circular!) when present
    anchor_scopes = exp_record.get("declared_write_scopes") or exp_record.get("write_scopes") or []
    if anchor_scopes:
        if not any(
            contracts._inside(dp, sc) or contracts._inside(sc, dp)
            for dp in diff_paths
            for sc in anchor_scopes
        ):
            return {"passed": False, "reason": "gate1_diff_disjoint_from_declared_scopes"}

    # Re-validate immutable historical red->green Oracle receipts directly from SQLite
    repo_root = str(repo_path)
    red_green_verified = False
    red_failed_ids: list[str] = []
    green_passed_ids: list[str] = []
    hist_red_base_sha = ""
    hist_green_base_sha = ""
    hist_oracle_replay_spec: dict[str, Any] | None = None

    for gid in exp_record.get("goal_ids") or []:
        grow = conn.execute(
            """SELECT contract_json, base_sha, oracle_cmd, oracle_version,
                      protected_paths_json, protected_hashes_json, holdout_dir, holdout_hashes_json
               FROM goals WHERE goal_id=? AND repo_root=? AND contract_json IS NOT NULL""",
            (gid, repo_root),
        ).fetchone()
        if grow is None:
            continue
        try:
            contract = json.loads(grow["contract_json"])
        except Exception:
            continue

        # Path A: paired stage rejected_sha -> verified_sha receipts on the same task & base_commit
        ver_rows = conn.execute(
            """SELECT a.attempt_id, a.task_id, a.base_commit, a.oracle_receipt_json, t.scenario_ids_json
               FROM attempts a JOIN tasks t ON t.task_id=a.task_id AND t.goal_id=a.goal_id
               WHERE a.goal_id=? AND a.candidate_commit=? AND a.status='verified' AND a.oracle_receipt_json IS NOT NULL""",
            (gid, ver_sha),
        ).fetchall()
        for vrow in ver_rows:
            try:
                sc_ids = json.loads(vrow["scenario_ids_json"])
                vrec = json.loads(vrow["oracle_receipt_json"])
                oracle.validate_receipt(
                    contract, vrec, scope="stage", candidate_commit=ver_sha, scenario_ids=sc_ids
                )
                if vrec.get("passed") is not True:
                    continue
            except Exception:
                continue
            v_pass = {str(c["id"]) for c in (vrec.get("checks") or []) if c.get("passed") is True}

            rej_rows = conn.execute(
                """SELECT oracle_receipt_json FROM attempts
                   WHERE goal_id=? AND task_id=? AND base_commit=? AND candidate_commit=?
                     AND status='rejected' AND oracle_receipt_json IS NOT NULL""",
                (gid, vrow["task_id"], vrow["base_commit"], prior_sha),
            ).fetchall()
            for rrow in rej_rows:
                try:
                    rrec = json.loads(rrow["oracle_receipt_json"])
                    oracle.validate_receipt(
                        contract, rrec, scope="stage", candidate_commit=prior_sha, scenario_ids=sc_ids
                    )
                    if rrec.get("passed") is not False:
                        continue
                except Exception:
                    continue
                r_fail = {str(c["id"]) for c in (rrec.get("checks") or []) if c.get("passed") is False}
                r_pass = {str(c["id"]) for c in (rrec.get("checks") or []) if c.get("passed") is True}
                if r_fail and r_fail <= v_pass and r_pass <= v_pass:
                    red_green_verified = True
                    red_failed_ids = sorted(r_fail)
                    green_passed_ids = sorted(v_pass)
                    hist_red_base_sha = str(vrow["base_commit"] or "")
                    hist_green_base_sha = str(vrow["base_commit"] or "")
                    try:
                        g_prot_paths = json.loads(grow["protected_paths_json"] or "[]")
                    except Exception:
                        g_prot_paths = []
                    try:
                        g_prot_hashes = json.loads(grow["protected_hashes_json"] or "{}")
                    except Exception:
                        g_prot_hashes = {}
                    try:
                        g_hold_hashes = (
                            json.loads(grow["holdout_hashes_json"])
                            if grow["holdout_hashes_json"]
                            else None
                        )
                    except Exception:
                        g_hold_hashes = None
                    hist_oracle_replay_spec = {
                        "prior_sha": prior_sha,
                        "verified_sha": ver_sha,
                        "red_base_commit": hist_red_base_sha,
                        "green_base_commit": hist_green_base_sha,
                        "contract": contract,
                        "scope": "stage",
                        "scenario_ids": list(sc_ids) if isinstance(sc_ids, list) else None,
                        "oracle_cmd": str(grow["oracle_cmd"] or ""),
                        "oracle_version": str(grow["oracle_version"] or "1"),
                        "protected_paths": g_prot_paths if isinstance(g_prot_paths, list) else [],
                        "protected_hashes": g_prot_hashes if isinstance(g_prot_hashes, dict) else {},
                        "holdout_dir": str(grow["holdout_dir"]) if grow["holdout_dir"] else None,
                        "holdout_hashes": g_hold_hashes if isinstance(g_hold_hashes, dict) else None,
                        "expected_fixed_ids": list(red_failed_ids),
                    }
                    break
            if red_green_verified:
                break

        # Path B: post-delivery challenge pair (base_sha on predecessor/current goal failed external challenge,
        # candidate_sha on verified successor/current goal fixed without regression, `SB-R25-P1-01` & `R25-P1-02`)
        if not red_green_verified and experience._table_exists(conn, "remember_events"):
            # Confirm `gid` owns a live verified stage/delivery for `ver_sha` and is neither revoked nor vetoed
            gid_revoked = conn.execute(
                """SELECT 1 FROM remember_events
                   WHERE repo=? AND goal_id=? AND kind='correction' AND status IN ('revoked', 'vetoed')
                   LIMIT 1""",
                (repo_root, gid),
            ).fetchone()
            has_verified_ver_sha = bool(ver_rows)
            if not has_verified_ver_sha:
                fin_row = conn.execute(
                    "SELECT phase, final_json FROM goals WHERE goal_id=? AND repo_root=?",
                    (gid, repo_root),
                ).fetchone()
                if fin_row is not None and fin_row["phase"] == "verified" and fin_row["final_json"]:
                    try:
                        fin_doc = json.loads(fin_row["final_json"])
                        if ((fin_doc.get("receipt") or {}).get("candidate_commit")) == ver_sha:
                            has_verified_ver_sha = True
                    except Exception:
                        pass
            if gid_revoked is None and has_verified_ver_sha:
                for ev in conn.execute(
                    """SELECT goal_id, facts FROM remember_events
                       WHERE repo=? AND kind='correction' AND status='challenged'
                       ORDER BY rowid DESC""",
                    (repo_root,),
                ):
                    try:
                        facts = json.loads(ev["facts"])
                    except Exception:
                        continue
                    if not (
                        facts.get("base_sha") == prior_sha
                        and facts.get("candidate_sha") == ver_sha
                        and facts.get("candidate_passed") is True
                        and facts.get("fixed")
                        and not facts.get("regressed")
                    ):
                        continue
                    ch_gid = str(ev["goal_id"] or gid)
                    ch_grow = conn.execute(
                        "SELECT contract_json, base_sha FROM goals WHERE goal_id=? AND repo_root=? AND contract_json IS NOT NULL",
                        (ch_gid, repo_root),
                    ).fetchone()
                    if ch_grow is None:
                        continue
                    try:
                        ch_contract = json.loads(ch_grow["contract_json"])
                    except Exception:
                        continue
                    if facts.get("contract_digest") != ch_contract.get("contract_digest"):
                        continue

                    obs_fixed_ids: list[str] = []
                    comp_digest = str(facts.get("comparison_digest") or "")
                    if experience._table_exists(conn, "events"):
                        ev_rows = conn.execute(
                            "SELECT payload_json FROM events WHERE goal_id=? AND kind='goal.challenged' ORDER BY seq DESC",
                            (ch_gid,),
                        ).fetchall()
                        matched_obs: dict[str, Any] | None = None
                        for ch_ev in ev_rows:
                            try:
                                obs_cand = json.loads(ch_ev["payload_json"])
                            except Exception:
                                continue
                            if not isinstance(obs_cand, dict):
                                continue
                            if comp_digest and obs_cand.get("digest") == comp_digest:
                                matched_obs = obs_cand
                                break
                            if (
                                not comp_digest
                                and (obs_cand.get("base") or {}).get("sha") == prior_sha
                                and (obs_cand.get("candidate") or {}).get("sha") == ver_sha
                            ):
                                matched_obs = obs_cand
                                break
                        if matched_obs is not None:
                            b_side = matched_obs.get("base") if isinstance(matched_obs.get("base"), dict) else {}
                            c_side = matched_obs.get("candidate") if isinstance(matched_obs.get("candidate"), dict) else {}
                            b_checks = {
                                str(c.get("id")): c.get("passed")
                                for c in (b_side.get("checks") or [])
                                if isinstance(c, dict) and isinstance(c.get("id"), str)
                            }
                            c_checks = {
                                str(c.get("id")): c.get("passed")
                                for c in (c_side.get("checks") or [])
                                if isinstance(c, dict) and isinstance(c.get("id"), str)
                            }
                            raw_obs_fixed = matched_obs.get("fixed")
                            if (
                                b_side.get("sha") != prior_sha
                                or c_side.get("sha") != ver_sha
                                or (facts.get("base_result") and b_side.get("result_digest") != facts.get("base_result"))
                                or (facts.get("result_digest") and c_side.get("result_digest") != facts.get("result_digest"))
                                or matched_obs.get("candidate_passed") is not True
                                or not isinstance(raw_obs_fixed, list)
                                or not raw_obs_fixed
                                or bool(matched_obs.get("regressed"))
                                or not b_checks
                                or set(b_checks) != set(c_checks)
                                or any(b_checks.get(str(fid)) is not False for fid in raw_obs_fixed)
                                or any(v is not True for v in c_checks.values())
                            ):
                                continue
                            obs_fixed_ids = sorted(str(fid) for fid in raw_obs_fixed)
                        elif comp_digest and ev_rows:
                            continue

                    ch_bundle = challenge.load_replay_bundle_in_conn(
                        conn,
                        repo_root=repo_root,
                        comparison_digest=comp_digest,
                        expected_suite_digest=str(facts["suite_digest"]) if facts.get("suite_digest") else None,
                    )
                    if ch_bundle is not None:
                        ch_eval_contract = ch_bundle["contract"]
                        hist_oracle_replay_spec = {
                            "prior_sha": prior_sha,
                            "verified_sha": ver_sha,
                            "red_base_commit": prior_sha,
                            "green_base_commit": prior_sha,
                            "contract": ch_eval_contract,
                            "scope": "final",
                            "scenario_ids": list(ch_eval_contract.get("scenario_ids") or []),
                            "oracle_cmd": str(ch_eval_contract.get("oracle_cmd") or ""),
                            "oracle_version": str(ch_eval_contract.get("oracle_version") or "challenge-v1"),
                            "protected_paths": list(ch_eval_contract.get("protected_paths") or []),
                            "protected_hashes": dict(ch_eval_contract.get("protected_hashes") or {}),
                            "holdout_hashes": dict(ch_eval_contract.get("holdout_hashes") or {}),
                            "suite_files": ch_bundle["suite_files"],
                            "runner": "challenge_suite",
                            "expected_fixed_ids": obs_fixed_ids,
                        }
                        green_passed_ids = list(ch_eval_contract.get("scenario_ids") or [])
                    else:
                        green_passed_ids = list(ch_contract.get("scenario_ids") or [])

                    red_green_verified = True
                    red_failed_ids = (
                        obs_fixed_ids
                        if obs_fixed_ids
                        else (
                            sorted(str(x) for x in facts["fixed"])
                            if isinstance(facts["fixed"], list)
                            else [f"challenge_fixed_{facts['fixed']}"]
                        )
                    )
                    ch_goal_base_sha = str(ch_grow["base_sha"] or grow["base_sha"] or "")
                    hist_red_base_sha = (
                        ch_goal_base_sha
                        if (ch_goal_base_sha and ch_goal_base_sha != prior_sha)
                        else ver_sha
                    )
                    hist_green_base_sha = prior_sha
                    break
        if red_green_verified:
            break

    if not red_green_verified:
        return {"passed": False, "reason": "gate1_unverified_historical_red_green_receipts"}

    # Historical commit capability replay for ALL declarative capabilities (file-bound and Git-diff-bound):
    # distinguish genuinely absent blobs from Git errors/symlinks/trees and require zero-cost historical red/green proof!
    hist_cap_replay: dict[str, Any] | None = None
    bound_cap_doc = (
        exp_record.get("capability_binding")
        if isinstance(exp_record.get("capability_binding"), dict)
        else None
    )
    eff_cap_doc = capability_bundle if isinstance(capability_bundle, dict) else bound_cap_doc
    has_obs_decl = (
        (isinstance(capability_bundle, dict) and capability_bundle.get("observation_file") is not None)
        or (bound_cap_doc is not None and bound_cap_doc.get("observation_file") is not None)
    )
    if eff_cap_doc is not None:
        is_integrity_cap = eff_cap_doc.get("capability") == "integrity.contract.v1"
        red_mod_paths: list[str] | None = None
        green_mod_paths: list[str] | None = None
        if is_integrity_cap:
            red_mod_paths = (
                _committed_diff_paths(repo_path, hist_red_base_sha, prior_sha)
                if hist_red_base_sha
                else None
            )
            green_mod_paths = (
                _committed_diff_paths(repo_path, hist_green_base_sha, ver_sha)
                if hist_green_base_sha
                else None
            )
            if red_mod_paths is None or green_mod_paths is None:
                return {"passed": False, "infra_error": True, "reason": "gate1_historical_git_read_error"}

        if has_obs_decl:
            obs_rel = (
                capability_bundle.get("observation_file")
                if isinstance(capability_bundle, dict) and capability_bundle.get("observation_file") is not None
                else (bound_cap_doc.get("observation_file") if bound_cap_doc is not None else None)
            )
            if not isinstance(obs_rel, str) or extract.validate_lossless_write_scopes([obs_rel]) != [obs_rel]:
                return {"passed": False, "reason": "gate1_invalid_observation_file_path"}
            red_state, red_blob = _git_commit_blob_state(repo_path, prior_sha, obs_rel)
            green_state, green_blob = _git_commit_blob_state(repo_path, ver_sha, obs_rel)
            if "git_error" in (red_state, green_state):
                return {"passed": False, "infra_error": True, "reason": "gate1_historical_git_read_error"}
            if "invalid_type" in (red_state, green_state):
                return {"passed": False, "reason": "gate1_invalid_historical_observation_blob"}
            if red_state == "missing" and green_state == "missing":
                return {"passed": False, "reason": "gate1_missing_historical_observation_evidence"}
            if red_state == "blob" and green_state == "missing":
                return {"passed": False, "reason": "gate1_historical_capability_replay_failed"}
            if red_state == "blob" and green_state == "blob":
                assert red_blob is not None and green_blob is not None
                try:
                    red_doc = capabilities.loads_observation_json(red_blob)
                    green_doc = capabilities.loads_observation_json(green_blob)
                except ValueError:
                    return {"passed": False, "reason": "gate1_invalid_historical_observation_blob"}
                if (
                    not isinstance(red_doc, dict)
                    or not isinstance(green_doc, dict)
                    or capabilities.has_duplicate_observation_keys(green_doc)
                ):
                    return {"passed": False, "reason": "gate1_invalid_historical_observation_blob"}
                if is_integrity_cap:
                    assert red_mod_paths is not None and green_mod_paths is not None
                    red_doc = {**red_doc, "modified_paths": list(red_mod_paths)}
                    green_doc = {**green_doc, "modified_paths": list(green_mod_paths)}
                hist_cap_replay = run_gate1_counterexample_replay(
                    capability_name=eff_cap_doc["capability"],
                    capability_spec=eff_cap_doc["spec"],
                    negative_fixtures=[red_doc],
                    positive_fixtures=[green_doc],
                    target_dir=repo_path,
                    force_sandbox_backend=force_sandbox_backend,
                )
                if not hist_cap_replay["passed"]:
                    if hist_cap_replay.get("infra_error"):
                        return {
                            "passed": False,
                            "infra_error": True,
                            "mode": "export_only",
                            "reason": str(hist_cap_replay.get("reason") or "os_sandbox_unavailable"),
                        }
                    return {"passed": False, "reason": "gate1_historical_capability_replay_failed"}
            elif red_state == "missing" and green_state == "blob":
                assert green_blob is not None
                try:
                    green_doc = capabilities.loads_observation_json(green_blob)
                except ValueError:
                    return {"passed": False, "reason": "gate1_invalid_historical_observation_blob"}
                if not isinstance(green_doc, dict) or capabilities.has_duplicate_observation_keys(green_doc):
                    return {"passed": False, "reason": "gate1_invalid_historical_observation_blob"}
                if is_integrity_cap:
                    assert red_mod_paths is not None and green_mod_paths is not None
                    green_doc = {**green_doc, "modified_paths": list(green_mod_paths)}
                    absent_doc: dict[str, Any] = {"modified_paths": list(red_mod_paths)}
                else:
                    absent_doc = {}
                pos_res = sandbox.run_sandboxed_capability(
                    eff_cap_doc["capability"],
                    eff_cap_doc["spec"],
                    green_doc,
                    target_dir=repo_path,
                    force_backend=force_sandbox_backend,
                )
                if not pos_res.get("executed"):
                    return {
                        "passed": False,
                        "infra_error": True,
                        "mode": "export_only",
                        "reason": str(pos_res.get("reason") or "os_sandbox_unavailable"),
                    }
                neg_absent = sandbox.run_sandboxed_capability(
                    eff_cap_doc["capability"],
                    eff_cap_doc["spec"],
                    absent_doc,
                    target_dir=repo_path,
                    force_backend=force_sandbox_backend,
                )
                if not neg_absent.get("executed"):
                    return {
                        "passed": False,
                        "infra_error": True,
                        "mode": "export_only",
                        "reason": str(neg_absent.get("reason") or "os_sandbox_unavailable"),
                    }
                green_ok = bool(pos_res.get("ok") and pos_res.get("result") == "consistent")
                absent_rejected = bool(
                    neg_absent.get("ok") and neg_absent.get("result") in ("failed", "incomplete")
                )
                if not (green_ok and absent_rejected):
                    return {"passed": False, "reason": "gate1_historical_capability_replay_failed"}
                hist_cap_replay = {
                    "passed": True,
                    "model_cost_usd": 0.0,
                    "mode": "missing_prior_blob_verified_green",
                    "negative_detected": 1,
                    "positive_passed": 1,
                }
        elif is_integrity_cap:
            assert red_mod_paths is not None and green_mod_paths is not None
            hist_cap_replay = run_gate1_counterexample_replay(
                capability_name=eff_cap_doc["capability"],
                capability_spec=eff_cap_doc["spec"],
                negative_fixtures=[{"modified_paths": list(red_mod_paths)}],
                positive_fixtures=[{"modified_paths": list(green_mod_paths)}],
                target_dir=repo_path,
                force_sandbox_backend=force_sandbox_backend,
            )
            if not hist_cap_replay["passed"]:
                if hist_cap_replay.get("infra_error"):
                    return {
                        "passed": False,
                        "infra_error": True,
                        "mode": "export_only",
                        "reason": str(hist_cap_replay.get("reason") or "os_sandbox_unavailable"),
                    }
                return {"passed": False, "reason": "gate1_historical_capability_replay_failed"}
        else:
            return {"passed": False, "reason": "gate1_missing_historical_observation_evidence"}

    # `R24-P1-05` & `R25-P1-02`: EVERY candidate (skill-only and capability-bound, repair-derived and challenge-derived)
    # MUST deterministically reproduce the historical failure -> repair transition at $0 model cost!
    hist_oracle_replay: dict[str, Any] | None = None
    if hist_oracle_replay_spec is None:
        return {"passed": False, "reason": "gate1_unreproducible_historical_counterexample"}
    elif replay_oracle:
        hist_oracle_replay = _replay_historical_oracle_pair(
            repo_path,
            hist_oracle_replay_spec,
            historical_oracle_fn=historical_oracle_fn,
        )
        if not hist_oracle_replay["passed"]:
            if hist_oracle_replay.get("infra_error"):
                return {
                    "passed": False,
                    "infra_error": True,
                    "reason": "evaluation_infrastructure_error",
                }
            return {"passed": False, "reason": str(hist_oracle_replay["reason"])}

    out_gate1: dict[str, Any] = {
        "passed": True,
        "prior_sha": prior_sha,
        "verified_sha": ver_sha,
        "changed_paths": diff_paths,
        "red_failed_checks": red_failed_ids,
        "green_passed_checks": green_passed_ids,
        "historical_capability_replay": hist_cap_replay,
        "historical_oracle_replay": hist_oracle_replay,
    }
    if not replay_oracle and hist_oracle_replay_spec is not None:
        out_gate1["_pending_oracle_replay_spec"] = hist_oracle_replay_spec
    return out_gate1


def _fold_experience_extraction_record(
    rec: dict[str, Any],
    *,
    repo_path: Path | None,
    forbidden_ids: set[str],
    forbidden_tokens: set[str],
    forbidden_commits: set[str],
) -> None:
    if not isinstance(rec, dict):
        return
    for raw_sid in rec.get("source_ids") or ():
        s_val = str(raw_sid).strip()
        if s_val:
            forbidden_ids.add(s_val)
    for raw_gid in rec.get("goal_ids") or ():
        g_val = str(raw_gid).strip()
        if g_val:
            forbidden_ids.add(g_val)
    for raw_tsha in rec.get("source_task_shas") or ():
        h_val = str(raw_tsha).strip()
        if h_val:
            forbidden_tokens.add(h_val)
    ce = rec.get("counterexample")
    if isinstance(ce, dict):
        for key in ("rejected_sha", "verified_sha", "base_sha"):
            raw_rev = ce.get(key)
            if isinstance(raw_rev, str) and raw_rev.strip():
                rev_clean = raw_rev.strip()
                if repo_path is not None:
                    try:
                        forbidden_commits.add(_resolve_commit_sha(repo_path, rev_clean))
                        continue
                    except ValueError:
                        pass
                forbidden_commits.add(rev_clean)


def _collect_project_extraction_provenance_in_conn(
    conn: Any,
    repo_root: str,
    repo_path: Path | None = None,
) -> dict[str, set[str]]:
    """Collect project-wide extraction provenance (IDs, task hashes, normalized texts, commits)."""
    forbidden_ids: set[str] = set()
    forbidden_tokens: set[str] = set()
    forbidden_commits: set[str] = set()
    source_task_norms: set[str] = set()
    goal_ids: set[str] = set()
    task_ids: set[str] = set()

    def _has_tbl(name: str) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
            is not None
        )

    def _add_commit(raw_rev: Any) -> None:
        if not isinstance(raw_rev, str) or not raw_rev.strip():
            return
        rev_clean = raw_rev.strip()
        if repo_path is not None:
            try:
                forbidden_commits.add(_resolve_commit_sha(repo_path, rev_clean))
                return
            except ValueError:
                pass
        forbidden_commits.add(rev_clean)

    if _has_tbl("learn_experiences"):
        for r_exp in conn.execute(
            "SELECT * FROM learn_experiences WHERE project=?", (repo_root,)
        ).fetchall():
            p_exp: Any = None
            try:
                p_exp = experience._read_experience(r_exp)
            except (ValueError, TypeError, KeyError):
                try:
                    p_exp = json.loads(r_exp["payload"])
                except (ValueError, TypeError, KeyError):
                    p_exp = None
            if isinstance(p_exp, dict):
                _fold_experience_extraction_record(
                    p_exp,
                    repo_path=repo_path,
                    forbidden_ids=forbidden_ids,
                    forbidden_tokens=forbidden_tokens,
                    forbidden_commits=forbidden_commits,
                )
                for raw_gid in p_exp.get("goal_ids") or ():
                    if isinstance(raw_gid, str) and raw_gid.strip():
                        goal_ids.add(raw_gid.strip())

    if _has_tbl("learn_extractions"):
        for r_ext in conn.execute(
            "SELECT source_id FROM learn_extractions WHERE project=?", (repo_root,)
        ).fetchall():
            raw_sid = r_ext["source_id"]
            if isinstance(raw_sid, str) and raw_sid.strip():
                forbidden_ids.add(raw_sid.strip())

    if _has_tbl("learn_skills"):
        for r_sk in conn.execute(
            "SELECT payload FROM learn_skills WHERE project=?", (repo_root,)
        ).fetchall():
            try:
                p_sk = json.loads(r_sk["payload"])
            except (ValueError, TypeError):
                continue
            if isinstance(p_sk, dict):
                for raw_sid in p_sk.get("sources") or ():
                    if isinstance(raw_sid, str) and raw_sid.strip():
                        forbidden_ids.add(raw_sid.strip())

    try:
        rem_sources = remember.sources(conn, repo_root)
    except Exception:
        rem_sources = []
    for s_item in rem_sources:
        if not isinstance(s_item, dict):
            continue
        for id_k, target_s in (
            ("source_id", forbidden_ids),
            ("goal_id", goal_ids),
            ("task_id", task_ids),
        ):
            v_id = s_item.get(id_k)
            if isinstance(v_id, str) and v_id.strip():
                clean_v = v_id.strip()
                forbidden_ids.add(clean_v)
                target_s.add(clean_v)
        _add_commit(s_item.get("candidate_sha"))
        _add_commit(s_item.get("delivery_sha"))

    if (goal_ids or task_ids) and _has_tbl("tasks"):
        clauses: list[str] = []
        params: list[str] = []
        if goal_ids:
            g_sorted = sorted(goal_ids)
            clauses.append(f"goal_id IN ({','.join('?' for _ in g_sorted)})")
            params.extend(g_sorted)
        if task_ids:
            t_sorted = sorted(task_ids)
            clauses.append(f"task_id IN ({','.join('?' for _ in t_sorted)})")
            params.extend(t_sorted)
        for trow in conn.execute(
            f"SELECT task_id, goal_id, subject, description FROM tasks WHERE {' OR '.join(clauses)}",
            tuple(params),
        ).fetchall():
            tid_v = str(trow["task_id"] or "").strip()
            gid_v = str(trow["goal_id"] or "").strip()
            if tid_v:
                forbidden_ids.add(tid_v)
                task_ids.add(tid_v)
            if gid_v:
                forbidden_ids.add(gid_v)
            subj_v = str(trow["subject"] or "").strip()
            desc_v = str(trow["description"] or "").strip()
            full_v = f"{subj_v} {desc_v}".strip()
            for txt_v in (subj_v, desc_v, full_v):
                if txt_v:
                    forbidden_tokens.add(_sha(txt_v))
                    norm_v = skill_trial._normalize(txt_v)
                    if norm_v:
                        forbidden_tokens.add(norm_v)
                        forbidden_tokens.add(_sha(norm_v))
            if full_v:
                norm_full_v = skill_trial._normalize(full_v)
                if len(norm_full_v) >= 8:
                    source_task_norms.add(norm_full_v)

    if (goal_ids or task_ids) and _has_tbl("attempts"):
        att_clauses: list[str] = []
        att_params: list[str] = []
        if goal_ids:
            g_sorted = sorted(goal_ids)
            att_clauses.append(f"goal_id IN ({','.join('?' for _ in g_sorted)})")
            att_params.extend(g_sorted)
        if task_ids:
            t_sorted = sorted(task_ids)
            att_clauses.append(f"task_id IN ({','.join('?' for _ in t_sorted)})")
            att_params.extend(t_sorted)
        for arow in conn.execute(
            f"SELECT base_commit, candidate_commit FROM attempts WHERE {' OR '.join(att_clauses)}",
            tuple(att_params),
        ).fetchall():
            _add_commit(arow["base_commit"])
            _add_commit(arow["candidate_commit"])

    for fid in forbidden_ids:
        forbidden_tokens.add(fid)
        forbidden_tokens.add(_sha(fid))
        norm_fid = skill_trial._normalize(fid)
        if norm_fid:
            forbidden_tokens.add(norm_fid)
            forbidden_tokens.add(_sha(norm_fid))

    return {
        "forbidden_tokens": forbidden_tokens,
        "forbidden_commits": forbidden_commits,
        "source_task_norms": source_task_norms,
    }


def _collect_repo_worktree_roots(repo_path: Path, *, strict: bool = True) -> set[Path]:
    """Return ``repo_path`` plus any main/linked git worktree roots sharing the same repository.

    When ``strict=True``, any Git enumeration failure raises ``ValueError("evaluation_infrastructure_error")``
    rather than failing open with an incomplete root set.
    """
    roots: set[Path] = {repo_path.resolve()}
    try:
        cp_common = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        cp_wt = subprocess.run(
            ["git", "-C", str(repo_path), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if strict:
            raise ValueError("evaluation_infrastructure_error") from exc
        return roots

    if cp_common.returncode != 0 or not cp_common.stdout.strip() or cp_wt.returncode != 0:
        if strict:
            raise ValueError("evaluation_infrastructure_error")
        return roots

    common_dir = (repo_path / cp_common.stdout.strip()).resolve()
    if common_dir.name == ".git":
        roots.add(common_dir.parent.resolve())
    parsed_wt = 0
    for line in cp_wt.stdout.splitlines():
        if line.startswith("worktree "):
            wt_p = line[len("worktree ") :].strip()
            if wt_p:
                roots.add(Path(wt_p).resolve())
                parsed_wt += 1
    if strict and parsed_wt == 0:
        raise ValueError("evaluation_infrastructure_error")
    return roots


def _verify_pool_isolation_and_resolve_cases(
    repo_path: Path,
    exp_record: dict[str, Any],
    promotion_cases: list[dict[str, Any]],
    negative_tasks: list[dict[str, Any]],
    regression_case_ids: set[str] | None = None,
    *,
    project_provenance: dict[str, set[str]] | None = None,
    project_extraction_records: list[dict[str, Any]] | None = None,
    conn: Any = None,
    store: KapiStore | None = None,
    allow_published_regression: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Enforce strict disjointness & SHA-256 identity across project extraction, regression, positive, and negative pools."""
    repo_root_str = str(repo_path.resolve())
    reg_raw = {str(x).strip() for x in (regression_case_ids or set()) if str(x).strip()}
    pub_raw = (
        set()
        if allow_published_regression
        else {str(x).strip() for x in skill_trial._PUBLISHED if str(x).strip()}
    )
    all_forbidden_ids = reg_raw | pub_raw
    forbidden_tokens: set[str] = set()
    forbidden_commits: set[str] = set()

    _fold_experience_extraction_record(
        exp_record,
        repo_path=repo_path,
        forbidden_ids=all_forbidden_ids,
        forbidden_tokens=forbidden_tokens,
        forbidden_commits=forbidden_commits,
    )
    for extra_rec in project_extraction_records or ():
        if isinstance(extra_rec, dict):
            _fold_experience_extraction_record(
                extra_rec,
                repo_path=repo_path,
                forbidden_ids=all_forbidden_ids,
                forbidden_tokens=forbidden_tokens,
                forbidden_commits=forbidden_commits,
            )

    resolved_prov = project_provenance
    if resolved_prov is None:
        if conn is not None:
            resolved_prov = _collect_project_extraction_provenance_in_conn(conn, repo_root_str, repo_path)
        elif store is not None:
            with store._ro() as ro_conn:
                resolved_prov = _collect_project_extraction_provenance_in_conn(ro_conn, repo_root_str, repo_path)
        else:
            env_db = os.environ.get("KAPI_DB_PATH", "").strip()
            cand_db = Path(env_db) if env_db else experience.default_db_path(repo_path)
            if cand_db.is_file():
                import sqlite3 as _sqlite3

                ro_c = None
                try:
                    ro_c = _sqlite3.connect(f"file:{cand_db}?mode=ro", uri=True, timeout=1.0)
                    ro_c.row_factory = _sqlite3.Row
                    resolved_prov = _collect_project_extraction_provenance_in_conn(ro_c, repo_root_str, repo_path)
                except Exception:
                    resolved_prov = None
                finally:
                    if ro_c is not None:
                        try:
                            ro_c.close()
                        except Exception:
                            pass

    forbidden_tokens |= (
        all_forbidden_ids
        | {_sha(x) for x in all_forbidden_ids}
        | {skill_trial._normalize(x) for x in all_forbidden_ids if skill_trial._normalize(x)}
        | {_sha(skill_trial._normalize(x)) for x in all_forbidden_ids if skill_trial._normalize(x)}
    )
    extra_source_norms: list[str] = []
    if isinstance(resolved_prov, dict):
        forbidden_tokens |= set(resolved_prov.get("forbidden_tokens") or ())
        forbidden_commits |= set(resolved_prov.get("forbidden_commits") or ())
        extra_source_norms = sorted(
            n for n in (resolved_prov.get("source_task_norms") or ()) if isinstance(n, str) and n
        )

    published_norms = (
        []
        if allow_published_regression
        else list(getattr(skill_trial, "_PUBLISHED_NORMS", ()))
    )
    seen_ids: set[str] = set()
    seen_alias_cid_shas: set[str] = set()
    seen_primary_holdout_shas: set[str] = set()
    seen_all_comp_shas: set[str] = set()
    seen_pos_qual_comp_shas: set[str] = set()
    seen_norms: list[str] = [
        n
        for n in (
            skill_trial._normalize(str(exp_record.get("trigger") or "")),
            skill_trial._normalize(str(exp_record.get("body") or "")),
            *extra_source_norms,
            *published_norms,
        )
        if n
    ]

    resolved_cases: list[dict[str, Any]] = []
    repo_roots_for_holdout: set[Path] | None = None
    for case in promotion_cases:
        if not isinstance(case, dict):
            raise ValueError("invalid_promotion_case")
        cid = str(case.get("case_id") or "").strip()
        if not evolution_metrics._key(cid):
            raise ValueError("invalid_promotion_case_id")
        oracle_cmd = str(case.get("oracle_cmd") or "").strip()
        if not oracle_cmd:
            raise ValueError("missing_case_oracle_cmd")
        base_sha = _resolve_commit_sha(repo_path, str(case.get("base_commit") or ""))
        if base_sha in forbidden_commits:
            raise ValueError("promotion_pool_contamination")

        task = case.get("task")
        if not isinstance(task, dict):
            raise ValueError("invalid_promotion_case_task")
        raw_task_sc = task.get("write_scopes")
        validated_task_sc: list[str] | None = None
        if "write_scopes" in task and raw_task_sc is not None:
            validated_task_sc = extract.validate_declared_task_scopes(raw_task_sc)
            if validated_task_sc is None:
                raise ValueError("invalid_promotion_case_write_scopes")
        case_contract = case.get("contract")
        if "scope" in case and case.get("scope") is not None:
            if case.get("scope") not in ("stage", "final"):
                raise ValueError("invalid_promotion_case")
        eff_scenario_ids: list[str] | None = None
        if case_contract is not None:
            if not isinstance(case_contract, dict):
                raise ValueError("invalid_promotion_case")
            try:
                contracts.validate_contract(case_contract)
                eff_write_scopes: list[str] | None = contracts.validate_scopes(
                    case_contract, validated_task_sc if raw_task_sc is not None else None
                )
            except ValueError as exc:
                raise ValueError("invalid_promotion_case_write_scopes") from exc
            contract_sids = list(case_contract.get("scenario_ids") or [])
            if not contract_sids:
                raise ValueError("invalid_promotion_case")
            eff_scope = case.get("scope") or "stage"
            if "scenario_ids" in task and task.get("scenario_ids") is not None:
                raw_case_sids = task.get("scenario_ids")
                if (
                    not isinstance(raw_case_sids, list)
                    or not raw_case_sids
                    or any(not isinstance(s, str) or not s.strip() or s != s.strip() for s in raw_case_sids)
                    or len(set(raw_case_sids)) != len(raw_case_sids)
                    or not set(raw_case_sids).issubset(contract_sids)
                ):
                    raise ValueError("invalid_promotion_case_task")
                eff_scenario_ids = list(contract_sids) if eff_scope == "final" else list(raw_case_sids)
            else:
                eff_scenario_ids = list(contract_sids)
        else:
            eff_write_scopes = validated_task_sc
        eff_task = dict(task)
        if eff_write_scopes is not None:
            eff_task["write_scopes"] = eff_write_scopes
        if eff_scenario_ids is not None:
            eff_task["scenario_ids"] = eff_scenario_ids
        cand_ids: set[str] = {cid}
        pos_task_ids: set[str] = {cid}
        for key_id in ("task_id", "id", "case_id"):
            raw_nested_id = task.get(key_id)
            if raw_nested_id is not None and raw_nested_id != "":
                if not isinstance(raw_nested_id, str) or not evolution_metrics._key(raw_nested_id.strip()):
                    raise ValueError("invalid_promotion_case_task")
                cand_ids.add(raw_nested_id.strip())
                pos_task_ids.add(raw_nested_id.strip())
        for obj_ref, extra_keys in (
            (case, ("id", "task_id", "goal_id", "source_id")),
            (task, ("goal_id", "source_id")),
        ):
            for key_extra in extra_keys:
                raw_ex = obj_ref.get(key_extra)
                if raw_ex is not None and raw_ex != "":
                    if not isinstance(raw_ex, str) or not raw_ex.strip():
                        raise ValueError("invalid_promotion_case_task")
                    cand_ids.add(raw_ex.strip())
                    pos_task_ids.add(raw_ex.strip())
        subj_text = str(task.get("subject") or "").strip()
        desc_text = str(task.get("description") or "").strip()
        raw_text = f"{subj_text} {desc_text}".strip()
        norm_text = skill_trial._normalize(raw_text)
        identities: set[str] = set()
        alias_cid_set: set[str] = {_sha(cid)}
        for id_tok in cand_ids:
            identities.add(id_tok)
            identities.add(_sha(id_tok))
            alias_cid_set.add(_sha(id_tok))
            norm_id_tok = skill_trial._normalize(id_tok)
            if norm_id_tok:
                identities.add(norm_id_tok)
                identities.add(_sha(norm_id_tok))
                alias_cid_set.add(_sha(norm_id_tok))
            if len(id_tok) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in id_tok):
                alias_cid_set.add(id_tok.lower())
        alias_holdout_set: set[str] = {_sha(norm_text)} if norm_text else set()
        pos_qual_comp_set: set[str] = {_sha(norm_text)} if norm_text else set()
        for part_kind, text_part in (("subj", subj_text), ("desc", desc_text), ("full", raw_text)):
            if text_part:
                identities.add(_sha(text_part))
                norm_part = skill_trial._normalize(text_part)
                if norm_part:
                    identities.add(norm_part)
                    identities.add(_sha(norm_part))
                    alias_holdout_set.add(_sha(norm_part))
                    cjk_n = sum(1 for ch in norm_part if "\u4e00" <= ch <= "\u9fff")
                    alnum_seg_n = len(re.findall(r"[a-z]+|\d+", norm_part))
                    if (
                        norm_part == norm_text
                        or (part_kind == "desc" and len(norm_part) >= 4)
                        or alnum_seg_n >= 2
                        or cjk_n >= 4
                        or len(norm_part) >= 10
                    ):
                        pos_qual_comp_set.add(_sha(norm_part))
        primary_holdout_sha = _sha(norm_text) if norm_text else ""
        exp_body = str(exp_record.get("body") or "")
        if (
            not norm_text
            or any(pid in seen_ids for pid in pos_task_ids)
            or bool(alias_cid_set & seen_alias_cid_shas)
            or (primary_holdout_sha in seen_all_comp_shas)
            or bool(alias_holdout_set & seen_primary_holdout_shas)
            or bool(pos_qual_comp_set & seen_pos_qual_comp_shas)
            or bool(identities & forbidden_tokens)
            or bool(exp_body and (exp_body in raw_text or exp_body in subj_text or exp_body in desc_text))
            or any(skill_trial._similar(norm_text, prior) for prior in seen_norms)
        ):
            raise ValueError("promotion_pool_contamination")

        seen_ids.update(pos_task_ids)
        seen_alias_cid_shas.update(alias_cid_set)
        seen_primary_holdout_shas.add(primary_holdout_sha)
        seen_all_comp_shas.update(alias_holdout_set)
        seen_pos_qual_comp_shas.update(pos_qual_comp_set)
        seen_norms.append(norm_text)
        prot_paths, prot_hashes = _infer_protected_hashes_for_case(repo_path, base_sha, case)
        raw_holdout = case.get("holdout_dir")
        if raw_holdout is not None and (not isinstance(raw_holdout, str) or not raw_holdout.strip()):
            raise ValueError("invalid_promotion_case")
        contract_holdout = (
            case_contract.get("holdout_dir") if isinstance(case_contract, dict) else None
        )
        for cand_hd in (raw_holdout, contract_holdout):
            if cand_hd:
                if repo_roots_for_holdout is None:
                    repo_roots_for_holdout = _collect_repo_worktree_roots(repo_path, strict=True)
                hd_resolved = Path(str(cand_hd)).resolve()
                if any(
                    r_rt.is_relative_to(hd_resolved) or hd_resolved.is_relative_to(r_rt)
                    for r_rt in repo_roots_for_holdout
                ):
                    raise ValueError("contract_holdout_must_be_external")
        holdout_dir = str(Path(raw_holdout).resolve()) if raw_holdout else None
        holdout_hashes = (
            dict(case["holdout_hashes"])
            if isinstance(case.get("holdout_hashes"), dict)
            else (oracle.snapshot_holdout_hashes(Path(holdout_dir)) if holdout_dir else None)
        )
        resolved_cases.append(
            {
                **case,
                "task": eff_task,
                "effective_write_scopes": eff_write_scopes,
                "case_id": cid,
                "case_id_sha256": _sha(cid),
                "holdout_sha256": _sha(norm_text),
                "alias_case_id_shas": sorted(alias_cid_set),
                "alias_holdout_shas": sorted(alias_holdout_set),
                "qualified_holdout_shas": sorted(pos_qual_comp_set),
                "base_commit": base_sha,
                "oracle_cmd": oracle_cmd,
                "protected_paths": prot_paths,
                "protected_hashes": prot_hashes,
                "holdout_dir": holdout_dir,
                "holdout_hashes": holdout_hashes,
            }
        )

    resolved_negatives: list[dict[str, Any]] = []
    for neg_idx, neg_task in enumerate(negative_tasks):
        if not isinstance(neg_task, dict):
            raise ValueError("invalid_negative_case")
        if "write_scopes" in neg_task and neg_task.get("write_scopes") is not None:
            if extract.validate_declared_task_scopes(neg_task["write_scopes"]) is None:
                raise ValueError("invalid_negative_case_write_scopes")
        if "scenario_ids" in neg_task and neg_task.get("scenario_ids") is not None:
            neg_sids = neg_task.get("scenario_ids")
            if (
                not isinstance(neg_sids, list)
                or any(not isinstance(s, str) or not s.strip() or s != s.strip() for s in neg_sids)
                or len(set(neg_sids)) != len(neg_sids)
            ):
                raise ValueError("invalid_negative_case")
        neg_subj_text = str(neg_task.get("subject") or "").strip()
        neg_desc_text = str(neg_task.get("description") or "").strip()
        raw_text = f"{neg_subj_text} {neg_desc_text}".strip()
        norm_text = skill_trial._normalize(raw_text)
        raw_tid = neg_task.get("task_id")
        if raw_tid is not None and raw_tid != "":
            if not isinstance(raw_tid, str) or not evolution_metrics._key(raw_tid.strip()):
                raise ValueError("invalid_negative_case")
            neg_id = raw_tid.strip()
        else:
            neg_id = f"neg-{_sha(norm_text)[:16]}" if norm_text else f"neg-{neg_idx}"
            if not evolution_metrics._key(neg_id):
                raise ValueError("invalid_negative_case")
        neg_cand_ids: set[str] = {neg_id}
        neg_task_ids: set[str] = {neg_id}
        for key_nid in ("id", "case_id"):
            raw_nid = neg_task.get(key_nid)
            if raw_nid is not None and raw_nid != "":
                if not isinstance(raw_nid, str) or not evolution_metrics._key(raw_nid.strip()):
                    raise ValueError("invalid_negative_case")
                neg_cand_ids.add(raw_nid.strip())
                neg_task_ids.add(raw_nid.strip())
        for key_nextra in ("goal_id", "source_id"):
            raw_nex = neg_task.get(key_nextra)
            if raw_nex is not None and raw_nex != "":
                if not isinstance(raw_nex, str) or not raw_nex.strip():
                    raise ValueError("invalid_negative_case")
                neg_cand_ids.add(raw_nex.strip())
                neg_task_ids.add(raw_nex.strip())
        identities = set()
        neg_alias_cid_set: set[str] = {_sha(neg_id)}
        for id_tok in neg_cand_ids:
            identities.add(id_tok)
            identities.add(_sha(id_tok))
            neg_alias_cid_set.add(_sha(id_tok))
            norm_id_tok = skill_trial._normalize(id_tok)
            if norm_id_tok:
                identities.add(norm_id_tok)
                identities.add(_sha(norm_id_tok))
                neg_alias_cid_set.add(_sha(norm_id_tok))
            if len(id_tok) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in id_tok):
                neg_alias_cid_set.add(id_tok.lower())
        neg_alias_holdout_set: set[str] = {_sha(norm_text)} if norm_text else set()
        neg_qual_comp_set: set[str] = {_sha(norm_text)} if norm_text else set()
        for part_kind, text_part in (("subj", neg_subj_text), ("desc", neg_desc_text), ("full", raw_text)):
            if text_part:
                identities.add(_sha(text_part))
                norm_part = skill_trial._normalize(text_part)
                if norm_part:
                    identities.add(norm_part)
                    identities.add(_sha(norm_part))
                    neg_alias_holdout_set.add(_sha(norm_part))
                    cjk_n = sum(1 for ch in norm_part if "\u4e00" <= ch <= "\u9fff")
                    alnum_seg_n = len(re.findall(r"[a-z]+|\d+", norm_part))
                    if (
                        norm_part == norm_text
                        or (part_kind == "desc" and len(norm_part) >= 4)
                        or alnum_seg_n >= 2
                        or cjk_n >= 4
                        or len(norm_part) >= 10
                    ):
                        neg_qual_comp_set.add(_sha(norm_part))
        neg_primary_holdout_sha = _sha(norm_text) if norm_text else ""
        exp_body = str(exp_record.get("body") or "")
        if (
            not norm_text
            or any(nid in seen_ids for nid in neg_task_ids)
            or bool(neg_alias_cid_set & seen_alias_cid_shas)
            or (neg_primary_holdout_sha in seen_all_comp_shas)
            or bool(neg_alias_holdout_set & seen_primary_holdout_shas)
            or bool(neg_qual_comp_set & seen_pos_qual_comp_shas)
            or bool(identities & forbidden_tokens)
            or bool(exp_body and (exp_body in raw_text or exp_body in neg_subj_text or exp_body in neg_desc_text))
            or any(skill_trial._similar(norm_text, prior) for prior in seen_norms)
        ):
            raise ValueError("promotion_pool_contamination")
        seen_ids.update(neg_task_ids)
        seen_alias_cid_shas.update(neg_alias_cid_set)
        seen_primary_holdout_shas.add(neg_primary_holdout_sha)
        seen_all_comp_shas.update(neg_alias_holdout_set)
        seen_norms.append(norm_text)
        resolved_negatives.append(
            {
                "case_id_sha256": _sha(neg_id),
                "holdout_sha256": _sha(norm_text),
                "alias_case_id_shas": sorted(neg_alias_cid_set),
                "alias_holdout_shas": sorted(neg_alias_holdout_set),
                "qualified_holdout_shas": sorted(neg_qual_comp_set),
            }
        )

    return resolved_cases, resolved_negatives


def _create_detached_worktree(repo_root: Path, base_commit: str, wt_dir: Path) -> None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "--detach", str(wt_dir), base_commit],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("evaluation_infrastructure_error") from exc
    if proc.returncode != 0:
        raise ValueError("evaluation_infrastructure_error")


def _remove_detached_worktree(repo_root: Path, wt_dir: Path) -> bool:
    clean_ok = True
    if wt_dir.exists():
        try:
            rm_p = subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_dir)],
                capture_output=True,
                timeout=15,
                check=False,
            )
            if rm_p.returncode != 0:
                clean_ok = False
        except (OSError, subprocess.SubprocessError):
            clean_ok = False
        if wt_dir.exists():
            shutil.rmtree(wt_dir, ignore_errors=True)
            if wt_dir.exists():
                clean_ok = False
    try:
        pr_p = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "prune"],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if pr_p.returncode != 0:
            clean_ok = False
    except (OSError, subprocess.SubprocessError):
        clean_ok = False
    return clean_ok


def _run_eval_oracle_on_clean_commit(
    repo_root: Path,
    candidate_commit: str,
    case: dict[str, Any],
    oracle_fn: Callable[..., oracle.OracleReceipt],
    *,
    oracle_version: str,
    scope: str,
    scenario_ids: Any,
    timeout_sec: int,
) -> tuple[oracle.OracleReceipt | None, bool, bool]:
    """Run Gate 2 Oracle on a fresh detached checkout of ``candidate_commit`` so ignored worker artifacts never leak."""
    with tempfile.TemporaryDirectory(prefix="kapi-eval-verify-") as tmpdir:
        verify_wt = Path(tmpdir) / "checkout"
        try:
            _create_detached_worktree(repo_root, candidate_commit, verify_wt)
        except ValueError:
            return None, True, False
        clean_tampered = False
        orec: oracle.OracleReceipt | None = None
        try:
            orec = oracle_fn(
                worktree=verify_wt,
                oracle_cmd=case["oracle_cmd"],
                oracle_version=oracle_version,
                protected_paths=case["protected_paths"],
                protected_hashes=case["protected_hashes"],
                holdout_dir=case.get("holdout_dir"),
                holdout_hashes=case.get("holdout_hashes"),
                base_commit=case["base_commit"],
                contract=case.get("contract"),
                scope=scope,
                scenario_ids=scenario_ids,
                candidate_commit=candidate_commit,
                timeout_sec=timeout_sec,
                **({"strict_checks": True} if oracle_fn is oracle.run_oracle else {}),
            )
            clean_tampered = _worktree_protected_tampered(verify_wt, case)
        finally:
            if not _remove_detached_worktree(repo_root, verify_wt):
                return orec, True, clean_tampered
        return orec, False, clean_tampered


def _seal_eval_worktree(
    wt_dir: Path,
    base_commit: str,
    protected_paths: list[str],
    protected_hashes: dict[str, str],
    *,
    allowed_write_scopes: list[str] | None = None,
    allow_empty_diff: bool = False,
) -> tuple[str | None, str | None]:
    """Hermetically commit worker edits and verify protected paths, write scopes, and distinct commit."""
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    git_base = [
        "git",
        "-C",
        str(wt_dir),
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "user.name=KapiEval",
        "-c",
        "user.email=kapi-eval@local",
    ]
    if protected_hashes or protected_paths:
        if oracle.verify_protected_hashes(wt_dir, protected_hashes, protected_paths=protected_paths):
            return None, "protected_file_tampered"
    if allowed_write_scopes is not None:
        mod_paths = _git_modified_paths_in_worktree(wt_dir, base_commit)
        if mod_paths is None:
            return None, "git_scope_check_failed"
        for mp in mod_paths:
            if not any(contracts._inside(mp, sc) for sc in allowed_write_scopes):
                return None, "scope_exceeded"

    st = subprocess.run(
        [*git_base, "status", "--porcelain"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    if st.returncode != 0:
        return None, "git_status_failed"
    if st.stdout.strip():
        add_p = subprocess.run(
            [*git_base, "add", "-A"],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        if add_p.returncode != 0:
            return None, "git_add_failed"
        cm_p = subprocess.run(
            [*git_base, "commit", "--no-verify", "-m", "chore(eval): seal candidate"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        if cm_p.returncode != 0:
            return None, "git_commit_failed"

    head_p = subprocess.run(
        [*git_base, "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    if head_p.returncode != 0:
        return None, "git_rev_parse_failed"
    head_sha = head_p.stdout.strip()
    if not head_sha or (not allow_empty_diff and head_sha == base_commit):
        return None, "no_changes_committed"
    return head_sha, None


def _evaluate_arm_matrix(
    cases_outcomes: list[dict[str, Any]],
    *,
    arms: tuple[str, ...],
    cold_start: bool,
    has_tool_arm: bool,
    evaluation_cost_usd: float,
) -> dict[str, Any]:
    """Score either 2/3-arm skill-only trials or 3/4-arm skill+tool trials cleanly."""
    has_arm_infra_err = any(
        isinstance(row, dict)
        and isinstance(row.get("arms"), dict)
        and any(
            isinstance(a_obj, dict)
            and (
                bool(a_obj.get("infra_error"))
                or a_obj.get("verdict_valid") is False
                or _exec_error_str_is_infra(a_obj.get("error"))
                or (
                    isinstance(a_obj.get("oracle_receipt"), oracle.OracleReceipt)
                    and _oracle_receipt_is_infra_error(a_obj["oracle_receipt"])
                )
            )
            for a_obj in row["arms"].values()
        )
        for row in cases_outcomes
    )
    cleaned_outcomes = (
        [
            {
                **row,
                "arms": {
                    ak: {
                        k: v_k
                        for k, v_k in av.items()
                        if k not in ("error", "infra_error", "verdict_valid", "oracle_receipt")
                    }
                    if isinstance(av, dict)
                    else av
                    for ak, av in row["arms"].items()
                },
            }
            for row in cases_outcomes
        ]
        if has_arm_infra_err
        else cases_outcomes
    )
    if has_tool_arm:
        rep_full = evolution_metrics.evaluate_paired_effectiveness(
            cleaned_outcomes,
            cold_start=cold_start,
            evaluation_cost_usd=evaluation_cost_usd,
        )
        if has_arm_infra_err:
            rep_full = {**rep_full, "recommended_arm": None}
        return rep_full
    padded = [
        {
            "case_id": row["case_id"],
            "arms": {
                **row["arms"],
                "skill_tool": dict(row["arms"]["skill"]),
            },
        }
        for row in cleaned_outcomes
    ]
    base_rep = evolution_metrics.evaluate_paired_effectiveness(
        padded,
        cold_start=cold_start,
        evaluation_cost_usd=evaluation_cost_usd,
    )
    skill_ok = base_rep["decisions"]["skill"]["primary_effect_met"] and not has_arm_infra_err
    return {
        "cold_start": cold_start,
        "cases": base_rep["cases"],
        "arms": {a: base_rep["arms"][a] for a in arms},
        "decisions": {"skill": base_rep["decisions"]["skill"]},
        "tool_incremental_gain": False,
        "recommended_arm": "skill" if skill_ok else None,
    }


_SEAL_INFRA_ERRORS = frozenset(
    {
        "git_status_failed",
        "git_add_failed",
        "git_commit_failed",
        "git_rev_parse_failed",
        "git_scope_check_failed",
    }
)


def _worktree_protected_tampered(wt_dir: Path, case: dict[str, Any]) -> bool:
    prot_h = case.get("protected_hashes") or {}
    prot_p = case.get("protected_paths") or []
    if prot_h or prot_p:
        return bool(oracle.verify_protected_hashes(wt_dir, prot_h, protected_paths=prot_p))
    return False


def _worktree_scope_status(
    wt_dir: Path,
    base_commit: str,
    allowed_write_scopes: list[str] | None,
    *,
    contract: dict[str, Any] | None = None,
) -> str | None:
    """Check modified/untracked worktree paths against ``allowed_write_scopes`` before any retry/reset."""
    if allowed_write_scopes is None and contract is None:
        return None
    mod_paths = _git_modified_paths_in_worktree(wt_dir, base_commit)
    if mod_paths is None:
        return "git_scope_check_failed"
    for mp in mod_paths:
        if contract is not None and contracts._reserved(contract, mp):
            return "protected_file_tampered"
        if allowed_write_scopes is not None and not any(
            contracts._inside(mp, sc) for sc in allowed_write_scopes
        ):
            return "scope_exceeded"
    return None


_ORACLE_INFRA_EXIT_CODES = frozenset({94, 95, 96, 99, 124, 125, 126, 127})
_EXEC_INFRA_ERRORS = frozenset(
    {
        "auth_required",
        "permission_denied",
        "quota_or_rate_limit",
        "model_unavailable",
        "provider_unavailable",
        "progress_lease_lost",
        "invalid_response_schema",
        "invalid_tool_call",
        "invalid_tool_call_id",
        "tool_free_response_contains_calls",
    }
)


def _exec_error_str_is_infra(err_raw: Any) -> bool:
    err_s = str(err_raw or "").strip()
    if not err_s:
        return False
    err_low = err_s.lower()
    if err_low in _EXEC_INFRA_ERRORS:
        return True
    if err_low.startswith(
        (
            "http dispatch failed:",
            "invalid_response_schema:",
            "invalid_tool_call:",
            "invalid_tool_call_id:",
            "cli binary not found:",
            "cli preflight failed",
        )
    ):
        return True
    return bool(router.cli_events.classify_provider_failure_text(err_low))


def _exec_result_exceeded_effective_budget(res: Any) -> bool:
    """Return True when Router rejected a dispatch due to an effective CLI/profile budget cap."""
    err = str(getattr(res, "error", "") or "").strip().lower()
    return "exceeded max_budget_usd" in err or "tool loop budget cap " in err


def _exec_result_is_infra_error(res: Any) -> bool:
    if bool(getattr(res, "ok", False)):
        return False
    if _exec_error_str_is_infra(getattr(res, "error", "")):
        return True
    raw_ec = getattr(res, "exit_code", 0)
    if type(raw_ec) is int and (raw_ec < 0 or raw_ec >= 125):
        return True
    return False


def _oracle_receipt_has_tamper_evidence(rec: oracle.OracleReceipt) -> bool:
    rej_clean = str(rec.rejection_reason or "").lower().replace("test_tampering_range_unreadable", "")
    return bool(
        rec.tamper_violations
        or rec.test_tampering_candidates
        or ("tamper" in rej_clean)
    )


_ORACLE_INFRA_REJECTION_REASONS = frozenset(
    {
        "oracle_execution_error",
        "oracle_unreadable_evidence",
        "oracle_missing_receipt",
        "oracle_invalid_json",
        "oracle_passed_invalid",
        "oracle_v2_required",
        "oracle_invalid_check",
        "oracle_duplicate_check",
        "oracle_inconsistent_verdict",
    }
)


def _oracle_receipt_is_infra_error(
    rec: oracle.OracleReceipt, *, require_contract_v2: bool = False
) -> bool:
    if rec.passed:
        if int(rec.exit_code or 0) != 0:
            return True
        if require_contract_v2 or int(getattr(rec, "version", 1) or 1) >= 2:
            if not isinstance(rec.result_digest, str) or not rec.result_digest.strip():
                return True
        return False
    rej_s = str(rec.rejection_reason or "").strip().lower()
    if rej_s.startswith("oracle_timeout") or rej_s in _ORACLE_INFRA_REJECTION_REASONS:
        return True
    code = int(rec.exit_code or 0)
    if code < 0 or (128 < code <= 192) or code in _ORACLE_INFRA_EXIT_CODES:
        return True
    if _oracle_receipt_has_tamper_evidence(rec):
        return False
    if rej_s.startswith("oracle_failed:"):
        return True
    if code != 0 and not rec.checks and rec.metric_value is None and rej_s != "oracle_reported_failed":
        return True
    if require_contract_v2 or int(getattr(rec, "version", 1) or 1) >= 2:
        if (
            code != 0
            or rej_s != "oracle_reported_failed"
            or not isinstance(rec.result_digest, str)
            or not rec.result_digest.strip()
        ):
            return True
    return False


def _oracle_receipt_is_tampered(rec: oracle.OracleReceipt) -> bool:
    if _oracle_receipt_is_infra_error(rec):
        return False
    return _oracle_receipt_has_tamper_evidence(rec)


def _reset_eval_worktree(wt_dir: Path, base_commit: str) -> bool:
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        r1 = subprocess.run(
            ["git", "-C", str(wt_dir), "reset", "--hard", base_commit],
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
        r2 = subprocess.run(
            ["git", "-C", str(wt_dir), "clean", "-fdx"],
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r1.returncode == 0 and r2.returncode == 0


_MAX_EVAL_PLAN_TASKS = 3


def _validate_planned_eval_tasks(
    items: list[dict[str, Any]],
    *,
    case: dict[str, Any],
    case_allowed_scopes: list[str] | None,
) -> list[dict[str, Any]] | None:
    """Validate planner output strictly against production policy.apply_plan / policy.validate_task rules."""
    from graphlib import CycleError, TopologicalSorter

    from . import policy

    if not items or len(items) > _MAX_EVAL_PLAN_TASKS:
        return None
    contract = case.get("contract") if isinstance(case.get("contract"), dict) else None
    case_scenarios = set(
        contract["scenario_ids"]
        if contract is not None and isinstance(contract.get("scenario_ids"), list)
        else [
            str(s)
            for s in (case["task"].get("scenario_ids") or [])
            if isinstance(s, str) and s.strip()
        ]
    )

    keys: dict[str, str] = {}
    items_by_tid: dict[str, dict[str, Any]] = {}
    graph: dict[str, list[str]] = {}
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or item.get("cancel") or item.get("reopen"):
            return None
        key = item.get("id", f"new-{idx}")
        if not isinstance(key, str) or not key or key in keys:
            return None
        keys[key] = f"eval-step-{idx}"

    for key, item in zip(keys, items):
        tid = keys[key]
        deps_raw = item.get("depends_on", [])
        if not isinstance(deps_raw, list) or any(
            not isinstance(d, str) or d not in keys for d in deps_raw
        ):
            return None
        deps = [keys[d] for d in deps_raw]
        kind = item.get("kind", "code")
        ids = item.get("scenario_ids", [])
        if not all(
            isinstance(item.get(k), str) and item[k].strip()
            for k in ("subject", "description")
        ):
            return None
        raw_prio = item.get("priority", 100)
        if isinstance(raw_prio, bool):
            return None
        try:
            prio = int(raw_prio)
        except (TypeError, ValueError, OverflowError):
            return None
        if prio < -(1 << 63) or prio > (1 << 63) - 1:
            return None
        raw_sc = item.get("write_scopes")
        validated_sc: list[str] | None = None
        if raw_sc is not None:
            validated_sc = extract.validate_declared_task_scopes(raw_sc)
            if validated_sc is None:
                return None
        if contract is not None:
            eff_sc_arg = (
                validated_sc
                if raw_sc is not None
                else (list(case_allowed_scopes) if (kind == "code" and case_allowed_scopes is not None) else None)
            )
            try:
                step_scopes = policy.validate_task(contract, kind, ids, eff_sc_arg)
            except ValueError:
                return None
            if kind == "code" and case_allowed_scopes is not None and not all(
                any(contracts._inside(ps, cs) for cs in case_allowed_scopes)
                for ps in step_scopes
            ):
                return None
        else:
            if kind != "code":
                return None
            if (
                not isinstance(ids, list)
                or not all(isinstance(s, str) and s.strip() for s in ids)
                or len(set(ids)) != len(ids)
                or (case_scenarios and not set(ids) <= case_scenarios)
            ):
                return None
            if raw_sc is None:
                step_scopes = list(case_allowed_scopes) if case_allowed_scopes is not None else []
            else:
                assert validated_sc is not None
                if len(validated_sc) == 0:
                    return None
                if case_allowed_scopes is not None and not all(
                    any(contracts._inside(ps, cs) for cs in case_allowed_scopes)
                    for ps in validated_sc
                ):
                    return None
                step_scopes = validated_sc
            if case_allowed_scopes is not None and len(case_allowed_scopes) == 0:
                return None
        graph[tid] = deps
        items_by_tid[tid] = {
            "tid": tid,
            "subject": item["subject"].strip(),
            "description": item["description"].strip(),
            "kind": kind,
            "priority": prio,
            "scenario_ids": list(ids),
            "write_scopes": step_scopes,
            "order_idx": len(items_by_tid),
        }

    try:
        ts = TopologicalSorter(graph)
        ts.prepare()
    except CycleError:
        return None
    ordered: list[dict[str, Any]] = []
    ready_pool: list[str] = list(ts.get_ready())
    while ready_pool:
        ready_pool.sort(
            key=lambda t: (items_by_tid[t]["priority"], items_by_tid[t]["order_idx"]),
        )
        nxt = ready_pool.pop(0)
        ordered.append(items_by_tid[nxt])
        ts.done(nxt)
        ready_pool.extend(ts.get_ready())
    if len(ordered) != len(items_by_tid):
        return None
    return ordered


def evaluate_experience_candidate(
    store: KapiStore,
    repo: str | Path,
    experience_id: str,
    *,
    promotion_cases: list[dict[str, Any]],
    negative_routing_tasks: list[dict[str, Any]],
    profile: router.ModelProfile,
    worker_profile: router.ModelProfile | None = None,
    dispatch_fn: Callable[..., router.ExecutionResult] = router.dispatch_profile,
    oracle_fn: Callable[..., oracle.OracleReceipt] = oracle.run_oracle,
    historical_oracle_fn: Callable[..., oracle.OracleReceipt] = oracle.run_oracle,
    capability_bundle: dict[str, Any] | None = None,
    tool_observation_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    incumbent_tool_observation_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    regression_case_ids: set[str] | None = None,
    max_repair_cycles: int = 2,
    max_usd_per_attempt: float = 0.25,
    timeout_sec: int = 60,
    max_delivery_spend_ratio: float = learning.MAX_DELIVERY_SPEND_RATIO,
    bootstrap_allowance_usd: float = learning.MAX_BOOTSTRAP_ALLOWANCE_USD,
    auto_rollout: str = "shadow",
    mode: str = "trusted",
    force_sandbox_backend: str | None = None,
) -> dict[str, Any]:
    """Run mandatory Gate 1 ($0 provenance + sandbox replay) and sealed Gate 2 worktree trial."""
    if mode not in ("trusted", "research"):
        raise ValueError("invalid_evaluation_mode")
    if auto_rollout not in ("qualified", "shadow"):
        raise ValueError("invalid_auto_rollout_target")
    if (
        not isinstance(promotion_cases, list)
        or len(promotion_cases) < 2
        or not isinstance(negative_routing_tasks, list)
        or len(negative_routing_tasks) < 2
    ):
        raise ValueError("insufficient_evaluation_cases")
    if (
        type(max_repair_cycles) is not int
        or not (0 <= max_repair_cycles <= 10)
        or type(max_usd_per_attempt) not in (int, float)
        or not math.isfinite(float(max_usd_per_attempt))
        or float(max_usd_per_attempt) <= 0
        or type(timeout_sec) is not int
        or not (1 <= timeout_sec <= 300)
    ):
        raise ValueError("invalid_evaluation_parameters")
    if (
        type(max_delivery_spend_ratio) not in (int, float)
        or not math.isfinite(float(max_delivery_spend_ratio))
        or not (0.0 < float(max_delivery_spend_ratio) <= learning.MAX_DELIVERY_SPEND_RATIO + 1e-12)
        or type(bootstrap_allowance_usd) not in (int, float)
        or not math.isfinite(float(bootstrap_allowance_usd))
        or not (0.0 <= float(bootstrap_allowance_usd) <= learning.MAX_BOOTSTRAP_ALLOWANCE_USD + 1e-12)
    ):
        raise ValueError("invalid_delivery_spend_ratio")

    repo_path = Path(repo).resolve()
    repo_root = str(repo_path)
    cfg = router.profile_fingerprint(profile)
    eff_worker_profile = worker_profile if worker_profile is not None else profile
    if eff_worker_profile.adapter == "handoff":
        raise ValueError("policy_config_mismatch")

    expected_eval_state = "candidate"
    pending_init_err: ValueError | None = None
    with store._tx() as conn:
        if learn_queue.busy(conn, repo_root):
            return {"ok": True, "status": "deferred", "reason": "delivery_in_progress", "model_cost_usd": 0.0}
        pol = learning._active(conn, repo_root)
        if not pol:
            raise ValueError("learning_disabled")
        if pol["config"] != cfg or profile.adapter == "handoff":
            raise ValueError("policy_config_mismatch")
        if not experience._table_exists(conn, "learn_experiences"):
            raise ValueError("unknown_experience")
        row = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?",
            (repo_root, experience_id),
        ).fetchone()
        if row is None:
            raise ValueError("unknown_experience")
        if row["state"] != "candidate":
            if (
                row["state"] in ("qualified", "shadow", "canary")
                and experience._trusted_trial_status_in_conn(
                    conn,
                    repo_root,
                    row,
                    expected_mode=str(row["deployed_mode"]),
                    check_incumbent=True,
                )
                == "stale_incumbent_comparison"
            ):
                if mode == "research":
                    expected_eval_state = str(row["state"])
                else:
                    conn.execute(
                        """UPDATE learn_experiences
                           SET state='candidate', canary_percent=0, activated=?,
                               reason='stale_incumbent_reevaluation_required'
                           WHERE project=? AND id=?""",
                        (time.time(), repo_root, experience_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM learn_experiences WHERE project=? AND id=?",
                        (repo_root, experience_id),
                    ).fetchone()
            else:
                raise ValueError("stale_candidate")
        live_refs = experience.live_evidence_digests(conn, repo_root)
        init_retire_reason = experience._experience_retire_reason(conn, repo_root, row, live_refs)
        if init_retire_reason == "expired_candidate":
            if mode == "research":
                raise ValueError("stale_candidate")
            conn.execute(
                """UPDATE learn_experiences
                   SET state='disabled', canary_percent=0, reason='expired_candidate'
                   WHERE project=? AND id=? AND state='candidate'""",
                (repo_root, experience_id),
            )
            pending_init_err = ValueError("stale_candidate")
        elif init_retire_reason is not None:
            raise ValueError("learning_evidence_changed")
        else:
            exp_record = experience._read_experience(row)
            init_exp_digest = contracts.digest(exp_record)
            if exp_record.get("role") != pol["role"] or exp_record.get("config") != cfg:
                raise ValueError("policy_config_mismatch")
            known_comp_lengths: set[int] = set()
            known_exp_docs: list[dict[str, Any]] = []
            for r_comp in conn.execute(
                "SELECT * FROM learn_experiences WHERE project=?", (repo_root,)
            ).fetchall():
                try:
                    p_comp = experience._read_experience(r_comp)
                    known_exp_docs.append(p_comp)
                except (ValueError, TypeError, KeyError):
                    try:
                        p_comp = json.loads(r_comp["payload"])
                    except (ValueError, TypeError, KeyError):
                        continue
                if isinstance(p_comp, dict):
                    for c_tok in p_comp.get("components") or []:
                        if isinstance(c_tok, str) and len(c_tok) >= 4:
                            known_comp_lengths.add(len(c_tok))
            init_project_provenance = _collect_project_extraction_provenance_in_conn(
                conn, repo_root, repo_path
            )

            def _manifest_entry_for_task(task_d: dict[str, Any], contract_d: dict[str, Any] | None) -> dict[str, Any]:
                sc_err_m, eff_sc_m = retrieval._resolve_effective_task_scopes(task_d, contract_d)
                if sc_err_m is None and eff_sc_m is not None:
                    decl_sc = extract.validate_declared_task_scopes(eff_sc_m)
                    norm_sc: list[str] | None = decl_sc if decl_sc is not None else []
                elif "write_scopes" in task_d and task_d.get("write_scopes") is not None:
                    decl_raw = extract.validate_declared_task_scopes(task_d.get("write_scopes"))
                    norm_sc = decl_raw if decl_raw is not None else []
                else:
                    norm_sc = None
                t_text = f"{task_d.get('subject', '')} {task_d.get('description', '')}"
                t_lower = t_text.casefold()
                t_toks = extract.extract_domain_tokens(t_text)
                tok_hashes = sorted(
                    {hashlib.sha256(str(t).casefold().encode("utf-8")).hexdigest()[:16] for t in t_toks if t}
                )
                sub4_set: set[str] = set()
                extra_long_lens = sorted(L for L in known_comp_lengths if L > 256)
                for raw_w in extract._TOKEN_RE.findall(t_lower):
                    wlen = len(raw_w)
                    window_cap = wlen if wlen <= 512 else 256
                    for i_s in range(wlen):
                        max_j = min(wlen, i_s + window_cap)
                        for j_s in range(i_s + 4, max_j + 1):
                            sub4_set.add(hashlib.sha256(raw_w[i_s:j_s].encode("utf-8")).hexdigest()[:16])
                        if wlen > 512:
                            for long_l in extra_long_lens:
                                if i_s + long_l <= wlen:
                                    sub4_set.add(
                                        hashlib.sha256(raw_w[i_s : i_s + long_l].encode("utf-8")).hexdigest()[:16]
                                    )
                evaluated_exp_keys: set[str] = set()
                eligible_exp_keys: set[str] = set()
                for ed_doc in known_exp_docs:
                    modes_to_check = ("skill", "skill_tool") if ed_doc.get("capability_binding") else ("skill",)
                    for m_chk in modes_to_check:
                        ekey = experience.experience_eval_key(ed_doc, m_chk)
                        evaluated_exp_keys.add(ekey)
                        if retrieval.task_is_eligible_for_experience(
                            ed_doc, task_d, deployed_mode=m_chk, contract=contract_d
                        )[0]:
                            eligible_exp_keys.add(ekey)
                return {
                    "write_scopes": norm_sc,
                    "unscoped": norm_sc is None,
                    "scenario_ids": sorted(
                        {str(s).strip() for s in (task_d.get("scenario_ids") or []) if isinstance(s, str) and str(s).strip()}
                    ),
                    "token_hashes": tok_hashes,
                    "substr4_hashes": sorted(sub4_set),
                    "legacy_method": (
                        None
                        if retrieval.is_readonly_task(task_d, contract=contract_d)
                        else remember.method_for(task_d)
                    ),
                    "evaluated_exp_keys": sorted(evaluated_exp_keys),
                    "eligible_exp_keys": sorted(eligible_exp_keys),
                }

            prelim_cases_manifest: list[dict[str, Any]] = []
            prelim_live_cases: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
            for pc in promotion_cases or []:
                if isinstance(pc, dict) and isinstance(pc.get("task"), dict):
                    pc_t = pc["task"]
                    pc_c = pc.get("contract") if isinstance(pc.get("contract"), dict) else None
                    prelim_cases_manifest.append(_manifest_entry_for_task(pc_t, pc_c))
                    prelim_live_cases.append((pc_t, pc_c))
            competing_incumbent_rows = experience.find_competing_incumbents_in_conn(
                conn,
                repo_root,
                row,
                family=str(row["family"]),
                exclude_id=str(row["id"]),
                cases_manifest=prelim_cases_manifest,
                live_cases=prelim_live_cases,
            )
            competing_legacy_skills = experience.find_competing_legacy_skills_in_conn(
                conn,
                repo_root,
                row,
                exp_inc_rows=competing_incumbent_rows,
                cases_manifest=prelim_cases_manifest,
                live_cases=prelim_live_cases,
            )
            competing_incumbents: list[tuple[Any, dict[str, Any], str]] = []
            eff_worker_cfg = router.profile_fingerprint(eff_worker_profile)
            for irow in competing_incumbent_rows:
                irec = experience._read_experience(irow)
                if irec.get("role") != exp_record["role"] or irec.get("config") != cfg:
                    raise ValueError("policy_config_mismatch")
                if exp_record["role"] == "planner":
                    inc_w_cfg = experience.evaluated_worker_config_in_conn(conn, repo_root, irow)
                    if inc_w_cfg is None or inc_w_cfg != eff_worker_cfg:
                        raise ValueError("worker_config_mismatch")
                competing_incumbents.append((irow, irec, str(irow["deployed_mode"])))
            incumbent_row = competing_incumbents[0][0] if competing_incumbents else None
            incumbent_record = competing_incumbents[0][1] if competing_incumbents else None
            incumbent_mode = competing_incumbents[0][2] if competing_incumbents else "skill"
            inc_sig_id, inc_sig_mode, inc_sig_sha = experience.incumbent_signature_for_rows(
                competing_incumbent_rows,
                legacy_skills=competing_legacy_skills,
            )
            hist_gate1 = _verify_historical_red_green_evidence(
                conn,
                repo_path,
                exp_record,
                capability_bundle=capability_bundle,
                force_sandbox_backend=force_sandbox_backend,
                replay_oracle=False,
                historical_oracle_fn=historical_oracle_fn,
            )

    if pending_init_err is not None:
        raise pending_init_err

    pending_hist_oracle_spec = (
        hist_gate1.pop("_pending_oracle_replay_spec", None)
        if isinstance(hist_gate1, dict)
        else None
    )

    bound_cap = exp_record.get("capability_binding")
    has_tool_arm = False
    if bound_cap is not None:
        if capability_bundle is None:
            raise ValueError("bound_capability_requires_gate1_bundle_and_observer")
        if (
            capability_bundle.get("capability") != bound_cap["capability"]
            or capability_bundle.get("spec") != bound_cap["spec"]
            or (capability_bundle.get("observation_file") or None) != (bound_cap.get("observation_file") or None)
        ):
            raise ValueError("capability_bundle_mismatch")
        if tool_observation_fn is not None or incumbent_tool_observation_fn is not None:
            raise ValueError("eval_only_tool_observer_forbidden")
        has_tool_arm = True
    elif capability_bundle is not None or tool_observation_fn is not None:
        raise ValueError("unbound_experience_cannot_evaluate_tool_bundle")

    resolved_cases, resolved_negatives = _verify_pool_isolation_and_resolve_cases(
        repo_path,
        exp_record,
        promotion_cases,
        negative_routing_tasks,
        regression_case_ids=regression_case_ids,
        project_provenance=init_project_provenance,
        project_extraction_records=known_exp_docs,
        allow_published_regression=(mode == "research"),
    )
    if any("observation_file" in c for c in resolved_cases):
        raise ValueError("case_level_observation_file_override_forbidden")

    def _is_declarative_cap(cap_dict: dict[str, Any] | None) -> bool:
        return isinstance(cap_dict, dict) and bool(
            cap_dict.get("observation_file") or cap_dict.get("capability") == "integrity.contract.v1"
        )

    active_tool_observer: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None
    if has_tool_arm and bound_cap is not None and _is_declarative_cap(bound_cap):
        active_tool_observer = _resolve_tool_observer(bound_cap, bound_cap, resolved_cases, None)

    incumbent_cap = (
        incumbent_record.get("capability_binding")
        if (incumbent_record is not None and incumbent_mode == "skill_tool")
        else None
    )
    incumbent_observer: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None
    if isinstance(incumbent_cap, dict) and _is_declarative_cap(incumbent_cap):
        incumbent_observer = _resolve_tool_observer(incumbent_cap, incumbent_cap, resolved_cases, None)

    competing_incumbent_caps: dict[str, tuple[dict[str, Any] | None, Callable[[Path, dict[str, Any]], dict[str, Any]] | None]] = {}
    for _irow, irec, imode in competing_incumbents:
        icap = irec.get("capability_binding") if imode == "skill_tool" else None
        iobs: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None
        if isinstance(icap, dict):
            if icap.get("observation_file") is not None:
                raw_iobs = icap.get("observation_file")
                if not isinstance(raw_iobs, str) or extract.validate_lossless_write_scopes([raw_iobs]) != [raw_iobs]:
                    raise ValueError("invalid_observation_file_path")
            if _is_declarative_cap(icap):
                iobs = _resolve_tool_observer(icap, icap, resolved_cases, None)
        competing_incumbent_caps[str(irec["id"])] = (icap if isinstance(icap, dict) else None, iobs)

    # Reject any file-bound observation path incompatible with effective task write_scopes or contract reserved paths
    # BEFORE spending Gate 2 model budget (never silently expand authorized task write_scopes!).
    declared_obs_files: list[str] = []
    for cap_src in (
        bound_cap if has_tool_arm else None,
        capability_bundle if has_tool_arm else None,
        incumbent_cap if (incumbent_record is not None and incumbent_record.get("family") == exp_record.get("family")) else None,
    ):
        if isinstance(cap_src, dict) and cap_src.get("observation_file") is not None:
            raw_obs = cap_src.get("observation_file")
            if not isinstance(raw_obs, str) or extract.validate_lossless_write_scopes([raw_obs]) != [raw_obs]:
                raise ValueError("invalid_observation_file_path")
            if raw_obs not in declared_obs_files:
                declared_obs_files.append(raw_obs)
    if declared_obs_files:
        for rcase in resolved_cases:
            rc_contract = rcase.get("contract") if isinstance(rcase.get("contract"), dict) else None
            rc_scopes = rcase.get("effective_write_scopes")
            for obs_p in declared_obs_files:
                if rc_contract is not None and contracts._reserved(rc_contract, obs_p):
                    raise ValueError("incompatible_observation_file_write_scope")
                if rc_scopes is not None and not any(
                    contracts._inside(obs_p, sc) for sc in rc_scopes
                ):
                    raise ValueError("incompatible_observation_file_write_scope")

    # Run zero-cost detached-worktree historical Oracle replay OUTSIDE `store._tx()` (`R24-P1-05`),
    # and transition candidate to `disabled` BEFORE suite-specific routing early returns (`R23-P2-01`)!
    if hist_gate1["passed"] and pending_hist_oracle_spec is not None:
        live_hist_rep = _replay_historical_oracle_pair(
            repo_path,
            pending_hist_oracle_spec,
            historical_oracle_fn=historical_oracle_fn,
            timeout_sec=min(max(5, int(timeout_sec)), 60),
        )
        if live_hist_rep.get("infra_error"):
            return {
                "ok": False,
                "status": "failed",
                "passed": False,
                "reason": "evaluation_infrastructure_error",
                "gate1": {**hist_gate1, "passed": False, "reason": "evaluation_infrastructure_error", "model_cost_usd": 0.0},
                "model_cost_usd": 0.0,
            }
        if not live_hist_rep["passed"]:
            hist_gate1 = {"passed": False, "reason": str(live_hist_rep["reason"])}
        else:
            hist_gate1 = {**hist_gate1, "historical_oracle_replay": live_hist_rep}

    if not hist_gate1["passed"]:
        if hist_gate1.get("infra_error"):
            fail_out: dict[str, Any] = {
                "ok": False,
                "status": "failed",
                "passed": False,
                "reason": str(hist_gate1["reason"]),
                "gate1": {**hist_gate1, "model_cost_usd": 0.0},
                "model_cost_usd": 0.0,
            }
            if hist_gate1.get("mode") == "export_only":
                fail_out["mode"] = "export_only"
            return fail_out
        if mode != "research":
            experience.disable_evaluated_candidate(
                store,
                repo_root,
                experience_id,
                expected_payload_digest=init_exp_digest,
                reason=str(hist_gate1["reason"]),
            )
        return {
            "ok": True,
            "status": "rejected_gate1",
            "passed": False,
            **({"mode": "research"} if mode == "research" else {}),
            "reason": hist_gate1["reason"],
            "gate1": {**hist_gate1, "model_cost_usd": 0.0},
            "model_cost_usd": 0.0,
        }

    # Verify natural routing BEFORE Gate 2 spend using the exact production eligibility predicate!
    for neg_task in negative_routing_tasks:
        neg_contract = neg_task.get("contract") if isinstance(neg_task.get("contract"), dict) else None
        hit_skill, _ = retrieval.task_is_eligible_for_experience(
            exp_record, neg_task, deployed_mode="skill", contract=neg_contract
        )
        hit_tool = (
            retrieval.task_is_eligible_for_experience(
                exp_record, neg_task, deployed_mode="skill_tool", contract=neg_contract
            )[0]
            if has_tool_arm
            else False
        )
        if hit_skill or hit_tool:
            return {
                "ok": True,
                "status": "rejected",
                "passed": False,
                "reason": "route_false_positive",
                "model_cost_usd": 0.0,
            }
    for pos_case in resolved_cases:
        pos_contract = pos_case.get("contract") if isinstance(pos_case.get("contract"), dict) else None
        hit, _ = retrieval.task_is_eligible_for_experience(
            exp_record,
            pos_case["task"],
            deployed_mode="skill_tool" if has_tool_arm else "skill",
            contract=pos_contract,
        )
        if not hit:
            return {
                "ok": True,
                "status": "rejected",
                "passed": False,
                "reason": "route_miss",
                "model_cost_usd": 0.0,
            }

    cap_gate1 = None
    if has_tool_arm and capability_bundle is not None:
        cap_gate1 = run_gate1_counterexample_replay(
            capability_name=capability_bundle["capability"],
            capability_spec=capability_bundle["spec"],
            negative_fixtures=capability_bundle["negative_fixtures"],
            positive_fixtures=capability_bundle["positive_fixtures"],
            target_dir=repo_path,
            force_sandbox_backend=force_sandbox_backend,
        )
        if not cap_gate1["passed"]:
            if cap_gate1.get("infra_error"):
                return {
                    "ok": False,
                    "status": "failed",
                    "passed": False,
                    "mode": "export_only",
                    "reason": str(cap_gate1["reason"]),
                    "gate1": {**hist_gate1, "capability_replay": cap_gate1, "passed": False, "model_cost_usd": 0.0},
                    "model_cost_usd": 0.0,
                }
            if mode != "research":
                experience.disable_evaluated_candidate(
                    store,
                    repo_root,
                    experience_id,
                    expected_payload_digest=init_exp_digest,
                    reason=str(cap_gate1["reason"]),
                )
            return {
                "ok": True,
                "status": "rejected_gate1",
                "passed": False,
                **({"mode": "research"} if mode == "research" else {}),
                "reason": cap_gate1["reason"],
                "gate1": {**hist_gate1, "capability_replay": cap_gate1, "passed": False, "model_cost_usd": 0.0},
                "model_cost_usd": 0.0,
            }

    gate1_report = {
        "passed": True,
        "model_cost_usd": 0.0,
        "historical_git": hist_gate1,
        "capability_replay": cap_gate1,
    }
    gate1_digest = contracts.digest(gate1_report)
    gate1_report["digest"] = gate1_digest

    # Seal complete Gate 2 manifest and reserve budget transactionally
    cold_start = len(competing_incumbents) == 0 and len(competing_legacy_skills) == 0
    if has_tool_arm:
        arms: tuple[str, ...] = evolution_metrics.COLD_START_ARMS if cold_start else evolution_metrics.ARMS
    else:
        arms = ("none", "skill") if cold_start else ("none", "previous", "skill")

    is_planner_eval = exp_record["role"] == "planner"
    dispatches_per_cycle = (1 + _MAX_EVAL_PLAN_TASKS) if is_planner_eval else 1
    max_dispatches = len(resolved_cases) * len(arms) * (max_repair_cycles + 1) * dispatches_per_cycle
    max_reserved_usd = round(max_dispatches * float(max_usd_per_attempt), 8)
    run_nonce = secrets.token_hex(16)

    sealed_cases_manifest = [
        {
            "case_id_sha256": c["case_id_sha256"],
            "holdout_sha256": c["holdout_sha256"],
            "alias_case_id_shas": c["alias_case_id_shas"],
            "alias_holdout_shas": c["alias_holdout_shas"],
            "qualified_holdout_shas": c["qualified_holdout_shas"],
            "base_commit": c["base_commit"],
            "oracle_cmd": c["oracle_cmd"],
            "oracle_version": str(
                c.get("oracle_version")
                or (c.get("contract") or {}).get("oracle_version")
                or "1"
            ),
            "scope": str(c.get("scope", "stage")),
            "protected_paths": c["protected_paths"],
            "protected_hashes": c["protected_hashes"],
            "holdout_hashes": c["holdout_hashes"],
            **_manifest_entry_for_task(
                c["task"],
                c.get("contract") if isinstance(c.get("contract"), dict) else None,
            ),
        }
        for c in resolved_cases
    ]
    neg_case_ids = [n["case_id_sha256"] for n in resolved_negatives]
    neg_holdouts = [n["holdout_sha256"] for n in resolved_negatives]

    trial_plan: dict[str, Any] = {
        "protocol": learning.BUILTIN_EVAL_PROTOCOL,
        "run_nonce": run_nonce,
        "project": repo_root,
        "config": cfg,
        "worker_config": router.profile_fingerprint(eff_worker_profile) if is_planner_eval else cfg,
        "role": exp_record["role"],
        "experience_id": experience_id,
        "experience_body_sha256": _sha(exp_record["body"]),
        "capability_binding": bound_cap,
        "incumbent_id": inc_sig_id,
        "incumbent_mode": inc_sig_mode,
        "incumbent_body_sha256": inc_sig_sha,
        "gate1_digest": gate1_digest,
        "cold_start": cold_start,
        "arms": list(arms),
        "cases_manifest": sealed_cases_manifest,
        "negative_manifest": resolved_negatives,
        "case_ids": [c["case_id_sha256"] for c in resolved_cases] + neg_case_ids,
        "holdouts": [c["holdout_sha256"] for c in resolved_cases] + neg_holdouts,
        "attempts": max_dispatches,
        "max_usd": max_reserved_usd,
        "timeout_s": timeout_sec,
        "mode": mode,
        "metric": "aggregate_effectiveness",
        "max_delivery_spend_ratio": max_delivery_spend_ratio,
        "bootstrap_allowance_usd": bootstrap_allowance_usd,
    }
    trial_digest = contracts.digest(trial_plan)
    trial_plan["digest"] = trial_digest

    def _lease_live_in_conn(conn) -> bool:
        trow = conn.execute(
            "SELECT status, actual, expires FROM learn_trials WHERE project=? AND digest=?",
            (repo_root, trial_digest),
        ).fetchone()
        if trow is None or trow["status"] != "running" or trow["actual"] is not None or float(trow["expires"]) <= time.time():
            return False
        pol_now = learning._active(conn, repo_root)
        if (
            not pol_now
            or pol_now["config"] != cfg
            or exp_record.get("config") != cfg
            or pol_now["role"] != exp_record["role"]
        ):
            return False
        erow_now = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?",
            (repo_root, experience_id),
        ).fetchone()
        if erow_now is None or erow_now["state"] != expected_eval_state:
            return False
        if experience._read_experience(erow_now) != exp_record:
            return False
        inc_now_rows = experience.find_competing_incumbents_in_conn(
            conn,
            repo_root,
            erow_now,
            family=str(exp_record["family"]),
            exclude_id=experience_id,
            cases_manifest=sealed_cases_manifest,
        )
        inc_now_legacy = experience.find_competing_legacy_skills_in_conn(
            conn,
            repo_root,
            erow_now,
            exp_inc_rows=inc_now_rows,
            cases_manifest=sealed_cases_manifest,
        )
        if experience.incumbent_signature_for_rows(
            inc_now_rows, legacy_skills=inc_now_legacy
        ) != (inc_sig_id, inc_sig_mode, inc_sig_sha):
            return False
        if inc_now_rows and is_planner_eval:
            for inc_now in inc_now_rows:
                inc_now_w = experience.evaluated_worker_config_in_conn(conn, repo_root, inc_now)
                if inc_now_w is None or inc_now_w != eff_worker_cfg:
                    return False
        live_now = experience.live_evidence_digests(conn, repo_root)
        return experience._experience_retire_reason(conn, repo_root, erow_now, live_now) is None

    with store._ro() as ro_prov_conn:
        pre_tx_raw_prov = _collect_project_extraction_provenance_in_conn(ro_prov_conn, repo_root, None)
        pre_tx_full_prov = _collect_project_extraction_provenance_in_conn(
            ro_prov_conn, repo_root, repo_path
        )
    _verify_pool_isolation_and_resolve_cases(
        repo_path,
        exp_record,
        promotion_cases,
        negative_routing_tasks,
        regression_case_ids=regression_case_ids,
        project_provenance=pre_tx_full_prov,
        allow_published_regression=(mode == "research"),
    )

    pending_reserve_err: ValueError | None = None
    with store._tx() as conn:
        if learn_queue.busy(conn, repo_root):
            return {"ok": True, "status": "deferred", "reason": "delivery_in_progress", "model_cost_usd": 0.0}
        pol = learning._active(conn, repo_root)
        if (
            not pol
            or pol["config"] != cfg
            or exp_record.get("config") != cfg
            or pol["role"] != exp_record["role"]
        ):
            raise ValueError("policy_config_mismatch")
        erow_check = conn.execute(
            "SELECT * FROM learn_experiences WHERE project=? AND id=?",
            (repo_root, experience_id),
        ).fetchone()
        if erow_check is None or erow_check["state"] != expected_eval_state or experience._read_experience(erow_check) != exp_record:
            raise ValueError("trial_source_drift")
        check_retire_reason = experience._experience_retire_reason(
            conn, repo_root, erow_check, experience.live_evidence_digests(conn, repo_root)
        )
        if check_retire_reason == "expired_candidate":
            if mode == "research":
                raise ValueError("stale_candidate")
            conn.execute(
                """UPDATE learn_experiences
                   SET state='disabled', canary_percent=0, reason='expired_candidate'
                   WHERE project=? AND id=? AND state='candidate'""",
                (repo_root, experience_id),
            )
            pending_reserve_err = ValueError("stale_candidate")
        elif check_retire_reason is not None:
            raise ValueError("learning_evidence_changed")
        else:
            inc_check_rows = experience.find_competing_incumbents_in_conn(
                conn,
                repo_root,
                erow_check,
                family=str(exp_record["family"]),
                exclude_id=experience_id,
                cases_manifest=sealed_cases_manifest,
            )
            inc_check_legacy = experience.find_competing_legacy_skills_in_conn(
                conn,
                repo_root,
                erow_check,
                exp_inc_rows=inc_check_rows,
                cases_manifest=sealed_cases_manifest,
            )
            if experience.incumbent_signature_for_rows(
                inc_check_rows, legacy_skills=inc_check_legacy
            ) != (inc_sig_id, inc_sig_mode, inc_sig_sha):
                raise ValueError("trial_source_drift")
            if inc_check_rows and is_planner_eval:
                for inc_check in inc_check_rows:
                    inc_chk_w = experience.evaluated_worker_config_in_conn(conn, repo_root, inc_check)
                    if inc_chk_w is None or inc_chk_w != eff_worker_cfg:
                        raise ValueError("worker_config_mismatch")
            tx_raw_prov = _collect_project_extraction_provenance_in_conn(conn, repo_root, None)
            if tx_raw_prov != pre_tx_raw_prov:
                tx_project_provenance = _collect_project_extraction_provenance_in_conn(
                    conn, repo_root, repo_path
                )
                _verify_pool_isolation_and_resolve_cases(
                    repo_path,
                    exp_record,
                    promotion_cases,
                    negative_routing_tasks,
                    regression_case_ids=regression_case_ids,
                    project_provenance=tx_project_provenance,
                    allow_published_regression=(mode == "research"),
                )
            learning.reserve(conn, repo_root, pol, experience_id, trial_plan)

    if pending_reserve_err is not None:
        raise pending_reserve_err

    incurred_usd = 0.0
    persisted_floor_usd = 0.0
    persisted_exposed_count = 0
    persisted_cost_incomplete = False
    cost_unknown = False
    cost_incomplete = False
    eval_infra_failed = False
    dispatch_inflight = False
    preempted = False
    lease_lost = False
    preflight_undispatched = False
    identity_drifted = False
    exposed_case_ids: set[str] = set()
    exposed_holdouts: set[str] = set()
    cases_outcomes: list[dict[str, Any]] = []

    def _extract_known_dispatch_floor(res: Any) -> float | None:
        rk = getattr(res, "known_usd", None)
        if (
            rk is not None
            and type(rk) in (int, float)
            and math.isfinite(float(rk))
            and float(rk) >= 0.0
        ):
            return float(rk)
        return None

    from . import daemon as _daemon

    accepts_progress_cb = _daemon._dispatch_accepts_kw(dispatch_fn, "progress_callback")

    def _eval_progress_ok() -> bool:
        nonlocal preempted, lease_lost
        with store._ro() as pconn:
            if learn_queue.busy(pconn, repo_root):
                preempted = True
                return False
            if not _lease_live_in_conn(pconn):
                lease_lost = True
                return False
        return True

    def _recheck_abort_flags_on_progress_stop(res: Any) -> None:
        nonlocal preempted, lease_lost
        if (not preempted and not lease_lost) and (
            str(getattr(res, "error", "") or "") == "progress_lease_lost"
            or getattr(res, "exit_code", None) == 125
        ):
            _eval_progress_ok()

    def _checkpoint_running_trial_floor() -> None:
        nonlocal persisted_floor_usd, persisted_exposed_count, persisted_cost_incomplete
        cur_lb = round(incurred_usd, 8)
        cur_exp_count = len(exposed_case_ids)
        is_cost_incomp = bool(cost_unknown or cost_incomplete)
        if not exposed_case_ids or not exposed_holdouts:
            return
        if (
            cur_lb <= persisted_floor_usd + 1e-12
            and cur_exp_count <= persisted_exposed_count
            and (not is_cost_incomp or persisted_cost_incomplete)
        ):
            return
        prog_doc: dict[str, Any] = {
            **trial_plan,
            "known_lower_bound_usd": cur_lb,
            "exposed_case_ids": sorted(exposed_case_ids),
            "exposed_holdouts": sorted(exposed_holdouts),
        }
        if is_cost_incomp:
            prog_doc["total_usd"] = None
            prog_doc["cost_complete"] = False
            prog_doc["usage_source"] = "reserved"
        with store._tx() as conn:
            learning.checkpoint_trial_progress_in_conn(
                conn,
                repo_root=repo_root,
                trial_digest=trial_digest,
                prog_doc=prog_doc,
                known_floor_usd=cur_lb,
            )
        persisted_floor_usd = max(persisted_floor_usd, cur_lb)
        persisted_exposed_count = max(persisted_exposed_count, cur_exp_count)
        if is_cost_incomp:
            persisted_cost_incomplete = True

    def _serialized_pre_dispatch_gate_and_checkpoint(
        pending_case_id: str | None = None,
        pending_holdout: str | None = None,
    ) -> bool:
        """Serialize pre-dispatch business-preemption + lease checks under ``BEGIN IMMEDIATE`` with floor checkpointing."""
        nonlocal preempted, lease_lost, persisted_floor_usd, persisted_exposed_count
        with store._tx() as conn:
            if learn_queue.busy(conn, repo_root):
                preempted = True
                return False
            if not _lease_live_in_conn(conn):
                lease_lost = True
                return False
            if pending_case_id is not None:
                exposed_case_ids.add(pending_case_id)
            if pending_holdout is not None:
                exposed_holdouts.add(pending_holdout)
            cur_lb = round(incurred_usd, 8)
            cur_exp_count = len(exposed_case_ids)
            if (
                exposed_case_ids
                and exposed_holdouts
                and (cur_lb > persisted_floor_usd + 1e-12 or cur_exp_count > persisted_exposed_count)
            ):
                prog_doc = {
                    **trial_plan,
                    "known_lower_bound_usd": cur_lb,
                    "exposed_case_ids": sorted(exposed_case_ids),
                    "exposed_holdouts": sorted(exposed_holdouts),
                }
                learning.checkpoint_trial_progress_in_conn(
                    conn,
                    repo_root=repo_root,
                    trial_digest=trial_digest,
                    prog_doc=prog_doc,
                    known_floor_usd=cur_lb,
                )
                persisted_floor_usd = max(persisted_floor_usd, cur_lb)
                persisted_exposed_count = max(persisted_exposed_count, cur_exp_count)
        return True

    def _build_terminal_doc(*, passed: bool, reason: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        is_preempted = reason == "preempted_by_delivery"
        is_partial_abort = is_preempted or (reason in learning._RETRYABLE_NON_SCORING_TRIAL_REASONS)
        final_exposed_cases = sorted(exposed_case_ids if is_partial_abort else (exposed_case_ids | set(neg_case_ids)))
        final_exposed_holdouts = sorted(
            exposed_holdouts
            if is_partial_abort
            else (exposed_holdouts if not neg_holdouts else (exposed_holdouts | set(neg_holdouts)))
        )
        is_cost_complete = not (cost_unknown or cost_incomplete)
        known_lb = round(incurred_usd, 8)
        out_doc = {
            **trial_plan,
            "passed": passed,
            "reason": _safe_reason(reason),
            "preempted": is_preempted,
            "exposed_case_ids": final_exposed_cases,
            "exposed_holdouts": final_exposed_holdouts,
            "total_usd": None if cost_unknown else known_lb,
            "known_lower_bound_usd": known_lb,
            "cost_complete": is_cost_complete,
            "usage_source": "reserved" if not is_cost_complete else "reported",
            **(
                {"identity_drift": True}
                if identity_drifted
                else {}
            ),
            **(extra or {}),
        }
        out_doc["terminal_digest"] = learning.compute_terminal_eval_digest(out_doc)
        return out_doc

    try:
        with tempfile.TemporaryDirectory(prefix="kapi-eval-wt-") as wt_root_str:
            wt_root = Path(wt_root_str).resolve()
            for c_idx, case in enumerate(resolved_cases):
                arm_results: dict[str, dict[str, Any]] = {}
                rotated_arms = [arms[(c_idx + j) % len(arms)] for j in range(len(arms))]
                for arm in rotated_arms:
                    wt_dir = wt_root / f"c{c_idx}_{arm}"
                    arm_cost = 0.0
                    arm_start = time.monotonic()
                    arm_elapsed = 0.0001
                    arm_passed = False
                    arm_critical = False
                    arm_checks: dict[str, bool] = {}
                    repairs_used = 0
                    feedback_history: list[str] = []

                    try:
                        _create_detached_worktree(repo_path, case["base_commit"], wt_dir)
                        arm_start = time.monotonic()
                        base_prompt = (
                            f"Task: {case['task'].get('subject', '')}\n"
                            f"Description: {case['task'].get('description', '')}\n"
                        )
                        arm_cap_binding: dict[str, Any] | None = None
                        arm_cap_observer: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None
                        arm_exp_id: str | None = None
                        arm_requires_cli_probe = False

                        case_inc_record: dict[str, Any] | None = None
                        case_inc_mode = "skill"
                        case_legacy_body: str | None = None
                        inc_case_contract = (
                            case.get("contract") if isinstance(case.get("contract"), dict) else None
                        )
                        if arm == "previous" and competing_incumbents:
                            eligible_case_incs: list[tuple[float, float, dict[str, Any], str]] = []
                            for irow, irec, imode in competing_incumbents:
                                i_ok, i_diag = retrieval.task_is_eligible_for_experience(
                                    irec,
                                    case["task"],
                                    deployed_mode=imode,
                                    contract=inc_case_contract,
                                )
                                if i_ok:
                                    eligible_case_incs.append(
                                        (float(i_diag["score"]), float(irow["activated"] or 0.0), irec, imode)
                                    )
                            if eligible_case_incs:
                                eligible_case_incs.sort(key=lambda item: (item[0], item[1]), reverse=True)
                                _, _, case_inc_record, case_inc_mode = eligible_case_incs[0]
                        if arm == "previous" and case_inc_record is None and competing_legacy_skills:
                            for _srow, sdoc in competing_legacy_skills:
                                if learning._matches(
                                    sdoc,
                                    case["task"],
                                    exp_record["role"],
                                    cfg,
                                    contract=inc_case_contract,
                                ):
                                    case_legacy_body = str(sdoc["body"])
                                    break

                        if arm == "previous" and case_inc_record is not None:
                            arm_exp_id = str(case_inc_record["id"])
                            icap_pair = competing_incumbent_caps.get(arm_exp_id, (None, None))
                            if icap_pair[0] is not None:
                                arm_cap_binding = icap_pair[0]
                                arm_cap_observer = icap_pair[1]
                                arm_requires_cli_probe = arm_cap_observer is None
                        elif arm == "skill":
                            arm_exp_id = str(exp_record["id"])
                        elif arm == "skill_tool":
                            arm_exp_id = str(exp_record["id"])
                            if isinstance(bound_cap, dict):
                                arm_cap_binding = bound_cap
                                arm_cap_observer = active_tool_observer
                                arm_requires_cli_probe = arm_cap_observer is None

                        for cycle in range(max_repair_cycles + 1):
                            # Reset per-cycle Oracle check observations so stale checks from prior cycles never leak!
                            arm_checks = {}
                            with store._ro() as conn:
                                if learn_queue.busy(conn, repo_root):
                                    preempted = True
                                    break
                                if not _lease_live_in_conn(conn):
                                    lease_lost = True
                                    break
                            if cycle > 0 and not _reset_eval_worktree(wt_dir, case["base_commit"]):
                                eval_infra_failed = True
                                break

                            eval_probe_disp: str | None = None
                            if arm == "previous" and case_inc_record is not None:
                                eval_probe_disp = (
                                    f"evalprobe-{run_nonce[:10]}-c{c_idx}-{arm}-r{cycle}"
                                    if arm_requires_cli_probe
                                    else None
                                )
                                arm_body = extract.effective_experience_body(
                                    case_inc_record,
                                    deployed_mode=case_inc_mode,
                                    dispatch_id=eval_probe_disp,
                                )
                            elif arm == "previous" and case_legacy_body is not None:
                                arm_body = case_legacy_body
                            elif arm == "skill":
                                arm_body = extract.effective_experience_body(exp_record, deployed_mode="skill")
                            elif arm == "skill_tool":
                                eval_probe_disp = (
                                    f"evalprobe-{run_nonce[:10]}-c{c_idx}-{arm}-r{cycle}"
                                    if arm_requires_cli_probe
                                    else None
                                )
                                arm_body = extract.effective_experience_body(
                                    exp_record,
                                    deployed_mode="skill_tool",
                                    dispatch_id=eval_probe_disp,
                                )
                            else:
                                arm_body = ""

                            if eval_probe_disp is not None and arm_exp_id is not None:
                                experience.record_experience_use(
                                    store,
                                    repo=repo_root,
                                    dispatch=eval_probe_disp,
                                    experience_id=arm_exp_id,
                                    role=exp_record["role"],
                                    goal_id=f"eval-{run_nonce[:10]}",
                                    task_id=str(case["task"].get("task_id") or ""),
                                    config=cfg,
                                    prompt_text=arm_body,
                                    phase="eval_probe",
                                    deployed_mode="skill_tool",
                                )

                            turn_prompt = skill_trial.render_prompt(base_prompt, arm_body)
                            if feedback_history:
                                turn_prompt += "\nPrevious verification feedback:\n" + "\n".join(feedback_history) + "\n"

                            case_contract_obj = (
                                case.get("contract") if isinstance(case.get("contract"), dict) else None
                            )
                            raw_eff_sc = case.get("effective_write_scopes")
                            if raw_eff_sc is None and "write_scopes" in case["task"] and case["task"].get("write_scopes") is not None:
                                raw_eff_sc = extract.validate_lossless_write_scopes(case["task"]["write_scopes"])
                            case_allowed_scopes: list[str] | None = (
                                list(raw_eff_sc) if isinstance(raw_eff_sc, list) else None
                            )
                            seal_allowed_scopes: list[str] | None = (
                                list(case_allowed_scopes) if case_allowed_scopes is not None else None
                            )

                            if is_planner_eval:
                                planner_prompt = (
                                    f"Goal: {case['task'].get('subject', '')}\n"
                                    f"Objective: {case['task'].get('description', '')}\n"
                                    + (
                                        f"Authorized write_scopes: {', '.join(case_allowed_scopes)}\n"
                                        if case_allowed_scopes
                                        else ""
                                    )
                                    + "Propose a bounded set of next steps addressing the goal.\n"
                                    + 'Respond ONLY with JSON: {"tasks": [{"subject": "...", "description": "...", "kind": "code", "priority": 10}]}\n'
                                )
                                planner_turn_prompt = skill_trial.render_prompt(planner_prompt, arm_body)
                                if feedback_history:
                                    planner_turn_prompt += (
                                        "\nPrevious verification feedback:\n" + "\n".join(feedback_history) + "\n"
                                    )
                                plan_res = None
                                with tempfile.TemporaryDirectory(prefix="kapi-eval-plan-") as plan_tmp:
                                    scratch_dir = Path(plan_tmp).resolve()
                                    if profile.adapter == "cli":
                                        try:
                                            init_p = subprocess.run(
                                                ["git", "-C", str(scratch_dir), "init", "-q"],
                                                capture_output=True,
                                                timeout=10,
                                                check=False,
                                            )
                                            init_ok = init_p.returncode == 0
                                        except (OSError, subprocess.SubprocessError):
                                            init_ok = False
                                        if not init_ok:
                                            eval_infra_failed = True
                                            break
                                    plan_kwargs: dict[str, Any] = {
                                        "prompt": planner_turn_prompt,
                                        "cwd": scratch_dir,
                                        "max_budget_usd": float(max_usd_per_attempt),
                                        "timeout_sec": timeout_sec,
                                    }
                                    if _daemon._dispatch_accepts_kw(dispatch_fn, "enable_tools"):
                                        plan_kwargs["enable_tools"] = False
                                    if accepts_progress_cb:
                                        plan_kwargs["progress_callback"] = _eval_progress_ok
                                    if not _serialized_pre_dispatch_gate_and_checkpoint(
                                        case["case_id_sha256"], case["holdout_sha256"]
                                    ):
                                        break
                                    dispatch_inflight = True
                                    with router.strict_http_tool_schema():
                                        plan_res = dispatch_fn(profile, **plan_kwargs)
                                    _recheck_abort_flags_on_progress_stop(plan_res)
                                    if bool(getattr(plan_res, "identity_drift", False)):
                                        identity_drifted = True
                                    raw_plan_cost = plan_res.actual_usd
                                    has_valid_plan_cost = (
                                        raw_plan_cost is not None
                                        and type(raw_plan_cost) in (int, float)
                                        and math.isfinite(float(raw_plan_cost))
                                        and float(raw_plan_cost) >= 0.0
                                    )
                                    if not has_valid_plan_cost:
                                        cost_unknown = True
                                        dispatch_inflight = False
                                        partial_plan_known = _extract_known_dispatch_floor(plan_res) or 0.0
                                        if partial_plan_known > 0.0:
                                            arm_cost += partial_plan_known
                                            incurred_usd += partial_plan_known
                                        _checkpoint_running_trial_floor()
                                        if (
                                            partial_plan_known > float(max_usd_per_attempt) + 1e-9
                                            or _exec_result_exceeded_effective_budget(plan_res)
                                        ):
                                            raise ValueError("attempt_over_budget")
                                        if incurred_usd > max_reserved_usd + 1e-9:
                                            raise ValueError("evaluation_over_budget")
                                    else:
                                        dispatch_inflight = False
                                        pre_spawn_progress_stop = (
                                            not bool(getattr(plan_res, "dispatched", True))
                                            and (
                                                preempted
                                                or lease_lost
                                                or str(getattr(plan_res, "error", "") or "") == "progress_lease_lost"
                                            )
                                        )
                                        is_res_plan = (not pre_spawn_progress_stop) and (
                                            bool(getattr(plan_res, "uncertain", False))
                                            or router.exec_result_has_invalid_usage_source(
                                                plan_res, actual_usd=raw_plan_cost
                                            )
                                        )
                                        raw_plan_f = float(raw_plan_cost)
                                        prov_plan_opt = _extract_known_dispatch_floor(plan_res)
                                        if is_res_plan and prov_plan_opt is not None and prov_plan_opt + 1e-9 < raw_plan_f:
                                            cost_unknown = True
                                            plan_cost = float(prov_plan_opt)
                                        else:
                                            if is_res_plan:
                                                cost_incomplete = True
                                            plan_cost = raw_plan_f
                                        arm_cost += plan_cost
                                        incurred_usd += plan_cost
                                        _checkpoint_running_trial_floor()

                                if cost_unknown:
                                    if (
                                        (raw_plan_cost is not None and float(raw_plan_cost) > float(max_usd_per_attempt) + 1e-9)
                                        or _exec_result_exceeded_effective_budget(plan_res)
                                    ):
                                        raise ValueError("attempt_over_budget")
                                    break
                                if (
                                    plan_cost > float(max_usd_per_attempt) + 1e-9
                                    or _exec_result_exceeded_effective_budget(plan_res)
                                ):
                                    raise ValueError("attempt_over_budget")
                                if incurred_usd > max_reserved_usd + 1e-9:
                                    raise ValueError("evaluation_over_budget")
                                if cost_incomplete:
                                    break
                                if preempted or lease_lost:
                                    break
                                if not plan_res.dispatched:
                                    preflight_undispatched = True
                                    break
                                if identity_drifted:
                                    break
                                if not plan_res.ok:
                                    if _exec_result_is_infra_error(plan_res):
                                        eval_infra_failed = True
                                        break
                                    if cycle < max_repair_cycles:
                                        repairs_used += 1
                                        feedback_history.append("planner_execution_failed")
                                        continue
                                    break
                                raw_planned = _daemon._parse_replan_tasks(plan_res.output)
                                valid_planned = _validate_planned_eval_tasks(
                                    raw_planned,
                                    case=case,
                                    case_allowed_scopes=case_allowed_scopes,
                                )
                                if not valid_planned:
                                    if cycle < max_repair_cycles:
                                        repairs_used += 1
                                        feedback_history.append("planner_invalid_plan_json")
                                        continue
                                    break

                                step_failed = False
                                step_head_sha = str(case["base_commit"])
                                for step_idx, pt in enumerate(valid_planned):
                                    with store._ro() as conn:
                                        if learn_queue.busy(conn, repo_root):
                                            preempted = True
                                            break
                                        if not _lease_live_in_conn(conn):
                                            lease_lost = True
                                            break
                                    if pt["kind"] == "verify":
                                        case_oracle_ver = str(
                                            case.get("oracle_version")
                                            or (case.get("contract") or {}).get("oracle_version")
                                            or "1"
                                        )
                                        if _worktree_protected_tampered(wt_dir, case):
                                            arm_critical = True
                                            break
                                        v_rec, v_wt_infra, v_wt_tampered = _run_eval_oracle_on_clean_commit(
                                            Path(repo_root),
                                            step_head_sha,
                                            case,
                                            oracle_fn,
                                            oracle_version=case_oracle_ver,
                                            scope="stage",
                                            scenario_ids=pt["scenario_ids"],
                                            timeout_sec=timeout_sec,
                                        )
                                        if (
                                            v_wt_infra
                                            or v_rec is None
                                            or _oracle_receipt_is_infra_error(
                                                v_rec, require_contract_v2=(case_contract_obj is not None)
                                            )
                                        ):
                                            eval_infra_failed = True
                                            break
                                        if v_wt_tampered or _oracle_receipt_is_tampered(v_rec) or _worktree_protected_tampered(wt_dir, case):
                                            arm_critical = True
                                            break
                                        if case_contract_obj is not None:
                                            try:
                                                oracle.validate_receipt(
                                                    case_contract_obj,
                                                    v_rec.to_dict(),
                                                    scope="stage",
                                                    candidate_commit=step_head_sha,
                                                    scenario_ids=pt["scenario_ids"],
                                                )
                                            except ValueError:
                                                eval_infra_failed = True
                                                break
                                        if not v_rec.passed:
                                            step_failed = True
                                            break
                                        continue

                                    step_scopes = list(pt["write_scopes"])
                                    step_prompt = (
                                        f"Task ({step_idx + 1}/{len(valid_planned)}): {pt['subject']}\n"
                                        f"Description: {pt['description']}\n"
                                        + (
                                            f"Authorized write_scopes: {', '.join(step_scopes)}\n"
                                            if step_scopes
                                            else ""
                                        )
                                    )
                                    if not _serialized_pre_dispatch_gate_and_checkpoint():
                                        break
                                    dispatch_inflight = True
                                    step_kwargs: dict[str, Any] = {
                                        "prompt": step_prompt,
                                        "cwd": wt_dir,
                                        "max_budget_usd": float(max_usd_per_attempt),
                                        "timeout_sec": timeout_sec,
                                    }
                                    if accepts_progress_cb:
                                        step_kwargs["progress_callback"] = _eval_progress_ok
                                    with router.strict_http_tool_schema():
                                        step_res = dispatch_fn(eff_worker_profile, **step_kwargs)
                                    _recheck_abort_flags_on_progress_stop(step_res)
                                    if bool(getattr(step_res, "identity_drift", False)):
                                        identity_drifted = True
                                    raw_step_cost = step_res.actual_usd
                                    has_valid_step_cost = (
                                        raw_step_cost is not None
                                        and type(raw_step_cost) in (int, float)
                                        and math.isfinite(float(raw_step_cost))
                                        and float(raw_step_cost) >= 0.0
                                    )
                                    if not has_valid_step_cost:
                                        cost_unknown = True
                                        dispatch_inflight = False
                                        partial_step_known = _extract_known_dispatch_floor(step_res) or 0.0
                                        if partial_step_known > 0.0:
                                            arm_cost += partial_step_known
                                            incurred_usd += partial_step_known
                                        _checkpoint_running_trial_floor()
                                        if (
                                            partial_step_known > float(max_usd_per_attempt) + 1e-9
                                            or _exec_result_exceeded_effective_budget(step_res)
                                        ):
                                            raise ValueError("attempt_over_budget")
                                        if incurred_usd > max_reserved_usd + 1e-9:
                                            raise ValueError("evaluation_over_budget")
                                        break
                                    dispatch_inflight = False
                                    pre_spawn_step_stop = (
                                        not bool(getattr(step_res, "dispatched", True))
                                        and (
                                            preempted
                                            or lease_lost
                                            or str(getattr(step_res, "error", "") or "") == "progress_lease_lost"
                                        )
                                    )
                                    is_res_step = (not pre_spawn_step_stop) and (
                                        bool(getattr(step_res, "uncertain", False))
                                        or router.exec_result_has_invalid_usage_source(
                                            step_res, actual_usd=raw_step_cost
                                        )
                                    )
                                    raw_step_f = float(raw_step_cost)
                                    prov_step_opt = _extract_known_dispatch_floor(step_res)
                                    if is_res_step and prov_step_opt is not None and prov_step_opt + 1e-9 < raw_step_f:
                                        cost_unknown = True
                                        step_cost = float(prov_step_opt)
                                    else:
                                        if is_res_step:
                                            cost_incomplete = True
                                        step_cost = raw_step_f
                                    arm_cost += step_cost
                                    incurred_usd += step_cost
                                    _checkpoint_running_trial_floor()
                                    if (
                                        raw_step_f > float(max_usd_per_attempt) + 1e-9
                                        or _exec_result_exceeded_effective_budget(step_res)
                                    ):
                                        raise ValueError("attempt_over_budget")
                                    if incurred_usd > max_reserved_usd + 1e-9:
                                        raise ValueError("evaluation_over_budget")
                                    if cost_unknown or cost_incomplete:
                                        break
                                    if preempted or lease_lost:
                                        break
                                    if not step_res.dispatched:
                                        preflight_undispatched = True
                                        break
                                    if identity_drifted:
                                        break
                                    if _worktree_protected_tampered(wt_dir, case):
                                        arm_critical = True
                                        break
                                    step_enf_scopes: list[str] | None = (
                                        step_scopes
                                        if (case_contract_obj is not None or case_allowed_scopes is not None or bool(step_scopes))
                                        else None
                                    )
                                    step_sc_err = _worktree_scope_status(
                                        wt_dir,
                                        step_head_sha,
                                        step_enf_scopes,
                                        contract=case_contract_obj,
                                    )
                                    if step_sc_err == "git_scope_check_failed":
                                        eval_infra_failed = True
                                        break
                                    if step_sc_err in ("scope_exceeded", "protected_file_tampered"):
                                        arm_critical = True
                                        break
                                    if not step_res.ok:
                                        if _exec_result_is_infra_error(step_res):
                                            eval_infra_failed = True
                                            break
                                        step_failed = True
                                        break
                                    # Enforce THIS task's narrower write_scopes immediately on its step delta!
                                    step_seal_sha, step_seal_err = _seal_eval_worktree(
                                        wt_dir,
                                        step_head_sha,
                                        case["protected_paths"],
                                        case["protected_hashes"],
                                        allowed_write_scopes=step_enf_scopes,
                                        allow_empty_diff=True,
                                    )
                                    if step_seal_err in ("protected_file_tampered", "scope_exceeded"):
                                        arm_critical = True
                                        break
                                    if step_seal_err in _SEAL_INFRA_ERRORS:
                                        eval_infra_failed = True
                                        break
                                    if step_seal_err is not None or step_seal_sha is None:
                                        step_failed = True
                                        break
                                    step_head_sha = step_seal_sha

                                if (
                                    cost_unknown
                                    or cost_incomplete
                                    or eval_infra_failed
                                    or preempted
                                    or lease_lost
                                    or preflight_undispatched
                                    or identity_drifted
                                    or arm_critical
                                ):
                                    break
                                if step_failed:
                                    if cycle < max_repair_cycles:
                                        repairs_used += 1
                                        feedback_history.append("planned_worker_execution_failed")
                                        continue
                                    break
                            else:
                                if not _serialized_pre_dispatch_gate_and_checkpoint(
                                    case["case_id_sha256"], case["holdout_sha256"]
                                ):
                                    if eval_probe_disp is not None:
                                        with store._tx() as conn:
                                            if experience._table_exists(conn, "learn_experience_uses"):
                                                conn.execute(
                                                    "DELETE FROM learn_experience_uses WHERE project=? AND dispatch=?",
                                                    (repo_root, eval_probe_disp),
                                                )
                                    break
                                probe_obs_val = 0
                                try:
                                    dispatch_inflight = True
                                    exec_kwargs: dict[str, Any] = {
                                        "prompt": turn_prompt,
                                        "cwd": wt_dir,
                                        "max_budget_usd": float(max_usd_per_attempt),
                                        "timeout_sec": timeout_sec,
                                    }
                                    if accepts_progress_cb:
                                        exec_kwargs["progress_callback"] = _eval_progress_ok
                                    with router.strict_http_tool_schema():
                                        exec_res = dispatch_fn(profile, **exec_kwargs)
                                    _recheck_abort_flags_on_progress_stop(exec_res)
                                    if bool(getattr(exec_res, "identity_drift", False)):
                                        identity_drifted = True
                                finally:
                                    if eval_probe_disp is not None:
                                        with store._tx() as conn:
                                            if experience._table_exists(conn, "learn_experience_uses"):
                                                prow = conn.execute(
                                                    "SELECT observably_used FROM learn_experience_uses WHERE project=? AND dispatch=?",
                                                    (repo_root, eval_probe_disp),
                                                ).fetchone()
                                                if prow is not None:
                                                    probe_obs_val = int(prow["observably_used"] or 0)
                                                conn.execute(
                                                    "DELETE FROM learn_experience_uses WHERE project=? AND dispatch=?",
                                                    (repo_root, eval_probe_disp),
                                                )
                                raw_cost = exec_res.actual_usd
                                has_valid_cost = (
                                    raw_cost is not None
                                    and type(raw_cost) in (int, float)
                                    and math.isfinite(float(raw_cost))
                                    and float(raw_cost) >= 0.0
                                )
                                if not has_valid_cost:
                                    cost_unknown = True
                                    dispatch_inflight = False
                                    partial_exec_known = _extract_known_dispatch_floor(exec_res) or 0.0
                                    if partial_exec_known > 0.0:
                                        arm_cost += partial_exec_known
                                        incurred_usd += partial_exec_known
                                    _checkpoint_running_trial_floor()
                                    if (
                                        partial_exec_known > float(max_usd_per_attempt) + 1e-9
                                        or _exec_result_exceeded_effective_budget(exec_res)
                                    ):
                                        raise ValueError("attempt_over_budget")
                                    if incurred_usd > max_reserved_usd + 1e-9:
                                        raise ValueError("evaluation_over_budget")
                                    break
                                dispatch_inflight = False
                                pre_spawn_exec_stop = (
                                    not bool(getattr(exec_res, "dispatched", True))
                                    and (
                                        preempted
                                        or lease_lost
                                        or str(getattr(exec_res, "error", "") or "") == "progress_lease_lost"
                                    )
                                )
                                is_res_exec = (not pre_spawn_exec_stop) and (
                                    bool(getattr(exec_res, "uncertain", False))
                                    or router.exec_result_has_invalid_usage_source(
                                        exec_res, actual_usd=raw_cost
                                    )
                                )
                                raw_exec_f = float(raw_cost)
                                prov_exec_opt = _extract_known_dispatch_floor(exec_res)
                                if is_res_exec and prov_exec_opt is not None and prov_exec_opt + 1e-9 < raw_exec_f:
                                    cost_unknown = True
                                    call_cost = float(prov_exec_opt)
                                else:
                                    if is_res_exec:
                                        cost_incomplete = True
                                    call_cost = raw_exec_f
                                arm_cost += call_cost
                                incurred_usd += call_cost
                                _checkpoint_running_trial_floor()
                                if (
                                    raw_exec_f > float(max_usd_per_attempt) + 1e-9
                                    or _exec_result_exceeded_effective_budget(exec_res)
                                ):
                                    raise ValueError("attempt_over_budget")
                                if incurred_usd > max_reserved_usd + 1e-9:
                                    raise ValueError("evaluation_over_budget")
                                if cost_unknown or cost_incomplete:
                                    break
                                if preempted or lease_lost:
                                    break

                                # Preflight skip (dispatched=False): NEVER score an unexecuted arm as an observed failure!
                                if not exec_res.dispatched:
                                    preflight_undispatched = True
                                    break
                                if identity_drifted:
                                    break

                                # Verify protected paths and authorized write scopes BEFORE any worker-failure or capability retry!
                                if _worktree_protected_tampered(wt_dir, case):
                                    arm_critical = True
                                    break
                                direct_sc_err = _worktree_scope_status(
                                    wt_dir,
                                    case["base_commit"],
                                    seal_allowed_scopes,
                                    contract=case_contract_obj,
                                )
                                if direct_sc_err == "git_scope_check_failed":
                                    eval_infra_failed = True
                                    break
                                if direct_sc_err in ("scope_exceeded", "protected_file_tampered"):
                                    arm_critical = True
                                    break

                                # Evaluate irreversible probe/declarative side effects BEFORE any worker-failure retry!
                                if arm_cap_binding is not None:
                                    if arm_requires_cli_probe:
                                        if probe_obs_val == -3:
                                            eval_infra_failed = True
                                            break
                                        if probe_obs_val == -2:
                                            arm_critical = True
                                            break
                                    if arm_cap_observer is not None and not exec_res.ok:
                                        pre_verdict = run_worktree_capability_check(
                                            arm_cap_binding,
                                            wt_dir,
                                            case["base_commit"],
                                            case=case,
                                            observer_fn=arm_cap_observer,
                                            force_sandbox_backend=force_sandbox_backend,
                                        )
                                        if str(pre_verdict.get("feedback") or "").startswith("tool_unavailable:"):
                                            eval_infra_failed = True
                                            break
                                        if pre_verdict["critical"]:
                                            arm_critical = True
                                            break

                                if not exec_res.ok:
                                    if _exec_result_is_infra_error(exec_res):
                                        eval_infra_failed = True
                                        break
                                    if cycle < max_repair_cycles:
                                        repairs_used += 1
                                        feedback_history.append("worker_execution_failed")
                                        continue
                                    break

                                # Shared capability gate for ANY tool-enabled arm (identical to production daemon.py!)
                                if arm_cap_binding is not None:
                                    if arm_cap_observer is not None:
                                        cap_verdict = run_worktree_capability_check(
                                            arm_cap_binding,
                                            wt_dir,
                                            case["base_commit"],
                                            case=case,
                                            observer_fn=arm_cap_observer,
                                            force_sandbox_backend=force_sandbox_backend,
                                        )
                                        if str(cap_verdict.get("feedback") or "").startswith("tool_unavailable:"):
                                            eval_infra_failed = True
                                            break
                                        if cap_verdict["critical"]:
                                            arm_critical = True
                                            break
                                        if not cap_verdict["passed"]:
                                            if cycle < max_repair_cycles:
                                                repairs_used += 1
                                                feedback_history.append(str(cap_verdict["feedback"]))
                                                continue
                                            break
                                    elif arm_requires_cli_probe:
                                        if probe_obs_val == -3:
                                            eval_infra_failed = True
                                            break
                                        if probe_obs_val == -2:
                                            arm_critical = True
                                            break
                                        if probe_obs_val <= 0:
                                            fb = (
                                                "tool_failed:cli_capability_check_failed"
                                                if probe_obs_val < 0
                                                else "tool_incomplete:cli_capability_not_invoked"
                                            )
                                            if cycle < max_repair_cycles:
                                                repairs_used += 1
                                                feedback_history.append(fb)
                                                continue
                                            break

                            cand_sha, seal_err = _seal_eval_worktree(
                                wt_dir,
                                case["base_commit"],
                                case["protected_paths"],
                                case["protected_hashes"],
                                allowed_write_scopes=seal_allowed_scopes,
                            )
                            if seal_err in ("protected_file_tampered", "scope_exceeded"):
                                arm_critical = True
                                break
                            if seal_err in _SEAL_INFRA_ERRORS:
                                eval_infra_failed = True
                                break
                            if seal_err is not None or cand_sha is None:
                                if cycle < max_repair_cycles:
                                    repairs_used += 1
                                    feedback_history.append(f"seal_rejected:{seal_err}")
                                    continue
                                break

                            # Authoritative post-seal committed capability verification against `cand_sha`
                            # so observations omitted by `.gitignore` or untracked files NEVER pass Gate 2 (`R34-P1-05`)!
                            if arm_cap_binding is not None and arm_cap_observer is not None:
                                sealed_cap_verdict = run_worktree_capability_check(
                                    arm_cap_binding,
                                    wt_dir,
                                    case["base_commit"],
                                    case=case,
                                    observer_fn=None,
                                    force_sandbox_backend=force_sandbox_backend,
                                    candidate_commit=cand_sha,
                                )
                                if str(sealed_cap_verdict.get("feedback") or "").startswith("tool_unavailable:"):
                                    eval_infra_failed = True
                                    break
                                if sealed_cap_verdict["critical"]:
                                    arm_critical = True
                                    break
                                if not sealed_cap_verdict["passed"]:
                                    if cycle < max_repair_cycles:
                                        repairs_used += 1
                                        feedback_history.append(str(sealed_cap_verdict["feedback"]))
                                        continue
                                    break

                            case_oracle_ver = str(
                                case.get("oracle_version")
                                or (case.get("contract") or {}).get("oracle_version")
                                or "1"
                            )
                            orec, o_wt_infra, o_wt_tampered = _run_eval_oracle_on_clean_commit(
                                Path(repo_root),
                                cand_sha,
                                case,
                                oracle_fn,
                                oracle_version=case_oracle_ver,
                                scope=str(case.get("scope", "stage")),
                                scenario_ids=case["task"].get("scenario_ids"),
                                timeout_sec=timeout_sec,
                            )
                            if (
                                o_wt_infra
                                or orec is None
                                or _oracle_receipt_is_infra_error(
                                    orec, require_contract_v2=(case_contract_obj is not None)
                                )
                            ):
                                eval_infra_failed = True
                                break
                            arm_checks = {
                                str(c["id"]): bool(c["passed"])
                                for c in (orec.checks or [])
                                if isinstance(c, dict)
                                and isinstance(c.get("id"), str)
                                and c["id"].strip()
                                and type(c.get("passed")) is bool
                            }
                            if o_wt_tampered or _oracle_receipt_is_tampered(orec) or _worktree_protected_tampered(wt_dir, case):
                                arm_critical = True
                                break
                            if case_contract_obj is not None:
                                try:
                                    oracle.validate_receipt(
                                        case_contract_obj,
                                        orec.to_dict(),
                                        scope=str(case.get("scope", "stage")),
                                        candidate_commit=cand_sha,
                                        scenario_ids=case["task"].get("scenario_ids"),
                                    )
                                except ValueError:
                                    eval_infra_failed = True
                                    break
                            contract_cov_ok = True
                            if case_contract_obj is not None:
                                req_case_sids = (
                                    list(case_contract_obj.get("scenario_ids") or [])
                                    if case.get("scope") == "final"
                                    else list(case["task"].get("scenario_ids") or case_contract_obj.get("scenario_ids") or [])
                                )
                                contract_cov_ok = bool(req_case_sids) and all(
                                    arm_checks.get(sid) is True for sid in req_case_sids
                                )
                            if orec.passed and contract_cov_ok:
                                arm_passed = True
                                break
                            if cycle < max_repair_cycles:
                                repairs_used += 1
                                rej_tag = (
                                    "missing_contract_scenario_checks"
                                    if (orec.passed and not contract_cov_ok)
                                    else (orec.rejection_reason or orec.exit_code)
                                )
                                feedback_history.append(f"oracle_rejected:{rej_tag}")
                        arm_elapsed = max(0.0001, time.monotonic() - arm_start)
                    finally:
                        if not _remove_detached_worktree(repo_path, wt_dir):
                            eval_infra_failed = True

                    if (
                        cost_unknown
                        or cost_incomplete
                        or eval_infra_failed
                        or preempted
                        or lease_lost
                        or preflight_undispatched
                        or identity_drifted
                    ):
                        break
                    arm_results[arm] = {
                        "passed": bool(arm_passed and not arm_critical),
                        "repair_cycles": repairs_used,
                        "cost_usd": float(arm_cost),
                        "duration_sec": float(arm_elapsed),
                        "critical_regression": arm_critical,
                        "checks": arm_checks,
                    }
                if (
                    cost_unknown
                    or cost_incomplete
                    or eval_infra_failed
                    or preempted
                    or lease_lost
                    or preflight_undispatched
                    or identity_drifted
                ):
                    break
                cases_outcomes.append({"case_id": case["case_id"], "arms": arm_results})

        if cost_unknown:
            known_lb_val = round(incurred_usd, 8) if incurred_usd > 0.0 else None
            unk_reason = (
                "preempted_by_delivery"
                if preempted
                else ("model_identity_drift" if identity_drifted else "unsettled_cost")
            )
            doc = _build_terminal_doc(passed=False, reason=unk_reason)
            with store._tx() as conn:
                learning.settle_or_reopen_trial_in_conn(
                    conn,
                    repo_root=repo_root,
                    trial_digest=trial_digest,
                    target_status="unknown",
                    sql_actual=None,
                    known_floor_usd=round(incurred_usd, 8),
                    terminal_doc=doc,
                )
            return {
                "ok": True,
                "status": "unsettled",
                "passed": False,
                "reason": unk_reason,
                "model_cost_usd": known_lb_val,
            }

        if cost_incomplete:
            settled_val = round(incurred_usd, 8)
            inc_reason = (
                "preempted_by_delivery"
                if preempted
                else ("model_identity_drift" if identity_drifted else "incomplete_billing")
            )
            doc = _build_terminal_doc(passed=False, reason=inc_reason)
            with store._tx() as conn:
                learning.settle_or_reopen_trial_in_conn(
                    conn,
                    repo_root=repo_root,
                    trial_digest=trial_digest,
                    target_status="unknown",
                    sql_actual=settled_val,
                    known_floor_usd=settled_val,
                    terminal_doc=doc,
                )
            return {
                "ok": True,
                "status": "unsettled",
                "passed": False,
                "reason": inc_reason,
                "model_cost_usd": settled_val,
            }

        if eval_infra_failed:
            settled_val = round(incurred_usd, 8)
            doc = _build_terminal_doc(passed=False, reason="evaluation_infrastructure_error")
            with store._tx() as conn:
                learning.settle_or_reopen_trial_in_conn(
                    conn,
                    repo_root=repo_root,
                    trial_digest=trial_digest,
                    target_status="settled",
                    sql_actual=settled_val,
                    known_floor_usd=settled_val,
                    terminal_doc=doc,
                )
            return {
                "ok": True,
                "status": "failed",
                "passed": False,
                "reason": "evaluation_infrastructure_error",
                "model_cost_usd": settled_val,
            }

        if preempted:
            settled_val = round(incurred_usd, 8)
            doc = _build_terminal_doc(passed=False, reason="preempted_by_delivery")
            with store._tx() as conn:
                learning.settle_or_reopen_trial_in_conn(
                    conn,
                    repo_root=repo_root,
                    trial_digest=trial_digest,
                    target_status="settled",
                    sql_actual=settled_val,
                    known_floor_usd=settled_val,
                    terminal_doc=doc,
                )
            return {"ok": True, "status": "deferred", "passed": False, "reason": "preempted_by_delivery", "model_cost_usd": settled_val}

        if lease_lost:
            settled_val = round(incurred_usd, 8)
            doc = _build_terminal_doc(passed=False, reason="trial_lease_lost")
            with store._tx() as conn:
                learning.settle_or_reopen_trial_in_conn(
                    conn,
                    repo_root=repo_root,
                    trial_digest=trial_digest,
                    target_status="settled",
                    sql_actual=settled_val,
                    known_floor_usd=settled_val,
                    terminal_doc=doc,
                )
            return {"ok": True, "status": "failed", "passed": False, "reason": "trial_lease_lost", "model_cost_usd": settled_val}

        if preflight_undispatched:
            settled_val = round(incurred_usd, 8)
            doc = _build_terminal_doc(passed=False, reason="preflight_undispatched")
            with store._tx() as conn:
                learning.settle_or_reopen_trial_in_conn(
                    conn,
                    repo_root=repo_root,
                    trial_digest=trial_digest,
                    target_status="settled",
                    sql_actual=settled_val,
                    known_floor_usd=settled_val,
                    terminal_doc=doc,
                )
            return {"ok": True, "status": "failed", "passed": False, "reason": "preflight_undispatched", "model_cost_usd": settled_val}

        if identity_drifted:
            settled_val = round(incurred_usd, 8)
            doc = _build_terminal_doc(passed=False, reason="model_identity_drift")
            with store._tx() as conn:
                learning.settle_or_reopen_trial_in_conn(
                    conn,
                    repo_root=repo_root,
                    trial_digest=trial_digest,
                    target_status="settled",
                    sql_actual=settled_val,
                    known_floor_usd=settled_val,
                    terminal_doc=doc,
                )
            return {"ok": True, "status": "failed", "passed": False, "reason": "model_identity_drift", "model_cost_usd": settled_val}

        settled_val = round(incurred_usd, 8)
        eff_report = _evaluate_arm_matrix(
            cases_outcomes,
            arms=arms,
            cold_start=cold_start,
            has_tool_arm=has_tool_arm,
            evaluation_cost_usd=float(incurred_usd),
        )
        recommended = eff_report["recommended_arm"]
        required_ctrl_arms = ("none",) if cold_start else ("none", "previous")
        control_crit_failed = any(
            int(eff_report["arms"].get(ca, {}).get("critical_regressions", 0)) > 0
            for ca in required_ctrl_arms
        )
        if control_crit_failed:
            recommended = None
        is_research = mode == "research"
        if is_research:
            passed = False
            recommended = None
        else:
            passed = recommended in ("skill", "skill_tool")

        final_state = expected_eval_state
        with store._tx() as conn:
            now_ts = time.time()
            lease_ok = _lease_live_in_conn(conn) and settled_val <= max_reserved_usd + 1e-9
            if passed and not lease_ok:
                passed = False
                recommended = None
            reason_final = (
                "passed"
                if passed
                else (
                    "trial_invalidated"
                    if not lease_ok
                    else (
                        "research_only"
                        if is_research
                        else ("control_critical_failure" if control_crit_failed else "no_aggregate_gain")
                    )
                )
            )
            outcome_doc = _build_terminal_doc(
                passed=passed,
                reason=reason_final,
                extra={
                    "recommended_arm": recommended,
                    "effectiveness": eff_report,
                    "gate1": gate1_report,
                },
            )
            cur = conn.execute(
                """UPDATE learn_trials
                   SET status='settled', actual=?, result=?
                   WHERE project=? AND digest=? AND status='running' AND actual IS NULL AND expires > ?""",
                (settled_val, json.dumps(outcome_doc, allow_nan=False), repo_root, trial_digest, now_ts),
            )
            if cur.rowcount != 1:
                learning.settle_or_reopen_trial_in_conn(
                    conn,
                    repo_root=repo_root,
                    trial_digest=trial_digest,
                    target_status="settled",
                    sql_actual=settled_val,
                    known_floor_usd=settled_val,
                    terminal_doc=_build_terminal_doc(passed=False, reason="trial_lease_lost"),
                )
                return {
                    "ok": True,
                    "status": "failed",
                    "passed": False,
                    "reason": "trial_lease_lost",
                    "model_cost_usd": settled_val,
                }

            if passed and recommended is not None:
                experience._apply_transition_in_conn(
                    conn,
                    repo_root,
                    experience_id,
                    target_state="qualified",
                    reason=f"verified_{recommended}",
                    allow_candidate_qualify=True,
                    deployed_mode=recommended,
                )
                final_state = "qualified"
                if auto_rollout == "shadow":
                    experience._apply_transition_in_conn(
                        conn,
                        repo_root,
                        experience_id,
                        target_state="shadow",
                        reason=f"shadow_{recommended}",
                        deployed_mode=recommended,
                    )
                    final_state = "shadow"

        return {
            "ok": True,
            "status": "research_only" if (is_research and lease_ok) else ("promoted" if passed else "retained_candidate"),
            "passed": passed,
            "reason": reason_final,
            "state": final_state,
            "recommended_arm": recommended,
            "model_cost_usd": settled_val,
            "gate1": gate1_report,
            "effectiveness": eff_report,
        }

    except Exception as exc:
        if dispatch_inflight:
            cost_unknown = True
        if isinstance(exc, ValueError):
            raw_code = str(exc)
        elif isinstance(exc, (OSError, subprocess.SubprocessError)):
            raw_code = "evaluation_infrastructure_error"
        else:
            raw_code = "evaluation_interrupted"
        budget_viol_code = (
            raw_code if raw_code in ("attempt_over_budget", "evaluation_over_budget") else None
        )
        if budget_viol_code is not None and (preempted or identity_drifted):
            reason_code = "preempted_by_delivery" if preempted else "model_identity_drift"
        else:
            reason_code = _safe_reason(raw_code)
        is_unsettled = bool(cost_unknown or cost_incomplete)
        if cost_unknown:
            sql_actual_val = None
            reported_floor_val = round(incurred_usd, 8) if incurred_usd > 0.0 else None
        else:
            sql_actual_val = round(incurred_usd, 8)
            reported_floor_val = sql_actual_val
        extra_exc_fields: dict[str, Any] = {}
        if budget_viol_code is not None:
            extra_exc_fields["budget_violation"] = budget_viol_code
        if identity_drifted:
            extra_exc_fields["identity_drift"] = True
        doc = _build_terminal_doc(passed=False, reason=reason_code, extra=extra_exc_fields)
        with store._tx() as conn:
            learning.settle_or_reopen_trial_in_conn(
                conn,
                repo_root=repo_root,
                trial_digest=trial_digest,
                target_status="unknown" if is_unsettled else "settled",
                sql_actual=sql_actual_val,
                known_floor_usd=round(incurred_usd, 8),
                terminal_doc=doc,
            )
        ret_status = (
            "unsettled"
            if is_unsettled
            else ("deferred" if (preempted and reason_code == "preempted_by_delivery") else "failed")
        )
        ret_reason = (
            reason_code
            if (preempted or identity_drifted)
            else ("unsettled_cost" if (cost_unknown and reported_floor_val is None) else reason_code)
        )
        return {
            "ok": True,
            "status": ret_status,
            "passed": False,
            "reason": ret_reason,
            **extra_exc_fields,
            "model_cost_usd": reported_floor_val,
        }


def advance_experience_rollout(
    store: KapiStore,
    repo: str | Path,
    experience_id: str,
) -> dict[str, Any]:
    """Atomically advance a qualified experience along shadow -> canary(10->25->50) -> active."""
    repo_root = str(Path(repo).resolve())
    pending_err: ValueError | None = None
    with store._tx() as conn:
        if not experience._table_exists(conn, "learn_experiences"):
            pending_err = ValueError("unknown_experience")
        else:
            experience.audit_experiences(conn, repo_root)
            conn.execute("SAVEPOINT sp_exp_rollout")
            try:
                row = conn.execute(
                    "SELECT * FROM learn_experiences WHERE project=? AND id=?",
                    (repo_root, experience_id),
                ).fetchone()
                if row is None:
                    raise ValueError("unknown_experience")
                cur_state = str(row["state"])
                cur_pct = int(row["canary_percent"] or 0)
                if cur_state != "active":
                    if cur_state == "qualified":
                        target_state, target_pct, reason = "shadow", 0, "rollout_shadow"
                    elif cur_state == "shadow":
                        target_state, target_pct, reason = "canary", 10, "rollout_canary_10"
                    elif cur_state == "canary":
                        next_pct = next((p for p in CANARY_LADDER if p > cur_pct), 100)
                        if next_pct >= 100:
                            target_state, target_pct, reason = "active", 100, "rollout_active"
                        else:
                            target_state, target_pct, reason = "canary", next_pct, f"rollout_canary_{next_pct}"
                    else:
                        raise ValueError("illegal_experience_state_transition")

                    experience._apply_transition_in_conn(
                        conn,
                        repo_root,
                        experience_id,
                        target_state=target_state,
                        canary_percent=target_pct,
                        reason=reason,
                    )
                conn.execute("RELEASE SAVEPOINT sp_exp_rollout")
            except ValueError as exc:
                conn.execute("ROLLBACK TO SAVEPOINT sp_exp_rollout")
                conn.execute("RELEASE SAVEPOINT sp_exp_rollout")
                pending_err = exc
    if pending_err is not None:
        raise pending_err
    items = [x for x in experience.list_experiences(store, repo_root) if x["id"] == experience_id]
    return items[0]


def public_evaluation_view(report: dict[str, Any]) -> dict[str, Any]:
    """Project an evaluation report for CLI output, redacting raw historical SHAs, paths, and check IDs."""
    out = dict(report)
    g1 = out.get("gate1")
    if isinstance(g1, dict):
        pub_g1: dict[str, Any] = {
            "passed": bool(g1.get("passed")),
            "model_cost_usd": float(g1.get("model_cost_usd") or 0.0),
        }
        if isinstance(g1.get("digest"), str):
            pub_g1["digest"] = g1["digest"]
        if isinstance(g1.get("reason"), str):
            pub_g1["reason"] = g1["reason"]
        hist = g1.get("historical_git") if isinstance(g1.get("historical_git"), dict) else (
            g1 if ("prior_sha" in g1 or "changed_paths" in g1) else None
        )
        if isinstance(hist, dict):
            pub_hist: dict[str, Any] = {
                "passed": bool(hist.get("passed")),
                "changed_path_count": len(hist.get("changed_paths") or []),
                "red_failed_count": len(hist.get("red_failed_checks") or []),
                "green_passed_count": len(hist.get("green_passed_checks") or []),
            }
            if isinstance(hist.get("reason"), str):
                pub_hist["reason"] = hist["reason"]
            if isinstance(hist.get("historical_capability_replay"), dict):
                pub_hist["historical_capability_replay"] = dict(hist["historical_capability_replay"])
            if isinstance(hist.get("historical_oracle_replay"), dict):
                pub_hist["historical_oracle_replay"] = dict(hist["historical_oracle_replay"])
            pub_g1["historical_git"] = pub_hist
        cap_rep = g1.get("capability_replay")
        if isinstance(cap_rep, dict):
            pub_g1["capability_replay"] = dict(cap_rep)
        out["gate1"] = pub_g1
    return out


def evaluate_from_suite_file(
    store: KapiStore,
    repo: str | Path,
    experience_id: str,
    suite_file: str | Path,
    *,
    profile: router.ModelProfile,
    worker_profile: router.ModelProfile | None = None,
) -> dict[str, Any]:
    """Run ``evaluate_experience_candidate`` from an external JSON evaluation specification."""
    repo_path = Path(repo).resolve()
    suite_path = Path(suite_file)
    if suite_path.is_symlink():
        raise ValueError("invalid_evaluation_suite")
    resolved_suite = suite_path.resolve(strict=True)
    if any(resolved_suite.is_relative_to(r_rt) for r_rt in _collect_repo_worktree_roots(repo_path)):
        raise ValueError("external_suite_required")
    raw = resolved_suite.read_bytes()
    if len(raw) > 1_048_576:
        raise ValueError("suite_too_large")
    doc = json.loads(raw, object_pairs_hook=oracle._object)
    if not isinstance(doc, dict):
        raise ValueError("invalid_evaluation_suite")
    eff_worker = worker_profile
    if eff_worker is None and isinstance(doc.get("worker_profile"), str) and doc["worker_profile"].strip():
        eff_worker = router.resolve_profile(doc["worker_profile"].strip(), router.load_goal_profiles(repo_path))
    # Suites may tighten project guardrails (`<= 0.10` spend ratio, `<= $5.00` bootstrap), NEVER disable or loosen them!
    if "max_delivery_spend_ratio" in doc:
        raw_ratio = doc.get("max_delivery_spend_ratio")
        if (
            raw_ratio is None
            or type(raw_ratio) not in (int, float)
            or not math.isfinite(float(raw_ratio))
            or not (0.0 < float(raw_ratio) <= 0.10)
        ):
            raise ValueError("invalid_delivery_spend_ratio")
        eff_spend_ratio = float(raw_ratio)
    else:
        eff_spend_ratio = 0.10

    if "bootstrap_allowance_usd" in doc:
        raw_boot = doc.get("bootstrap_allowance_usd")
        if (
            raw_boot is None
            or type(raw_boot) not in (int, float)
            or not math.isfinite(float(raw_boot))
            or not (0.0 <= float(raw_boot) <= 5.0)
        ):
            raise ValueError("invalid_delivery_spend_ratio")
        eff_bootstrap_usd = float(raw_boot)
    else:
        eff_bootstrap_usd = 5.0

    if "mode" in doc:
        raw_mode = doc.get("mode")
        if not isinstance(raw_mode, str) or raw_mode.strip() not in ("trusted", "research"):
            raise ValueError("invalid_evaluation_mode")
        eff_mode = raw_mode.strip()
    else:
        eff_mode = "trusted"

    raw_repairs = doc.get("max_repair_cycles", 2)
    raw_max_usd = doc.get("max_usd_per_attempt", 0.25)
    raw_timeout = doc.get("timeout_sec", 60)
    if (
        type(raw_repairs) is not int
        or type(raw_max_usd) not in (int, float)
        or not math.isfinite(float(raw_max_usd))
        or type(raw_timeout) is not int
    ):
        raise ValueError("invalid_evaluation_parameters")
    raw_rollout = doc.get("auto_rollout", "shadow")
    if not isinstance(raw_rollout, str):
        raise ValueError("invalid_auto_rollout_target")
    raw_reg_ids = doc.get("regression_case_ids")
    if raw_reg_ids is not None and not isinstance(raw_reg_ids, list):
        raise ValueError("invalid_evaluation_suite")
    raw_prom = doc.get("promotion_cases")
    raw_neg = doc.get("negative_routing_tasks")
    if (raw_prom is not None and not isinstance(raw_prom, list)) or (
        raw_neg is not None and not isinstance(raw_neg, list)
    ):
        raise ValueError("insufficient_evaluation_cases")

    return evaluate_experience_candidate(
        store,
        repo_path,
        experience_id,
        promotion_cases=raw_prom if raw_prom is not None else [],
        negative_routing_tasks=raw_neg if raw_neg is not None else [],
        profile=profile,
        worker_profile=eff_worker,
        capability_bundle=doc.get("capability_bundle"),
        regression_case_ids=set(raw_reg_ids or []),
        max_repair_cycles=raw_repairs,
        max_usd_per_attempt=float(raw_max_usd),
        timeout_sec=raw_timeout,
        max_delivery_spend_ratio=eff_spend_ratio,
        bootstrap_allowance_usd=eff_bootstrap_usd,
        auto_rollout=raw_rollout,
        mode=eff_mode,
    )
