"""End-to-end tests for Kapi v2.0.0 Wave 4: MiniMax T1 Control Plane & kapi bench."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import bench as _bench
from kapi.v3 import constraints as _constraints
from kapi.v3 import digest as _digest
from kapi.v3 import hub as _hub
from kapi.v3 import mcp_server as _mcp
from kapi.v3.store import ConflictError, KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _setup_goal(tmp_path: Path) -> tuple[KapiStore, dict[str, Any], Path]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    db = tmp_path / "goals.db"
    store = KapiStore(db)
    goal = store.create_goal(
        title="T1 Meta-Harness Control Plane",
        objective="Test local blocking, constraints ledger, workbench, and incremental digest",
        repo_root=repo,
        base_branch="main",
        oracle_cmd="true",
        protected_paths=[],
        generator_profile="codex",
        verifier_profile="claude",
        budget_policy="observe",
        max_concurrency=2,
    )
    return store, goal, db


def test_task_local_blocking_releases_sibling_slots_and_requeue_restores(tmp_path: Path) -> None:
    store, goal, _ = _setup_goal(tmp_path)
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="Task 1", write_scopes=["a.py"])
    t2 = store.add_task(gid, subject="T2", description="Task 2", write_scopes=["b.py"])
    t3 = store.add_task(gid, subject="T3", description="Depends on T1", depends_on=[t1["task_id"]], write_scopes=["c.py"])

    blk = store.block_task_locally(gid, t1["task_id"], kind="task_decision", title="Clarify T1 DTO")
    assert blk["ok"] is True and blk["scope"] == "task"

    # Goal stays active; T1 & its dependent T3 are blocked, while independent sibling T2 stays ready!
    assert store.get_goal(gid)["phase"] == "active"
    ready_ids = [t["task_id"] for t in store.list_ready_tasks(gid)]
    assert t1["task_id"] not in ready_ids
    assert t3["task_id"] not in ready_ids
    assert t2["task_id"] in ready_ids

    # CAS-protected requeue clears the task-scoped approval and makes T1 ready again
    cur_rev = int(store.get_goal(gid)["revision"])
    with pytest.raises(ConflictError):
        store.requeue_task(gid, t1["task_id"], expected_revision=cur_rev + 99)

    rq = store.requeue_task(gid, t1["task_id"], expected_revision=cur_rev, reason="clarified")
    assert rq["ok"] is True
    assert blk["approval_id"] in rq["resolved_approvals"]
    assert t1["task_id"] in [t["task_id"] for t in store.list_ready_tasks(gid)]


def test_working_state_constraints_ledger_supersede_close_and_500_token_cap(tmp_path: Path) -> None:
    store, goal, _ = _setup_goal(tmp_path)
    gid = goal["goal_id"]
    c1 = store.add_constraint(gid, body="Keep REST response flat.", invalidation_condition="v3 API")
    c2 = store.add_constraint(
        gid,
        body="Nest repository under {repository: Repo} per updated design.",
        supersedes_id=c1["constraint_id"],
    )
    active = store.list_constraints(gid, active_only=True)
    assert [c["constraint_id"] for c in active] == [c2["constraint_id"]]

    c3 = store.add_constraint(gid, body="Temporary debug flag enabled.")
    store.close_constraint(gid, c3["constraint_id"], reason="no_longer_needed")
    assert [c["constraint_id"] for c in store.list_constraints(gid, active_only=True)] == [c2["constraint_id"]]

    for i in range(15):
        store.add_constraint(gid, body=f"Constraint {i}: " + ("preserve strict zero-trust oracle boundary " * 6))
    with store._tx() as conn:
        tail = _constraints.render_constraints_tail(conn, gid, max_tokens=500)
    assert tail["tokens"] <= 500
    assert tail["truncated"] is True
    assert "Working-State Constraints" in tail["text"]


def test_incremental_digest_and_mcp_goal_status_since_cursor(tmp_path: Path) -> None:
    store, goal, db = _setup_goal(tmp_path)
    gid = goal["goal_id"]

    d1 = _digest.build_incremental_digest(store, gid)
    assert d1["incremental"] is False
    assert len(d1["prefix_hash"]) == 16
    assert ":" in d1["cursor"]
    assert d1["refs"]["goal_id"] == gid

    # Same cursor -> unchanged=True, zero new events
    d2 = _digest.build_incremental_digest(store, gid, since=d1["cursor"])
    assert d2["incremental"] is True
    assert d2["unchanged"] is True
    assert d2["prefix_hash"] == d1["prefix_hash"]
    assert d2["delta"]["events"] == []

    # Mutate constraint -> new event appears in delta while prefix_hash stays identical!
    c = store.add_constraint(gid, body="Use strict schema validation.")
    d3 = _digest.build_incremental_digest(store, gid, since=d1["cursor"])
    assert d3["unchanged"] is False
    assert d3["prefix_hash"] == d1["prefix_hash"]
    assert c["constraint_id"] in d3["refs"]["active_constraint_ids"]
    assert any(ev["kind"] == "goal.constraint_added" for ev in d3["delta"]["events"])

    # MCP kapi_goal_status supports since cursor without adding any silent approval tool
    mcp_res = _mcp._tool_goal_status({"goal_id": gid, "since": d1["cursor"]}, db_path=db)
    payload = json.loads(mcp_res["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["digest"]["incremental"] is True
    assert payload["digest"]["prefix_hash"] == d1["prefix_hash"]


def test_hub_shared_dag_workbench_cas_endpoints(tmp_path: Path) -> None:
    store, goal, db = _setup_goal(tmp_path)
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="Original desc", write_scopes=["a.py"])
    store.block_task_locally(gid, t1["task_id"], kind="task_decision", title="Blocked T1")

    token = "wb-test-token-1234567890abcdef1234"
    srv = _hub.make_hub_server(
        host="127.0.0.1",
        port=0,
        token=token,
        local_stores=[db],
        include_remote=False,
    )
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        def _req(
            method: str, path: str, body: dict[str, Any] | None = None, *, csrf: bool = True
        ) -> tuple[int, dict[str, Any]]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            hdrs = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            if csrf:
                hdrs["X-Kapi-Action"] = "1"
            r = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=data,
                headers=hdrs,
                method=method,
            )
            try:
                with urllib.request.urlopen(r, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        st, wb = _req("GET", f"/api/v1/workbench/{gid}")
        assert st == 200 and wb["ok"] is True
        assert wb["goal_id"] == gid and len(wb["tasks"]) == 1
        rev = wb["goal_revision"]
        crev = wb["constraints_revision"]

        # Add constraint via workbench (with CAS expected_constraints_revision) + reject null body
        st_null, _ = _req("POST", f"/api/v1/workbench/{gid}/constraints", {"body": None, "expected_revision": rev, "expected_constraints_revision": crev})
        assert st_null == 400
        st, c_res = _req(
            "POST",
            f"/api/v1/workbench/{gid}/constraints",
            {"body": "Keep endpoints CAS-protected.", "expected_revision": rev, "expected_constraints_revision": crev},
        )
        assert st == 200 and c_res["ok"] is True
        cid = c_res["constraint"]["constraint_id"]
        # P1-3: Adding a constraint MUST bump constraints_revision while keeping goal_revision intact so in-flight workers are never aborted!
        assert c_res["constraint"]["goal_revision"] == rev
        assert c_res["constraint"]["constraints_revision"] == crev + 1
        rev_after_c = rev

        # Concurrent CAS mutation with stale constraints_revision -> 409 Conflict!
        st_stale_c, _ = _req(
            "POST",
            f"/api/v1/workbench/{gid}/constraints",
            {"body": "Contradictory replace", "supersedes_id": cid, "expected_revision": rev, "expected_constraints_revision": crev},
        )
        assert st_stale_c == 409

        # Stale CAS revision -> 409 Conflict
        st_bad, _ = _req(
            "POST",
            f"/api/v1/workbench/{gid}/task/edit",
            {"task_id": t1["task_id"], "expected_revision": rev_after_c + 50, "action": "requeue"},
        )
        assert st_bad == 409

        # Valid CAS requeue -> 200 OK
        st_ok, rq = _req(
            "POST",
            f"/api/v1/workbench/{gid}/task/edit",
            {"task_id": t1["task_id"], "expected_revision": rev_after_c, "action": "requeue", "reason": "unblocked"},
        )
        assert st_ok == 200 and rq["ok"] is True
        new_rev = rq["goal_revision"]

        # Missing, null, float, or string expected_constraints_revision / expected_revision MUST be rejected (400) for both add & close
        for bad_payload in (
            {"body": "No goal rev", "expected_constraints_revision": crev + 1},
            {"body": "Null goal rev", "expected_revision": None, "expected_constraints_revision": crev + 1},
            {"action": "close", "constraint_id": cid, "reason": "done", "expected_constraints_revision": crev + 1},
            {"action": "close", "constraint_id": cid, "reason": "done", "expected_revision": None, "expected_constraints_revision": crev + 1},
            {"action": "close", "constraint_id": cid, "reason": "done", "expected_revision": new_rev},
            {"action": "close", "constraint_id": cid, "reason": "done", "expected_revision": new_rev, "expected_constraints_revision": 1.9},
            {"action": "close", "constraint_id": cid, "reason": "done", "expected_revision": new_rev, "expected_constraints_revision": "1"},
            {"action": "close", "constraint_id": cid, "reason": "done", "expected_revision": 1.5, "expected_constraints_revision": crev + 1},
        ):
            st_bad_cas, _ = _req("POST", f"/api/v1/workbench/{gid}/constraints", bad_payload)
            assert st_bad_cas == 400
        st_bad_edit_f, _ = _req("POST", f"/api/v1/workbench/{gid}/task/edit", {"task_id": t1["task_id"], "expected_revision": 1.9, "action": "requeue"})
        assert st_bad_edit_f == 400

        # Close constraint via workbench with updated CAS revision
        st_cl, cl = _req(
            "POST",
            f"/api/v1/workbench/{gid}/constraints",
            {
                "action": "close",
                "constraint_id": cid,
                "reason": "done",
                "expected_revision": new_rev,
                "expected_constraints_revision": crev + 1,
            },
        )
        assert st_cl == 200 and cl["constraint"]["status"] == "closed"
    finally:
        srv.shutdown()
        srv.server_close()


def test_kapi_bench_diagnostic_slice_passes() -> None:
    res = _bench.run_benchmark_slice()
    assert res["ok"] is True
    assert res["passed"] is True, res
    assert res["failed"] == 0
    assert res["total"] >= 7


def test_codex_audit_p1_regressions_quota_reserve_requeue_pagination_and_rpc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit empirical regression tests for Codex Round-1 P1-01..P1-07."""
    import io
    import time
    from kapi.v3 import daemon as _daemon
    from kapi.v3 import providers as _prov
    from kapi.v3 import router as _router

    store, goal, db = _setup_goal(tmp_path)
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="T1", description="Task 1", write_scopes=["a.py"])
    t2 = store.add_task(gid, subject="T2", description="Task 2", write_scopes=["b.py"])

    # P1-03: Task-local block on T1 MUST still permit reserve_attempt on independent sibling T2!
    store.block_task_locally(gid, t1["task_id"], kind="task_decision", title="Need input on T1")
    with store._tx() as conn:
        conn.execute("UPDATE goals SET contract_json = '{}', start_key = 'sk-1' WHERE goal_id = ?", (gid,))
    att_t2 = store.reserve_attempt(
        goal_id=gid,
        task_id=t2["task_id"],
        provider="codex",
        model="gpt-6.3-astra",
        estimated_max_usd=0.5,
    )
    assert att_t2["task_id"] == t2["task_id"]
    # Round-2 P1-03: mark_attempt_running + dispatch_owned MUST ALSO succeed for sibling T2 while T1 is locally blocked!
    store.mark_attempt_running(att_t2["attempt_id"], att_t2["lease_token"])
    assert store.dispatch_owned(att_t2["attempt_id"], att_t2["lease_token"]) is True

    # P1-04: requeue_task MUST reject active/owned task T2 while its attempt is reserved!
    cur_rev = int(store.get_goal(gid)["revision"])
    with pytest.raises(ConflictError):
        store.requeue_task(gid, t2["task_id"], expected_revision=cur_rev)

    # P1-01: Quota parking settles cleanly via store.park_goal_quota_wait + auto-resumes when wake_at passes!
    future_reset = time.time() + 3600
    parked = store.park_goal_quota_wait(
        gid,
        attempt_id=att_t2["attempt_id"],
        reason="provider_quota_reset_in_3600s",
        actual_usd=0.0,
        usage_source="zero_token_auth_error",
        reset_at=future_reset,
        provider="codex",
    )
    assert parked["ok"] is True and store.get_goal(gid)["wait_kind"] == "quota"
    tick_wait = _daemon.run_tick(store, gid)
    assert tick_wait["action"] == "quota_wait"

    # Past wake_at clears quota wait cleanly
    with store._tx() as conn:
        conn.execute("UPDATE goals SET wake_at = ? WHERE goal_id = ?", (time.time() - 5, gid))
    assert store.clear_due_quota_wait(gid) is True
    assert store.get_goal(gid)["wait_kind"] is None

    # P1-05: Incremental digest with >100 events NEVER skips events (returns ascending after since, advances cursor only through delivered)
    with store._tx() as conn:
        for i in range(105):
            store._append_event(conn, gid, "test.burst", {"i": i})
    d_page1 = _digest.build_incremental_digest(store, gid, since="1:1", event_limit=50)
    assert len(d_page1["delta"]["events"]) == 50
    assert d_page1["has_more"] is True
    first_seq = d_page1["delta"]["events"][0]["seq"]
    last_seq = d_page1["delta"]["events"][-1]["seq"]
    assert first_seq == 2 and last_seq == 51
    assert d_page1["cursor"].startswith("51:")

    # P1-06: JSON-RPC transport handles server-initiated request with SAME id without confusing it for client response!
    class _BidiProc:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []
            self._incoming = [
                {"jsonrpc": "2.0", "id": 1, "method": "session/request_permission", "params": {"tool": "bash"}},
                {"jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn"}},
            ]
            self.stdin = self
            self.stdout = self
            self.stderr = io.StringIO("")

        def write(self, data: str) -> int:
            self.sent.append(json.loads(data))
            return len(data)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

        def readline(self) -> str:
            return (json.dumps(self._incoming.pop(0)) + "\n") if self._incoming else ""

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    bp = _BidiProc()
    with _prov.AcpStdioClient(["agy", "acp"], popen_fn=lambda *a, **kw: bp) as cli:
        res = cli.request(
            "session/prompt",
            {"sessionId": "s1"},
            on_server_request=lambda m: {"outcome": "approved"},
        )
        assert res == {"stopReason": "end_turn"}
        assert any(f.get("id") == 1 and f.get("result") == {"outcome": "approved"} for f in bp.sent)

    # P1-07: Real production daemon dispatch rejects openai_compat coding generator BEFORE reserving attempt
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-dummy-test-value")
    store2, goal2, _ = _setup_goal(tmp_path / "p107")
    g2 = store2.create_goal(
        title="HTTP Coding Blocked",
        objective="Should refuse openai_compat coding dispatch",
        repo_root=Path(goal2["repo_root"]),
        base_branch="main",
        oracle_cmd="false",
        protected_paths=[],
        generator_profile="deepseek",
        verifier_profile="codex",
        budget_policy="observe",
    )
    store2.add_task(g2["goal_id"], subject="Edit", description="Edit file", write_scopes=["a.py"])
    tick_http = _daemon.run_tick(store2, g2["goal_id"], dispatch_fn=_router.dispatch_profile)
    if tick_http.get("action") == "baseline_measured":
        tick_http = _daemon.run_tick(store2, g2["goal_id"], dispatch_fn=_router.dispatch_profile)
    assert tick_http["ok"] is False and "http_coding_loop_removed" in tick_http["error"], tick_http
    assert store2.list_attempts(g2["goal_id"]) == []  # Zero wasted reservation!

    # Buro P1-8: Exact 11x170-char constraints truncation NEVER overflows 500 tokens
    for i in range(11):
        store2.add_constraint(g2["goal_id"], body=f"C{i:02d} " + ("x" * 165))
    with store2._ro() as ro_conn:
        tail = _constraints.render_constraints_tail(ro_conn, g2["goal_id"], max_tokens=500)
    assert tail["truncated"] is True and tail["tokens"] <= 500

    # Buro P1-9: Secret scanning rejects API keys in constraints + double supersede rejected
    with pytest.raises(ValueError, match="constraint_contains_secrets"):
        store2.add_constraint(g2["goal_id"], body="Use sk-1234567890abcdef1234567890abcdef")
    base_c = store2.add_constraint(g2["goal_id"], body="Original rule")
    store2.add_constraint(g2["goal_id"], body="Replacement A", supersedes_id=base_c["constraint_id"])
    with pytest.raises(ValueError, match="constraint_already_superseded_or_closed"):
        store2.add_constraint(g2["goal_id"], body="Replacement B", supersedes_id=base_c["constraint_id"])

    # Codex Round-2 P1-07: HTTP 429 with ANY non-empty usage dict (cached_tokens / string tokens) MUST fail closed (not $0.00)!
    from dataclasses import replace as _replace
    http_p = _replace(_router.resolve_profile("deepseek"), api_key_env="")
    for bad_usage in ({"cached_tokens": 1000}, {"prompt_tokens": "100"}):
        def _err_429(req, timeout=None, _u=bad_usage):
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", hdrs={}, fp=io.BytesIO(json.dumps({"error": "rate", "usage": _u}).encode())
            )
        r_429 = _router.dispatch_profile(http_p, prompt="hi", cwd=tmp_path, enable_tools=False, http_opener=_err_429)
        assert r_429.pre_inference_auth_failure is False and r_429.actual_usd is None

    # Codex Round-2 P1-06: Real OS pipe multi-frame write + partial-line deadline
    import os as _os
    r_fd, w_fd = _os.pipe()
    try:
        _os.write(
            w_fd,
            (
                json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"n": 1}}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}) + "\n"
            ).encode(),
        )
        r_f = _os.fdopen(r_fd, "r", encoding="utf-8")
        r_fd = -1
        class _PipeProc:
            def __init__(self, ro):
                self.stdin = io.StringIO()
                self.stdout = ro
                self.stderr = io.StringIO()
            def terminate(self): pass
            def wait(self, timeout=None): return 0
        with _prov.AcpStdioClient(["fake"], popen_fn=lambda *a, **kw: _PipeProc(r_f)) as pcli:
            out_r = pcli.request("ping", {}, timeout_sec=0.5)
            assert out_r == {"ok": True}
            assert len(pcli.notifications) == 1
            # Partial line without newline must respect 0.08s deadline even while writer stays open!
            _os.write(w_fd, b'{"jsonrpc":"2.0","id":2')
            t_start = time.monotonic()
            with pytest.raises(_prov.JsonRpcTransportError):
                pcli.request("ping2", {}, timeout_sec=0.08)
            assert (time.monotonic() - t_start) < 0.5
        r_f.close()
    finally:
        if r_fd >= 0:
            _os.close(r_fd)
        _os.close(w_fd)

    # Buro P0-4: Legacy user_version=40 DB preserves writer32_* triggers on ALL 5 auxiliary tables
    import sqlite3 as _sqlite3
    mig_db = tmp_path / "legacy_v40.db"
    st_init = KapiStore(mig_db)
    with st_init._tx() as c0:
        st_init._ensure_orca_tables_in_conn(c0)
        st_init._ensure_outbox_tables_in_conn(c0)
        st_init._ensure_remote_tables_in_conn(c0)
    raw_c = _sqlite3.connect(mig_db)
    raw_c.execute("PRAGMA user_version = 40")
    for trig in raw_c.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'writer32_%'").fetchall():
        raw_c.execute(f"DROP TRIGGER IF EXISTS {trig[0]}")
    raw_c.commit()
    raw_c.close()
    reopened = KapiStore(mig_db)
    with reopened._ro() as rc:
        assert rc.execute("PRAGMA user_version").fetchone()[0] == 32
        trigs = {r[0] for r in rc.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()}
        for aux_tbl in ("notification_outbox", "orca_bindings", "external_dispatches", "orca_gates", "remote_submissions"):
            assert any(t.startswith(f"writer32_{aux_tbl}_") for t in trigs), f"missing writer32 triggers on {aux_tbl}"


