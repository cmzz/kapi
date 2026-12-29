"""Arch A Multi-Repo Workspace Coordinator for Kapi v1.1.

Treats a virtual project directory (typically a non-Git parent directory holding
multiple independent or symlinked Git repositories, e.g. backend + frontend) as
a first-class Kapi Workspace WITHOUT mutating single-repo ``store.py``,
``daemon.py``, or ``merge_queue_v3.py``.

Architecture (Arch A):
- Each child repository runs a standard, isolated Kapi v3 Goal with its own
  worktrees, Orca workers, SQLite ledger, and serial Merge Queue.
- Two-phase workspace launch: preflights ALL child repos before creating any
  child goal, then persists coordinator intent (`launching` -> `active` /
  `partial_failure`) and records each child goal atomically as it launches.
- Cross-repo verification enforces child final acceptance (`phase == 'verified'`
  and verified final SHA) for bound workspace goals, derives ALL child generator
  profiles for strict canonical cross-vendor separation, executes `[cross_repo]`
  recipes inside an isolated temporary workspace populated exclusively from
  validated detached candidate checkouts (verifying clone/checkout return codes
  and pre/post immutability), and runs Cross-Repo Read-Only Sandboxed Review
  before recording a Composite Checkpoint `{repo_key: commit_sha}`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import tomllib
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import from_spec, readonly_review, router, verify_recipes
from .store import KapiStore, default_db_path

_SAFE_KEY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")


class WorkspaceError(ValueError):
    """Raised on invalid workspace configuration or state."""


@dataclass(frozen=True)
class WorkspaceRepo:
    key: str
    path: Path
    raw_path: str
    role: str = "repo"
    depends_on: tuple[str, ...] = ()
    default_change: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "path": str(self.path),
            "raw_path": self.raw_path,
            "role": self.role,
            "depends_on": list(self.depends_on),
            "default_change": self.default_change,
        }


@dataclass(frozen=True)
class WorkspaceConfig:
    version: int
    name: str
    root: Path
    config_source: str  # "workspace.toml" | "auto-discovered"
    repos: tuple[WorkspaceRepo, ...]
    defaults: dict[str, Any] = field(default_factory=dict)
    cross_repo_verifier: str | None = None
    cross_repo_verify_config: verify_recipes.VerifyConfig | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "name": self.name,
            "root": str(self.root),
            "config_source": self.config_source,
            "repos": [r.to_dict() for r in self.repos],
            "defaults": dict(self.defaults),
            "cross_repo_verifier": self.cross_repo_verifier,
            "has_cross_repo_recipes": self.cross_repo_verify_config is not None,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        check=False,
    )


def _is_git_repo(path: Path) -> bool:
    try:
        if not path.is_dir():
            return False
        if (path / ".git").exists():
            return True
        proc = _git(path, "rev-parse", "--is-inside-work-tree")
        return proc.returncode == 0 and proc.stdout.strip() == "true"
    except OSError:
        return False


def _git_repo_summary(repo: Path) -> dict[str, Any]:
    head_p = _git(repo, "rev-parse", "HEAD")
    br_p = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    st_p = _git(repo, "status", "--porcelain")
    dirty_lines = [ln for ln in (st_p.stdout or "").splitlines() if ln.strip()] if st_p.returncode == 0 else []
    return {
        "head_sha": head_p.stdout.strip() if head_p.returncode == 0 else None,
        "branch": br_p.stdout.strip() if br_p.returncode == 0 else None,
        "dirty_count": len(dirty_lines),
        "clean": st_p.returncode == 0 and len(dirty_lines) == 0,
    }


def discover_child_git_repos(parent_dir: Path) -> list[WorkspaceRepo]:
    """Discover 1st-level Git repositories (including symlinked repo directories)."""
    parent = Path(parent_dir).resolve()
    if not parent.is_dir():
        return []
    repos: list[WorkspaceRepo] = []
    seen_resolved: set[Path] = set()
    for child in sorted(parent.iterdir(), key=lambda p: p.name):
        if child.name.startswith("."):
            continue
        try:
            resolved = child.resolve()
        except OSError:
            continue
        if not resolved.is_dir() or resolved in seen_resolved:
            continue
        if _is_git_repo(resolved):
            seen_resolved.add(resolved)
            key = re.sub(r"[^a-zA-Z0-9_.-]+", "-", child.name).strip("-.") or f"repo-{len(repos)+1}"
            repos.append(
                WorkspaceRepo(
                    key=key,
                    path=resolved,
                    raw_path=f"./{child.name}",
                )
            )
    return repos


def load_workspace_toml(workspace_root: Path) -> WorkspaceConfig:
    """Load and validate `<workspace_root>/.kapi/workspace.toml` (supports `[[repo]]` and `[repos.<key>]`)."""
    root = Path(workspace_root).resolve()
    cfg_path = root / ".kapi" / "workspace.toml"
    if not cfg_path.is_file():
        raise FileNotFoundError(f"workspace_config_not_found:{cfg_path}")
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise WorkspaceError(f"workspace_toml_invalid:{exc}") from exc

    version = data.get("version", 1)
    if type(version) is not int or version != 1:
        raise WorkspaceError(f"workspace_unsupported_version:{version!r}")

    name = str(data.get("name") or root.name).strip() or root.name
    normalized_entries: list[dict[str, Any]] = []
    raw_repo_list = data.get("repo")
    raw_repos = data.get("repos")
    if isinstance(raw_repo_list, list):
        normalized_entries.extend(raw_repo_list)
    elif isinstance(raw_repos, list):
        normalized_entries.extend(raw_repos)
    elif isinstance(raw_repos, dict):
        for k, v in raw_repos.items():
            if isinstance(v, dict):
                normalized_entries.append({"key": k, **v})
            elif isinstance(v, str):
                normalized_entries.append({"key": k, "path": v})
    if not normalized_entries:
        raise WorkspaceError("workspace_no_repos_configured")

    repos: list[WorkspaceRepo] = []
    seen_keys: set[str] = set()
    for idx, entry in enumerate(normalized_entries):
        if not isinstance(entry, dict):
            raise WorkspaceError(f"workspace_invalid_repo_entry:{idx}")
        raw_path = str(entry.get("path") or "").strip()
        if not raw_path:
            raise WorkspaceError(f"workspace_missing_repo_path:{idx}")
        p = Path(raw_path).expanduser()
        resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
        if not _is_git_repo(resolved):
            raise WorkspaceError(f"workspace_repo_not_git:{raw_path} ({resolved})")
        key = str(entry.get("key") or entry.get("name") or Path(raw_path).name).strip()
        if not _SAFE_KEY_RE.fullmatch(key):
            raise WorkspaceError(f"workspace_invalid_repo_key:{key!r}")
        if key in seen_keys:
            raise WorkspaceError(f"workspace_duplicate_repo_key:{key}")
        seen_keys.add(key)
        deps = tuple(str(d).strip() for d in (entry.get("depends_on") or []) if str(d).strip())
        repos.append(
            WorkspaceRepo(
                key=key,
                path=resolved,
                raw_path=raw_path,
                role=str(entry.get("role") or "repo").strip(),
                depends_on=deps,
                default_change=(str(entry["change"]).strip() if entry.get("change") else None),
            )
        )

    for r in repos:
        for dep in r.depends_on:
            if dep not in seen_keys or dep == r.key:
                raise WorkspaceError(f"workspace_invalid_depends_on:{r.key}->{dep}")

    defaults = data.get("defaults") if isinstance(data.get("defaults"), dict) else {}
    cross_tbl = data.get("cross_repo") if isinstance(data.get("cross_repo"), dict) else {}
    cross_verifier = str(cross_tbl.get("verifier")).strip() if cross_tbl.get("verifier") else None
    cross_cfg: verify_recipes.VerifyConfig | None = None
    if cross_tbl.get("check") or cross_tbl.get("checks"):
        cross_cfg = verify_recipes.parse_verify_data(
            {
                "version": 1,
                "preflight": cross_tbl.get("preflight") or {},
                "check": cross_tbl.get("check") or cross_tbl.get("checks"),
                "protect_paths": cross_tbl.get("protect_paths") or [],
            },
            root=root,
            source_path=".kapi/workspace.toml",
            allow_shell_cmd=True,
        )

    return WorkspaceConfig(
        version=version,
        name=name,
        root=root,
        config_source="workspace.toml",
        repos=tuple(repos),
        defaults=dict(defaults),
        cross_repo_verifier=cross_verifier,
        cross_repo_verify_config=cross_cfg,
    )


def detect_workspace(start_dir: Path | None = None, *, walk_ancestors: bool = True) -> WorkspaceConfig | None:
    """Detect an explicit `.kapi/workspace.toml` or a non-Git virtual multi-repo directory."""
    raw_cur = Path(start_dir or Path.cwd())
    cur = raw_cur.resolve()
    home = Path.home().resolve()

    if walk_ancestors:
        # Check logical path first (supports symlinked child repos), then resolved path
        for base in (raw_cur, cur):
            probe = base
            while True:
                if (probe / ".kapi" / "workspace.toml").is_file():
                    return load_workspace_toml(probe)
                if probe == probe.parent or probe.resolve() == home:
                    break
                probe = probe.parent
    else:
        if (cur / ".kapi" / "workspace.toml").is_file():
            return load_workspace_toml(cur)

    # Zero-config auto-discovery: current directory is NOT a Git repo,
    # and has >= 2 1st-level Git repositories (including symlinks).
    if not _is_git_repo(cur):
        discovered = discover_child_git_repos(cur)
        if len(discovered) >= 2:
            return WorkspaceConfig(
                version=1,
                name=cur.name or "workspace",
                root=cur,
                config_source="auto-discovered",
                repos=tuple(discovered),
                defaults={
                    "budget_policy": "observe",
                    "total_budget_usd": from_spec.DEFAULT_EFFECTIVENESS_TOTAL_USD,
                    "daily_budget_usd": from_spec.DEFAULT_EFFECTIVENESS_DAILY_USD,
                    "verifier_review": "milestone",
                },
            )
    return None


def init_workspace(
    workspace_dir: Path,
    *,
    name: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Generate `.kapi/workspace.toml` from discovered Git subdirectories (supports symlinks)."""
    root = Path(workspace_dir).resolve()
    cfg_path = root / ".kapi" / "workspace.toml"
    if cfg_path.exists() and not force:
        raise WorkspaceError(f"workspace_already_initialized:{cfg_path} (use --force to overwrite)")
    repos = discover_child_git_repos(root)
    if not repos:
        raise WorkspaceError(f"workspace_no_child_git_repos_found:{root}")

    ws_name = (name or root.name or "workspace").strip()
    lines = [
        "version = 1",
        f'name = {json.dumps(ws_name)}',
        "",
        "[defaults]",
        'budget_policy = "observe"',
        f"total_budget_usd = {from_spec.DEFAULT_EFFECTIVENESS_TOTAL_USD}",
        f"daily_budget_usd = {from_spec.DEFAULT_EFFECTIVENESS_DAILY_USD}",
        'verifier_review = "milestone"',
        "",
    ]
    for r in repos:
        lines.extend([
            "[[repo]]",
            f"key = {json.dumps(r.key)}",
            f"path = {json.dumps(r.raw_path)}",
            f'role = {json.dumps(r.role)}',
            "",
        ])
    lines.extend([
        "[cross_repo]",
        'verifier = "codex"',
        "# [[cross_repo.check]]",
        '# name = "contract-check"',
        '# argv = ["python3", "scripts/check_contract.py"]',
        "",
    ])
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("\n".join(lines), encoding="utf-8")
    loaded = load_workspace_toml(root)
    return {
        "ok": True,
        "config_path": str(cfg_path),
        "workspace": loaded.to_dict(),
    }


