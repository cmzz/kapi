"""Zero-Mock verification tests for Kapi v2.4.1 (Orca & MCP Protocol Hardening).

All Orca interactions execute through the REAL `OrcaClient(runner=...)` subprocess seam
so every test validates genuine CLI argv construction, `--from`, `--spec-file`/`--body-file`,
and `_invoke()` JSON/error receipt parsing (zero `OrcaClient` subclassing or monkeypatching).
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

from kapi import cli as _cli
from kapi.v3 import mcp_server, orca_client, orca_worker
from kapi.v3.store import ConflictError, KapiStore


def _make_git_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "Kapi Test"],
        ["config", "user.email", "kapi@test.local"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"], check=True, capture_output=True)
    return repo


def _flag_value(cmd: list[str], flag: str) -> str | None:
    if flag in cmd:
        idx = cmd.index(flag)
        if idx + 1 < len(cmd):
            return cmd[idx + 1]
    return None


class _OrcaSubprocessHarness:
    """Subprocess-seam harness for real `OrcaClient(runner=...)` (no subclassing)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.raw_argvs: list[list[str]] = []
        self.abandon_ok = True
        self.gate_resolve_fail = False
        self.deny_ok = True
        self.deny_raise = False
        self.reply_fail = False
        self._gate_seq = 0
        self._task_seq = 0

    def client(self, *, handle: str = "term-coord-1") -> orca_client.OrcaClient:
        return orca_client.OrcaClient(coordinator_handle=handle, runner=self.runner)

    def runner(self, cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.raw_argvs.append(list(cmd))
        assert cmd[1] == "orchestration", f"unexpected command: {cmd}"
        assert "--environment" in cmd and _flag_value(cmd, "--environment") == "local"
        assert "--json" in cmd
        sub = cmd[2]

        if sub == "worker-abandon":
            dispatch_id = _flag_value(cmd, "--dispatch")
            req_id = _flag_value(cmd, "--retry-request")
            self.calls.append(("worker_abandon", {"dispatch_id": dispatch_id, "retry_request": req_id}))
            if self.abandon_ok:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            return subprocess.CompletedProcess(
                cmd,
                1,
                json.dumps({"error": {"code": "orca_busy", "message": "orca daemon busy"}}),
                "orca daemon busy",
            )

        if sub == "task-create":
            spec_file = _flag_value(cmd, "--spec-file")
            assert spec_file and Path(spec_file).is_file(), "task-create must pass readable --spec-file"
            spec_text = Path(spec_file).read_text(encoding="utf-8")
            self._task_seq += 1
            tid = f"otask-goal-{self._task_seq}"
            self.calls.append(
                (
                    "task_create",
                    {
                        "run_id": _flag_value(cmd, "--run"),
                        "spec_text": spec_text,
                        "task_title": _flag_value(cmd, "--task-title"),
                        "display_name": _flag_value(cmd, "--display-name"),
                        "retry_request": _flag_value(cmd, "--retry-request"),
                        "from": _flag_value(cmd, "--from"),
                        "id": tid,
                    },
                )
            )
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"task": {"id": tid}}), "")

        if sub == "gate-create":
            self._gate_seq += 1
            gid = f"ogate-{self._gate_seq}"
            raw_opts = _flag_value(cmd, "--options") or "[]"
            self.calls.append(
                (
                    "gate_create",
                    {
                        "orca_task_id": _flag_value(cmd, "--task"),
                        "question": _flag_value(cmd, "--question"),
                        "options": json.loads(raw_opts),
                        "retry_request": _flag_value(cmd, "--retry-request"),
                        "from": _flag_value(cmd, "--from"),
                        "id": gid,
                    },
                )
            )
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"gate": {"id": gid}}), "")

        if sub == "gate-resolve":
            gate_id = _flag_value(cmd, "--id")
            self.calls.append(
                (
                    "gate_resolve",
                    {
                        "gate_id": gate_id,
                        "resolution": _flag_value(cmd, "--resolution"),
                        "retry_request": _flag_value(cmd, "--retry-request"),
                        "from": _flag_value(cmd, "--from"),
                    },
                )
            )
            if self.gate_resolve_fail:
                raise subprocess.TimeoutExpired(cmd, timeout=30.0)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"gate": {"id": gate_id, "status": "resolved"}}), "")

        if sub == "deny":
            self.calls.append(
                (
                    "deny",
                    {
                        "dispatch_id": _flag_value(cmd, "--dispatch"),
                        "prompt_id": _flag_value(cmd, "--prompt"),
                        "reason": _flag_value(cmd, "--reason"),
                        "retry_request": _flag_value(cmd, "--retry-request"),
                        "from": _flag_value(cmd, "--from"),
                    },
                )
            )
            if self.deny_raise:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    json.dumps({"error": {"code": "no_active_sender_terminal", "message": "orca disconnected"}}),
                    "orca disconnected",
                )
            if self.deny_ok:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"denied": True}), "")
            return subprocess.CompletedProcess(
                cmd,
                1,
                json.dumps({"error": {"code": "prompt_not_found", "message": "prompt_not_found"}}),
                "prompt_not_found",
            )

        if sub == "reply":
            body_file = _flag_value(cmd, "--body-file")
            assert body_file and Path(body_file).is_file(), "reply must pass readable --body-file"
            self.calls.append(
                (
                    "reply",
                    {
                        "message_id": _flag_value(cmd, "--id"),
                        "body": Path(body_file).read_text(encoding="utf-8"),
                        "run_id": _flag_value(cmd, "--run"),
                        "retry_request": _flag_value(cmd, "--retry-request"),
                        "from": _flag_value(cmd, "--from"),
                    },
                )
            )
            if self.reply_fail:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    json.dumps({"error": {"code": "reply_failed", "message": "channel closed"}}),
                    "channel closed",
                )
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"ok": True, "messageId": _flag_value(cmd, "--id")}), ""
            )

        raise AssertionError(f"unhandled orca subcommand in harness: {cmd}")


