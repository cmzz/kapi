"""End-to-End Branch & Worktree Lifecycle + 0-Token Project Pulse (`lifecycle.py`, Kapi v3.2.0).

Pure-stdlib, zero-dependency implementation of the 3 lifecycle companions around `kapi gate`:
1. `build_project_pulse` (`kapi pulse` / MCP `kapi_project_pulse`):
   Strictly read-only, 0-LLM-token, sub-second live project situational awareness card covering:
   - Base branch freshness vs `origin/<base>` (`ahead` / `behind`)
   - All active git worktrees sharing the same `--git-common-dir` (dirty counts, branch, last commit)
   - Recent active branches (merged vs unmerged)
   - Active `openspec/changes/*`
   - Recent `gate_sessions.db` receipts across ALL sibling worktrees of this repo!
2. `start_workspace` (`kapi start`):
   Fail-closed fresh-start guard: fetches `origin`, fast-forwards local base branch (`--ff-only`,
   refusing dirty or diverged base), creates an isolated worktree + branch rooted on the latest
   base commit, and returns the live `kapi pulse` snapshot.
3. `land_branch` (`kapi land`):
   Fail-closed delivery closure: requires a passing `merge_eligible=True` `kapi gate` receipt for
   exact `head_sha` (unless explicitly opted out with `require_gate=False`), verifies clean worktrees,
   fetches & fast-forwards `base_branch`, merges cleanly (auto-aborting on any conflict), removes the
   secondary worktree without `--force`, deletes the merged branch (`-d`), and never pushes unless
   explicitly requested (`push=True`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

from . import gate_session as _gate_session
from . import hub as _hub
from . import oracle as _oracle

_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_PROTECTED_BASE_NAMES = frozenset({"main", "master"})


def _git(
    repo: Path,
    args: list[str],
    *,
    timeout: int = 60,
    read_only: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    cmd = ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null"]
    if read_only:
        env["GIT_OPTIONAL_LOCKS"] = "0"
        cmd.append("--no-optional-locks")
    cmd.extend(args)
    return subprocess.run(
        cmd,
        cwd=str(repo) if repo.is_dir() else None,
        env=env,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _git_out(
    repo: Path,
    args: list[str],
    *,
    timeout: int = 60,
    read_only: bool = False,
) -> tuple[int, str, str]:
    proc = _git(repo, args, timeout=timeout, read_only=read_only)
    return int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _validate_branch_name(name: str, *, error_prefix: str = "invalid_branch_name") -> str:
    clean = str(name or "").strip()
    if not clean or clean.startswith("-") or "\n" in clean or "\r" in clean or "\x00" in clean:
        raise ValueError(f"{error_prefix}:{clean!r}")
    return clean


def _resolve_repo_topology(repo_root: str | Path) -> dict[str, Any]:
    """Resolve current checkout top-level, primary (main) worktree, common git dir, and all worktrees."""
    start = Path(repo_root).expanduser().resolve()
    rc_top, top_s, err_top = _git_out(start, ["rev-parse", "--show-toplevel"], read_only=True)
    if rc_top != 0 or not top_s:
        raise ValueError(f"not_a_git_repository:{start}:{err_top}")
    top_path = Path(top_s).resolve()

    rc_cd, cd_s, _ = _git_out(top_path, ["rev-parse", "--git-common-dir"], read_only=True)
    if rc_cd == 0 and cd_s:
        cd_p = Path(cd_s)
        common_dir = (top_path / cd_p).resolve() if not cd_p.is_absolute() else cd_p.resolve()
    else:
        common_dir = (top_path / ".git").resolve()

    rc_wt, wt_out, _ = _git_out(top_path, ["worktree", "list", "--porcelain"], read_only=True)
    worktrees: list[dict[str, Any]] = []
    if rc_wt == 0 and wt_out:
        cur: dict[str, Any] = {}
        for line in wt_out.splitlines():
            if not line.strip():
                if cur.get("path"):
                    worktrees.append(cur)
                cur = {}
                continue
            if line.startswith("worktree "):
                cur["path"] = str(Path(line[9:].strip()).resolve())
            elif line.startswith("HEAD "):
                cur["head_sha"] = line[5:].strip()
            elif line.startswith("branch "):
                ref = line[7:].strip()
                cur["branch"] = ref.removeprefix("refs/heads/")
            elif line == "detached":
                cur["branch"] = None
                cur["detached"] = True
            elif line == "bare":
                cur["bare"] = True
        if cur.get("path"):
            worktrees.append(cur)

    if not worktrees:
        rc_h, h_sha, _ = _git_out(top_path, ["rev-parse", "--verify", "HEAD^{commit}"], read_only=True)
        rc_b, b_name, _ = _git_out(top_path, ["symbolic-ref", "--short", "HEAD"], read_only=True)
        worktrees = [
            {
                "path": str(top_path),
                "head_sha": h_sha if rc_h == 0 else "",
                "branch": b_name if rc_b == 0 else None,
            }
        ]

    main_wt = Path(worktrees[0]["path"]).resolve()
    for idx, wt in enumerate(worktrees):
        wt["is_main"] = idx == 0

    return {
        "top_level": top_path,
        "main_wt": main_wt,
        "common_dir": common_dir,
        "worktrees": worktrees,
    }


def _detect_base_branch(
    repo: Path,
    explicit: str | None = None,
    *,
    allow_head_fallback: bool = True,
) -> str:
    if explicit and explicit.strip():
        cand = _validate_branch_name(explicit, error_prefix="invalid_base_branch")
        rc, _, _ = _git_out(repo, ["show-ref", "--verify", f"refs/heads/{cand}"], read_only=True)
        if rc != 0:
            raise ValueError(f"base_branch_not_found:{cand}")
        return cand
    rc_sym, sym_out, _ = _git_out(repo, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], read_only=True)
    if rc_sym == 0 and sym_out.startswith("origin/"):
        cand = sym_out.removeprefix("origin/")
        if not cand.startswith("-"):
            rc_ex, _, _ = _git_out(repo, ["show-ref", "--verify", f"refs/heads/{cand}"], read_only=True)
            if rc_ex == 0:
                return cand
    for cand in ("main", "master"):
        rc_ex, _, _ = _git_out(repo, ["show-ref", "--verify", f"refs/heads/{cand}"], read_only=True)
        if rc_ex == 0:
            return cand
    if allow_head_fallback:
        rc_cur, cur_b, _ = _git_out(repo, ["symbolic-ref", "--short", "HEAD"], read_only=True)
        if rc_cur == 0 and cur_b:
            return _validate_branch_name(cur_b, error_prefix="invalid_base_branch")
    raise ValueError("base_branch_unresolvable")


def _has_remote(repo: Path, remote: str = "origin") -> bool:
    rc, out, _ = _git_out(repo, ["remote"], read_only=True)
    if rc != 0:
        return False
    return remote in {ln.strip() for ln in out.splitlines() if ln.strip()}


def _branch_behind_ahead(repo: Path, base_branch: str, remote: str = "origin") -> dict[str, Any]:
    """Compare local `base_branch` against local remote-tracking ref `origin/<base_branch>` (0ms offline)."""
    safe_base = _validate_branch_name(base_branch, error_prefix="invalid_base_branch")
    remote_ref = f"refs/remotes/{remote}/{safe_base}"
    rc_ref, _, _ = _git_out(repo, ["show-ref", "--verify", remote_ref], read_only=True)
    if rc_ref != 0:
        return {"remote_tracked": False, "ahead": 0, "behind": 0, "remote_ref": None}
    rc_cnt, cnt_out, _ = _git_out(
        repo,
        ["rev-list", "--left-right", "--count", f"refs/heads/{safe_base}...{remote_ref}"],
        read_only=True,
    )
    if rc_cnt != 0 or not cnt_out:
        return {"remote_tracked": True, "ahead": 0, "behind": 0, "remote_ref": f"{remote}/{safe_base}"}
    parts = cnt_out.split()
    ahead = int(parts[0]) if len(parts) >= 1 and parts[0].isdigit() else 0
    behind = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    return {
        "remote_tracked": True,
        "ahead": ahead,
        "behind": behind,
        "remote_ref": f"{remote}/{safe_base}",
    }


_EPHEMERAL_IGNORED_NAMES = frozenset({
    ".DS_Store",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "node_modules",
    ".pnpm-store",
    ".turbo",
    ".parcel-cache",
    ".vite",
    ".code-review-graph",
    ".coverage",
    "htmlcov",
    ".tox",
    ".nox",
})
_IN_PROGRESS_GIT_SENTINELS = ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "SQUASH_MSG")


def _worktree_dirty_files(wt_path: Path) -> list[str]:
    rc, out, _ = _git_out(wt_path, ["status", "--porcelain=v1", "-uall"], read_only=True)
    if rc != 0:
        return [f"<status_error:{wt_path}>"]
    return [ln for ln in out.splitlines() if ln.strip()]


def _iter_worktree_ignored_relpaths(wt_path: Path) -> tuple[bool, list[str]]:
    """Return `(ok, ignored_relpaths)` from NUL-delimited `git status --ignored=matching`."""
    proc = _git(wt_path, ["status", "--porcelain=v1", "-z", "--ignored=matching"], read_only=True)
    if proc.returncode != 0:
        return False, []
    rels: list[str] = []
    for entry in (proc.stdout or "").split("\0"):
        if not entry.startswith("!! "):
            continue
        rel = entry[3:].rstrip("/")
        if rel:
            rels.append(rel)
    return True, rels


_PROTECTED_NESTED_EXACT_NAMES = frozenset({".env", ".envrc", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"})
_PROTECTED_NESTED_PREFIXES = (".env.", ".env-", ".env_")
_PROTECTED_NESTED_SUFFIXES = (".key", ".p12", ".pfx", ".kdbx")


def _is_ephemeral_ignored_relpath(rel: str) -> bool:
    """Match ONLY when the ignored leaf itself is an ephemeral cache/OS/dependency entry."""
    parts = Path(rel).parts
    if not parts or ".." in parts:
        return False
    return parts[-1] in _EPHEMERAL_IGNORED_NAMES


def _has_symlink_ancestor_under(wt_resolved: Path, rel_path: Path) -> bool:
    cur = wt_resolved
    for part in rel_path.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _is_verified_public_cert_pem(file_path: Path) -> bool:
    """Return True ONLY if `file_path` is a readable PEM containing public certificate blocks and ZERO private keys."""
    try:
        if file_path.is_symlink():
            return False
        st = file_path.stat()
        if st.st_size <= 0 or st.st_size > 2_000_000:
            return False
        raw = file_path.read_bytes()
    except OSError:
        return False
    upper = raw.upper()
    if b"PRIVATE KEY" in upper or b"ENCRYPTED" in upper or b"SECRET" in upper:
        return False
    return b"-----BEGIN CERTIFICATE-----" in upper


def _is_verified_third_party_npm_fixture_env(
    file_path: Path,
    *,
    collapsed_root: Path,
    pkg_cache: dict[Path, bool],
) -> bool:
    """Return True ONLY for harmless dummy `.env*` test fixtures inside a verified installed npm package."""
    if collapsed_root.name not in ("node_modules", ".pnpm-store"):
        return False
    fname_low = file_path.name.lower()
    if fname_low == ".envrc":
        return False
    try:
        if file_path.is_symlink():
            return False
        rel_inside = file_path.parent.relative_to(collapsed_root)
    except ValueError:
        return False
    if "__tests__" not in rel_inside.parts:
        return False

    # Require an ancestor inside `collapsed_root` with a valid installed `package.json` (`name` + `version` + `dist`/`scripts`/`main`/`files`)
    cur = file_path.parent
    has_installed_pkg = False
    while cur != collapsed_root and cur.is_relative_to(collapsed_root):
        cached = pkg_cache.get(cur)
        if cached is None:
            pj = cur / "package.json"
            ok_pkg = False
            try:
                if pj.is_file() and not pj.is_symlink() and pj.stat().st_size <= 262_144:
                    pdata = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
                    ok_pkg = (
                        isinstance(pdata, dict)
                        and isinstance(pdata.get("name"), str)
                        and bool(pdata["name"].strip())
                        and isinstance(pdata.get("version"), str)
                        and bool(pdata["version"].strip())
                    )
            except (OSError, json.JSONDecodeError):
                ok_pkg = False
            pkg_cache[cur] = ok_pkg
            cached = ok_pkg
        if cached:
            has_installed_pkg = True
            break
        cur = cur.parent
    if not has_installed_pkg:
        return False

    try:
        st = file_path.stat()
        if st.st_size > 4096:
            return False
        text = file_path.read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return False
    from . import scanner_evidence as _se

    lines_map = {idx: ln for idx, ln in enumerate(text.splitlines(), 1)}
    if lines_map and _se.scan_diff_secrets_builtin({"check.env": lines_map}):
        return False
    return True


def _find_protected_user_files_in_collapsed_ephemeral_dir(wt_resolved: Path, rel: str) -> list[str]:
    """Inspect full collapsed ephemeral trees for user `.env*`, `.envrc`, or private keys (never skipping subtrees)."""
    rel_path = Path(rel)
    if _has_symlink_ancestor_under(wt_resolved, rel_path):
        return [rel]
    target = wt_resolved / rel_path
    if target.is_symlink() or not target.is_dir():
        return []
    walk_errors: list[str] = []

    def _on_err(_exc: OSError) -> None:
        walk_errors.append(rel)

    pkg_cache: dict[Path, bool] = {}
    found: list[str] = []
    for root, _dirs, files in os.walk(target, topdown=True, followlinks=False, onerror=_on_err):
        if walk_errors:
            return [rel]
        root_p = Path(root)
        for fname in files:
            low = fname.lower()
            fpath = root_p / fname
            is_protected = False
            if low.endswith(".pem"):
                is_protected = not _is_verified_public_cert_pem(fpath)
            elif (
                low in _PROTECTED_NESTED_EXACT_NAMES
                or low.startswith(_PROTECTED_NESTED_PREFIXES)
                or low.endswith(_PROTECTED_NESTED_SUFFIXES)
            ):
                if (low == ".env" or low.startswith(_PROTECTED_NESTED_PREFIXES)) and _is_verified_third_party_npm_fixture_env(
                    fpath, collapsed_root=target, pkg_cache=pkg_cache
                ):
                    is_protected = False
                else:
                    is_protected = True
            if is_protected:
                try:
                    found.append(str(fpath.relative_to(wt_resolved)))
                except ValueError:
                    found.append(f"{rel}/{fname}")
                if len(found) >= 8:
                    return found
    return [rel] if walk_errors else found


def _worktree_ignored_user_files(wt_path: Path) -> list[str]:
    """List ignored files/directories in `wt_path` excluding harmless cache/OS/dependency artifacts."""
    ok, rels = _iter_worktree_ignored_relpaths(wt_path)
    if not ok:
        return [f"<ignored_status_error:{wt_path}>"]
    wt_resolved = wt_path.resolve()
    user_files: list[str] = []
    for rel in rels:
        if not _is_ephemeral_ignored_relpath(rel):
            user_files.append(rel)
            continue
        user_files.extend(_find_protected_user_files_in_collapsed_ephemeral_dir(wt_resolved, rel))
    return user_files


def _purge_ephemeral_ignored_entries(wt_path: Path) -> None:
    """Safely remove verified ephemeral ignored cache/dependency entries inside `wt_path` without following symlinks."""
    wt_resolved = wt_path.resolve()
    ok, rels = _iter_worktree_ignored_relpaths(wt_resolved)
    if not ok:
        return
    for rel in rels:
        if not _is_ephemeral_ignored_relpath(rel):
            continue
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            continue
        if _find_protected_user_files_in_collapsed_ephemeral_dir(wt_resolved, rel):
            continue
        cand = wt_resolved / rel_path
        try:
            if not cand.parent.resolve().is_relative_to(wt_resolved):
                continue
            if cand.is_symlink() or cand.is_file():
                cand.unlink(missing_ok=True)
            elif cand.is_dir():
                shutil.rmtree(cand)
            parent = cand.parent
            while parent != wt_resolved and parent.is_relative_to(wt_resolved):
                if parent.is_symlink():
                    break
                try:
                    parent.rmdir()  # OS-atomic: succeeds ONLY if directory is 100% empty
                except OSError:
                    break
                parent = parent.parent
        except OSError:
            continue


def _worktree_in_progress_ops(wt_path: Path) -> list[str]:
    """Return active Git state markers (e.g. MERGE_HEAD, REBASE_HEAD) in `wt_path`."""
    active: list[str] = []
    for sentinel in _IN_PROGRESS_GIT_SENTINELS:
        rc, rel, _ = _git_out(wt_path, ["rev-parse", "--git-path", sentinel], read_only=True)
        if rc != 0 or not rel:
            continue
        p = (wt_path / rel) if not Path(rel).is_absolute() else Path(rel)
        if p.exists():
            active.append(sentinel)
    return active


def _last_commit_meta(repo: Path, ref: str) -> tuple[str, str]:
    rc, out, _ = _git_out(repo, ["log", "-1", "--format=%cr\t%s", ref, "--"], read_only=True)
    if rc != 0 or not out:
        return "", ""
    parts = out.split("\t", 1)
    return (parts[0].strip(), parts[1].strip()[:120] if len(parts) > 1 else "")


def _resolve_commit_sha(repo: Path, ref: str) -> str:
    if not ref:
        return ""
    rc, sha, _ = _git_out(repo, ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], read_only=True)
    return sha if rc == 0 and sha else ""


def _is_ancestor(repo: Path, anc: str, desc: str) -> bool:
    if not anc or not desc:
        return False
    anc_sha = _resolve_commit_sha(repo, anc)
    desc_sha = _resolve_commit_sha(repo, desc)
    if not anc_sha or not desc_sha:
        return False
    rc, _, _ = _git_out(repo, ["merge-base", "--is-ancestor", anc_sha, desc_sha], read_only=True)
    return rc == 0


def _load_recent_gate_runs_for_worktrees(
    worktree_paths: set[str],
    *,
    days: int = 7,
    db_path: Path | None = None,
    repo_root: Path | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Read-only lookup of recent `kapi gate` sessions across ALL sibling worktrees of this repo."""
    db = _gate_session._resolve_safe_db_path(db_path, repo_root)
    if not db.is_file() or not worktree_paths:
        return []
    clamped_days = max(1, min(int(days), 3650))
    since_ts = time.time() - clamped_days * 86400.0
    norm_paths = {str(Path(p).resolve()) for p in worktree_paths if p}
    try:
        conn = _gate_session._connect_ro(db)
    except sqlite3.Error:
        return []
    try:
        placeholders = ",".join("?" for _ in norm_paths)
        rows = conn.execute(
            f"""
            SELECT r.run_id, r.session_id, s.repo_root, r.head_sha, r.preflight,
                   r.passed, r.rejection_reason, r.gate_digest, r.summary_json, r.created_at
            FROM gate_runs r
            JOIN gate_sessions s ON s.session_id = r.session_id
            WHERE s.repo_root IN ({placeholders}) AND r.created_at >= ?
            ORDER BY r.created_at DESC, r.rowid DESC
            LIMIT ?
            """,
            (*sorted(norm_paths), since_ts, max(1, min(int(limit), 50))),
        ).fetchall()
        out: list[dict[str, Any]] = []
        now = time.time()
        for r in rows:
            try:
                sm = json.loads(r["summary_json"] or "{}")
            except json.JSONDecodeError:
                sm = {}
            if not isinstance(sm, dict):
                sm = {}
            age_m = max(0, int((now - float(r["created_at"] or now)) / 60.0))
            out.append(
                {
                    "run_id": str(r["run_id"]),
                    "session_id": str(r["session_id"]),
                    "repo_root": str(r["repo_root"]),
                    "repo_name": Path(str(r["repo_root"])).name,
                    "head_sha": str(r["head_sha"] or ""),
                    "preflight": bool(r["preflight"]),
                    "passed": bool(r["passed"]),
                    "merge_eligible": bool(sm.get("merge_eligible", False)),
                    "risk_level": sm.get("risk_level"),
                    "blocking_count": int(sm.get("blocking_count") or 0),
                    "remediation_round": int(sm.get("remediation_round") or 0),
                    "duration_ms": int(sm.get("duration_ms") or 0),
                    "rejection_reason": str(r["rejection_reason"] or "")[:140] or None,
                    "age_minutes": age_m,
                }
            )
        return out
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _find_passing_gate_receipt(
    main_wt: Path,
    worktree_paths: set[str],
    head_sha: str,
    *,
    base_sha: str,
    db_path: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any] | None:
    """Return the latest authoritative `merge_eligible=True` gate receipt covering `base_sha..head_sha`.

    Fail-closed security invariants (v3.2.0):
    - Validates `s.base_sha` is an ancestor of BOTH `base_sha` and `head_sha`, preventing a narrowed
      `kapi gate --base HEAD~1` run from bypassing anti-tamper/review on earlier branch commits.
    - Orders all non-preflight runs newest-first WITHOUT filtering `r.passed = 1`: if the newest
      authoritative gate run covering `base_sha..head_sha` FAILED, returns `None` rather than
      falling through to an older shadowed passing receipt.
    """
    db = _gate_session._resolve_safe_db_path(db_path, repo_root)
    if not db.is_file() or not head_sha or not base_sha or not worktree_paths:
        return None
    norm_paths = {str(Path(p).resolve()) for p in worktree_paths if p}
    try:
        conn = _gate_session._connect_ro(db)
    except sqlite3.Error:
        return None
    try:
        rows = conn.execute(
            """
            SELECT r.run_id, r.session_id, s.repo_root, s.base_sha, r.head_sha, r.preflight,
                   r.passed, r.gate_digest, r.summary_json, r.created_at
            FROM gate_runs r
            JOIN gate_sessions s ON s.session_id = r.session_id
            WHERE r.head_sha = ?
              AND r.preflight = 0
            ORDER BY r.created_at DESC, r.rowid DESC
            """,
            (head_sha,),
        ).fetchall()
        for r in rows:
            try:
                sm = json.loads(r["summary_json"] or "{}")
            except json.JSONDecodeError:
                sm = {}
            if not isinstance(sm, dict):
                continue
            if bool(sm.get("review_only")):
                continue
            sess_base = str(r["base_sha"] or "").strip()
            if not sess_base:
                continue
            # Ensure session base covers full merge-base(base_sha, head_sha)..head_sha range in this repo's DAG.
            if not (_is_ancestor(main_wt, sess_base, base_sha) and _is_ancestor(main_wt, sess_base, head_sha)):
                continue
            row_root = str(Path(str(r["repo_root"] or "")).resolve()) if r["repo_root"] else ""
            in_active_wts = row_root in norm_paths
            is_removed_wt = bool(row_root) and not Path(row_root).exists()
            if not in_active_wts and not is_removed_wt:
                continue
            # Most recent authoritative run for this range decides! Even a failure from a now-removed
            # sibling worktree blocks resurrection of an older passing receipt.
            if bool(r["passed"]) and bool(sm.get("merge_eligible")):
                if in_active_wts:
                    return {
                        "run_id": str(r["run_id"]),
                        "session_id": str(r["session_id"]),
                        "repo_root": str(r["repo_root"]),
                        "base_sha": sess_base,
                        "head_sha": str(r["head_sha"]),
                        "gate_digest": str(r["gate_digest"] or ""),
                        "verifier_profile": sm.get("verifier_profile"),
                        "panel_mode": sm.get("panel_mode"),
                        "created_at": float(r["created_at"] or 0.0),
                    }
                continue
            return None
        return None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. `kapi pulse` — 0-Token Live Project Situational Awareness Card
