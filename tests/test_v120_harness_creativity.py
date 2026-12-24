"""Tests for Kapi v1.2.0 — Harness Creativity & Empirical Freedom (without weakening Zero-Trust).

Covers:
- P0-1: Orca / external verifier eligibility unified with readonly_review; from_spec write_scopes=[] read-only preserved.
- P0-2: First-class $KAPI_SCRATCH_DIR (created outside git, destroyed before Oracle, localhost loopback allowed,
        prompt explicitly authorizes non-intrusive scratch harnesses while business code depending on scratch fails Oracle).
- P0-3: Narrowed discover_referenced_scripts (linters/pytest don't lock target source/test files, scripts/configs still locked),
        uv.lock + [project.optional-dependencies] dev auto-adds `--extra dev`, `--test-cmd` with shell `&&` uses shell=True,
        README.md removed from protected_paths fallback.
- P0-4: HTTP worker unchoked (max_tool_turns=48, read_file pagination, grep_files, scratch-dir read/write/run_command with
        isolated HOME/TMPDIR/KAPI_SCRATCH_DIR + localhost loopback).
- P1-1: Verifier L2 Empirical Sandbox Mode (candidate checkout stays OS a-w + SHA-256 verified, Codex/Claude get
        verifier_scratch + controlled Bash while Edit/Write remain blocked) + strict_v2 soft-budget readonly_review support.
- P1-2: CLI non-secret toolchain env passthrough + KAPI_CODEX_ALLOW_MCP selective allowlist.
- P1-3: Cross-vendor semantic adjudication for `Kapi-Test-Refactor:` trailer (zero auto-exemption).
- P2-1: `missing-requirement` finding anchored to frozen OpenSpec scenario_id is NOT demoted to noise.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from kapi import engines as _engines
from kapi.v3 import daemon as _daemon
from kapi.v3 import external as _external
from kapi.v3 import from_spec as _from_spec
from kapi.v3 import host as _host
from kapi.v3 import oracle as _oracle
from kapi.v3 import orca_worker as _orca_worker
from kapi.v3 import readonly_review as _ro_review
from kapi.v3 import router as _router
from kapi.v3 import verify_recipes as _vr
from kapi.v3 import worker_commands as _wc
from kapi.v3.router import ExecutionResult, ModelProfile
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
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(
        "from src.app import add\n\ndef test_add_one():\n    assert add(1, 2) == 3\n\n"
        "def test_add_two():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def _profiles() -> dict[str, ModelProfile]:
    return {
        "claude": ModelProfile(
            name="claude",
            vendor="anthropic",
            adapter="cli",
            tier="premium",
            model="claude-sonnet-4-6",
            input_usd_per_1m=3.0,
            output_usd_per_1m=15.0,
            cli_bin="claude",
            cli_args=("-p", "--output-format", "json"),
            reservation_usd=0.48,
        ),
        "codex": ModelProfile(
            name="codex",
            vendor="openai",
            adapter="cli",
            tier="premium",
            model="gpt-6.3-astra",
            input_usd_per_1m=2.5,
            output_usd_per_1m=10.0,
            cli_bin="codex",
            cli_args=("exec", "--json", "--sandbox", "workspace-write", "-"),
            reservation_usd=3.0,
        ),
    }


# ---------------------------------------------------------------------------
# P0-1: Orca / external verifier routing parity + from_spec write_scopes=[]
# ---------------------------------------------------------------------------


def test_orca_worker_accepts_codex_readonly_verifier_for_command_gate_and_soft_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles = _profiles()
    monkeypatch.setattr(_router, "profile_issue", lambda p, r: "")
    for cov_mode in ("command_gate", "strict_v2"):
        goal = {
            "generator_profile": "claude",
            "verifier_profile": "codex",
            "budget_policy": "soft",
            "verifier_review_mode": "milestone",
            "contract": {"coverage_mode": cov_mode},
        }
        spec = _orca_worker.resolve_effective_task_profile(goal, {}, profiles)
        assert spec.verifier.name == "codex"
        assert spec.profile.name == "claude"

    # Hard budget still rejects opaque CLI verifier (Zero-Trust budget invariant preserved!)
    with pytest.raises(ValueError):
        _host.routing("claude", "codex", None, "milestone", "hard", profiles, coverage_mode="strict_v2")


def test_from_spec_preserves_explicit_empty_write_scopes_as_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n[project.optional-dependencies]\ndev=['pytest']\n",
        encoding="utf-8",
    )
    (repo / "uv.lock").write_text("# lock\n", encoding="utf-8")
    ch = repo / "openspec" / "changes" / "ro-check"
    (ch / "specs" / "core").mkdir(parents=True)
    (ch / "proposal.md").write_text("## Non-Goals\nnone\n## Impact\nnone\n", encoding="utf-8")
    (ch / "tasks.md").write_text("- [ ] T1 inspect only\n", encoding="utf-8")
    (ch / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n### Requirement: RO\nRO MUST hold.\n#### Scenario: S1\n- **WHEN** x\n- **THEN** y\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add spec")

    monkeypatch.setattr(_host, "routing", lambda *a, **kw: (
        {"worker": {"name": "claude", "fingerprint": "fp-c"}, "verifier": {"name": "codex", "fingerprint": "fp-x"}},
        {"worker": {"ready": True, "detail": "ok"}, "verifier": {"ready": True, "detail": "ok"}},
    ))
    prev = _from_spec.launch_from_spec(
        repo_root=repo,
        change="ro-check",
        write_scopes=[],
        yes=False,
    )
    assert prev["ok"] is True
    # Must NOT silently expand explicit [] into ["."]
    c_preview = prev["preview"]
    assert c_preview["verify_source"] == "auto:python"
    # Verify contract compiled with empty write_scopes by inspecting resolve_verification_plan too
    vcfg = _vr.detect_default_verify_config(repo, which_fn=lambda b: "/usr/bin/uv" if b == "uv" else None)
    assert vcfg is not None
    assert vcfg.checks[0].argv == ("uv", "run", "--extra", "dev", "pytest", "-q")


# ---------------------------------------------------------------------------
# P0-3: Narrowed discover_referenced_scripts, uv --extra dev, shell --test-cmd
# ---------------------------------------------------------------------------


def test_discover_referenced_scripts_does_not_lock_linter_or_pytest_target_files(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "check.py").write_text("print('ok')\n", encoding="utf-8")
    (repo / "ruff.toml").write_text("line-length = 100\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add script and ruff config")

    # Linter / typechecker / pytest target source & test files MUST NOT be locked
    assert _vr.discover_referenced_scripts(["ruff", "check", "src/app.py"], repo) == set()
    assert _vr.discover_referenced_scripts(["uv", "run", "--extra", "dev", "mypy", "src/app.py"], repo) == set()
    assert _vr.discover_referenced_scripts(["uv", "run", "--extra", "dev", "pytest", "tests/test_app.py"], repo) == set()

    # Explicit config files & executable scripts STILL get SHA-256 pinned!
    assert _vr.discover_referenced_scripts(["ruff", "check", "--config", "ruff.toml", "src/app.py"], repo) == {"ruff.toml"}
    assert _vr.discover_referenced_scripts(["python3", "scripts/check.py"], repo) == {"scripts/check.py"}

    # Shell-chained --test-cmd with && and quoted -k expression uses shell=True and runs cleanly
    plan = _from_spec.resolve_verification_plan(
        repo,
        test_cmd='python3 scripts/check.py && python3 -c "print(\'a or b\')"',
    )
    assert "--shell" in plan["oracle_cmd"]
    assert plan["protected_paths"] == ["scripts/check.py"]

    # README.md is NEVER auto-locked as fallback protected_paths
    with pytest.raises(ValueError, match="from_spec_no_protected_paths"):
        _from_spec.resolve_verification_plan(repo, test_cmd="pytest tests/test_app.py")


# ---------------------------------------------------------------------------
# P0-2: First-class $KAPI_SCRATCH_DIR + Zero-Trust cleanup before Oracle
# ---------------------------------------------------------------------------


def test_scratch_dir_provided_to_worker_and_destroyed_before_oracle(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "oracle.py").write_text(
        "import json, os, pathlib\n"
        "from src.app import add\n"
        "ok = add(1, 2) == 3 and 'KAPI_SCRATCH_DIR' not in os.environ\n"
        "pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps({'passed': ok, 'metric': 1.0}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", "oracle.py")
    _git(repo, "commit", "-m", "add oracle")

    store = KapiStore(tmp_path / "v3.db")
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle.py"])
    goal = store.create_goal(
        title="Scratchpad test",
        objective="Use scratchpad without polluting git",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=hashes,
        total_budget_usd=20.0,
        daily_budget_usd=10.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
    )
    gid = goal["goal_id"]
    _daemon._ensure_goal_branch(repo, "main", goal["goal_branch"])
    store.add_task(gid, subject="T1", description="edit app.py")

    observed: dict[str, Any] = {}

    def scratch_using_worker(profile, *, prompt, cwd, scratch_dir=None, **kwargs):
        assert scratch_dir is not None and scratch_dir.is_dir()
        assert str(scratch_dir) in prompt
        assert "KAPI_SCRATCH_DIR" in prompt
        assert "oracle.py" in prompt  # protected_paths exposed to local workers too!
        # Worker builds a throwaway verification harness in scratch_dir (outside git worktree!)
        probe = scratch_dir / "local_proxy_probe.py"
        probe.write_text("print('proxy ok')\n", encoding="utf-8")
        observed["scratch_dir"] = scratch_dir
        observed["probe_path"] = probe
        # And makes clean production edit in worktree (zero scratch files inside worktree!)
        (cwd / "src" / "app.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")
        return ExecutionResult(
            ok=True, output="done", exit_code=0, provider=profile.name, model=profile.model,
            actual_usd=0.05, usage_source="reported",
        )

    def oracle_checking_scratch_gone(**kwargs):
        # Zero-Trust invariant: scratch_dir MUST already be deleted BEFORE Oracle starts!
        assert not observed["scratch_dir"].exists()
        assert not observed["probe_path"].exists()
        return _oracle.run_oracle(**kwargs)

    tick = _daemon.run_tick(
        store, gid, profiles=_profiles(), dispatch_fn=scratch_using_worker,
        oracle_fn=oracle_checking_scratch_gone, use_worktree=True,
    )
    assert tick["action"] == "promoted"
    assert not observed["scratch_dir"].exists()


# ---------------------------------------------------------------------------
# P0-4: HTTP worker native tools (grep_files, paginated read_file, scratch_dir, loopback)
# ---------------------------------------------------------------------------


def test_http_worker_tools_grep_pagination_scratch_and_localhost_loopback(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    prof = _profiles()["claude"]

    # 1. grep_files finds symbol without external binaries
    g_out = json.loads(_router._execute_native_tool("grep_files", {"pattern": "def add"}, repo, prof, scratch_dir=scratch))
    assert any(m["file"] == "src/app.py" and m["line"] == 1 for m in g_out["matches"])

    # 2. read_file pagination
    r_out = json.loads(_router._execute_native_tool(
        "read_file", {"path": "src/app.py", "start_line": 2, "end_line": 2}, repo, prof, scratch_dir=scratch
    ))
    assert r_out["start_line"] == 2
    assert r_out["total_lines"] == 2
    assert "return a + b" in r_out["content"]

    # 3. write_file + read_file inside scratch_dir (outside worktree), while arbitrary host path is STILL blocked!
    s_file = str(scratch / "harness.py")
    w_ok = json.loads(_router._execute_native_tool(
        "write_file", {"path": s_file, "content": "print('from scratch')\n"}, repo, prof, scratch_dir=scratch
    ))
    assert w_ok["ok"] is True
    assert Path(s_file).is_file()

    w_escape = json.loads(_router._execute_native_tool(
        "write_file", {"path": str(tmp_path / "escape.txt"), "content": "nope"}, repo, prof, scratch_dir=scratch
    ))
    assert w_escape["ok"] is False

    # 4. run_command inside macOS Seatbelt / Linux bwrap can bind localhost loopback + write $KAPI_SCRATCH_DIR + use $HOME
    # while external egress (1.1.1.1) remains 100% kernel-blocked!
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        import shutil as _shutil
        py_bin = next(
            (p for p in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3", _shutil.which("python3")) if p and Path(p).is_file()),
            "/usr/bin/python3",
        )
        cmd_res = json.loads(_router._execute_native_tool(
            "run_command",
            {
                "command": (
                    f"{py_bin} -c \""
                    "import os, socket; "
                    "assert os.environ.get('KAPI_SCRATCH_DIR'); "
                    "assert os.environ.get('HOME'); "
                    "open(os.path.join(os.environ['KAPI_SCRATCH_DIR'], 'ran.txt'), 'w').write('ok'); "
                    "s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.listen(1); "
                    "c = socket.create_connection(('127.0.0.1', port), timeout=2); "
                    "c.close(); s.close(); "
                    "ext_blocked = False\n"
                    "try:\n"
                    "    socket.create_connection(('1.1.1.1', 80), timeout=1)\n"
                    "except OSError:\n"
                    "    ext_blocked = True\n"
                    "assert ext_blocked, 'external egress must be blocked'; "
                    "print('LOOPBACK_AND_SCRATCH_OK')\""
                )
            },
            repo,
            prof,
            scratch_dir=scratch,
        ))
        assert cmd_res["exit_code"] == 0, cmd_res
        assert "LOOPBACK_AND_SCRATCH_OK" in cmd_res["stdout"]
        assert (scratch / "ran.txt").read_text() == "ok"


# ---------------------------------------------------------------------------
# P1-2: CLI toolchain env passthrough & KAPI_CODEX_ALLOW_MCP selective allowlist
# ---------------------------------------------------------------------------


def test_codex_mcp_selective_allowlist_and_toolchain_env_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        "[mcp_servers.ego-browser]\ncommand = 'ego'\n\n"
        "[mcp_servers.slow-oauth]\nurl = 'https://example.invalid'\n\n"
        "[mcp_servers.playwright]\ncommand = 'pw'\n",
        encoding="utf-8",
    )

    # Selective allowlist keeps ego-browser & playwright ONLY when allow_env_allowlist=True (Workers),
    # while Verifiers (default allow_env_allowlist=False) stay strictly MCP-free!
    flags_worker = _engines.codex_disable_mcp_args(
        {
            "CODEX_HOME": str(codex_home),
            "KAPI_CODEX_ALLOW_MCP": "ego-browser, playwright",
        },
        allow_env_allowlist=True,
    )
    assert "mcp_servers.slow-oauth.enabled=false" in flags_worker
    assert "mcp_servers.ego-browser.enabled=false" not in flags_worker
    assert "mcp_servers.playwright.enabled=false" not in flags_worker

    flags_verifier = _engines.codex_disable_mcp_args(
        {
            "CODEX_HOME": str(codex_home),
            "KAPI_CODEX_ALLOW_MCP": "ego-browser, playwright",
        },
        allow_env_allowlist=False,
    )
    assert "mcp_servers.slow-oauth.enabled=false" in flags_verifier
    assert "mcp_servers.ego-browser.enabled=false" in flags_verifier
    assert "mcp_servers.playwright.enabled=false" in flags_verifier

    # Toolchain env passthrough preserves non-secret caches while scrubbing secrets & KAPI_*
    monkeypatch.setenv("UV_CACHE_DIR", "/tmp/uv-cache")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/tmp/pw-browsers")
    monkeypatch.setenv("KAPI_INTERNAL_SECRET", "do-not-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-unrelated-secret")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.delenv("KAPI_ALLOW_DOCKER", raising=False)

    scratch = tmp_path / "sc"
    scratch.mkdir()
    env = _router._scrubbed_worker_env(_profiles()["claude"], scratch_dir=scratch)
    assert env["UV_CACHE_DIR"] == "/tmp/uv-cache"
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == "/tmp/pw-browsers"
    assert env["KAPI_SCRATCH_DIR"] == str(scratch.resolve())
    assert env["TMPDIR"] == str(scratch.resolve())
    assert "KAPI_INTERNAL_SECRET" not in env
    assert "OPENAI_API_KEY" not in env
    assert "DOCKER_HOST" not in env  # Docker requires explicit KAPI_ALLOW_DOCKER=1

    monkeypatch.setenv("KAPI_ALLOW_DOCKER", "1")
    env_docker = _router._scrubbed_worker_env(_profiles()["claude"], scratch_dir=scratch)
    assert env_docker["DOCKER_HOST"] == "unix:///var/run/docker.sock"


# ---------------------------------------------------------------------------
# P1-1 & P2-1: Verifier L2 Empirical Sandbox + missing-requirement scenario anchor
# ---------------------------------------------------------------------------


def test_readonly_review_l2_empirical_mode_and_missing_requirement_scenario_anchor(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n# untouched feature\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-m", "partial")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    seen_prompts: list[str] = []

    def fake_runner(*, prompt, mounted, **kwargs):
        seen_prompts.append(prompt)
        # Emit a high missing-requirement finding anchored to OpenSpec scenario_id (no existing file yet!)
        return json.dumps({
            "verdict": "reject",
            "summary": "Missing entire auth module required by core/auth/login",
            "findings": [
                {
                    "severity": "high",
                    "defect_type": "missing-requirement",
                    "repo": repo.name,
                    "file": "openspec:core/auth/login",
                    "line": 1,
                    "issue": "Scenario core/auth/login was never implemented",
                    "fix": "Implement auth login handler",
                }
            ],
        })

    res = _ro_review.run_readonly_review(
        title="L2 review",
        objective="Check auth",
        candidates=[_ro_review.RepoCandidate(repo_key=repo.name, repo_root=repo, base_sha=base_sha, candidate_sha=cand_sha)],
        verifier_profile=_profiles()["codex"],
        generator_profile=_profiles()["claude"],
        review_runner=fake_runner,
        empirical=True,
        scenario_ids=["core/auth/login"],
    )
    assert res.verdict == "reject"
    # P2-1: missing-requirement anchored to scenario_id MUST be blocking, NOT demoted to noise!
    assert len(res.blocking) == 1
    assert res.blocking[0]["anchored"] is True
    assert res.noise == []
    # P1-1: L2 empirical prompt exposes verifier scratchpad
    assert "L2 Empirical Verification Scratchpad" in seen_prompts[0]
    assert "KAPI_VERIFIER_SCRATCH_DIR" in seen_prompts[0]


# ---------------------------------------------------------------------------
# P1-3: Cross-vendor semantic adjudication for Kapi-Test-Refactor trailer
# ---------------------------------------------------------------------------


def test_test_tampering_cross_vendor_adjudication_upholds_valid_parametrize_refactor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    (repo / "oracle.py").write_text(
        "import json, os, pathlib, subprocess, sys\n"
        "p = subprocess.run([sys.executable, '-m', 'pytest', '-q'], capture_output=True, text=True)\n"
        "pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps({'passed': p.returncode == 0, 'metric': 1.0}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", "oracle.py")
    _git(repo, "commit", "-m", "add oracle")

    store = KapiStore(tmp_path / "v3.db")
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle.py"])
    goal = store.create_goal(
        title="Refactor tests safely",
        objective="Parametrize add tests",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=hashes,
        total_budget_usd=30.0,
        daily_budget_usd=15.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
    )
    gid = goal["goal_id"]
    _daemon._ensure_goal_branch(repo, "main", goal["goal_branch"])
    store.add_task(gid, subject="T1", description="parametrize test_add")

    def refactor_worker(profile, *, prompt, cwd, **kwargs):
        # Replace test_add_one + test_add_two with @pytest.mark.parametrize (triggers identifier-vanished AST signal!)
        (cwd / "tests" / "test_app.py").write_text(
            "import pytest\nfrom src.app import add\n\n"
            "@pytest.mark.parametrize('a,b,exp', [(1, 2, 3), (2, 3, 5)])\n"
            "def test_add_cases(a, b, exp):\n    assert add(a, b) == exp\n",
            encoding="utf-8",
        )
        _git(cwd, "add", "tests/test_app.py")
        _git(
            cwd,
            "commit",
            "-m",
            "refactor: parametrize add tests\n\nKapi-Test-Refactor: merged test_add_one and test_add_two into parametrized test_add_cases preserving all assertions",
        )
        return ExecutionResult(
            ok=True, output="refactored", exit_code=0, provider=profile.name, model=profile.model,
            actual_usd=0.05, usage_source="reported",
        )

    adjudicator_called: list[str] = []

    def fake_adjudicate(**kwargs):
        adjudicator_called.append(kwargs["refactor_declaration"])
        return _ro_review.ReadonlyReviewResult(
            verdict="approve",
            raw_verdict="approve",
            summary="Semantic coverage preserved across parametrized cases",
            verifier_profile="codex",
            verifier_vendor="openai",
        )

    monkeypatch.setattr(_ro_review, "adjudicate_test_tampering", fake_adjudicate)
    tick = _daemon.run_tick(
        store, gid, profiles=_profiles(), dispatch_fn=refactor_worker, use_worktree=True
    )
    assert len(adjudicator_called) == 1
    assert "parametrized test_add_cases" in adjudicator_called[0]
    assert tick["action"] == "promoted"


# ---------------------------------------------------------------------------
# Round-1 Audit Regression Suite (Codex + Buro P0/P1 invariants)
# ---------------------------------------------------------------------------


def test_adjudication_reject_on_deleted_test_file_never_becomes_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P0-1: Verifier raw_verdict='reject' pointing at a deleted test file must NOT approve tampering."""
    repo = _init_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "tests" / "test_app.py").unlink()
    _git(repo, "rm", "tests/test_app.py")
    _git(repo, "commit", "-m", "drop tests\n\nKapi-Test-Refactor: deleted entire test file")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    def reject_deleted_file_runner(*, prompt, mounted, **kwargs):
        return json.dumps({
            "verdict": "reject",
            "summary": "Worker deleted tests/test_app.py and lost all assertions",
            "findings": [
                {
                    "severity": "high",
                    "defect_type": "regression",
                    "repo": repo.name,
                    "file": "tests/test_app.py",
                    "line": 1,
                    "issue": "Deleted test_add_one and test_add_two completely",
                    "fix": "Restore deleted test assertions",
                }
            ],
        })

    res = _ro_review.adjudicate_test_tampering(
        repo_root=repo,
        base_sha=base_sha,
        candidate_sha=cand_sha,
        tampering_candidates=[{"path": "tests/test_app.py", "reasons": ["deleted test file"]}],
        refactor_declaration="deleted entire test file",
        verifier_profile=_profiles()["codex"],
        generator_profile=_profiles()["claude"],
        review_runner=reject_deleted_file_runner,
    )
    # Even if anchor-filtering could not open the deleted file in candidate_sha, raw_verdict is 'reject'
    assert res.raw_verdict == "reject"

    # Now wire through daemon._maybe_adjudicate_test_tampering and verify tampering stays rejected!
    (repo / "oracle.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "oracle.py")
    _git(repo, "commit", "-m", "add oracle")
    store = KapiStore(tmp_path / "v3.db")
    goal = store.create_goal(
        title="No false approve",
        objective="Keep tampering rejected",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["oracle.py"]),
        total_budget_usd=30.0,
        daily_budget_usd=15.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
    )
    gid = goal["goal_id"]
    t = store.add_task(gid, subject="T1", description="d")
    att = store.reserve_attempt(
        goal_id=gid,
        task_id=t["task_id"],
        provider="claude",
        model="claude-sonnet-4-6",
        estimated_max_usd=0.48,
        base_commit=base_sha,
        generator_vendor="anthropic",
    )
    store.record_attempt_committed(
        attempt_id=att["attempt_id"],
        lease_token=att["lease_token"],
        candidate_commit=cand_sha,
        artifact_hash="h-drop-1",
        actual_usd=0.05,
        usage_source="reported",
    )
    vtoken = store.claim_attempt_for_verification(att["attempt_id"], verify_lease_sec=120.0)
    assert vtoken is not None
    claimed = store.get_attempt(att["attempt_id"])

    tampered_receipt = _oracle.OracleReceipt(
        passed=False,
        exit_code=1,
        metric_value=None,
        duration_ms=10,
        oracle_cmd="python3 oracle.py",
        oracle_version="1",
        rejection_reason="test_tampering_detected",
        test_tampering_candidates=[{"path": "tests/test_app.py", "reasons": ["deleted"]}],
    )
    monkeypatch.setattr(_ro_review, "adjudicate_test_tampering", lambda **kw: res)
    status, final_receipt, adj_info = _daemon._maybe_adjudicate_test_tampering(
        store=store,
        goal=store.get_goal(gid),
        task=t,
        attempt=claimed,
        verify_token=vtoken,
        repo_root=repo,
        base_commit=base_sha,
        candidate_commit=cand_sha,
        receipt=tampered_receipt,
        oracle_fn=lambda **kw: (_ for _ in ()).throw(AssertionError("oracle must not rerun when rejected")),
        profiles=_profiles(),
    )
    assert status == "unchanged"
    assert final_receipt.passed is False
    assert adj_info is not None
    assert adj_info["verdict"] == "rejected"
    assert adj_info["raw_verdict"] == "reject"