def default_workspace_db_path(workspace_root: Path) -> Path:
    """Store workspace state under `<workspace>/.kapi/workspace.db` if `.kapi` exists, else `~/.kapi/v3/workspaces/`."""
    root = Path(workspace_root).resolve()
    local_kapi = root / ".kapi"
    if local_kapi.is_dir():
        return local_kapi / "workspace.db"
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:16]
    from .. import _legacy
    return _legacy.home_dir() / "v3" / "workspaces" / f"{digest}.db"


class WorkspaceStore:
    """Lightweight SQLite state store for Arch A Multi-Repo Workspace coordination."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS workspace_goals (
                    ws_goal_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    workspace_root TEXT NOT NULL,
                    change TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS workspace_repo_goals (
                    ws_goal_id TEXT NOT NULL,
                    repo_key TEXT NOT NULL,
                    repo_root TEXT NOT NULL,
                    repo_db_path TEXT NOT NULL,
                    goal_id TEXT NOT NULL,
                    change TEXT NOT NULL,
                    base_sha TEXT NOT NULL,
                    candidate_sha TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    PRIMARY KEY (ws_goal_id, repo_key),
                    FOREIGN KEY (ws_goal_id) REFERENCES workspace_goals(ws_goal_id)
                );
                CREATE TABLE IF NOT EXISTS workspace_checkpoints (
                    checkpoint_id TEXT PRIMARY KEY,
                    ws_goal_id TEXT,
                    workspace_root TEXT NOT NULL,
                    commits_json TEXT NOT NULL,
                    cross_repo_recipes_json TEXT,
                    cross_repo_review_json TEXT,
                    status TEXT NOT NULL,
                    promotion_state TEXT NOT NULL,
                    rejection_reason TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )

    def begin_workspace_goal(
        self,
        *,
        name: str,
        workspace_root: Path,
        change: str,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Persist coordinator launch intent BEFORE mutating any child repo DB."""
        ws_goal_id = f"wsgoal-{uuid.uuid4().hex[:8]}"
        now = _utc_now()
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO workspace_goals
                   (ws_goal_id, name, workspace_root, change, phase, created_at, updated_at, metadata_json)
                   VALUES (?, ?, ?, ?, 'launching', ?, ?, ?)""",
                (ws_goal_id, name, str(workspace_root.resolve()), change, now, now, json.dumps(metadata or {})),
            )
        return ws_goal_id

    def attach_repo_goal(self, ws_goal_id: str, rg: dict[str, Any]) -> None:
        now = _utc_now()
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO workspace_repo_goals
                   (ws_goal_id, repo_key, repo_root, repo_db_path, goal_id, change, base_sha, candidate_sha, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    ws_goal_id,
                    rg["repo_key"],
                    rg["repo_root"],
                    rg["repo_db_path"],
                    rg["goal_id"],
                    rg["change"],
                    rg["base_sha"],
                    rg.get("candidate_sha") or rg["base_sha"],
                    rg.get("status") or "active",
                ),
            )
            conn.execute("UPDATE workspace_goals SET updated_at=? WHERE ws_goal_id=?", (now, ws_goal_id))

    def set_workspace_goal_phase(
        self,
        ws_goal_id: str,
        phase: str,
        *,
        metadata_update: dict[str, Any] | None = None,
    ) -> None:
        now = _utc_now()
        with self._conn() as conn:
            row = conn.execute("SELECT metadata_json FROM workspace_goals WHERE ws_goal_id=?", (ws_goal_id,)).fetchone()
            meta = json.loads(row["metadata_json"] or "{}") if row else {}
            if metadata_update:
                meta.update(metadata_update)
            conn.execute(
                "UPDATE workspace_goals SET phase=?, updated_at=?, metadata_json=? WHERE ws_goal_id=?",
                (phase, now, json.dumps(meta), ws_goal_id),
            )

    def get_workspace_goal(self, ws_goal_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM workspace_goals WHERE ws_goal_id=?", (ws_goal_id,)).fetchone()
            if row is None:
                raise WorkspaceError(f"workspace_goal_not_found:{ws_goal_id}")
            rrows = conn.execute(
                "SELECT * FROM workspace_repo_goals WHERE ws_goal_id=? ORDER BY repo_key",
                (ws_goal_id,),
            ).fetchall()
            ckpts = conn.execute(
                "SELECT * FROM workspace_checkpoints WHERE ws_goal_id=? ORDER BY rowid DESC LIMIT 5",
                (ws_goal_id,),
            ).fetchall()
        return {
            "ws_goal_id": row["ws_goal_id"],
            "name": row["name"],
            "workspace_root": row["workspace_root"],
            "change": row["change"],
            "phase": row["phase"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
            "repo_goals": [dict(r) for r in rrows],
            "checkpoints": [self._parse_ckpt(c) for c in ckpts],
        }

    def list_workspace_goals(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT ws_goal_id FROM workspace_goals ORDER BY rowid DESC").fetchall()
        return [self.get_workspace_goal(r["ws_goal_id"]) for r in rows]

    def record_checkpoint(
        self,
        *,
        workspace_root: Path,
        ws_goal_id: str | None,
        commits: dict[str, str],
        cross_repo_recipes: dict[str, Any] | None,
        cross_repo_review: dict[str, Any] | None,
        status: str,
        promotion_state: str,
        rejection_reason: str | None = None,
    ) -> dict[str, Any]:
        ckpt_id = f"wsckpt-{uuid.uuid4().hex[:8]}"
        now = _utc_now()
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO workspace_checkpoints
                   (checkpoint_id, ws_goal_id, workspace_root, commits_json, cross_repo_recipes_json,
                    cross_repo_review_json, status, promotion_state, rejection_reason, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    ckpt_id,
                    ws_goal_id,
                    str(workspace_root.resolve()),
                    json.dumps(commits, sort_keys=True),
                    json.dumps(cross_repo_recipes) if cross_repo_recipes is not None else None,
                    json.dumps(cross_repo_review) if cross_repo_review is not None else None,
                    status,
                    promotion_state,
                    rejection_reason,
                    now,
                ),
            )
            if ws_goal_id:
                new_phase = "verified" if status == "verified" else "active"
                conn.execute(
                    "UPDATE workspace_goals SET phase=?, updated_at=? WHERE ws_goal_id=?",
                    (new_phase, now, ws_goal_id),
                )
            row = conn.execute("SELECT * FROM workspace_checkpoints WHERE checkpoint_id=?", (ckpt_id,)).fetchone()
        return self._parse_ckpt(row)

    def latest_checkpoint(self, workspace_root: Path, ws_goal_id: str | None = None) -> dict[str, Any] | None:
        with self._conn() as conn:
            if ws_goal_id:
                row = conn.execute(
                    "SELECT * FROM workspace_checkpoints WHERE ws_goal_id=? ORDER BY rowid DESC LIMIT 1",
                    (ws_goal_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM workspace_checkpoints WHERE workspace_root=? ORDER BY rowid DESC LIMIT 1",
                    (str(workspace_root.resolve()),),
                ).fetchone()
        return self._parse_ckpt(row) if row is not None else None

    @staticmethod
    def _parse_ckpt(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "checkpoint_id": row["checkpoint_id"],
            "ws_goal_id": row["ws_goal_id"],
            "workspace_root": row["workspace_root"],
            "commits": json.loads(row["commits_json"] or "{}"),
            "cross_repo_recipes": json.loads(row["cross_repo_recipes_json"]) if row["cross_repo_recipes_json"] else None,
            "cross_repo_review": json.loads(row["cross_repo_review_json"]) if row["cross_repo_review_json"] else None,
            "status": row["status"],
            "promotion_state": row["promotion_state"],
            "rejection_reason": row["rejection_reason"],
            "created_at": row["created_at"],
        }


def workspace_status(
    workspace_dir: Path,
    *,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Read-only aggregated status across all repositories in a virtual multi-repo workspace."""
    cfg = detect_workspace(workspace_dir)
    if cfg is None:
        raise WorkspaceError(f"workspace_not_detected:{workspace_dir}")

    repo_statuses: list[dict[str, Any]] = []
    for r in cfg.repos:
        git_info = _git_repo_summary(r.path)
        repo_db = default_db_path(r.path)
        goals_summary: list[dict[str, Any]] = []
        if repo_db.is_file():
            try:
                st = KapiStore(repo_db)
                for g in st.list_goals()[:5]:
                    goals_summary.append({
                        "goal_id": g["goal_id"],
                        "title": g["title"],
                        "phase": g["phase"],
                        "execution_runtime": g.get("execution_runtime", "local"),
                    })
            except Exception:
                pass
        repo_statuses.append({
            **r.to_dict(),
            "git": git_info,
            "goals": goals_summary,
        })

    ws_db = Path(db_path) if db_path else default_workspace_db_path(cfg.root)
    ws_goals: list[dict[str, Any]] = []
    latest_ckpt: dict[str, Any] | None = None
    if ws_db.is_file():
        wstore = WorkspaceStore(ws_db)
        ws_goals = wstore.list_workspace_goals()[:10]
        latest_ckpt = wstore.latest_checkpoint(cfg.root)

    return {
        "ok": True,
        "mode": "workspace",
        "workspace_name": cfg.name,
        "workspace_root": str(cfg.root),
        "config_source": cfg.config_source,
        "repos_count": len(cfg.repos),
        "repos": repo_statuses,
        "workspace_goals": ws_goals,
        "latest_checkpoint": latest_ckpt,
    }


