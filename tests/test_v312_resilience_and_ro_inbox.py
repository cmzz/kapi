"""Regression & end-to-end tests for Kapi v3.1.2 resilience, RO inbox, and smart panel defaults.

Covers all 3 empirical issues surfaced in 2026-12-28/29 production logs:
1. Transient Codex/verifier network & timeout auto-retry + clean redacted error summary +
   accurate `infra_blocked=True` & `review_duration_ms` / `verifier_profile` recording.
2. Strictly read-only (`mode=ro`) default in `hub.collect_inbox` / `discover_local_stores`
   (never mutates historical `kapi-v3.db` mtime or triggers WAL touch on read-only inspection).
3. Smart `--panel auto` default on CLI `kapi gate` / `kapi converge` and MCP `kapi_gate_run`
   when `--review` is enabled (still `off` when `--review off` or explicitly `--panel off`).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from kapi import cli as root_cli
from kapi.v3 import cli_v3, gate, hub, mcp_server, readonly_review, router
from kapi.v3.store import KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "demo-v312") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# Fix 1: Transient engine error classification, 1x retry, clean error & metrics
# ---------------------------------------------------------------------------


def test_extract_engine_error_summary_parses_jsonl_and_filters_noise() -> None:
    # Real Codex network failure shape observed in 2026-12-28 23:09 log
    net_events = "\n".join([
        '{"type":"item.completed","item":{"id":"item_1","type":"tool_call","tool":"exec","aggregated_output":"noisy"}}',
        '{"type":"error","message":"Reconnecting... 4/5 (workspace routing discovery failed)"}',
        '{"type":"error","message":"workspace routing discovery failed"}',
        '{"type":"turn.failed","error":{"message":"workspace routing discovery failed"}}',
    ])
    is_tr, summary = readonly_review._extract_engine_error_summary(net_events, rc=1)
    assert is_tr is True
    assert summary.startswith("review_engine_transient_error:rc=1:")
    assert "workspace routing discovery failed" in summary
    assert "item.completed" not in summary
    assert "tool_call" not in summary

    # Real Codex timeout shape observed in 2026-12-29 10:15 log (with secret redaction check!)
    timeout_events = "\n".join([
        '{"type":"item.completed","item":{"id":"item_19","type":"tool_call","tool":"exec","aggregated_output":"[\\"pytest\\"]"}}',
        "2026-12-29T02:15:09Z ERROR codex_models_manager::manager: failed to refresh available models: Connection failed",
        "ERROR auth leak https://user:ghp_1234567890abcdefghijklmnopqrstuvwx@github.com/org/repo.git",
    ])
    is_tr_to, summary_to = readonly_review._extract_engine_error_summary(timeout_events, rc=124)
    assert is_tr_to is True
    assert summary_to.startswith("review_engine_timeout:rc=124:")
    assert "Connection failed" in summary_to
    assert "item_19" not in summary_to
    assert "ghp_1234567890" not in summary_to

    # Generic URL basic-auth password (including empty username `https://:pass@host`!) MUST be redacted everywhere
    for raw_url_line in (
        "ERROR failed fetching https://alice:ordinary-password-123@proxy.internal/api\n",
        "ERROR failed fetching https://:ordinary-password-123@proxy.internal/api\n",
    ):
        is_tr_u, summary_u = readonly_review._extract_engine_error_summary(raw_url_line, rc=1)
        assert is_tr_u is False
        assert "ordinary-password-123" not in summary_u
        assert ":[redacted]@proxy.internal" in summary_u
        from kapi.v3 import oracle as _oracle_mod
        assert "ordinary-password-123" not in _oracle_mod._redact(raw_url_line)

    # Any `item.*` JSONL event (including `item.failed`) must NOT enter haystack
    item_failed_evt = '{"type":"item.failed","error":{"message":"Connection failed"}}\n'
    is_tr_if, summary_if = readonly_review._extract_engine_error_summary(item_failed_evt, rc=2)
    assert is_tr_if is False
    assert summary_if == "readonly_review_engine_failed:rc=2:exit_code=2"

    # Malformed verifier JSON raises ReadonlyReviewError(infra_blocked=True) instead of uncaught JSONDecodeError
    with pytest.raises(readonly_review.ReadonlyReviewError) as ei_badjson:
        readonly_review._extract_json_object("prefix {not valid json} suffix")
    assert ei_badjson.value.infra_blocked is True

    # ClaudeEngine prompt echo containing `rate_limiter.py` must NOT pollute summary or trigger transient retry
    claude_echo = (
        "# cmd: claude ...\n"
        "# --- prompt below ---\n"
        "Diff Stat:\n"
        "src/api/rate_limiter.py | 42 +++\n"
        "# --- claude stdout below ---\n"
        "Error: invalid model parameter\n"
    )
    is_tr_c, summary_c = readonly_review._extract_engine_error_summary(claude_echo, rc=1)
    assert is_tr_c is False
    assert "rate_limiter.py" not in summary_c
    assert "invalid model parameter" in summary_c

    # Codex item.completed tool output containing `rate_limit` must NOT re-enter haystack
    codex_tool_only = '{"type":"item.completed","item":{"aggregated_output":"def test_rate_limit(): pass"}}\n'
    is_tr_ct, summary_ct = readonly_review._extract_engine_error_summary(codex_tool_only, rc=2)
    assert is_tr_ct is False
    assert summary_ct == "readonly_review_engine_failed:rc=2:exit_code=2"

    # Non-transient failure (e.g., invalid CLI flag) must NOT be classified transient
    is_tr_bad, summary_bad = readonly_review._extract_engine_error_summary("fatal: unknown flag --bogus", rc=2)
    assert is_tr_bad is False
    assert summary_bad.startswith("readonly_review_engine_failed:rc=2:")
    assert "unknown flag" in summary_bad


def test_invoke_real_engine_auto_retries_once_on_transient_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _init_repo(tmp_path, name="retry-repo")
    fake_bin = tmp_path / "fake-codex"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    profile = router.ModelProfile(
        name="codex",
        provider="openai",
        vendor="openai",
        adapter="cli",
        model="gpt-5",
        tier="premium",
        input_usd_per_1m=2.5,
        output_usd_per_1m=10.0,
        cli_bin=str(fake_bin),
    )

    calls: list[int] = []

    class _FlakyCodexEngine:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def run(self, inputs: Any) -> int:
            calls.append(1)
            if len(calls) == 1:
                # Attempt 1 fails with transient routing error AND leaves stale partial output
                inputs.review_out.write_text("STALE_PARTIAL", encoding="utf-8")
                inputs.events_out.write_text(
                    '{"type":"error","message":"workspace routing discovery failed"}\n',
                    encoding="utf-8",
                )
                return 1
            # Attempt 2 must see cleaned stale files and succeed cleanly
            assert not inputs.review_out.exists()
            inputs.review_out.write_text('{"verdict":"approve","summary":"ok","findings":[]}', encoding="utf-8")
            return 0

    monkeypatch.setattr(readonly_review._engines, "CodexEngine", _FlakyCodexEngine)
    out = readonly_review._default_engine_runner(
        verifier_profile=profile,
        prompt="audit",
        primary_checkout=repo,
        extra_checkouts=(),
        schema_path=tmp_path / "schema.json",
        output_path=tmp_path / "review.json",
        timeout_sec=30,
        max_transient_retries=1,
        retry_backoff_sec=0.0,
    )
    assert len(calls) == 2
    assert '"verdict":"approve"' in out

    # Non-transient failure MUST fail immediately on attempt 1 (no wasted retry)
    calls_nt: list[int] = []

    class _NonTransientCodexEngine:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def run(self, inputs: Any) -> int:
            calls_nt.append(1)
            inputs.events_out.write_text("fatal: invalid schema option\n", encoding="utf-8")
            return 2

    monkeypatch.setattr(readonly_review._engines, "CodexEngine", _NonTransientCodexEngine)
    with pytest.raises(readonly_review.ReadonlyReviewError) as ei:
        readonly_review._default_engine_runner(
            verifier_profile=profile,
            prompt="audit",
            primary_checkout=repo,
            extra_checkouts=(),
            schema_path=tmp_path / "schema2.json",
            output_path=tmp_path / "review2.json",
            timeout_sec=30,
            max_transient_retries=1,
            retry_backoff_sec=0.0,
        )
    assert len(calls_nt) == 1
    assert ei.value.infra_blocked is True
    assert ei.value.retryable is False

    # Hard timeout (rc=124) already spent the timeout budget — must NOT retry a second full timeout!
    calls_to: list[int] = []

    class _TimeoutCodexEngine:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def run(self, inputs: Any) -> int:
            calls_to.append(1)
            inputs.events_out.write_text("ERROR Connection failed\n", encoding="utf-8")
            return 124

    monkeypatch.setattr(readonly_review._engines, "CodexEngine", _TimeoutCodexEngine)
    with pytest.raises(readonly_review.ReadonlyReviewError) as ei_to:
        readonly_review._default_engine_runner(
            verifier_profile=profile,
            prompt="audit",
            primary_checkout=repo,
            extra_checkouts=(),
            schema_path=tmp_path / "schema3.json",
            output_path=tmp_path / "review3.json",
            timeout_sec=30,
            max_transient_retries=1,
            retry_backoff_sec=0.0,
        )
    assert len(calls_to) == 1
    assert ei_to.value.infra_blocked is True
    assert ei_to.value.retryable is True


def test_gate_records_infra_blocked_and_review_duration_on_engine_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(tmp_path, name="gate-err-repo")
    (repo / "app.py").write_text("def ok():\n    return 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "change")

    gate_db = tmp_path / "gate_sessions.db"
    tel_dir = tmp_path / "telemetry"
    monkeypatch.setenv("KAPI_TELEMETRY_ROOT", str(tel_dir))

    def _timeout_runner(**kwargs: Any) -> str:
        time.sleep(0.03)
        raise readonly_review.ReadonlyReviewError(
            "review_engine_timeout:rc=124:Connection failed",
            infra_blocked=True,
            retryable=True,
        )

    res = gate.run_gate(
        repo,
        base_ref=base_sha,
        test_cmd=f"{sys.executable} -c 'import app; assert app.ok() == 2'",
        review_engine="codex",
        author_vendor="anthropic",
        review_runner=_timeout_runner,
        gate_db_path=gate_db,
    )
    assert res["passed"] is False
    assert res["infra_blocked"] is True
    assert res["review"]["infra_blocked"] is True
    assert res["review"]["retryable"] is True
    assert res["review"]["verifier_profile"] == "codex"
    assert res["review"]["duration_ms"] >= 20

    # Persisted summary_json AND gate.run telemetry must keep non-zero review_duration_ms & verifier_profile
    con = sqlite3.connect(gate_db)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT summary_json FROM gate_runs ORDER BY created_at DESC LIMIT 1").fetchone()
    con.close()
    sm = json.loads(row["summary_json"])
    assert sm["review_duration_ms"] >= 20
    assert sm["verifier_profile"] == "codex"

    ev_lines = [json.loads(ln) for ln in (tel_dir / "events.ndjson").read_text(encoding="utf-8").splitlines() if ln.strip()]
    g_ev = [e for e in ev_lines if e.get("kind") == "gate.run"][-1]
    assert g_ev["review_duration_ms"] >= 20
    assert g_ev["verifier_profile"] == "codex"
    assert "review_engine_timeout:rc=124" in str(g_ev["rejection_reason"])


# ---------------------------------------------------------------------------
# Fix 2: hub.collect_inbox & discover_local_stores strictly read-only by default
# ---------------------------------------------------------------------------


def test_hub_inbox_and_discover_are_strictly_read_only_preserving_db_mtime(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path, name="ro-inbox-repo")
    v3_root = tmp_path / "v3"
    store_dir = v3_root / "demo-store"
    store_dir.mkdir(parents=True)
    db_path = store_dir / "kapi-v3.db"
    store = KapiStore(db_path)
    store.create_goal(title="g1", objective="obj", repo_root=repo, oracle_cmd="true", base_branch="main")

    # Set an explicit historical mtime (2025-01-01) and verify read-only scans do NOT touch it!
    old_ts = 1735689600.0
    os.utime(db_path, (old_ts, old_ts))
    before_mtime = db_path.stat().st_mtime

    # Make the DB file read-only (0o444) to prove SQLite truly opens in mode=ro without writing!
    db_path.chmod(0o444)
    try:
        discovered = hub.discover_local_stores(
            registry_path=tmp_path / "missing-hub.toml",
            v3_root=v3_root,
            include_v3_scan=True,
        )
        # Note: repo is under tmp_path (ephemeral), so discover filters it out after reading goals —
        # what matters is it opened mode=ro without raising OperationalError or touching mtime!
        assert isinstance(discovered, list)

        inbox = hub.collect_inbox(local_stores=[db_path], include_remote=False)
        assert inbox["ok"] is True
        assert inbox["summary"]["running"] == 1
        assert db_path.stat().st_mtime == before_mtime
    finally:
        db_path.chmod(0o644)

    # Also verify non-writable parent directory (0o555, no -wal) and missing `checkpoints` table still project approvals!
    ro_dir = tmp_path / "ro-parent"
    ro_dir.mkdir()
    ro_db = ro_dir / "kapi-v3.db"
    st_ro = KapiStore(ro_db)
    g_ro = st_ro.create_goal(title="g-ro", objective="obj", repo_root=repo, oracle_cmd="true", base_branch="main")
    with st_ro._tx() as conn:
        conn.execute(
            "INSERT INTO human_approvals (approval_id, goal_id, kind, title, details_json, status, created_at) "
            "VALUES ('apr-ro', ?, 'budget_increase', 'Need budget', '{}', 'pending', 100.0)",
            (g_ro["goal_id"],),
        )
        conn.execute("DROP TABLE checkpoints")
    # Ensure WAL is checkpointed and no -wal/-shm sidecars remain
    con_ck = sqlite3.connect(ro_db)
    con_ck.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con_ck.execute("PRAGMA journal_mode=DELETE")
    con_ck.close()
    for suf in ("-wal", "-shm"):
        Path(f"{ro_db}{suf}").unlink(missing_ok=True)
    ro_dir.chmod(0o555)
    try:
        inbox_ro = hub.collect_inbox(local_stores=[ro_db], include_remote=False)
        assert inbox_ro["ok"] is True
        assert inbox_ro["summary"]["needs_you"] == 1
        assert inbox_ro["items"][0]["approval_id"] == "apr-ro"
    finally:
        ro_dir.chmod(0o755)


# ---------------------------------------------------------------------------
# Fix 3: Smart `--panel auto` default on CLI gate/converge & MCP when --review is enabled
# ---------------------------------------------------------------------------


def test_cli_and_mcp_gate_default_panel_auto_only_when_review_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[dict[str, Any]] = []

    def _fake_run_gate(repo_root: Any, **kwargs: Any) -> dict[str, Any]:
        captured.append({"review_engine": kwargs.get("review_engine"), "panel_mode": kwargs.get("panel_mode")})
        return {"ok": True, "passed": True, "merge_eligible": True}

    monkeypatch.setattr(gate, "run_gate", _fake_run_gate)
    monkeypatch.setattr(cli_v3._io, "emit", lambda payload: None)

    parser = root_cli._build_parser()

    # 1. `kapi gate` (no --review) -> panel_mode == "off"
    args_off = parser.parse_args(["gate", "--repo", str(tmp_path)])
    cli_v3.cmd_gate(args_off)
    assert captured[-1] == {"review_engine": "off", "panel_mode": "off"}

    # 2. `kapi gate --review codex` (no --panel) -> panel_mode == "auto"
    args_auto = parser.parse_args(["gate", "--repo", str(tmp_path), "--review", "codex"])
    cli_v3.cmd_gate(args_auto)
    assert captured[-1] == {"review_engine": "codex", "panel_mode": "auto"}

    # 3. `kapi gate --review codex --panel off` -> explicit opt-out respected!
    args_explicit_off = parser.parse_args(["gate", "--repo", str(tmp_path), "--review", "codex", "--panel", "off"])
    cli_v3.cmd_gate(args_explicit_off)
    assert captured[-1] == {"review_engine": "codex", "panel_mode": "off"}

    # 4. MCP `kapi_gate_run` follows the exact same smart default!
    mcp_server._tool_gate_run({"repo_root": str(tmp_path), "review_engine": "codex"})
    assert captured[-1] == {"review_engine": "codex", "panel_mode": "auto"}

    mcp_server._tool_gate_run({"repo_root": str(tmp_path), "review_engine": "codex", "panel": "off"})
    assert captured[-1] == {"review_engine": "codex", "panel_mode": "off"}

    mcp_server._tool_gate_run({"repo_root": str(tmp_path)})
    assert captured[-1] == {"review_engine": "off", "panel_mode": "off"}

    # 5. MCP `kapi_gate_run` inputSchema must NOT advertise conflicting `"default": "off"` on `panel`
    gate_tool = next(t for t in mcp_server.GATE_TOOLS if t["name"] == "kapi_gate_run")
    assert "default" not in gate_tool["inputSchema"]["properties"]["panel"]


def test_convergence_skips_writable_fixer_on_infra_blocked_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kapi.v3 import convergence

    repo, base_sha = _init_repo(tmp_path, name="conv-infra-repo")
    (repo / "app.py").write_text("def ok():\n    return 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "change")

    fixer_called = {"n": 0}

    def _fail_if_called(**kwargs: Any) -> int:
        fixer_called["n"] += 1
        return 0

    def _infra_fail_reviewer(**kwargs: Any) -> str:
        raise readonly_review.ReadonlyReviewError(
            "review_engine_transient_error:rc=1:workspace routing discovery failed",
            infra_blocked=True,
            retryable=True,
        )

    res = convergence.run_convergence(
        repo,
        base_ref=base_sha,
        test_cmd=f"{sys.executable} -c 'import app; assert app.ok() == 2'",
        review_engine="codex",
        author_vendor="anthropic",
        review_runner=_infra_fail_reviewer,
        fixer_runner=_fail_if_called,
        max_rounds=2,
        gate_db_path=tmp_path / "conv_gate.db",
    )
    assert res["converged"] is False
    assert fixer_called["n"] == 0
    assert "review_engine_transient_error" in str(res.get("escalation_reason") or "")

