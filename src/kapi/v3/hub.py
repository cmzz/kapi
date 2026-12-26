"""Federated Human Decision Hub & Unified Attention Inbox (Kapi v1.5.0).

Zero external dependencies (pure Python stdlib + existing Kapi v3 modules).

Architectural & Zero-Trust invariants:
- Zero Split-Brain: each repository keeps its single-writer SQLite WAL DB
  (`~/.kapi/v3/<slug>/kapi-v3.db`); each remote node keeps its authoritative DB.
  `hub.py` never maintains a second writable copy of goals or approvals.
- Explicit local store registry (`~/.kapi/hub.toml`, `0o600` atomic writes) that
  automatically excludes ephemeral temp/pytest paths (`/tmp/`, `/private/tmp/`,
  `/var/folders/`, `/private/var/folders/`, `pytest-`).
- Unified Attention Projection (`collect_inbox`) surfaces all 4 actionable
  classes in priority order (`approval` -> `blocker`/`coordinator_disconnect` ->
  `delivered`) with typed shortfall details, `facts_digest`, and `allowed_actions`.
- Owner-routed CAS decision execution (`execute_hub_decision`) verifies
  `expected_revision`, `facts_digest` (`stale_decision_facts`), and full
  `command_digest` idempotency (`idempotency_command_conflict`), failing closed
  with `remote_node_offline` when targeting unreachable remote nodes.
- Authenticated pure-stdlib HTTP Hub server (`make_hub_server`) reusing
  `control_plane.validate_bind_host`, constant-time Bearer auth, `X-Kapi-Action: 1`
  CSRF header, and zero-CDN XSS-safe DOM (`textContent` only) UI.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import ipaddress
import json
import math
import os
import socket
import tempfile
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from .. import __version__, _legacy
from . import control_plane as _control_plane
from . import host as _host
from . import oracle as _oracle
from . import remote_node as _remote_node
from .remote_node import RemoteNodeError
from .store import BudgetSnapshot, ConflictError, KapiStore, NotFoundError

DEFAULT_HUB_REGISTRY_PATH = Path.home() / ".kapi" / "hub.toml"
DEFAULT_MAX_HUB_BUDGET_BUMP_USD = _control_plane.DEFAULT_MAX_REMOTE_BUDGET_BUMP_USD
MAX_HUB_POST_BODY_BYTES = _control_plane.MAX_POST_BODY_BYTES
_MAX_IDEMPOTENCY_JOURNAL_ENTRIES = 500

_EPHEMERAL_PREFIXES = (
    "/tmp/",
    "/private/tmp/",
    "/var/folders/",
    "/private/var/folders/",
)
_EPHEMERAL_EXACT = frozenset({"/tmp", "/private/tmp", "/var/folders", "/private/var/folders"})

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.Lock] = {}


def _get_process_lock(key: str) -> threading.Lock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def _atomic_file_lock(lock_path: Path):
    """Process-local + OS flock serialization for atomic sidecar & registry updates."""
    resolved = Path(lock_path).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    proc_lock = _get_process_lock(str(resolved))
    with proc_lock:
        fd = os.open(str(resolved), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        try:
            os.chmod(target, mode)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _store_id_for_path(db_path: str | Path) -> str:
    resolved = str(Path(db_path).expanduser().resolve())
    return f"local-{hashlib.sha256(resolved.encode('utf-8')).hexdigest()[:12]}"


# ---------------------------------------------------------------------------
# 1. Ephemeral Path Filtering & Local Store Registry (`~/.kapi/hub.toml`)
# ---------------------------------------------------------------------------


def is_ephemeral_repo_path(path: str | Path) -> bool:
    """Return True if `path` points to an ephemeral temp or pytest directory."""
    raw = str(path or "").strip()
    if not raw:
        return False

    candidates: list[str] = [raw.replace("\\", "/")]
    try:
        expanded = str(Path(raw).expanduser()).replace("\\", "/")
        candidates.append(expanded)
    except Exception:
        pass
    try:
        resolved = str(Path(raw).expanduser().resolve()).replace("\\", "/")
        candidates.append(resolved)
    except Exception:
        pass

    for cand in candidates:
        norm = cand.rstrip("/") or "/"
        if norm in _EPHEMERAL_EXACT:
            return True
        if any(cand.startswith(prefix) for prefix in _EPHEMERAL_PREFIXES):
            return True
        if "pytest-" in cand:
            return True
    return False


def _toml_quote(val: str) -> str:
    return json.dumps(str(val), ensure_ascii=False)


def _load_registry_raw(target: Path) -> dict[str, dict[str, Any]]:
    if not target.is_file():
        return {}
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    stores = raw.get("stores") if isinstance(raw, dict) else None
    if not isinstance(stores, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for sid, entry in stores.items():
        if isinstance(entry, dict) and str(entry.get("db_path") or "").strip():
            out[str(sid)] = {
                "store_id": str(sid),
                "db_path": str(entry.get("db_path") or "").strip(),
                "repo_root": str(entry.get("repo_root") or "").strip(),
                "label": str(entry.get("label") or "").strip(),
                "registered_at": float(entry.get("registered_at") or 0.0),
            }
    return out


def _render_hub_toml(stores: dict[str, dict[str, Any]]) -> str:
    lines: list[str] = [
        "# Kapi v1.5.0 local store registry (auto-excludes ephemeral temp/pytest paths)",
        "",
    ]
    for sid in sorted(stores):
        entry = stores[sid]
        lines.append(f"[stores.{_toml_quote(sid)}]")
        lines.append(f"db_path = {_toml_quote(entry['db_path'])}")
        if entry.get("repo_root"):
            lines.append(f"repo_root = {_toml_quote(entry['repo_root'])}")
        if entry.get("label"):
            lines.append(f"label = {_toml_quote(entry['label'])}")
        lines.append(f"registered_at = {float(entry.get('registered_at') or 0.0):.6f}")
        lines.append("")
    return "\n".join(lines)


def register_local_store(
    db_path: Path,
    repo_root: Path | None = None,
    *,
    label: str | None = None,
    registry_path: Path | None = None,
) -> dict[str, Any]:
    """Atomically persist a non-ephemeral local store into `hub.toml` (`0o600`).

    Returns `{"registered": False, "reason": "ephemeral_path"}` without writing
    when `db_path` or `repo_root` is ephemeral.
    """
    if is_ephemeral_repo_path(db_path) or (repo_root is not None and is_ephemeral_repo_path(repo_root)):
        return {
            "registered": False,
            "reason": "ephemeral_path",
            "db_path": str(db_path),
            "repo_root": str(repo_root) if repo_root is not None else "",
        }

    db_resolved = Path(db_path).expanduser().resolve()
    repo_resolved = Path(repo_root).expanduser().resolve() if repo_root is not None else None
    if is_ephemeral_repo_path(db_resolved) or (
        repo_resolved is not None and is_ephemeral_repo_path(repo_resolved)
    ):
        return {
            "registered": False,
            "reason": "ephemeral_path",
            "db_path": str(db_resolved),
            "repo_root": str(repo_resolved) if repo_resolved is not None else "",
        }

    target = Path(registry_path).expanduser() if registry_path is not None else DEFAULT_HUB_REGISTRY_PATH
    store_id = _store_id_for_path(db_resolved)
    eff_label = (
        str(label).strip()
        if label and str(label).strip()
        else (repo_resolved.name if repo_resolved is not None else db_resolved.parent.name) or store_id
    )
    lock_path = target.parent / f".{target.name}.lock"

    with _atomic_file_lock(lock_path):
        stores = _load_registry_raw(target)
        # Deduplicate by resolved db_path in case a different key pointed to the same DB
        for existing_id in list(stores.keys()):
            if existing_id != store_id:
                try:
                    if str(Path(stores[existing_id]["db_path"]).expanduser().resolve()) == str(db_resolved):
                        del stores[existing_id]
                except OSError:
                    pass
        now = time.time()
        stores[store_id] = {
            "store_id": store_id,
            "db_path": str(db_resolved),
            "repo_root": str(repo_resolved) if repo_resolved is not None else "",
            "label": eff_label,
            "registered_at": float(stores.get(store_id, {}).get("registered_at") or now),
        }
        _atomic_write_text(target, _render_hub_toml(stores), mode=0o600)

    return {
        "registered": True,
        "store_id": store_id,
        "db_path": str(db_resolved),
        "repo_root": str(repo_resolved) if repo_resolved is not None else "",
        "label": eff_label,
        "registry_path": str(target),
    }


def discover_local_stores(
    *,
    registry_path: Path | None = None,
    v3_root: Path | None = None,
    include_v3_scan: bool = True,
) -> list[dict[str, Any]]:
    """Merge explicit `hub.toml` entries with non-ephemeral `~/.kapi/v3/*/kapi-v3.db` stores."""
    target = Path(registry_path).expanduser() if registry_path is not None else DEFAULT_HUB_REGISTRY_PATH
    merged_by_db: dict[str, dict[str, Any]] = {}

    for sid, entry in _load_registry_raw(target).items():
        raw_db = entry["db_path"]
        raw_repo = entry.get("repo_root") or ""
        if is_ephemeral_repo_path(raw_db) or (raw_repo and is_ephemeral_repo_path(raw_repo)):
            continue
        db_p = Path(raw_db).expanduser().resolve()
        key = str(db_p)
        merged_by_db[key] = {
            "store_id": sid or _store_id_for_path(db_p),
            "db_path": key,
            "repo_root": raw_repo,
            "label": entry.get("label") or (Path(raw_repo).name if raw_repo else db_p.parent.name),
            "source": "registry",
            "exists": db_p.is_file(),
            "registered_at": float(entry.get("registered_at") or 0.0),
        }

    if include_v3_scan:
        scan_root = Path(v3_root).expanduser() if v3_root is not None else (_legacy.home_dir() / "v3")
        explicit_v3_root = v3_root is not None
        if scan_root.is_dir():
            for child in sorted(scan_root.iterdir()):
                if not child.is_dir():
                    continue
                if "pytest-" in child.name:
                    continue
                db_candidate = child / "kapi-v3.db"
                if not db_candidate.is_file():
                    continue
                if not explicit_v3_root and is_ephemeral_repo_path(db_candidate):
                    continue
                db_resolved = db_candidate.resolve()
                key = str(db_resolved)
                if key in merged_by_db:
                    merged_by_db[key]["exists"] = True
                    continue
                try:
                    goals = KapiStore(db_resolved).list_goals()
                except Exception:
                    continue
                if not goals:
                    continue
                # Filter out v3 stores whose goals only belong to ephemeral temp/pytest repos
                non_ephemeral_repos = [
                    str(g.get("repo_root") or "").strip()
                    for g in goals
                    if str(g.get("repo_root") or "").strip()
                    and not is_ephemeral_repo_path(str(g.get("repo_root") or ""))
                ]
                if not non_ephemeral_repos:
                    continue
                primary_repo = non_ephemeral_repos[0]
                merged_by_db[key] = {
                    "store_id": _store_id_for_path(db_resolved),
                    "db_path": key,
                    "repo_root": primary_repo,
                    "label": Path(primary_repo).name or child.name,
                    "source": "v3_scan",
                    "exists": True,
                    "registered_at": 0.0,
                }

    return sorted(merged_by_db.values(), key=lambda s: (s["label"].lower(), s["db_path"]))


# ---------------------------------------------------------------------------
# 2. Canonical Digests (`facts_digest` & `command_digest`)
# ---------------------------------------------------------------------------


def _normalize_for_canonical_json(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _normalize_for_canonical_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_normalize_for_canonical_json(v) for v in obj]
    if isinstance(obj, float):
        if math.isfinite(obj):
            return round(obj, 6)
        return str(obj)
    if isinstance(obj, Path):
        return str(obj)
    return obj


def compute_facts_digest(facts: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over decision facts."""
    normalized = _normalize_for_canonical_json(dict(facts or {}))
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_command_digest(cmd: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over normalized decision command fields."""
    normalized: dict[str, Any] = {}
    for key, val in dict(cmd or {}).items():
        if key in ("add_total_budget_usd", "add_daily_budget_usd"):
            normalized[key] = round(float(val or 0.0), 6)
        elif key == "add_max_rounds":
            normalized[key] = int(val or 0)
        elif key in ("retry_failed_tasks", "resume_goal"):
            normalized[key] = bool(val)
        elif key in ("decision", "note"):
            normalized[key] = str(val or "").strip()
        else:
            normalized[key] = _normalize_for_canonical_json(val)
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# 3. Unified Attention Projection (`collect_inbox` & `get_inbox_item`)
# ---------------------------------------------------------------------------


def _as_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    if isinstance(val, str):
        try:
            f = float(val.strip())
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def build_approval_details(
    goal: dict[str, Any],
    approval: dict[str, Any],
    snap: BudgetSnapshot,
) -> dict[str, Any]:
    """Build typed, redacted structured `details` for a `human_approvals` row."""
    raw = approval.get("details") if isinstance(approval.get("details"), dict) else {}
    current_total_usd = round(float(snap.total_budget_usd), 6)
    current_daily_usd = round(float(snap.daily_budget_usd), 6)
    committed_usd = round(float(snap.total_committed_usd), 6)
    today_committed_usd = round(float(snap.today_committed_usd), 6)
    total_used_usd = round(float(snap.total_used_usd), 6)

    needed_usd = _as_finite_float(
        raw.get("needed_usd")
        if raw.get("needed_usd") is not None
        else (
            raw.get("estimated_needed_usd")
            if raw.get("estimated_needed_usd") is not None
            else raw.get("required_usd")
        )
    )
    if needed_usd is not None:
        needed_usd = round(max(0.0, needed_usd), 6)

    blocked_code = str(goal.get("blocked_code") or raw.get("reason") or "").strip() or None

    suggested_add_usd = _as_finite_float(raw.get("suggested_add_usd"))
    suggested_add_daily_usd: float | None = None
    if needed_usd is not None:
        total_shortfall = max(0.0, (committed_usd + needed_usd) - current_total_usd)
        daily_shortfall = max(0.0, (today_committed_usd + needed_usd) - current_daily_usd)
        if daily_shortfall > 0.0:
            suggested_add_daily_usd = round(daily_shortfall, 2)
        if suggested_add_usd is None:
            if blocked_code == "total_budget_insufficient":
                suggested_add_usd = round(total_shortfall if total_shortfall > 0.0 else needed_usd, 2)
            elif blocked_code == "single_call_exceeds_day":
                suggested_add_usd = round(daily_shortfall if daily_shortfall > 0.0 else needed_usd, 2)
            else:
                shortfall = max(total_shortfall, daily_shortfall)
                suggested_add_usd = round(shortfall if shortfall > 0.0 else needed_usd, 2)
        else:
            suggested_add_usd = round(max(0.0, suggested_add_usd), 2)
    elif suggested_add_usd is None:
        if str(approval.get("kind") or "") == "budget_increase":
            over_total = max(0.0, committed_usd - current_total_usd)
            over_daily = max(0.0, today_committed_usd - current_daily_usd)
            if over_daily > 0.0:
                suggested_add_daily_usd = round(over_daily, 2)
            over = max(over_total, over_daily)
            suggested_add_usd = round(over if over > 0.0 else max(10.0, current_total_usd * 0.25), 2)
    else:
        suggested_add_usd = round(max(0.0, suggested_add_usd), 2)

    rounds_completed = int(goal.get("rounds_completed") or 0)
    max_rounds = int(goal.get("max_rounds") or 0)
    needs_rounds = (
        str(approval.get("kind") or "") == "max_rounds"
        or str(goal.get("blocked_code") or "") == "max_rounds_reached"
        or (max_rounds > 0 and rounds_completed >= max_rounds)
    )
    suggested_add_rounds = 10 if needs_rounds else 0

    action_key = str(raw.get("action_key") or "").strip() or None
    source_host = str(
        raw.get("source_host") or raw.get("host") or goal.get("execution_runtime") or "local"
    ).strip()

    error_text = _oracle._redact(str(raw.get("error") or "")).strip()[:320] or None

    return {
        "needed_usd": needed_usd,
        "current_total_usd": current_total_usd,
        "current_daily_usd": current_daily_usd,
        "committed_usd": committed_usd,
        "today_committed_usd": today_committed_usd,
        "total_used_usd": total_used_usd,
        "suggested_add_usd": suggested_add_usd,
        "suggested_add_daily_usd": suggested_add_daily_usd,
        "rounds_completed": rounds_completed,
        "max_rounds": max_rounds,
        "suggested_add_rounds": suggested_add_rounds,
        "action_key": action_key,
        "blocked_code": blocked_code,
        "source_host": source_host,
        "reason": str(raw.get("reason") or "").strip() or None,
        "error": error_text,
    }


def compute_approval_facts_digest(
    goal: dict[str, Any],
    approval: dict[str, Any],
    snap: BudgetSnapshot,
    *,
    details: dict[str, Any] | None = None,
) -> str:
    """Authoritative node-alias-independent `facts_digest` for a pending approval."""
    det = details if details is not None else build_approval_details(goal, approval, snap)
    return compute_facts_digest(
        {
            "category": "approval",
            "goal_id": str(goal["goal_id"]),
            "decision_id": str(approval["approval_id"]),
            "goal_revision": int(goal["revision"]),
            "goal_phase": str(goal["phase"]),
            "blocked_code": str(goal.get("blocked_code") or ""),
            "approval_kind": str(approval.get("kind") or ""),
            "approval_status": str(approval.get("status") or ""),
            "total_budget_usd": round(float(snap.total_budget_usd), 6),
            "daily_budget_usd": round(float(snap.daily_budget_usd), 6),
            "total_committed_usd": round(float(snap.total_committed_usd), 6),
            "today_committed_usd": round(float(snap.today_committed_usd), 6),
            "needed_usd": det.get("needed_usd"),
            "rounds_completed": int(goal.get("rounds_completed") or 0),
            "max_rounds": int(goal.get("max_rounds") or 0),
        }
    )


def _blocker_category(goal: dict[str, Any]) -> str:
    code = str(goal.get("blocked_code") or "").strip().lower()
    if code == "awaiting_coordinator" or "coordinator" in code:
        return "coordinator_disconnect"
    return "blocker"


def compute_blocker_facts_digest(
    goal: dict[str, Any],
    snap: BudgetSnapshot,
) -> str:
    """Authoritative node-alias-independent `facts_digest` for a non-approval blocker Goal."""
    return compute_facts_digest(
        {
            "category": _blocker_category(goal),
            "goal_id": str(goal["goal_id"]),
            "decision_id": None,
            "goal_revision": int(goal["revision"]),
            "goal_phase": str(goal["phase"]),
            "blocked_code": str(goal.get("blocked_code") or ""),
            "total_budget_usd": round(float(snap.total_budget_usd), 6),
            "daily_budget_usd": round(float(snap.daily_budget_usd), 6),
            "total_committed_usd": round(float(snap.total_committed_usd), 6),
            "today_committed_usd": round(float(snap.today_committed_usd), 6),
            "rounds_completed": int(goal.get("rounds_completed") or 0),
            "max_rounds": int(goal.get("max_rounds") or 0),
        }
    )


def _project_store_inbox(
    store: KapiStore,
    *,
    node_id: str = "local",
    store_id: str | None = None,
    store_label: str | None = None,
    include_delivered: bool = True,
    goal_id_filter: str | None = None,
) -> dict[str, Any]:
    """Read-only projection of a single authoritative `KapiStore` into Hub inbox items."""
    sid = store_id or _store_id_for_path(store.db_path)
    items: list[dict[str, Any]] = []
    running_goals: list[dict[str, Any]] = []
    summary = {"needs_you": 0, "delivered": 0, "running": 0, "waiting_auto": 0}

    goals = store.list_goals()
    for g in goals:
        gid = str(g["goal_id"])
        if goal_id_filter and gid != goal_id_filter:
            continue
        snap = store.get_budget_snapshot(gid)
        pending_aprs = store.list_approvals(gid, status="pending")
        tasks = store.list_tasks(gid)
        latest_cp = (
            store.get_latest_checkpoint(gid)
            if hasattr(store, "get_latest_checkpoint")
            else (store.list_checkpoints(gid)[-1] if store.list_checkpoints(gid) else None)
        )
        repo_root_str = str(g.get("repo_root") or "")
        label = (
            store_label
            or (Path(repo_root_str).name if repo_root_str else "")
            or Path(store.db_path).parent.name
            or sid
        )
        spend_summary = f"${snap.total_used_usd:.2f} / ${snap.total_budget_usd:.2f}"
        phase = str(g.get("phase") or "")
        rev = int(g.get("revision") or 0)

        # Priority 0: Open human_approvals rows
        if pending_aprs:
            for apr in pending_aprs:
                details = build_approval_details(g, apr, snap)
                f_digest = compute_approval_facts_digest(g, apr, snap, details=details)
                aid = str(apr["approval_id"])
                item_id = f"{node_id}:{sid}:approval:{aid}"
                note_parts = [str(details.get("error") or ""), str(g.get("blocked_message") or "")]
                redacted_note = _oracle._redact(" | ".join(p for p in note_parts if p.strip()))[:320]
                items.append(
                    {
                        "item_id": item_id,
                        "priority": 0,
                        "section": "needs_you",
                        "category": "approval",
                        "kind": str(apr.get("kind") or "approval"),
                        "node_id": node_id,
                        "store_id": sid,
                        "store_label": label,
                        "db_path": str(Path(store.db_path).resolve()) if node_id == "local" else None,
                        "repo_root": repo_root_str,
                        "goal_id": gid,
                        "goal_title": _oracle._redact(str(g.get("title") or gid))[:200],
                        "goal_phase": phase,
                        "goal_revision": rev,
                        "decision_id": aid,
                        "approval_id": aid,
                        "title": _oracle._redact(str(apr.get("title") or apr.get("kind") or "Approval"))[:200],
                        "blocked_code": details.get("blocked_code"),
                        "blocked_message": _oracle._redact(str(g.get("blocked_message") or ""))[:320] or None,
                        "redacted_note": redacted_note,
                        "spend_summary": spend_summary,
                        "details": details,
                        "facts_digest": f_digest,
                        "allowed_actions": ["approved", "rejected"],
                        "created_at": float(apr.get("created_at") or g.get("updated_at") or 0.0),
                        "updated_at": float(g.get("updated_at") or apr.get("created_at") or 0.0),
                    }
                )
                summary["needs_you"] += 1
            continue

        # Priority 1: Non-approval blockers & coordinator disconnects
        if phase in ("needs_human", "paused", "paused_budget", "blocked"):
            category = _blocker_category(g)
            failed_tasks = [t for t in tasks if str(t.get("status") or "") == "failed"]
            nh_tasks = [t for t in tasks if str(t.get("status") or "") == "needs_human"]
            err_candidates: list[str] = []
            if g.get("blocked_message"):
                err_candidates.append(str(g["blocked_message"]))
            for t in sorted(
                [*failed_tasks, *nh_tasks],
                key=lambda x: float(x.get("updated_at") or 0.0),
                reverse=True,
            ):
                if t.get("last_error"):
                    err_candidates.append(str(t["last_error"]))
                    break
            last_error = _oracle._redact(" | ".join(p.strip() for p in err_candidates if p.strip()))[:400] or None
            blocked_code = str(g.get("blocked_code") or "").strip() or None
            f_digest = compute_blocker_facts_digest(g, snap)
            item_id = f"{node_id}:{sid}:{category}:{gid}"
            blocker_details = {
                "blocked_code": blocked_code,
                "last_error": last_error,
                "current_total_usd": round(float(snap.total_budget_usd), 6),
                "current_daily_usd": round(float(snap.daily_budget_usd), 6),
                "committed_usd": round(float(snap.total_committed_usd), 6),
                "total_used_usd": round(float(snap.total_used_usd), 6),
                "rounds_completed": int(g.get("rounds_completed") or 0),
                "max_rounds": int(g.get("max_rounds") or 0),
                "failed_tasks_count": len(failed_tasks),
                "needs_human_tasks_count": len(nh_tasks),
                "source_host": str(g.get("execution_runtime") or "local"),
            }
            items.append(
                {
                    "item_id": item_id,
                    "priority": 1,
                    "section": "needs_you",
                    "category": category,
                    "kind": blocked_code or category,
                    "node_id": node_id,
                    "store_id": sid,
                    "store_label": label,
                    "db_path": str(Path(store.db_path).resolve()) if node_id == "local" else None,
                    "repo_root": repo_root_str,
                    "goal_id": gid,
                    "goal_title": _oracle._redact(str(g.get("title") or gid))[:200],
                    "goal_phase": phase,
                    "goal_revision": rev,
                    "decision_id": None,
                    "approval_id": None,
                    "title": _oracle._redact(
                        f"{g.get('title') or gid} ({blocked_code or phase})"
                    )[:200],
                    "blocked_code": blocked_code,
                    "blocked_message": _oracle._redact(str(g.get("blocked_message") or ""))[:320] or None,
                    "last_error": last_error,
                    "spend_summary": spend_summary,
                    "details": blocker_details,
                    "facts_digest": f_digest,
                    "allowed_actions": ["resume", "retry_failed", "inspect"],
                    "created_at": float(g.get("updated_at") or g.get("created_at") or 0.0),
                    "updated_at": float(g.get("updated_at") or 0.0),
                }
            )
            summary["needs_you"] += 1
            continue

        # Priority 2: Verified deliverables ready to inspect / fetch
        if phase == "verified":
            summary["delivered"] += 1
            if include_delivered:
                goal_branch = str(g.get("goal_branch") or "").strip()
                cp_obj = (
                    {
                        "checkpoint_id": latest_cp.get("checkpoint_id"),
                        "commit_sha": latest_cp.get("commit_sha"),
                        "created_at": latest_cp.get("created_at"),
                    }
                    if latest_cp
                    else None
                )
                if node_id != "local":
                    fetch_cmd = f"kapi remote fetch --node {node_id} --goal {gid}"
                elif goal_branch and repo_root_str:
                    fetch_cmd = f"git -C {repo_root_str} checkout {goal_branch}"
                elif goal_branch:
                    fetch_cmd = f"git checkout {goal_branch}"
                else:
                    fetch_cmd = f"kapi goal show --goal {gid}"
                f_digest = compute_facts_digest(
                    {
                        "category": "delivered",
                        "goal_id": gid,
                        "goal_revision": rev,
                        "goal_phase": "verified",
                        "goal_branch": goal_branch,
                        "commit_sha": str((cp_obj or {}).get("commit_sha") or ""),
                    }
                )
                tasks_verified = sum(1 for t in tasks if str(t.get("status") or "") == "verified")
                item_id = f"{node_id}:{sid}:delivered:{gid}"
                items.append(
                    {
                        "item_id": item_id,
                        "priority": 2,
                        "section": "delivered",
                        "category": "delivered",
                        "kind": "verified_goal",
                        "node_id": node_id,
                        "store_id": sid,
                        "store_label": label,
                        "db_path": str(Path(store.db_path).resolve()) if node_id == "local" else None,
                        "repo_root": repo_root_str,
                        "goal_id": gid,
                        "goal_title": _oracle._redact(str(g.get("title") or gid))[:200],
                        "goal_phase": phase,
                        "goal_revision": rev,
                        "decision_id": None,
                        "approval_id": None,
                        "title": _oracle._redact(str(g.get("title") or gid))[:200],
                        "goal_branch": goal_branch or None,
                        "latest_checkpoint": cp_obj,
                        "fetch_command": fetch_cmd,
                        "tasks_verified": tasks_verified,
                        "tasks_total": len(tasks),
                        "spend_summary": spend_summary,
                        "details": {
                            "goal_branch": goal_branch or None,
                            "commit_sha": (cp_obj or {}).get("commit_sha"),
                            "checkpoint_id": (cp_obj or {}).get("checkpoint_id"),
                            "tasks_verified": tasks_verified,
                            "tasks_total": len(tasks),
                            "total_used_usd": round(float(snap.total_used_usd), 6),
                            "total_budget_usd": round(float(snap.total_budget_usd), 6),
                        },
                        "facts_digest": f_digest,
                        "allowed_actions": ["inspect", "fetch"],
                        "created_at": float(g.get("updated_at") or g.get("created_at") or 0.0),
                        "updated_at": float(g.get("updated_at") or 0.0),
                    }
                )
            continue

        # Active / running or waiting_auto
        if phase == "active":
            wait_kind = str(g.get("wait_kind") or "").strip()
            if wait_kind:
                summary["waiting_auto"] += 1
            else:
                summary["running"] += 1
            running_goals.append(
                {
                    "node_id": node_id,
                    "store_id": sid,
                    "store_label": label,
                    "goal_id": gid,
                    "goal_title": _oracle._redact(str(g.get("title") or gid))[:200],
                    "phase": phase,
                    "revision": rev,
                    "wait_kind": wait_kind or None,
                    "wake_at": g.get("wake_at"),
                    "spend_summary": spend_summary,
                    "updated_at": float(g.get("updated_at") or 0.0),
                }
            )

    return {
        "ok": True,
        "summary": summary,
        "items": items,
        "running_goals": running_goals,
    }


def _make_transport_for_node(
    cfg: _remote_node.NodeConfig,
    *,
    timeout_sec: float,
    transport_factory: Callable[..., Any] | None,
) -> Any:
    if transport_factory is not None:
        return transport_factory(cfg)
    return _remote_node.make_transport(cfg, timeout_sec=timeout_sec)


def _rewrite_remote_item(item: dict[str, Any], node_name: str) -> dict[str, Any]:
    out = dict(item)
    out["node_id"] = node_name
    out["db_path"] = None
    raw_id = str(out.get("item_id") or "")
    if raw_id.startswith("local:"):
        out["item_id"] = f"{node_name}:{raw_id[len('local:'):]}"
    elif not raw_id.startswith(f"{node_name}:"):
        cat = str(out.get("category") or "item")
        ref = str(out.get("decision_id") or out.get("goal_id") or "unknown")
        sid = str(out.get("store_id") or "remote")
        out["item_id"] = f"{node_name}:{sid}:{cat}:{ref}"
    if out.get("category") == "delivered":
        gid = str(out.get("goal_id") or "")
        out["fetch_command"] = f"kapi remote fetch --node {node_name} --goal {gid}"
    return out


def collect_inbox(
    *,
    local_stores: list[Path] | None = None,
    registry_path: Path | None = None,
    nodes_path: Path | None = None,
    include_remote: bool = False,
    include_delivered: bool = True,
    remote_timeout_sec: float = 8.0,
    transport_factory: Callable[..., Any] | None = None,
    goal_id: str | None = None,
) -> dict[str, Any]:
    """Scan local stores and optionally remote nodes into a prioritized Attention Inbox."""
    items: list[dict[str, Any]] = []
    running_goals: list[dict[str, Any]] = []
    summary = {"needs_you": 0, "delivered": 0, "running": 0, "waiting_auto": 0}
    node_health: list[dict[str, Any]] = []

    store_specs: list[dict[str, Any]] = []
    seen_dbs: set[str] = set()
    if local_stores is not None:
        for p in local_stores:
            db_p = Path(p).expanduser().resolve()
            key = str(db_p)
            if key in seen_dbs:
                continue
            seen_dbs.add(key)
            if db_p.is_file():
                store_specs.append(
                    {
                        "store_id": _store_id_for_path(db_p),
                        "db_path": key,
                        "label": db_p.parent.name,
                    }
                )
    else:
        for entry in discover_local_stores(registry_path=registry_path, include_v3_scan=True):
            key = str(Path(entry["db_path"]).expanduser().resolve())
            if key in seen_dbs or not entry.get("exists"):
                continue
            seen_dbs.add(key)
            store_specs.append(entry)

    local_scanned = 0
    local_errors: list[str] = []
    for spec in store_specs:
        db_p = Path(spec["db_path"])
        try:
            proj = _project_store_inbox(
                KapiStore(db_p),
                node_id="local",
                store_id=spec.get("store_id"),
                store_label=spec.get("label"),
                include_delivered=include_delivered,
                goal_id_filter=goal_id,
            )
            local_scanned += 1
            items.extend(proj["items"])
            running_goals.extend(proj["running_goals"])
            for k in summary:
                summary[k] += int(proj["summary"].get(k, 0))
        except Exception as exc:
            local_errors.append(_oracle._redact(f"{db_p.name}: {exc}")[:160])

    local_health: dict[str, Any] = {
        "node_id": "local",
        "status": "online",
        "stores_count": local_scanned,
    }
    if local_errors:
        local_health["warnings"] = local_errors
    node_health.append(local_health)

    if include_remote:
        try:
            nodes = _remote_node.load_nodes(nodes_path)
        except Exception as exc:
            nodes = {}
            node_health.append(
                {
                    "node_id": "remote_registry",
                    "status": "offline",
                    "error": _oracle._redact(str(exc))[:240],
                }
            )

        if nodes:
            def _fetch_one(node_name: str, cfg: _remote_node.NodeConfig) -> tuple[str, dict[str, Any] | None, str | None]:
                try:
                    tx = _make_transport_for_node(
                        cfg,
                        timeout_sec=float(remote_timeout_sec),
                        transport_factory=transport_factory,
                    )
                    res = tx.list_decisions(include_delivered=include_delivered, goal_id=goal_id)
                    return node_name, res, None
                except Exception as exc:
                    return node_name, None, _oracle._redact(str(exc))[:240]

            max_workers = max(1, min(8, len(nodes)))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = {pool.submit(_fetch_one, name, cfg): (name, cfg) for name, cfg in sorted(nodes.items())}
                remote_results: dict[str, tuple[dict[str, Any] | None, str | None, _remote_node.NodeConfig]] = {}
                for fut in as_completed(futs):
                    name, cfg = futs[fut]
                    _, data, err = fut.result()
                    remote_results[name] = (data, err, cfg)

            for name in sorted(remote_results):
                data, err, cfg = remote_results[name]
                if err is not None or not isinstance(data, dict):
                    node_health.append(
                        {
                            "node_id": name,
                            "transport": cfg.transport,
                            "status": "offline",
                            "error": err or "unreachable",
                        }
                    )
                    continue
                rem_items = [
                    _rewrite_remote_item(it, name)
                    for it in (data.get("items") or [])
                    if isinstance(it, dict)
                ]
                rem_running = [
                    {**rg, "node_id": name}
                    for rg in (data.get("running_goals") or [])
                    if isinstance(rg, dict)
                ]
                items.extend(rem_items)
                running_goals.extend(rem_running)
                rem_summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
                for k in summary:
                    summary[k] += int(rem_summary.get(k, 0))
                node_health.append(
                    {
                        "node_id": name,
                        "transport": cfg.transport,
                        "status": "online",
                        "items_count": len(rem_items),
                    }
                )

    items.sort(
        key=lambda it: (
            int(it.get("priority", 99)),
            float(it.get("created_at") or 0.0),
            str(it.get("item_id") or ""),
        )
    )
    return {
        "ok": True,
        "summary": summary,
        "items": items,
        "running_goals": running_goals,
        "node_health": node_health,
    }


def get_inbox_item(item_id: str, **collect_kwargs: Any) -> dict[str, Any]:
    """Retrieve a single inbox item by `item_id` (or raise `NotFoundError`)."""
    needle = str(item_id or "").strip()
    if not needle:
        raise NotFoundError("inbox item_id is required")
    inbox = collect_inbox(**collect_kwargs)
    for item in inbox["items"]:
        if str(item.get("item_id") or "") == needle:
            return {"ok": True, "item": item, "node_health": inbox["node_health"]}
    raise NotFoundError(f"inbox item not found: {needle}")


# ---------------------------------------------------------------------------
# 4. Owner-Routed CAS Decision Execution & Full-Command Idempotency
# ---------------------------------------------------------------------------


def _idempotency_paths(db_path: Path) -> tuple[Path, Path]:
    resolved = Path(db_path).expanduser().resolve()
    lock_path = resolved.parent / f"{resolved.stem}.hub_decisions.lock"
    journal_path = resolved.parent / f"{resolved.stem}.hub_idempotency.json"
    return lock_path, journal_path


def _load_idempotency_journal(journal_path: Path) -> dict[str, dict[str, Any]]:
    if not journal_path.is_file():
        return {}
    try:
        raw = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    entries = raw.get("entries") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {str(k): dict(v) for k, v in entries.items() if isinstance(v, dict)}


def _save_idempotency_journal(journal_path: Path, entries: dict[str, dict[str, Any]]) -> None:
    if len(entries) > _MAX_IDEMPOTENCY_JOURNAL_ENTRIES:
        sorted_keys = sorted(
            entries.keys(),
            key=lambda k: float(entries[k].get("recorded_at") or 0.0),
        )
        for old_k in sorted_keys[: len(entries) - _MAX_IDEMPOTENCY_JOURNAL_ENTRIES]:
            del entries[old_k]
    payload = json.dumps({"version": 1, "entries": entries}, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(journal_path, payload, mode=0o600)


def _parse_item_id(item_id: str | None) -> tuple[str | None, str | None]:
    """Extract ``(node_id, store_id)`` from canonical item_id ``<node>:<store>:<cat>:<id>``."""
    if not isinstance(item_id, str) or not item_id.strip():
        return None, None
    parts = item_id.strip().split(":")
    if len(parts) < 4:
        return None, None
    node_part = parts[0].strip() or None
    store_part = parts[1].strip() or None
    return node_part, store_part


def _resolve_local_db_for_goal(
    goal_id: str,
    *,
    db_path: str | Path | None = None,
    item_id: str | None = None,
    node_id: str = "local",
    registry_path: Path | None = None,
    allowed_dbs: set[Path] | None = None,
) -> Path:
    item_node, item_store_id = _parse_item_id(item_id)
    if item_node is not None and item_node != node_id:
        raise ConflictError(f"item_node_mismatch: item_id node {item_node!r} != {node_id!r}")

    if db_path is not None and str(db_path).strip():
        resolved = Path(db_path).expanduser().resolve()
        if allowed_dbs is not None and resolved not in allowed_dbs:
            raise ValueError("invalid_store_path: db_path is not an authorized Hub local store")
        if not resolved.is_file():
            raise NotFoundError(f"local store not found: {resolved}")
        if item_store_id is not None and _store_id_for_path(resolved) != item_store_id:
            raise ConflictError(
                f"item_store_mismatch: db_path store {_store_id_for_path(resolved)!r} != {item_store_id!r}"
            )
        return resolved

    if allowed_dbs is not None:
        candidates = sorted(allowed_dbs)
    else:
        candidates = [
            Path(entry["db_path"]).expanduser().resolve()
            for entry in discover_local_stores(registry_path=registry_path, include_v3_scan=True)
            if entry.get("exists")
        ]

    if item_store_id is not None:
        store_matches = [c for c in candidates if _store_id_for_path(c) == item_store_id]
        owning: list[Path] = []
        for cand in store_matches:
            try:
                KapiStore(cand).get_goal(goal_id)
                owning.append(cand)
            except Exception:
                continue
        if len(owning) == 1:
            return owning[0]
        if len(owning) > 1:
            raise ConflictError(f"ambiguous_local_goal_owner:{goal_id}")
        raise NotFoundError(f"local store {item_store_id!r} owning goal {goal_id!r} not found")

    owning_all: list[Path] = []
    for cand in candidates:
        try:
            KapiStore(cand).get_goal(goal_id)
            owning_all.append(cand)
        except NotFoundError:
            continue
        except Exception:
            continue
    if len(owning_all) == 1:
        return owning_all[0]
    if len(owning_all) > 1:
        raise ConflictError(
            f"ambiguous_local_goal_owner:{goal_id}: found in {len(owning_all)} stores; specify --db or --item-id"
        )
    raise NotFoundError(f"local store owning goal {goal_id!r} not found")


def _parse_strict_non_neg_float(val: Any, field_name: str, *, max_value: float) -> float:
    if val is None:
        return 0.0
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    num = float(val)
    if not math.isfinite(num) or num < 0.0 or num > float(max_value):
        raise ValueError(f"{field_name} must be between 0 and {max_value}")
    return num


def _parse_strict_non_neg_int(val: Any, field_name: str, *, max_value: int = 100) -> int:
    if val is None:
        return 0
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{field_name} must be an integer")
    if val < 0 or val > max_value:
        raise ValueError(f"{field_name} must be between 0 and {max_value}")
    return int(val)


def execute_hub_decision(
    *,
    item_id: str | None = None,
    node_id: str = "local",
    db_path: str | Path | None = None,
    goal_id: str,
    decision_id: str | None = None,
    decision: str,
    expected_revision: int,
    facts_digest: str | None = None,
    idempotency_key: str,
    add_total_budget_usd: float | None = None,
    add_daily_budget_usd: float | None = None,
    add_max_rounds: int | None = None,
    retry_failed_tasks: bool = False,
    resume_goal: bool = True,
    note: str = "",
    caller_host: str = "hub",
    nodes_path: Path | None = None,
    transport_factory: Callable[..., Any] | None = None,
    registry_path: Path | None = None,
    max_budget_bump_usd: float = DEFAULT_MAX_HUB_BUDGET_BUMP_USD,
) -> dict[str, Any]:
    """Execute an owner-routed CAS decision with `facts_digest` and full `command_digest` idempotency."""
    clean_goal_id = str(goal_id or "").strip()
    if not clean_goal_id:
        raise ValueError("goal_id is required")
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
        raise ValueError("expected_revision must be an integer")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key.strip()) > 128:
        raise ValueError("idempotency_key must be a non-empty string <= 128 chars")
    clean_idem = idempotency_key.strip()
    clean_decision = str(decision or "").strip().lower()
    clean_decision_id = str(decision_id).strip() if (decision_id is not None and str(decision_id).strip()) else None
    clean_node_id = str(node_id or "local").strip() or "local"

    if not isinstance(retry_failed_tasks, bool):
        raise ValueError("retry_failed_tasks must be a boolean")
    if not isinstance(resume_goal, bool):
        raise ValueError("resume_goal must be a boolean")

    add_total = _parse_strict_non_neg_float(
        add_total_budget_usd, "add_total_budget_usd", max_value=float(max_budget_bump_usd)
    )
    add_daily = _parse_strict_non_neg_float(
        add_daily_budget_usd, "add_daily_budget_usd", max_value=float(max_budget_bump_usd)
    )
    add_rounds = _parse_strict_non_neg_int(add_max_rounds, "add_max_rounds", max_value=100)
    clean_note = str(note or "").strip()[:500]
    clean_facts_digest = str(facts_digest).strip() if (facts_digest is not None and str(facts_digest).strip()) else None

    if clean_decision_id is not None:
        if clean_decision not in ("approved", "rejected"):
            raise ValueError("approval decision must be 'approved' or 'rejected'")
        eff_retry_failed = bool(retry_failed_tasks)
        eff_resume_goal = bool(resume_goal) if clean_decision == "approved" else False
    else:
        if clean_decision not in ("resume", "retry_failed", "pause"):
            raise ValueError("blocker decision must be 'resume', 'retry_failed', or 'pause'")
        eff_retry_failed = bool(retry_failed_tasks) or (clean_decision == "retry_failed")
        eff_resume_goal = clean_decision in ("resume", "retry_failed")

    cmd_payload = {
        "goal_id": clean_goal_id,
        "decision_id": clean_decision_id,
        "decision": clean_decision,
        "add_total_budget_usd": round(add_total, 6),
        "add_daily_budget_usd": round(add_daily, 6),
        "add_max_rounds": int(add_rounds),
        "retry_failed_tasks": eff_retry_failed,
        "resume_goal": eff_resume_goal,
        "note": clean_note,
    }
    command_digest = compute_command_digest(cmd_payload)

    # Remote routing: Fail-Closed with `remote_node_offline` when unreachable
    if clean_node_id != "local":
        item_node, _item_sid = _parse_item_id(item_id)
        if item_node is not None and item_node != clean_node_id:
            raise ConflictError(
                f"item_node_mismatch: item_id node {item_node!r} != {clean_node_id!r}"
            )
        forwarded_item_id = (
            f"local:{item_id[len(clean_node_id) + 1:]}"
            if isinstance(item_id, str) and item_id.startswith(f"{clean_node_id}:")
            else item_id
        )
        try:
            cfg = _remote_node.get_node(clean_node_id, path=nodes_path)
        except RemoteNodeError as exc:
            raise RemoteNodeError(
                "remote_node_offline",
                f"Remote node {clean_node_id!r} is unavailable: {exc}",
                details={"node_id": clean_node_id, "cause": exc.code},
            ) from exc

        remote_payload = {
            "item_id": forwarded_item_id,
            "goal_id": clean_goal_id,
            "decision_id": clean_decision_id,
            "decision": clean_decision,
            "expected_revision": int(expected_revision),
            "facts_digest": clean_facts_digest,
            "idempotency_key": clean_idem,
            "command_digest": command_digest,
            "add_total_budget_usd": add_total,
            "add_daily_budget_usd": add_daily,
            "add_max_rounds": add_rounds,
            "retry_failed_tasks": eff_retry_failed,
            "resume_goal": eff_resume_goal,
            "note": clean_note,
            "caller_host": str(caller_host or "hub"),
        }
        try:
            tx = _make_transport_for_node(cfg, timeout_sec=15.0, transport_factory=transport_factory)
            remote_resp = tx.decide_decision(remote_payload)
        except (ConflictError, NotFoundError, ValueError):
            raise
        except RemoteNodeError as exc:
            if exc.code in ("not_found", "goal_not_found"):
                raise NotFoundError(str(exc)) from exc
            if exc.code in ("bad_request", "invalid_decision_payload", "invalid_decision"):
                raise ValueError(str(exc)) from exc
            raise RemoteNodeError(
                "remote_node_offline",
                f"Remote node {clean_node_id!r} is offline/unreachable: {exc}",
                details={"node_id": clean_node_id, "cause": exc.code},
            ) from exc
        except (OSError, TimeoutError) as exc:
            raise RemoteNodeError(
                "remote_node_offline",
                f"Remote node {clean_node_id!r} is offline/unreachable: {exc}",
                details={"node_id": clean_node_id},
            ) from exc

        out = dict(remote_resp) if isinstance(remote_resp, dict) else {"ok": True}
        out["node_id"] = clean_node_id
        out.setdefault("command_digest", command_digest)
        return out

    # Local authoritative execution under per-store atomic lock
    resolved_db = _resolve_local_db_for_goal(
        clean_goal_id,
        db_path=db_path,
        item_id=item_id,
        node_id="local",
        registry_path=registry_path,
    )
    lock_path, journal_path = _idempotency_paths(resolved_db)

    with _atomic_file_lock(lock_path):
        entries = _load_idempotency_journal(journal_path)
        existing_entry = entries.get(clean_idem)
        if existing_entry is not None:
            stored_digest = str(existing_entry.get("command_digest") or "")
            if not hmac.compare_digest(stored_digest, command_digest):
                raise ConflictError("idempotency_command_conflict")
            stored_resp = existing_entry.get("response")
            replay_out = dict(stored_resp) if isinstance(stored_resp, dict) else {"ok": True}
            replay_out["ok"] = True
            replay_out["idempotent_replay"] = True
            replay_out["command_digest"] = command_digest
            return replay_out

        ro_store = KapiStore(resolved_db)
        goal = ro_store.get_goal(clean_goal_id)

        # Durable SQLite-transactional idempotency lookup (database-wide across goals & approvals;
        # survives crash before journal write or journal eviction beyond 500 entries without DDL changes).
        durable_ev = ro_store.find_decision_idempotency_event(clean_idem)
        if durable_ev is not None:
            ev_payload = durable_ev.get("payload") or {}
            stored_digest = str(ev_payload.get("command_digest") or "")
            if not stored_digest or not hmac.compare_digest(stored_digest, command_digest):
                raise ConflictError("idempotency_command_conflict")
            if str(durable_ev.get("goal_id") or "") != clean_goal_id:
                raise ConflictError("idempotency_command_conflict")
            if clean_decision_id is not None and ev_payload.get("approval_id") not in (None, clean_decision_id):
                raise ConflictError("idempotency_command_conflict")
            replay_out: dict[str, Any] = {
                "ok": True,
                "node_id": "local",
                "goal_id": clean_goal_id,
                "decision_id": clean_decision_id,
                "decision": clean_decision,
                "command_digest": command_digest,
                "idempotent_replay": True,
                "goal": goal,
            }
            if clean_decision_id is not None:
                apr_re = ro_store.get_approval(clean_decision_id)
                replay_out["approval"] = {**apr_re, "idempotent_replay": True}
            entries[clean_idem] = {
                "command_digest": command_digest,
                "recorded_at": time.time(),
                "response": replay_out,
            }
            _save_idempotency_journal(journal_path, entries)
            return replay_out

        snap = ro_store.get_budget_snapshot(clean_goal_id)

        if clean_decision_id is not None:
            apr = ro_store.get_approval(clean_decision_id)
            if str(apr.get("goal_id") or "") != clean_goal_id:
                raise ConflictError("approval_goal_mismatch")
            if str(apr.get("status") or "") != "pending":
                if apr.get("decision_idempotency_key") == clean_idem:
                    # Without a verifiable durable command_digest in SQLite or the journal,
                    # fail closed instead of replaying a potentially altered command payload.
                    raise ConflictError("idempotency_command_conflict")
                raise ConflictError(f"approval {clean_decision_id} already decided ({apr['status']})")

            current_facts_digest = compute_approval_facts_digest(goal, apr, snap)
            if clean_facts_digest is not None and not hmac.compare_digest(clean_facts_digest, current_facts_digest):
                raise ConflictError("stale_decision_facts")

            hstore = _host.HostStore(
                resolved_db,
                str(caller_host or "hub"),
                approval_id=clean_decision_id,
                revision=int(expected_revision),
                idempotency_key=clean_idem,
            )
            apr_res = hstore.decide_approval(
                clean_decision_id,
                decision=clean_decision,
                note=clean_note,
                resume_goal=eff_resume_goal,
                add_total_budget_usd=add_total,
                add_daily_budget_usd=add_daily,
                add_max_rounds=add_rounds,
                retry_failed_tasks=eff_retry_failed,
                expected_revision=int(expected_revision),
                idempotency_key=clean_idem,
                command_digest=command_digest,
            )

            gate_info = None
            if KapiStore(resolved_db).get_orca_gate(clean_decision_id) is not None:
                from . import orca_worker

                try:
                    gate_info = orca_worker.resolve_mirrored_gate(KapiStore(resolved_db), clean_decision_id)
                except Exception as gate_exc:
                    gate_info = {"resolved": False, "error": type(gate_exc).__name__}

            updated_goal = KapiStore(resolved_db).get_goal(clean_goal_id)
            result: dict[str, Any] = {
                "ok": True,
                "node_id": "local",
                "goal_id": clean_goal_id,
                "decision_id": clean_decision_id,
                "decision": clean_decision,
                "command_digest": command_digest,
                "facts_digest": current_facts_digest,
                "idempotent_replay": bool(apr_res.get("idempotent_replay", False)),
                "approval": apr_res,
                "goal": updated_goal,
            }
            if gate_info is not None:
                result["orca_gate"] = gate_info
        else:
            current_facts_digest = compute_blocker_facts_digest(goal, snap)
            if clean_facts_digest is not None and not hmac.compare_digest(clean_facts_digest, current_facts_digest):
                raise ConflictError("stale_decision_facts")

            hstore = _host.HostStore(resolved_db, str(caller_host or "hub"))
            if clean_decision == "pause":
                updated_goal = hstore.update_goal_phase(
                    clean_goal_id,
                    expected_revision=int(expected_revision),
                    phase="paused",
                    blocked_code="manual_pause",
                    blocked_message=clean_note or "Paused from Kapi Hub",
                    idempotency_key=clean_idem,
                    command_digest=command_digest,
                )
            else:
                resume_fn = getattr(hstore, "resume_goal", None)
                if callable(resume_fn):
                    updated_goal = resume_fn(
                        clean_goal_id,
                        expected_revision=int(expected_revision),
                        add_total_budget_usd=add_total,
                        add_daily_budget_usd=add_daily,
                        add_max_rounds=add_rounds,
                        retry_failed_tasks=eff_retry_failed,
                    )
                else:
                    updated_goal = hstore.update_goal_phase(
                        clean_goal_id,
                        expected_revision=int(expected_revision),
                        phase="active",
                        add_total_budget_usd=add_total,
                        add_daily_budget_usd=add_daily,
                        add_max_rounds=add_rounds,
                        retry_failed_tasks=eff_retry_failed,
                        idempotency_key=clean_idem,
                        command_digest=command_digest,
                    )
            result = {
                "ok": True,
                "node_id": "local",
                "goal_id": clean_goal_id,
                "decision_id": None,
                "decision": clean_decision,
                "command_digest": command_digest,
                "facts_digest": current_facts_digest,
                "idempotent_replay": False,
                "goal": updated_goal,
            }

        entries[clean_idem] = {
            "command_digest": command_digest,
            "recorded_at": time.time(),
            "response": result,
        }
        _save_idempotency_journal(journal_path, entries)
        return result


# ---------------------------------------------------------------------------
# 5. Authenticated Hub HTTP Server & Zero-CDN Mobile/Desktop SPA
# ---------------------------------------------------------------------------


def _render_hub_ui_html(*, default_include_remote: bool = False) -> str:
    """Zero-CDN, XSS-safe (DOM textContent only) Federated Human Decision Hub SPA."""
    remote_js = "true" if default_include_remote else "false"
    remote_label = "Remote: ON" if default_include_remote else "Remote: OFF"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />
<title>Kapi {__version__} · Decision Hub</title>
<style>
:root{{--bg:#0d1117;--card:#161b22;--card2:#1f2733;--fg:#e6edf3;--muted:#8b949e;--border:#30363d;--ok:#2ea043;--warn:#d29922;--err:#f85149;--accent:#2f81f7}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;line-height:1.45;padding:16px}}
.wrap{{max-width:900px;margin:0 auto}}
header{{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:14px;flex-wrap:wrap}}
h1{{font-size:19px;margin:0}}
h2{{font-size:13px;margin:18px 0 8px;color:var(--muted);text-transform:uppercase;letter-spacing:.06em}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px;margin-bottom:12px}}
.row{{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}}
.tabs{{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}}
.tab{{padding:8px 14px;border-radius:8px;border:1px solid var(--border);background:var(--card);color:var(--fg);cursor:pointer;font-weight:600;font-size:13px}}
.tab.active{{background:var(--accent);border-color:var(--accent);color:#fff}}
.nodes{{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}}
.badge{{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600;background:var(--card2);border:1px solid var(--border)}}
.badge.online{{color:var(--ok);border-color:var(--ok)}}
.badge.offline{{color:var(--err);border-color:var(--err)}}
.badge.p0{{color:#ffa657;border-color:#d29922}}
.badge.p1{{color:#f85149;border-color:#f85149}}
.badge.p2{{color:var(--ok);border-color:var(--ok)}}
.trusted-box{{background:var(--card2);border-left:3px solid var(--accent);padding:10px;border-radius:6px;margin:8px 0;font-size:13px}}
.untrusted-box{{background:#241a10;border-left:3px solid var(--warn);padding:10px;border-radius:6px;margin:8px 0;font-size:12px;color:#f0c674;white-space:pre-wrap;word-break:break-word}}
.grid-inputs{{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px;margin-top:8px}}
label{{display:block;font-size:11px;color:var(--muted);margin-bottom:2px}}
input{{width:100%;padding:8px 10px;border-radius:8px;border:1px solid var(--border);background:var(--card2);color:var(--fg);font-size:14px}}
.actions{{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}}
button{{cursor:pointer;border:none;border-radius:8px;padding:9px 14px;font-size:13px;font-weight:600;color:#fff;background:var(--accent)}}
button.ok{{background:#238636}}
button.danger{{background:#da3633}}
button.muted{{background:#30363d}}
button:disabled{{opacity:.5;cursor:not-allowed}}
.small{{font-size:12px;color:var(--muted)}}
.mono{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}}
.err-banner{{background:#3b1318;border:1px solid var(--err);color:#fecaca;padding:10px;border-radius:8px;margin-bottom:10px;display:none}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Kapi {__version__} · Federated Decision Hub</h1>
    <div class="row">
      <button id="remoteToggleBtn" class="muted" style="display:none">{remote_label}</button>
      <button id="refreshBtn" class="muted" style="display:none">Refresh</button>
      <button id="logoutBtn" class="muted" style="display:none">Lock</button>
    </div>
  </header>
  <div id="errBanner" class="err-banner"></div>
  <div id="authCard" class="card">
    <div style="font-weight:600;margin-bottom:6px">Authenticate (Bearer token stored in sessionStorage only)</div>
    <input id="tokInput" type="password" placeholder="Paste Kapi Hub Bearer Token" autocomplete="off" />
    <div class="actions"><button id="loginBtn">Unlock Hub</button></div>
  </div>
  <div id="app" style="display:none">
    <div id="nodeBar" class="nodes"></div>
    <div class="tabs">
      <button id="tabNeeds" class="tab active">NEEDS YOU (0)</button>
      <button id="tabDelivered" class="tab">DELIVERED (0)</button>
      <button id="tabRunning" class="tab">RUNNING (0)</button>
    </div>
    <section id="secNeeds"></section>
    <section id="secDelivered" style="display:none"></section>
    <section id="secRunning" style="display:none"></section>
  </div>
</div>
<script>
const KEY = "kapi_hub_token";
const SERVER_REMOTE_ALLOWED = {remote_js};
let includeRemote = SERVER_REMOTE_ALLOWED;
let activeTab = "needs";
let lastData = null;
const cardIdemCache = new Map();

function getTok() {{ return sessionStorage.getItem(KEY) || ""; }}
function setErr(msg) {{
  const el = document.getElementById("errBanner");
  if (!msg) {{ el.style.display = "none"; el.textContent = ""; return; }}
  el.textContent = msg;
  el.style.display = "block";
}}
function mk(tag, cls, text) {{
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = String(text);
  return e;
}}
function stableIdemKey(cardKey, payloadSig) {{
  const full = cardKey + "::" + payloadSig;
  if (!cardIdemCache.has(full)) {{
    cardIdemCache.set(full, "hub-" + Date.now() + "-" + Math.random().toString(16).slice(2, 10));
  }}
  return cardIdemCache.get(full);
}}
async function api(path, opts = {{}}) {{
  const headers = Object.assign({{"Authorization": "Bearer " + getTok()}}, opts.headers || {{}});
  if (opts.method === "POST") {{
    headers["Content-Type"] = "application/json";
    headers["X-Kapi-Action"] = "1";
  }}
  const res = await fetch(path, Object.assign({{}}, opts, {{headers}}));
  const data = await res.json().catch(() => ({{}}));
  if (!res.ok) {{
    const err = new Error(data.message || data.error || ("HTTP " + res.status));
    err.status = res.status;
    throw err;
  }}
  return data;
}}
function switchTab(name) {{
  activeTab = name;
  document.getElementById("tabNeeds").className = "tab" + (name === "needs" ? " active" : "");
  document.getElementById("tabDelivered").className = "tab" + (name === "delivered" ? " active" : "");
  document.getElementById("tabRunning").className = "tab" + (name === "running" ? " active" : "");
  document.getElementById("secNeeds").style.display = name === "needs" ? "block" : "none";
  document.getElementById("secDelivered").style.display = name === "delivered" ? "block" : "none";
  document.getElementById("secRunning").style.display = name === "running" ? "block" : "none";
}}
function renderNodes(healthList) {{
  const bar = document.getElementById("nodeBar");
  bar.textContent = "";
  for (const n of (healthList || [])) {{
    const cls = n.status === "online" ? "badge online" : "badge offline";
    const label = n.node_id + ": " + n.status + (n.error ? " (" + n.error.slice(0, 48) + ")" : "");
    bar.appendChild(mk("span", cls, label));
  }}
}}
function isNodeOffline(nodeId) {{
  if (!lastData || !lastData.node_health) return false;
  const hit = lastData.node_health.find((n) => n.node_id === nodeId);
  return Boolean(hit && hit.status !== "online");
}}
async function submitDecision(item, decision, extras, btn) {{
  btn.disabled = true;
  setErr("");
  const payload = Object.assign({{
    item_id: item.item_id,
    node_id: item.node_id || "local",
    db_path: item.db_path || null,
    goal_id: item.goal_id,
    decision_id: item.decision_id || null,
    decision: decision,
    expected_revision: item.goal_revision,
    facts_digest: item.facts_digest,
  }}, extras || {{}});
  payload.idempotency_key = stableIdemKey(item.item_id, JSON.stringify(payload));
  try {{
    await api("/api/v1/inbox/decide", {{ method: "POST", body: JSON.stringify(payload) }});
    await loadInbox();
  }} catch (e) {{
    setErr(e.message);
    btn.disabled = false;
  }}
}}
function renderNeeds(items) {{
  const root = document.getElementById("secNeeds");
  root.textContent = "";
  if (!items.length) {{
    root.appendChild(mk("div", "card small", "All clear — nothing waiting on you."));
    return;
  }}
  for (const item of items) {{
    const card = mk("div", "card");
    const offline = isNodeOffline(item.node_id);
    const top = mk("div", "row");
    top.appendChild(mk("strong", "", "[" + item.node_id + " / " + (item.store_label || "local") + "] " + (item.goal_title || item.goal_id)));
    top.appendChild(mk("span", "badge " + (item.priority === 0 ? "p0" : "p1"), item.category + " · rev " + item.goal_revision));
    card.appendChild(top);

    const trusted = mk("div", "trusted-box");
    trusted.appendChild(mk("div", "", "TRUSTED KAPI STATE · Goal: " + item.goal_id + (item.decision_id ? " · Decision: " + item.decision_id : "")));
    trusted.appendChild(mk("div", "", "Phase: " + item.goal_phase + " · Blocked: " + (item.blocked_code || "none") + " · Spend: " + (item.spend_summary || "")));
    const det = item.details || {{}};
    if (det.needed_usd !== null && det.needed_usd !== undefined) {{
      trusted.appendChild(mk("div", "", "Shortfall: needed $" + Number(det.needed_usd).toFixed(2) + " · committed $" + Number(det.committed_usd || 0).toFixed(2) + " / $" + Number(det.current_total_usd || 0).toFixed(2) + (det.suggested_add_usd ? " · suggested +$" + Number(det.suggested_add_usd).toFixed(2) : "")));
    }}
    trusted.appendChild(mk("div", "mono small", "facts_digest: " + (item.facts_digest || "").slice(0, 16)));
    card.appendChild(trusted);

    const ctxText = [item.title || "", item.blocked_message || "", item.last_error || "", item.redacted_note || ""].filter(Boolean).join("\\n");
    if (ctxText) {{
      card.appendChild(mk("div", "untrusted-box", "UNTRUSTED CONTEXT (verify before confirming):\\n" + ctxText));
    }}

    const inputsWrap = mk("div", "grid-inputs");
    const addTotalIn = mk("input"); addTotalIn.type = "number"; addTotalIn.step = "0.5"; addTotalIn.min = "0";
    addTotalIn.value = det.suggested_add_usd ? String(det.suggested_add_usd) : "0";
    const addDailyIn = mk("input"); addDailyIn.type = "number"; addDailyIn.step = "0.5"; addDailyIn.min = "0"; addDailyIn.value = "0";
    const addRoundsIn = mk("input"); addRoundsIn.type = "number"; addRoundsIn.step = "1"; addRoundsIn.min = "0";
    addRoundsIn.value = det.suggested_add_rounds ? String(det.suggested_add_rounds) : "0";
    const noteIn = mk("input"); noteIn.type = "text"; noteIn.placeholder = "Optional decision note";

    for (const [lbl, inp] of [["Add Total USD", addTotalIn], ["Add Daily USD", addDailyIn], ["Add Max Rounds", addRoundsIn], ["Note", noteIn]]) {{
      const box = mk("div");
      box.appendChild(mk("label", "", lbl));
      box.appendChild(inp);
      inputsWrap.appendChild(box);
    }}
    card.appendChild(inputsWrap);

    const acts = mk("div", "actions");
    if (item.category === "approval") {{
      const btnApprove = mk("button", "ok", "Approve & Resume");
      btnApprove.disabled = offline;
      btnApprove.onclick = () => submitDecision(item, "approved", {{
        add_total_budget_usd: Number(addTotalIn.value || 0),
        add_daily_budget_usd: Number(addDailyIn.value || 0),
        add_max_rounds: parseInt(addRoundsIn.value || "0", 10) || 0,
        resume_goal: true,
        retry_failed_tasks: false,
        note: noteIn.value || "Approved via Kapi Hub",
      }}, btnApprove);
      const btnReject = mk("button", "danger", "Reject");
      btnReject.disabled = offline;
      btnReject.onclick = () => submitDecision(item, "rejected", {{
        add_total_budget_usd: 0,
        add_daily_budget_usd: 0,
        add_max_rounds: 0,
        resume_goal: false,
        retry_failed_tasks: false,
        note: noteIn.value || "Rejected via Kapi Hub",
      }}, btnReject);
      acts.appendChild(btnApprove);
      acts.appendChild(btnReject);
    }} else {{
      const btnResume = mk("button", "ok", "Resume Goal");
      btnResume.disabled = offline;
      btnResume.onclick = () => submitDecision(item, "resume", {{
        add_total_budget_usd: Number(addTotalIn.value || 0),
        add_daily_budget_usd: Number(addDailyIn.value || 0),
        add_max_rounds: parseInt(addRoundsIn.value || "0", 10) || 0,
        resume_goal: true,
        retry_failed_tasks: false,
        note: noteIn.value || "Resumed via Kapi Hub",
      }}, btnResume);
      const btnRetry = mk("button", "", "Retry Failed Tasks");
      btnRetry.disabled = offline;
      btnRetry.onclick = () => submitDecision(item, "retry_failed", {{
        add_total_budget_usd: Number(addTotalIn.value || 0),
        add_daily_budget_usd: Number(addDailyIn.value || 0),
        add_max_rounds: parseInt(addRoundsIn.value || "0", 10) || 0,
        resume_goal: true,
        retry_failed_tasks: true,
        note: noteIn.value || "Retry failed tasks via Kapi Hub",
      }}, btnRetry);
      acts.appendChild(btnResume);
      acts.appendChild(btnRetry);
    }}
    card.appendChild(acts);
    root.appendChild(card);
  }}
}}
function renderDelivered(items) {{
  const root = document.getElementById("secDelivered");
  root.textContent = "";
  if (!items.length) {{
    root.appendChild(mk("div", "card small", "No delivered goals yet."));
    return;
  }}
  for (const item of items) {{
    const card = mk("div", "card");
    const top = mk("div", "row");
    top.appendChild(mk("strong", "", "[" + item.node_id + " / " + (item.store_label || "local") + "] " + (item.goal_title || item.goal_id)));
    top.appendChild(mk("span", "badge p2", "verified"));
    card.appendChild(top);
    const cp = item.latest_checkpoint || {{}};
    card.appendChild(mk("div", "small", "Branch: " + (item.goal_branch || "-") + " · SHA: " + (cp.commit_sha || "-").slice(0, 12) + " · Spend: " + (item.spend_summary || "")));
    if (item.fetch_command) {{
      card.appendChild(mk("div", "trusted-box mono", item.fetch_command));
    }}
    root.appendChild(card);
  }}
}}
function renderRunning(goals) {{
  const root = document.getElementById("secRunning");
  root.textContent = "";
  if (!goals.length) {{
    root.appendChild(mk("div", "card small", "No currently running goals."));
    return;
  }}
  for (const g of goals) {{
    const card = mk("div", "card");
    const top = mk("div", "row");
    top.appendChild(mk("strong", "", "[" + g.node_id + " / " + (g.store_label || "local") + "] " + (g.goal_title || g.goal_id)));
    top.appendChild(mk("span", "badge online", g.wait_kind ? ("waiting:" + g.wait_kind) : g.phase));
    card.appendChild(top);
    card.appendChild(mk("div", "small", g.goal_id + " · rev " + g.revision + " · " + (g.spend_summary || "")));
    root.appendChild(card);
  }}
}}
async function loadInbox() {{
  setErr("");
  try {{
    const data = await api("/api/v1/inbox?include_remote=" + (includeRemote ? "1" : "0"));
    lastData = data;
    renderNodes(data.node_health || []);
    const allItems = data.items || [];
    const needs = allItems.filter((it) => it.priority <= 1);
    const delivered = allItems.filter((it) => it.priority === 2);
    const running = data.running_goals || [];
    const sum = data.summary || {{}};
    document.getElementById("tabNeeds").textContent = "NEEDS YOU (" + (sum.needs_you ?? needs.length) + ")";
    document.getElementById("tabDelivered").textContent = "DELIVERED (" + (sum.delivered ?? delivered.length) + ")";
    document.getElementById("tabRunning").textContent = "RUNNING (" + ((sum.running || 0) + (sum.waiting_auto || 0)) + ")";
    renderNeeds(needs);
    renderDelivered(delivered);
    renderRunning(running);
  }} catch (e) {{
    if (e.status === 401) {{
      sessionStorage.removeItem(KEY);
      syncAuthView();
    }}
    setErr(e.message);
  }}
}}
function syncAuthView() {{
  const authed = Boolean(getTok());
  document.getElementById("authCard").style.display = authed ? "none" : "block";
  document.getElementById("app").style.display = authed ? "block" : "none";
  document.getElementById("refreshBtn").style.display = authed ? "inline-block" : "none";
  document.getElementById("remoteToggleBtn").style.display = authed ? "inline-block" : "none";
  document.getElementById("logoutBtn").style.display = authed ? "inline-block" : "none";
  if (authed) loadInbox();
}}
document.getElementById("loginBtn").onclick = () => {{
  const v = document.getElementById("tokInput").value.trim();
  if (!v) return setErr("Token required");
  sessionStorage.setItem(KEY, v);
  document.getElementById("tokInput").value = "";
  syncAuthView();
}};
document.getElementById("logoutBtn").onclick = () => {{ sessionStorage.removeItem(KEY); syncAuthView(); }};
document.getElementById("refreshBtn").onclick = () => loadInbox();
document.getElementById("remoteToggleBtn").onclick = () => {{
  includeRemote = !includeRemote;
  document.getElementById("remoteToggleBtn").textContent = "Remote: " + (includeRemote ? "ON" : "OFF");
  loadInbox();
}};
document.getElementById("tabNeeds").onclick = () => switchTab("needs");
document.getElementById("tabDelivered").onclick = () => switchTab("delivered");
document.getElementById("tabRunning").onclick = () => switchTab("running");
syncAuthView();
</script>
</body>
</html>"""


def make_hub_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8770,
    token: str,
    local_stores: list[Path] | None = None,
    registry_path: Path | None = None,
    nodes_path: Path | None = None,
    include_remote: bool = False,
    allow_unsafe_bind: bool = False,
    max_budget_bump_usd: float = DEFAULT_MAX_HUB_BUDGET_BUMP_USD,
    transport_factory: Callable[..., Any] | None = None,
) -> ThreadingHTTPServer:
    """Create an authenticated pure-stdlib HTTP Hub server (`GET /api/v1/inbox`, `POST /api/v1/inbox/decide`)."""
    bound_host = _control_plane.validate_bind_host(host, token=token, allow_unsafe_bind=allow_unsafe_bind)
    expected_token_bytes = token.strip().encode("utf-8")
    max_bump = max(0.0, float(max_budget_bump_usd))
    pinned_local_stores = [Path(p).expanduser().resolve() for p in local_stores] if local_stores is not None else None

    class _IPv6ThreadingHTTPServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6

    def _allowed_local_db_paths() -> list[Path]:
        if pinned_local_stores is not None:
            return [p for p in pinned_local_stores if p.is_file()]
        return [
            Path(entry["db_path"]).expanduser().resolve()
            for entry in discover_local_stores(registry_path=registry_path, include_v3_scan=True)
            if entry.get("exists")
        ]

    def _parse_bool_query(qs: dict[str, list[str]], key: str, default: bool) -> bool:
        vals = qs.get(key)
        if not vals:
            return default
        raw = str(vals[0]).strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        return default

    class HubHandler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            try:
                self.request.settimeout(15.0)
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'",
            )
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, raw, "application/json; charset=utf-8")

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization") or ""
            if not auth.startswith("Bearer "):
                self._send_json(401, {"ok": False, "error": "unauthorized", "message": "Bearer token required"})
                return False
            supplied = auth[7:].strip().encode("utf-8")
            if not hmac.compare_digest(supplied, expected_token_bytes):
                self._send_json(401, {"ok": False, "error": "unauthorized", "message": "Invalid Bearer token"})
                return False
            return True

        def _read_json_body(self) -> dict[str, Any] | None:
            if (self.headers.get("X-Kapi-Action") or "").strip() != "1":
                self._send_json(
                    403,
                    {"ok": False, "error": "missing_csrf_header", "message": "X-Kapi-Action: 1 header required"},
                )
                return None
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_content_type", "message": "Content-Type: application/json required"},
                )
                return None
            try:
                clen = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                return None
            if clen <= 0 or clen > MAX_HUB_POST_BODY_BYTES:
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_body_size", "message": f"Body must be 1..{MAX_HUB_POST_BODY_BYTES} bytes"},
                )
                return None
            raw = self.rfile.read(clen)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "invalid_json"})
                return None
            if not isinstance(parsed, dict):
                self._send_json(400, {"ok": False, "error": "json_object_required"})
                return None
            return parsed

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/health":
                self._send_json(200, {"ok": True, "version": __version__, "service": "kapi-hub"})
                return
            if path in ("/", "/index.html"):
                self._send_bytes(
                    200,
                    _render_hub_ui_html(default_include_remote=bool(include_remote)).encode("utf-8"),
                    "text/html; charset=utf-8",
                )
                return
            if not self._check_auth():
                return

            qs = parse_qs(parsed.query)
            eff_remote = bool(include_remote) and _parse_bool_query(qs, "include_remote", bool(include_remote))
            eff_delivered = _parse_bool_query(qs, "include_delivered", True)
            q_goal_id = (qs.get("goal_id") or [None])[0]

            if path == "/api/v1/inbox":
                inbox = collect_inbox(
                    local_stores=pinned_local_stores,
                    registry_path=registry_path,
                    nodes_path=nodes_path,
                    include_remote=eff_remote,
                    include_delivered=eff_delivered,
                    transport_factory=transport_factory,
                    goal_id=q_goal_id,
                )
                self._send_json(200, inbox)
                return

            parts = [unquote(p) for p in path.strip("/").split("/") if p]
            if len(parts) == 4 and parts[:3] == ["api", "v1", "workbench"]:
                wb_goal_id = parts[3]
                try:
                    allowed_dbs = _allowed_local_db_paths()
                    resolved_db = _resolve_local_db_for_goal(
                        wb_goal_id,
                        db_path=(qs.get("db_path") or [None])[0],
                        item_id=None,
                        node_id="local",
                        registry_path=registry_path,
                        allowed_dbs=allowed_dbs,
                    )
                    st = KapiStore(resolved_db)
                    g = st.get_goal(wb_goal_id)
                    tasks = st.list_tasks(wb_goal_id)
                    aprs = st.list_approvals(wb_goal_id, status="pending")
                    csts = st.list_constraints(wb_goal_id, active_only=False)
                    crev = len(csts) + sum(1 for c in csts if c.get("status") != "active")
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "goal_id": wb_goal_id,
                            "goal_revision": int(g["revision"]),
                            "constraints_revision": crev,
                            "phase": g["phase"],
                            "tasks": tasks,
                            "pending_approvals": aprs,
                            "constraints": csts,
                        },
                    )
                except (NotFoundError, ValueError, ConflictError) as exc:
                    code = 404 if isinstance(exc, NotFoundError) else (409 if isinstance(exc, ConflictError) else 400)
                    self._send_json(code, {"ok": False, "error": type(exc).__name__, "message": _oracle._redact(str(exc))[:300]})
                return

            if len(parts) == 4 and parts[:3] == ["api", "v1", "inbox"]:
                item_id = parts[3]
                try:
                    res = get_inbox_item(
                        item_id,
                        local_stores=pinned_local_stores,
                        registry_path=registry_path,
                        nodes_path=nodes_path,
                        include_remote=eff_remote,
                        include_delivered=eff_delivered,
                        transport_factory=transport_factory,
                    )
                    self._send_json(200, res)
                except NotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": "not_found", "message": str(exc)[:300]})
                return

            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            parsed = urlparse(self.path)
            parts = [unquote(p) for p in parsed.path.strip("/").split("/") if p]

            # Shared DAG Workbench CAS endpoints (Mini App paradigm: never modifies verified tasks/oracle/contracts)
            if len(parts) == 6 and parts[:3] == ["api", "v1", "workbench"] and parts[4:] == ["task", "edit"]:
                wb_goal_id = parts[3]
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    resolved_db = _resolve_local_db_for_goal(
                        wb_goal_id,
                        db_path=body.get("db_path"),
                        item_id=None,
                        node_id="local",
                        registry_path=registry_path,
                        allowed_dbs=_allowed_local_db_paths(),
                    )
                    st = KapiStore(resolved_db)
                    tid = str(body.get("task_id") or "").strip()
                    exp_rev_raw = body.get("expected_revision")
                    if not isinstance(exp_rev_raw, int) or isinstance(exp_rev_raw, bool):
                        raise ValueError("expected_revision must be an integer")
                    exp_rev = exp_rev_raw
                    if body.get("action") == "requeue":
                        res = st.requeue_task(
                            wb_goal_id,
                            tid,
                            expected_revision=exp_rev,
                            reason=str(body.get("reason") or "workbench_requeue"),
                            host="hub_workbench",
                        )
                    else:
                        res = st.amend_task(
                            wb_goal_id,
                            tid,
                            expected_revision=exp_rev,
                            description=body.get("description"),
                            append_note=body.get("append_note"),
                            retry_failed=bool(body.get("retry_failed", False)),
                            host="hub_workbench",
                        )
                    self._send_json(200, {"ok": True, **res})
                except (KeyError, ValueError, TypeError) as exc:
                    self._send_json(400, {"ok": False, "error": "invalid_request", "message": _oracle._redact(str(exc))[:300]})
                except ConflictError as exc:
                    self._send_json(409, {"ok": False, "error": "conflict", "message": _oracle._redact(str(exc))[:300]})
                except NotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": "not_found", "message": _oracle._redact(str(exc))[:300]})
                return

            if len(parts) == 5 and parts[:3] == ["api", "v1", "workbench"] and parts[4] == "constraints":
                wb_goal_id = parts[3]
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    resolved_db = _resolve_local_db_for_goal(
                        wb_goal_id,
                        db_path=body.get("db_path"),
                        item_id=None,
                        node_id="local",
                        registry_path=registry_path,
                        allowed_dbs=_allowed_local_db_paths(),
                    )
                    st = KapiStore(resolved_db)
                    act = str(body.get("action") or "add").strip().lower()
                    exp_rev_raw = body.get("expected_revision")
                    exp_crev_raw = body.get("expected_constraints_revision")
                    if not isinstance(exp_crev_raw, int) or isinstance(exp_crev_raw, bool):
                        raise ValueError("expected_constraints_revision integer is required for CAS constraint mutation")
                    if exp_rev_raw is not None and (not isinstance(exp_rev_raw, int) or isinstance(exp_rev_raw, bool)):
                        raise ValueError("expected_revision must be an integer")
                    exp_rev = exp_rev_raw
                    exp_crev = exp_crev_raw
                    if act == "close":
                        cid_val = body.get("constraint_id")
                        if not isinstance(cid_val, str) or not cid_val.strip():
                            raise ValueError("constraint_id string is required")
                        res = st.close_constraint(
                            wb_goal_id,
                            cid_val.strip(),
                            reason=str(body.get("reason") or "closed_in_workbench"),
                            expected_revision=exp_rev,
                            expected_constraints_revision=exp_crev,
                        )
                    else:
                        body_val = body.get("body")
                        if not isinstance(body_val, str) or not body_val.strip():
                            raise ValueError("body must be a non-empty string")
                        res = st.add_constraint(
                            wb_goal_id,
                            body=body_val,
                            invalidation_condition=str(body.get("invalidation_condition") or ""),
                            supersedes_id=str(body.get("supersedes_id") or ""),
                            expected_revision=exp_rev,
                            expected_constraints_revision=exp_crev,
                        )
                    self._send_json(200, {"ok": True, "constraint": res})
                except (KeyError, ValueError, TypeError) as exc:
                    self._send_json(400, {"ok": False, "error": "invalid_request", "message": _oracle._redact(str(exc))[:300]})
                except ConflictError as exc:
                    self._send_json(409, {"ok": False, "error": "conflict", "message": _oracle._redact(str(exc))[:300]})
                except NotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": "not_found", "message": _oracle._redact(str(exc))[:300]})
                return

            if parsed.path != "/api/v1/inbox/decide":
                self._send_json(404, {"ok": False, "error": "not_found"})
                return

            body = self._read_json_body()
            if body is None:
                return

            req_node_id = str(body.get("node_id") or "local").strip() or "local"
            req_goal_id = str(body.get("goal_id") or "").strip()
            resolved_db_arg: Path | None = None

            if req_node_id == "local":
                allowed_dbs = _allowed_local_db_paths()
                try:
                    resolved_db_arg = _resolve_local_db_for_goal(
                        req_goal_id,
                        db_path=body.get("db_path"),
                        item_id=body.get("item_id"),
                        node_id="local",
                        registry_path=registry_path,
                        allowed_dbs=allowed_dbs,
                    )
                except ValueError as exc:
                    self._send_json(
                        400,
                        {"ok": False, "error": "invalid_store_path", "message": _oracle._redact(str(exc))[:300]},
                    )
                    return
                except ConflictError as exc:
                    self._send_json(
                        409,
                        {"ok": False, "error": "conflict", "message": _oracle._redact(str(exc))[:300]},
                    )
                    return
                except NotFoundError as exc:
                    self._send_json(
                        404,
                        {"ok": False, "error": "not_found", "message": _oracle._redact(str(exc))[:300]},
                    )
                    return

            try:
                res = execute_hub_decision(
                    item_id=body.get("item_id"),
                    node_id=req_node_id,
                    db_path=resolved_db_arg,
                    goal_id=req_goal_id,
                    decision_id=body.get("decision_id"),
                    decision=str(body.get("decision") or ""),
                    expected_revision=body.get("expected_revision"),  # type: ignore[arg-type]
                    facts_digest=body.get("facts_digest"),
                    idempotency_key=body.get("idempotency_key"),  # type: ignore[arg-type]
                    add_total_budget_usd=body.get("add_total_budget_usd"),
                    add_daily_budget_usd=body.get("add_daily_budget_usd"),
                    add_max_rounds=body.get("add_max_rounds"),
                    retry_failed_tasks=body.get("retry_failed_tasks", False),
                    resume_goal=body.get("resume_goal", True),
                    note=str(body.get("note") or ""),
                    caller_host=str(body.get("caller_host") or "hub"),
                    nodes_path=nodes_path,
                    transport_factory=transport_factory,
                    registry_path=registry_path,
                    max_budget_bump_usd=max_bump,
                )
                self._send_json(200, res)
            except NotFoundError as exc:
                self._send_json(404, {"ok": False, "error": "not_found", "message": _oracle._redact(str(exc))[:300]})
            except ConflictError as exc:
                self._send_json(409, {"ok": False, "error": "conflict", "message": _oracle._redact(str(exc))[:300]})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "bad_request", "message": _oracle._redact(str(exc))[:300]})
            except RemoteNodeError as exc:
                status = 503 if exc.code == "remote_node_offline" else 502
                self._send_json(status, {"ok": False, "error": exc.code, "message": _oracle._redact(str(exc))[:300]})

    is_ipv6 = False
    try:
        is_ipv6 = ipaddress.ip_address(bound_host).version == 6
    except ValueError:
        is_ipv6 = False
    srv_cls = _IPv6ThreadingHTTPServer if is_ipv6 else ThreadingHTTPServer
    return srv_cls((bound_host, int(port)), HubHandler)