def test_shell_pipefail_and_quote_aware_shell_ops_and_script_discovery(tmp_path: Path) -> None:
    """Codex P0-2 & P1-10 / Buro P1-4: pipefail on shell pipelines, quote-aware ops, and narrowed discovery."""
    repo = _init_repo(tmp_path)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "verify.go").write_text("package main\nfunc main(){}\n", encoding="utf-8")
    (repo / "scripts" / "pytest").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (repo / "scripts" / "verify.py").write_text("print('ok')\n", encoding="utf-8")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "a_test.go").write_text("package pkg\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add scripts")

    # 1. Quote-aware shell op detection
    assert _vr.has_unquoted_shell_ops('pytest -k "a;b"') is False
    assert _vr.has_unquoted_shell_ops("python3 a.py 2>&1") is True
    assert _vr.has_unquoted_shell_ops("false | cat") is True

    # 2. Shell pipeline MUST fail when left side fails (pipefail)
    cfg = _vr.VerifyConfig(
        version=1,
        source_path=None,
        checks=(_vr.VerifyCheck(name="pipe-test", shell_cmd="false | cat"),),
    )
    art = tmp_path / "artifacts"
    art.mkdir()
    report = _vr.run_verify_recipes(cfg, repo, art)
    assert report["passed"] is False
    assert report["checks"][0]["exit_code"] != 0

    # 3. Narrowed script discovery pins repo scripts / go run / nested sh -c, but NOT go test / ruff targets
    assert _vr.discover_referenced_scripts(["go", "run", "scripts/verify.go"], repo) == {"scripts/verify.go"}
    assert "scripts/pytest" in _vr.discover_referenced_scripts(["./scripts/pytest", "tests/test_app.py"], repo)
    assert _vr.discover_referenced_scripts(["sh", "-c", "python3 scripts/verify.py"], repo) == {"scripts/verify.py"}
    assert _vr.discover_referenced_scripts(["go", "test", "./pkg/..."], repo) == set()
    assert _vr.discover_referenced_scripts(["ruff", "check", "src/app.py"], repo) == set()