# ---------------------------------------------------------------------------


def build_project_pulse(
    repo_root: str | Path,
    *,
    base_branch: str | None = None,
    days: int = 7,
    max_branches: int = 12,
    gate_db_path: Path | None = None,
) -> dict[str, Any]:
    """Build a fast, strictly read-only, 0-token situational awareness snapshot for a repo & its sibling worktrees."""
    topo = _resolve_repo_topology(repo_root)
    top_level: Path = topo["top_level"]
    main_wt: Path = topo["main_wt"]
    eff_base = _detect_base_branch(main_wt, explicit=base_branch)

    rc_cur_b, cur_branch, _ = _git_out(top_level, ["symbolic-ref", "--short", "HEAD"], read_only=True)
    rc_cur_h, cur_head, _ = _git_out(top_level, ["rev-parse", "--verify", "HEAD^{commit}"], read_only=True)
    rc_base_h, base_sha, _ = _git_out(main_wt, ["rev-parse", "--verify", f"refs/heads/{eff_base}^{{commit}}"], read_only=True)

    freshness = _branch_behind_ahead(main_wt, eff_base)

    # Enrich all sibling worktrees (dirty count, commit subject, age)
    wt_entries: list[dict[str, Any]] = []
    wt_paths: set[str] = set()
    wt_by_branch: dict[str, str] = {}
    wt_full_head_by_path: dict[str, str] = {}
    wt_clean_by_path: dict[str, bool] = {}
    for wt in topo["worktrees"]:
        wp = Path(wt["path"]).resolve()
        wt_paths.add(str(wp))
        exists = wp.is_dir()
        is_bare = bool(wt.get("bare"))
        dirty = [] if is_bare else (_worktree_dirty_files(wp) if exists else [])
        full_head = str(wt.get("head_sha") or "")
        age, subj = _last_commit_meta(main_wt, full_head) if full_head else ("", "")
        bname = wt.get("branch")
        if bname:
            wt_by_branch[str(bname)] = str(wp)
        wt_full_head_by_path[str(wp)] = full_head
        wt_clean_by_path[str(wp)] = (not is_bare) and exists and (len(dirty) == 0)
        merged = bool(bname and bname != eff_base and base_sha and full_head and _is_ancestor(main_wt, full_head, base_sha))
        wt_entries.append(
            {
                "path": str(wp),
                "name": wp.name,
                "branch": bname,
                "head_sha": full_head[:12],
                "is_main": bool(wt.get("is_main")),
                "is_current": wp == top_level,
                "bare": is_bare,
                "exists": exists,
                "dirty_count": len(dirty),
                "merged_into_base": merged,
                "last_commit_age": age,
                "last_commit_subject": subj,
            }
        )

    # Recent local branches sorted by committer date (skip internal ephemeral `kapi-v3-att/` refs)
    lim_branches = max(1, min(int(max_branches), 40))
    rc_br, br_out, _ = _git_out(
        main_wt,
        [
            "for-each-ref",
            "--sort=-committerdate",
            f"--count={lim_branches * 4}",
            "--format=%(refname:short)\t%(objectname:short)\t%(committerdate:relative)\t%(subject)",
            "refs/heads",
        ],
        read_only=True,
    )
    recent_branches: list[dict[str, Any]] = []
    if rc_br == 0 and br_out:
        for line in br_out.splitlines():
            if len(recent_branches) >= lim_branches:
                break
            parts = line.split("\t", 3)
            if len(parts) < 2:
                continue
            bname = parts[0].strip()
            if bname.startswith("kapi-v3-att/"):
                continue
            bsha = parts[1].strip()
            bage = parts[2].strip() if len(parts) > 2 else ""
            bsubj = parts[3].strip()[:120] if len(parts) > 3 else ""
            merged = (bname == eff_base) or (bool(base_sha) and _is_ancestor(main_wt, f"refs/heads/{bname}", f"refs/heads/{eff_base}"))
            recent_branches.append(
                {
                    "branch": bname,
                    "head_sha": bsha,
                    "age": bage,
                    "subject": bsubj,
                    "is_base": bname == eff_base,
                    "merged_into_base": merged,
                    "worktree_path": wt_by_branch.get(bname),
                }
            )

    # Active OpenSpec changes across ALL existing non-bare worktrees (deduplicated)
    active_changes: list[str] = []
    seen_changes: set[str] = set()
    candidate_roots: list[Path] = [top_level, main_wt]
    for w in wt_entries:
        if w.get("exists") and not w.get("bare"):
            wp = Path(str(w["path"]))
            if wp not in candidate_roots:
                candidate_roots.append(wp)
    for candidate_root in candidate_roots:
        cdir = candidate_root / "openspec" / "changes"
        if cdir.is_dir():
            for child in sorted(cdir.iterdir()):
                if child.is_dir() and child.name != "archive" and not child.name.startswith("."):
                    if child.name not in seen_changes:
                        seen_changes.add(child.name)
                        active_changes.append(child.name)

    recent_gates = _load_recent_gate_runs_for_worktrees(
        wt_paths,
        days=days,
        db_path=gate_db_path,
        repo_root=main_wt,
        limit=12,
    )

    # Actionable hygiene hints (stale base, ready-to-land branches, orphan merged worktrees)
    hints: list[str] = []
    if freshness["behind"] > 0:
        hints.append(
            f"Base branch `{eff_base}` is {freshness['behind']} commit(s) behind `{freshness['remote_ref']}`; "
            "pull latest before starting new work (`kapi start <branch>` or `git pull --ff-only`)."
        )
    # Only advertise a sibling worktree as ready to land if its CURRENT full HEAD has an authoritative
    # passing receipt covering base_sha..head_sha, the worktree is clean, and it is not already merged!
    ready_to_land: list[str] = []
    for w in wt_entries:
        if w.get("is_main") or w.get("bare") or not w.get("exists") or w.get("merged_into_base"):
            continue
        wpath = str(w["path"])
        whead = wt_full_head_by_path.get(wpath, "")
        if not whead or not wt_clean_by_path.get(wpath, False):
            continue
        if base_sha and _find_passing_gate_receipt(
            main_wt,
            wt_paths,
            whead,
            base_sha=base_sha,
            db_path=gate_db_path,
            repo_root=main_wt,
        ) is not None:
            ready_to_land.append(str(w["name"]))
    if ready_to_land:
        uniq_ready = list(dict.fromkeys(ready_to_land))[:5]
        hints.append(f"Gate-verified sibling worktree(s) ready to land: {', '.join(uniq_ready)} (`kapi land`).")
    merged_wts = [w["name"] for w in wt_entries if not w["is_main"] and w["merged_into_base"]]
    if merged_wts:
        hints.append(f"Already-merged secondary worktree(s) can be cleaned up: {', '.join(merged_wts[:5])}.")

    return {
        "ok": True,
        "repo_name": main_wt.name,
        "current_worktree": str(top_level),
        "main_worktree": str(main_wt),
        "current_branch": cur_branch if rc_cur_b == 0 else None,
        "current_head": cur_head[:12] if rc_cur_h == 0 else "",
        "base_branch": eff_base,
        "base_head": base_sha[:12] if rc_base_h == 0 else "",
        "base_freshness": freshness,
        "worktrees": wt_entries,
        "recent_branches": recent_branches,
        "active_openspec_changes": active_changes,
        "recent_gate_runs": recent_gates,
        "hints": hints,
    }


