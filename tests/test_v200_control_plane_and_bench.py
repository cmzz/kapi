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
    repo.mkdir()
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

        # Add constraint via workbench
        st, c_res = _req("POST", f"/api/v1/workbench/{gid}/constraints", {"body": "Keep endpoints CAS-protected."})
        assert st == 200 and c_res["ok"] is True
        cid = c_res["constraint"]["constraint_id"]

        # Stale CAS revision -> 409 Conflict
        st_bad, _ = _req(
            "POST",
            f"/api/v1/workbench/{gid}/task/edit",
            {"task_id": t1["task_id"], "expected_revision": rev + 50, "action": "requeue"},
        )
        assert st_bad == 409

        # Valid CAS requeue -> 200 OK
        st_ok, rq = _req(
            "POST",
            f"/api/v1/workbench/{gid}/task/edit",
            {"task_id": t1["task_id"], "expected_revision": rev, "action": "requeue", "reason": "unblocked"},
        )
        assert st_ok == 200 and rq["ok"] is True

        # Close constraint via workbench
        st_cl, cl = _req(
            "POST",
            f"/api/v1/workbench/{gid}/constraints",
            {"action": "close", "constraint_id": cid, "reason": "done"},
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