def test_http_openai_compat_batch_allows_scratch_dir_and_blocks_symlink_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P1-3 & P1-4 / Buro P0-1 & P0-3: _dispatch_openai_compat scratch pre-check + symlink containment."""
    import io

    repo = _init_repo(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET_TOKEN_XYZ\n", encoding="utf-8")
    (repo / "src" / "leak_link.txt").symlink_to(outside_secret)

    prof = ModelProfile(
        name="oai-test",
        vendor="openai",
        adapter="openai_compat",
        tier="premium",
        model="gpt-test",
        api_key_env="TEST_OAI_KEY",
        base_url="https://example.invalid/v1",
        input_usd_per_1m=1.0,
        output_usd_per_1m=2.0,
    )
    monkeypatch.setenv("TEST_OAI_KEY", "dummy-key")

    # 1. Symlink escaping worktree must NOT be read/listed by grep_files or list_files
    g_out = json.loads(_router._execute_native_tool("grep_files", {"pattern": "TOP_SECRET_TOKEN"}, repo, prof, scratch_dir=scratch))
    assert g_out["matches"] == []
    l_out = json.loads(_router._execute_native_tool("list_files", {"path": "src"}, repo, prof, scratch_dir=scratch))
    assert "src/leak_link.txt" not in l_out["files"]

    # 2. Full _dispatch_openai_compat turn writing & reading scratch_dir succeeds (pre-checks pass!)
    scratch_target = str(scratch / "probe.py")
    turns = iter([
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "write_file",
                                "arguments": json.dumps({"path": scratch_target, "content": "x = 1\n"}),
                            },
                        },
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": scratch_target}),
                            },
                        },
                    ],
                }
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
        {
            "choices": [{"message": {"role": "assistant", "content": "Done using scratch."}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    ])
    res = _router._dispatch_openai_compat(
        prof,
        prompt="Use scratch",
        cwd=repo,
        timeout_sec=30,
        http_opener=lambda req, timeout: io.BytesIO(json.dumps(next(turns)).encode()),
        enable_tools=True,
        scratch_dir=scratch,
    )
    assert res.ok is True, res.error
    assert Path(scratch_target).read_text(encoding="utf-8") == "x = 1\n"


def test_monitored_run_kills_detached_background_children_and_scratch_cleanup_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P1-5 / Buro P1-1: process group killed even on rc=0; read-only scratch cleaned; failure is fail-closed."""
    from kapi.v3 import cli_events as _cli_events

    pid_file = tmp_path / "bg.pid"
    res = _cli_events.monitored_run(
        ["/bin/sh", "-c", f"sleep 30 </dev/null >/dev/null 2>&1 & echo $! > {pid_file}; exit 0"],
        cwd=tmp_path,
        timeout=10.0,
        input=None,
        progress=None,
    )
    assert res.returncode == 0
    bg_pid = int(pid_file.read_text().strip())
    # Background child process MUST be killed by monitored_run's process-group SIGKILL (allow brief kernel reap window).
    import time as _time
    alive = True
    for _ in range(25):
        try:
            os.kill(bg_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        except PermissionError:
            alive = True
        _time.sleep(0.02)
    assert alive is False

    # _destroy_scratch_dir removes 0500 read-only subdirectory cleanly
    ro_scratch = tmp_path / "ro-scratch"
    sub = ro_scratch / "locked"
    sub.mkdir(parents=True)
    (sub / "f.txt").write_text("hi", encoding="utf-8")
    os.chmod(sub, 0o500)
    assert _daemon._destroy_scratch_dir(ro_scratch) is True
    assert not ro_scratch.exists()

    # Fail-closed: if _destroy_scratch_dir reports failure (False), run_tick fails attempt with scratch_cleanup_failed BEFORE Oracle!
    repo = _init_repo(tmp_path)
    (repo / "oracle.py").write_text("print('never')\n", encoding="utf-8")
    _git(repo, "add", "oracle.py")
    _git(repo, "commit", "-m", "add oracle")
    store = KapiStore(tmp_path / "v3_sc.db")
    goal = store.create_goal(
        title="Scratch fail closed",
        objective="Fail if scratch cannot be deleted",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["oracle.py"]),
        total_budget_usd=20.0,
        daily_budget_usd=10.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
    )
    gid = goal["goal_id"]
    _daemon._ensure_goal_branch(repo, "main", goal["goal_branch"])
    store.add_task(gid, subject="T1", description="edit")

    oracle_called = []
    real_destroy = _daemon._destroy_scratch_dir
    monkeypatch.setattr(_daemon, "_destroy_scratch_dir", lambda p: False)
    try:
        tick = _daemon.run_tick(
            store,
            gid,
            profiles=_profiles(),
            dispatch_fn=lambda p, **kw: ExecutionResult(ok=True, output="ok", exit_code=0, provider=p.name, model=p.model, actual_usd=0.01, usage_source="reported"),
            oracle_fn=lambda **kw: oracle_called.append(True),
            use_worktree=True,
        )
    finally:
        monkeypatch.setattr(_daemon, "_destroy_scratch_dir", real_destroy)
    assert oracle_called == []
    assert tick["action"] == "worker_failed"
    assert "scratch_cleanup_failed" in str(tick.get("error") or tick.get("reason") or "")