def launch_workspace_goal(
    workspace_dir: Path,
    *,
    change: str,
    repo_changes: dict[str, str] | None = None,
    yes: bool = False,
    generator: str | None = None,
    verifier: str | None = None,
    execution_runtime: str = "auto",
    budget_policy: str | None = None,
    total_budget_usd: float | None = None,
    daily_budget_usd: float | None = None,
    db_path: Path | None = None,
    repo_db_dir: Path | None = None,
    caller_host: str | None = None,
    skip_preflight: bool = False,
) -> dict[str, Any]:
    """Two-phase preview/launch of coordinated per-repo v3 Goals across a multi-repo workspace."""
    cfg = detect_workspace(workspace_dir)
    if cfg is None:
        raise WorkspaceError(f"workspace_not_detected:{workspace_dir}")

    eff_bp = budget_policy or str(cfg.defaults.get("budget_policy", "observe"))
    eff_total = float(total_budget_usd if total_budget_usd is not None else cfg.defaults.get("total_budget_usd", from_spec.DEFAULT_EFFECTIVENESS_TOTAL_USD))
    eff_daily = float(daily_budget_usd if daily_budget_usd is not None else cfg.defaults.get("daily_budget_usd", from_spec.DEFAULT_EFFECTIVENESS_DAILY_USD))
    eff_review = str(cfg.defaults.get("verifier_review", "milestone"))

    matched_repos: list[tuple[WorkspaceRepo, str]] = []
    for r in cfg.repos:
        explicit_for_repo = (r.key in (repo_changes or {})) or bool(r.default_change)
        r_change = (repo_changes or {}).get(r.key) or r.default_change or change
        if (r.path / "openspec" / "changes" / r_change).is_dir():
            matched_repos.append((r, r_change))
        elif explicit_for_repo:
            raise WorkspaceError(f"workspace_repo_missing_change:{r.key}:{r_change}")

    if not matched_repos:
        raise WorkspaceError(f"workspace_no_repo_has_change:{change}")

    # Phase 1: Preflight & preview ALL children BEFORE mutating any child repository DB!
    previews: dict[str, Any] = {}
    for r, r_change in matched_repos:
        rdb = (Path(repo_db_dir) / f"{r.key}.db") if repo_db_dir else default_db_path(r.path)
        prev = from_spec.launch_from_spec(
            repo_root=r.path,
            change=r_change,
            generator=generator,
            verifier=verifier,
            verifier_review=eff_review,
            budget_policy=eff_bp,
            total_budget_usd=eff_total,
            daily_budget_usd=eff_daily,
            execution_runtime=execution_runtime,
            yes=False,
            db_path=rdb,
            caller_host=caller_host,
            skip_preflight=skip_preflight,
        )
        previews[r.key] = prev
        if not prev.get("ok"):
            return {
                "ok": False,
                "error": prev.get("error", "workspace_repo_preflight_failed"),
                "failed_repo": r.key,
                "infra_blocked": bool(prev.get("infra_blocked")),
                "message": f"Repo `{r.key}` failed preflight: {prev.get('message')}",
                "repo_results": previews,
            }

    if not yes:
        return {
            "ok": True,
            "mode": "preview",
            "workspace": cfg.to_dict(),
            "change": change,
            "matched_repos": [r.key for r, _ in matched_repos],
            "repo_previews": {k: v["preview"] for k, v in previews.items()},
            "next_command": f"kapi workspace goal --change {change} --yes",
        }

    # Phase 2: Persist deterministic per-child request IDs + DB paths BEFORE launching any child
    # so crash recovery has zero orphan window.
    ws_db = Path(db_path) if db_path else default_workspace_db_path(cfg.root)
    wstore = WorkspaceStore(ws_db)
    planned_children: dict[str, dict[str, str]] = {}
    ws_goal_id = wstore.begin_workspace_goal(
        name=cfg.name,
        workspace_root=cfg.root,
        change=change,
        metadata={
            "execution_runtime": execution_runtime,
            "budget_policy": eff_bp,
            "expected_repos": [r.key for r, _ in matched_repos],
        },
    )
    for r, r_change in matched_repos:
        rdb = (Path(repo_db_dir) / f"{r.key}.db") if repo_db_dir else default_db_path(r.path)
        planned_children[r.key] = {
            "request_id": f"{ws_goal_id}-{r.key}",
            "repo_root": str(r.path),
            "repo_db_path": str(rdb),
            "change": r_change,
        }
    wstore.set_workspace_goal_phase(
        ws_goal_id,
        "launching",
        metadata_update={"planned_children": planned_children},
    )

    repo_results: dict[str, Any] = {}
    for r, r_change in matched_repos:
        child_plan = planned_children[r.key]
        rdb = Path(child_plan["repo_db_path"])
        try:
            res = from_spec.launch_from_spec(
                repo_root=r.path,
                change=r_change,
                generator=generator,
                verifier=verifier,
                verifier_review=eff_review,
                budget_policy=eff_bp,
                total_budget_usd=eff_total,
                daily_budget_usd=eff_daily,
                execution_runtime=execution_runtime,
                yes=True,
                db_path=rdb,
                caller_host=caller_host,
                request_id=child_plan["request_id"],
                skip_preflight=skip_preflight,
            )
        except Exception as exc:
            wstore.set_workspace_goal_phase(
                ws_goal_id,
                "partial_failure",
                metadata_update={"failed_repo": r.key, "error": str(exc)},
            )
            raise
        repo_results[r.key] = res
        if not res.get("ok") or not res.get("goal"):
            wstore.set_workspace_goal_phase(
                ws_goal_id,
                "partial_failure",
                metadata_update={"failed_repo": r.key, "error": res.get("message")},
            )
            return {
                "ok": False,
                "error": res.get("error", "workspace_repo_launch_failed"),
                "failed_repo": r.key,
                "ws_goal_id": ws_goal_id,
                "infra_blocked": bool(res.get("infra_blocked")),
                "message": f"Repo `{r.key}` failed during launch: {res.get('message')}",
                "workspace_goal": wstore.get_workspace_goal(ws_goal_id),
                "repo_results": repo_results,
            }
        g = res["goal"]
        wstore.attach_repo_goal(
            ws_goal_id,
            {
                "repo_key": r.key,
                "repo_root": str(r.path),
                "repo_db_path": str(rdb),
                "goal_id": g["goal_id"],
                "change": r_change,
                "base_sha": g["contract"]["base_sha"],
                "candidate_sha": g["contract"]["base_sha"],
                "status": g["phase"],
            },
        )

    wstore.set_workspace_goal_phase(ws_goal_id, "active")
    ws_goal = wstore.get_workspace_goal(ws_goal_id)
    return {
        "ok": True,
        "mode": "launched",
        "workspace_goal": ws_goal,
        "repo_results": repo_results,
        "next_command": f"kapi workspace verify --ws-goal-id {ws_goal_id}",
    }


