"""Kapi 1.0.1 storage rename: new data uses kapi names, legacy data keeps working.

Legacy spellings are only referenced through ``kapi._legacy`` constants.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from kapi import _legacy
from kapi import clean as _clean
from kapi import init_cmd as _init
from kapi import migrate_legacy
from kapi import paths as _paths
from kapi import settings_auth
from kapi.v3 import contracts, evolution, oracle, policy, registry
from kapi.v3 import store as store_mod
from kapi.v3.store import KapiStore

GIT_ENV = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign",
           "GIT_CONFIG_VALUE_0": "false"}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@local")
    _git(path, "config", "user.name", "T")
    (path / "README.md").write_text("x\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "init")
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    import tempfile

    # Short paths keep proj_key below the file-name limit.
    base = Path(tempfile.mkdtemp(prefix="k101-")).resolve()
    h = base / "h"
    h.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: h))
    yield h
    import shutil

    shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------- names


def test_new_names_never_contain_legacy_spelling():
    new = [_legacy.BRANCH_PREFIX, _legacy.HOME_DIRNAME, _legacy.DB_FILENAME, _legacy.BRANCH_KEY,
           _legacy.SQL_WRITER_FN, _legacy.SQL_SERIES_FN, _legacy.BUILTIN_EVAL_PROTOCOL_PREFIX,
           _legacy.SPEC_SNAPSHOT_DIR, _legacy.EVOLUTION_RUNTIME]
    legacy_word = _legacy.LEGACY_BRANCH_PREFIX.rstrip("/")
    for name in new:
        assert "kapi" in name and legacy_word not in name and _legacy.LEGACY_ENV_PREFIX.lower().rstrip("_") not in name


def test_new_runs_use_kapi_branch_and_dir(home):
    assert _paths.per_change_branch_name("ts", "c1") == "kapi/ts/c1"
    assert _paths.per_change_worktree_path(None, "ts", "c1") == home / ".kapi" / "worktrees" / "ts" / "c1"
    p = _paths.Paths(
        repo_root=home, proj_key="k", task_log_dir=home, run_ts="ts", run_dir=home,
        state_json=home / "s.json", state_md=home / "s.md", index_file=home / "i",
        schema_path=home / "sc", run_events=home / "e", kapi_branch="kapi/ts",
    )
    d = p.to_run_json_dict()
    assert d[_legacy.BRANCH_KEY] == "kapi/ts" and _legacy.LEGACY_BRANCH_KEY not in d


def test_init_creates_kapi_branch_under_kapi_home(home, monkeypatch, capsys, make_args):
    repo = _repo(home.parent / "r")
    monkeypatch.chdir(repo)
    _init.run(make_args(auto=False, fresh=False, shell_exports=False))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload[_legacy.BRANCH_KEY].startswith("kapi/")
    assert Path(payload["worktree_root"]).is_relative_to(home / ".kapi" / "worktrees")
    assert not (home / _legacy.LEGACY_HOME_DIRNAME).exists()
    run_json = json.loads(Path(payload["run_json"]).read_text()) if payload.get("run_json") else None
    if run_json is not None:
        assert _legacy.LEGACY_BRANCH_KEY not in run_json


# ---------------------------------------------------------------- branch prefix fallback


def _legacy_run_worktree(home: Path, repo: Path, run_ts: str) -> tuple[Path, str]:
    wt = home / _legacy.LEGACY_HOME_DIRNAME / "worktrees" / "p" / run_ts
    wt.parent.mkdir(parents=True)
    branch = _legacy.LEGACY_BRANCH_PREFIX + run_ts
    _git(repo, "worktree", "add", "-q", "-b", branch, str(wt))
    return wt, branch


def _state(home: Path, wt: Path, run_ts: str, status: str) -> Path:
    tl = home / "task_log" / _paths.proj_key_for(wt)
    (tl / run_ts).mkdir(parents=True)
    f = tl / f"{run_ts}-plan-state.json"
    f.write_text(json.dumps({"schema_version": 2, "run_ts": run_ts, "status": status, "progress": []}))
    old = 1_600_000_000
    os.utime(f, (old, old))
    os.utime(tl / run_ts, (old, old))
    return f


def test_init_resume_finds_legacy_branch_worktree(home, monkeypatch, capsys, make_args):
    repo = _repo(home.parent / "r")
    wt, _ = _legacy_run_worktree(home, repo, "2026-05-01-1000")
    _state(home, wt, "2026-05-01-1000", "in-progress")
    monkeypatch.chdir(repo)
    _init.run(make_args(auto=False, fresh=False, shell_exports=False))
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["needs_resume"] is True
    assert payload["worktree_root"] == str(wt)


def test_clean_scans_legacy_branch_worktrees(home):
    repo = _repo(home.parent / "r")
    wt, branch = _legacy_run_worktree(home, repo, "2026-05-01-1000-abc")
    _state(home, wt, "2026-05-01-1000-abc", "completed")
    orphans, _ = _clean.scan_kapi_worktrees(repo, home)
    assert [(o["path"], o["branch_name"]) for o in orphans] == [(str(wt), branch)]


def test_legacy_branch_helpers():
    legacy = _legacy.LEGACY_BRANCH_PREFIX + "ts"
    assert _legacy.is_run_branch(legacy) and _legacy.is_run_branch("kapi/ts")
    assert _legacy.is_run_branch_ref("refs/heads/" + legacy)
    assert not _legacy.is_run_branch_ref("refs/heads/main")
    assert _legacy.strip_run_branch_prefix(legacy) == "ts"


def test_run_json_legacy_key_is_read(tmp_path):
    data = {k: str(tmp_path) for k in ("repo_root", "task_log_dir", "run_dir", "state_json",
                                       "state_md", "index_file", "schema_path", "run_events")}
    data.update(proj_key="k", run_ts="ts", **{_legacy.LEGACY_BRANCH_KEY: "legacy/ts"})
    f = tmp_path / "run.json"
    f.write_text(json.dumps(data))
    assert _paths.read_run_json(f).kapi_branch == "legacy/ts"
    data[_legacy.BRANCH_KEY] = "kapi/ts"
    f.write_text(json.dumps(data))
    assert _paths.read_run_json(f).kapi_branch == "kapi/ts"


# ---------------------------------------------------------------- directories


def test_auto_dirs_include_legacy_worktrees_only_when_present(tmp_path):
    assert settings_auth.auto_local_dirs(tmp_path) == [
        str(tmp_path / ".kapi" / "worktrees"), str(tmp_path / "task_log")]
    (tmp_path / _legacy.LEGACY_HOME_DIRNAME / "worktrees").mkdir(parents=True)
    assert str(tmp_path / _legacy.LEGACY_HOME_DIRNAME / "worktrees") in settings_auth.auto_local_dirs(tmp_path)


def test_registry_dir_fallback(home):
    assert registry.default_registry_dir() == home / ".kapi" / "v3" / "registry"
    legacy = home / _legacy.LEGACY_HOME_DIRNAME / "v3" / "registry"
    legacy.mkdir(parents=True)
    assert registry.default_registry_dir() == legacy
    (home / ".kapi" / "v3" / "registry").mkdir(parents=True)
    assert registry.default_registry_dir() == home / ".kapi" / "v3" / "registry"


# ---------------------------------------------------------------- goal database


def _mangled(repo: Path) -> str:
    return str(repo.resolve()).replace("/", "-").lstrip("-")


def test_default_db_path_new_and_fallbacks(home, tmp_path):
    repo = tmp_path / "proj"
    repo.mkdir()
    new = home / ".kapi" / "v3" / _mangled(repo) / _legacy.DB_FILENAME
    old = home / _legacy.LEGACY_HOME_DIRNAME / "v3" / _mangled(repo) / _legacy.LEGACY_DB_FILENAME
    moved = home / ".kapi" / "v3" / _mangled(repo) / _legacy.LEGACY_DB_FILENAME
    assert store_mod.default_db_path(repo) == new  # nothing exists → new name
    old.parent.mkdir(parents=True)
    old.touch()
    assert store_mod.default_db_path(repo) == old  # only legacy → legacy, in place
    moved.parent.mkdir(parents=True)
    moved.touch()
    assert store_mod.default_db_path(repo) == moved  # legacy name inside new dir wins over old dir
    new.touch()
    assert store_mod.default_db_path(repo) == new  # new file always wins
    assert store_mod.default_db_path(None) == home / ".kapi" / "v3" / _legacy.DB_FILENAME


def _make_legacy_db(db: Path, repo: Path) -> str:
    """A database as written by Kapi <= 1.0.0: triggers call the legacy guard functions."""
    store = KapiStore(db)
    goal = store.create_goal(title="t", objective="o", repo_root=repo, oracle_cmd="true")
    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'").fetchall():
            if _legacy.SQL_WRITER_FN + "(" in sql or _legacy.SQL_SERIES_FN + "(" in sql:
                conn.execute(f'DROP TRIGGER "{name}"')
                conn.execute(sql.replace(_legacy.SQL_WRITER_FN + "(", _legacy.LEGACY_SQL_WRITER_FN + "(")
                             .replace(_legacy.SQL_SERIES_FN + "(", _legacy.LEGACY_SQL_SERIES_FN + "("))
        conn.execute("COMMIT")
    finally:
        conn.close()
    return goal["goal_id"]


def _trigger_sql(db: Path) -> str:
    with sqlite3.connect(db) as c:
        return "\n".join(r[0] for r in c.execute("SELECT sql FROM sqlite_master WHERE type='trigger'"))


def test_legacy_db_triggers_are_migrated_and_data_kept(tmp_path):
    db = tmp_path / _legacy.LEGACY_DB_FILENAME
    gid = _make_legacy_db(db, tmp_path)
    assert _legacy.LEGACY_SQL_WRITER_FN + "(" in _trigger_sql(db)
    store = KapiStore(db)
    sql = _trigger_sql(db)
    assert _legacy.LEGACY_SQL_WRITER_FN not in sql and _legacy.SQL_WRITER_FN + "(" in sql
    assert store.get_goal(gid)["title"] == "t"
    store.create_goal(title="t2", objective="o", repo_root=tmp_path, oracle_cmd="true")
    # A 1.0.0 writer (only the legacy function registered) is now rejected, not silently allowed.
    old = sqlite3.connect(db)
    old.create_function(_legacy.LEGACY_SQL_WRITER_FN, 0, lambda: policy.WRITER_VERSION)
    with pytest.raises(sqlite3.OperationalError, match=_legacy.SQL_WRITER_FN):
        old.execute("UPDATE goals SET title='x'")
    old.close()


def test_legacy_trigger_migration_rolls_back_on_failure(tmp_path, monkeypatch):
    db = tmp_path / "legacy.db"
    _make_legacy_db(db, tmp_path)
    before = _trigger_sql(db)
    from kapi.v3 import remember

    def boom(conn):
        raise RuntimeError("injected")

    monkeypatch.setattr(remember, "install", boom)
    with pytest.raises(RuntimeError, match="injected"):
        KapiStore(db)
    assert _trigger_sql(db) == before


def test_collaboration_db_fallback(home, monkeypatch, tmp_path):
    from kapi.v3 import collab_cli

    repo = tmp_path / "proj"
    repo.mkdir()
    monkeypatch.chdir(repo)
    new = home / ".kapi" / "v3" / _mangled(repo) / "collaboration.db"
    assert collab_cli._default_collab_db() == new
    legacy = home / _legacy.LEGACY_HOME_DIRNAME / "v3" / _mangled(repo) / "collaboration.db"
    legacy.parent.mkdir(parents=True)
    legacy.touch()
    assert collab_cli._default_collab_db() == legacy


# ---------------------------------------------------------------- persisted values


def test_builtin_eval_protocol_accepts_legacy_receipts():
    from kapi.v3 import learning

    assert learning.BUILTIN_EVAL_PROTOCOL.startswith(_legacy.BUILTIN_EVAL_PROTOCOL_PREFIX)
    legacy = _legacy.LEGACY_BUILTIN_EVAL_PROTOCOL_PREFIX + "-v3"
    assert _legacy.is_builtin_eval_protocol(legacy)
    assert _legacy.is_builtin_eval_protocol(learning.BUILTIN_EVAL_PROTOCOL)
    assert not _legacy.is_builtin_eval_protocol("other")
    assert legacy in _legacy.builtin_eval_protocols(learning.BUILTIN_EVAL_PROTOCOL)


def test_evolution_runtime_new_and_legacy_digest(tmp_path):
    candidate = {"id": "c", "method": "recovery", "actions": [], "body": "b", "evidence": ["e"]}
    new = evolution._compile(candidate)
    old = evolution._compile(candidate, runtime=_legacy.LEGACY_EVOLUTION_RUNTIME)
    assert new["files"]["tool.json"]["runtime"] == _legacy.EVOLUTION_RUNTIME
    assert new["digest"] != old["digest"]


def test_evolution_compose_confirms_digest_previewed_before_rename(repo):
    from test_v42_learning import source

    store, _, _, key = source(repo, budget=0)
    root = str(repo)
    plan = evolution.compose(store, root, key)
    assert plan["files"]["tool.json"]["runtime"] == _legacy.EVOLUTION_RUNTIME
    counts = {r["field"]: r["target"] for r in plan["files"]["tool.json"]["rules"]}
    from kapi.v3 import learning

    with store._ro() as conn:
        _, _, candidate, _ = learning._verified_candidate(conn, root, key)
    legacy_digest = evolution._compile(candidate, runtime=_legacy.LEGACY_EVOLUTION_RUNTIME)["digest"]
    out = evolution.compose(store, root, key, facts=counts, expect_digest=legacy_digest)
    assert out["result"] == "consistent" and out["digest"] == legacy_digest
    with pytest.raises(ValueError, match="digest_mismatch"):
        evolution.compose(store, root, key, facts=counts, expect_digest="stale")


from test_v3_contracts import repo as repo  # noqa: E402,F401  (fixture)


def test_spec_snapshot_legacy_dir_stays_reserved():
    contract = {"protected_paths": [], "sources": {}}
    assert contracts.SNAPSHOT_DIR == _legacy.SPEC_SNAPSHOT_DIR
    assert contracts._reserved(contract, _legacy.SPEC_SNAPSHOT_DIR + "/manifest.json")
    assert contracts._reserved(contract, _legacy.LEGACY_SPEC_SNAPSHOT_DIR + "/manifest.json")


# ---------------------------------------------------------------- environment


def test_legacy_internal_env_is_mirrored_without_override():
    legacy = _legacy.LEGACY_INTERNAL_ENV_PREFIX
    env = {legacy + "DB_PATH": "/old.db", legacy + "X": "1", "KAPI_X": "explicit"}
    _legacy.migrate_env(env)
    assert env["KAPI_DB_PATH"] == "/old.db" and env["KAPI_X"] == "explicit"


def test_oracle_env_exports_new_and_legacy_names_and_drops_stale(tmp_path, monkeypatch):
    legacy = _legacy.LEGACY_INTERNAL_ENV_PREFIX
    monkeypatch.setenv(legacy + "ORACLE_OUT", "/stale")
    monkeypatch.setenv(legacy + "HOLDOUT_DIR", "/stale-holdout")
    monkeypatch.setenv("KAPI_ORACLE_SCOPE", "stale")
    env = oracle._oracle_env(tmp_path, tmp_path / "wt", tmp_path / "hold", None, {})
    assert env["KAPI_ORACLE_OUT"] == env[legacy + "ORACLE_OUT"] == str(tmp_path / "oracle-result.json")
    assert env["KAPI_HOLDOUT_DIR"] == env[legacy + "HOLDOUT_DIR"] == str(tmp_path / "hold")
    assert "KAPI_ORACLE_SCOPE" not in env and legacy + "ORACLE_SCOPE" not in env


def test_router_never_forwards_internal_env(monkeypatch):
    from kapi.v3 import router

    assert router._INTERNAL_ENV_PREFIXES == (_legacy.ENV_PREFIX, _legacy.LEGACY_INTERNAL_ENV_PREFIX)


# ---------------------------------------------------------------- kapi migrate-legacy


def _seed_legacy_home(home: Path) -> dict:
    legacy = home / _legacy.LEGACY_HOME_DIRNAME
    repo = _repo(home.parent / "proj")
    db = legacy / "v3" / _mangled(repo) / _legacy.LEGACY_DB_FILENAME
    gid = _make_legacy_db(db, repo)
    wt = legacy / "v3-worktrees" / gid / "a1"
    wt.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "-q", "-b", "kapi-v3-att/g/a1", str(wt))
    conn = KapiStore(db)._connect()
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO attempts (attempt_id, goal_id, task_id, goal_revision, lease_token, lease_expires_at,"
            " idempotency_key, provider, model, worktree_path, created_at, updated_at)"
            " VALUES ('a1', ?, 't1', 1, 'l', 0, 'k1', 'p', 'm', ?, 0, 0)", (gid, str(wt)))
    finally:
        conn.close()
    override = _legacy.LEGACY_ENV_PREFIX.lower().replace("_", "-") + "budget-override.toml"
    (legacy / override).write_text("[coder]\nwall_clock_budget_hours = 40.0\n")
    for d in ("c2-verdicts", "rescued/project-x", "par", "worktrees"):
        (legacy / d).mkdir(parents=True, exist_ok=True)
    (legacy / "c2-verdicts" / "v.md").write_text("v")
    (legacy / "worktrees" / ".DS_Store").write_text("")
    return {"repo": repo, "db": db, "gid": gid, "wt": wt}


def test_migrate_legacy_dry_run_then_apply_is_idempotent(home):
    seed = _seed_legacy_home(home)
    legacy = home / _legacy.LEGACY_HOME_DIRNAME
    plan = migrate_legacy.plan(home)
    assert {Path(m["to"]).name for m in plan["moves"]} >= {"v3", "v3-worktrees", "kapi-budget-override.toml",
                                                          "c2-verdicts", "rescued", "par", "worktrees"}
    assert legacy.exists() and not (home / ".kapi").exists()  # dry-run touches nothing

    report = migrate_legacy.apply(home)
    assert report["legacy_home_removed"] and not legacy.exists()
    new_db = home / ".kapi" / "v3" / _mangled(seed["repo"]) / _legacy.DB_FILENAME
    assert new_db.is_file() and not new_db.with_name(_legacy.LEGACY_DB_FILENAME).exists()
    assert (home / ".kapi" / "kapi-budget-override.toml").read_text().startswith("[coder]")
    assert (home / ".kapi" / "c2-verdicts" / "v.md").read_text() == "v"
    new_wt = home / ".kapi" / "v3-worktrees" / seed["gid"] / "a1"
    with sqlite3.connect(new_db) as c:
        assert c.execute("SELECT worktree_path FROM attempts WHERE attempt_id='a1'").fetchone()[0] == str(new_wt)
        assert _legacy.LEGACY_SQL_WRITER_FN not in "".join(
            r[0] for r in c.execute("SELECT sql FROM sqlite_master WHERE type='trigger'"))
    listed = _git(seed["repo"], "worktree", "list", "--porcelain")
    assert f"worktree {new_wt}" in listed and "prunable" not in listed
    assert all(r["ok"] for r in report["worktree_repair"])
    assert store_mod.default_db_path(seed["repo"]) == new_db
    assert KapiStore(new_db).get_goal(seed["gid"])["title"] == "t"

    again = migrate_legacy.plan(home)
    assert again["moves"] == [] and again["conflicts"] == []


def test_migrate_legacy_never_overwrites_and_skips_unfinished_runs(home):
    legacy = home / _legacy.LEGACY_HOME_DIRNAME
    (legacy / "worktrees" / "proj" / "ts").mkdir(parents=True)
    (legacy / "worktrees" / "proj" / "ts" / "f").write_text("x")
    (legacy / "c3-verdicts").mkdir()
    (legacy / "c3-verdicts" / "a.md").write_text("old")
    (home / ".kapi" / "c3-verdicts").mkdir(parents=True)
    (home / ".kapi" / "c3-verdicts" / "a.md").write_text("new")
    report = migrate_legacy.apply(home)
    reasons = {c["reason"] for c in report["conflicts"]}
    assert reasons == {"unfinished_run_worktrees", "target_exists"}
    assert (home / ".kapi" / "c3-verdicts" / "a.md").read_text() == "new"
    assert (legacy / "c3-verdicts" / "a.md").read_text() == "old"
    assert (legacy / "worktrees" / "proj" / "ts" / "f").exists()


def test_migrate_legacy_refuses_busy_database(home):
    seed = _seed_legacy_home(home)
    holder = sqlite3.connect(seed["db"], isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        # Preflight refuses to move anything while any goal database is held.
        report = migrate_legacy.apply(home)
        assert report["aborted"] == "database_in_use"
        assert str(seed["db"]) in report["busy_dbs"]
        assert report["moves_done"] == []
        assert seed["db"].is_file()
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_migrate_legacy_cli_is_dry_run_by_default(home, capsys):
    _seed_legacy_home(home)
    migrate_legacy.run(argparse.Namespace(apply=False, home=str(home)))
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["applied"] is False and out["moves"]
    assert (home / _legacy.LEGACY_HOME_DIRNAME).exists()