def format_pulse_markdown(pulse: dict[str, Any]) -> str:
    """Render a compact (< 50 line) human & agent-scannable Markdown Project Pulse card."""
    raw_fresh = pulse.get("base_freshness")
    fresh: dict[str, Any] = raw_fresh if isinstance(raw_fresh, dict) else {}
    behind = int(fresh.get("behind") or 0)
    ahead = int(fresh.get("ahead") or 0)
    fresh_tag = (
        f"BEHIND {behind} / AHEAD {ahead} vs `{fresh.get('remote_ref')}`"
        if fresh.get("remote_tracked") and (behind or ahead)
        else (f"up-to-date with `{fresh.get('remote_ref')}`" if fresh.get("remote_tracked") else "local-only")
    )
    lines: list[str] = [
        f"# Kapi Project Pulse — `{pulse.get('repo_name', '?')}`",
        "",
        f"- **Current**: `{pulse.get('current_branch') or 'DETACHED'}` @ `{pulse.get('current_head') or '?'}` (`{pulse.get('current_worktree')}`)",
        f"- **Base**: `{pulse.get('base_branch')}` @ `{pulse.get('base_head') or '?'}` ({fresh_tag})",
    ]
    hints = pulse.get("hints") or []
    for h in hints[:4]:
        lines.append(f"- **Hint**: {h}")

    wts = pulse.get("worktrees") or []
    if wts:
        lines.append("")
        lines.append(f"## Active Worktrees ({len(wts)})")
        for w in wts[:10]:
            tags: list[str] = []
            if w.get("is_main"):
                tags.append("main")
            if w.get("is_current"):
                tags.append("here")
            if int(w.get("dirty_count") or 0) > 0:
                tags.append(f"dirty:{w['dirty_count']}")
            if w.get("merged_into_base"):
                tags.append("merged")
            tag_s = f" [{', '.join(tags)}]" if tags else ""
            lines.append(
                f"- `{w.get('name')}` (`{w.get('branch') or 'detached'}` @ `{w.get('head_sha')}`){tag_s} — "
                f"{w.get('last_commit_subject') or '(no subject)'} ({w.get('last_commit_age') or '?'})"
            )

    branches = [b for b in (pulse.get("recent_branches") or []) if not b.get("is_base") and not b.get("merged_into_base")]
    if branches:
        lines.append("")
        lines.append(f"## Unmerged Recent Branches ({len(branches)})")
        for b in branches[:8]:
            wt_note = " (in worktree)" if b.get("worktree_path") else ""
            lines.append(f"- `{b.get('branch')}` @ `{b.get('head_sha')}` ({b.get('age')}){wt_note} — {b.get('subject')}")

    changes = pulse.get("active_openspec_changes") or []
    if changes:
        lines.append("")
        lines.append(f"## Active OpenSpec Changes ({len(changes)})")
        lines.append("- " + ", ".join(f"`{c}`" for c in changes[:12]))

    gates = pulse.get("recent_gate_runs") or []
    if gates:
        lines.append("")
        lines.append(f"## Recent Gate Receipts ({len(gates)})")
        for g in gates[:6]:
            st = "PASS" if g.get("passed") else f"REJECT({g.get('blocking_count', 0)})"
            me = " merge_eligible" if g.get("merge_eligible") else ""
            lines.append(
                f"- `{g.get('repo_name')}` @ `{str(g.get('head_sha') or '')[:8]}`: **{st}**{me} "
                f"(risk={g.get('risk_level') or '?'}, {g.get('age_minutes', 0)}m ago)"
            )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 2. `kapi start` — Fresh-Base Sync + Isolated Worktree Creation