def test_codex_round2_final_3_p1_regressions(tmp_path: Path) -> None:
    """Verify P1-03 (sibling renew/commit), P1-06 (dispatch_profile warm resume & no self-parent), P1-07 (contradictory 429 usage)."""
    import hashlib
    import io
    import urllib.error
    from kapi.v3 import router as _r
    from kapi.v3 import tool_free as _tf
    from kapi.v3 import providers as _prov

    # --- P1-03: Sibling renew_lease & external record_attempt_committed survive task-scoped approval on another task ---
    st, goal, _ = _setup_goal(tmp_path)
    gid = goal["goal_id"]
    t_a = st.add_task(gid, subject="T-A", description="A", write_scopes=["a.py"])["task_id"]
    t_b = st.add_task(gid, subject="T-B", description="B", write_scopes=["b.py"])["task_id"]
    with st._tx() as conn:
        conn.execute("UPDATE goals SET contract_json = '{}', start_key = 'sk-p103' WHERE goal_id = ?", (gid,))
    att_b = st.reserve_attempt(goal_id=gid, task_id=t_b, provider="codex", model="m", estimated_max_usd=0.1, lease_ttl_sec=60.0)
    st.mark_attempt_running(att_b["attempt_id"], att_b["lease_token"])
    with st._tx() as conn:
        conn.execute("UPDATE attempts SET external_kind='orca', dispatch_deadline=lease_expires_at+600 WHERE attempt_id=?", (att_b["attempt_id"],))
    st.block_task_locally(gid, t_a, kind="task_decision", title="Clarify T-A")
    # Sibling t_b can renew lease AND commit external attempt despite t_a pending task approval
    prog = hashlib.sha256(b"progress-1").hexdigest()
    renewed = st.renew_lease(att_b["attempt_id"], att_b["lease_token"], extend_sec=300.0, progress_digest=prog)
    assert renewed["attempt_id"] == att_b["attempt_id"]
    committed = st.record_attempt_committed(
        attempt_id=att_b["attempt_id"],
        lease_token=att_b["lease_token"],
        candidate_commit="a" * 40,
        artifact_hash="b" * 64,
        actual_usd=0.05,
        usage_source="reported",
    )
    assert committed["status"] == "committed"

    # --- P1-06: default dispatch_profile forwards warm resume flags & Attempt 1 has no self-parenting ---
    seen_cmds: list[list[str]] = []
    def _fake_runner(cmd, **kw):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, '{"type":"result","result":"ok"}\n', "")
    p_claude = _r.ModelProfile(name="claude", vendor="anthropic", tier="standard", input_usd_per_1m=3.0, output_usd_per_1m=15.0, adapter="cli", model="sonnet", cli_bin="claude", cli_args=("-p",))
    _r.dispatch_profile(
        p_claude, prompt="hi", cwd=tmp_path, runner=_fake_runner,
        resume_session_id="sess-xyz", retry_strategy="warm_resume",
    )
    assert seen_cmds and "--resume" in seen_cmds[0] and "sess-xyz" in seen_cmds[0]

    p_codex = _r.ModelProfile(name="codex", vendor="openai", tier="standard", input_usd_per_1m=2.0, output_usd_per_1m=8.0, adapter="cli", model="gpt-5", cli_bin="codex", cli_args=("exec", "-c", 'model_reasoning_effort="high"', "-"))
    _r.dispatch_profile(
        p_codex, prompt="hi", cwd=tmp_path, runner=_fake_runner,
        resume_session_id="thr-999", retry_strategy="warm_resume",
    )
    assert len(seen_cmds) == 2 and seen_cmds[1][1:4] == ["exec", "resume", "thr-999"]

    with st._tx() as conn:
        _prov.record_provider_session(
            conn, goal_id=gid, task_id=t_a, attempt_id="att-init",
            provider="claude", provider_instance="inst1", native_session_id="s1",
            native_turn_id="t1", parent_attempt_id="", goal_revision=1,
            base_commit="abc", worktree_identity=f"{gid}:{t_a}",
            permission_fingerprint="auto", model_identity="claude:sonnet",
        )
        prior = _prov.latest_provider_session(conn, goal_id=gid, task_id=t_a)
    assert prior is not None and prior["parent_attempt_id"] == ""
    dec = _prov.evaluate_warm_retry_eligibility(
        prior,
        current_context={
            "provider_instance": "inst1", "parent_attempt_id": "att-init",
            "goal_revision": 1, "base_commit": "abc",
            "worktree_identity": f"{gid}:{t_a}", "permission_fingerprint": "auto",
            "model_identity": "claude:sonnet",
        },
    )
    assert dec.eligible and dec.strategy == "warm_resume"

    # --- P1-07: HTTP 429 with contradictory/zero-cost non-empty usage never settles $0.00 ---
    p_http = _r.ModelProfile(
        name="deepseek", vendor="deepseek", tier="standard", adapter="openai_compat", model="deepseek-chat",
        base_url="https://api.example.com/v1", api_key_env="",
        input_usd_per_1m=1.0, output_usd_per_1m=2.0, cached_input_usd_per_1m=0.5,
    )
    def _opener_contradictory(req, timeout=30):
        body = json.dumps({"error": "rate_limit", "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 1000}}).encode()
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(body))
    res1 = _tf.dispatch_tool_free_openai_compat(p_http, prompt="hi", cwd=tmp_path, timeout_sec=10, http_opener=_opener_contradictory)
    assert not res1.pre_inference_auth_failure
    assert res1.actual_usd is None or res1.actual_usd > 0.0

    def _opener_zero_nonempty(req, timeout=30):
        body = json.dumps({"error": "rate_limit", "usage": {"prompt_tokens": 0, "completion_tokens": 0}}).encode()
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(body))
    res2 = _tf.dispatch_tool_free_openai_compat(p_http, prompt="hi", cwd=tmp_path, timeout_sec=10, http_opener=_opener_zero_nonempty)
    assert not res2.pre_inference_auth_failure
    assert res2.actual_usd is None and res2.usage_source == "unknown"


