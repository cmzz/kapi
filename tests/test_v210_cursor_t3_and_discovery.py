"""Empirical tests for Kapi v2.1.0:
1. Step-0 Subprocess Zero-Pollution Isolation (Codex/Claude Verifier + KAPI_INTERNAL_SUBPROCESS hook gate)
2. 7 First-Class Native Clients including CursorWorker & full T3Code warm-retry parity
3. 4-Channel Bidirectional Discovery (Skills, Gated SessionStart, Single-Instance MCP, Reversible doctor --wire)
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from kapi import doctor as _doctor
from kapi import engines as _engines
from kapi import wiring as _wiring
from kapi.v3 import cli_events as _cli_events
from kapi.v3 import mcp_server as _mcp
from kapi.v3 import providers as _providers
from kapi.v3 import router as _router
from kapi.v3 import t3_worker as _t3_worker
from kapi.v3.store import KapiStore

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HOOK = REPO_ROOT / "plugins" / "kapi" / "hooks" / "index-session.sh"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), *args], check=True, capture_output=True)


def test_step0_verifier_and_worker_zero_pollution_isolation(tmp_path: Path) -> None:
    # 1. Codex Verifier disables kapi@kapi plugin even with KAPI_CODEX_KEEP_MCP=1,
    #    and only emits mcp_servers.kapi.enabled=false when [mcp_servers.kapi] exists in config.toml
    empty_home = tmp_path / "empty_codex_home"
    empty_home.mkdir()
    v_flags_empty = _engines.codex_disable_mcp_args(
        env={"CODEX_HOME": str(empty_home), "KAPI_CODEX_KEEP_MCP": "1"}, allow_env_allowlist=False
    )
    assert "features.apps=false" in v_flags_empty
    assert 'plugins."kapi@kapi".enabled=false' in v_flags_empty
    assert "mcp_servers.kapi.enabled=false" not in v_flags_empty

    cfg_home = tmp_path / "cfg_codex_home"
    cfg_home.mkdir()
    (cfg_home / "config.toml").write_text('[mcp_servers.kapi]\ncommand = "kapi"\nargs = ["mcp"]\n', encoding="utf-8")
    v_flags = _engines.codex_disable_mcp_args(
        env={"CODEX_HOME": str(cfg_home), "KAPI_CODEX_KEEP_MCP": "1"}, allow_env_allowlist=False
    )
    assert "mcp_servers.kapi.enabled=false" in v_flags
    assert 'plugins."kapi@kapi".enabled=false' in v_flags

    # 2. Scrubbed envs always inject KAPI_INTERNAL_SUBPROCESS sentinel
    assert _engines._scrubbed_review_env("codex").get("KAPI_INTERNAL_SUBPROCESS") == "verifier"
    assert _engines._scrubbed_review_env("claude").get("KAPI_INTERNAL_SUBPROCESS") == "verifier"
    p_codex = _router.resolve_profile("codex")
    assert _router._scrubbed_worker_env(p_codex).get("KAPI_INTERNAL_SUBPROCESS") == "worker"

    # 3. Claude readonly review passes --strict-mcp-config and --disable-slash-commands
    seen_cmd: list[str] = []

    def _fake_run(cmd, **kw):
        seen_cmd.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, b'{"verdict":"approve","summary":"ok","findings":[]}', b"")

    eng = _engines.ClaudeEngine("claude")
    schema = tmp_path / "schema.json"
    schema.write_text("{}", encoding="utf-8")
    inputs = _engines.ReviewRunInputs(
        repo_root=tmp_path,
        focus_text="review",
        schema_path=schema,
        review_out=tmp_path / "out.json",
        events_out=tmp_path / "ev.log",
        timeout_sec=30,
        portable_timeout=Path("timeout"),
        readonly=True,
    )
    orig_run = _engines.subprocess.run
    _engines.subprocess.run = _fake_run  # type: ignore[assignment]
    try:
        rc = eng.run(inputs)
    finally:
        _engines.subprocess.run = orig_run
    assert rc == 0
    assert "--strict-mcp-config" in seen_cmd
    assert "--disable-slash-commands" in seen_cmd
    assert "--permission-mode" in seen_cmd and "plan" in seen_cmd


def test_gated_session_start_hook_zero_noise_and_active_goal_card(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    plain_repo = tmp_path / "plain_repo"
    plain_repo.mkdir()
    _git(plain_repo, "init", "-b", "main")

    payload = json.dumps({"cwd": str(plain_repo), "session_id": "sess-1", "transcript_path": ""})
    base_env = {**os.environ, "HOME": str(fake_home), "KAPI_HOME": str(fake_home / ".kapi")}
    base_env.pop("KAPI_INTERNAL_SUBPROCESS", None)

    # 1. Plain repo without active Kapi goal -> strictly 0 bytes stdout
    p_plain = subprocess.run(["bash", str(INDEX_HOOK)], input=payload, text=True, capture_output=True, env=base_env, check=True)
    assert p_plain.stdout == ""

    # 2. Active repo with default_db_path under $HOME/.kapi/v3/ (including '#' in path and ~/.kapi existing!)
    (fake_home / ".kapi").mkdir(parents=True, exist_ok=True)
    kapi_repo = fake_home / "work" / "repo#1"
    kapi_repo.mkdir(parents=True)
    _git(kapi_repo, "init", "-b", "main")
    mangled = str(kapi_repo.resolve()).replace("/", "-").lstrip("-")
    db_path = fake_home / ".kapi" / "v3" / mangled / "kapi-v3.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    st = KapiStore(db_path)
    g = st.create_goal(title="Demo", objective="Obj", repo_root=kapi_repo, base_branch="main", oracle_cmd="true", total_budget_usd=5.0, daily_budget_usd=5.0)
    st.request_human_approval(goal_id=g["goal_id"], kind="budget", title="Need approval", details={"needed_usd": 1.0})
    with st._tx() as conn:
        conn.execute("UPDATE goals SET phase='needs_human' WHERE goal_id=?", (g["goal_id"],))

    active_payload = json.dumps({"cwd": str(kapi_repo), "session_id": "sess-2", "transcript_path": ""})
    t0 = time.monotonic()
    p_active = subprocess.run(["bash", str(INDEX_HOOK)], input=active_payload, text=True, capture_output=True, env=base_env, check=True)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    lines = [ln for ln in p_active.stdout.splitlines() if ln.strip()]
    assert 1 <= len(lines) <= 3, p_active.stdout
    assert "[Kapi Active]" in lines[0] and g["goal_id"] in lines[0]
    assert f"--goal-id {g['goal_id']}" in p_active.stdout
    assert "kapi inbox (" in p_active.stdout
    assert "kapi inbox decide --help" in p_active.stdout and "127.0.0.1:8770/#inbox" in p_active.stdout
    assert elapsed_ms < 1500.0
    # Validate emitted CLI commands against actual kapi CLI parser
    from kapi import cli as _cli
    p_cli = _cli._build_parser()
    assert p_cli.parse_args(["goal", "digest", "--goal-id", g["goal_id"]]).goal_id == g["goal_id"]
    assert p_cli.parse_args(["inbox"])._cmd_path == "inbox"

    # 3. Inside KAPI_INTERNAL_SUBPROCESS=verifier -> strictly 0 bytes stdout even on active repo!
    iso_env = {**base_env, "KAPI_INTERNAL_SUBPROCESS": "verifier"}
    p_iso = subprocess.run(["bash", str(INDEX_HOOK)], input=active_payload, text=True, capture_output=True, env=iso_env, check=True)
    assert p_iso.stdout == ""


def test_cursor_seventh_first_class_client_and_cli_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "cursor" in _providers.FIRST_CLASS_PROVIDERS
    assert len(_providers.FIRST_CLASS_PROVIDERS) == 7
    cw = _providers.get_native_worker("cursor")
    assert isinstance(cw, _providers.CursorWorker)
    assert isinstance(_providers.get_native_worker("cursor-agent"), _providers.CursorWorker)

    # Probe with agent-only installation (cursor-agent missing) + real default subprocess runner check
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_agent = fake_bin / "agent"
    fake_agent.write_text("#!/bin/sh\necho '2026.01.28-test --print --output-format --workspace'\n", encoding="utf-8")
    fake_agent.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    snap = cw.probe(ttl_sec=0.0)
    assert snap.provider == "cursor" and snap.binary_path.endswith("agent") and "2026.01.28-test" in snap.binary_version

    # observe() parses Cursor chatId AND T3 runId
    obs_cur = _providers.clients._parse_jsonl_session_fields(json.dumps({"type": "result", "chatId": "c-7", "runId": "r-9", "result": "ok"}))
    assert obs_cur["native_session_id"] == "c-7" and obs_cur["native_turn_id"] == "r-9"
    # Host, CLI & paths.from_env contracts accept agy, cursor and t3
    from kapi import cli as _cli, paths as _paths
    from kapi.v3 import host as _host
    assert "cursor" in _host.HOST_CHOICES and "t3" in _host.HOST_CHOICES
    for rh in ("agy", "cursor", "t3"):
        ns = _cli._build_parser().parse_args(["init", "--runtime-host", rh])
        assert ns.runtime_host == rh
        for k, v in {
            "KAPI_REPO_ROOT": str(tmp_path), "KAPI_PROJ_KEY": "pk", "KAPI_TASK_LOG_DIR": str(tmp_path),
            "KAPI_RUN_TS": "t", "KAPI_RUN_DIR": str(tmp_path), "KAPI_STATE_JSON": str(tmp_path / "s.json"),
            "KAPI_STATE_MD": str(tmp_path / "s.md"), "KAPI_INDEX_FILE": str(tmp_path / "i.md"),
            "KAPI_SCHEMA_PATH": str(tmp_path / "sc.json"), "KAPI_RUN_EVENTS": str(tmp_path / "ev.log"),
            "KAPI_RUNTIME_HOST": rh,
        }.items():
            monkeypatch.setenv(k, v)
        loaded = _paths._load_from_env()
        assert loaded is not None and loaded.runtime_host == rh

    req = _providers.NativeRunRequest(prompt="fix bug", cwd=tmp_path, model="sonnet-4", session_id="chat-77")
    s_argv = cw.build_start_argv(req)
    assert s_argv[:4] == ["agent", "--print", "--output-format", "stream-json"]
    assert "--force" in s_argv and "--sandbox" in s_argv and "enabled" in s_argv
    assert "--workspace" in s_argv and str(tmp_path) in s_argv
    assert "--model" in s_argv and "sonnet-4" in s_argv

    r_argv = cw.build_resume_argv(req)
    assert "--resume" in r_argv and "chat-77" in r_argv

    ro_argv = cw.build_readonly_argv(req)
    assert "--mode" in ro_argv and "plan" in ro_argv
    assert "--force" not in ro_argv and "--approve-mcps" not in ro_argv

    # Router profile + dispatch_profile warm resume + chatId decoding
    prof = _router.resolve_profile("cursor-agent")
    assert prof.name == "cursor" and _router._protocol(prof) == "cursor"
    seen: list[list[str]] = []

    def _fake_runner(cmd, **kw):
        seen.append(list(cmd))
        out = json.dumps({"type": "result", "chatId": "chat-99", "result": "patched", "turn_id": "tn-cursor-1"}) + "\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    res = _router.dispatch_profile(
        prof, prompt="patch", cwd=tmp_path, runner=_fake_runner,
        resume_session_id="chat-88", retry_strategy="warm_resume",
    )
    assert res.ok is True and res.session_id == "chat-99" and res.turn_id == "tn-cursor-1"
    assert "--workspace" in seen[0] and "--resume" in seen[0] and "chat-88" in seen[0]
    assert "--model" in seen[0] and "claude-sonnet-4-6" in seen[0]
    assert _router.infer_underlying_vendor(prof) == "anthropic"

    dec = _cli_events.decode("cursor", json.dumps({"type": "result", "chat_id": "cid-42", "result": "ok"}) + "\n")
    assert dec.session == "cid-42"


def test_t3code_first_class_warm_retry_and_turn_id(tmp_path: Path) -> None:
    prof = _router.ModelProfile(
        name="t3code", vendor="t3", adapter="cli", tier="premium",
        model="gpt-5.4", cli_bin="t3", protocol="t3", provider="openai-default",
        transport="stdin", passthrough_env=("T3CODE_HOME",),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
    )
    wt = tmp_path / "wt"
    wt.mkdir()
    sess = tmp_path / "state" / "att2.json"
    calls: list[list[str]] = []

    def _fake_t3(cmd, **kw):
        calls.append(list(cmd))
        if cmd[1:3] == ["project", "add"]:
            return subprocess.CompletedProcess(cmd, 0, f"Added project proj-1 (kapi) at {wt.resolve()}.\n", "")
        if cmd[1:3] == ["thread", "list"]:
            return subprocess.CompletedProcess(cmd, 0, "[]", "")
        if cmd[1:3] == ["thread", "send"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"projectId": "proj-1", "threadId": "mcp:th-1", "runId": "run-22"}), "")
        if cmd[1:3] == ["thread", "show"]:
            sent = any(c[1:3] == ["thread", "send"] for c in calls)
            return subprocess.CompletedProcess(
                cmd, 0,
                json.dumps({
                    "thread": {
                        "threadId": "mcp:th-1", "projectId": "proj-1", "model": "gpt-5.4",
                        "providerInstanceId": "openai-default", "worktreePath": str(wt.resolve()),
                        "latestRunId": "run-22" if sent else "run-11", "activeRunId": None, "status": "completed",
                    },
                    "messages": [{"role": "assistant", "runId": "run-22", "text": "fixed"}],
                }),
                "",
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    res = _t3_worker.run_thread(
        prof, cwd=wt, attempt_id="att-2", session_path=sess, prompt="retry fix",
        timeout_sec=10, max_budget_usd=1.0, runner=_fake_t3,
        resume_session_id="mcp:th-1", retry_strategy="warm_resume",
    )
    assert res.ok is True and res.session_id == "mcp:th-1" and res.turn_id == "run-22"
    assert any(c[1:5] == ["thread", "send", "--thread", "mcp:th-1"] for c in calls)

    # Mismatched project on supplied thread MUST refuse thread send and fall back cleanly to cold thread start!
    sess_cold = tmp_path / "state" / "att3.json"
    calls2: list[list[str]] = []

    def _fake_t3_mismatch(cmd, **kw):
        calls2.append(list(cmd))
        if cmd[1:3] == ["project", "add"]:
            return subprocess.CompletedProcess(cmd, 0, f"Added project proj-2 (kapi) at {wt.resolve()}.\n", "")
        if cmd[1:3] == ["thread", "list"]:
            return subprocess.CompletedProcess(cmd, 0, "[]", "")
        if cmd[1:3] == ["thread", "show"] and cmd[3] == "mcp:other":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"thread": {"threadId": "mcp:other", "projectId": "proj-WRONG", "model": "gpt-5.4", "providerInstanceId": "openai-default"}}), "")
        if cmd[1:3] == ["thread", "start"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"projectId": "proj-2", "threadId": "mcp:th-new", "runId": "run-33"}), "")
        if cmd[1:3] == ["thread", "show"] and cmd[3] == "mcp:th-new":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"thread": {"threadId": "mcp:th-new", "projectId": "proj-2", "model": "gpt-5.4", "providerInstanceId": "openai-default", "worktreePath": str(wt.resolve()), "latestRunId": "run-33", "activeRunId": None, "status": "completed"}, "messages": [{"role": "assistant", "runId": "run-33", "text": "cold ok"}]}), "")
        raise AssertionError(f"unexpected cmd: {cmd}")

    res2 = _t3_worker.run_thread(
        prof, cwd=wt, attempt_id="att-3", session_path=sess_cold, prompt="retry fix",
        timeout_sec=10, max_budget_usd=1.0, runner=_fake_t3_mismatch,
        resume_session_id="mcp:other", retry_strategy="warm_resume",
    )
    assert res2.ok is True and res2.session_id == "mcp:th-new" and res2.actual_retry_strategy == "cold_forced"
    assert not any(c[1:3] == ["thread", "send"] for c in calls2)

    # Same-project response returning a DIFFERENT threadId on warm send MUST be rejected as uncertain!
    sess_hijack = tmp_path / "state" / "att4.json"
    def _fake_t3_hijack(cmd, **kw):
        if cmd[1:3] == ["project", "add"]:
            return subprocess.CompletedProcess(cmd, 0, f"Added project proj-1 (kapi) at {wt.resolve()}.\n", "")
        if cmd[1:3] == ["thread", "list"]:
            return subprocess.CompletedProcess(cmd, 0, "[]", "")
        if cmd[1:3] == ["thread", "show"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"thread": {"threadId": "mcp:th-1", "projectId": "proj-1", "model": "gpt-5.4", "providerInstanceId": "openai-default", "worktreePath": str(wt.resolve())}}), "")
        if cmd[1:3] == ["thread", "send"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"projectId": "proj-1", "threadId": "mcp:th-HIJACKED", "runId": "run-99"}), "")
        raise AssertionError(f"unexpected cmd: {cmd}")
    res3 = _t3_worker.run_thread(prof, cwd=wt, attempt_id="att-4", session_path=sess_hijack, prompt="retry", timeout_sec=10, max_budget_usd=1.0, runner=_fake_t3_hijack, resume_session_id="mcp:th-1", retry_strategy="warm_resume")
    assert res3.ok is False and res3.uncertain is True and res3.error == "thread_identity_changed"


def test_bidirectional_mcp_manifest_and_reversible_doctor_wire(tmp_path: Path) -> None:
    # 1. Canonical plugin .mcp.json & Codex manifest reference
    mcp_json = json.loads((REPO_ROOT / "plugins" / "kapi" / ".mcp.json").read_text(encoding="utf-8"))
    assert mcp_json == {"mcpServers": {"kapi": {"command": "kapi", "args": ["mcp"]}}}
    codex_manifest = json.loads((REPO_ROOT / "plugins" / "kapi" / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert codex_manifest["mcpServers"] == "./.mcp.json"

    # 2. MCP server tools list & dual CLI/Hub URL contract
    assert len(_mcp.TOOLS) == 5
    sub_tool = next(t for t in _mcp.TOOLS if t["name"] == "kapi_task_submit")
    assert "lease_token" in sub_tool["description"] and "Never signs human approvals" in sub_tool["description"]

    # 3. Reversible kapi doctor --wire across Cursor, T3Code, Claude, Codex, AGY, Orca, Kimi
    fake_home = tmp_path / "home"
    (fake_home / ".cursor").mkdir(parents=True)
    existing_mcp = {"mcpServers": {"obsidian": {"command": "npx", "args": ["-y", "mcpvault"]}}}
    (fake_home / ".cursor" / "mcp.json").write_text(json.dumps(existing_mcp, indent=2) + "\n", encoding="utf-8")
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".claude" / "CLAUDE.md").write_text("# My Global Rules\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("# Project Agents\n", encoding="utf-8")

    # Dry-run mutates NOTHING
    dry = _wiring.wire_hosts(home=fake_home, repo_root=repo, hosts=["cursor", "t3", "claude", "agy", "orca"], apply=False)
    assert dry["ok"] is True and dry["mode"] == "dry_run"
    assert not (fake_home / ".cursor" / "rules" / "kapi.mdc").exists()
    assert json.loads((fake_home / ".cursor" / "mcp.json").read_text()) == existing_mcp

    # Apply is idempotent & preserves existing Cursor MCP servers
    app1 = _wiring.wire_hosts(home=fake_home, repo_root=repo, hosts=["cursor", "t3", "claude"], apply=True)
    assert app1["ok"] is True and app1["mode"] == "apply"
    cur_mcp = json.loads((fake_home / ".cursor" / "mcp.json").read_text())
    assert "obsidian" in cur_mcp["mcpServers"] and cur_mcp["mcpServers"]["kapi"] == {"command": "kapi", "args": ["mcp"]}
    assert (fake_home / ".cursor" / "rules" / "kapi.mdc").is_file()
    assert (fake_home / ".cursor" / "skills" / "kapi-goal" / ".kapi-managed").is_file()
    assert (fake_home / ".cursor" / "skills" / "kapi-goal" / "references" / "kapi-goal.md").is_file()
    assert _wiring.MARKER_START in (repo / "AGENTS.md").read_text()
    assert _wiring.MARKER_START in (fake_home / ".claude" / "CLAUDE.md").read_text()

    # Repeat apply -> zero changes (idempotent!)
    app2 = _wiring.wire_hosts(home=fake_home, repo_root=repo, hosts=["cursor", "t3", "claude"], apply=True)
    assert all(not a.get("changed") for h in app2["hosts"].values() for a in h["actions"])

    # Undo restores exact byte-for-byte original files with zero leftover diff
    und = _wiring.wire_hosts(home=fake_home, repo_root=repo, hosts=["cursor", "t3", "claude"], apply=True, undo=True)
    assert und["ok"] is True and und["mode"] == "undo"
    assert json.loads((fake_home / ".cursor" / "mcp.json").read_text()) == existing_mcp
    assert not (fake_home / ".cursor" / "rules" / "kapi.mdc").exists()
    assert not (fake_home / ".cursor" / "skills" / "kapi-goal").exists()
    assert (repo / "AGENTS.md").read_text() == "# Project Agents\n"
    assert (fake_home / ".claude" / "CLAUDE.md").read_text() == "# My Global Rules\n"

    # Unmanaged assets (custom skill dir, custom kapi MCP entry, empty AGENTS.md) are NEVER clobbered!
    unmanaged_home = tmp_path / "unmanaged_home"
    (unmanaged_home / ".cursor" / "skills" / "kapi-goal").mkdir(parents=True)
    (unmanaged_home / ".cursor" / "skills" / "kapi-goal" / "custom.txt").write_text("user", encoding="utf-8")
    (unmanaged_home / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {"kapi": {"command": "/custom/kapi"}}}), encoding="utf-8")
    conflict = _wiring.wire_hosts(home=unmanaged_home, hosts=["cursor"], apply=True)
    assert conflict["ok"] is False and any("conflict_unmanaged" in e for e in conflict["errors"])
    assert (unmanaged_home / ".cursor" / "skills" / "kapi-goal" / "custom.txt").is_file()
    _wiring.wire_hosts(home=unmanaged_home, hosts=["cursor"], apply=True, undo=True)
    assert (unmanaged_home / ".cursor" / "skills" / "kapi-goal" / "custom.txt").is_file()
    assert json.loads((unmanaged_home / ".cursor" / "mcp.json").read_text())["mcpServers"]["kapi"]["command"] == "/custom/kapi"

    # Empty pre-existing file survives apply -> undo byte-for-byte (remains 0-byte file, not deleted!)
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    (empty_repo / "AGENTS.md").write_bytes(b"")
    assert _wiring.wire_hosts(home=fake_home, repo_root=empty_repo, hosts=["t3"], apply=True)["ok"] is True
    assert _wiring.wire_hosts(home=fake_home, repo_root=empty_repo, hosts=["t3"], apply=True, undo=True)["ok"] is True
    assert (empty_repo / "AGENTS.md").is_file() and (empty_repo / "AGENTS.md").read_bytes() == b""

    # Post-apply user edits to AGENTS.md, mcp.json, and Cursor skill dir MUST be preserved on --undo!
    post_home = tmp_path / "post_home"
    post_repo = tmp_path / "post_repo"
    post_repo.mkdir()
    assert _wiring.wire_hosts(home=post_home, repo_root=post_repo, hosts=["cursor", "t3"], apply=True)["ok"] is True
    (post_repo / "AGENTS.md").write_text((post_repo / "AGENTS.md").read_text() + "\n# User added after apply\n", encoding="utf-8")
    mdata = json.loads((post_home / ".cursor" / "mcp.json").read_text())
    mdata["mcpServers"]["user_new"] = {"command": "echo", "args": ["hi"]}
    (post_home / ".cursor" / "mcp.json").write_text(json.dumps(mdata, indent=2) + "\n", encoding="utf-8")
    (post_home / ".cursor" / "skills" / "kapi-goal" / "user_notes.md").write_text("keep me", encoding="utf-8")
    u_post = _wiring.wire_hosts(home=post_home, repo_root=post_repo, hosts=["cursor", "t3"], apply=True, undo=True)
    assert u_post["ok"] is True
    assert "# User added after apply" in (post_repo / "AGENTS.md").read_text()
    assert _wiring.MARKER_START not in (post_repo / "AGENTS.md").read_text()
    post_mcp = json.loads((post_home / ".cursor" / "mcp.json").read_text())
    assert "user_new" in post_mcp["mcpServers"] and "kapi" not in post_mcp["mcpServers"]
    assert (post_home / ".cursor" / "skills" / "kapi-goal" / "user_notes.md").is_file()
    assert not (post_home / ".cursor" / "skills" / "kapi-goal" / "SKILL.md").exists()

    # Apply -> user removes kapi & adds other server -> reapply -> undo MUST preserve the new server!
    re_home = tmp_path / "reapply_home"
    re_repo = tmp_path / "reapply_repo"
    re_repo.mkdir()
    assert _wiring.wire_hosts(home=re_home, repo_root=re_repo, hosts=["cursor", "t3"], apply=True)["ok"] is True
    (re_home / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {"fresh": {"command": "echo"}}}, indent=2) + "\n", encoding="utf-8")
    (re_repo / "AGENTS.md").write_text("# User replaced content\n", encoding="utf-8")
    assert _wiring.wire_hosts(home=re_home, repo_root=re_repo, hosts=["cursor", "t3"], apply=True)["ok"] is True
    assert _wiring.wire_hosts(home=re_home, repo_root=re_repo, hosts=["cursor", "t3"], apply=True, undo=True)["ok"] is True
    assert "fresh" in json.loads((re_home / ".cursor" / "mcp.json").read_text())["mcpServers"]
    assert (re_repo / "AGENTS.md").read_text() == "# User replaced content\n"

    # Edited Cursor skill file is NEVER overwritten on reapply or deleted on undo!
    ed_home = tmp_path / "edited_skill_home"
    assert _wiring.wire_hosts(home=ed_home, hosts=["cursor"], apply=True)["ok"] is True
    sk_md = ed_home / ".cursor" / "skills" / "kapi-goal" / "SKILL.md"
    sk_md.write_text("# User customized skill\n", encoding="utf-8")
    c_re = _wiring.wire_hosts(home=ed_home, hosts=["cursor"], apply=True)
    assert c_re["ok"] is False and any("conflict_modified_skill_file" in e for e in c_re["errors"])
    c_un = _wiring.wire_hosts(home=ed_home, hosts=["cursor"], apply=True, undo=True)
    assert c_un["ok"] is False and sk_md.read_text() == "# User customized skill\n"

    # Legacy list, empty dict, partial dict, and missing state record + modified SKILL.md MUST all refuse overwrite & delete!
    st_file = ed_home / ".kapi" / "wiring-state.json"
    for bad_rec in (
        {"managed": True, "files": [".kapi-managed", "SKILL.md", "references/kapi-goal.md"]},
        {"managed": True, "files": {}},
        {"managed": True, "files": {".kapi-managed": _wiring._sha256(b"kapi\n")}},
        None,
    ):
        st_data = json.loads(st_file.read_text())
        if bad_rec is None:
            st_data["cursor_skills"].pop(str(sk_md.parent), None)
        else:
            st_data["cursor_skills"][str(sk_md.parent)] = bad_rec
        st_file.write_text(json.dumps(st_data), encoding="utf-8")
        assert _wiring.wire_hosts(home=ed_home, hosts=["cursor"], apply=True)["ok"] is False
        assert _wiring.wire_hosts(home=ed_home, hosts=["cursor"], apply=True, undo=True)["ok"] is False
        assert sk_md.read_text() == "# User customized skill\n"

    # Unavailable canonical resources + partial/missing hash record MUST return conflict_unverified_legacy_skill_record
    orig_loader = _wiring._load_skill_payloads
    _wiring._load_skill_payloads = lambda _pr: {}  # type: ignore[assignment]
    try:
        for partial_rec in ({"managed": True, "files": {".kapi-managed": _wiring._sha256(b"kapi\n")}}, None):
            st_data = json.loads(st_file.read_text())
            if partial_rec is None:
                st_data["cursor_skills"].pop(str(sk_md.parent), None)
            else:
                st_data["cursor_skills"][str(sk_md.parent)] = partial_rec
            st_file.write_text(json.dumps(st_data), encoding="utf-8")
            u_unv = _wiring.wire_hosts(home=ed_home, hosts=["cursor"], apply=True, undo=True)
            assert u_unv["ok"] is False and any("conflict_unverified_legacy_skill_record" in e for e in u_unv["errors"])
            assert (sk_md.parent / ".kapi-managed").is_file() and sk_md.read_text() == "# User customized skill\n"
            # Preflight MUST prevent sibling skill, MCP entry, or rule from being removed on conflict!
            assert (ed_home / ".cursor" / "skills" / "kapi-spec" / "SKILL.md").is_file()
            assert (ed_home / ".cursor" / "rules" / "kapi.mdc").is_file()
            assert "kapi" in json.loads((ed_home / ".cursor" / "mcp.json").read_text())["mcpServers"]
    finally:
        _wiring._load_skill_payloads = orig_loader  # type: ignore[assignment]

    # Absent state file + conflict MUST NOT create wiring-state.json; symlinked references/ MUST NOT delete external file!
    sym_home = tmp_path / "sym_home"
    ext_dir = tmp_path / "ext_backup"
    ext_dir.mkdir()
    assert _wiring.wire_hosts(home=sym_home, hosts=["cursor"], apply=True)["ok"] is True
    refs_dir = sym_home / ".cursor" / "skills" / "kapi-goal" / "references"
    (ext_dir / "kapi-goal.md").write_bytes((refs_dir / "kapi-goal.md").read_bytes())
    import shutil as _sh
    _sh.rmtree(refs_dir)
    refs_dir.symlink_to(ext_dir)
    u_sym = _wiring.wire_hosts(home=sym_home, hosts=["cursor"], apply=True, undo=True)
    assert u_sym["ok"] is False and any("conflict_replaced_skill_target" in e for e in u_sym["errors"])
    assert (ext_dir / "kapi-goal.md").is_file()
    # Apply also rejects symlinked references/ (never writes outside managed dir)
    (ext_dir / "kapi-goal.md").unlink()
    a_sym = _wiring.wire_hosts(home=sym_home, hosts=["cursor"], apply=True)
    assert a_sym["ok"] is False and not (ext_dir / "kapi-goal.md").exists()

    # Directory at .cursor/mcp.json MUST fail preflight cleanly with zero sibling skill installs!
    dir_home = tmp_path / "dir_mcp_home"
    (dir_home / ".cursor" / "mcp.json").mkdir(parents=True)
    d_res = _wiring.wire_hosts(home=dir_home, hosts=["cursor"], apply=True)
    assert d_res["ok"] is False and not (dir_home / ".cursor" / "skills").exists()

    # Regular file or symlink at ~/.cursor/skills MUST fail preflight across multi-host apply/undo with ZERO writes!
    bad_sk_home = tmp_path / "bad_skills_parent"
    (bad_sk_home / ".cursor").mkdir(parents=True)
    (bad_sk_home / ".cursor" / "skills").write_text("not a dir", encoding="utf-8")
    (bad_sk_home / ".claude").mkdir(parents=True)
    (bad_sk_home / ".claude" / "CLAUDE.md").write_text("# Orig\n", encoding="utf-8")
    m_res = _wiring.wire_hosts(home=bad_sk_home, hosts=["claude", "cursor"], apply=True)
    assert m_res["ok"] is False and (bad_sk_home / ".claude" / "CLAUDE.md").read_text() == "# Orig\n"

    # Symlinked ~/.cursor/skills MUST NOT write into or delete from redirected external dir!
    sym_sk_home, ext_sk = tmp_path / "sym_sk_home", tmp_path / "ext_sk"
    (sym_sk_home / ".cursor").mkdir(parents=True)
    ext_sk.mkdir()
    (sym_sk_home / ".cursor" / "skills").symlink_to(ext_sk)
    assert _wiring.wire_hosts(home=sym_sk_home, hosts=["cursor"], apply=True)["ok"] is False
    assert not any(ext_sk.iterdir())

    # Apply -> manual delete -> undo MUST prune stale ownership record on disk so recreated file isn't deleted later!
    pr_home, pr_repo = tmp_path / "prune_home", tmp_path / "prune_repo"
    pr_repo.mkdir()
    assert _wiring.wire_hosts(home=pr_home, repo_root=pr_repo, hosts=["t3"], apply=True)["ok"] is True
    (pr_repo / "AGENTS.md").unlink()
    assert _wiring.wire_hosts(home=pr_home, repo_root=pr_repo, hosts=["t3"], apply=True, undo=True)["ok"] is True
    (pr_repo / "AGENTS.md").write_text("# Brand new user file\n", encoding="utf-8")
    assert _wiring.wire_hosts(home=pr_home, repo_root=pr_repo, hosts=["t3"], apply=True, undo=True)["ok"] is True
    assert (pr_repo / "AGENTS.md").read_text() == "# Brand new user file\n"

    # Duplicate host selection ['t3', 't3'] still records ownership state and undoes cleanly!
    dup_home, dup_repo = tmp_path / "dup_home", tmp_path / "dup_repo"
    dup_repo.mkdir()
    assert _wiring.wire_hosts(home=dup_home, repo_root=dup_repo, hosts=["t3", "t3"], apply=True)["ok"] is True
    assert (dup_repo / "AGENTS.md").is_file() and (dup_home / ".kapi" / "wiring-state.json").is_file()
    assert _wiring.wire_hosts(home=dup_home, repo_root=dup_repo, hosts=["t3", "t3"], apply=True, undo=True)["ok"] is True
    assert not (dup_repo / "AGENTS.md").exists()

    # Symlinked root, FIFO target, and post-apply customized kapi MCP entry MUST all fail preflight with zero writes!
    real_root = tmp_path / "real_root"
    real_root.mkdir()
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(real_root)
    assert _wiring.wire_hosts(home=sym_root, hosts=["t3"], apply=True)["ok"] is False
    fifo_home = tmp_path / "fifo_home"
    (fifo_home / ".cursor").mkdir(parents=True)
    os.mkfifo(fifo_home / ".cursor" / "mcp.json")
    assert _wiring.wire_hosts(home=fifo_home, hosts=["cursor"], apply=True)["ok"] is False
    cust_home = tmp_path / "cust_home"
    assert _wiring.wire_hosts(home=cust_home, hosts=["cursor"], apply=True)["ok"] is True
    (cust_home / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {"kapi": {"command": "/my/custom/kapi"}}}), encoding="utf-8")
    assert _wiring.wire_hosts(home=cust_home, hosts=["cursor"], apply=True)["ok"] is False
    # Missing skill ownership + FIFO at SKILL.md MUST fail mixed-host undo preflight with zero writes to CLAUDE.md!
    mf_home = tmp_path / "missing_fifo_home"
    (mf_home / ".claude").mkdir(parents=True)
    (mf_home / ".claude" / "CLAUDE.md").write_text("# Keep\n", encoding="utf-8")
    assert _wiring.wire_hosts(home=mf_home, hosts=["claude"], apply=True)["ok"] is True
    before_cl = (mf_home / ".claude" / "CLAUDE.md").read_text()
    (mf_home / ".cursor" / "skills" / "kapi-goal").mkdir(parents=True)
    os.mkfifo(mf_home / ".cursor" / "skills" / "kapi-goal" / "SKILL.md")
    assert _wiring.wire_hosts(home=mf_home, hosts=["claude", "cursor"], apply=True, undo=True)["ok"] is False
    assert (mf_home / ".claude" / "CLAUDE.md").read_text() == before_cl

    # Apply -> delete target -> reapply -> undo MUST NOT resurrect deleted pre-existing file!
    del_home = tmp_path / "del_home"
    del_repo = tmp_path / "del_repo"
    del_repo.mkdir()
    (del_repo / "AGENTS.md").write_text("# Old\n", encoding="utf-8")
    (del_home / ".cursor").mkdir(parents=True)
    (del_home / ".cursor" / "mcp.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
    assert _wiring.wire_hosts(home=del_home, repo_root=del_repo, hosts=["cursor", "t3"], apply=True)["ok"] is True
    (del_repo / "AGENTS.md").unlink()
    (del_home / ".cursor" / "mcp.json").unlink()
    assert _wiring.wire_hosts(home=del_home, repo_root=del_repo, hosts=["cursor", "t3"], apply=True)["ok"] is True
    assert _wiring.wire_hosts(home=del_home, repo_root=del_repo, hosts=["cursor", "t3"], apply=True, undo=True)["ok"] is True
    assert not (del_repo / "AGENTS.md").exists() and not (del_home / ".cursor" / "mcp.json").exists()
