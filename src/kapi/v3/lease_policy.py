"""Shared lease policy, bounded worktree progress fingerprinting, and execution provenance.

Unifies lease defaults and progress renewal across synchronous (`daemon.py`), parallel
(`scheduler.py`), host-native (`host_driver.py`), and Orca (`orca_worker.py`) execution paths.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .store import ConflictError

# Unified lease defaults (v2.5.0):
# Empirical worker duration p90 = 647.6s, max = 1124.5s -> 1200s initial window / 1800s hard deadline.
DEFAULT_LOCAL_CLI_LEASE_SEC: float = 1800.0
DEFAULT_ORCA_LEASE_SEC: float = 1800.0
DEFAULT_HOST_NATIVE_LEASE_SEC: float = 1800.0
MAX_HOST_NATIVE_LIFETIME_SEC: float = 7200.0

_MAX_CONTENT_HASH_BYTES: int = 2_000_000
_MAX_CONTENT_HASH_FILES: int = 200


def compute_local_initial_window(lease_ttl_sec: float, *, can_observe: bool) -> float:
    """Compute initial lease window for observable local CLI dispatches (2/3 of hard deadline)."""
    ttl = float(lease_ttl_sec)
    if can_observe and ttl >= 30.0:
        return ttl * 2.0 / 3.0
    return ttl


def compute_worktree_content_digest(
    wt_path: Path | None,
    base_sha: str | None = None,
    *,
    attempt_id: str = "",
) -> str | None:
    """Compute a bounded SHA-256 fingerprint of HEAD + porcelain status + modified/untracked file bytes.

    Unlike filename-only `git status` hashes, this detects repeated edits to already-modified files
    without scanning unbounded binaries or `.git` internals.
    """
    from . import daemon as _daemon

    if wt_path is None or not wt_path.is_dir():
        return None
    try:
        hd = _daemon._git_hermetic_worktree(["rev-parse", "HEAD"], wt_path)
        if hd.returncode != 0:
            return None
        head = hd.stdout.strip()
        st = _daemon._git_hermetic_worktree(["status", "--porcelain=v1", "-uall", "-z"], wt_path)
        if st.returncode != 0:
            return None
        digest = hashlib.sha256()
        if attempt_id:
            digest.update(attempt_id.encode("utf-8", errors="replace"))
            digest.update(b"\0")
        if base_sha:
            digest.update(str(base_sha).encode("utf-8", errors="replace"))
            digest.update(b"\0")
        digest.update(head.encode("utf-8", errors="replace"))
        digest.update(b"\0")
        digest.update((st.stdout or "").encode("utf-8", errors="replace"))

        # Collect changed/untracked repo-relative paths deterministically
        raw_paths: set[str] = set()
        for entry in (st.stdout or "").split("\0"):
            if len(entry) > 3:
                raw_paths.add(entry[3:])
        if base_sha and head and head != base_sha:
            diff_p = _daemon._git_hermetic_worktree(["diff", "--name-only", "-z", str(base_sha), head], wt_path)
            if diff_p.returncode == 0:
                for p in (diff_p.stdout or "").split("\0"):
                    if p:
                        raw_paths.add(p)

        root = wt_path.resolve()
        remaining = _MAX_CONTENT_HASH_BYTES
        for rel in sorted(raw_paths)[:_MAX_CONTENT_HASH_FILES]:
            raw_cand = root / rel
            digest.update(b"\0")
            digest.update(rel.encode("utf-8", errors="replace"))
            digest.update(b"\0")
            if raw_cand.is_symlink():
                digest.update(b"L:")
                digest.update(str(raw_cand.readlink()).encode("utf-8", errors="replace"))
                continue
            cand = raw_cand.resolve()
            try:
                cand.relative_to(root)
            except ValueError:
                continue
            if not cand.is_file():
                digest.update(b"X")
                continue
            st_info = cand.stat()
            size = st_info.st_size
            digest.update(f"F:{size}:".encode("ascii"))
            if remaining > 0:
                to_read = min(remaining, 65536)
                with cand.open("rb") as fh:
                    chunk = fh.read(to_read)
                    remaining -= len(chunk)
                    digest.update(hashlib.sha256(chunk).digest())
                    if size > to_read:
                        tail_n = min(remaining, 16384, size - to_read) if remaining > 0 else 0
                        if tail_n > 0:
                            fh.seek(size - tail_n)
                            tail_chunk = fh.read(tail_n)
                            remaining -= len(tail_chunk)
                            digest.update(hashlib.sha256(tail_chunk).digest())
                        # Only fall back to mtime_ns when unhashed middle bytes exist (>head+tail budget)
                        if size > to_read + tail_n:
                            digest.update(f"mtime:{st_info.st_mtime_ns}:".encode("ascii"))
            else:
                digest.update(f"mtime:{st_info.st_mtime_ns}:".encode("ascii"))
        return digest.hexdigest()
    except (OSError, RuntimeError):
        return None


def make_local_progress_callback(
    store: Any,
    attempt: dict[str, Any],
    tree: Path | None,
    base_sha: str,
    window: float,
) -> Callable[[], bool]:
    """Shared progress-gated lease renewal callback for both `daemon.py` and `scheduler.py`.

    Checks ownership on every poll; when the sample interval elapses and worktree content has
    genuinely progressed, renews the lease up to the attempt's original `dispatch_deadline`.
    """
    aid = str(attempt["attempt_id"])
    lease = str(attempt["lease_token"])
    end = float(attempt["dispatch_deadline"])
    expires = float(attempt["lease_expires_at"])
    seen: set[str | None] = {compute_worktree_content_digest(tree, base_sha, attempt_id=aid)}
    sample_interval = max(1.0, min(30.0, float(window) / 4.0))
    next_sample = time.time() + sample_interval

    def poll() -> bool:
        nonlocal expires, next_sample
        if not store.dispatch_owned(aid, lease):
            return False
        now = time.time()
        if now < next_sample or expires >= end:
            return True
        next_sample = now + sample_interval
        digest = compute_worktree_content_digest(tree, base_sha, attempt_id=aid)
        if digest is None or digest in seen:
            return bool(store.dispatch_owned(aid, lease))
        try:
            row = store.renew_lease(aid, lease, extend_sec=window, progress_digest=digest)
        except ConflictError:
            return bool(store.dispatch_owned(aid, lease))
        expires = float(row["lease_expires_at"])
        seen.add(digest)
        return True

    return poll


def resolve_runtime_with_reason(
    requested_runtime: str,
    env_probe: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Resolve `execution_runtime` ('auto' | 'local' | 'orca') with explicit attribution."""
    req = str(requested_runtime or "auto").strip().lower()
    orca_bin = bool(env_probe.get("orca_cli_available"))
    orca_term = bool(env_probe.get("orca_terminal_present"))
    if req == "auto":
        if orca_term and orca_bin:
            resolved = "orca"
            reason = "orca_terminal_and_cli_detected"
        elif not orca_bin and not orca_term:
            resolved = "local"
            reason = "orca_cli_and_terminal_absent"
        elif not orca_term:
            resolved = "local"
            reason = "orca_terminal_handle_missing"
        else:
            resolved = "local"
            reason = "orca_cli_missing"
    elif req in ("local", "orca"):
        resolved = req
        reason = f"explicit_{req}"
    else:
        raise ValueError("execution_runtime must be 'auto', 'local', or 'orca'")

    available = ["local", "orca"] if orca_bin else ["local"]
    return resolved, {
        "requested_runtime": req,
        "resolved_runtime": resolved,
        "resolution_reason": reason,
        "orca_executable_available": orca_bin,
        "orca_terminal_present": orca_term,
        "available_runtimes": available,
    }


def build_provenance_payload(
    *,
    entrypoint: str,
    runtime_resolution: dict[str, Any],
    effective_max_concurrency: int,
    budget_policy: str,
    verifier_review: str,
    generator_profile: str,
    verifier_profile: str,
    caller_host: str = "",
) -> dict[str, Any]:
    """Build a sanitized, secret-free execution provenance record for `goal.provenance` events."""
    from .. import __version__ as kapi_version

    return {
        "kapi_version": str(kapi_version),
        "entrypoint": str(entrypoint),
        "caller_host": str(caller_host or ""),
        "requested_runtime": str(runtime_resolution.get("requested_runtime") or ""),
        "resolved_runtime": str(runtime_resolution.get("resolved_runtime") or ""),
        "resolution_reason": str(runtime_resolution.get("resolution_reason") or ""),
        "orca_executable_available": bool(runtime_resolution.get("orca_executable_available")),
        "orca_terminal_present": bool(runtime_resolution.get("orca_terminal_present")),
        "effective_max_concurrency": int(effective_max_concurrency),
        "budget_policy": str(budget_policy),
        "verifier_review": str(verifier_review),
        "generator_profile": str(generator_profile),
        "verifier_profile": str(verifier_profile),
    }
