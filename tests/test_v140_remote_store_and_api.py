"""Tests for Kapi v1.4.0 Task 1.1 — Lazy remote_submissions store, scheduler heartbeat & v1 Control Plane API."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import always_on as _ao
from kapi.v3 import control_plane as _cp
from kapi.v3 import policy as _policy
from kapi.v3.store import ConflictError, KapiStore, _SCHEMA_SQL

DDL_31 = "4dae9c01323a13200ec624b844e84dfff49663a49515cc9b620cf65f2051f178"


def _http(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read().decode("utf-8")


def _make_goal(store: KapiStore, tmp_path: Path, title: str = "Remote Goal") -> dict[str, Any]:
    return store.create_goal(
        title=title,
        objective="Verify remote submission persistence",
        repo_root=tmp_path,
        oracle_cmd="python3 -c 'print(1)'",
        protected_paths=["o.py"],
        protected_hashes={"o.py": "abc"},
        generator_profile="agy",
        verifier_profile="codex",
        budget_policy="observe",
    )


def test_ddl_31_preserved_and_lazy_remote_submissions_table(tmp_path: Path) -> None:
    # _SCHEMA_SQL must remain byte-for-byte identical to DDL_31
    assert hashlib.sha256(_SCHEMA_SQL.encode()).hexdigest() == DDL_31

    db_path = tmp_path / "legacy_check.db"
    store = KapiStore(db_path)

    # Opening DB read-only without any _tx() write must NOT create remote_submissions
    with store._ro() as conn:
        assert store._has_remote_tables_in_conn(conn) is False
    assert store.get_remote_submission("sub-missing") is None
    assert store.list_remote_submissions() == []
    assert store.check_remote_submission(submission_id="sub-missing", payload_digest="dig-1") is None

    # After a write transaction, remote_submissions + writer-version triggers are lazily installed
    goal = _make_goal(store, tmp_path)
    with store._ro() as conn:
        assert store._has_remote_tables_in_conn(conn) is True
        trigs = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='remote_submissions'"
            ).fetchall()
        }
        expected_trigs = {
            f"writer{_policy.WRITER_VERSION}_remote_submissions_{op}"
            for op in ("INSERT", "UPDATE", "DELETE")
        }
        assert expected_trigs.issubset(trigs)

    # Raw legacy sqlite3 connection (without kapi_writer_version fn) cannot mutate remote_submissions
    with closing(sqlite3.connect(db_path)) as raw_conn:
        with pytest.raises(sqlite3.OperationalError, match="no such function: kapi_writer_version"):
            raw_conn.execute(
                """
                INSERT INTO remote_submissions
                    (submission_id, payload_digest, source_node, repo_canonical_key, base_sha, goal_id, created_at)
                VALUES ('sub-raw', 'd', 'laptop', 'repo', 'sha', ?, 1.0)
                """,
                (goal["goal_id"],),
            )


def test_remote_submission_idempotent_replay_and_digest_conflict(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "remote.db")
    goal = _make_goal(store, tmp_path)
    gid = goal["goal_id"]

    # Empty validation fails closed
    with pytest.raises(ValueError):
        store.check_remote_submission(submission_id="", payload_digest="sha256:aaa")
    with pytest.raises(ValueError):
        store.check_remote_submission(submission_id="sub-1", payload_digest="  ")
    with pytest.raises(ValueError):
        store.record_remote_submission(
            submission_id="",
            payload_digest="sha256:aaa",
            source_node="laptop",
            repo_canonical_key="github.com/org/repo",
            base_sha="deadbeef",
            goal_id=gid,
        )

    # First record returns replayed=False
    rec1 = store.record_remote_submission(
        submission_id="sub-001",
        payload_digest="sha256:aaa",
        source_node="macbook-pro",
        repo_canonical_key="github.com/org/repo",
        base_sha="1111111111111111",
        goal_id=gid,
    )
    assert rec1["replayed"] is False
    assert rec1["goal_id"] == gid
    assert rec1["submission_id"] == "sub-001"

    # check_remote_submission with matching digest returns replayed=True
    chk = store.check_remote_submission(submission_id="sub-001", payload_digest="sha256:aaa")
    assert chk is not None and chk["replayed"] is True and chk["goal_id"] == gid

    # Replay record_remote_submission with identical digest returns existing row with replayed=True
    rec2 = store.record_remote_submission(
        submission_id="sub-001",
        payload_digest="sha256:aaa",
        source_node="macbook-pro",
        repo_canonical_key="github.com/org/repo",
        base_sha="1111111111111111",
        goal_id=gid,
    )
    assert rec2["replayed"] is True
    assert rec2["goal_id"] == gid
    assert rec2["created_at"] == rec1["created_at"]

    # Different payload_digest raises ConflictError on both check and record
    with pytest.raises(ConflictError, match="remote_submission_digest_conflict:sub-001"):
        store.check_remote_submission(submission_id="sub-001", payload_digest="sha256:bbb")
    with pytest.raises(ConflictError, match="remote_submission_digest_conflict:sub-001"):
        store.record_remote_submission(
            submission_id="sub-001",
            payload_digest="sha256:bbb",
            source_node="macbook-pro",
            repo_canonical_key="github.com/org/repo",
            base_sha="2222222222222222",
            goal_id=gid,
        )

    # get & list return persisted record
    fetched = store.get_remote_submission("sub-001")
    assert fetched is not None and fetched["goal_id"] == gid
    listed = store.list_remote_submissions(limit=10)
    assert len(listed) == 1 and listed[0]["submission_id"] == "sub-001"


def test_scheduler_heartbeat_states_and_atomic_permissions(tmp_path: Path) -> None:
    db_path = tmp_path / "node.db"
    hb_path = _ao.heartbeat_path_for_db(db_path)
    assert hb_path == db_path.resolve().parent / "node.heartbeat.json"

    # 1. Missing heartbeat -> remote_scheduler_not_running
    st_missing = _ao.read_scheduler_heartbeat(db_path, now_ts=1000.0)
    assert st_missing["alive"] is False
    assert st_missing["reason"] == "remote_scheduler_not_running"
    assert st_missing["age_sec"] is None
    assert st_missing["heartbeat"] is None

    # 2. Corrupt JSON -> remote_scheduler_not_running
    hb_path.write_text("{corrupt", encoding="utf-8")
    st_corrupt = _ao.read_scheduler_heartbeat(db_path, now_ts=1000.0)
    assert st_corrupt["alive"] is False
    assert st_corrupt["reason"] == "remote_scheduler_not_running"

    # 3. http_only mode -> remote_scheduler_http_only
    written = _ao.write_scheduler_heartbeat(
        db_path, mode="http_only", poll_sec=5.0, active_goals=0, now_ts=1000.0
    )
    assert written == hb_path
    assert (hb_path.stat().st_mode & 0o777) == 0o600
    st_http = _ao.read_scheduler_heartbeat(db_path, now_ts=1002.0)
    assert st_http["alive"] is False
    assert st_http["reason"] == "remote_scheduler_http_only"
    assert st_http["age_sec"] == 2.0

    # 4. Stale serve heartbeat -> remote_scheduler_stale (default threshold max(30, 3*poll_sec))
    _ao.write_scheduler_heartbeat(
        db_path, mode="serve", poll_sec=5.0, active_goals=1, now_ts=1000.0
    )
    st_stale = _ao.read_scheduler_heartbeat(db_path, now_ts=1040.0)
    assert st_stale["alive"] is False
    assert st_stale["reason"] == "remote_scheduler_stale"
    assert st_stale["age_sec"] == 40.0

    # Custom poll_sec=20.0 -> default threshold 60s -> age 45s is alive, age 65s is stale
    _ao.write_scheduler_heartbeat(
        db_path, mode="serve", poll_sec=20.0, active_goals=2, now_ts=1000.0
    )
    assert _ao.read_scheduler_heartbeat(db_path, now_ts=1045.0)["alive"] is True
    assert _ao.read_scheduler_heartbeat(db_path, now_ts=1065.0)["reason"] == "remote_scheduler_stale"

    # 5. Fresh serve heartbeat -> alive=True, reason="ok"
    st_ok = _ao.read_scheduler_heartbeat(db_path, now_ts=1005.0)
    assert st_ok["alive"] is True
    assert st_ok["reason"] == "ok"
    assert st_ok["age_sec"] == 5.0
    assert st_ok["heartbeat"]["mode"] == "serve"
    assert st_ok["heartbeat"]["active_goals"] == 2

    # 6. Clear removes heartbeat cleanly
    _ao.clear_scheduler_heartbeat(db_path)
    assert not hb_path.exists()
    _ao.clear_scheduler_heartbeat(db_path)  # idempotent missing_ok


def test_run_always_on_server_writes_and_clears_heartbeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = KapiStore(tmp_path / "srv_hb.db")
    seen_in_daemon: list[dict[str, Any]] = []
    seen_progress: list[dict[str, Any]] = []

    def fake_run_daemon(st, *, on_progress=None, **kwargs):
        # Heartbeat must already be written with mode="serve" when daemon starts
        seen_in_daemon.append(_ao.read_scheduler_heartbeat(st.db_path))
        if on_progress is not None:
            on_progress({"goal_id": "g1", "action": "tick"})
        seen_in_daemon.append(_ao.read_scheduler_heartbeat(st.db_path))
        return []

    monkeypatch.setattr(_ao._daemon, "run_daemon", fake_run_daemon)
    _ao.run_always_on_server(
        store,
        bind="127.0.0.1",
        port=0,
        token="k" * 32,
        run_scheduler=True,
        poll_sec=5.0,
        on_progress=seen_progress.append,
    )
    assert len(seen_in_daemon) == 2
    assert all(s["alive"] is True and s["reason"] == "ok" for s in seen_in_daemon)
    assert len(seen_progress) == 1
    # Cleared in finally
    assert not _ao.heartbeat_path_for_db(store.db_path).exists()

    # Also verify http_only mode writes mode="http_only" heartbeat on start and clears in finally
    seen_http_only: list[dict[str, Any]] = []

    class _FakeServer:
        server_address = ("127.0.0.1", 18765)

        def serve_forever(self) -> None:
            seen_http_only.append(_ao.read_scheduler_heartbeat(store.db_path))

        def server_close(self) -> None:
            return

    monkeypatch.setattr(_ao._control_plane, "make_control_plane_server", lambda *a, **kw: _FakeServer())
    _ao.run_always_on_server(
        store,
        bind="127.0.0.1",
        port=0,
        token="k" * 32,
        run_scheduler=False,
        poll_sec=5.0,
    )
    assert len(seen_http_only) == 1
    assert seen_http_only[0]["alive"] is False
    assert seen_http_only[0]["reason"] == "remote_scheduler_http_only"
    assert not _ao.heartbeat_path_for_db(store.db_path).exists()


def test_v1_node_capabilities_and_goals_submit_endpoints(tmp_path: Path) -> None:
    store = KapiStore(tmp_path / "v1_cp.db")
    goal = _make_goal(store, tmp_path, title="Existing Goal")

    # Start with a fresh serve heartbeat so capabilities reports alive=True
    _ao.write_scheduler_heartbeat(store.db_path, mode="serve", poll_sec=5.0, active_goals=1)

    state: dict[str, Any] = {"scheduler_alive": True}

    def fake_submit(payload: dict[str, Any]) -> dict[str, Any]:
        if not state["scheduler_alive"]:
            raise RuntimeError("remote_scheduler_not_running")
        sid = str(payload.get("submission_id") or "")
        dig = str(payload.get("payload_digest") or "")
        if not sid or not dig:
            raise ValueError("missing submission_id or payload_digest")
        rec = store.record_remote_submission(
            submission_id=sid,
            payload_digest=dig,
            source_node=str(payload.get("source_node") or "laptop"),
            repo_canonical_key=str(payload.get("repo_canonical_key") or "repo-key"),
            base_sha=str(payload.get("base_sha") or "abc123"),
            goal_id=goal["goal_id"],
        )
        return {
            "ok": True,
            "goal_id": rec["goal_id"],
            "submission_id": rec["submission_id"],
            "replayed": rec["replayed"],
        }

    token = "kapi-v140-test-bearer-token-0123456789abcdef"
    srv = _cp.make_control_plane_server(
        store,
        host="127.0.0.1",
        port=0,
        token=token,
        submit_handler=fake_submit,
    )
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # 1. /health stays minimal with zero leaks
        code, _, raw = _http(f"{base}/health")
        assert code == 200
        health = json.loads(raw)
        assert set(health.keys()) == {"ok", "version"}

        # 2. GET /api/v1/node/capabilities requires Bearer auth
        assert _http(f"{base}/api/v1/node/capabilities")[0] == 401
        assert _http(
            f"{base}/api/v1/node/capabilities",
            headers={"Authorization": "Bearer wrong-token"},
        )[0] == 401

        auth_hdr = {"Authorization": f"Bearer {token}"}
        code, _, raw = _http(f"{base}/api/v1/node/capabilities", headers=auth_hdr)
        assert code == 200, raw
        caps = json.loads(raw)
        assert caps["ok"] is True
        assert caps["goals_count"] == 1
        assert caps["scheduler"]["alive"] is True
        assert caps["scheduler"]["reason"] == "ok"
        assert isinstance(caps["profiles"], list) and len(caps["profiles"]) > 0
        # Zero secret / api_key / env leaks in profiles
        for prof in caps["profiles"]:
            assert set(prof.keys()) == {"name", "vendor", "tier", "adapter"}
            assert "api_key_env" not in prof
            assert "passthrough_env" not in prof

        # 3. POST /api/v1/goals/submit auth & CSRF checks
        payload = {
            "submission_id": "sub-http-001",
            "payload_digest": "sha256:1111",
            "source_node": "macbook",
            "repo_canonical_key": "github.com/org/kapi",
            "base_sha": "deadbeef01",
        }
        # 401 unauth
        assert _http(
            f"{base}/api/v1/goals/submit",
            method="POST",
            headers={"Content-Type": "application/json", "X-Kapi-Action": "1"},
            body=payload,
        )[0] == 401
        # 403 missing CSRF header
        assert _http(
            f"{base}/api/v1/goals/submit",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/json"},
            body=payload,
        )[0] == 403

        post_hdr = {**auth_hdr, "Content-Type": "application/json", "X-Kapi-Action": "1"}

        # 4. 200 accept & idempotent replay
        c1, _, r1 = _http(f"{base}/api/v1/goals/submit", method="POST", headers=post_hdr, body=payload)
        assert c1 == 200, r1
        j1 = json.loads(r1)
        assert j1["ok"] is True and j1["goal_id"] == goal["goal_id"] and j1["replayed"] is False

        c2, _, r2 = _http(f"{base}/api/v1/goals/submit", method="POST", headers=post_hdr, body=payload)
        assert c2 == 200, r2
        j2 = json.loads(r2)
        assert j2["ok"] is True and j2["goal_id"] == goal["goal_id"] and j2["replayed"] is True

        # 5. 409 conflict on same submission_id with different payload_digest
        c_conf, _, r_conf = _http(
            f"{base}/api/v1/goals/submit",
            method="POST",
            headers=post_hdr,
            body={**payload, "payload_digest": "sha256:9999"},
        )
        assert c_conf == 409, r_conf
        assert "remote_submission_digest_conflict" in r_conf

        # 6. 400 bad request on ValueError
        c_bad, _, _ = _http(
            f"{base}/api/v1/goals/submit",
            method="POST",
            headers=post_hdr,
            body={"submission_id": "", "payload_digest": ""},
        )
        assert c_bad == 400

        # 7. 503 service unavailable when scheduler is not running
        state["scheduler_alive"] = False
        c_503, _, r_503 = _http(
            f"{base}/api/v1/goals/submit",
            method="POST",
            headers=post_hdr,
            body={**payload, "submission_id": "sub-http-002"},
        )
        assert c_503 == 503, r_503
        assert "remote_scheduler_not_running" in r_503
    finally:
        srv.shutdown()
        srv.server_close()