# ---------------------------------------------------------------------------


def _find_branch_worktree(worktrees: list[dict[str, Any]], branch: str) -> Path | None:
    for wt in worktrees:
        if wt.get("branch") == branch and wt.get("path"):
            return Path(str(wt["path"])).resolve()
    return None


def _sync_base_branch_ff_only(
    main_wt: Path,
    worktrees: list[dict[str, Any]],
    base_branch: str,
    *,
    fetch: bool = True,
    remote: str = "origin",
) -> dict[str, Any]:
    """Fetch remote and fast-forward local `base_branch` safely (fail-closed on dirty/diverged base)."""
    safe_base = _validate_branch_name(base_branch, error_prefix="invalid_base_branch")
    has_rem = _has_remote(main_wt, remote)
    fetched = False
    updated = False
    before_rc, before_sha, _ = _git_out(main_wt, ["rev-parse", "--verify", f"refs/heads/{safe_base}^{{commit}}"], read_only=True)
    if before_rc != 0 or not before_sha:
        raise ValueError(f"base_branch_not_found:{safe_base}")

    # Fail-closed dirty check on checked-out base worktree INDEPENDENT of remote availability/ancestry!
    base_wt = _find_branch_worktree(worktrees, safe_base)
    if base_wt is not None and base_wt.is_dir():
        dirty = _worktree_dirty_files(base_wt)
        if dirty:
            raise ValueError(f"base_worktree_dirty:{base_wt}: {len(dirty)} dirty file(s)")

    if fetch and has_rem:
        f_rc, _, f_err = _git_out(main_wt, ["fetch", "--prune", "--", remote], timeout=120)
        if f_rc != 0:
            raise ValueError(f"git_fetch_failed:{_oracle._redact(f_err)[:240]}")
        fetched = True

    remote_ref = f"refs/remotes/{remote}/{safe_base}"
    r_rc, rem_sha, _ = _git_out(main_wt, ["rev-parse", "--verify", f"{remote_ref}^{{commit}}"], read_only=True)
    if r_rc == 0 and rem_sha and rem_sha != before_sha:
        if _is_ancestor(main_wt, rem_sha, before_sha):
            # Local base is strictly ahead of remote -> keep local base untouched (never discard local commits)
            pass
        elif not _is_ancestor(main_wt, before_sha, rem_sha):
            raise ValueError(
                f"base_branch_diverged:{safe_base} ({before_sha[:10]}) diverged from {remote}/{safe_base} ({rem_sha[:10]})"
            )
        else:
            # Local base is strictly behind remote -> safe fast-forward!
            if base_wt is not None:
                m_rc, _, m_err = _git_out(base_wt, ["merge", "--ff-only", rem_sha])
                if m_rc != 0:
                    raise ValueError(f"base_ff_failed:{_oracle._redact(m_err)[:240]}")
            else:
                # Atomic compare-and-swap ref update: refuses to overwrite if another process moved base_branch!
                u_rc, _, u_err = _git_out(main_wt, ["update-ref", f"refs/heads/{safe_base}", rem_sha, before_sha])
                if u_rc != 0:
                    raise ValueError(f"base_ff_concurrent_update:{_oracle._redact(u_err)[:240]}")
            updated = True

    _, after_sha, _ = _git_out(main_wt, ["rev-parse", "--verify", f"refs/heads/{safe_base}^{{commit}}"], read_only=True)
    return {
        "has_remote": has_rem,
        "fetched": fetched,
        "base_updated": updated,
        "before_sha": before_sha,
        "after_sha": after_sha or before_sha,
    }