def test_live_e2e_caught_regressions_codex_0179_warning_and_host_driver_constraints(tmp_path: Path) -> None:
    """Regressions caught by real live E2E testing:
    1) codex-cli 0.179+ wraps startup config-deprecation warnings inside item.completed(item.type='error')
       while real item.completed error frames MUST still fail closed.
    2) host_driver (kapi task checkout) MUST inject active Working-State constraints into subagent_prompt.
    """
    from kapi.v3 import cli_events as _ce
    from kapi.v3 import host_driver as _hd

    # 1a. Non-fatal codex 0.179 config deprecation warning inside item.completed must NOT fail decode
    ok_stream = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "t-1"}),
        json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "error", "severity": "warning", "message": "Codex is ignoring 1 unrecognized configuration setting. Check for typos or deprecated settings.\n  user (~/.codex/config.toml): `disable_response_storage` is ignored."}}),
        json.dumps({"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": "OK"}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 5}}),
    ])
    dec_ok = _ce.decode("codex", ok_stream)
    assert not dec_ok.failure and dec_ok.output == "OK"

    # 1b. Real error inside item.completed MUST still fail closed!
    bad_stream = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "t-2"}),
        json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": "API request failed: model overloaded"}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 5}}),
    ])
    dec_bad = _ce.decode("codex", bad_stream)
    assert bool(dec_bad.failure)

    # 2. host_driver checkout injects active constraints into subagent_prompt
    st, goal, _ = _setup_goal(tmp_path)
    gid = goal["goal_id"]
    st.add_task(gid, subject="T1", description="Task 1", write_scopes=["a.py"])
    with st._tx() as conn:
        conn.execute("UPDATE goals SET contract_json = '{}', start_key = 'sk-hd' WHERE goal_id = ?", (gid,))
    st.add_constraint(gid, body="Live-E2E-Constraint-Rule-42")
    chk = _hd.checkout_task(st, gid, caller_host="agy")
    assert chk["ok"] is True
    assert "Live-E2E-Constraint-Rule-42" in chk["subagent_prompt"]


