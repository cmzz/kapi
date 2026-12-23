"""kapi migrate-legacy: move pre-1.0.1 storage (``_legacy.LEGACY_HOME_DIRNAME``) to ``~/.kapi``.

Kapi 1.0.1 reads the legacy locations as a fallback, so this command is optional. It is
dry-run by default; ``--apply`` performs the plan. It is idempotent: re-running after a
successful apply finds nothing left to do.

Steps (all under the user's home):

1. Move every entry of the legacy home dir into ``~/.kapi`` (directories are merged entry
   by entry; an existing target is never overwritten and is reported as a conflict).
   File names with a legacy prefix (see ``_LEGACY_NAME_PREFIXES``) get the ``kapi-`` prefix.
2. Rename legacy goal databases (and their ``-wal``/``-shm`` sidecars) to the new file name,
   only after an exclusive SQLite lock proves no process holds them.
3. Rewrite absolute paths stored in the goal databases (``attempts.worktree_path``,
   ``goals.holdout_dir``) from the legacy home dir to the new one.
4. Run ``git worktree repair`` inside every moved worktree so the owning repositories find
   them at the new location.
5. List branches that still use the legacy run-branch prefix (renaming them is optional;
   Kapi finds them either way).

Run worktrees of unfinished ``kapi init`` runs (``worktrees/``) are not moved, because
their task_log is keyed by the worktree path: finish or ``kapi clean`` them first.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
from pathlib import Path

from . import _io, _legacy

_DB_SIDECARS = ("", "-wal", "-shm", "-journal")
_LEGACY_NAME_PREFIXES = (
    _legacy.LEGACY_ENV_PREFIX.lower().replace("_", "-"),
    _legacy.LEGACY_INTERNAL_ENV_PREFIX.lower().replace("_", "-"),
)
_IGNORED_FILES = {".DS_Store"}


def _target_name(name: str) -> str:
    for prefix in _LEGACY_NAME_PREFIXES:
        if name.startswith(prefix):
            return "kapi-" + name[len(prefix):]
    return name


def _has_content(path: Path) -> bool:
    return path.is_dir() and any(p.name not in _IGNORED_FILES for p in path.iterdir())


def _plan_moves(
    src: Path, dst: Path, moves: list, conflicts: list, depth: int = 0, reserved: set | None = None
) -> None:
    reserved = set() if reserved is None else reserved
    for child in sorted(src.iterdir()):
        if child.name in _IGNORED_FILES:
            continue
        target = dst / (_target_name(child.name) if depth == 0 else child.name)
        if depth == 0 and child.name == "worktrees" and _has_content(child):
            conflicts.append({"path": str(child), "reason": "unfinished_run_worktrees"})
            continue
        if str(target) in reserved:
            # Two legacy names map to the same new name: never let one overwrite the other.
            conflicts.append({"path": str(child), "target": str(target), "reason": "duplicate_target"})
        elif not target.exists() and not target.is_symlink():
            reserved.add(str(target))
            moves.append((child, target))
        elif child.is_dir() and not child.is_symlink() and target.is_dir():
            _plan_moves(child, target, moves, conflicts, depth + 1, reserved)
        else:
            conflicts.append({"path": str(child), "target": str(target), "reason": "target_exists"})


def _legacy_dbs(root: Path) -> list[Path]:
    v3 = root / "v3"
    if not v3.is_dir():
        return []
    return sorted(v3.rglob(_legacy.LEGACY_DB_FILENAME))


def _db_is_idle(db: Path) -> bool:
    try:
        conn = sqlite3.connect(str(db), timeout=0, isolation_level=None)
    except sqlite3.Error:
        return False
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("COMMIT")
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return not busy or busy[0] == 0
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _rename_db(db: Path) -> dict:
    new = db.with_name(_legacy.DB_FILENAME)
    if any(Path(str(new) + s).exists() for s in _DB_SIDECARS):
        return {"db": str(db), "renamed": False, "reason": "target_exists"}
    if not _db_is_idle(db):
        return {"db": str(db), "renamed": False, "reason": "database_in_use"}
    for suffix in _DB_SIDECARS:
        old = Path(str(db) + suffix)
        if old.exists():
            os.rename(old, str(new) + suffix)
    return {"db": str(db), "renamed": True, "to": str(new)}


_PATH_COLUMNS = (("attempts", "worktree_path"), ("goals", "holdout_dir"))


def _path_match_sql(column: str) -> str:
    return f"({column} = ? OR substr({column}, 1, ?) = ?)"


def _db_references(db: Path, mapping: list[tuple[str, str]]) -> bool:
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return False
    try:
        for table, column in _PATH_COLUMNS:
            for old, _ in mapping:
                try:
                    if conn.execute(
                        f"SELECT 1 FROM {table} WHERE {_path_match_sql(column)} LIMIT 1",
                        (old, len(old) + 1, old + "/"),
                    ).fetchone():
                        return True
                except sqlite3.Error:
                    break
        return False
    finally:
        conn.close()


def _rewrite_db_paths(db: Path, mapping: list[tuple[str, str]]) -> dict:
    """Rebase stored absolute paths, but only for directories this run actually moved."""
    from .v3.store import KapiStore

    store = KapiStore(db)  # also migrates legacy writer-guard triggers
    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        counts: dict[str, int] = {}
        for table, column in _PATH_COLUMNS:
            for old, new in mapping:
                cur = conn.execute(
                    f"UPDATE {table} SET {column} = ? || substr({column}, ?) WHERE {_path_match_sql(column)}",
                    (new, len(old) + 1, old, len(old) + 1, old + "/"),
                )
                key = f"{table}.{column}"
                counts[key] = counts.get(key, 0) + max(cur.rowcount, 0)
        conn.execute("COMMIT")
        return {"db": str(db), "rewritten": counts}
    except sqlite3.Error as exc:
        conn.execute("ROLLBACK")
        return {"db": str(db), "error": str(exc)}
    finally:
        conn.close()


def _rebase(value: str, mapping: list[tuple[str, str]]) -> str | None:
    for old, new in mapping:
        if value == old or value.startswith(old + "/"):
            return new + value[len(old):]
    return None


def _rewrite_registry(manifest: Path, mapping: list[tuple[str, str]]) -> dict:
    """Rebase tool paths in a moved ``registry.json``; keep hashes, require the file at the new path."""
    import hashlib
    import json

    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"registry": str(manifest), "error": f"unreadable: {exc}"}
    if not isinstance(data, dict):
        return {"registry": str(manifest), "error": "unexpected_format"}
    changed, missing = 0, []
    for entry in data.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        new = _rebase(entry["path"], mapping)
        if new is None:
            continue
        target = Path(new)
        sha = entry.get("sha256")
        if not target.is_file() or (
            isinstance(sha, str) and hashlib.sha256(target.read_bytes()).hexdigest() != sha
        ):
            missing.append(entry["path"])
            continue
        entry["path"] = new
        changed += 1
    if changed:
        tmp = manifest.with_name(manifest.name + ".migrate.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, manifest)
    return {"registry": str(manifest), "rewritten": changed, "unverified": missing}


def _worktrees_under(roots: list[Path], max_depth: int = 3) -> list[Path]:
    found: list[Path] = []

    def walk(path: Path, depth: int) -> None:
        if (path / ".git").is_file():
            found.append(path)
            return
        if depth >= max_depth:
            return
        try:
            children = [c for c in path.iterdir() if c.is_dir() and not c.is_symlink()]
        except OSError:
            return
        for child in sorted(children):
            walk(child, depth + 1)

    for root in roots:
        if root.is_dir() and not root.is_symlink():
            walk(root, 0)
    return found


def _repair_worktree(wt: Path) -> dict:
    proc = subprocess.run(["git", "worktree", "repair"], cwd=wt, capture_output=True, text=True)
    return {"worktree": str(wt), "ok": proc.returncode == 0, "detail": (proc.stderr or proc.stdout).strip()}


def _legacy_branches(worktrees: list[Path]) -> list[dict]:
    repos: set[str] = set()
    for wt in worktrees:
        proc = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=wt, capture_output=True, text=True,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            repos.add(proc.stdout.strip())
    out = []
    for git_dir in sorted(repos):
        proc = subprocess.run(
            ["git", "--git-dir", git_dir, "for-each-ref", "--format=%(refname:short)",
             "refs/heads/" + _legacy.LEGACY_BRANCH_PREFIX],
            capture_output=True, text=True,
        )
        names = [n for n in proc.stdout.split() if n]
        if names:
            out.append({"git_dir": git_dir, "branches": names})
    return out


def plan(home: Path) -> dict:
    src, dst = _legacy.legacy_home_dir(home), _legacy.home_dir(home)
    moves: list = []
    conflicts: list = []
    if src.is_dir():
        _plan_moves(src, dst, moves, conflicts)
    legacy_db_files = sorted({str(p) for p in _legacy_dbs(src)})
    return {
        "legacy_home": str(src),
        "home": str(dst),
        "moves": [{"from": str(a), "to": str(b)} for a, b in moves],
        "conflicts": conflicts,
        "legacy_db_files": legacy_db_files,
        "dbs_to_rename": sorted(
            {str(p) for p in _legacy_dbs(dst)}
            | {str(dst / Path(p).relative_to(src)) for p in legacy_db_files}
        ),
    }


def _all_dbs(*roots: Path) -> list[Path]:
    out: set[Path] = set()
    for root in roots:
        if (root / "v3").is_dir():
            for name in (_legacy.DB_FILENAME, _legacy.LEGACY_DB_FILENAME):
                out.update((root / "v3").rglob(name))
    return sorted(out)


def apply(home: Path) -> dict:
    report = plan(home)
    src, dst = _legacy.legacy_home_dir(home), _legacy.home_dir(home)
    # Preflight: refuse to touch anything while any goal database is in use.
    busy = [str(db) for db in _all_dbs(src, dst) if not _db_is_idle(db)]
    if busy:
        report.update(aborted="database_in_use", busy_dbs=busy, moves_done=[], dbs=[], db_paths=[],
                      registries=[], worktree_repair=[], legacy_branches=[],
                      legacy_home_removed=not src.exists())
        return report
    mapping: list[tuple[str, str]] = []
    for item in report["moves"]:
        a, b = Path(item["from"]), Path(item["to"])
        if b.exists() or b.is_symlink():  # never overwrite, even if it appeared after planning
            report["conflicts"].append({"path": str(a), "target": str(b), "reason": "target_exists"})
            continue
        b.parent.mkdir(parents=True, exist_ok=True)
        os.rename(a, b)
        mapping.append((str(a), str(b)))
    report["moves_done"] = [{"from": a, "to": b} for a, b in mapping]
    # Remove now-empty legacy directories (never deletes real files).
    if src.is_dir():
        for path in sorted(src.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            if path.is_file() and path.name in _IGNORED_FILES:
                path.unlink()
            elif path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
                path.rmdir()
        for leftover in src.iterdir():
            if leftover.is_file() and leftover.name in _IGNORED_FILES:
                leftover.unlink()
        if not any(src.iterdir()):
            src.rmdir()
    report["dbs"] = [_rename_db(db) for db in _legacy_dbs(dst)]
    report["db_paths"] = [
        _rewrite_db_paths(db, mapping) for db in _all_dbs(dst) if mapping and _db_references(db, mapping)
    ]
    registries = sorted(dst.rglob("registry.json")) if dst.is_dir() else []
    report["registries"] = [_rewrite_registry(m, mapping) for m in registries if mapping]
    worktrees = _worktrees_under([Path(b) for _, b in mapping])
    report["worktree_repair"] = [_repair_worktree(wt) for wt in worktrees]
    report["legacy_branches"] = _legacy_branches(worktrees)
    report["legacy_home_removed"] = not src.exists()
    return report


def run(args: argparse.Namespace) -> None:
    home = Path(getattr(args, "home", None) or Path.home())
    if getattr(args, "apply", False):
        report = apply(home)
        report["applied"] = True
    else:
        report = plan(home)
        report["applied"] = False
    report["ok"] = (
        not report["conflicts"]
        and not report.get("aborted")
        and all(d.get("renamed") for d in report.get("dbs", []))
        and not any("error" in d for d in report.get("db_paths", []) + report.get("registries", []))
        and not any(r.get("unverified") for r in report.get("registries", []))
        and all(r["ok"] for r in report.get("worktree_repair", []))
    )
    _io.emit(report)