def start_workspace(
    repo_root: str | Path,
    *,
    branch_name: str,
    base_branch: str | None = None,
    worktree_path: str | Path | None = None,
    fetch: bool = True,
    pull_base: bool = True,
    dry_run: bool = False,
    gate_db_path: Path | None = None,
) -> dict[str, Any]:
    """Pull latest base branch and create a clean isolated worktree + branch rooted on it."""
    clean_branch = str(branch_name or "").strip()
    if not clean_branch or clean_branch.startswith("-") or clean_branch in _PROTECTED_BASE_NAMES:
        raise ValueError(f"invalid_start_branch:{clean_branch!r}")

    topo = _resolve_repo_topology(repo_root)
    main_wt: Path = topo["main_wt"]
    chk_rc, _, _ = _git_out(main_wt, ["check-ref-format", "--branch", clean_branch], read_only=True)
    if chk_rc != 0:
        raise ValueError(f"invalid_git_branch_name:{clean_branch!r}")

    eff_base = _detect_base_branch(main_wt, explicit=base_branch)
    if clean_branch == eff_base:
        raise ValueError(f"cannot_start_on_base_branch:{eff_base}")

    ex_rc, _, _ = _git_out(main_wt, ["show-ref", "--verify", f"refs/heads/{clean_branch}"], read_only=True)
    if ex_rc == 0:
        raise ValueError(f"branch_already_exists:{clean_branch}")

    if worktree_path is not None:
        dest_wt = Path(worktree_path).expanduser().resolve()
    else:
        slug = _SLUG_RE.sub("-", clean_branch.replace("/", "-")).strip("-.") or "work"
        dest_wt = (main_wt.parent / f"{main_wt.name}-{slug[:48]}").resolve()

    if dest_wt.exists():
        raise ValueError(f"worktree_path_already_exists:{dest_wt}")
    for existing_wt in topo["worktrees"]:
        ex_p = Path(str(existing_wt.get("path") or "")).resolve() if existing_wt.get("path") else None
        if ex_p is not None and (dest_wt == ex_p or dest_wt.is_relative_to(ex_p)):
            raise ValueError(f"worktree_path_must_be_outside_existing_worktrees:{dest_wt}")

    sync_info: dict[str, Any]
    if pull_base and not dry_run:
        sync_info = _sync_base_branch_ff_only(main_wt, topo["worktrees"], eff_base, fetch=fetch)
    else:
        _, bsha, _ = _git_out(main_wt, ["rev-parse", "--verify", f"refs/heads/{eff_base}^{{commit}}"], read_only=True)
        sync_info = {
            "has_remote": _has_remote(main_wt),
            "fetched": False,
            "base_updated": False,
            "before_sha": bsha,
            "after_sha": bsha,
        }

    if dry_run:
        pulse = build_project_pulse(main_wt, base_branch=eff_base, gate_db_path=gate_db_path)
        return {
            "ok": True,
            "dry_run": True,
            "branch": clean_branch,
            "base_branch": eff_base,
            "base_sha": sync_info["after_sha"],
            "worktree_path": str(dest_wt),
            "sync": sync_info,
            "pulse": pulse,
        }

    dest_wt.parent.mkdir(parents=True, exist_ok=True)
    add_rc, _, add_err = _git_out(
        main_wt,
        ["worktree", "add", "-b", clean_branch, "--", str(dest_wt), f"refs/heads/{eff_base}"],
    )
    if add_rc != 0:
        raise ValueError(f"worktree_add_failed:{_oracle._redact(add_err)[:240]}")

    pulse = build_project_pulse(dest_wt, base_branch=eff_base, gate_db_path=gate_db_path)
    _emit_lifecycle_telemetry(
        "workspace.started",
        main_wt,
        {
            "branch": clean_branch,
            "base_branch": eff_base,
            "base_updated": bool(sync_info["base_updated"]),
            "worktree_name": dest_wt.name,
        },
        gate_db_path=gate_db_path,
    )
    return {
        "ok": True,
        "dry_run": False,
        "branch": clean_branch,
        "base_branch": eff_base,
        "base_sha": sync_info["after_sha"],
        "worktree_path": str(dest_wt),
        "sync": sync_info,
        "pulse": pulse,
        "next_command": f"cd {dest_wt}",
    }


