"""Compare two commits with an independent suite. Never change a delivery verdict."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import contracts, digest, oracle, policy, remember

_ENTRY = "python -I -B judge.py"
_MAX_REPLAY_BUNDLE_BYTES = 4 * 1024 * 1024


def ensure_replay_bundle_table(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS challenge_replay_bundles(
            comparison_digest TEXT PRIMARY KEY,
            repo_root TEXT NOT NULL,
            goal_id TEXT NOT NULL,
            suite_digest TEXT NOT NULL,
            contract_json TEXT NOT NULL,
            suite_files_json TEXT NOT NULL
        )"""
    )


def _valid_suite_rel_path(rel: Any) -> bool:
    if (
        not isinstance(rel, str)
        or not rel
        or rel != rel.strip()
        or "\\" in rel
        or "\x00" in rel
    ):
        return False
    p = Path(rel)
    if p.is_absolute() or not p.parts:
        return False
    return all(part not in ("", ".", "..") for part in p.parts)


def is_replay_bundle_eligible(suite: Path) -> bool:
    """Check during preview whether an external suite fits the optional 4 MiB replay bundle cache."""
    return _capture_suite_files(suite) is not None


def _capture_suite_files(suite: Path) -> dict[str, dict[str, Any]] | None:
    """Snapshot regular files (with executable-bit metadata, zero symlinks, zero host paths); None if > 4 MiB."""
    root = Path(suite).resolve()
    if root.is_symlink() or not root.is_dir():
        return None
    entries: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        dpath = Path(dirpath)
        for dname in dirnames:
            if (dpath / dname).is_symlink():
                return None
        for fname in filenames:
            fpath = dpath / fname
            if fpath.is_symlink() or not fpath.is_file():
                return None
            rel = fpath.relative_to(root).as_posix()
            if not _valid_suite_rel_path(rel):
                return None
            st = fpath.stat()
            if st.st_size > _MAX_REPLAY_BUNDLE_BYTES or (total_bytes + st.st_size) > _MAX_REPLAY_BUNDLE_BYTES:
                return None
            with fpath.open("rb") as fh:
                raw = fh.read(_MAX_REPLAY_BUNDLE_BYTES - total_bytes + 1)
            total_bytes += len(raw)
            if total_bytes > _MAX_REPLAY_BUNDLE_BYTES:
                return None
            entry: dict[str, Any] = {
                "kind": "file",
                "b64": base64.b64encode(raw).decode("ascii"),
            }
            if bool(st.st_mode & 0o111):
                entry["exec"] = True
            entries[rel] = entry
    return entries


def save_replay_bundle_in_conn(
    conn,
    *,
    repo_root: str | Path,
    goal_id: str,
    contract: dict[str, Any],
    suite: Path | None = None,
    suite_files: dict[str, dict[str, Any]] | None = None,
) -> bool:
    captured = suite_files if suite_files is not None else (_capture_suite_files(suite) if suite is not None else None)
    if captured is None:
        return False
    ensure_replay_bundle_table(conn)
    comp_digest = str(contract["contract_digest"])
    suite_digest = contracts.digest(contract["holdout_hashes"])
    conn.execute(
        """INSERT OR REPLACE INTO challenge_replay_bundles(
               comparison_digest, repo_root, goal_id, suite_digest, contract_json, suite_files_json
           ) VALUES (?,?,?,?,?,?)""",
        (
            comp_digest,
            str(Path(repo_root).resolve()),
            goal_id,
            suite_digest,
            json.dumps(contract, sort_keys=True),
            json.dumps(captured, sort_keys=True),
        ),
    )
    return True