def test_buro_codex_v201_deep_audit_all_7_p1_regressions(tmp_path: Path) -> None:
    """Regressions for all 7 P1 + P2-2 findings from the v2.0.1 Buro + Codex deep adversarial audit."""
    import time as _time
    from kapi.v3 import cli_events as _ce
    from kapi.v3 import host_driver as _hd
    from kapi.v3 import providers as _prov
    from kapi.v3 import router as _r

    # 1. P1-1: Codex warm resume places --sandbox/--add-dir BEFORE `resume <sid>`; mcode puts --model & --session AFTER `exec`
    seen: list[list[str]] = []
    def _spy(cmd, **kw):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, '{"type":"turn.completed"}\n', "")
    p_codex = _r.ModelProfile(
        name="codex", vendor="openai", tier="standard", input_usd_per_1m=2.0, output_usd_per_1m=8.0,
        adapter="cli", model="gpt-6.3-astra", cli_bin="codex", cli_args=("exec", "--json", "--sandbox", "workspace-write", "-"),
    )
    _r.dispatch_profile(p_codex, prompt="hi", cwd=tmp_path, runner=_spy, scratch_dir=tmp_path, resume_session_id="thr-1", retry_strategy="warm_resume")
    c_cmd = seen[0]
    res_idx = c_cmd.index("resume")
    assert c_cmd.index("--sandbox") < res_idx and c_cmd.index("--add-dir") < res_idx and c_cmd[res_idx + 1] == "thr-1"

    p_mcode = _r.ModelProfile(
        name="mcode", vendor="minimax", tier="standard", input_usd_per_1m=0.5, output_usd_per_1m=1.5,
        adapter="cli", model="MiniMax-M4", cli_bin="mcode", cli_args=("exec", "--output-format=stream-json"),
    )
    _r.dispatch_profile(p_mcode, prompt="hi", cwd=tmp_path, runner=_spy, resume_session_id="ms-9", retry_strategy="warm_resume")
    m_cmd = seen[1]
    assert m_cmd[1] == "exec" and "--model" in m_cmd[2:] and "--session" in m_cmd[2:] and "ms-9" in m_cmd[2:]

    # 2. P1-2: Structured usage_limit + resetAt preserved through cli_events -> ExecutionResult -> classify_usage_limit
    future_reset = int(_time.time()) + 3600
    quota_jsonl = json.dumps({"type": "error", "error": {"code": "usage_limit_reached", "message": "account quota reached", "resetAt": future_reset}}) + "\n"
    def _spy_quota(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, quota_jsonl, "")
    q_res = _r.dispatch_profile(p_codex, prompt="hi", cwd=tmp_path, runner=_spy_quota)
    assert q_res.usage_limit_event is not None
    ul = _prov.classify_usage_limit(f"{q_res.error}\n{q_res.output}", payload=q_res.usage_limit_event)
    assert ul.auto_resumable is True and ul.reset_at is not None

    # 3. P1-3 & P1-4: Task-local block on T1 still allows host_driver checkout of sibling T2, AND adding constraint preserves in-flight attempt ownership!
    st, goal, _ = _setup_goal(tmp_path)
    gid = goal["goal_id"]
    t1 = st.add_task(gid, subject="T1", description="Task 1", write_scopes=["a.py"])["task_id"]
    t2 = st.add_task(gid, subject="T2", description="Task 2", write_scopes=["b.py"])["task_id"]
    with st._tx() as conn:
        conn.execute("UPDATE goals SET contract_json = '{}', start_key = 'sk-p1' WHERE goal_id = ?", (gid,))
    st.block_task_locally(gid, t1, kind="task_decision", title="Need T1 decision")
    chk2 = _hd.checkout_task(st, gid, task_id=t2, caller_host="agy")
    assert chk2["ok"] is True and chk2["task_id"] == t2
    # Adding a constraint mid-flight MUST NOT revoke chk2's lease ownership!
    c_added = st.add_constraint(gid, body="Mid-flight steering rule", expected_revision=st.get_goal(gid)["revision"], expected_constraints_revision=0)
    assert c_added["constraints_revision"] == 1
    assert st.dispatch_owned(chk2["attempt_id"], chk2["lease_token"]) is True

    # 4. P2-2: Mixed codex config warning + fatal error (both multiline AND same-line!) MUST fail closed!
    mixed_stream = "\n".join([
        json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "error", "severity": "warning", "message": "Codex is ignoring 1 unrecognized configuration setting.\nFatal: disk full"}}),
        json.dumps({"type": "turn.completed"}),
    ])
    assert bool(_ce.decode("codex", mixed_stream).failure)
    same_line_mixed = "\n".join([
        json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "error", "severity": "warning", "message": "Codex is ignoring 1 unrecognized configuration setting. Fatal: disk full"}}),
        json.dumps({"type": "turn.completed"}),
    ])
    assert bool(_ce.decode("codex", same_line_mixed).failure)

    # 5. Pass-1 Blocking #8: Claude & AGY warm resume MUST still attach --add-dir <scratch_dir>
    seen_s: list[list[str]] = []
    def _spy_s(cmd, **kw):
        seen_s.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, '{"type":"result","result":"ok","session_id":"s1","turn_id":"tn1"}\n', "")
    p_cl = _r.ModelProfile(name="claude", vendor="anthropic", tier="standard", input_usd_per_1m=3.0, output_usd_per_1m=15.0, adapter="cli", model="sonnet", cli_bin="claude", cli_args=("-p", "--output-format", "stream-json"))
    r_cl = _r.dispatch_profile(p_cl, prompt="hi", cwd=tmp_path, runner=_spy_s, scratch_dir=tmp_path, resume_session_id="s-old", retry_strategy="warm_resume")
    assert "--resume" in seen_s[0] and "--add-dir" in seen_s[0] and r_cl.turn_id == "tn1"

    # 6. Pass-1 Blocking #7: type='error' + code='usage_limit_reached' + future resetAt classifies as auto_resumable
    ul2 = _prov.classify_usage_limit("quota_or_rate_limit", payload={"type": "error", "code": "usage_limit_reached", "resetAt": future_reset})
    assert ul2.auto_resumable is True and ul2.reset_at is not None

    # 7. Pass-1 Blocking #4 & Medium #9: Double-close constraint rejected; oversized formatted entry rejected
    with pytest.raises(ValueError, match="exceeds 500 token cap"):
        st.add_constraint(gid, body="x" * 1950)
    st.close_constraint(gid, c_added["constraint_id"], reason="done")
    with pytest.raises(ValueError, match="constraint_already_closed_or_superseded"):
        st.close_constraint(gid, c_added["constraint_id"], reason="again")

    # 8. Pass-1 Blocking #6: Auxiliary reservation for sibling task T2 succeeds despite pending task-local approval on T1
    aux = st.reserve_auxiliary_budget(goal_id=gid, provider="claude", model="sonnet", estimated_max_usd=0.05, note="evidence_review:t2", task_id=t2)
    assert st.is_auxiliary_reservation_active(gid, aux["reservation_id"], task_id=t2) is True

    # 9. Step-0 engines.py isolation: KAPI_CODEX_KEEP_MCP=1 MUST NOT bypass allow_env_allowlist=False (Verifier)
    from kapi import engines as _eng
    v_args = _eng.codex_disable_mcp_args(env={"KAPI_CODEX_KEEP_MCP": "1"}, allow_env_allowlist=False)
    assert "-c" in v_args and "features.apps=false" in v_args