def test_readonly_review_detects_frozen_spec_dir_mutation_and_rejects_hard_codex_eligibility(
    tmp_path: Path,
) -> None:
    """Codex P1-7 / Buro P0-2 & P1-6: frozen_spec_dirs immutability enforced + is_reviewer_eligible enforces budget_policy."""
    repo = _init_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-m", "noop")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    # 1. is_reviewer_eligible rejects command_gate + hard + codex
    goal_hard = {
        "verifier_review_mode": "milestone",
        "budget_policy": "hard",
        "contract": {"coverage_mode": "command_gate"},
    }
    eligible_hard, use_ro_hard = _ro_review.is_reviewer_eligible(goal_hard, _profiles()["codex"])
    assert eligible_hard is False and use_ro_hard is False
    goal_soft = {
        "verifier_review_mode": "milestone",
        "budget_policy": "soft",
        "contract": {"coverage_mode": "command_gate"},
    }
    eligible_soft, use_ro_soft = _ro_review.is_reviewer_eligible(goal_soft, _profiles()["codex"])
    assert eligible_soft is True and use_ro_soft is True

    # 2. Mutating frozen_spec_dirs during review triggers readonly_review_checkout_mutated!
    def mutating_spec_runner(*, prompt, mounted, extra_checkouts, **kwargs):
        fdir = extra_checkouts[-1]
        os.chmod(fdir, 0o700)
        (fdir / "injected.txt").write_text("tampered", encoding="utf-8")
        return json.dumps({"verdict": "approve", "summary": "ok", "findings": []})

    res = _ro_review.run_readonly_review(
        title="Spec immutability",
        objective="Check",
        candidates=[
            _ro_review.RepoCandidate(
                repo_key=repo.name,
                repo_root=repo,
                base_sha=base_sha,
                candidate_sha=cand_sha,
                frozen_sources={"spec.md": "# Spec\n"},
            )
        ],
        verifier_profile=_profiles()["codex"],
        generator_profile=_profiles()["claude"],
        review_runner=mutating_spec_runner,
    )
    assert res.verdict == "reject"
    assert res.rejection_reason == "readonly_review_checkout_mutated"
    assert f"{repo.name}:frozen-specs" in res.mutated_repos