def load_replay_bundle_in_conn(
    conn,
    *,
    repo_root: str | Path,
    comparison_digest: str,
    expected_suite_digest: str | None = None,
) -> dict[str, Any] | None:
    tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='challenge_replay_bundles'"
    ).fetchone()
    if tbl is None or not comparison_digest:
        return None
    row = conn.execute(
        """SELECT goal_id, suite_digest, contract_json, suite_files_json
           FROM challenge_replay_bundles
           WHERE comparison_digest=? AND repo_root=?""",
        (comparison_digest, str(Path(repo_root).resolve())),
    ).fetchone()
    if row is None:
        return None
    try:
        contract = json.loads(row["contract_json"])
        suite_files = json.loads(row["suite_files_json"])
    except Exception:
        return None
    if not isinstance(contract, dict) or not isinstance(suite_files, dict):
        return None
    # Verify immutable contract & suite cryptographic digests!
    repeat_val = contract.get("repeat", 1)
    hashed_view = (
        {k: v for k, v in contract.items() if k != "contract_digest"}
        if isinstance(repeat_val, int) and repeat_val > 1
        else {k: v for k, v in contract.items() if k not in ("contract_digest", "repeat")}
    )
    if (
        contract.get("contract_digest") != comparison_digest
        or contracts.digest(hashed_view) != comparison_digest
    ):
        return None
    holdout_hashes = contract.get("holdout_hashes")
    if not isinstance(holdout_hashes, dict) or not holdout_hashes:
        return None
    calc_suite_digest = contracts.digest(holdout_hashes)
    if row["suite_digest"] != calc_suite_digest:
        return None
    if expected_suite_digest and calc_suite_digest != expected_suite_digest:
        return None

    # Full in-memory cryptographic verification of every file in `suite_files` against `holdout_hashes`
    # BEFORE returning (`SB-R26-P1-01`): zero symlinks, zero unverified bytes, exact file set & SHA-256 match!
    if set(suite_files) != set(holdout_hashes):
        return None
    total_bytes = 0
    for rel, info in suite_files.items():
        expected_sha = holdout_hashes.get(rel)
        if (
            not _valid_suite_rel_path(rel)
            or not isinstance(expected_sha, str)
            or not isinstance(info, dict)
            or not set(info) <= {"kind", "b64", "exec"}
            or info.get("kind") != "file"
            or not isinstance(info.get("b64"), str)
            or ("exec" in info and type(info["exec"]) is not bool)
        ):
            return None
        try:
            raw = base64.b64decode(info["b64"].encode("ascii"), validate=True)
        except (ValueError, binascii.Error):
            return None
        total_bytes += len(raw)
        if total_bytes > _MAX_REPLAY_BUNDLE_BYTES:
            return None
        if hashlib.sha256(raw).hexdigest() != expected_sha:
            return None

    return {
        "goal_id": str(row["goal_id"]),
        "suite_digest": calc_suite_digest,
        "contract": contract,
        "suite_files": suite_files,
    }


def materialize_replay_suite(suite_files: dict[str, dict[str, Any]], dest_dir: Path) -> None:
    if dest_dir.exists() and dest_dir.is_symlink():
        raise ValueError("invalid_challenge_replay_path")
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = dest_dir.resolve()
    total_bytes = 0
    for rel in sorted(suite_files):
        info = suite_files[rel]
        if (
            not _valid_suite_rel_path(rel)
            or not isinstance(info, dict)
            or not set(info) <= {"kind", "b64", "exec"}
            or info.get("kind") != "file"
            or not isinstance(info.get("b64"), str)
            or ("exec" in info and type(info["exec"]) is not bool)
        ):
            raise ValueError("invalid_challenge_replay_entry")
        cur = root
        parts = Path(rel).parts
        for part in parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError("invalid_challenge_replay_symlink")
            cur.mkdir(exist_ok=True)
            if cur.is_symlink() or not cur.resolve().is_relative_to(root):
                raise ValueError("invalid_challenge_replay_path")
        target_path = cur / parts[-1]
        if target_path.exists() or target_path.is_symlink():
            raise ValueError("duplicate_challenge_replay_path")
        raw = base64.b64decode(info["b64"].encode("ascii"), validate=True)
        total_bytes += len(raw)
        if total_bytes > _MAX_REPLAY_BUNDLE_BYTES:
            raise ValueError("challenge_suite_bundle_too_large")
        target_path.write_bytes(raw)
        if target_path.is_symlink() or not target_path.resolve().is_relative_to(root):
            raise ValueError("invalid_challenge_replay_path")
        if info.get("exec") is True:
            os.chmod(target_path, 0o755)