# ---------------------------------------------------------------------------
# 3. `kapi land` — Verified Merge, Base Sync, Worktree & Branch Cleanup
# ---------------------------------------------------------------------------


def _cleanup_failed_merge(base_wt: Path, *, strategy: str) -> tuple[bool, str]:
    """Preservation-aware rollback after a failed/timed-out merge or squash. Never uses `reset --hard`."""
    if strategy == "squash":
        rc_clean, _, err_clean = _git_out(base_wt, ["reset", "--merge"])
    else:
        rc_mh, _, _ = _git_out(base_wt, ["rev-parse", "--verify", "MERGE_HEAD"], read_only=True)
        if rc_mh == 0:
            rc_clean, _, err_clean = _git_out(base_wt, ["merge", "--abort"])
        else:
            rc_clean, _, err_clean = _git_out(base_wt, ["reset", "--merge"])

    # Clean up stale SQUASH_MSG only if git reset succeeded
    rc_sq, sq_rel, _ = _git_out(base_wt, ["rev-parse", "--git-path", "SQUASH_MSG"], read_only=True)
    if rc_clean == 0 and rc_sq == 0 and sq_rel:
        sq_p = (base_wt / sq_rel) if not Path(sq_rel).is_absolute() else Path(sq_rel)
        if sq_p.is_file():
            try:
                sq_p.unlink()
            except OSError:
                pass

    rc_mh_after, _, _ = _git_out(base_wt, ["rev-parse", "--verify", "MERGE_HEAD"], read_only=True)
    _, unmerged_out, _ = _git_out(base_wt, ["diff", "--name-only", "--diff-filter=U"], read_only=True)
    dirty_after = _worktree_dirty_files(base_wt)
    if rc_clean != 0 or rc_mh_after == 0 or bool(unmerged_out.strip()) or bool(dirty_after):
        detail = _oracle._redact(err_clean)[:200] if err_clean else f"residual_dirty={len(dirty_after)}"
        return False, detail
    return True, ""