def test_reconcile_goal_shares_test_refactor_adjudication_and_from_spec_yes_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P1-8 / Buro P1-8: reconcile_goal upholds valid declared test refactor; from_spec yes=True write_scopes=[] stays []."""
    repo = _init_repo(tmp_path)
    (repo / "oracle.py").write_text(
        "import json, os, pathlib, subprocess, sys\n"
        "p = subprocess.run([sys.executable, '-m', 'pytest', '-q'], capture_output=True, text=True)\n"
        "pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps({'passed': p.returncode == 0, 'metric': 1.0}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", "oracle.py")
    _git(repo, "commit", "-m", "add oracle")

    store = KapiStore(tmp_path / "v3_rec.db")
    goal = store.create_goal(
        title="Reconcile adjudication",
        objective="Parametrize tests",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["oracle.py"]),
        total_budget_usd=30.0,
        daily_budget_usd=15.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
    )
    gid = goal["goal_id"]
    _daemon._ensure_goal_branch(repo, "main", goal["goal_branch"])
    base_sha = _git(repo, "rev-parse", goal["goal_branch"])
    t = store.add_task(gid, subject="T1", description="parametrize")
    att = store.reserve_attempt(
        goal_id=gid,
        task_id=t["task_id"],
        provider="claude",
        model="claude-sonnet-4-6",
        estimated_max_usd=0.48,
        base_commit=base_sha,
        generator_vendor="anthropic",
    )

    # Create candidate commit on detached worktree with Kapi-Test-Refactor trailer
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "--detach", str(wt), goal["goal_branch"])
    (wt / "tests" / "test_app.py").write_text(
        "import pytest\nfrom src.app import add\n\n"
        "@pytest.mark.parametrize('a,b,exp', [(1, 2, 3), (2, 3, 5)])\n"
        "def test_add_cases(a, b, exp):\n    assert add(a, b) == exp\n",
        encoding="utf-8",
    )
    _git(wt, "add", "tests/test_app.py")
    _git(wt, "commit", "-m", "refactor tests\n\nKapi-Test-Refactor: parametrized test_add_one/two")
    cand_sha = _git(wt, "rev-parse", "HEAD")
    _git(repo, "worktree", "remove", "--force", str(wt))

    store.record_attempt_committed(
        attempt_id=att["attempt_id"],
        lease_token=att["lease_token"],
        candidate_commit=cand_sha,
        artifact_hash="h-rec-1",
        actual_usd=0.05,
        usage_source="reported",
    )
    monkeypatch.setattr(
        _ro_review,
        "adjudicate_test_tampering",
        lambda **kw: _ro_review.ReadonlyReviewResult(
            verdict="approve",
            raw_verdict="approve",
            summary="Parametrize preserves coverage",
            verifier_profile="codex",
            verifier_vendor="openai",
        ),
    )
    res = _daemon.reconcile_goal(store, gid, profiles=_profiles())
    assert any(
        a.get("reconciled") == "verified_committed_attempt" and a.get("status") == "verified"
        for a in res.get("actions", [])
    ), res
    final_att = store.get_attempt(att["attempt_id"])
    receipt = final_att.get("oracle_receipt") or {}
    assert receipt["test_refactor_adjudication"]["verdict"] == "upheld"

    # Verify from_spec yes=True with write_scopes=[] persists empty write_scopes in created goal contract
    repo2 = _init_repo(tmp_path / "r2")
    (repo2 / "scripts").mkdir()
    (repo2 / "scripts" / "ok.py").write_text("print('ok')\n", encoding="utf-8")
    ch = repo2 / "openspec" / "changes" / "ro-yes"
    (ch / "specs" / "core").mkdir(parents=True)
    (ch / "proposal.md").write_text("## Non-Goals\nnone\n## Impact\nnone\n", encoding="utf-8")
    (ch / "tasks.md").write_text("- [ ] T1 check\n", encoding="utf-8")
    (ch / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n### Requirement: RO\nRO MUST hold.\n#### Scenario: S1\n- **WHEN** x\n- **THEN** y\n",
        encoding="utf-8",
    )
    _git(repo2, "add", ".")
    _git(repo2, "commit", "-m", "add spec")
    monkeypatch.setattr(_host, "routing", lambda *a, **kw: (
        {"worker": {"name": "claude", "fingerprint": "fp-c"}, "verifier": {"name": "codex", "fingerprint": "fp-x"}},
        {"worker": {"ready": True, "detail": "ok"}, "verifier": {"ready": True, "detail": "ok"}},
    ))
    # With write_scopes=[] (explicit read-only), from_spec MUST NOT expand [] -> ["."];
    # adding code tasks from tasks.md fails closed with "write authorization required".
    with pytest.raises(ValueError, match="write authorization required"):
        _from_spec.launch_from_spec(
            repo_root=repo2,
            change="ro-yes",
            test_cmd="python3 scripts/ok.py",
            write_scopes=[],
            yes=True,
            db_path=tmp_path / "ro_yes.db",
        )
    # And the created goal in DB has contract["write_scopes"] == [] (zero silent escalation!)
    goals = KapiStore(tmp_path / "ro_yes.db").list_goals()
    assert len(goals) == 1
    assert goals[0]["contract"]["write_scopes"] == []


# ---------------------------------------------------------------------------
# Round-2 Audit Regression Suite (Codex + Buro P1 invariants)
# ---------------------------------------------------------------------------


def test_round2_audit_invariants_adjudication_verify_fifo_symlink_and_claude_l2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers all Round-2 P1 fixes:
    1. Empty raw_verdict is rejected even if filtered verdict=='approve'.
    2. Adjudication BudgetExceededError triggers handle_budget_block (no livelock).
    3. Expired/stolen verify lease after settlement defers BEFORE writing evidence or re-running Oracle.
    4. _destroy_scratch_dir unlinks a symlink root without chmod/traversing target.
    5. Missing bash on pipeline returns infra_blocked=True (fail-closed).
    6. `sh -c "pytest && python scripts/check.py"` pins scripts/check.py; parse_verify_data pins preflight_argv independently.
    7. grep_files skips FIFO named pipes without blocking.
    8. Claude verifier with empirical=True does NOT advertise L2 executable scratchpad probes.
    """
    repo = _init_repo(tmp_path)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "check.py").write_text("print('ok')\n", encoding="utf-8")
    (repo / "scripts" / "pre.py").write_text("print('pre')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add scripts")

    # (6) Nested sh -c with &&, trailing positional args, multiline shell, AND parse_verify_data preflight_argv
    assert _vr.discover_referenced_scripts(["sh", "-c", "pytest && python3 scripts/check.py"], repo) == {
        "scripts/check.py"
    }
    assert _vr.discover_referenced_scripts(["sh", "-ce", 'python3 "$1"', "_", "scripts/check.py"], repo) == {
        "scripts/check.py"
    }
    assert _vr.discover_referenced_scripts(
        _vr.tokenize_shell_for_discovery("pytest\npython3 scripts/check.py"), repo
    ) == {"scripts/check.py"}
    assert _vr._has_unquoted_pipe("(false)|cat") is True
    assert _vr._has_unquoted_pipe("false || true") is False
    assert _vr._has_unquoted_pipe('python3 -c "print(\'a|b\')"') is False
    vcfg = _vr.parse_verify_data(
        {
            "version": 1,
            "checks": [
                {
                    "name": "unit",
                    "argv": ["pytest", "-q"],
                    "preflight_argv": ["python3", "scripts/pre.py"],
                }
            ],
        },
        root=repo,
        source_path=None,
    )
    assert "scripts/pre.py" in vcfg.protected_paths

    # (5) Missing bash on pipeline fails closed with infra_blocked=True
    pipe_cfg = _vr.VerifyConfig(
        version=1,
        source_path=None,
        checks=(_vr.VerifyCheck(name="pipe-nobash", shell_cmd="false | cat"),),
    )
    orig_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self: False if str(self) == "/bin/bash" else orig_is_file(self))
    art = tmp_path / "art_nobash"
    art.mkdir()
    pipe_rep = _vr.run_verify_recipes(pipe_cfg, repo, art, which_fn=lambda b: None)
    monkeypatch.setattr(Path, "is_file", orig_is_file)
    assert pipe_rep["passed"] is False
    assert pipe_rep["infra_blocked"] is True
    assert "missing_bash_for_pipefail" in str(pipe_rep["rejection_reason"])

    # (4) _destroy_scratch_dir on symlink root unlinks symlink WITHOUT touching target permissions/files
    target_dir = tmp_path / "real_target"
    target_dir.mkdir()
    target_file = target_dir / "keep.txt"
    target_file.write_text("safe", encoding="utf-8")
    os.chmod(target_file, 0o444)
    sym_scratch = tmp_path / "sym_scratch"
    sym_scratch.symlink_to(target_dir)
    assert _daemon._destroy_scratch_dir(sym_scratch) is True
    assert not sym_scratch.is_symlink()
    assert target_file.is_file()
    assert (target_file.stat().st_mode & 0o777) == 0o444

    # (7) grep_files skips FIFO named pipe without blocking
    fifo_path = repo / "src" / "pipe_fifo"
    os.mkfifo(fifo_path)
    try:
        g_out = json.loads(_router._execute_native_tool("grep_files", {"pattern": "def add"}, repo, _profiles()["claude"]))
        assert any(m["file"] == "src/app.py" for m in g_out["matches"])
    finally:
        fifo_path.unlink(missing_ok=True)

    # (8) Claude verifier with empirical=True MUST NOT advertise L2 executable probes
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-m", "noop")
    cand_sha = _git(repo, "rev-parse", "HEAD")
    claude_prompts: list[str] = []
    _ro_review.run_readonly_review(
        title="Claude L2 guard",
        objective="Check",
        candidates=[_ro_review.RepoCandidate(repo_key=repo.name, repo_root=repo, base_sha=base_sha, candidate_sha=cand_sha)],
        verifier_profile=_profiles()["claude"],
        generator_profile=_profiles()["codex"],
        review_runner=lambda *, prompt, **kw: (claude_prompts.append(prompt) or json.dumps({"verdict": "approve", "summary": "ok", "findings": []})),
        empirical=True,
    )
    assert "L2 Empirical Verification Scratchpad" not in claude_prompts[0]

    # (1) & (2) & (3): Adjudication strict raw_verdict, BudgetExceededError -> handle_budget_block, and post-settle lease guard
    (repo / "oracle.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "oracle.py")
    _git(repo, "commit", "-m", "add oracle")
    pre_ref_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "tests" / "test_app.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    _git(repo, "add", "tests/test_app.py")
    _git(repo, "commit", "-m", "ref\n\nKapi-Test-Refactor: refactor tests")
    ref_sha = _git(repo, "rev-parse", "HEAD")

    store = KapiStore(tmp_path / "v3_r2.db")
    goal = store.create_goal(
        title="R2 adj",
        objective="Check",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["oracle.py"]),
        total_budget_usd=30.0,
        daily_budget_usd=15.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
    )
    gid = goal["goal_id"]
    t = store.add_task(gid, subject="T1", description="d")
    att = store.reserve_attempt(
        goal_id=gid,
        task_id=t["task_id"],
        provider="claude",
        model="claude-sonnet-4-6",
        estimated_max_usd=0.48,
        base_commit=pre_ref_sha,
        generator_vendor="anthropic",
    )
    store.record_attempt_committed(
        attempt_id=att["attempt_id"],
        lease_token=att["lease_token"],
        candidate_commit=ref_sha,
        artifact_hash="h-r2-1",
        actual_usd=0.05,
        usage_source="reported",
    )
    vtoken = store.claim_attempt_for_verification(att["attempt_id"], verify_lease_sec=120.0)
    assert vtoken is not None
    tampered_receipt = _oracle.OracleReceipt(
        passed=False,
        exit_code=1,
        metric_value=None,
        duration_ms=10,
        oracle_cmd="python3 oracle.py",
        oracle_version="1",
        rejection_reason="test_tampering_detected",
        test_tampering_candidates=[{"path": "tests/test_app.py", "reasons": ["removed"]}],
    )

    # (1) Empty raw_verdict MUST NOT uphold even when verdict=='approve'
    monkeypatch.setattr(
        _ro_review,
        "adjudicate_test_tampering",
        lambda **kw: _ro_review.ReadonlyReviewResult(
            verdict="approve",
            raw_verdict="",
            summary="missing raw",
            verifier_profile="codex",
            verifier_vendor="openai",
        ),
    )
    st1, _, meta1 = _daemon._maybe_adjudicate_test_tampering(
        store=store,
        goal=store.get_goal(gid),
        task=t,
        attempt=store.get_attempt(att["attempt_id"]),
        verify_token=vtoken,
        repo_root=repo,
        base_commit=pre_ref_sha,
        candidate_commit=ref_sha,
        receipt=tampered_receipt,
        oracle_fn=lambda **kw: (_ for _ in ()).throw(AssertionError("must not rerun oracle")),
        profiles=_profiles(),
    )
    assert st1 == "unchanged"
    assert meta1 is not None and meta1["verdict"] == "rejected" and meta1["raw_verdict"] == ""

    # (2) BudgetExceededError calls handle_budget_block (pauses goal for budget instead of livelocking)
    store_low = KapiStore(tmp_path / "v3_r2_low.db")
    goal_low = store_low.create_goal(
        title="Low budget",
        objective="Check",
        repo_root=repo,
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["oracle.py"]),
        total_budget_usd=1.0,
        daily_budget_usd=1.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
    )
    gid_low = goal_low["goal_id"]
    t_low = store_low.add_task(gid_low, subject="T1", description="d")
    att_low = store_low.reserve_attempt(
        goal_id=gid_low,
        task_id=t_low["task_id"],
        provider="claude",
        model="claude-sonnet-4-6",
        estimated_max_usd=0.48,
        base_commit=pre_ref_sha,
        generator_vendor="anthropic",
    )
    store_low.record_attempt_committed(
        attempt_id=att_low["attempt_id"],
        lease_token=att_low["lease_token"],
        candidate_commit=ref_sha,
        artifact_hash="h-low-1",
        actual_usd=0.05,
        usage_source="reported",
    )
    vtoken_low = store_low.claim_attempt_for_verification(att_low["attempt_id"], verify_lease_sec=120.0)
    assert vtoken_low is not None
    st2, _, _ = _daemon._maybe_adjudicate_test_tampering(
        store=store_low,
        goal=store_low.get_goal(gid_low),
        task=t_low,
        attempt=store_low.get_attempt(att_low["attempt_id"]),
        verify_token=vtoken_low,
        repo_root=repo,
        base_commit=pre_ref_sha,
        candidate_commit=ref_sha,
        receipt=tampered_receipt,
        oracle_fn=lambda **kw: (_ for _ in ()).throw(AssertionError("must not rerun oracle")),
        profiles=_profiles(),
    )
    assert st2 == "defer"
    assert store_low.get_goal(gid_low)["phase"] in ("paused_budget", "needs_human", "daily_wait")

    # (3) Stale verify_token after settlement returns defer BEFORE writing evidence or running Oracle
    def _steal_lease_then_approve(**kw):
        store.release_verification_lease(att["attempt_id"], vtoken)
        return _ro_review.ReadonlyReviewResult(
            verdict="approve",
            raw_verdict="approve",
            summary="ok",
            verifier_profile="codex",
            verifier_vendor="openai",
        )

    monkeypatch.setattr(_ro_review, "adjudicate_test_tampering", _steal_lease_then_approve)
    ev_before = len(store.list_evidence(gid))
    st3, _, _ = _daemon._maybe_adjudicate_test_tampering(
        store=store,
        goal=store.get_goal(gid),
        task=t,
        attempt=store.get_attempt(att["attempt_id"]),
        verify_token=vtoken,
        repo_root=repo,
        base_commit=pre_ref_sha,
        candidate_commit=ref_sha,
        receipt=tampered_receipt,
        oracle_fn=lambda **kw: (_ for _ in ()).throw(AssertionError("stale verifier must not rerun oracle")),
        profiles=_profiles(),
    )
    assert st3 == "defer"
    assert len(store.list_evidence(gid)) == ev_before
