"""Protocol, security, and real-KapiStore E2E tests for Kapi v1.5.0 stdio MCP server."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import host_driver as _hd
from kapi.v3 import mcp_server as _mcp
from kapi.v3 import oracle as _oracle
from kapi.v3.store import KapiStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")
    (repo / "oracle.py").write_text(
        "import json, os, pathlib\n"
        "from src import a, b\n"
        "ok = (a.A >= 1 and b.B >= 1)\n"
        "pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text("
        "json.dumps({'passed': ok, 'metric': float(a.A + b.B)}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/a.py", "src/b.py", "oracle.py")
    _git(repo, "commit", "-m", "initial")
    return repo


def _parse_tool_json(resp: dict[str, Any]) -> dict[str, Any]:
    assert "result" in resp, resp
    content = resp["result"]["content"]
    assert len(content) == 1 and content[0]["type"] == "text"
    return json.loads(content[0]["text"])


def _sample_inbox_items() -> list[dict[str, Any]]:
    return [
        {
            "item_id": "app-budget-001",
            "decision_id": "app-budget-001",
            "node_id": "local",
            "store_id": "repo-alpha",
            "goal_id": "goal-alpha",
            "goal_revision": 4,
            "priority": "P0",
            "kind": "approval",
            "title": "Budget shortfall on goal-alpha",
            "facts_digest": "sha256:abc123def456",
            "budget_shortfall": {
                "current_total": 10.0,
                "committed_usd": 9.8,
                "needed_usd": 2.5,
                "suggested_add_usd": 5.0,
            },
            "allowed_actions": ["approve", "reject"],
        },
        {
            "item_id": "delivered:goal-beta",
            "decision_id": "delivered:goal-beta",
            "node_id": "mac-mini",
            "store_id": "repo-beta",
            "goal_id": "goal-beta",
            "goal_revision": 7,
            "priority": "P2",
            "kind": "delivered",
            "title": "Verified delivery ready to fetch",
            "allowed_actions": ["fetch"],
        },
    ]


def test_mcp_handshake_ping_and_exact_five_tools() -> None:
    init_resp = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "test", "version": "1.0"}},
        }
    )
    assert init_resp is not None
    assert init_resp["jsonrpc"] == "2.0"
    assert init_resp["id"] == 1
    assert init_resp["result"]["protocolVersion"] == _mcp.MCP_PROTOCOL_VERSION
    assert init_resp["result"]["serverInfo"]["name"] == "kapi-mcp"
    assert "kapi hub" in init_resp["result"]["instructions"]

    notif_resp = _mcp.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert notif_resp is None

    ping_resp = _mcp.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

    list_resp = _mcp.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert list_resp is not None
    tools = list_resp["result"]["tools"]
    assert len(tools) == 5
    names = [t["name"] for t in tools]
    assert names == [
        "kapi_inbox_list",
        "kapi_decision_inspect",
        "kapi_goal_status",
        "kapi_task_next",
        "kapi_task_submit",
    ]
    # Security redline: ZERO approval / budget-mutating / goal-resuming tools exposed.
    forbidden_fragments = ("approve", "decide", "budget", "resume", "mutate")
    for name in names:
        lower = name.lower()
        assert not any(frag in lower for frag in forbidden_fragments), f"forbidden tool exposed: {name}"
    # Context efficiency: compact tool schema list.
    assert len(json.dumps(tools)) < 4_000


def test_mcp_inbox_list_and_decision_inspect_with_injected_provider_and_fake_hub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_provider(*, include_remote: bool = True, include_delivered: bool = True) -> dict[str, Any]:
        calls.append({"include_remote": include_remote, "include_delivered": include_delivered})
        items = _sample_inbox_items()
        if not include_delivered:
            items = [it for it in items if it["kind"] != "delivered"]
        return {"ok": True, "items": items, "node_health": {"local": "online", "mac-mini": "online"}}

    # 1. kapi_inbox_list via injected inbox_provider
    resp_all = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "kapi_inbox_list", "arguments": {"include_remote": True, "include_delivered": True}},
        },
        inbox_provider=fake_provider,
    )
    assert resp_all is not None and resp_all["result"]["isError"] is False
    data_all = _parse_tool_json(resp_all)
    assert len(data_all["items"]) == 2
    assert calls[-1] == {"include_remote": True, "include_delivered": True}

    resp_no_deliv = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "kapi_inbox_list", "arguments": {"include_remote": False, "include_delivered": False}},
        },
        inbox_provider=fake_provider,
    )
    data_nd = _parse_tool_json(resp_no_deliv)
    assert len(data_nd["items"]) == 1
    assert data_nd["items"][0]["item_id"] == "app-budget-001"

    # 2. kapi_decision_inspect surfaces facts_digest, needed_usd, and human-only CLI/Hub instructions
    resp_inspect = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "kapi_decision_inspect", "arguments": {"item_id": "app-budget-001"}},
        },
        inbox_provider=fake_provider,
    )
    assert resp_inspect is not None and resp_inspect["result"]["isError"] is False
    insp = _parse_tool_json(resp_inspect)
    assert insp["ok"] is True
    assert insp["facts_digest"] == "sha256:abc123def456"
    assert insp["needed_usd"] == 2.5
    assert insp["suggested_add_usd"] == 5.0
    assert insp["human_action_required"] is True
    assert insp["mcp_approval_forbidden"] is True
    assert "kapi hub" in insp["instructions"]["policy"]
    assert "kapi inbox decide" in insp["instructions"]["policy"]
    assert "never via MCP" in insp["instructions"]["policy"]
    assert "--item-id app-budget-001" in insp["instructions"]["cli_approve"]
    assert "http://" in insp["instructions"]["hub_url"]

    # Unknown decision item returns clean isError=True
    resp_missing = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "kapi_decision_inspect", "arguments": {"item_id": "does-not-exist"}},
        },
        inbox_provider=fake_provider,
    )
    assert resp_missing is not None and resp_missing["result"]["isError"] is True
    miss_data = _parse_tool_json(resp_missing)
    assert miss_data["error"] == "decision_not_found"

    # 3. Lazy `from . import hub` integration with a fake hub module
    fake_hub = types.ModuleType("kapi.v3.hub")
    fake_hub.collect_inbox = lambda include_remote=True, registry_path=None, nodes_path=None: {  # type: ignore[attr-defined]
        "ok": True,
        "items": _sample_inbox_items(),
        "node_health": {"local": "online"},
        "registry_path": str(registry_path) if registry_path else None,
        "nodes_path": str(nodes_path) if nodes_path else None,
    }
    import kapi.v3 as _kv3

    monkeypatch.setitem(sys.modules, "kapi.v3.hub", fake_hub)
    monkeypatch.setattr(_kv3, "hub", fake_hub, raising=False)
    resp_hub = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {"name": "kapi_inbox_list", "arguments": {"include_delivered": False}},
        },
        registry_path=Path("/tmp/hub.toml"),
        nodes_path=Path("/tmp/nodes.toml"),
    )
    hub_data = _parse_tool_json(resp_hub)
    # Post-filter removes delivered items when hub.collect_inbox doesn't accept include_delivered
    assert [it["item_id"] for it in hub_data["items"]] == ["app-budget-001"]
    assert hub_data["registry_path"] == "/tmp/hub.toml"
    assert hub_data["nodes_path"] == "/tmp/nodes.toml"


def test_mcp_real_store_e2e_goal_status_task_next_and_task_submit(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    db_path = tmp_path / "kapi-v3.db"
    store = KapiStore(db_path)
    goal = store.create_goal(
        title="MCP E2E Goal",
        objective="Verify goal status, task next, and task submit over MCP",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["oracle.py"]),
        total_budget_usd=25.0,
        daily_budget_usd=10.0,
        generator_profile="agy",
        verifier_profile="codex",
        budget_policy="soft",
        max_concurrency=2,
    )
    gid = goal["goal_id"]
    t_a = store.add_task(gid, subject="Update A", description="Set A=2", write_scopes=["src/a.py"])
    t_b = store.add_task(gid, subject="Update B", description="Set B=3", write_scopes=["src/b.py"])
    t_a2 = store.add_task(gid, subject="Update A again", description="Set A=4", write_scopes=["src/a.py"])

    # 1. kapi_goal_status (JSON)
    st_json_resp = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {"name": "kapi_goal_status", "arguments": {"goal_id": gid, "db_path": str(db_path)}},
        }
    )
    assert st_json_resp is not None and st_json_resp["result"]["isError"] is False
    st_data = _parse_tool_json(st_json_resp)
    assert st_data["ok"] is True
    assert st_data["digest"]["goal"]["goal_id"] == gid
    assert st_data["digest"]["budget"]["total_budget_usd"] == 25.0
    assert st_data["parallel_wave"]["max_concurrency"] == 2
    assert st_data["parallel_wave"]["selectable_count"] == 2
    assert len(st_data["parallel_wave"]["blocked_ready_tasks"]) == 1

    # 2. kapi_goal_status (Markdown)
    st_md_resp = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {
                "name": "kapi_goal_status",
                "arguments": {"goal_id": gid, "format": "markdown"},
            },
        },
        db_path=db_path,
    )
    assert st_md_resp is not None and st_md_resp["result"]["isError"] is False
    md_text = st_md_resp["result"]["content"][0]["text"]
    assert "MCP E2E Goal" in md_text
    assert "## Parallel Wave & Ready Summary" in md_text

    # 3. kapi_task_next
    nxt_resp = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 22,
            "method": "tools/call",
            "params": {"name": "kapi_task_next", "arguments": {"goal_id": gid, "max_count": 2}},
        },
        db_path=db_path,
    )
    assert nxt_resp is not None and nxt_resp["result"]["isError"] is False
    nxt_data = _parse_tool_json(nxt_resp)
    assert {t["task_id"] for t in nxt_data["selectable_tasks"]} == {t_a["task_id"], t_b["task_id"]}
    assert [b["task_id"] for b in nxt_data["blocked_ready_tasks"]] == [t_a2["task_id"]]

    # 4. kapi_task_submit (passing attempt promotes to goal_branch)
    co_a = _hd.checkout_task(
        store, gid, task_id=t_a["task_id"], caller_host="agy", worktree_base=tmp_path / "wts"
    )
    (Path(co_a["worktree_path"]) / "src" / "a.py").write_text("A = 2\n", encoding="utf-8")

    sub_ok_resp = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 23,
            "method": "tools/call",
            "params": {
                "name": "kapi_task_submit",
                "arguments": {
                    "goal_id": gid,
                    "attempt_id": co_a["attempt_id"],
                    "lease_token": co_a["lease_token"],
                    "db_path": str(db_path),
                },
            },
        }
    )
    assert sub_ok_resp is not None and sub_ok_resp["result"]["isError"] is False
    sub_ok = _parse_tool_json(sub_ok_resp)
    assert sub_ok["ok"] is True
    assert sub_ok["attempt_status"] == "verified"
    assert sub_ok["archived_patch"] is None
    assert {t["task_id"] for t in sub_ok["next_ready_tasks"]} == {t_b["task_id"], t_a2["task_id"]}
    assert "A = 2" in _git(repo, "show", f"{goal['goal_branch']}:src/a.py")

    # 5. kapi_task_submit (write-scope violation rejects cleanly and returns archived_patch)
    co_bad = _hd.checkout_task(
        store, gid, task_id=t_a2["task_id"], caller_host="agy", worktree_base=tmp_path / "wts"
    )
    (Path(co_bad["worktree_path"]) / "src" / "b.py").write_text("B = 999\n", encoding="utf-8")

    sub_bad_resp = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 24,
            "method": "tools/call",
            "params": {
                "name": "kapi_task_submit",
                "arguments": {
                    "goal_id": gid,
                    "attempt_id": co_bad["attempt_id"],
                    "lease_token": co_bad["lease_token"],
                },
            },
        },
        db_path=db_path,
    )
    assert sub_bad_resp is not None and sub_bad_resp["result"]["isError"] is False
    sub_bad = _parse_tool_json(sub_bad_resp)
    assert sub_bad["ok"] is False
    assert sub_bad["archived_patch"] is not None
    assert Path(sub_bad["archived_patch"]).is_file()
    assert isinstance(sub_bad["next_ready_tasks"], list)

    # 6. kapi_task_submit with bad lease_token returns clean isError=True conflict
    co_bad_tok = _hd.checkout_task(
        store, gid, task_id=t_b["task_id"], caller_host="agy", worktree_base=tmp_path / "wts"
    )
    bad_tok_resp = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 25,
            "method": "tools/call",
            "params": {
                "name": "kapi_task_submit",
                "arguments": {
                    "goal_id": gid,
                    "attempt_id": co_bad_tok["attempt_id"],
                    "lease_token": "wrong-token",
                },
            },
        },
        db_path=db_path,
    )
    assert bad_tok_resp is not None and bad_tok_resp["result"]["isError"] is True
    assert _parse_tool_json(bad_tok_resp)["error"] == "conflict"
    _hd.abort_attempt(store, gid, co_bad_tok["attempt_id"], co_bad_tok["lease_token"])

    # 7. Invalid params (-32602) on bool max_count or unexpected arguments
    bad_param_resp = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 26,
            "method": "tools/call",
            "params": {"name": "kapi_task_next", "arguments": {"goal_id": gid, "max_count": True}},
        },
        db_path=db_path,
    )
    assert bad_param_resp is not None and bad_param_resp["error"]["code"] == -32602


def test_mcp_rejects_forbidden_approval_tools_without_mutating_db(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    db_path = tmp_path / "approval-guard.db"
    store = KapiStore(db_path)
    goal = store.create_goal(
        title="Guarded Approval Goal",
        objective="Ensure MCP cannot approve or mutate budget",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["oracle.py"]),
        total_budget_usd=10.0,
        daily_budget_usd=5.0,
        generator_profile="agy",
        verifier_profile="codex",
    )
    gid = goal["goal_id"]
    app = store.request_human_approval(
        goal_id=gid,
        kind="budget_override",
        title="Need +$5 total budget",
        details={"needed_usd": 3.0, "suggested_add_usd": 5.0},
    )
    rev_before = store.get_goal(gid)["revision"]

    for forbidden_name in ("kapi_approve", "decide_approval", "kapi_budget_bump", "kapi_goal_resume"):
        resp = _mcp.handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": f"forbid-{forbidden_name}",
                "method": "tools/call",
                "params": {
                    "name": forbidden_name,
                    "arguments": {
                        "approval_id": app["approval_id"],
                        "decision": "approve",
                        "add_total_budget_usd": 100.0,
                    },
                },
            },
            db_path=db_path,
        )
        assert resp is not None
        assert "error" in resp
        assert resp["error"]["code"] == -32601
        assert "tool_not_found_or_forbidden" in resp["error"]["message"]
        assert resp["error"]["data"]["error"] == "tool_not_found_or_forbidden"

    # DB state MUST remain 100% untouched.
    pending = store.list_approvals(gid, status="pending")
    assert len(pending) == 1
    assert pending[0]["approval_id"] == app["approval_id"]
    assert pending[0]["status"] == "pending"
    after_goal = store.get_goal(gid)
    assert after_goal["revision"] == rev_before
    assert after_goal["total_budget_usd"] == 10.0

    # Local fallback inbox (when hub isn't installed) can still read & inspect it read-only.
    fb_resp = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": "inspect-fallback",
            "method": "tools/call",
            "params": {"name": "kapi_decision_inspect", "arguments": {"item_id": app["approval_id"]}},
        },
        db_path=db_path,
    )
    assert fb_resp is not None and fb_resp["result"]["isError"] is False
    fb_data = _parse_tool_json(fb_resp)
    assert fb_data["needed_usd"] == 3.0
    assert fb_data["facts_digest"]
    assert fb_data["mcp_approval_forbidden"] is True


def test_mcp_truncates_oversized_tool_output_with_head_and_tail_marker() -> None:
    huge_payload = "HEAD_SENTINEL_" + ("X" * 25_000) + "_TAIL_SENTINEL"
    truncated = _mcp.truncate_tool_output(huge_payload, max_chars=12_000)
    assert len(truncated) <= 12_000
    assert truncated.startswith("HEAD_SENTINEL_")
    assert truncated.endswith("_TAIL_SENTINEL")
    assert "truncated" in truncated

    # Also verify end-to-end through tools/call
    resp = _mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "kapi_inbox_list", "arguments": {}},
        },
        inbox_provider=lambda: {
            "ok": True,
            "items": [
                {"item_id": f"item-{i}", "summary": "S" * 500}
                for i in range(60)
            ],
        },
    )
    assert resp is not None
    text = resp["result"]["content"][0]["text"]
    assert len(text) <= _mcp.MAX_TOOL_OUTPUT_CHARS
    assert "truncated" in text
    assert "item-0" in text
    assert "item-59" in text


def test_serve_stdio_roundtrip_newline_content_length_and_malformed_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Build mixed stream: newline-delimited JSON, notification, malformed JSON,
    # Content-Length framed UTF-8 JSON (with Content-Type header), and forbidden tool call.
    cl_body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "kapi_inbox_list", "arguments": {"include_delivered": False}},
        },
        ensure_ascii=False,
    )
    cl_frame = (
        f"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
        f"Content-Length: {len(cl_body.encode('utf-8'))}\r\n\r\n"
        f"{cl_body}"
    )

    # Also include a Content-Length frame with multi-byte UTF-8 chars to test exact byte counting
    utf8_body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "kapi_decision_inspect", "arguments": {"item_id": "审批-001"}},
        },
        ensure_ascii=False,
    )
    utf8_frame = f"Content-Length: {len(utf8_body.encode('utf-8'))}\r\n\r\n{utf8_body}"

    stream_text = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        + "{not valid json\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}) + "\n"
        + cl_frame
        + utf8_frame
        + json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "kapi_approve", "arguments": {"approval_id": "x"}},
            }
        )
        + "\n"
    )

    stdin = io.StringIO(stream_text)
    stdout = io.StringIO()

    def provider() -> dict[str, Any]:
        return {
            "ok": True,
            "items": [
                *_sample_inbox_items(),
                {
                    "item_id": "审批-001",
                    "goal_id": "goal-cn",
                    "priority": "P0",
                    "kind": "approval",
                    "title": "预算审批",
                    "facts_digest": "sha256:cn-digest",
                    "needed_usd": 4.2,
                },
            ],
        }

    rc = _mcp.serve_stdio(stdin=stdin, stdout=stdout, inbox_provider=provider)
    assert rc == 0

    raw_lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
    # Expected responses: id=1, parse error (id=None), id=2, id=3, id=4, id=5, id=6 (notification emits nothing!)
    assert len(raw_lines) == 7
    responses = [json.loads(line) for line in raw_lines]

    assert responses[0]["id"] == 1 and responses[0]["result"]["protocolVersion"] == _mcp.MCP_PROTOCOL_VERSION
    assert responses[1]["id"] is None and responses[1]["error"]["code"] == -32700
    assert responses[2] == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert responses[3]["id"] == 3 and len(responses[3]["result"]["tools"]) == 5

    inbox_data = _parse_tool_json(responses[4])
    assert responses[4]["id"] == 4
    assert all(it["kind"] != "delivered" for it in inbox_data["items"])

    insp_cn = _parse_tool_json(responses[5])
    assert responses[5]["id"] == 5
    assert insp_cn["facts_digest"] == "sha256:cn-digest"
    assert insp_cn["needed_usd"] == 4.2

    assert responses[6]["id"] == 6
    assert responses[6]["error"]["code"] == -32601
    assert "tool_not_found_or_forbidden" in responses[6]["error"]["message"]

    # Diagnostics went to stderr, never polluting stdout
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "JSON parse error" in captured.err