def _start_dispatch(
    store: KapiStore,
    *,
    gid: str,
    att: dict[str, Any],
    run_id: str,
    external_task_id: str,
    dispatch_id: str,
) -> None:
    store.create_external_dispatch(
        attempt_id=att["attempt_id"],
        goal_id=gid,
        backend="orca",
        request_id=f"req-{att['attempt_id']}",
        run_id=run_id,
        coordinator_handle="term-coord-1",
    )
    store.begin_external_dispatch(
        attempt_id=att["attempt_id"],
        lease_token=att["lease_token"],
        external_task_id=external_task_id,
    )
    store.update_external_dispatch(att["attempt_id"], dispatch_id=dispatch_id, lifecycle_state="running")


def test_honest_worker_abandon_nonzero_records_abandon_uncertain(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path, "abandon_repo")
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        repo_root=repo, title="abandon", objective="honest fencing", oracle_cmd="true",
        base_branch="main", generator_profile="codex", verifier_profile="claude",
        budget_policy="observe", execution_runtime="orca", request_id="req-ab-1",
    )
    gid = goal["goal_id"]
    store.upsert_orca_binding(goal_id=gid, run_id="run-1", coordinator_handle="term-coord-1")
    t1 = store.add_task(gid, subject="T1", description="work")
    att = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="codex", model="codex",
        base_commit="abc", estimated_max_usd=0.0, lease_ttl_sec=600.0,
    )
    _start_dispatch(store, gid=gid, att=att, run_id="run-1", external_task_id="otask-1", dispatch_id="disp-1")

    harness = _OrcaSubprocessHarness()
    harness.abandon_ok = False
    res = orca_worker.abandon_orca_attempt(store, gid, att["attempt_id"], client=harness.client())
    assert res["reconciled"] == "fenced_unknown"
    assert res["stop_evidence"] == "abandon_uncertain"
    disp = store.get_external_dispatch(att["attempt_id"])
    assert disp is not None and disp["stop_evidence"] == "abandon_uncertain"