def test_pass2_self_review_regressions_warm_retry_turn_id_quota_and_atomic_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empirical regressions for Pass-2 Kapi Self-Review blocking findings."""
    import concurrent.futures
    import importlib.util
    import threading
    import time
    from kapi.v3 import cli_events as _ce
    from kapi.v3 import daemon as _daemon
    from kapi.v3 import providers as _prov
    from kapi.v3 import router as _router
    from kapi.v3 import scheduler as _sched

    # 1. Explicit turn_id in later turn.started/turn.completed MUST supersede earlier thread.started request_id
    stream_tid = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "th-99", "request_id": "req-early"}),
        json.dumps({"type": "turn.started", "turn_id": "turn-real-42"}),
        json.dumps({"type": "turn.completed", "turn_id": "turn-real-42", "usage": {"input_tokens": 10, "output_tokens": 5}}),
    ])
    dec_tid = _ce.decode("codex", stream_tid)
    assert dec_tid.session == "th-99"
    assert dec_tid.turn_id == "turn-real-42"

    # 2. Split error/data quota envelope AND two-event sequence (incomplete error followed by turn.failed with resetAt)
    future_reset = int(time.time()) + 3600
    split_stream = json.dumps({
        "type": "error",
        "error": {"code": "usage_limit_reached", "message": "Usage limit reached"},
        "data": {"resetAt": future_reset},
    }) + "\n"
    dec_ul = _ce.decode("codex", split_stream)
    assert dec_ul.usage_limit_event is not None
    ul_info = _prov.classify_usage_limit(dec_ul.failure, payload=dec_ul.usage_limit_event)
    assert ul_info.auto_resumable is True and ul_info.reset_at == float(future_reset)

    # Two-event sequences: (a) empty/zero/malformed/superscript/overflow resetAt + later valid resetAt;
    # (b) retry_after-only error followed by turn.failed carrying BOTH error.code and data.resetAt
    for bad_reset in (None, "", 0, "soon", "²", "9" * 320):
        ev1_err = {"code": "usage_limit_reached", "message": "Usage limit reached"}
        if bad_reset is not None:
            ev1_err["resetAt"] = bad_reset
        two_ev_stream = "\n".join([
            json.dumps({"type": "error", "error": ev1_err}),
            json.dumps({"type": "turn.failed", "data": {"resetAt": future_reset}}),
        ]) + "\n"
        dec_two = _ce.decode("codex", two_ev_stream)
        assert dec_two.usage_limit_event is not None
        ul_two = _prov.classify_usage_limit(dec_two.failure, payload=dec_two.usage_limit_event)
        assert ul_two.auto_resumable is True and ul_two.reset_at == float(future_reset), (bad_reset, ul_two)

    retry_after_then_quota = "\n".join([
        json.dumps({"type": "error", "retry_after": 30, "message": "slow down"}),
        json.dumps({"type": "turn.failed", "error": {"code": "usage_limit_reached"}, "data": {"resetAt": future_reset}}),
    ]) + "\n"
    dec_ra = _ce.decode("codex", retry_after_then_quota)
    assert dec_ra.usage_limit_event is not None
    ul_ra = _prov.classify_usage_limit(dec_ra.failure, payload=dec_ra.usage_limit_event)
    assert ul_ra.auto_resumable is True and ul_ra.reset_at == float(future_reset)
    # Unquoted numeric overflow, scientific overflow, and expired first resetAt followed by valid in-window resetAt
    for raw_ev1 in (
        f'{{"type":"error","error":{{"code":"usage_limit_reached","resetAt":{"9"*320}}}}}',
        '{"type":"error","error":{"code":"usage_limit_reached","resetAt":1e500}}',
        f'{{"type":"error","error":{{"code":"usage_limit_reached","resetAt":{int(time.time()) - 60}}}}}',
    ):
        ov_stream = raw_ev1 + "\n" + json.dumps({"type": "turn.failed", "data": {"resetAt": future_reset}}) + "\n"
        dec_ov = _ce.decode("codex", ov_stream)
        ul_ov = _prov.classify_usage_limit(dec_ov.failure, payload=dec_ov.usage_limit_event)
        assert ul_ov.auto_resumable is True and ul_ov.reset_at == float(future_reset), (raw_ev1[:60], ul_ov)

    assert _prov.classify_usage_limit("err", payload={"code": "usage_limit_reached", "resetAt": float("inf")}).auto_resumable is False

    # 2b. CodexWorker.build_fork_argv preserves --sandbox workspace-write BEFORE fork
    fk_argv = _prov.CodexWorker().build_fork_argv(
        _prov.NativeRunRequest(prompt="retry", cwd=tmp_path, session_id="th-1", effort="high")
    )
    assert fk_argv[:5] == ["codex", "exec", "--sandbox", "workspace-write", "fork"]

    # 3. Reachable Warm Retry across 2 real consecutive Git attempts in BOTH serial (daemon) and parallel (scheduler)
    monkeypatch.setenv("KAPI_WARM_RETRY_CONTROL_RATE", "0.0")
    p_codex = _router.ModelProfile(
        name="codex", vendor="openai", tier="high", input_usd_per_1m=2.5, output_usd_per_1m=10.0,
        adapter="cli", model="gpt-5.4", cli_bin="codex", cli_args=("exec", "--json"),
    )
    p_claude = _router.ModelProfile(
        name="claude", vendor="anthropic", tier="standard", input_usd_per_1m=3.0, output_usd_per_1m=15.0,
        adapter="cli", model="sonnet", cli_bin="claude", cli_args=("-p", "--output-format", "stream-json"),
    )
    profs = {"codex": p_codex, "claude": p_claude}
    for mode in ("serial", "parallel"):
        sub = tmp_path / f"warm_{mode}"
        sub.mkdir()
        st, goal, _db = _setup_goal(sub)
        gid = goal["goal_id"]
        repo = Path(goal["repo_root"])
        wt_base = sub / "wts"
        t = st.add_task(gid, subject=f"T-{mode}", description="Fix bug", write_scopes=["hello.txt"])
        _daemon._ensure_goal_branch(repo, goal["goal_branch"], goal["base_branch"])
        with st._tx() as conn:
            conn.execute(
                "UPDATE goals SET phase = 'active', generator_profile = 'codex', verifier_profile = 'claude', contract_json = '{}', start_key = ? WHERE goal_id = ?",
                (f"sk-{mode}", gid),
            )
        seen_calls: list[dict] = []

        def _fake_dispatch(profile, prompt="", cwd=None, resume_session_id=None, retry_strategy=None, **kw):
            seen_calls.append({"cwd": str(cwd), "resume": resume_session_id, "strategy": retry_strategy})
            if len(seen_calls) == 1:
                return _router.ExecutionResult(
                    ok=False, provider=profile.name, model=profile.model,
                    output="", error="transient_attempt1_fail", exit_code=1,
                    session_id=f"sess-{mode}-1", turn_id=f"turn-{mode}-1",
                    actual_usd=0.01, usage_source="measured",
                )
            # Attempt 2: make a clean commit so we also verify real Git worktree execution
            cdir = Path(cwd)
            (cdir / "hello.txt").write_text(f"fixed-{mode}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(cdir), "add", "hello.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(cdir), "-c", "commit.gpgsign=false", "commit", "-m", "fix"], check=True, capture_output=True)
            return _router.ExecutionResult(
                ok=True, provider=profile.name, model=profile.model,
                output="done", exit_code=0,
                session_id=f"sess-{mode}-1", turn_id=f"turn-{mode}-2",
                actual_usd=0.01, usage_source="measured",
            )

        from kapi.v3 import oracle as _oracle
        def _fake_oracle(*a, **kw):
            return _oracle.OracleReceipt(
                passed=True, exit_code=0, metric_value=1.0, duration_ms=1,
                oracle_cmd="true", oracle_version="1",
            )

        if mode == "serial":
            _daemon.run_tick(st, gid, profiles=profs, dispatch_fn=_fake_dispatch, oracle_fn=_fake_oracle, use_worktree=True, worktree_base=wt_base)
            _daemon.run_tick(st, gid, profiles=profs, dispatch_fn=_fake_dispatch, oracle_fn=_fake_oracle, use_worktree=True, worktree_base=wt_base)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                inflight: dict = {}
                _sched.dispatch_local_parallel_batch(st, gid, executor=pool, inflight_futures=inflight, dispatch_fn=_fake_dispatch, oracle_fn=_fake_oracle, profiles=profs, worktree_base=wt_base)
                for f in list(inflight.values()):
                    f.result(timeout=20)
                inflight.clear()
                _sched.dispatch_local_parallel_batch(st, gid, executor=pool, inflight_futures=inflight, dispatch_fn=_fake_dispatch, oracle_fn=_fake_oracle, profiles=profs, worktree_base=wt_base)
                for f in list(inflight.values()):
                    f.result(timeout=20)

        assert len(seen_calls) == 2, f"{mode}: {seen_calls}"
        assert seen_calls[0]["cwd"] == seen_calls[1]["cwd"], f"{mode}: worktree path drifted"
        assert seen_calls[0]["strategy"] == "cold_forced"
        assert seen_calls[1]["strategy"] == "warm_resume", f"{mode}: expected warm_resume, got {seen_calls[1]}"
        assert seen_calls[1]["resume"] == f"sess-{mode}-1"

    # 4. Atomic directory exchange in scripts/build_goal_plugin.py never exposes a missing plugin dir to concurrent readers
    spec_mod = importlib.util.spec_from_file_location(
        "build_goal_plugin", Path(__file__).resolve().parents[1] / "scripts" / "build_goal_plugin.py"
    )
    assert spec_mod is not None and spec_mod.loader is not None
    bgp = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(bgp)
    plug_out = tmp_path / "kapi-agy-plugin"
    bgp.build(plug_out, force=False)
    missing_seen = []
    stop_ev = threading.Event()

    def _reader() -> None:
        pj = plug_out / ".antigravity-plugin" / "plugin.json"
        while not stop_ev.is_set():
            if not pj.is_file():
                missing_seen.append(True)

    rt = threading.Thread(target=_reader, daemon=True)
    rt.start()
    try:
        for _ in range(5):
            bgp.build(plug_out, force=True)
    finally:
        stop_ev.set()
        rt.join(timeout=5)
    assert not missing_seen, "Concurrent reader observed missing plugin.json during --force rebuild!"