def _resolve_verified_child_goal_state(
    rg: dict[str, Any],
    repo_root: Path,
) -> tuple[bool, str | None, str | None, list[router.ModelProfile], list[str], dict[str, Any]]:
    """Verify child goal reached terminal `verified` acceptance with valid final receipt.

    Resolves each child's generator profiles against THAT child repo's own profile map
    (never swallowing lookup errors) and also collects persisted attempt `provider` /
    `generator_vendor` identities so cross-vendor separation can never be bypassed.
    """
    rdb = Path(rg["repo_db_path"])
    if not rdb.is_file():
        return False, None, f"child_db_missing:{rg['repo_key']}", [], [], {}
    try:
        cstore = KapiStore(rdb)
        cg = cstore.get_goal(rg["goal_id"])
    except Exception as exc:
        return False, None, f"child_goal_unreadable:{rg['repo_key']}:{exc}", [], [], {}

    if Path(cg["repo_root"]).resolve() != repo_root.resolve():
        return False, None, f"child_repo_mismatch:{rg['repo_key']}", [], [], {}

    child_profiles = router.load_goal_profiles(repo_root)
    resolved_gens: list[router.ModelProfile] = []
    raw_identities: list[str] = []

    def _add_profile_name(pname: str) -> None:
        prof = router.resolve_profile(pname, child_profiles)
        if prof not in resolved_gens:
            resolved_gens.append(prof)

    if cg.get("generator_profile"):
        try:
            _add_profile_name(str(cg["generator_profile"]))
        except Exception as exc:
            raise WorkspaceError(
                f"child_generator_profile_unresolvable:{rg['repo_key']}:{cg['generator_profile']}:{exc}"
            ) from exc

    for att in cstore.list_attempts(rg["goal_id"]):
        gv = str(att.get("generator_vendor") or "").strip()
        if gv and gv not in raw_identities:
            raw_identities.append(gv)
        prov = str(att.get("provider") or "").strip()
        if prov:
            try:
                _add_profile_name(prov)
            except Exception as exc:
                if not gv:
                    raise WorkspaceError(
                        f"child_attempt_provider_unresolvable:{rg['repo_key']}:{prov}:{exc}"
                    ) from exc

    contract_obj = cg.get("contract") or {}
    if cg.get("phase") != "verified":
        return False, None, f"child_goal_not_verified:{rg['repo_key']}(phase={cg.get('phase')})", resolved_gens, raw_identities, contract_obj

    # Require explicit passed final acceptance receipt; never fall back to an intermediate checkpoint!
    final_obj = cg.get("final")
    verified_sha: str | None = None
    if isinstance(final_obj, dict):
        rec = final_obj.get("receipt")
        if isinstance(rec, dict) and rec.get("passed") is True and isinstance(rec.get("candidate_commit"), str):
            verified_sha = rec["candidate_commit"].strip() or None
    if not verified_sha:
        return False, None, f"child_final_acceptance_missing:{rg['repo_key']}", resolved_gens, raw_identities, contract_obj

    latest_ckpt = cstore.get_latest_checkpoint(rg["goal_id"])
    if latest_ckpt is not None:
        ckpt_sha = str(latest_ckpt.get("commit_sha") or "").strip()
        if ckpt_sha and ckpt_sha != verified_sha:
            return False, None, f"child_final_checkpoint_mismatch:{rg['repo_key']}", resolved_gens, raw_identities, contract_obj
    return True, verified_sha, None, resolved_gens, raw_identities, contract_obj


