"""Comprehensive tests for Kapi v2.0.0 Wave 3: 6 NativeWorker Clients + 7 Patterns + Pure-Stdlib Transports."""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import cli_events as _cli_events
from kapi.v3 import orca_client as _orca_client
from kapi.v3 import providers as _prov
from kapi.v3 import router as _router


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(repo), *args],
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
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


# ---------------------------------------------------------------------------
# 1. Six First-Class NativeWorker Clients
# ---------------------------------------------------------------------------


def test_all_six_first_class_providers_registered_and_build_native_argv(tmp_path: Path) -> None:
    schema_path = tmp_path / "out.schema.json"
    schema_path.write_text('{"type":"object"}', encoding="utf-8")
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")

    # 1. Antigravity (agy)
    agy = _prov.get_native_worker("agy")
    req = _prov.NativeRunRequest(
        prompt="implement X",
        cwd=tmp_path,
        model="gemini-4-neon-high",
        effort="high",
        schema_path=schema_path,
        settings_path=settings_path,
        session_id="agy-sess-1",
    )
    argv = agy.build_start_argv(req)
    assert argv[:2] == ["agy", "--mode"]
    assert "--output-format" in argv and "stream-json" in argv
    assert "--effort" in argv and "high" in argv
    assert "--json-schema" in argv
    assert "--settings" in argv and str(settings_path) in argv
    resume_argv = agy.build_resume_argv(req)
    assert "--resume" in resume_argv and "agy-sess-1" in resume_argv
    assert agy.acp_argv() == ["agy", "acp"]

    # 2. Codex — CRITICAL: exec resume & fork MUST re-pass reasoning_effort!
    codex = _prov.get_native_worker("codex")
    c_req = _prov.NativeRunRequest(
        prompt="fix bug",
        cwd=tmp_path,
        model="gpt-6.3-astra",
        effort="xhigh",
        schema_path=schema_path,
        session_id="cdx-thread-7",
        subagents=False,
    )
    c_start = codex.build_start_argv(c_req)
    assert c_start[:2] == ["codex", "exec"]
    assert "--output-schema" in c_start and str(schema_path) in c_start
    assert "--no-subagents" in c_start
    assert 'model_reasoning_effort="xhigh"' in c_start
    c_resume = codex.build_resume_argv(c_req)
    assert c_resume[:6] == ["codex", "exec", "--sandbox", "workspace-write", "resume", "cdx-thread-7"]
    assert "--no-subagents" not in c_resume
    assert 'model_reasoning_effort="xhigh"' in c_resume  # Dropped by Codex unless re-passed!
    c_fork = codex.build_fork_argv(c_req)
    assert c_fork[:6] == ["codex", "exec", "--sandbox", "workspace-write", "fork", "cdx-thread-7"]
    assert 'model_reasoning_effort="xhigh"' in c_fork
    assert codex.app_server_argv() == ["codex", "app-server"]

    # 3. Claude Code
    claude = _prov.get_native_worker("claude")
    cl_req = _prov.NativeRunRequest(
        prompt="review code",
        cwd=tmp_path,
        model="claude-sonnet-4-6",
        effort="xhigh",  # maps to "max"
        json_schema={"type": "object"},
        session_id="cl-sess-9",
        subagents=True,
        agents_config={"auditor": {"description": "Read-only auditor"}},
        mcp_config_path=settings_path,
    )
    cl_start = claude.build_start_argv(cl_req)
    assert "--output-format" in cl_start and "stream-json" in cl_start and "--verbose" in cl_start
    assert "--effort" in cl_start and "max" in cl_start
    assert "--json-schema" in cl_start
    assert "--forward-subagent-text" in cl_start
    assert "--agents" in cl_start
    assert "--mcp-config" in cl_start
    cl_fork = claude.build_fork_argv(cl_req)
    assert "--resume" in cl_fork and "--fork-session" in cl_fork

    # 4. Orca
    orca = _prov.get_native_worker("orca")
    o_req = _prov.NativeRunRequest(
        prompt="run worker",
        cwd=tmp_path,
        model="gpt-6.3-astra",
        effort="high",
        timeout_sec=180,
        environment="mac-mini",
        retry_of="disp-123",
    )
    o_argv = orca.build_start_argv(o_req)
    assert "--environment" in o_argv and "mac-mini" in o_argv
    assert "--effort" in o_argv and "high" in o_argv
    assert "--timeout-ms" in o_argv and "180000" in o_argv
    assert "--retry-of" in o_argv and "disp-123" in o_argv
    assert "models" in orca.discover_models_argv("codex")
    assert "agent-context" in orca.agent_context_argv(worktree_path=tmp_path)
    assert "--comment" in orca.worktree_comment_argv(worktree_path=tmp_path, comment="hi")
    assert "reference" in orca.reference_add_argv(worktree_path=tmp_path, path_or_url="docs/a.md")

    # 5. T3 Code
    t3 = _prov.get_native_worker("t3")
    t3_req = _prov.NativeRunRequest(prompt="go", cwd=tmp_path, model="gpt-5", effort="high", session_id="thr-1")
    t3_start = t3.build_start_argv(t3_req)
    assert "--option" in t3_start and "reasoningEffort=high" in t3_start
    t3_res = t3.build_resume_argv(t3_req)
    assert t3_res[:3] == ["t3", "thread", "send"] and "reasoningEffort=high" in t3_res
    assert "configure" in t3.build_configure_argv(thread_id="thr-1", effort="medium")
    assert "unsettle" in t3.build_settle_argv(thread_id="thr-1", settle=False)

    # 6. MiniMax Code (`mcode`) + built-in profile preserved alongside HTTP `minimax`
    mcode = _prov.get_native_worker("mcode")
    m_req = _prov.NativeRunRequest(
        prompt="build feature",
        cwd=tmp_path,
        model="MiniMax-M4",
        effort="high",
        permission_mode="auto",
        max_steps=40,
        timeout_sec=300,
        session_id="mc-sess-4",
    )
    m_start = mcode.build_start_argv(m_req)
    assert m_start[:3] == ["mcode", "exec", "--output-format=stream-json"]
    assert "--effort" in m_start and "high" in m_start
    assert "--max-steps" in m_start and "40" in m_start
    assert "--timeout" in m_start and "300" in m_start
    m_res = mcode.build_resume_argv(m_req)
    assert "--session" in m_res and "mc-sess-4" in m_res
    assert "@minimax-ai/code-acp" in mcode.acp_argv()
    assert _router.resolve_profile("mcode").protocol == "mcode"
    assert _router.resolve_profile("minimax").adapter == "openai_compat"
    assert _orca_client.resolve_orca_agent_id("mcode") == "mcode"
    dec = _cli_events.decode("mcode", '{"type":"result","result":"ok","usage":{"input_tokens":10,"output_tokens":5}}\n')
    assert dec.output == "ok"


