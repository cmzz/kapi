"""Operator-visible daemon outcomes and read-only lease projections."""

import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from kapi.cli import main
from kapi.v3 import cli_v3, daemon, digest
from kapi.v3.store import ConflictError, KapiStore
from test_v3_continuity import _goal, _reserve


def _run(db, *options):
    return subprocess.run(
        [
            sys.executable, "-B", "-c",
            'import sys;sys.path.insert(0, "src");from kapi.cli import main;main()',
            "daemon", "--db", str(db), "run", *options,
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_real_exit_code_and_success_compatibility(tmp_path):
    db = tmp_path / "state.sqlite"
    idle = _run(db, "--once")
    assert idle.returncode == 0 and json.loads(idle.stdout) == {"ok": True, "ticks": []}
    missing = _run(db, "--goal-id", "missing", "--once")
    body = json.loads(missing.stdout)
    assert missing.returncode == 1 and body["ok"] is False
    assert body["ticks"][-1]["action"] == "tick_exception"
    assert "tick_exception" in missing.stderr
    assert not KapiStore(db).list_goals()


def test_startup_error_is_visible_without_a_tick(tmp_path, monkeypatch, capsys):
    store, gid = _goal(tmp_path)
    store.update_goal_phase(gid, expected_revision=1, phase="paused")

    def broken(*args, **kwargs):
        raise RuntimeError("private-provider-message")

    monkeypatch.setattr(daemon, "reconcile_goal", broken)
    with pytest.raises(SystemExit, match="1"):
        main(["daemon", "--db", str(store.db_path), "run", "--once"])
    captured = capsys.readouterr()
    assert "private-provider-message" not in captured.out + captured.err
    body = json.loads(captured.out)
    assert not body["ok"] and body["failure_count"] == 1
    assert body["ticks"][0]["action"] == "reconcile_exception"
    assert "reconcile_exception" in captured.err


def _mock_goals(monkeypatch, ids):
    goals = [{"goal_id": gid} for gid in ids]
    store = SimpleNamespace(list_goals=lambda **_: goals)
    monkeypatch.setattr(daemon, "reconcile_goal", lambda *a, **kw: {})
    monkeypatch.setattr(daemon.learning, "optional", lambda *a, **kw: None)
    return store


def test_service_reports_fault_without_interrupting_other_goals(monkeypatch):
    store = _mock_goals(monkeypatch, ["first", "second"])
    seen, failures = [], []

    def tick(store, gid, **kw):
        seen.append(gid)
        if len(seen) == 1:
            raise OSError("private transport detail")
        return {"ok": True, "goal_id": gid, "action": "idle"}

    class StopService(Exception):
        pass

    def sleep(_):
        assert len(failures) == 1 and failures[0]["goal_id"] == "first"
        if len(seen) == 4:
            raise StopService

    monkeypatch.setattr(daemon, "run_tick", tick)
    with pytest.raises(StopService):
        daemon.run_daemon(store, sleep_fn=sleep, on_failure=failures.append)
    assert "private transport detail" not in str(failures)
    assert seen == ["first", "second", "first", "second"]


@pytest.mark.parametrize("fault", [
    {"ok": False, "action": "provider_not_ready"},
    {"ok": True, "action": "config_error"},
])
def test_failure_outlives_the_bounded_result_buffer(monkeypatch, capsys, fault):
    store = _mock_goals(monkeypatch, [f"g{i}" for i in range(201)])
    monkeypatch.setattr(cli_v3, "_store_from_args", lambda _: store)
    monkeypatch.setattr(
        daemon, "run_tick",
        lambda _, gid, **kw: {
            "goal_id": gid,
            **(fault if gid == "g0" else {"ok": True, "action": "idle"}),
        },
    )
    with pytest.raises(SystemExit, match="1"):
        main(["daemon", "run", "--max-ticks", "1"])
    captured = capsys.readouterr()
    body = json.loads(captured.out)
    assert body["ok"] is False and body["failure_count"] == 1
    assert len(body["ticks"]) == 200 and all(t["ok"] for t in body["ticks"])
    assert fault["action"] in captured.err and "g0" in captured.err


def test_restart_observes_expiry_then_reclaims_exactly_once(tmp_path, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store, gid = _goal(tmp_path)
    a = _reserve(store, gid, 0, lease_ttl_sec=90, initial_lease_sec=20)
    aid, token = a["attempt_id"], a["lease_token"]
    store.mark_attempt_running(aid, token)
    renewed = store.renew_lease(aid, token, extend_sec=45, progress_digest="a" * 64)
    store = KapiStore(store.db_path)
    now[0] = a["lease_expires_at"]
    before = digest.build_digest_data(store, gid)
    attempt, = before["recent_attempts"]
    assert attempt["health"] == "lease_current"
    assert attempt["lease_expires_at"] == renewed["lease_expires_at"]
    assert attempt["dispatch_deadline"] == a["dispatch_deadline"]
    assert not daemon.reconcile_goal(store, gid)["actions"]
    now[0] = renewed["lease_expires_at"]
    expired = digest.build_digest_data(store, gid)
    attempt, = expired["recent_attempts"]
    assert attempt["status"] == "running" and attempt["health"] == "lease_expired"
    assert expired["summary"]["next_action"] == "reconcile"
    assert expired["summary"]["expired_leases"] == 1
    for render in (digest.render_digest_markdown, digest.render_dashboard_html):
        text = render(store, gid)
        assert "1 expired" in text and token not in text
    assert token not in json.dumps(expired)
    assert store.get_attempt(aid) == renewed
    assert len(daemon.reconcile_goal(store, gid)["actions"]) == 1
    assert not daemon.reconcile_goal(KapiStore(store.db_path), gid)["actions"]
    with pytest.raises(ConflictError):
        store.renew_lease(aid, token, progress_digest="b" * 64)
    after = digest.build_digest_data(store, gid)
    assert after["summary"]["expired_leases"] == 0
    assert after["summary"]["next_action"] == "daemon"
    assert after["recent_attempts"][0]["status"] == "timed_out"
    assert after["budget"]["total_committed_usd"] == 0
    assert len(store.list_ready_tasks(gid)) == 1


def test_verification_lease_supersedes_the_worker_deadline(tmp_path, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store, gid = _goal(tmp_path)
    a = _reserve(store, gid, 0, lease_ttl_sec=10)
    aid = a["attempt_id"]
    store.record_attempt_committed(
        attempt_id=aid, lease_token=a["lease_token"], candidate_commit="a" * 40,
        artifact_hash="b" * 64, actual_usd=0,
    )
    token = store.claim_attempt_for_verification(aid, verify_lease_sec=30)
    now[0] += 11
    att, = digest.build_digest_data(store, gid)["recent_attempts"]
    assert att["health"] == "lease_current" and "dispatch_deadline" not in att
    assert store.release_verification_lease(aid, token)
    current = digest.build_digest_data(store, gid)
    assert current["recent_attempts"][0]["health"] == "lease_expired"
    assert token not in json.dumps(current)


def test_old_reservation_visible_outside_recent_activity(tmp_path, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store, gid = _goal(tmp_path)
    first = _reserve(store, gid, 0, lease_ttl_sec=5)
    for _ in range(20):
        now[0] += 1
        task = store.add_task(gid, subject="Review", description="Review", kind="verify")
        store.reserve_attempt(
            goal_id=gid, task_id=task["task_id"], provider="test", model="test",
            estimated_max_usd=0, lease_ttl_sec=60,
        )
    data = digest.build_digest_data(store, gid)
    assert len(data["recent_attempts"]) == 20
    assert all(a["health"] == "lease_current" for a in data["recent_attempts"])
    assert data["summary"]["expired_leases"] == 1
    assert data["summary"]["lease_expires_at"] == first["lease_expires_at"]
    assert data["summary"]["next_action"] == "reconcile"
    assert store.get_attempt(first["attempt_id"])["status"] == "reserved"