def _plan(
    store,
    gid: str,
    candidate: str,
    suite: Path,
    change: str,
    include_paths: list[str],
    repeat: int = 1,
):
    if type(repeat) is not int or not 1 <= repeat <= 5:
        raise ValueError("challenge_repeat_must_be_1_to_5")
    if not contracts._NAME.fullmatch(change) or change == "archive":
        raise ValueError("challenge_invalid_change")
    goal = store.get_goal(gid)
    version = next(
        v for v in digest.series_report(store, gid)["versions"] if v["goal_id"] == gid
    )
    base = version["delivery_sha"]
    original = goal["contract"]
    if not base or original["contract_digest"] != version["digest"]:
        raise ValueError("challenge_requires_verified_delivery")
    repo = Path(goal["repo_root"]).resolve()
    if suite.is_relative_to(repo) or repo.is_relative_to(suite):
        raise ValueError("challenge_requires_external_suite")
    target = contracts.resolve_base(repo, candidate)
    contracts.require_descendant(repo, base, target)
    ok, changed = oracle._git_changed_files(repo, base, target)
    if not ok:
        raise ValueError("challenge_diff_unreadable")
    paths = sorted(changed)
    # Diagnostic reads may include subsequent edits. No write authority is granted.
    extra = []
    for name in paths:
        if contracts._reserved(original, contracts._relative(name)):
            raise ValueError(f"challenge_protected_path:{name}")
        if not any(
            contracts._inside(name, scope) for scope in original["write_scopes"]
        ):
            extra.append(name)
    if set(extra) != set(include_paths):
        raise ValueError("challenge_requires_exact_include_paths:" + ",".join(extra))
    hashes = oracle.snapshot_holdout_hashes(suite)
    if "judge.py" not in hashes:
        raise ValueError("challenge_missing_judge")
    sources, cases = contracts._read_spec(suite, change)
    criteria = {
        "oracle_cmd": _ENTRY,
        "oracle_version": "challenge-v1",
        "holdout_enabled": True,
        "holdout_hashes": hashes,
        "protected_paths": original["protected_paths"],
        "protected_hashes": original["protected_hashes"],
        "target_metric": None,
        "metric_direction": "higher",
    }
    contract = {
        **criteria,
        "oracle_digest": contracts.digest(criteria),
        "goal_id": gid,
        "revision": goal["revision"],
        "original_digest": version["digest"],
        "base_sha": base,
        "candidate_sha": target,
        "change": change,
        "write_scopes": paths,
        "sources": sources,
        "scenarios": cases,
        "scenario_ids": sorted(c["id"] for c in cases),
        "exclusions": contracts._exclusions(sources, change, None),
    }
    # Single-round approvals predate --repeat. Retain their exact digest.
    if repeat > 1:
        contract["repeat"] = repeat
    contract["contract_digest"] = contracts.digest(contract)
    contracts.check_paths(contract, paths)
    preview = {
        k: contract[k]
        for k in (
            "goal_id",
            "original_digest",
            "change",
            "base_sha",
            "candidate_sha",
            "scenario_ids",
            "oracle_digest",
            "oracle_cmd",
            "exclusions",
        )
    }
    preview.update(
        changed_paths=paths,
        outside_original_scope=extra,
        suite_digest=contracts.digest(hashes),
        repeat=repeat,
        advisory=True,
    )
    return repo, contract, preview


def _run_suite(command, *, shell, env, **kwargs):
    # Run only the fixed external entry point, never the repository's own judge.
    entry = Path(env["KAPI_HOLDOUT_DIR"]) / "judge.py"
    return subprocess.run([sys.executable, "-I", "-B", str(entry)], env=env, **kwargs)


def _measure(repo: Path, suite: Path, contract: dict, sha: str):
    with tempfile.TemporaryDirectory(prefix="kapi-challenge-") as td:
        clean, checks = Path(td) / "repo", Path(td) / "suite"
        shutil.copytree(suite, checks, symlinks=True)
        contracts._git(
            repo,
            "clone",
            "--quiet",
            "--no-hardlinks",
            "--no-checkout",
            "--",
            str(repo),
            str(clean),
        )
        contracts._git(clean, "checkout", "--quiet", "--detach", sha)
        receipt = oracle.run_oracle(
            worktree=clean,
            oracle_cmd=_ENTRY,
            oracle_version=contract["oracle_version"],
            holdout_dir=checks,
            contract=contract,
            scope="final",
            candidate_commit=sha,
            runner=_run_suite,
        ).to_dict()
        if receipt["exit_code"] != 0:
            raise ValueError(
                f"challenge_incomparable:{sha}:{receipt['rejection_reason']}"
            )
        oracle.validate_receipt(contract, receipt, scope="final", candidate_commit=sha)
        return {
            "sha": sha,
            "result_digest": receipt["result_digest"],
            "checks": [
                {k: c[k] for k in ("id", "passed", "sha256")} for c in receipt["checks"]
            ],
        }