def _run_isolated_cross_repo_recipes(
    cfg: WorkspaceConfig,
    candidates: list[readonly_review.RepoCandidate],
    repo_by_key: dict[str, WorkspaceRepo],
) -> dict[str, Any]:
    """Run `[cross_repo]` recipes in an isolated workspace populated ONLY with verified candidate checkouts."""
    assert cfg.cross_repo_verify_config is not None
    with tempfile.TemporaryDirectory(prefix="kapi-ws-recipes-") as tmp:
        tmp_root = Path(tmp).resolve()
        iso_ws = tmp_root / "workspace"
        iso_ws.mkdir(parents=True, exist_ok=True)
        extra_env: dict[str, str] = {}
        mounted_for_recipes: dict[str, Path] = {}
        pre_snaps: dict[str, tuple[str, str, str]] = {}

        # Clone detached candidate checkouts FIRST so child repo slots are empty before cloning
        for cand in candidates:
            r_meta = repo_by_key[cand.repo_key]
            raw_rel = Path(r_meta.raw_path)
            if not raw_rel.is_absolute() and ".." not in raw_rel.parts:
                dest = (iso_ws / raw_rel).resolve()
                if not dest.is_relative_to(iso_ws):
                    dest = iso_ws / cand.repo_key
            else:
                dest = iso_ws / cand.repo_key
            dest.parent.mkdir(parents=True, exist_ok=True)
            clone_p = _git(
                cand.repo_root,
                "clone",
                "--quiet",
                "--shared",
                "--no-checkout",
                "--",
                str(cand.repo_root.resolve()),
                str(dest),
            )
            if clone_p.returncode != 0:
                raise WorkspaceError(f"cross_repo_clone_failed:{cand.repo_key}:{clone_p.stderr.strip()[:200]}")
            co_p = _git(dest, "checkout", "--quiet", "--detach", cand.candidate_sha)
            if co_p.returncode != 0:
                raise WorkspaceError(f"cross_repo_checkout_failed:{cand.repo_key}:{co_p.stderr.strip()[:200]}")
            head_chk = _git(dest, "rev-parse", "HEAD")
            if head_chk.returncode != 0 or head_chk.stdout.strip() != cand.candidate_sha:
                raise WorkspaceError(f"cross_repo_sha_mismatch:{cand.repo_key}")
            mounted_for_recipes[cand.repo_key] = dest
            pre_snaps[cand.repo_key] = readonly_review._snapshot_checkout(dest)
            safe_k = re.sub(r"[^a-zA-Z0-9_]+", "_", cand.repo_key).upper()
            extra_env[f"KAPI_WS_REPO_{safe_k}"] = str(dest)

        # Copy trusted workspace-level recipe config/scripts OUTSIDE any cloned child repo slot
        cloned_roots = [p.resolve() for p in mounted_for_recipes.values()]
        for rel in cfg.cross_repo_verify_config.protected_paths:
            src = verify_recipes._resolve_inside(cfg.root, rel)
            dst = (iso_ws / rel).resolve()
            if any(dst == cr or dst.is_relative_to(cr) for cr in cloned_roots):
                continue
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

        res = verify_recipes.run_verify_recipes(
            cfg.cross_repo_verify_config,
            iso_ws,
            tmp_root / "artifacts",
            extra_env=extra_env,
        )
        # Verify none of the detached candidate checkouts were mutated during recipe execution
        mutated = [
            rk for rk, wt in mounted_for_recipes.items()
            if readonly_review._snapshot_checkout(wt) != pre_snaps[rk]
        ]
        if mutated:
            return {
                **res,
                "passed": False,
                "infra_blocked": False,
                "rejection_reason": f"cross_repo_recipe_mutated_checkout:{','.join(sorted(mutated))}",
                "mutated_repos": sorted(mutated),
            }
        return res


