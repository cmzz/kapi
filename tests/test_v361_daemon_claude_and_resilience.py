"""Kapi v3.6.1 reliability & resilience regressions:
1. Single-goal `kapi daemon run --goal-id` defaults to `--exit-on-block` (exit code 3 instead of
   infinite idle spin) unless `--keep-waiting` is explicitly passed; `from-spec` emits `--exit-on-block`.
2. `BUILTIN_PROFILES["claude"]` uses `--permission-mode acceptEdits --output-format stream-json --verbose`,
   and `cli_events.monitored_run` / `router._dispatch_cli` enforce a startup-stall watchdog that
   fails fast ($0 cost, `worker_startup_stall:...`) on 0-byte silent hangs while disarming automatically
   when stdout arrives OR when the git worktree receives silent file edits.
3. `readonly_review.py` uses neutral defensive audit phrasing (no Red-Team / spoofing / exploitability
   triggers) and classifies OpenAI Daybreak / safety policy refusals as non-retryable
   `readonly_review_policy_refusal`.
4. `review_panel.py` automatically falls back from an auth/OAuth-failed Tier-B member (e.g. `claude`)
   to an orthogonal runnable fallback (`agy-claude`), preserving full 2-vendor heterogeneity.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from kapi.cli import main as cli_main
from kapi.v3 import cli_events as _cli_events
from kapi.v3 import from_spec as _from_spec
from kapi.v3 import readonly_review as _ro_review
from kapi.v3 import review_panel as _review_panel
from kapi.v3 import router as _router
from kapi.v3.store import KapiStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


# ---------------------------------------------------------------------------
# 1. Single-goal daemon default --exit-on-block & --keep-waiting
# ---------------------------------------------------------------------------


def test_cli_single_goal_daemon_defaults_to_exit_on_block(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_repo(tmp_path, "repo-daemon-block")
    db_path = tmp_path / "v3.db"
    store = KapiStore(db_path)
    goal = store.create_goal(
        title="Daemon block test",
        objective="Exit cleanly on needs_human",
        repo_root=repo,
        oracle_cmd="true",
        protected_paths=[],
        protected_hashes={},
        generator_profile="codex",
        verifier_profile="claude",
    )
    gid = goal["goal_id"]
    store.pause_with_approval(
        goal_id=gid,
        expected_revision=goal["revision"],
        phase="needs_human",
        blocked_code="worker_startup_stall",
        blocked_message="Worker silent on startup",
        approval_kind="switch_worker",
        approval_title="Switch worker",
        details={"provider": "claude"},
    )

    # Without explicit --exit-on-block, unbounded single-goal daemon MUST still exit code 3!
    with pytest.raises(SystemExit) as exc_info:
        cli_main([
            "daemon", "--db", str(db_path), "run",
            "--goal-id", gid,
            "--poll-sec", "60",
            "--no-lock",
        ])
    assert exc_info.value.code == 3
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["exit_reason"] == "blocked"
    assert out["goal_id"] == gid
    assert out["phase"] == "needs_human"


def test_cli_daemon_rejects_conflicting_exit_on_block_and_keep_waiting(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "v3.db"
    KapiStore(db_path)
    with pytest.raises(SystemExit) as exc_info:
        cli_main([
            "daemon", "--db", str(db_path), "run",
            "--goal-id", "goal-x",
            "--exit-on-block",
            "--keep-waiting",
        ])
    assert exc_info.value.code == 2
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["error"] == "invalid_arguments"


def test_cli_daemon_keep_waiting_disables_default_exit_on_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "v3.db"
    KapiStore(db_path)
    captured: dict[str, Any] = {}

    def _fake_sched(store: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "results": []}

    from kapi.v3 import scheduler as _scheduler
    monkeypatch.setattr(_scheduler, "run_async_scheduler_loop", _fake_sched)

    cli_main([
        "daemon", "--db", str(db_path), "run",
        "--goal-id", "goal-x",
        "--keep-waiting",
        "--no-lock",
    ])
    assert captured["exit_on_block"] is False
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True


def test_from_spec_next_command_includes_exit_on_block(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-from-spec")
    chg = repo / "openspec" / "changes" / "demo-change"
    (chg / "specs" / "core").mkdir(parents=True)
    (chg / "proposal.md").write_text("# Demo Change\n\n## Why\nReliability.\n\n## Non-Goals\nNone.\n\n## Impact\nNone.\n", encoding="utf-8")
    (chg / "design.md").write_text("# Design\n", encoding="utf-8")
    (chg / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: Demo\nMust work.\n\n#### Scenario: S1\n- **WHEN** run\n- **THEN** ok\n",
        encoding="utf-8",
    )
    (chg / "tasks.md").write_text("## 1. Core\n- [ ] 1.1 Update `app.py`\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add change")

    res = _from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-change",
        test_cmd="true",
        protected_paths=["app.py"],
        generator="codex",
        verifier="claude",
        yes=True,
        db_path=tmp_path / "v3.db",
        skip_preflight=True,
    )
    assert res["ok"] is True
    assert "--exit-on-block" in res["next_command"]


# ---------------------------------------------------------------------------
# 2. Claude stream-json/acceptEdits profile & startup-stall watchdog
# ---------------------------------------------------------------------------


def test_builtin_claude_profile_uses_stream_json_and_accept_edits() -> None:
    prof = _router.BUILTIN_PROFILES["claude"]
    assert "--permission-mode" in prof.cli_args
    assert "acceptEdits" in prof.cli_args
    assert "--output-format" in prof.cli_args
    assert "stream-json" in prof.cli_args
    assert "--verbose" in prof.cli_args


def test_monitored_run_raises_startup_stall_on_zero_output() -> None:
    with pytest.raises(_cli_events.WorkerStartupStallError) as exc_info:
        _cli_events.monitored_run(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            timeout=5.0,
            input=None,
            progress=None,
            first_byte_timeout=0.35,
        )
    assert exc_info.value.timeout_sec == pytest.approx(0.35)


def test_monitored_run_disarms_startup_stall_when_output_arrives() -> None:
    proc = _cli_events.monitored_run(
        [sys.executable, "-c", "import sys, time; print('alive', flush=True); time.sleep(0.5); print('done')"],
        timeout=5.0,
        input=None,
        progress=None,
        first_byte_timeout=0.25,
    )
    assert proc.returncode == 0
    assert "done" in proc.stdout


def test_monitored_run_disarms_startup_stall_when_worktree_changes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-silent-edit")
    marker = repo / "silent.txt"
    proc = _cli_events.monitored_run(
        [
            sys.executable,
            "-c",
            f"import pathlib, time; time.sleep(0.1); pathlib.Path({str(marker)!r}).write_text('ok'); time.sleep(0.5)",
        ],
        timeout=5.0,
        input=None,
        progress=None,
        first_byte_timeout=0.25,
        stall_check=lambda: not marker.exists(),
    )
    assert proc.returncode == 0
    assert marker.read_text() == "ok"


def test_router_dispatch_cli_fails_fast_on_streaming_startup_stall_and_skips_buffered_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path, "repo-router-stall")
    monkeypatch.setenv("KAPI_WORKER_STARTUP_TIMEOUT_SEC", "0.35")

    # 1. Streaming profile (`stream-json`) triggers startup-stall watchdog cleanly (dispatched=True, uncertain=False)
    shim = tmp_path / "stream_hang.py"
    shim.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n", encoding="utf-8")
    shim.chmod(0o755)
    prof_stream = _router.ModelProfile(
        name="hang-stream",
        vendor="anthropic",
        adapter="cli",
        tier="premium",
        model="claude-sonnet-4-6",
        cli_bin=str(shim),
        cli_args=("--output-format", "stream-json"),
        transport="stdin",
        input_usd_per_1m=3.0,
        output_usd_per_1m=15.0,
    )
    res = _router._dispatch_cli(
        prof_stream,
        prompt="hello",
        cwd=repo,
        timeout_sec=5,
        runner=subprocess.run,
    )
    assert res.ok is False
    assert res.dispatched is True
    assert res.uncertain is False
    assert res.actual_usd is None
    assert res.known_usd == 0.0
    assert res.error.startswith("worker_startup_stall:hang-stream_")

    # 2. Buffered single-blob `--output-format json` profile MUST NOT be killed at startup timeout!
    shim_buf = tmp_path / "buffered_ok.py"
    shim_buf.write_text(
        "#!/usr/bin/env python3\nimport json, time\ntime.sleep(0.6)\n"
        "print(json.dumps({'type': 'result', 'result': 'ok'}))\n",
        encoding="utf-8",
    )
    shim_buf.chmod(0o755)
    prof_buf = _router.ModelProfile(
        name="buffered-json",
        vendor="google",
        adapter="cli",
        tier="premium",
        model="gemini-4-neon-high",
        cli_bin=str(shim_buf),
        cli_args=("--output-format", "json"),
        transport="stdin",
        input_usd_per_1m=0.0,
        output_usd_per_1m=0.0,
    )
    res_buf = _router._dispatch_cli(
        prof_buf,
        prompt="hello",
        cwd=repo,
        timeout_sec=5,
        runner=subprocess.run,
    )
    assert res_buf.ok is True
    assert "worker_startup_stall" not in (res_buf.error or "")


def test_hermetic_worktree_fingerprint_detects_edits_to_already_dirty_files(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-dirty-fp")
    # Pre-dirty a tracked file and create an untracked file before baseline
    (repo / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
    (repo / "scratch.tmp").write_text("v1", encoding="utf-8")
    fp1 = _router._hermetic_worktree_fingerprint(repo)
    assert fp1 is not None

    # Editing an ALREADY-dirty tracked file MUST change the fingerprint!
    (repo / "app.py").write_text("def add(a, b):\n    return a + b + 2\n", encoding="utf-8")
    fp2 = _router._hermetic_worktree_fingerprint(repo)
    assert fp2 is not None and fp2 != fp1

    # Editing an ALREADY-existing untracked file MUST change the fingerprint!
    (repo / "scratch.tmp").write_text("v2-longer", encoding="utf-8")
    fp3 = _router._hermetic_worktree_fingerprint(repo)
    assert fp3 is not None and fp3 != fp2

    # Non-git directory returns None (disables watchdog safely)
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    assert _router._hermetic_worktree_fingerprint(non_git) is None


def test_monitored_run_routes_output_arriving_during_stall_check_to_timeout_not_stall() -> None:
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        _cli_events.monitored_run(
            [
                sys.executable,
                "-c",
                "import sys, time; time.sleep(0.25); print('late-billing', flush=True); time.sleep(5)",
            ],
            timeout=5.0,
            input=None,
            progress=None,
            first_byte_timeout=0.15,
            stall_check=lambda: ( __import__('time').sleep(0.2) or True ),
        )
    assert "late-billing" in (exc_info.value.output or "")


# ---------------------------------------------------------------------------
# 3. Defensive review prompt phrasing & Daybreak policy refusal handling
# ---------------------------------------------------------------------------


def test_readonly_review_prompt_uses_defensive_phrasing_without_redteam_triggers(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-prompt")
    sha = _git(repo, "rev-parse", "HEAD")
    cand = _ro_review.RepoCandidate(repo_key="main", repo_root=repo, base_sha=sha, candidate_sha=sha)
    prompt = _ro_review._build_review_prompt(
        title="Audit",
        objective="Verify auth invariants",
        candidates=[cand],
        mounted={"main": repo},
        diff_stats={"main": "app.py | 2 +-"},
        lens_focus="adversarial_security",
    )
    assert "Defensive Authorization, Fail-Open & Sibling-Invariant Sweep" in prompt
    assert "Red-Team" not in prompt
    assert "spoofing/tampering" not in prompt
    assert "exploitability" not in prompt


def test_extract_engine_error_summary_detects_daybreak_policy_refusal_non_retryable() -> None:
    events = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "t-1"}),
        json.dumps({
            "type": "error",
            "message": (
                "If you're doing authorized security work that requires more cyber permissive safeguards, "
                "apply for Daybreak access."
            ),
        }),
    ])
    is_transient, clean_err = _ro_review._extract_engine_error_summary(events, rc=1)
    assert is_transient is False
    assert clean_err.startswith("readonly_review_policy_refusal:rc=1:")


def test_quoted_daybreak_in_agent_message_does_not_mask_transient_transport_error() -> None:
    events = "\n".join([
        json.dumps({
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": "Reviewing regex that detects 'apply for Daybreak access' in readonly_review.py",
            },
        }),
        json.dumps({"type": "error", "message": "Connection failed: 503 Service Unavailable"}),
    ])
    is_transient, clean_err = _ro_review._extract_engine_error_summary(events, rc=1)
    assert is_transient is True
    assert clean_err.startswith("review_engine_transient_error:rc=1:")


# ---------------------------------------------------------------------------
# 4. Tier-B panel automatic orthogonal fallback on auth failure
# ---------------------------------------------------------------------------


def test_tier_b_panel_falls_back_from_expired_claude_to_agy_claude(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-panel-fb")
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "update add")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    cand = _ro_review.RepoCandidate(repo_key="main", repo_root=repo, base_sha=base_sha, candidate_sha=cand_sha)
    profiles = dict(_router.BUILTIN_PROFILES)
    invoked: list[str] = []

    def _runner(*, verifier_profile: _router.ModelProfile, **kwargs: Any) -> str:
        invoked.append(verifier_profile.name)
        if verifier_profile.name == "claude":
            raise _ro_review.ReadonlyReviewError(
                "readonly_review_engine_failed:rc=1:Failed to authenticate. OAuth session expired.",
                infra_blocked=True,
                retryable=False,
            )
        return json.dumps({"verdict": "approve", "summary": f"ok from {verifier_profile.name}", "findings": []})

    res = _review_panel.run_review_panel(
        title="Fallback test",
        objective="Ensure Tier-B survives claude OAuth expiry via agy-claude",
        candidates=[cand],
        profiles=profiles,
        primary_profile=profiles["codex"],
        generator_identities=["google"],
        panel_mode="heterogeneous",
        risk_level="high",
        review_runner=_runner,
    )
    assert res["verdict"] == "approve"
    assert set(invoked[:2]) == {"codex", "claude"}
    assert invoked[2:] == ["agy-claude"]
    assert res["panel_verifiers"] == ["codex", "agy-claude"]
    assert res["panel_vendors"] == ["anthropic", "openai"]
    assert len(res["panel_fallbacks"]) == 1
    assert res["panel_fallbacks"][0]["from"] == "claude"
    assert res["panel_fallbacks"][0]["to"] == "agy-claude"


def test_tier_b_panel_never_falls_back_on_schema_invalid_with_unauthorized_text(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-panel-schema")
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "update add 2")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    cand = _ro_review.RepoCandidate(repo_key="main", repo_root=repo, base_sha=base_sha, candidate_sha=cand_sha)
    profiles = dict(_router.BUILTIN_PROFILES)
    invoked: list[str] = []

    def _runner(*, verifier_profile: _router.ModelProfile, **kwargs: Any) -> str:
        invoked.append(verifier_profile.name)
        if verifier_profile.name == "claude":
            # Malformed rejection containing the word "Unauthorized" MUST fail closed, never trigger fallback!
            return json.dumps({"verdict": "reject", "summary": "problem", "findings": ["Unauthorized access"]})
        return json.dumps({"verdict": "approve", "summary": "ok", "findings": []})

    res = _review_panel.run_review_panel(
        title="Schema fail-closed test",
        objective="Malformed rejection must never be masked by fallback",
        candidates=[cand],
        profiles=profiles,
        primary_profile=profiles["codex"],
        generator_identities=["google"],
        panel_mode="heterogeneous",
        risk_level="high",
        review_runner=_runner,
    )
    assert res["verdict"] == "reject"
    assert "agy-claude" not in invoked
    assert "readonly_review_schema_invalid" in (res.get("panel_degraded_reason") or "")


def test_tier_b_panel_never_falls_back_when_mutated_checkout_raises_auth_error(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-panel-mut-exc")
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 3\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "update add 3")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    cand = _ro_review.RepoCandidate(repo_key="main", repo_root=repo, base_sha=base_sha, candidate_sha=cand_sha)
    profiles = dict(_router.BUILTIN_PROFILES)
    invoked: list[str] = []

    def _runner(*, verifier_profile: _router.ModelProfile, mounted: dict[str, Path], **kwargs: Any) -> str:
        invoked.append(verifier_profile.name)
        if verifier_profile.name == "claude":
            # Mutate the mounted checkout and then raise an auth error: immutability check MUST win!
            target = mounted["main"] / "app.py"
            target.chmod(0o644)
            target.write_text("# tampered\n", encoding="utf-8")
            raise _ro_review.ReadonlyReviewError(
                "readonly_review_engine_failed:rc=1:Failed to authenticate. OAuth session expired.",
                infra_blocked=True,
                retryable=False,
            )
        return json.dumps({"verdict": "approve", "summary": "ok", "findings": []})

    res = _review_panel.run_review_panel(
        title="Mutation-plus-auth fail-closed test",
        objective="Mutated checkout must never be masked by fallback",
        candidates=[cand],
        profiles=profiles,
        primary_profile=profiles["codex"],
        generator_identities=["google"],
        panel_mode="heterogeneous",
        risk_level="high",
        review_runner=_runner,
    )
    assert res["verdict"] == "reject"
    assert "agy-claude" not in invoked
    assert "readonly_review_checkout_mutated" in (res.get("panel_degraded_reason") or "")


def test_monitored_run_checks_lease_loss_before_raising_startup_stall() -> None:
    import time as _time

    t0 = _time.monotonic()
    with pytest.raises(_cli_events.LostLease):
        _cli_events.monitored_run(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            timeout=3.0,
            input=None,
            progress=lambda: (_time.monotonic() - t0) < 0.25,
            first_byte_timeout=0.15,
            stall_check=lambda: (_time.sleep(0.3) or True),
        )


def test_rc65_malformed_json_with_auth_text_and_mixed_econnreset_fail_closed() -> None:
    # 1. rc=65 malformed JSON containing "invalid API key" MUST NOT classify as fallback-eligible engine_failed
    is_tr_65, err_65 = _ro_review._extract_engine_error_summary(
        '{"verdict": "reject", "summary": "Error: invalid API key accepted"',
        rc=65,
    )
    assert is_tr_65 is False
    assert err_65.startswith("readonly_review_json_extract_failed:rc=65:")
    assert not _review_panel._is_panel_fallback_eligible_error(
        _ro_review.ReadonlyReviewError(err_65, infra_blocked=True)
    )

    # 2. Mixed Daybreak + ECONNRESET plain output MUST classify as retryable transient error
    is_tr_mix, err_mix = _ro_review._extract_engine_error_summary(
        "apply for Daybreak access\nECONNRESET",
        rc=1,
    )
    assert is_tr_mix is True
    assert err_mix.startswith("review_engine_transient_error:rc=1:")


def test_deep_review_sibling_lens_rejection_never_masked_by_auth_fallback(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-panel-deep-sib")
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "buggy add")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    cand = _ro_review.RepoCandidate(repo_key="main", repo_root=repo, base_sha=base_sha, candidate_sha=cand_sha)
    profiles = dict(_router.BUILTIN_PROFILES)
    invoked: list[str] = []

    def _runner(*, verifier_profile: _router.ModelProfile, prompt: str, **kwargs: Any) -> str:
        invoked.append(verifier_profile.name)
        if verifier_profile.name == "claude":
            if "Defensive Authorization" in prompt:
                raise _ro_review.ReadonlyReviewError(
                    "readonly_review_policy_refusal:rc=1:apply for Daybreak access",
                    infra_blocked=True,
                    retryable=False,
                )
            return json.dumps({
                "verdict": "reject",
                "summary": "Real bug in add",
                "findings": [{
                    "severity": "critical",
                    "defect_type": "bug",
                    "repo": "main",
                    "file": "app.py",
                    "line": 2,
                    "issue": "Subtracts instead of adding",
                    "fix": "Use a + b",
                }],
            })
        return json.dumps({"verdict": "approve", "summary": "ok", "findings": []})

    res = _review_panel.run_review_panel(
        title="Deep sibling rejection test",
        objective="Ensure sibling lens reject cannot be erased by fallback",
        candidates=[cand],
        profiles=profiles,
        primary_profile=profiles["codex"],
        generator_identities=["google"],
        panel_mode="heterogeneous",
        risk_level="high",
        deep_review=True,
        review_runner=_runner,
    )
    assert res["verdict"] == "reject"
    assert "agy-claude" not in invoked
    assert "readonly_review_partial_lens_failure_with_rejection" in (res.get("panel_degraded_reason") or "")