def test_gate_delivery_reconciliation_task_binding_and_needed_usd_safety(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path, "gates_repo")
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        repo_root=repo, title="parallel gates", objective="gate delivery & binding", oracle_cmd="true",
        base_branch="main", generator_profile="codex", verifier_profile="claude",
        budget_policy="observe", execution_runtime="orca", max_concurrency=2, request_id="req-g-1",
    )
    gid = goal["goal_id"]
    store.upsert_orca_binding(goal_id=gid, run_id="run-par-1", coordinator_handle="term-coord-1", max_concurrency=2)
    t1 = store.add_task(gid, subject="T1", description="w1", write_scopes=["a.py"])
    t2 = store.add_task(gid, subject="T2", description="w2", write_scopes=["b.py"])
    t3 = store.add_task(gid, subject="T3", description="w3", write_scopes=["c.py"])

    a1 = store.reserve_attempt(goal_id=gid, task_id=t1["task_id"], provider="codex", model="codex", base_commit="abc", estimated_max_usd=0.0, lease_ttl_sec=600.0)
    a2 = store.reserve_attempt(goal_id=gid, task_id=t2["task_id"], provider="codex", model="codex", base_commit="abc", estimated_max_usd=0.0, lease_ttl_sec=600.0)
    _start_dispatch(store, gid=gid, att=a1, run_id="run-par-1", external_task_id="otask-1", dispatch_id="disp-1")
    _start_dispatch(store, gid=gid, att=a2, run_id="run-par-1", external_task_id="otask-2", dispatch_id="disp-2")

    # 1. Task-scoped approval for T1 (HAS dispatch otask-1 via attempts.task_id) MUST bind to otask-1!
    t1_blk = store.block_task_locally(
        gid, t1["task_id"], kind="blocked_escalation", title="T1 needs clarification",
        details={"task_id": t1["task_id"], "needed_usd": "unknown"},
    )
    ap_t1_id = str(t1_blk.get("approval_id") or (t1_blk.get("approval") or {}).get("approval_id"))
    # 2. Task-scoped approval for T3 (NO Orca dispatch) MUST NOT mis-bind to otask-1!
    t3_blk = store.block_task_locally(
        gid, t3["task_id"], kind="blocked_escalation", title="T3 needs clarification",
        details={"task_id": t3["task_id"], "needed_usd": True},
    )
    ap_t3_id = str(t3_blk.get("approval_id") or (t3_blk.get("approval") or {}).get("approval_id"))
    # 3. Goal-scoped approval across 2 parallel tasks MUST allocate a dedicated goal gate task!
    _, ap_goal = store.pause_with_approval(
        goal_id=gid, expected_revision=int(store.get_goal(gid)["revision"]),
        phase="needs_human", blocked_code="budget_exceeded", blocked_message="budget cap",
        approval_kind="budget_exceeded", approval_title="Budget cap reached",
        details={"needed_usd": 4.25},
    )
    harness = _OrcaSubprocessHarness()
    cli = harness.client()
    created = orca_worker.sync_approvals_to_gates(store, gid, client=cli)
    by_appr = {c["approval_id"]: c for c in created}
    assert set(by_appr.keys()) == {ap_t1_id, ap_goal["approval_id"]}
    assert by_appr[ap_t1_id]["orca_task_id"] == "otask-1"
    assert by_appr[ap_goal["approval_id"]]["orca_task_id"].startswith("otask-goal-")
    assert store.get_orca_gate(ap_t3_id) is None

    goal_gc = next(c[1] for c in harness.calls if c[0] == "gate_create" and ap_goal["approval_id"] in str(c[1]["question"]))
    assert "--resume-goal" not in str(goal_gc["question"]) and "resume_goal=false" in str(goal_gc["question"])
    assert "needed_usd=$4.25" in str(goal_gc["question"])
    t1_gc = next(c[1] for c in harness.calls if c[0] == "gate_create" and ap_t1_id in str(c[1]["question"]))
    assert "needed_usd=" not in str(t1_gc["question"])
    assert "--resume-goal" not in str(t1_gc["question"])

    # 4. Commit approval in SQLite, then simulate gate-resolve timeout -> answered_not_delivered (approval stays approved!)
    store.decide_approval(ap_goal["approval_id"], decision="approved", note="ok", resume_goal=False)
    harness.gate_resolve_fail = True
    with pytest.raises(orca_client.OrcaError):
        orca_worker.resolve_mirrored_gate(store, ap_goal["approval_id"], client=cli)
    gate_row = store.get_orca_gate(ap_goal["approval_id"])
    assert gate_row is not None and gate_row["status"] == "answered_not_delivered"
    assert store.get_approval(ap_goal["approval_id"])["status"] == "approved"

    # 5. Missing binding on DIRECT resolve_mirrored_gate AND reconcile MUST persist & report answered_not_delivered!
    with store._tx() as conn:
        conn.execute("DELETE FROM orca_bindings WHERE goal_id = ?", (gid,))
    direct_no_bind = orca_worker.resolve_mirrored_gate(store, ap_goal["approval_id"], client=cli)
    assert direct_no_bind is not None and direct_no_bind["delivery_state"] == "answered_not_delivered"
    gate_after_unbind = store.get_orca_gate(ap_goal["approval_id"])
    assert gate_after_unbind is not None and gate_after_unbind["status"] == "answered_not_delivered"
    rep_no_bind = orca_worker.reconcile_mirrored_gates(store, gid, client=cli)
    assert any(r["approval_id"] == ap_goal["approval_id"] and r["delivery_state"] == "answered_not_delivered" for r in rep_no_bind)
    store.upsert_orca_binding(goal_id=gid, run_id="run-par-1", coordinator_handle="term-coord-1", max_concurrency=2)

    # 6. Subsequent sync_approvals_to_gates repairs the answered_not_delivered gate idempotently (single RPC)!
    harness.gate_resolve_fail = False
    orca_worker.sync_approvals_to_gates(store, gid, client=cli)
    repaired_gate = store.get_orca_gate(ap_goal["approval_id"])
    assert repaired_gate is not None and repaired_gate["status"] == "resolved"
    resolve_reqs = [c[1]["retry_request"] for c in harness.calls if c[0] == "gate_resolve"]
    assert len(resolve_reqs) == 2 and resolve_reqs[0] == resolve_reqs[1]

    # 7. When ONLY ONE goal-level pending approval exists, gate card DOES include --resume-goal & 'Approve & Resume'!
    store.decide_approval(ap_t1_id, decision="approved", note="ok", resume_goal=False)
    store.decide_approval(ap_t3_id, decision="approved", note="ok", resume_goal=False)
    _, ap_solo = store.pause_with_approval(
        goal_id=gid, expected_revision=int(store.get_goal(gid)["revision"]),
        phase="needs_human", blocked_code="budget_exceeded", blocked_message="solo",
        approval_kind="budget_exceeded", approval_title="Solo budget pause",
        details={"needed_usd": 2.5},
    )
    solo_gates = orca_worker.sync_approvals_to_gates(store, gid, client=cli)
    assert len(solo_gates) == 1
    solo_gc = next(c[1] for c in harness.calls if c[0] == "gate_create" and ap_solo["approval_id"] in str(c[1]["question"]))
    assert "--resume-goal" in str(solo_gc["question"]) and "Approve & Resume" in solo_gc["options"]


