"""Compatibility with names used before Kapi took over its own storage.

Kapi 1.0 renamed ``.npc/`` → ``.kapi/``, ``~/.config/npc/`` → ``~/.config/kapi/``
and ``NPC_*`` → ``KAPI_*``. Kapi 1.0.1 additionally renamed the internal storage
that still carried the old product name (Agent Spine): run branches, worktree and
database directories, persisted JSON keys, SQLite guard functions and environment
variables.

Rule for every pair below: new data is only ever written under the new name; the
legacy name is read as a fallback so existing goals, runs and worktrees keep working.
Every legacy spelling lives in this module so it can be removed in one place.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, MutableMapping
from pathlib import Path
from typing import Any

ENV_PREFIX = "KAPI_"
LEGACY_ENV_PREFIX = "NPC_"  # legacy (Kapi < 1.0, CLI npc)
LEGACY_INTERNAL_ENV_PREFIX = "SPINE_"  # legacy (Kapi <= 1.0.0 internal variables)

# --- 1.0.1 storage rename: new name / legacy fallback ---------------------------------

# Run branches ``kapi/<run_ts>`` and per-change branches ``kapi/<run_ts>/<change>``.
BRANCH_PREFIX = "kapi/"
LEGACY_BRANCH_PREFIX = "spine/"  # legacy (<= 1.0.0) run/per-change branch prefix
RUN_BRANCH_PREFIXES = (BRANCH_PREFIX, LEGACY_BRANCH_PREFIX)
RUN_BRANCH_REF_PREFIXES = tuple("refs/heads/" + p for p in RUN_BRANCH_PREFIXES)

# ``~/.kapi`` holds worktrees and the goal database.
HOME_DIRNAME = ".kapi"
LEGACY_HOME_DIRNAME = ".spine"  # legacy (<= 1.0.0) ``~/.spine``

# Goal database file inside ``~/.kapi/v3/<repo>/``.
DB_FILENAME = "kapi-v3.db"
LEGACY_DB_FILENAME = "spine-v3.db"  # legacy (<= 1.0.0) goal database file

# Persisted key in run.json / plan-state skeletons / finalize output.
BRANCH_KEY = "kapi_branch"
LEGACY_BRANCH_KEY = "spine_branch"  # legacy (<= 1.0.0) persisted JSON key

# SQLite functions referenced by the writer-guard triggers stored in the schema.
SQL_WRITER_FN = "kapi_writer_version"
SQL_SERIES_FN = "kapi_series_writer"
LEGACY_SQL_WRITER_FN = "spine_writer_version"  # legacy (<= 1.0.0) trigger function
LEGACY_SQL_SERIES_FN = "spine_series_writer"  # legacy (<= 1.0.0) trigger function
SQL_FN_RENAMES = {LEGACY_SQL_WRITER_FN: SQL_WRITER_FN, LEGACY_SQL_SERIES_FN: SQL_SERIES_FN}

# Built-in evaluation receipt protocol persisted in ``learn_trials``.
BUILTIN_EVAL_PROTOCOL_PREFIX = "kapi-5-builtin-eval"
LEGACY_BUILTIN_EVAL_PROTOCOL_PREFIX = "spine-5-builtin-eval"  # legacy (<= 1.0.0) receipts
BUILTIN_EVAL_PROTOCOL_PREFIXES = (BUILTIN_EVAL_PROTOCOL_PREFIX, LEGACY_BUILTIN_EVAL_PROTOCOL_PREFIX)

# Framework-owned contract snapshot inside candidate worktrees.
SPEC_SNAPSHOT_DIR = ".kapi-spec"
LEGACY_SPEC_SNAPSHOT_DIR = ".spine-spec"  # legacy (<= 1.0.0) snapshot dir of in-flight attempts

# Name prefix inside generated learning skill bodies (part of the stored skill digest).
SKILL_NAME_PREFIX = "kapi-"
LEGACY_SKILL_NAME_PREFIX = "spine-"  # legacy (<= 1.0.0) skills stay valid

# Owner-only temp state dir for interactive dispatch bindings (``<tmp>/<prefix>v5-dispatch-<uid>``).
TEMP_PREFIX = "kapi-"
LEGACY_TEMP_PREFIX = "spine-"  # legacy (<= 1.0.0) bindings are still read, never written

# Runtime id of generated checker tools (part of the previewed package digest).
EVOLUTION_RUNTIME = "kapi.integer-rules.v1"
LEGACY_EVOLUTION_RUNTIME = "npc.integer-rules.v1"  # legacy (< 1.0.1) digests stay confirmable

# Per-change worktree pointer written by Kapi < 1.0 (read-only fallback).
LEGACY_PER_CHANGE_POINTER_FILENAME = ".npc-run-pointer.json"  # legacy (CLI npc)


def project_dir(repo_root: str | Path) -> Path:
    """``<repo>/.kapi``; falls back to ``<repo>/.npc`` when only the legacy dir exists."""
    root = Path(repo_root)
    new, old = root / ".kapi", root / ".npc"
    if not new.exists() and old.is_dir():
        return old
    return new


def user_config_dir(home: str | Path | None = None) -> Path:
    """``~/.config/kapi``; falls back to ``~/.config/npc`` when only the legacy dir exists."""
    base = (Path(home) if home is not None else Path.home()) / ".config"
    new, old = base / "kapi", base / "npc"
    if not new.exists() and old.is_dir():
        return old
    return new


def migrate_env(environ: MutableMapping[str, str] | None = None) -> None:
    """Mirror legacy ``NPC_*`` / ``SPINE_*`` variables to ``KAPI_*`` without overriding explicit values."""
    env = os.environ if environ is None else environ
    for prefix in (LEGACY_ENV_PREFIX, LEGACY_INTERNAL_ENV_PREFIX):
        for key in [k for k in env if k.startswith(prefix)]:
            env.setdefault(ENV_PREFIX + key[len(prefix):], env[key])


def home_dir(home: str | Path | None = None) -> Path:
    """``$KAPI_HOME`` (when set and ``home`` is omitted) or ``~/.kapi``."""
    if home is not None:
        return Path(home) / HOME_DIRNAME
    env_home = os.environ.get("KAPI_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / HOME_DIRNAME


def legacy_home_dir(home: str | Path | None = None) -> Path:
    """Legacy ``~/.spine`` (read-only fallback)."""
    return (Path(home) if home is not None else Path.home()) / LEGACY_HOME_DIRNAME


def prefer_existing(new: Path, legacy: Path) -> Path:
    """Return ``new`` unless it is missing and ``legacy`` exists (never moves data)."""
    if not new.exists() and legacy.exists():
        return legacy
    return new


def is_run_branch(name: str) -> bool:
    """Bare branch name under ``kapi/`` or the legacy prefix."""
    return name.startswith(RUN_BRANCH_PREFIXES)


def is_run_branch_ref(ref: str) -> bool:
    """``refs/heads/kapi/...`` or the legacy ``refs/heads/<legacy>/...``."""
    return ref.startswith(RUN_BRANCH_REF_PREFIXES)


def strip_run_branch_prefix(name: str) -> str:
    """``kapi/<run_ts>`` (or legacy) → ``<run_ts>``; unchanged when not a run branch."""
    for prefix in RUN_BRANCH_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def get_branch(data: Mapping[str, Any]) -> Any:
    """Read the run branch from persisted JSON: new key first, legacy key as fallback."""
    value = data.get(BRANCH_KEY)
    if value:
        return value
    return data.get(LEGACY_BRANCH_KEY)


def is_builtin_eval_protocol(value: object) -> bool:
    return isinstance(value, str) and value.startswith(BUILTIN_EVAL_PROTOCOL_PREFIXES)


def builtin_eval_protocols(current: str) -> tuple[str, str]:
    """Accepted exact protocol ids: current one plus its legacy spelling."""
    return current, LEGACY_BUILTIN_EVAL_PROTOCOL_PREFIX + current[len(BUILTIN_EVAL_PROTOCOL_PREFIX):]


def spec_snapshot_dirs() -> tuple[str, str]:
    return SPEC_SNAPSHOT_DIR, LEGACY_SPEC_SNAPSHOT_DIR


def with_legacy_env_aliases(env: MutableMapping[str, str], keys: Iterable[str]) -> None:
    """Also export ``KAPI_X`` as legacy ``SPINE_X`` for user scripts written before 1.0.1."""
    for key in keys:
        if key.startswith(ENV_PREFIX) and key in env:
            env[LEGACY_INTERNAL_ENV_PREFIX + key[len(ENV_PREFIX):]] = env[key]