def _verdicts(rounds: list[dict], side: str) -> tuple[set[str], list[str]]:
    # Receipt validation already guarantees identical scenario coverage each time.
    # Evidence can vary even when every verdict is stable.
    passed = [{c["id"] for c in pair[side]["checks"] if c["passed"]} for pair in rounds]
    unstable = set.union(*passed) - set.intersection(*passed)
    return passed[0], sorted(unstable)


def compare(
    store, *, goal_id, candidate, suite, change, expect_digest, include_paths, repeat=1
):
    suite = Path(suite).resolve()
    repo, contract, preview = _plan(
        store, goal_id, candidate, suite, change, include_paths, repeat
    )
    key = contract["contract_digest"]
    if expect_digest is None:
        return {"ok": True, "preview": preview, "digest": key}
    if expect_digest != key:
        raise ValueError("challenge_preview_changed")
    rounds = [
        {
            "base": _measure(repo, suite, contract, contract["base_sha"]),
            "candidate": _measure(repo, suite, contract, contract["candidate_sha"]),
        }
        for _ in range(repeat)
    ]
    before, unstable_base = _verdicts(rounds, "base")
    after, unstable_candidate = _verdicts(rounds, "candidate")
    if unstable_base or unstable_candidate:
        return {
            "ok": False,
            "comparable": False,
            "error": "challenge_unstable",
            "goal_id": goal_id,
            "digest": key,
            "repeat": repeat,
            "rounds": rounds,
            "unstable": {"base": unstable_base, "candidate": unstable_candidate},
        }
    ids = set(contract["scenario_ids"])
    observation = {
        "digest": key,
        "change": change,
        "advisory": True,
        "comparable": True,
        "original_digest": contract["original_digest"],
        "suite_digest": preview["suite_digest"],
        "repeat": repeat,
        **rounds[0],
        "candidate_passed": after == ids,
        "fixed": sorted(after - before),
        "regressed": sorted(before - after),
        "still_failing": sorted(ids - before - after),
        "still_passing": sorted(before & after),
    }
    if repeat > 1:
        observation["rounds"] = rounds
    # Capture optional replay snapshot outside the writer lock ONLY when learning/remember is actively enabled (`R27-P1-01` & `R27-P2-05`)
    should_capture_bundle = False
    with store._ro() as ro_conn:
        if remember._installed(ro_conn) and remember.enabled(ro_conn, str(repo)):
            should_capture_bundle = True
    captured_suite_files = _capture_suite_files(suite) if should_capture_bundle else None
    # Do not hold the writer lock across external checks. Revalidate on publication.
    with store._tx() as conn:
        current = conn.execute(
            "SELECT revision, phase FROM goals WHERE goal_id=?", (goal_id,)
        ).fetchone()
        if (
            not current
            or current["phase"] != "verified"
            or current["revision"] != contract["revision"]
            or policy.working_sha(conn, goal_id) != contract["base_sha"]
        ):
            raise ValueError("challenge_delivery_changed")
        store._append_event(conn, goal_id, "goal.challenged", observation)
        remember._record_challenge(conn, goal_id, observation)
        if remember._installed(conn) and remember.enabled(conn, str(repo)):
            if captured_suite_files is None and not should_capture_bundle:
                captured_suite_files = _capture_suite_files(suite)
            if captured_suite_files is not None:
                save_replay_bundle_in_conn(
                    conn,
                    repo_root=repo,
                    goal_id=goal_id,
                    contract=contract,
                    suite_files=captured_suite_files,
                )
    return {"ok": observation["candidate_passed"], "goal_id": goal_id, **observation}