def test_soft_deny_steering_from_arg_terminal_guard_and_exception_audit(tmp_path: Path) -> None:
    captured_argv: list[list[str]] = []

    def _fake_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        captured_argv.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, '{"denied":true}', "")

    real_cli = orca_client.OrcaClient(coordinator_handle="term-coord-99", runner=_fake_runner)
    r_real = real_cli.deny("disp-1", prompt_id="p-1", reason="no push", retry_request="req-1")
    assert r_real.ok is True
    assert "--from" in captured_argv[0] and "term-coord-99" in captured_argv[0]

    repo = _make_git_repo(tmp_path, "deny_repo")
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        repo_root=repo, title="deny test", objective="soft deny keeps context", oracle_cmd="true",
        base_branch="main", generator_profile="codex", verifier_profile="claude",
        budget_policy="observe", execution_runtime="orca", request_id="req-d-1",
    )
    gid = goal["goal_id"]
    rev_before = goal["revision"]
    store.upsert_orca_binding(goal_id=gid, run_id="run-d-1", coordinator_handle="term-coord-1")
    t1 = store.add_task(gid, subject="T1", description="work")
    att = store.reserve_attempt(goal_id=gid, task_id=t1["task_id"], provider="codex", model="codex", base_commit="abc", estimated_max_usd=0.0, lease_ttl_sec=600.0)
    _start_dispatch(store, gid=gid, att=att, run_id="run-d-1", external_task_id="otask-1", dispatch_id="disp-1")

    harness = _OrcaSubprocessHarness()
    cli = harness.client()
    store.update_external_dispatch(att["attempt_id"], lifecycle_state="waiting_human")
    res = orca_worker.soft_deny_orca_attempt(
        store, gid, att["attempt_id"], prompt_id="apr-orca-99",
        reason="Do not push to remote; stay on local branch", client=cli,
    )
    assert res["ok"] is True and res["worker_kept_alive"] is True
    assert store.get_goal(gid)["revision"] == rev_before
    assert store.get_attempt(att["attempt_id"])["status"] == "running"
    ev_types = [e["kind"] for e in store.list_events(gid)]
    assert "orca.permission_soft_deny_requested" in ev_types
    assert "orca.permission_soft_denied" in ev_types

    # Coordinator disconnect during cli.deny raises CoordinatorDisconnectedError and logs soft_deny_failed!
    harness.deny_raise = True
    with pytest.raises(orca_client.CoordinatorDisconnectedError):
        orca_worker.soft_deny_orca_attempt(
            store, gid, att["attempt_id"], prompt_id="apr-orca-100", reason="stay local", client=cli,
        )
    assert "orca.permission_soft_deny_failed" in [e["kind"] for e in store.list_events(gid)]

    # Settled dispatch lifecycle MUST be rejected!
    store.update_external_dispatch(att["attempt_id"], lifecycle_state="settled_ok")
    with pytest.raises(ConflictError, match="not active"):
        orca_worker.soft_deny_orca_attempt(
            store, gid, att["attempt_id"], prompt_id="apr-orca-101", reason="too late", client=cli,
        )

    # Reply delivery intent + failure audit
    harness.reply_fail = True
    with pytest.raises(orca_client.OrcaError):
        orca_worker.reply_structured_message(store, gid, message_id="msg-1", blocker="wait", client=cli)
    ev_types2 = [e["kind"] for e in store.list_events(gid)]
    assert "orca.message_reply_intent" in ev_types2 and "orca.message_reply_failed" in ev_types2


