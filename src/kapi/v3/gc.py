"""Systemic garbage protection, post-task/post-goal retirement, and safe `kapi gc` engine.

Enforces three non-negotiable safety invariants:
1. Never recursively delete an unverified path or symlink; every candidate must resolve
   strictly inside Kapi's managed root (`$KAPI_HOME/v3-worktrees`, `.host-scratch`, or
   isolated tmp DB directories) and never overlap a user repository root.
2. Live attempts (`reserved`, `running`, `committed`, `verifying` with active lease) and
   worktree-locked / promotion-pending candidates are unconditionally protected.
3. `kapi gc` defaults to dry-run (`apply=False`); `apply=True` re-validates every
   candidate immediately before deletion under the goal's serialized git lock.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

from .. import _legacy
from . import daemon as _daemon
from . import merge_queue_v3 as _mq
from .store import KapiStore, NotFoundError

_ACTIVE_STATUSES = frozenset({"reserved", "running", "committed", "verifying"})
_TERMINAL_ATTEMPT_STATUSES = frozenset({"verified", "rejected", "failed", "timed_out"})
_TERMINAL_GOAL_PHASES = frozenset({"verified", "aborted"})


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path, followlinks=False):
            for name in files:
                fp = Path(root) / name
                try:
                    if not fp.is_symlink():
                        total += fp.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _is_tmp_test_db_slug(slug: str) -> bool:
    return (
        slug.startswith("private-var-folders-")
        or slug.startswith("tmp-")
        or "-pytest-" in slug
        or slug.startswith("var-folders-")
    )


def _prune_empty_goal_parent(wt_root: Path, goal_dir: Path) -> bool:
    """Remove an empty `v3-worktrees/goal-<id>` parent dir if strictly inside wt_root."""
    try:
        if goal_dir.is_symlink() or not goal_dir.is_dir():
            return False
        res = goal_dir.resolve()
        root_res = wt_root.resolve()
        if res == root_res or not res.is_relative_to(root_res):
            return False
        if not any(res.iterdir()):
            res.rmdir()
            return True
    except OSError:
        pass
    return False


def _cleanup_attempt_scratch(db_path: Path, attempt_id: str) -> bool:
    from . import host_driver as _hd

    sc = _hd._scratch_sidecar_path(db_path, attempt_id)
    if not sc.is_file():
        return False
    return bool(_hd._destroy_tracked_scratch(db_path, attempt_id, require_tracked=False))


def retire_goal_resources(
    store: KapiStore,
    goal_id: str,
    *,
    reason: str = "goal_closed",
    include_paused_terminal: bool = True,
) -> dict[str, Any]:
    """Post-goal / post-task deterministic cleanup of terminal attempt resources for ``goal_id``.

    Safe to call on `verified`, `aborted`, or `paused` goals: only touches attempts in
    terminal states (`verified`/`rejected`/`failed`/`timed_out`) that are NOT worktree-locked.
    """
    goal = store.get_goal(goal_id)
    repo_root = Path(goal["repo_root"])
    wt_root = _legacy.home_dir() / "v3-worktrees"
    cleaned_worktrees: list[str] = []
    cleaned_refs: list[str] = []
    cleaned_scratch: list[str] = []
    pruned_parents: list[str] = []

    with _daemon._goal_git_lock(store, goal_id):
        fresh_goal = store.get_goal(goal_id)
        if fresh_goal["phase"] not in _TERMINAL_GOAL_PHASES and not (
            include_paused_terminal and fresh_goal["phase"] == "paused"
        ):
            return {
                "ok": True,
                "goal_id": goal_id,
                "reason": "skipped_active_goal",
                "cleaned_worktrees": [],
                "cleaned_refs": [],
                "cleaned_scratch": [],
                "pruned_parents": [],
            }
        all_atts = store.list_attempts(goal_id)
        # Never delete a shared warm-retry worktree still owned by any non-terminal attempt!
        live_wt_paths: set[str] = set()
        for a in all_atts:
            if a["status"] not in _TERMINAL_ATTEMPT_STATUSES and a.get("worktree_path"):
                try:
                    live_wt_paths.add(str(Path(a["worktree_path"]).resolve()))
                except OSError:
                    live_wt_paths.add(str(a["worktree_path"]))
        for att in all_atts:
            aid = att["attempt_id"]
            if att["status"] not in _TERMINAL_ATTEMPT_STATUSES:
                continue
            if store.is_worktree_locked(aid):
                continue
            wt_str = att.get("worktree_path")
            if wt_str:
                wt_p = Path(wt_str)
                try:
                    wt_key = str(wt_p.resolve())
                except OSError:
                    wt_key = str(wt_p)
                if wt_key not in live_wt_paths and wt_p.exists():
                    _daemon._cleanup_worktree(repo_root, wt_p, att.get("attempt_branch"))
                    if not wt_p.exists():
                        cleaned_worktrees.append(str(wt_p))
            if repo_root.is_dir():
                _mq.cleanup_merge_candidate_ref(repo_root, goal_id, aid)
                cleaned_refs.append(aid)
            if _cleanup_attempt_scratch(store.db_path, aid):
                cleaned_scratch.append(aid)

        goal_wt_dir = wt_root / goal_id
        if _prune_empty_goal_parent(wt_root, goal_wt_dir):
            pruned_parents.append(str(goal_wt_dir))
        if repo_root.is_dir():
            _daemon._git(["worktree", "prune"], repo_root)

    return {
        "ok": True,
        "goal_id": goal_id,
        "reason": reason,
        "cleaned_worktrees": cleaned_worktrees,
        "cleaned_refs": cleaned_refs,
        "cleaned_scratch": cleaned_scratch,
        "pruned_parents": pruned_parents,
    }


def _scan_all_goal_states(
    v3_root: Path, now: float
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    """Read-only index of goals & attempts across ALL DBs under ``v3_root``; records any unreadable DB."""
    goals_idx: dict[str, dict[str, Any]] = {}
    atts_idx: dict[str, dict[str, Any]] = {}
    unreadable_dbs: list[str] = []
    if not v3_root.is_dir():
        return goals_idx, atts_idx, unreadable_dbs
    for db_file in sorted(v3_root.glob("*/*.db")):
        try:
            con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "goals" not in tables or "attempts" not in tables:
                con.close()
                continue
            for g in con.execute("SELECT goal_id, phase, repo_root, updated_at FROM goals"):
                goals_idx[g["goal_id"]] = {
                    "goal_id": g["goal_id"],
                    "phase": g["phase"],
                    "repo_root": g["repo_root"],
                    "updated_at": float(g["updated_at"] or 0.0),
                    "db_path": db_file,
                }
            locked_aids: set[str] = set()
            if "external_dispatches" in tables:
                locked_aids = {
                    str(r[0]) for r in con.execute("SELECT attempt_id FROM external_dispatches WHERE worktree_locked != 0")
                }
            for a in con.execute(
                "SELECT attempt_id, goal_id, task_id, status, lease_expires_at, worktree_path, attempt_branch, candidate_commit, oracle_receipt_json, updated_at FROM attempts"
            ):
                active_lease = (a["status"] in _ACTIVE_STATUSES) and (float(a["lease_expires_at"] or 0.0) > now)
                g_rec = goals_idx.get(a["goal_id"])
                atts_idx[a["attempt_id"]] = {
                    "attempt_id": a["attempt_id"],
                    "goal_id": a["goal_id"],
                    "goal_phase": g_rec["phase"] if g_rec else "",
                    "task_id": a["task_id"],
                    "status": a["status"],
                    "active_lease": active_lease,
                    "lease_expires_at": float(a["lease_expires_at"] or 0.0),
                    "worktree_locked": a["attempt_id"] in locked_aids,
                    "has_receipt": a["oracle_receipt_json"] is not None,
                    "has_candidate": bool(a["candidate_commit"]),
                    "worktree_path": a["worktree_path"],
                    "attempt_branch": a["attempt_branch"],
                    "updated_at": float(a["updated_at"] or 0.0),
                    "db_path": db_file,
                }
            con.close()
        except Exception as exc:
            unreadable_dbs.append(f"{db_file}:{exc}")
            continue
    return goals_idx, atts_idx, unreadable_dbs


def _safe_remove_managed_dir(target: Path, managed_root: Path) -> bool:
    """Safely remove a directory strictly inside ``managed_root`` (never symlink, never root)."""
    if target.is_symlink() or not target.exists():
        return False
    root_res = managed_root.resolve()
    try:
        res = target.resolve()
    except OSError:
        return False
    if res == root_res or not res.is_relative_to(root_res):
        return False
    return _daemon._destroy_scratch_dir(res)


def _is_stale_active_attempt(m: dict[str, Any], *, now: float, stale_sec: float) -> bool:
    """Return True iff an unlocked active-status attempt has a long-expired lease and zero candidate/receipt."""
    exp = float(m.get("lease_expires_at") or 0.0)
    return (
        m.get("status") in _ACTIVE_STATUSES
        and not m.get("active_lease")
        and not m.get("worktree_locked")
        and exp > 0.0
        and (now - exp) >= stale_sec
        and not m.get("has_receipt")
        and not m.get("has_candidate")
    )


def _claim_stale_attempts_for_gc(store: KapiStore, attempt_ids: list[str], *, cutoff_ts: float) -> bool:
    """Atomically expire stale attempts, release budget reservations, and release task ownership."""
    if not attempt_ids:
        return True
    now = time.time()
    with store._tx() as conn:
        has_orca = store._has_orca_tables_in_conn(conn)
        for aid in attempt_ids:
            if has_orca:
                lrow = conn.execute("SELECT worktree_locked FROM external_dispatches WHERE attempt_id = ?", (aid,)).fetchone()
                if lrow is not None and int(lrow["worktree_locked"] or 0) != 0:
                    raise RuntimeError("worktree_locked")
            arow = conn.execute(
                """
                SELECT a.* FROM attempts a
                JOIN goals g ON g.goal_id = a.goal_id
                WHERE a.attempt_id = ? AND a.status IN ('reserved', 'running')
                  AND g.phase IN ('active', 'needs_human')
                  AND a.lease_expires_at IS NOT NULL AND a.lease_expires_at > 0 AND a.lease_expires_at <= ?
                  AND a.candidate_commit IS NULL AND a.oracle_receipt_json IS NULL
                """,
                (aid, cutoff_ts),
            ).fetchone()
            if arow is None:
                raise RuntimeError("lease_reclaimed_race")
            store._release_reservation_in_conn(conn, arow, "released on gc_stale_lease_reclaimed")
            conn.execute(
                "UPDATE attempts SET status = 'timed_out', rejection_reason = 'gc_stale_lease_reclaimed', updated_at = ? WHERE attempt_id = ?",
                (now, aid),
            )
            conn.execute(
                """
                UPDATE tasks
                SET status = CASE WHEN retry_count + 1 < max_retries THEN 'pending' ELSE 'failed' END,
                    retry_count = retry_count + 1, owner_attempt_id = NULL,
                    last_error = 'gc_stale_lease_reclaimed', revision = revision + 1, updated_at = ?
                WHERE task_id = ? AND owner_attempt_id = ?
                """,
                (now, arow["task_id"], aid),
            )
    return True


def run_gc(
    *,
    kapi_home: Path | None = None,
    apply: bool = False,
    include_paused: bool = False,
    include_stale_active: bool = False,
    include_orphans: bool = False,
    include_tmp_dbs: bool = False,
    older_than_hours: float = 0.0,
    stale_lease_hours: float = 24.0,
) -> dict[str, Any]:
    """Unified safe garbage collection across Kapi worktrees, scratch sidecars, and tmp DBs.

    Defaults strictly to dry-run (`apply=False`). Re-validates every candidate right before
    deletion when `apply=True` so active leases are never disturbed.
    """
    if isinstance(older_than_hours, bool) or not math.isfinite(float(older_than_hours)) or float(older_than_hours) < 0.0:
        raise ValueError(f"older_than_hours must be finite and >= 0, got {older_than_hours!r}")
    if isinstance(stale_lease_hours, bool) or not math.isfinite(float(stale_lease_hours)) or float(stale_lease_hours) <= 0.0:
        raise ValueError(f"stale_lease_hours must be finite and > 0, got {stale_lease_hours!r}")
    home = Path(kapi_home).expanduser().resolve() if kapi_home is not None else _legacy.home_dir().resolve()
    v3_root = home / "v3"
    wt_root = home / "v3-worktrees"
    now = time.time()
    min_age_sec = float(older_than_hours) * 3600.0
    stale_sec = max(min_age_sec, float(stale_lease_hours) * 3600.0)
    goals_idx, atts_idx, unreadable_dbs = _scan_all_goal_states(v3_root, now)
    inventory_complete = len(unreadable_dbs) == 0
    # Index attempts by canonical resolved worktree_path too (protects warm-retry `task-<id>` worktrees!)
    atts_by_path: dict[str, list[dict[str, Any]]] = {}
    for _rec in atts_idx.values():
        wp = _rec.get("worktree_path")
        if wp:
            try:
                atts_by_path.setdefault(str(Path(wp).resolve()), []).append(_rec)
            except OSError:
                atts_by_path.setdefault(str(wp), []).append(_rec)

    candidates: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []
    freed_bytes = 0

    # 1. Worktree directories under $KAPI_HOME/v3-worktrees
    if wt_root.is_dir():
        for gdir in sorted(wt_root.iterdir()):
            if gdir.is_symlink():
                kept.append({"path": str(gdir), "kind": "worktree_goal_dir", "reason": "symlink_refused"})
                continue
            if not gdir.is_dir():
                continue
            gid = gdir.name
            ginfo = goals_idx.get(gid)
            children = list(gdir.iterdir())
            if not children:
                item = {"path": str(gdir), "kind": "empty_goal_dir", "goal_id": gid, "bytes": 0, "reason": "empty_parent_dir"}
                candidates.append(item)
                if apply and _prune_empty_goal_parent(wt_root, gdir):
                    deleted.append(item)
                continue

            if ginfo is None:
                age = now - gdir.stat().st_mtime
                if not inventory_complete:
                    kept.append({"path": str(gdir), "kind": "orphan_worktree_dir", "goal_id": gid, "reason": "fail_closed_unreadable_db"})
                elif include_orphans and age >= min_age_sec:
                    sz = _dir_size_bytes(gdir)
                    item = {"path": str(gdir), "kind": "orphan_worktree_dir", "goal_id": gid, "bytes": sz, "reason": "orphan_not_in_any_db"}
                    candidates.append(item)
                    if apply and _safe_remove_managed_dir(gdir, wt_root):
                        deleted.append(item)
                        freed_bytes += sz
                else:
                    kept.append({"path": str(gdir), "kind": "orphan_worktree_dir", "goal_id": gid, "reason": "orphan_requires_include_orphans"})
                continue

            phase = ginfo["phase"]
            repo_root = Path(ginfo["repo_root"])
            for child in sorted(children):
                if child.is_symlink() or not child.is_dir():
                    kept.append({"path": str(child), "kind": "worktree_attempt", "goal_id": gid, "reason": "symlink_or_non_dir"})
                    continue
                aid = child.name
                try:
                    child_res_str = str(child.resolve())
                except OSError:
                    child_res_str = str(child)
                matched_atts = list(atts_by_path.get(child_res_str, []))
                if aid in atts_idx and all(m["attempt_id"] != aid for m in matched_atts):
                    matched_atts.append(atts_idx[aid])
                ainfo = matched_atts[-1] if matched_atts else None
                age = now - child.stat().st_mtime
                if any(m["active_lease"] for m in matched_atts):
                    kept.append({"path": str(child), "kind": "worktree_attempt", "goal_id": gid, "attempt_id": aid, "reason": "active_lease"})
                    continue
                if any(m.get("worktree_locked") for m in matched_atts):
                    kept.append({"path": str(child), "kind": "worktree_attempt", "goal_id": gid, "attempt_id": aid, "reason": "worktree_locked"})
                    continue
                active_matches = [m for m in matched_atts if m["status"] in _ACTIVE_STATUSES]
                eligible_reason: str | None = None
                if phase in ("active", "needs_human") and active_matches:
                    all_stale = all(_is_stale_active_attempt(m, now=now, stale_sec=stale_sec) for m in active_matches)
                    if all_stale and include_stale_active:
                        eligible_reason = f"goal_{phase}_stale_lease"
                    else:
                        reason_tag = f"goal_{phase}_stale_lease_requires_flag" if all_stale else f"goal_{phase}_inflight"
                        kept.append({"path": str(child), "kind": "worktree_attempt", "goal_id": gid, "attempt_id": aid, "reason": reason_tag})
                        continue
                if eligible_reason is not None:
                    pass
                elif phase in _TERMINAL_GOAL_PHASES:
                    eligible_reason = f"goal_{phase}"
                elif matched_atts and all(m["status"] in _TERMINAL_ATTEMPT_STATUSES for m in matched_atts):
                    eligible_reason = f"attempt_{ainfo['status']}"
                elif phase == "paused" and include_paused and age >= min_age_sec:
                    if any((m["has_receipt"] or m["has_candidate"]) and m["status"] not in _TERMINAL_ATTEMPT_STATUSES for m in matched_atts):
                        eligible_reason = None
                    else:
                        eligible_reason = "goal_paused_include_paused"
                elif not matched_atts and include_orphans and inventory_complete and age >= min_age_sec:
                    eligible_reason = "orphan_attempt_dir"

                if not eligible_reason:
                    kept.append({"path": str(child), "kind": "worktree_attempt", "goal_id": gid, "attempt_id": aid, "reason": f"retained_phase_{phase}"})
                    continue

                sz = _dir_size_bytes(child)
                item = {
                    "path": str(child),
                    "kind": "worktree_attempt",
                    "goal_id": gid,
                    "attempt_id": ainfo["attempt_id"] if ainfo else aid,
                    "bytes": sz,
                    "reason": eligible_reason,
                }
                candidates.append(item)
                if apply:
                    # Re-validate live state by BOTH worktree_path and attempt_id immediately before deletion
                    try:
                        store = KapiStore(ginfo["db_path"])
                    except Exception:
                        kept.append({**item, "reason": "recheck_db_unavailable"})
                        continue
                    with _daemon._goal_git_lock(store, gid):
                        try:
                            live_phase = store.get_goal(gid)["phase"]
                            live_goal_atts = store.list_attempts(gid)
                        except Exception:
                            kept.append({**item, "reason": "recheck_attempt_read_error"})
                            continue
                        live_matches: list[dict[str, Any]] = []
                        for la in live_goal_atts:
                            la_wp = la.get("worktree_path")
                            same_path = False
                            if la_wp:
                                try:
                                    same_path = str(Path(la_wp).resolve()) == child_res_str
                                except OSError:
                                    same_path = str(la_wp) == child_res_str
                            if same_path or la["attempt_id"] == aid:
                                live_matches.append(la)
                        blocked_reason: str | None = None
                        stale_claim_ids: list[str] = []
                        live_now = time.time()
                        for lm in live_matches:
                            if store.is_worktree_locked(lm["attempt_id"]):
                                blocked_reason = "recheck_worktree_locked"
                                break
                            if lm["status"] in _ACTIVE_STATUSES and float(lm.get("lease_expires_at") or 0.0) > live_now:
                                blocked_reason = "recheck_active_lease"
                                break
                            if live_phase in ("active", "needs_human") and lm["status"] in _ACTIVE_STATUSES:
                                lm_exp = float(lm.get("lease_expires_at") or 0.0)
                                is_live_stale = (
                                    include_stale_active
                                    and lm["status"] in ("reserved", "running")
                                    and lm_exp > 0.0
                                    and (live_now - lm_exp) >= stale_sec
                                    and lm.get("oracle_receipt") is None
                                    and not lm.get("candidate_commit")
                                )
                                if not is_live_stale:
                                    blocked_reason = f"recheck_goal_{live_phase}_inflight"
                                    break
                                stale_claim_ids.append(str(lm["attempt_id"]))
                            elif live_phase == "paused" and lm["status"] not in _TERMINAL_ATTEMPT_STATUSES:
                                if not include_paused:
                                    blocked_reason = "recheck_retained_phase_paused"
                                    break
                                if lm.get("oracle_receipt") is not None or lm.get("candidate_commit"):
                                    blocked_reason = "recheck_preserved_candidate"
                                    break
                            elif live_phase not in _TERMINAL_GOAL_PHASES and lm["status"] not in _TERMINAL_ATTEMPT_STATUSES:
                                blocked_reason = f"recheck_retained_phase_{live_phase}"
                                break
                        if not blocked_reason and stale_claim_ids:
                            try:
                                _claim_stale_attempts_for_gc(store, stale_claim_ids, cutoff_ts=live_now - stale_sec)
                            except Exception:
                                blocked_reason = "recheck_lease_reclaimed_race"
                        if blocked_reason:
                            kept.append({**item, "reason": blocked_reason})
                            continue
                        branch_to_clean = live_matches[-1].get("attempt_branch") if live_matches else None
                        if repo_root.is_dir():
                            _daemon._cleanup_worktree(repo_root, child, branch_to_clean)
                        elif _safe_remove_managed_dir(child, wt_root):
                            pass
                        if not child.exists():
                            deleted.append(item)
                            freed_bytes += sz
                            for lm in live_matches:
                                _cleanup_attempt_scratch(store.db_path, lm["attempt_id"])
            if apply:
                _prune_empty_goal_parent(wt_root, gdir)

    # 2. Stale .host-scratch sidecars
    if v3_root.is_dir():
        for sc_file in sorted(v3_root.glob("*/.host-scratch/*.json")):
            aid = sc_file.stem
            ainfo = atts_idx.get(aid)
            if ainfo and ainfo["active_lease"]:
                kept.append({"path": str(sc_file), "kind": "scratch_sidecar", "attempt_id": aid, "reason": "active_lease"})
                continue
            if ainfo and ainfo.get("worktree_locked"):
                kept.append({"path": str(sc_file), "kind": "scratch_sidecar", "attempt_id": aid, "reason": "worktree_locked"})
                continue
            if ainfo is None and not inventory_complete:
                kept.append({"path": str(sc_file), "kind": "scratch_sidecar", "attempt_id": aid, "reason": "fail_closed_unreadable_db"})
                continue
            is_stale_sc = (
                ainfo is not None
                and ainfo.get("goal_phase") in ("active", "needs_human")
                and _is_stale_active_attempt(ainfo, now=now, stale_sec=stale_sec)
            )
            if ainfo is None or ainfo["status"] in _TERMINAL_ATTEMPT_STATUSES or (is_stale_sc and include_stale_active):
                sc_reason = "stale_active_scratch" if is_stale_sc else "terminal_or_orphan_scratch"
                item = {"path": str(sc_file), "kind": "scratch_sidecar", "attempt_id": aid, "bytes": sc_file.stat().st_size, "reason": sc_reason}
                candidates.append(item)
                if apply:
                    db_p = Path(ainfo["db_path"]) if ainfo is not None else (sc_file.parent.parent / "kapi-v3.db")
                    if ainfo is not None and not db_p.is_file():
                        kept.append({**item, "reason": "recheck_scratch_db_missing"})
                        continue
                    if db_p.is_file():
                        try:
                            sc_ro = KapiStore(db_p, read_only=True)
                            if sc_ro.is_worktree_locked(aid):
                                kept.append({**item, "reason": "recheck_worktree_locked"})
                                continue
                            with sc_ro._ro() as con_sc:
                                lrow = con_sc.execute(
                                    "SELECT a.goal_id, a.status, a.lease_expires_at, a.candidate_commit, a.oracle_receipt_json, g.phase "
                                    "FROM attempts a JOIN goals g ON g.goal_id = a.goal_id WHERE a.attempt_id = ?",
                                    (aid,),
                                ).fetchone()
                        except Exception:
                            kept.append({**item, "reason": "recheck_scratch_db_error"})
                            continue
                        if lrow is not None and lrow["status"] in _ACTIVE_STATUSES:
                            live_now = time.time()
                            l_exp = float(lrow["lease_expires_at"] or 0.0)
                            live_stale_ok = (
                                include_stale_active
                                and lrow["phase"] in ("active", "needs_human")
                                and lrow["status"] in ("reserved", "running")
                                and l_exp > 0.0
                                and (live_now - l_exp) >= stale_sec
                                and not lrow["candidate_commit"]
                                and lrow["oracle_receipt_json"] is None
                            )
                            if not live_stale_ok:
                                kept.append({**item, "reason": "recheck_scratch_attempt_active"})
                                continue
                            try:
                                sc_rw = KapiStore(db_p)
                                with _daemon._goal_git_lock(sc_rw, str(lrow["goal_id"])):
                                    _claim_stale_attempts_for_gc(sc_rw, [aid], cutoff_ts=live_now - stale_sec)
                            except Exception:
                                kept.append({**item, "reason": "recheck_lease_reclaimed_race"})
                                continue
                    if _cleanup_attempt_scratch(db_p, aid) or not sc_file.exists():
                        deleted.append(item)
                        freed_bytes += item["bytes"]
            elif is_stale_sc:
                kept.append({"path": str(sc_file), "kind": "scratch_sidecar", "attempt_id": aid, "reason": "stale_active_scratch_requires_flag"})

    # 3. Tmp / pytest leaked DB directories under $KAPI_HOME/v3/
    if include_tmp_dbs and v3_root.is_dir():
        for db_dir in sorted(v3_root.iterdir()):
            if db_dir.is_symlink() or not db_dir.is_dir():
                continue
            if not _is_tmp_test_db_slug(db_dir.name):
                continue
            if not inventory_complete:
                kept.append({"path": str(db_dir), "kind": "tmp_db_dir", "reason": "fail_closed_unreadable_db"})
                continue
            # Refuse if any non-terminal goal (active/paused/needs_human/etc.) exists inside
            has_live = any(
                g["db_path"].parent == db_dir and g["phase"] not in _TERMINAL_GOAL_PHASES
                for g in goals_idx.values()
            )
            if has_live:
                kept.append({"path": str(db_dir), "kind": "tmp_db_dir", "reason": "contains_non_terminal_goal"})
                continue
            sz = _dir_size_bytes(db_dir)
            item = {"path": str(db_dir), "kind": "tmp_db_dir", "bytes": sz, "reason": "pytest_or_tmp_db_leftover"}
            candidates.append(item)
            if apply and _safe_remove_managed_dir(db_dir, v3_root):
                deleted.append(item)
                freed_bytes += sz

    return {
        "ok": True,
        "apply": bool(apply),
        "kapi_home": str(home),
        "inventory_complete": inventory_complete,
        "unreadable_dbs": unreadable_dbs,
        "summary": {
            "candidate_count": len(candidates),
            "deleted_count": len(deleted),
            "kept_count": len(kept),
            "reclaimable_bytes": sum(int(c.get("bytes") or 0) for c in candidates),
            "freed_bytes": freed_bytes,
        },
        "candidates": candidates,
        "deleted": deleted,
        "kept": kept,
    }