# ---------------------------------------------------------------------------
# 2. Pattern 1: Passive Capability Probe + Versioned ProviderSnapshot
# ---------------------------------------------------------------------------


def test_passive_probe_snapshot_caches_by_binary_fingerprint(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake-agy"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    calls: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        calls.append(list(cmd))
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="agy 1.6.4\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="--effort --json-schema --resume acp\n", stderr="")

    snap1 = _prov.probe_cli_snapshot("antigravity", str(fake_bin), _prov.ProviderCapabilities(), runner=fake_runner)
    snap2 = _prov.probe_cli_snapshot("antigravity", str(fake_bin), _prov.ProviderCapabilities(), runner=fake_runner)
    assert snap1.binary_version == "agy 1.6.4"
    assert snap1.capabilities.acp_transport is True
    assert snap1.capabilities.effort_control is True
    assert snap1.is_fresh()
    assert snap1 == snap2
    assert len(calls) == 2  # Cached on second call!


# ---------------------------------------------------------------------------
# 3. Pattern 2: Warm Retry 9-Field Gate + Cold-Start Control Group
# ---------------------------------------------------------------------------


def test_warm_retry_nine_field_gate_and_cold_control_group() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    prior = _prov.record_provider_session(
        conn,
        goal_id="g1",
        task_id="t1",
        attempt_id="att-1",
        provider="codex",
        provider_instance="inst-abc",
        native_session_id="sess-999",
        native_turn_id="turn-1",
        parent_attempt_id="att-1",
        goal_revision=3,
        base_commit="deadbeef",
        worktree_identity="/tmp/wt-1",
        permission_fingerprint="tools",
        model_identity="openai:gpt-6.3-astra",
        retry_strategy="cold_forced",
    )
    loaded = _prov.latest_provider_session(conn, goal_id="g1", task_id="t1")
    assert loaded is not None and loaded["native_session_id"] == "sess-999"

    good_ctx = {
        "provider_instance": "inst-abc",
        "parent_attempt_id": "att-1",
        "goal_revision": 3,
        "base_commit": "deadbeef",
        "worktree_identity": "/tmp/wt-1",
        "permission_fingerprint": "tools",
        "model_identity": "openai:gpt-6.3-astra",
    }
    ok_dec = _prov.evaluate_warm_retry_eligibility(loaded, current_context=good_ctx, prefer_fork=False)
    assert ok_dec.eligible is True and ok_dec.strategy == "warm_resume" and ok_dec.native_session_id == "sess-999"

    fork_dec = _prov.evaluate_warm_retry_eligibility(loaded, current_context=good_ctx, prefer_fork=True)
    assert fork_dec.eligible is True and fork_dec.strategy == "warm_fork"

    # Mutating ANY single field among the 9 MUST fail closed to cold_forced!
    for key, bad_val in [
        ("provider_instance", "inst-other"),
        ("goal_revision", 4),
        ("base_commit", "cafebabe"),
        ("worktree_identity", "/tmp/wt-2"),
        ("permission_fingerprint", "text"),
        ("model_identity", "anthropic:claude-sonnet-4-6"),
        ("parent_attempt_id", "att-other"),
    ]:
        bad_ctx = {**good_ctx, key: bad_val}
        dec = _prov.evaluate_warm_retry_eligibility(loaded, current_context=bad_ctx)
        assert dec.eligible is False and dec.strategy == "cold_forced"
        assert key in dec.mismatched_fields

    # Control rate = 1.0 deterministically routes to cold_control
    ctrl = _prov.evaluate_warm_retry_eligibility(loaded, current_context=good_ctx, control_rate=1.0)
    assert ctrl.eligible is False and ctrl.strategy == "cold_control"
    assert _prov.warm_retry_telemetry_summary(conn, "g1")["cold_forced"] == 1


# ---------------------------------------------------------------------------
# 4. Pattern 4: usage_limit Account-Quota Auto-Recovery vs Bare 429
# ---------------------------------------------------------------------------


def test_usage_limit_distinguishes_provider_quota_from_bare_429() -> None:
    now = 1_800_000_000.0
    # Structured provider_quota with valid future resetAt (2h) -> auto_resumable!
    u_ok = _prov.classify_usage_limit(
        "usage_limit_reached",
        {"type": "usage_limit", "resetAt": now + 7200},
        now=now,
    )
    assert u_ok.kind == "provider_quota"
    assert u_ok.auto_resumable is True
    assert u_ok.wait_kind == "quota"
    assert u_ok.reset_at == pytest.approx(now + 7200)

    # Stale or > 8 days resetAt -> fail closed (auto_resumable=False)
    u_far = _prov.classify_usage_limit("usage_limit", {"resetAt": now + 10 * 86400}, now=now)
    assert u_far.auto_resumable is False and u_far.reason == "reset_at_out_of_window"

    # Missing resetAt -> fail closed
    u_no_ts = _prov.classify_usage_limit("weekly plan limit reached", now=now)
    assert u_no_ts.kind == "provider_quota" and u_no_ts.auto_resumable is False

    # Bare HTTP 429 -> NEVER auto-resumable as quota wait
    u_429 = _prov.classify_usage_limit("HTTP 429 Too Many Requests", now=now)
    assert u_429.kind == "rate_limit_429" and u_429.auto_resumable is False


# ---------------------------------------------------------------------------
# 5. Pattern 5, 6, 7: Turn Lifecycle, Hidden Git Checkpoints, RunawayGuard, Transports
# ---------------------------------------------------------------------------


def test_turn_lifecycle_outbox_lanes_and_runaway_guard() -> None:
    lc = _prov.TurnLifecycle()
    assert lc.transition("starting") == "starting"
    assert lc.transition("tool_running", "pytest") == "tool_running"
    assert lc.transition("interrupting", "runaway") == "interrupting"
    assert lc.transition("interrupted") == "interrupted"

    ordered = _prov.prioritize_outbox_messages(
        [
            {"id": "p1", "lane": "progress", "created_at": 1.0},
            {"id": "a1", "lane": "approval", "created_at": 2.0},
            {"id": "c1", "lane": "control", "created_at": 3.0},
        ]
    )
    assert [m["id"] for m in ordered] == ["c1", "a1", "p1"]

    guard = _prov.RunawayGuard(action_threshold=3, polling_threshold=3, result_threshold=3, error_family_threshold=3)
    assert guard.record_action("read_file", {"path": "a.py"}) is None
    assert guard.record_action("read_file", {"path": "a.py"}) is None
    sig = guard.record_action("read_file", {"path": "a.py"})
    assert sig is not None and sig.kind == "exact_action_repeat"

    g_poll = _prov.RunawayGuard(polling_threshold=3)
    g_poll.record_action("poll", {"id": 1}, is_polling=True)
    g_poll.record_action("poll", {"id": 2}, is_polling=True)
    p_sig = g_poll.record_action("poll", {"id": 3}, is_polling=True)
    assert p_sig is not None and p_sig.kind == "polling_repeat"

    g_err = _prov.RunawayGuard(error_family_threshold=3)
    g_err.record_result("", error_text="Connection refused on port 5001")
    g_err.record_result("", error_text="Connection refused on port 5002")
    e_sig = g_err.record_result("", error_text="Connection refused on port 5003")
    assert e_sig is not None and e_sig.kind == "same_error_family"


def test_attempt_hidden_git_checkpoint_does_not_mutate_head_or_sign_oracle(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    head_before = _git(repo, "rev-parse", "HEAD")
    (repo / "dirty.py").write_text("WIP = True\n", encoding="utf-8")

    ckpt = _prov.create_attempt_checkpoint(repo, goal_id="goal-abc", attempt_id="att-42")
    assert ckpt["ok"] is True
    assert ckpt["oracle_valid"] is False
    assert ckpt["ref"] == "refs/kapi/checkpoints/goal-abc/att-42"
    assert _git(repo, "rev-parse", "HEAD") == head_before  # HEAD untouched!
    assert "dirty.py" in _git(repo, "ls-tree", "--name-only", ckpt["commit_sha"])
    listed = _prov.list_attempt_checkpoints(repo, "goal-abc")
    assert any(item["ref"] == ckpt["ref"] for item in listed)


def test_pure_stdlib_acp_and_codex_app_server_transports(tmp_path: Path) -> None:
    class _FakeProc:
        def __init__(self, responses: list[dict[str, Any]]) -> None:
            self.sent: list[dict[str, Any]] = []
            self._responses = list(responses)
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
            if not self._responses:
                return ""
            return json.dumps(self._responses.pop(0)) + "\n"

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    acp_proc = _FakeProc(
        [
            {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}},
            {"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "acp-s1"}},
            {"jsonrpc": "2.0", "method": "session/update", "params": {"text": "working"}},
            {"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}},
        ]
    )
    with _prov.AcpStdioClient(["agy", "acp"], popen_fn=lambda *a, **kw: acp_proc) as client:
        assert client.initialize()["protocolVersion"] == 1
        assert client.session_new(cwd=tmp_path, meta={"kapi_goal": "g1"})["sessionId"] == "acp-s1"
        res = client.session_prompt(session_id="acp-s1", prompt="hello")
        assert res["stopReason"] == "end_turn"
        assert len(client.notifications) == 1
        client.session_cancel(session_id="acp-s1")
        assert acp_proc.sent[-1]["method"] == "session/cancel"

    cdx_proc = _FakeProc(
        [
            {"jsonrpc": "2.0", "id": 1, "result": {"threadId": "thr-9"}},
            {"jsonrpc": "2.0", "id": 2, "result": {"turnId": "trn-2", "status": "completed"}},
            {"jsonrpc": "2.0", "id": 3, "result": {"interrupted": True}},
        ]
    )
    with _prov.CodexAppServerClient(["codex", "app-server"], popen_fn=lambda *a, **kw: cdx_proc) as app:
        assert app.thread_start(cwd=tmp_path, model="gpt-6.3-astra")["threadId"] == "thr-9"
        t_res = app.turn_start(thread_id="thr-9", prompt="fix", reasoning_effort="high")
        assert t_res["turnId"] == "trn-2"
        assert cdx_proc.sent[1]["params"]["reasoningEffort"] == "high"
        assert app.turn_interrupt(thread_id="thr-9", turn_id="trn-2")["interrupted"] is True