def verify_workspace(
    workspace_dir: Path,
    *,
    ws_goal_id: str | None = None,
    candidate_commits: dict[str, str] | None = None,
    base_commits: dict[str, str] | None = None,
    verifier: str | None = None,
    generator: str | None = None,
    timeout_sec: int = 300,
    review_runner: Callable[..., str] | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Run Cross-Repo `[cross_repo]` recipes + Read-Only Sandboxed Cross-Repo Review and record Composite Checkpoint."""
    cfg = detect_workspace(workspace_dir)
    if cfg is None:
        raise WorkspaceError(f"workspace_not_detected:{workspace_dir}")

    ws_db = Path(db_path) if db_path else default_workspace_db_path(cfg.root)
    wstore = WorkspaceStore(ws_db)
    if ws_goal_id:
        ws_goal = wstore.get_workspace_goal(ws_goal_id)
    else:
        existing_ws_goals = wstore.list_workspace_goals()
        ws_goal = existing_ws_goals[0] if existing_ws_goals else None
        ws_goal_id = ws_goal["ws_goal_id"] if ws_goal is not None else None
    rg_by_key = {rg["repo_key"]: rg for rg in (ws_goal["repo_goals"] if ws_goal else [])}
    repo_by_key = {r.key: r for r in cfg.repos}

    # If a workspace goal is bound, enforce complete attachment AND terminal `verified` on EVERY expected child!
    derived_gen_profiles: list[router.ModelProfile] = []
    derived_gen_identities: list[str] = []
    verified_child_shas: dict[str, str] = {}
    child_contracts: dict[str, dict[str, Any]] = {}
    if ws_goal is not None:
        if ws_goal["phase"] not in ("active", "verified") or not ws_goal["repo_goals"]:
            raise WorkspaceError(f"workspace_goal_incomplete:{ws_goal_id}(phase={ws_goal['phase']})")
        expected_repos = ws_goal.get("metadata", {}).get("expected_repos")
        if isinstance(expected_repos, list) and expected_repos:
            missing_attached = sorted(set(expected_repos) - set(rg_by_key.keys()))
            if missing_attached:
                raise WorkspaceError(
                    f"workspace_goal_missing_attached_children:{ws_goal_id}:{','.join(missing_attached)}"
                )
        unverified_errors: list[str] = []
        for rg in ws_goal["repo_goals"]:
            r_meta = repo_by_key.get(rg["repo_key"])
            if r_meta is None:
                unverified_errors.append(f"child_repo_missing_from_workspace:{rg['repo_key']}")
                continue
            ok, vsha, err, gprofs, gidents, ccontract = _resolve_verified_child_goal_state(rg, r_meta.path)
            for gp in gprofs:
                if gp not in derived_gen_profiles:
                    derived_gen_profiles.append(gp)
            for gi in gidents:
                if gi not in derived_gen_identities:
                    derived_gen_identities.append(gi)
            if ccontract:
                child_contracts[rg["repo_key"]] = ccontract
            if not ok or not vsha:
                unverified_errors.append(err or f"child_not_verified:{rg['repo_key']}")
            else:
                verified_child_shas[rg["repo_key"]] = vsha
        if unverified_errors:
            ckpt = wstore.record_checkpoint(
                workspace_root=cfg.root,
                ws_goal_id=ws_goal_id,
                commits=verified_child_shas,
                cross_repo_recipes=None,
                cross_repo_review=None,
                status="rejected",
                promotion_state="pending",
                rejection_reason="workspace_child_goals_not_verified:" + ";".join(unverified_errors),
            )
            return {
                "ok": True,
                "verified": False,
                "infra_blocked": False,
                "rejection_reason": ckpt["rejection_reason"],
                "unverified_children": unverified_errors,
                "checkpoint": ckpt,
                "cross_repo_recipes": None,
                "cross_repo_review": None,
            }

    candidates: list[readonly_review.RepoCandidate] = []
    commit_map: dict[str, str] = {}
    target_repos = (
        [repo_by_key[rg["repo_key"]] for rg in ws_goal["repo_goals"] if rg["repo_key"] in repo_by_key]
        if ws_goal is not None
        else list(cfg.repos)
    )
    for r in target_repos:
        rg = rg_by_key.get(r.key)
        override_sha = (candidate_commits or {}).get(r.key)
        if ws_goal is not None:
            if r.key not in verified_child_shas:
                raise WorkspaceError(f"workspace_child_unverified:{r.key}")
            bound_sha = verified_child_shas[r.key]
            if override_sha and override_sha != bound_sha:
                raise WorkspaceError(
                    f"workspace_candidate_override_mismatch:{r.key}:expected={bound_sha},got={override_sha}"
                )
            cand_sha = bound_sha
        else:
            git_info = _git_repo_summary(r.path)
            head_sha = git_info.get("head_sha")
            if not head_sha:
                raise WorkspaceError(f"workspace_repo_no_head:{r.key}")
            cand_sha = override_sha or head_sha

        base_sha = (base_commits or {}).get(r.key) or (rg["base_sha"] if rg else cand_sha)
        commit_map[r.key] = cand_sha
        c_obj = child_contracts.get(r.key) or {}
        candidates.append(
            readonly_review.RepoCandidate(
                repo_key=r.key,
                repo_root=r.path,
                base_sha=base_sha,
                candidate_sha=cand_sha,
                change=rg["change"] if rg else r.default_change,
                spec_summary="\n".join(
                    f"- {s['id']}: {s['text'][:240]}" for s in (c_obj.get("scenarios") or [])
                ),
                frozen_sources=c_obj.get("sources") or {},
                policy_base_sha=(str(c_obj.get("base_sha") or "") or (base_sha if base_sha != cand_sha else None)),
            )
        )

    # 1. Optional [cross_repo] declarative recipes in isolated candidate workspace
    recipes_res: dict[str, Any] | None = None
    if cfg.cross_repo_verify_config is not None:
        recipes_res = _run_isolated_cross_repo_recipes(cfg, candidates, repo_by_key)
        if recipes_res["infra_blocked"] or not recipes_res["passed"]:
            reason = recipes_res["rejection_reason"] or "cross_repo_recipes_failed"
            ckpt = wstore.record_checkpoint(
                workspace_root=cfg.root,
                ws_goal_id=ws_goal_id,
                commits=commit_map,
                cross_repo_recipes=recipes_res,
                cross_repo_review=None,
                status="rejected",
                promotion_state="pending",
                rejection_reason=reason,
            )
            return {
                "ok": True,
                "verified": False,
                "infra_blocked": bool(recipes_res["infra_blocked"]),
                "rejection_reason": reason,
                "checkpoint": ckpt,
                "cross_repo_recipes": recipes_res,
                "cross_repo_review": None,
            }

    # 2. Cross-Repo Read-Only Sandboxed Review (mounting ALL repos simultaneously + all derived child generators!)
    profiles = router.load_goal_profiles(cfg.repos[0].path)
    ver_name = verifier or cfg.cross_repo_verifier or "codex"
    ver_profile = router.resolve_profile(ver_name, profiles)

    gen_profiles: list[router.ModelProfile] = list(derived_gen_profiles)
    if generator:
        gp_explicit = router.resolve_profile(generator, profiles)
        if gp_explicit not in gen_profiles:
            gen_profiles.append(gp_explicit)

    ro_res = readonly_review.run_readonly_review(
        title=f"Workspace `{cfg.name}` Cross-Repo Verification",
        objective=(
            f"Verify end-to-end API/schema/type contract consistency across repositories: "
            f"{', '.join(r.key for r in cfg.repos)}"
        ),
        candidates=candidates,
        verifier_profile=ver_profile,
        generator_profiles=gen_profiles,
        generator_identities=derived_gen_identities,
        timeout_sec=timeout_sec,
        review_runner=review_runner,
    )
    verified = ro_res.verdict == "approve"
    ckpt = wstore.record_checkpoint(
        workspace_root=cfg.root,
        ws_goal_id=ws_goal_id,
        commits=commit_map,
        cross_repo_recipes=recipes_res,
        cross_repo_review=ro_res.to_dict(),
        status="verified" if verified else "rejected",
        promotion_state="verified" if verified else "pending",
        rejection_reason=ro_res.rejection_reason,
    )
    return {
        "ok": True,
        "verified": verified,
        "infra_blocked": False,
        "rejection_reason": ro_res.rejection_reason,
        "checkpoint": ckpt,
        "cross_repo_recipes": recipes_res,
        "cross_repo_review": ro_res.to_dict(),
    }


def workspace_digest(
    workspace_dir: Path,
    *,
    ws_goal_id: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Unified multi-repo Executive Digest aggregating child goal states, spend ledger, and checkpoints."""
    cfg = detect_workspace(workspace_dir)
    if cfg is None:
        raise WorkspaceError(f"workspace_not_detected:{workspace_dir}")
    ws_db = Path(db_path) if db_path else default_workspace_db_path(cfg.root)
    wstore = WorkspaceStore(ws_db)
    ws_goal = (
        wstore.get_workspace_goal(ws_goal_id)
        if ws_goal_id
        else (wstore.list_workspace_goals()[0] if wstore.list_workspace_goals() else None)
    )
    per_repo: list[dict[str, Any]] = []
    total_spent_usd = 0.0
    if ws_goal:
        for rg in ws_goal["repo_goals"]:
            entry: dict[str, Any] = dict(rg)
            rdb = Path(rg["repo_db_path"])
            if rdb.is_file():
                try:
                    cstore = KapiStore(rdb)
                    g = cstore.get_goal(rg["goal_id"])
                    snap = cstore.get_budget_snapshot(rg["goal_id"]).to_dict()
                    entry["phase"] = g["phase"]
                    entry["budget_snapshot"] = snap
                    total_spent_usd += float(snap.get("spent_total_usd") or 0.0)
                except Exception as exc:
                    entry["error"] = str(exc)
            per_repo.append(entry)

    latest_ckpt = wstore.latest_checkpoint(cfg.root, ws_goal_id=ws_goal["ws_goal_id"] if ws_goal else None)
    return {
        "ok": True,
        "workspace_name": cfg.name,
        "workspace_root": str(cfg.root),
        "workspace_goal": ws_goal,
        "per_repo": per_repo,
        "observability_total_spent_usd": round(total_spent_usd, 6),
        "latest_checkpoint": latest_ckpt,
    }