def test_mcp_privilege_separation_chmod444_readonly_db_lock_and_bot_setup_quoting(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _make_git_repo(tmp_path, "mcp_repo")
    db1 = tmp_path / "db1.db"
    db2 = tmp_path / "db2.db"
    store1 = KapiStore(db1)
    store2 = KapiStore(db2)
    g1 = store1.create_goal(
        repo_root=repo, title="mcp sep", objective="privilege separation", oracle_cmd="true",
        base_branch="main", generator_profile="codex", verifier_profile="claude",
        budget_policy="observe", request_id="req-mcp-1",
    )
    g2 = store2.create_goal(
        repo_root=repo, title="SECRET_DB2", objective="isolated", oracle_cmd="true",
        base_branch="main", generator_profile="codex", verifier_profile="claude",
        budget_policy="observe", request_id="req-mcp-2",
    )
    gid = g1["goal_id"]
    gid2 = g2["goal_id"]

    with pytest.raises(ValueError, match="cannot combine"):
        mcp_server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "ping"}, db_path=db1, readonly=True, advisor=True)

    ro_resp = mcp_server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, db_path=db1, readonly=True)
    assert ro_resp is not None
    ro_tools = ro_resp["result"]["tools"]
    adv_schema = next(t for t in ro_tools if t["name"] == "kapi_goal_advise")["inputSchema"]
    assert adv_schema["properties"]["action"]["enum"] == ["list"]

    for tid, tname, targs in (
        (20, "kapi_goal_status", {"goal_id": gid2, "db_path": str(db2)}),
        (21, "kapi_task_next", {"goal_id": gid2, "db_path": str(db2)}),
        (22, "kapi_goal_advise", {"action": "list", "goal_id": gid2, "db_path": str(db2)}),
    ):
        resp = mcp_server.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": tid, "method": "tools/call", "params": {"name": tname, "arguments": targs}},
            db_path=db1, advisor=True, advisor_source="bot-a",
        )
        assert resp is not None
        assert json.loads(resp["result"]["content"][0]["text"])["error"] == "db_path_not_authorized", (tname, resp)

    ws_add = mcp_server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0", "id": 23, "method": "tools/call",
            "params": {"name": "kapi_goal_advise", "arguments": {"action": "add", "goal_id": gid, "severity": "info", "message": "hi", "source": "spoofed"}},
        },
        db_path=db1, advisor=True, advisor_source="   ",
    )
    assert ws_add is not None
    ws_body = json.loads(ws_add["result"]["content"][0]["text"])
    assert ws_body["ok"] is True and ws_body["source_pinned"] is True
    assert ws_body["advisory"]["source"] == "advisor-mcp"

    os.chmod(db2, 0o444)
    try:
        for tid, tname, targs in (
            (30, "kapi_goal_status", {"goal_id": gid2}),
            (31, "kapi_task_next", {"goal_id": gid2}),
            (32, "kapi_inbox_list", {"include_remote": True}),
            (33, "kapi_goal_advise", {"action": "list", "goal_id": gid2}),
        ):
            r_ro = mcp_server.handle_jsonrpc_message(
                {"jsonrpc": "2.0", "id": tid, "method": "tools/call", "params": {"name": tname, "arguments": targs}},
                db_path=db2, readonly=True,
            )
            assert r_ro is not None
            body = json.loads(r_ro["result"]["content"][0]["text"])
            assert body.get("ok") is True, (tname, body)
    finally:
        os.chmod(db2, 0o644)

    for i in range(mcp_server.MAX_OPEN_ADVISORIES_PER_GOAL - 1):
        store1.add_advisory(gid, severity="info", message=f"note {i}", source="seed")
    capped = mcp_server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0", "id": 24, "method": "tools/call",
            "params": {"name": "kapi_goal_advise", "arguments": {"action": "add", "goal_id": gid, "severity": "info", "message": "overflow"}},
        },
        db_path=db1, advisor=True, advisor_source="bot-a",
    )
    assert capped is not None
    assert json.loads(capped["result"]["content"][0]["text"])["error"] == "advisory_open_limit_reached"

    _cli.main(["goal", "orca", "bot-setup", "--name", "bot;echo PWNED", "--db", "/Users/Shared/Kapi Data/kapi.db"])
    bs = json.loads(capsys.readouterr().out)
    argv1 = shlex.split(bs["steps"][0]["command"])
    assert argv1[:4] == ["orca", "bot", "create", "--offer"]
    assert argv1[argv1.index("--name") + 1] == "bot;echo PWNED"
    watches_val = argv1[argv1.index("--watches") + 1]
    assert "/Users/Shared/Kapi Data/kapi.db" in watches_val
    assert ";" not in argv1

    with pytest.raises(SystemExit) as excinfo:
        _cli.main(["mcp", "--readonly", "--advisor"])
    assert excinfo.value.code == 2