def land_branch(
    repo_root: str | Path,
    *,
    target_branch: str | None = None,
    base_branch: str | None = None,
    strategy: str = "auto",
    fetch: bool = True,
    require_gate: bool = True,
    cleanup_worktree: bool = True,
    delete_branch: bool = True,
    push: bool = False,
    dry_run: bool = False,
    gate_db_path: Path | None = None,
) -> dict[str, Any]:
    """Safely merge a gate-verified branch into base, update base, and clean up worktree & branch."""
    eff_strategy = str(strategy or "auto").strip().lower()
    if eff_strategy not in ("auto", "ff-only", "merge", "squash"):
        raise ValueError(f"invalid_land_strategy:{strategy!r}")

    topo = _resolve_repo_topology(repo_root)
    top_level: Path = topo["top_level"]
    main_wt: Path = topo["main_wt"]
    worktrees: list[dict[str, Any]] = topo["worktrees"]
    all_wt_paths = {str(Path(w["path"]).resolve()) for w in worktrees if w.get("path")}
    eff_base = _detect_base_branch(main_wt, explicit=base_branch)

    if target_branch and target_branch.strip():
        eff_target = _validate_branch_name(target_branch, error_prefix="invalid_target_branch")
        rc_ex, _, _ = _git_out(main_wt, ["show-ref", "--verify", f"refs/heads/{eff_target}"], read_only=True)
        if rc_ex != 0:
            raise ValueError(f"target_branch_not_found:{eff_target}")
        target_wt = _find_branch_worktree(worktrees, eff_target)
    else:
        rc_cb, cb_out, _ = _git_out(top_level, ["symbolic-ref", "--short", "HEAD"], read_only=True)
        if rc_cb != 0 or not cb_out:
            raise ValueError("detached_head_forbidden: pass --branch <name> or checkout a branch")
        eff_target = _validate_branch_name(cb_out, error_prefix="invalid_target_branch")
        target_wt = top_level

    if eff_target == eff_base or eff_target in _PROTECTED_BASE_NAMES:
        raise ValueError(f"cannot_land_base_branch:{eff_target}")

    rc_th, target_sha, _ = _git_out(main_wt, ["rev-parse", "--verify", f"refs/heads/{eff_target}^{{commit}}"], read_only=True)
    if rc_th != 0 or not target_sha:
        raise ValueError(f"target_head_unresolvable:{eff_target}")

    # Fail-closed dirty & in-progress Git op checks on BOTH target worktree and base worktree
    if target_wt is not None and target_wt.is_dir():
        t_ops = _worktree_in_progress_ops(target_wt)
        if t_ops:
            return {
                "ok": False,
                "landed": False,
                "rejection_reason": "target_worktree_git_operation_in_progress",
                "target_branch": eff_target,
                "target_worktree": str(target_wt),
                "in_progress_ops": t_ops,
            }
        t_dirty = _worktree_dirty_files(target_wt)
        if t_dirty:
            return {
                "ok": False,
                "landed": False,
                "rejection_reason": "target_worktree_dirty",
                "target_branch": eff_target,
                "target_worktree": str(target_wt),
                "dirty_files": t_dirty[:20],
            }

    base_wt = _find_branch_worktree(worktrees, eff_base)
    if base_wt is None:
        if bool(worktrees[0].get("bare")):
            return {
                "ok": False,
                "landed": False,
                "rejection_reason": "base_branch_not_checked_out_in_bare_repo",
                "base_branch": eff_base,
                "hint": f"Create or checkout a worktree for `{eff_base}` before landing into a bare repository.",
            }
        base_wt = main_wt
    b_ops = _worktree_in_progress_ops(base_wt)
    if b_ops:
        return {
            "ok": False,
            "landed": False,
            "rejection_reason": "base_worktree_git_operation_in_progress",
            "base_branch": eff_base,
            "base_worktree": str(base_wt),
            "in_progress_ops": b_ops,
        }
    b_dirty = _worktree_dirty_files(base_wt)
    if b_dirty:
        return {
            "ok": False,
            "landed": False,
            "rejection_reason": "base_worktree_dirty",
            "base_branch": eff_base,
            "base_worktree": str(base_wt),
            "dirty_files": b_dirty[:20],
        }

    will_remove_wt = bool(cleanup_worktree and target_wt is not None and target_wt != main_wt and target_wt != base_wt)
    _, pre_base_sha, _ = _git_out(main_wt, ["rev-parse", "--verify", f"refs/heads/{eff_base}^{{commit}}"], read_only=True)
    already_merged = bool(pre_base_sha and _is_ancestor(main_wt, target_sha, pre_base_sha))

    # Gate verification receipt guard (Fail-Closed by default for any unmerged branch!)
    gate_receipt = _find_passing_gate_receipt(
        main_wt,
        all_wt_paths,
        target_sha,
        base_sha=pre_base_sha,
        db_path=gate_db_path,
        repo_root=main_wt,
    )
    if require_gate and not already_merged and gate_receipt is None:
        return {
            "ok": False,
            "landed": False,
            "rejection_reason": "land_gate_receipt_missing",
            "target_branch": eff_target,
            "head_sha": target_sha,
            "hint": (
                f"No latest passing merge_eligible `kapi gate` receipt covering `{eff_base}..{eff_target}` @ `{target_sha[:10]}`. "
                "Run `kapi gate --review codex` first (or pass `--skip-gate-check` explicitly)."
            ),
        }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "landed": False,
            "target_branch": eff_target,
            "head_sha": target_sha,
            "base_branch": eff_base,
            "base_sha": pre_base_sha,
            "strategy": eff_strategy,
            "already_merged": already_merged,
            "gate_receipt": gate_receipt,
            "will_remove_worktree": str(target_wt) if will_remove_wt and target_wt is not None else None,
            "will_delete_branch": bool(delete_branch),
            "will_push": bool(push),
        }

    # Step 1: Sync base branch with remote (`--ff-only` only!)
    sync_info = _sync_base_branch_ff_only(main_wt, worktrees, eff_base, fetch=fetch)

    # Step 2: Ensure `base_wt` has `base_branch` checked out (safe because `base_wt` is verified clean)
    rc_bw_b, bw_cur_branch, _ = _git_out(base_wt, ["symbolic-ref", "--short", "HEAD"], read_only=True)
    if rc_bw_b != 0 or bw_cur_branch != eff_base:
        co_rc, _, co_err = _git_out(base_wt, ["checkout", eff_base])
        if co_rc != 0:
            return {
                "ok": False,
                "landed": False,
                "rejection_reason": f"checkout_base_failed:{_oracle._redact(co_err)[:240]}",
                "base_branch": eff_base,
            }

    _, cur_base_sha, _ = _git_out(base_wt, ["rev-parse", "--verify", "HEAD^{commit}"], read_only=True)
    already_merged = bool(cur_base_sha and _is_ancestor(base_wt, target_sha, cur_base_sha))

    # Step 3: Merge `target_branch` into `base_branch` (auto-abort cleanly & verify restoration on ANY conflict/timeout!)
    effective_merge_mode = "already_merged"
    if not already_merged:
        m_rc = 1
        m_err = ""
        timed_out = False
        try:
            if eff_strategy == "ff-only":
                m_rc, _, m_err = _git_out(base_wt, ["merge", "--ff-only", target_sha])
                effective_merge_mode = "ff-only"
            elif eff_strategy == "merge":
                m_rc, _, m_err = _git_out(
                    base_wt,
                    ["merge", "--no-ff", "--commit", "-m", f"Merge branch '{eff_target}' into {eff_base}", target_sha],
                )
                effective_merge_mode = "merge"
            elif eff_strategy == "squash":
                m_rc, _, m_err = _git_out(base_wt, ["merge", "--squash", target_sha])
                effective_merge_mode = "squash"
                if m_rc == 0:
                    c_rc, c_out, c_err = _git_out(
                        base_wt,
                        ["commit", "-m", f"Land branch '{eff_target}' into {eff_base} (squashed)"],
                    )
                    if c_rc != 0:
                        cleaned, clean_detail = _cleanup_failed_merge(base_wt, strategy="squash")
                        if not cleaned:
                            return {
                                "ok": False,
                                "landed": False,
                                "rejection_reason": f"merge_cleanup_failed:{clean_detail}",
                                "target_branch": eff_target,
                                "base_branch": eff_base,
                            }
                        return {
                            "ok": False,
                            "landed": False,
                            "rejection_reason": f"squash_commit_failed:{_oracle._redact(c_err or c_out)[:240]}",
                            "target_branch": eff_target,
                            "base_branch": eff_base,
                        }
            else:
                # `auto`: try fast-forward first, fall back to clean `--no-ff --commit` merge
                if _is_ancestor(base_wt, cur_base_sha, target_sha):
                    m_rc, _, m_err = _git_out(base_wt, ["merge", "--ff-only", target_sha])
                    effective_merge_mode = "ff-only"
                else:
                    m_rc, _, m_err = _git_out(
                        base_wt,
                        ["merge", "--no-ff", "--commit", "-m", f"Merge branch '{eff_target}' into {eff_base}", target_sha],
                    )
                    effective_merge_mode = "merge"
        except subprocess.TimeoutExpired:
            timed_out = True
            m_rc = 124
            m_err = "merge_timed_out"

        if m_rc != 0:
            _, conf_out, _ = _git_out(base_wt, ["diff", "--name-only", "--diff-filter=U"], read_only=True)
            conflict_files = [ln.strip() for ln in conf_out.splitlines() if ln.strip()]
            cleaned, clean_detail = _cleanup_failed_merge(base_wt, strategy=eff_strategy)
            if not cleaned:
                return {
                    "ok": False,
                    "landed": False,
                    "rejection_reason": f"merge_cleanup_failed:{clean_detail}",
                    "target_branch": eff_target,
                    "base_branch": eff_base,
                    "conflict_files": conflict_files[:30],
                }
            return {
                "ok": False,
                "landed": False,
                "rejection_reason": (
                    "merge_timeout"
                    if timed_out
                    else ("merge_conflict" if conflict_files else f"merge_failed:{_oracle._redact(m_err)[:240]}")
                ),
                "target_branch": eff_target,
                "base_branch": eff_base,
                "conflict_files": conflict_files[:30],
            }

    _, merged_sha, _ = _git_out(base_wt, ["rev-parse", "--verify", "HEAD^{commit}"], read_only=True)

    # Post-merge integrity verification (fail-closed if repo config like mergeOptions=--no-commit left merge uncommitted!)
    post_ops = _worktree_in_progress_ops(base_wt)
    merge_uncommitted = bool(post_ops) or (
        not already_merged
        and (
            (effective_merge_mode == "squash" and merged_sha == cur_base_sha)
            or (effective_merge_mode != "squash" and not _is_ancestor(base_wt, target_sha, merged_sha))
        )
    )
    if merge_uncommitted:
        cleaned, clean_detail = _cleanup_failed_merge(base_wt, strategy=eff_strategy)
        return {
            "ok": False,
            "landed": False,
            "rejection_reason": (
                "merge_not_committed"
                if cleaned
                else f"merge_cleanup_failed:{clean_detail}"
            ),
            "target_branch": eff_target,
            "base_branch": eff_base,
        }

    # Step 4: Optional push ONLY when explicitly requested (fail-closed if origin missing!)
    pushed = False
    push_error: str | None = None
    if push:
        if not _has_remote(base_wt):
            push_error = "remote_origin_not_found"
        else:
            p_rc, _, p_err = _git_out(
                base_wt,
                ["push", "origin", "--", f"refs/heads/{eff_base}:refs/heads/{eff_base}"],
                timeout=120,
            )
            if p_rc == 0:
                pushed = True
            else:
                push_error = _oracle._redact(p_err)[:240]

    # Step 5: Remove secondary worktree (strict non-force remove; guard ignored user files & relocate CWD safely!)
    worktree_removed: str | None = None
    cleanup_warnings: list[str] = []
    if will_remove_wt and target_wt is not None:
        ignored_user = _worktree_ignored_user_files(target_wt) if target_wt.is_dir() else []
        if ignored_user:
            cleanup_warnings.append(
                f"worktree_remove_skipped_ignored_files:{', '.join(ignored_user[:8])}"
            )
        else:
            if target_wt.is_dir():
                _purge_ephemeral_ignored_entries(target_wt)
            try:
                cur_cwd = Path.cwd().resolve()
                if cur_cwd == target_wt or cur_cwd.is_relative_to(target_wt):
                    os.chdir(base_wt)
            except OSError:
                pass
            rm_rc, _, rm_err = _git_out(main_wt, ["worktree", "remove", "--", str(target_wt)])
            if rm_rc == 0:
                worktree_removed = str(target_wt)
                _git_out(main_wt, ["worktree", "prune"])
            else:
                cleanup_warnings.append(f"worktree_remove_failed:{_oracle._redact(rm_err)[:200]}")

    # Step 6: Delete merged branch safely
    # - For standard merges / ff-only / already_merged: `git branch -d -- <target>` enforces merge + worktree checks.
    # - For squash: refresh topology to ensure `eff_target` is NOT checked out in ANY surviving worktree,
    #   then atomically delete via `git update-ref -d refs/heads/<target> <target_sha>` so concurrent commits are never lost!
    branch_deleted = False
    if delete_branch:
        if effective_merge_mode == "squash" and merged_sha != cur_base_sha:
            refreshed_wts = _resolve_repo_topology(base_wt)["worktrees"]
            still_checked_out = _find_branch_worktree(refreshed_wts, eff_target)
            if still_checked_out is not None:
                cleanup_warnings.append(f"branch_delete_skipped_checked_out:{still_checked_out}")
            else:
                db_rc, _, db_err = _git_out(base_wt, ["update-ref", "-d", f"refs/heads/{eff_target}", target_sha])
                if db_rc == 0:
                    branch_deleted = True
                else:
                    cleanup_warnings.append(f"branch_delete_skipped_tip_changed:{_oracle._redact(db_err)[:200]}")
        else:
            db_rc, _, db_err = _git_out(base_wt, ["branch", "-d", "--", eff_target])
            if db_rc == 0:
                branch_deleted = True
            else:
                cleanup_warnings.append(f"branch_delete_failed:{_oracle._redact(db_err)[:200]}")

    _emit_lifecycle_telemetry(
        "workspace.landed",
        main_wt,
        {
            "branch": eff_target,
            "base_branch": eff_base,
            "strategy": effective_merge_mode,
            "already_merged": already_merged,
            "worktree_removed": bool(worktree_removed),
            "branch_deleted": branch_deleted,
            "pushed": pushed,
            "gate_verified": bool(gate_receipt),
            **({"cleanup_warnings": cleanup_warnings[:8]} if cleanup_warnings else {}),
        },
        gate_db_path=gate_db_path,
    )

    return {
        "ok": push_error is None,
        "landed": True,
        "target_branch": eff_target,
        "head_sha": target_sha,
        "base_branch": eff_base,
        "merged_sha": merged_sha,
        "strategy": effective_merge_mode,
        "already_merged": already_merged,
        "sync": sync_info,
        "gate_receipt": gate_receipt,
        "worktree_removed": worktree_removed,
        "branch_deleted": branch_deleted,
        "pushed": pushed,
        **({"next_command": f"cd {base_wt}"} if worktree_removed and target_wt == top_level else {}),
        **({"push_error": push_error} if push_error else {}),
        **({"warnings": cleanup_warnings} if cleanup_warnings else {}),
    }


def _emit_lifecycle_telemetry(
    kind: str,
    main_wt: Path,
    extra: dict[str, Any],
    *,
    gate_db_path: Path | None = None,
) -> None:
    should_emit = bool(os.environ.get("KAPI_TELEMETRY_ROOT")) or (
        gate_db_path is None and not _hub.is_ephemeral_repo_path(main_wt)
    )
    if not should_emit:
        return
    try:
        from .. import telemetry as _telemetry

        _telemetry.emit_event(
            {
                "kind": kind,
                "proj_key": main_wt.name,
                "canonical_proj_key": main_wt.name,
                **extra,
            }
        )
    except Exception:
        pass
