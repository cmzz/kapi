"""Migration regressions and an opt-in rehearsal against the preserved 3.1 writer.

Set KAPI_31_BASELINE to a directory containing the original v3 package to
exercise the old daemon as well. No provider requests are issued.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from kapi.v3 import daemon, digest, policy, router, store
from test_v3_contracts import git, preview, repo as repo


# The initial DDL was retained byte-for-byte. Pin the actual 3.1 hash so this
# fixture cannot silently acquire the new columns or triggers on a future edit.
DDL_31 = "4dae9c01323a13200ec624b844e84dfff49663a49515cc9b620cf65f2051f178"
SOURCE_31 = {
    "__init__": "44502de06799fc9a30b4e99bf1b36ef3437a8c054548a4e03758c88437fa81ae",
    "store": "78ee32eb6a38fb6e212407002154dde0172e14355fa5c44937c6c3e6f33d9e54",
    "daemon": "c5f3bff50688744ade5fe631a4197085873ed6add5453cf17e8705be1cb4876c",
    "oracle": "732b3e58993eae692244f4fcbee336003709bf57326bbe658a4437978b9dcfc8",
    "router": "e25c84d60754283721269eb547b4e03b6da5d077b971e882dde23a02dd837926",
    "registry": "a92fb02db44c06df812353e1c8a24ca95bac5f30b4ba3d262dfb46e54eb178ca",
}
TABLES = {
    "goals",
    "tasks",
    "attempts",
    "events",
    "human_approvals",
    "budget_ledger",
    "checkpoints",
    "evidence",
}


def _tables(conn):
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert tables == TABLES, (
        "provide a populated migration fixture for every business table"
    )
    return sorted(tables)


def _rows(conn, columns=None):
    return {
        table: [
            tuple(row)
            for row in conn.execute(
                f"SELECT {columns[table] if columns else '*'} FROM {table} ORDER BY rowid"
            )
        ]
        for table in _tables(conn)
    }


def _exercise_writes(conn, *, allowed):
    """Run the same valid row-affecting statements through each connection."""
    for table in _tables(conn):
        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] > 0
        keys = [r[1] for r in info if r[5]]
        assert len(keys) == 1
        key = keys[0]
        expr = [
            "NULL"
            if col[1] == "seq"
            else "'copy-'||" + col[1]
            if col[1] in (key, "idempotency_key")
            else col[1]
            for col in info
        ]
        target = f"rowid=(SELECT min(rowid) FROM {table})"
        for sql in (
            f"INSERT INTO {table} SELECT {','.join(expr)} FROM {table} WHERE {target}",
            f"UPDATE {table} SET created_at=created_at+1 WHERE {target}",
            f"DELETE FROM {table} WHERE {target}",
        ):
            conn.execute("SAVEPOINT probe")
            try:
                if allowed:
                    assert conn.execute(sql).rowcount == 1
                else:
                    with pytest.raises(
                        sqlite3.OperationalError,
                        match="no such function: kapi_writer_version",
                    ):
                        conn.execute(sql)
            finally:
                conn.execute("ROLLBACK TO probe")
                conn.execute("RELEASE probe")


def _backup(source, destination):
    with (
        closing(sqlite3.connect(source)) as src,
        closing(sqlite3.connect(destination)) as dest,
    ):
        src.backup(dest)
        assert dest.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not dest.execute("PRAGMA foreign_key_check").fetchall()
        assert _rows(src) == _rows(dest)


def _compare_migration(path, old_conn, reopen):
    columns = {
        t: ",".join(r[1] for r in old_conn.execute(f"PRAGMA table_info({t})"))
        for t in _tables(old_conn)
    }
    before = _rows(old_conn)
    assert old_conn.execute("PRAGMA user_version").fetchone()[0] == 0
    _exercise_writes(old_conn, allowed=True)
    current = store.KapiStore(path)
    with current._ro() as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == policy.WRITER_VERSION
        assert _rows(c, columns) == before
        after = _rows(c)
        assert all(
            g["policy_version"] == 31
            and g["contract"] is None
            and g["baseline"] is None
            and not g["wait_kind"]
            and not g["wake_at"]
            and not g["profile_hash"]
            for g in current.list_goals()
        )
    for _ in range(2):
        current = store.KapiStore(path)
    with closing(reopen()) as restarted, current._ro() as c:
        _exercise_writes(old_conn, allowed=False)
        _exercise_writes(restarted, allowed=False)
        _exercise_writes(c, allowed=True)
        assert _rows(c) == after
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
    return current


def test_migration_guards_populated_tables_and_old_open_connections(tmp_path):
    path = tmp_path / "legacy.db"
    assert hashlib.sha256(store._SCHEMA_SQL.encode()).hexdigest() == DDL_31
    with closing(sqlite3.connect(path, isolation_level=None)) as old:
        old.executescript(
            store._SCHEMA_SQL
            + """
            INSERT INTO goals(goal_id,title,objective,repo_root,oracle_cmd,base_branch,goal_branch,created_at,updated_at)
                VALUES('g','legacy','legacy','.', 'judge','main','goal',1,1);
            INSERT INTO tasks(task_id,goal_id,goal_revision,subject,description,created_at,updated_at)
                VALUES('t','g',1,'step','step',1,1);
            INSERT INTO attempts(attempt_id,goal_id,task_id,goal_revision,lease_token,lease_expires_at,
                idempotency_key,provider,model,created_at,updated_at) VALUES('a','g','t',1,'expired',2,'i','p','m',1,1);
            INSERT INTO budget_ledger(entry_id,goal_id,attempt_id,utc_day,entry_type,amount_usd,created_at)
                VALUES('l','g','a','2000-01-01','reserve',0.02,1);
            INSERT INTO checkpoints(checkpoint_id,goal_id,attempt_id,commit_sha,oracle_version,receipt_json,created_at)
                VALUES('cp','g','a','sha','1','{}',1);
            INSERT INTO evidence(evidence_id,goal_id,kind,summary,created_at) VALUES('ev','g','sample','proof',1);
            INSERT INTO events(goal_id,kind,created_at) VALUES('g','sample',1);
            INSERT INTO human_approvals(approval_id,goal_id,kind,title,created_at) VALUES('h','g','test','check',1);
        """
        )
        current = _compare_migration(
            path, old, lambda: sqlite3.connect(path, isolation_level=None)
        )
        assert current.get_budget_snapshot("g").total_reserved_usd == 0.02
        assert current.get_attempt("a")["lease_expires_at"] == 2


def test_do_not_downgrade_a_newer_writer(tmp_path):
    path = tmp_path / "future.db"
    with closing(sqlite3.connect(path)) as c:
        c.executescript(store._SCHEMA_SQL + "PRAGMA user_version=999;")
        snapshot = list(c.iterdump())
        with pytest.raises(RuntimeError, match="newer"):
            store.KapiStore(path)
        assert list(c.iterdump()) == snapshot
        assert c.execute("PRAGMA user_version").fetchone()[0] == 999


@pytest.fixture
def legacy31(monkeypatch, tmp_path):
    source = os.environ.get("KAPI_31_BASELINE")
    if not source:
        pytest.skip("KAPI_31_BASELINE required for the real 3.1 writer rehearsal")
    directory = Path(source).resolve() / "v3"
    for name, checksum in SOURCE_31.items():
        assert (
            hashlib.sha256((directory / f"{name}.py").read_bytes()).hexdigest()
            == checksum
        )
    # Import as a sibling so the preserved oracle's '..test_tampering' import
    # reaches the common, unchanged helper, not a patched version of the oracle.
    spec = importlib.util.spec_from_file_location(
        "kapi._legacy31", directory / "__init__.py"
    )
    package = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, package)
    spec.loader.exec_module(package)
    monkeypatch.setenv("HOME", str(tmp_path))
    mod = importlib.import_module(spec.name + ".daemon")
    legacy = importlib.import_module(spec.name + ".store")
    assert (
        Path(legacy.__file__).resolve().parent
        == Path(mod.__file__).resolve().parent
        == directory
    )
    assert legacy._SCHEMA_SQL == store._SCHEMA_SQL
    return legacy.KapiStore, mod


def _work(score, calls):
    def worker(profile, *, cwd, **kwargs):
        calls.append(score)
        (cwd / "score").write_text(str(score))
        git(cwd, "add", "score")
        git(cwd, "commit", "-m", f"score {score}")
        return router.ExecutionResult(
            True, "ok", 0, profile.name, profile.model, actual_usd=0.02
        )

    return worker


def _refs(repo):
    return git(repo, "for-each-ref", "refs/heads", "--format=%(refname) %(objectname)")


def _seed_old(store31, daemon31, repo, work):
    (repo / "legacy.py").write_text(
        "import json, os, pathlib\n"
        "value = float(pathlib.Path('score').read_text())\n"
        "pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps({'passed':True,'metric':value}))\n"
    )
    git(repo, "add", "legacy.py")
    git(repo, "commit", "-m", "legacy oracle")
    for gid in ("closed", "running", "budget", "manual"):
        store31.create_goal(
            title=gid,
            objective="upgrade rehearsal",
            repo_root=repo,
            goal_id=gid,
            oracle_cmd="python3 legacy.py",
            target_metric=30,
            protected_paths=["legacy.py"],
            protected_hashes={
                "legacy.py": hashlib.sha256(
                    (repo / "legacy.py").read_bytes()
                ).hexdigest()
            },
        )
        store31.add_task(gid, subject="first", description="score", priority=1)
    store31.add_task("running", subject="second", description="finish", priority=2)
    calls = []
    for gid, score in (("closed", 31), ("running", 20)):
        tick = daemon31.run_tick(
            store31, gid, worktree_base=work, dispatch_fn=_work(score, calls)
        )
        assert tick["action"] == "promoted", tick
    assert calls == [31, 20]
    assert store31.get_goal("closed")["phase"] == "verified"
    assert store31.get_goal("running")["phase"] == "active"
    store31.add_evidence(
        goal_id="running", kind="oracle_receipt", summary="old independent score"
    )
    store31.update_goal_phase(
        "manual", expected_revision=1, phase="paused", blocked_code="manual_pause"
    )
    _, approval = store31.pause_with_approval(
        goal_id="budget",
        expected_revision=1,
        phase="paused_budget",
        blocked_code="budget_cap_reached",
        blocked_message="Pending historical decision",
        approval_kind="budget_increase",
        approval_title="Approve next round",
    )
    return approval["approval_id"]


def _assert_drained(control):
    for goal in control.list_goals():
        gid = goal["goal_id"]
        assert not control.has_inflight_attempts(gid)
        assert not control.has_open_auxiliary_reservation(gid)
        assert control.get_budget_snapshot(gid).total_reserved_usd == 0


def _attempt_old_apis(control, daemon31, approval_id, work, forbidden):
    def blocked(fn, *args, **kw):
        with pytest.raises(
            sqlite3.OperationalError, match="no such function: kapi_writer_version"
        ):
            fn(*args, **kw)

    goal = control.get_goal("running")
    task = control.list_ready_tasks("running")[0]
    blocked(
        control.reserve_attempt,
        goal_id="running",
        task_id=task["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.03,
    )
    blocked(
        daemon31.run_tick,
        control,
        "running",
        worktree_base=work,
        dispatch_fn=forbidden,
        oracle_fn=forbidden,
        replan_fn=forbidden,
    )
    blocked(
        control.update_goal_phase,
        "running",
        expected_revision=goal["revision"],
        phase="verified",
    )
    blocked(
        control.decide_approval,
        approval_id,
        decision="approved",
        resume_goal=True,
        add_total_budget_usd=5,
    )
    blocked(
        control.record_auxiliary_spend,
        goal_id="running",
        provider="provider",
        model="model",
        amount_usd=1.25,
    )


def test_real_31_daemon_migration_and_two_recovery_paths(legacy31, repo, tmp_path):
    Legacy, daemon31 = legacy31
    work = tmp_path / "work"
    path = tmp_path / "live.db"
    old = Legacy(path)
    approval_id = _seed_old(old, daemon31, repo, work)
    _assert_drained(old)
    expected_refs = _refs(repo)
    main = git(repo, "rev-parse", "main")
    saved = tmp_path / "pre.db"
    _backup(path, saved)
    bundle = tmp_path / "refs.bundle"
    git(repo, "bundle", "create", str(bundle), "--branches")
    git(repo, "bundle", "verify", str(bundle))
    calls = []

    def forbidden(*a, **kw):
        calls.append("unexpected")
        pytest.fail("no dispatch, replan or Oracle call expected")

    with closing(old._connect()) as stale:
        current = _compare_migration(path, stale, lambda: Legacy(path)._connect())
        frozen = _rows(stale)
        _attempt_old_apis(Legacy(path), daemon31, approval_id, work, forbidden)
        assert _rows(stale) == frozen
    for gid, phase in (
        ("closed", "verified"),
        ("manual", "paused"),
        ("budget", "paused_budget"),
    ):
        result = daemon.run_tick(
            current,
            gid,
            worktree_base=work,
            dispatch_fn=forbidden,
            oracle_fn=forbidden,
            replan_fn=forbidden,
        )
        assert result["action"] == "idle", result
        assert current.get_goal(gid)["phase"] == phase
    assert current.get_approval(approval_id)["status"] == "pending"
    assert current.get_goal("budget")["blocked_code"] == "budget_cap_reached"
    assert (
        digest.build_digest_data(current, "closed")["summary"]["verification"]
        == "legacy_unbound"
    )
    assert not calls and _refs(repo) == expected_refs
    with current._ro() as conn:
        assert _rows(conn) == frozen

    # Rollback with no business writes: restore the exact pre-upgrade DB and refs
    # in a separate directory; do not copy WAL files into a running installation.
    restored = tmp_path / "restore.db"
    _backup(saved, restored)
    restored_repo = tmp_path / "restore.git"
    subprocess.run(
        ["git", "clone", "--bare", str(bundle), str(restored_repo)],
        capture_output=True,
        check=True,
    )
    assert _refs(restored_repo) == expected_refs
    with closing(Legacy(restored)._connect()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        _exercise_writes(conn, allowed=True)
    _assert_drained(Legacy(restored))

    # Forward repair after real new writes: resume one remaining legacy task,
    # then link a new contract with a separate independent v2 final receipt.
    daemon.run_tick(
        current, "running", worktree_base=work, dispatch_fn=_work(35, calls)
    )
    assert current.get_goal("running")["phase"] == "verified"
    assert current.get_goal("running")["baseline"] is None and calls == [35]
    contract = preview(repo, write_scopes=["score"])
    profile = router.resolve_profile("deepseek")
    current.create_goal(
        goal_id="new",
        title="bound",
        objective="export",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        target_metric=30,
        parent_goal="closed",
        contract=contract,
        protected_paths=["judge.py"],
        profile_hash=router.profile_fingerprint(profile),
    )
    current.add_task(
        "new",
        subject="change",
        description="score",
        task_key="edit",
        scenario_ids=contract["scenario_ids"],
    )
    with pytest.raises(
        sqlite3.OperationalError, match="no such function: kapi_writer_version"
    ):
        daemon31.run_tick(
            Legacy(path),
            "new",
            worktree_base=work,
            dispatch_fn=forbidden,
            oracle_fn=forbidden,
            replan_fn=forbidden,
        )
    assert not current.list_attempts("new")
    current.start("new", current.plan_digest("new"), "authorized")
    daemon.run_tick(current, "new", worktree_base=work, dispatch_fn=_work(40, calls))
    assert current.get_goal("new")["phase"] == "active"
    daemon.run_tick(current, "new", worktree_base=work, dispatch_fn=forbidden)
    assert calls == [35, 40]
    _assert_drained(current)
    post = tmp_path / "post.db"
    _backup(path, post)
    post_bundle = tmp_path / "post.bundle"
    git(repo, "bundle", "create", str(post_bundle), "--branches")
    git(repo, "bundle", "verify", str(post_bundle))
    forward_repo = tmp_path / "forward.git"
    subprocess.run(
        ["git", "clone", "--bare", str(post_bundle), str(forward_repo)],
        capture_output=True,
        check=True,
    )
    assert _refs(forward_repo) == _refs(repo) != expected_refs
    after = store.KapiStore(post)
    _assert_drained(after)
    report = digest.build_digest_data(after, "new")
    assert report["summary"]["passed"] == report["summary"]["required"] == 2
    assert report["summary"]["delivery_sha"] == git(repo, "rev-parse", "kapi-v3/new")
    assert (
        report["goal"]["parent_goal"] == "closed"
        and report["goal"]["phase"] == "verified"
    )
    assert after.get_goal("closed")["policy_version"] == 31
    assert after.get_goal("new")["profile_hash"] == router.profile_fingerprint(profile)
    assert after.get_goal("new")["contract"] == contract
    for goal in after.list_goals():
        for cp in after.list_checkpoints(goal["goal_id"]):
            assert (
                git(forward_repo, "rev-parse", cp["commit_sha"] + "^{commit}")
                == cp["commit_sha"]
            )
    assert after.get_approval(approval_id)["status"] == "pending"
    assert git(repo, "rev-parse", "main") == main
    charges = {
        g["goal_id"]: after.get_budget_snapshot(g["goal_id"]).total_committed_usd
        for g in after.list_goals()
    }
    assert charges == {
        "closed": 0.02,
        "running": 0.04,
        "manual": 0,
        "budget": 0,
        "new": 0.02,
    }
    print(
        json.dumps(
            {
                "sqlite": sqlite3.sqlite_version,
                "source": SOURCE_31["store"],
                "main": main,
                "delivery": report["summary"]["delivery_sha"],
                "old_rows": {k: len(v) for k, v in frozen.items()},
                "charges": charges,
                "new_calls": calls,
                "unexpected": 0,
            },
            sort_keys=True,
        )
    )


def test_interrupted_old_attempt_and_new_daily_wait(legacy31, repo, tmp_path):
    """An isolated crash copy. It does not authorize a live mixed-version upgrade."""
    Legacy, _ = legacy31
    path = tmp_path / "crash.db"
    old = Legacy(path)
    gid = old.create_goal(
        title="interrupted",
        objective="reconcile",
        repo_root=repo,
        daily_budget_usd=0.03,
        total_budget_usd=1,
        oracle_cmd="python3 judge.py",
    )["goal_id"]
    task = old.add_task(gid, subject="stage", description="pending")
    attempt = old.reserve_attempt(
        goal_id=gid,
        task_id=task["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        estimated_max_usd=0.02,
    )
    aid = attempt["attempt_id"]
    old.mark_attempt_running(aid, attempt["lease_token"])
    current = store.KapiStore(path)
    assert current.get_attempt(aid)["status"] == "running"
    assert current.get_budget_snapshot(gid).total_reserved_usd == 0.02
    assert not current.list_ready_tasks(gid)

    def forbidden(*args, **kw):
        pytest.fail("migration and reconciliation must not launch a turn")

    for _ in range(2):
        current = store.KapiStore(path)
        daemon.reconcile_goal(
            current,
            gid,
            now_ts=attempt["lease_expires_at"] + 1,
            dispatch_fn=forbidden,
            oracle_runner=forbidden,
        )
    assert current.get_attempt(aid)["status"] == "timed_out"
    assert current.get_budget_snapshot(gid).total_committed_usd == 0.02
    assert current.get_budget_snapshot(gid).total_reserved_usd == 0
    assert len(current.list_attempts(gid)) == 1
    assert (
        len([r for r in current.list_ledger(gid) if r["entry_type"] == "settle"]) == 1
    )
    result = current.handle_budget_block(
        goal_id=gid,
        expected_revision=current.get_goal(gid)["revision"],
        estimated_needed_usd=0.02,
        action_key="retry",
    )
    assert result["action"] == "daily_wait"
    state = current.get_goal(gid)
    assert state["wait_kind"] and state["wait_id"] and state["wake_at"]
    assert store.KapiStore(path).get_goal(gid) == state
