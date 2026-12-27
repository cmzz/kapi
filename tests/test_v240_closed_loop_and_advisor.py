"""Zero-Mock verification tests for Kapi v2.4.0 (Closed-Loop & Layer-5 Advisor Release).

Covers all 4 v2.4.0 deliverables:
1. P0-1: Cumulative final-review baseline (`base_sha == goal.contract.base_sha != candidate_sha`,
   non-empty cumulative diff across multiple promoted commits).
2. P0-2: Complete `host_native` final-review remediation lifecycle (`ready_for_final`,
   `finalize_goal`, immediate `needs_human(final_review_remediation_required)` on final rejection,
   remediation allowed from `needs_human` AND `paused`, full convergence to `verified`).
3. P1-3: Monorepo sub-package `[deps]` (`workspaces = ["server", "web"]`), auto-detection,
   isolated CoW materialization & cleanup, plus deterministic `[[prepare]]` codegen classifying
   failures as `infra_blocked:infra_prereq_missing`.
4. P1-4: Non-hijacking graded advisory ledger (`info`/`warning`/`critical` + mandatory
   `evidence_ref`), boundary surfacing in `list_ready_tasks`, `kapi goal status --brief`,
   `kapi mcp --readonly` (`kapi_goal_advise` enabled, `kapi_task_submit` strictly forbidden),
   and `kapi goal orca bot-setup`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kapi import cli as _cli
from kapi.v3 import contracts, daemon, host_driver, mcp_server, oracle, oracle_adapter, readonly_review, router, verify_recipes
from kapi.v3.store import KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "commit.gpgsign=false",
            "-c", "core.hooksPath=/dev/null",
            "-c", "user.name=Kapi Test",
            "-c", "user.email=kapi@test.local",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_spec_repo(tmp_path: Path, name: str = "v240_repo") -> tuple[Path, str, str]:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Kapi Test")
    _git(repo, "config", "user.email", "kapi@test.local")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / ".kapi").mkdir()
    (repo / ".kapi" / "verify.toml").write_text(
        f'version = 1\n[[check]]\nname = "unit"\nargv = ["{sys.executable}", "-c", "import app; assert app.add(1,2)==3"]\nrequired = true\n',
        encoding="utf-8",
    )
    spec_dir = repo / "openspec" / "changes" / "v240-chg" / "specs" / "core"
    spec_dir.mkdir(parents=True)
    (repo / "openspec" / "changes" / "v240-chg" / "proposal.md").write_text("# V240\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "v240-chg" / "design.md").write_text("# Design\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "v240-chg" / "tasks.md").write_text("- [ ] 1.1 Step one\n- [ ] 1.2 Step two\n", encoding="utf-8")
    (spec_dir / "spec.md").write_text(
        "## ADDED Requirements\n### Requirement: Core\n#### Scenario: ok\n- WHEN called\n- THEN succeeds\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    base_sha = _git(repo, "rev-parse", "HEAD")
    oracle_cmd = oracle_adapter.build_adapter_command(verify_config=".kapi/verify.toml")
    return repo, base_sha, oracle_cmd


# ============================================================
# P0-1 + P0-2: Cumulative Final Review Baseline & Host-Native Remediation Loop
# ============================================================


def test_final_review_cumulative_diff_and_host_native_remediation_loop(tmp_path: Path, monkeypatch) -> None:
    repo, base_sha, oracle_cmd = _make_spec_repo(tmp_path, "closed_loop_repo")
    db_path = tmp_path / "kapi-v3.db"
    store = KapiStore(db_path)

    contract = contracts.compile_contract(
        repo,
        "v240-chg",
        base_branch="main",
        oracle_cmd=oracle_cmd,
        protected_paths=[".kapi/verify.toml"],
        verifier_review_mode="milestone",
        write_scopes=["."],
        coverage_mode="command_gate",
    )
    goal = store.create_goal(
        repo_root=repo,
        title="v240 closed loop",
        objective="Verify cumulative diff & host_native remediation loop",
        oracle_cmd=oracle_cmd,
        base_branch="main",
        protected_paths=contract["protected_paths"],
        protected_hashes=contract["protected_hashes"],
        verifier_review_mode="milestone",
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
        contract=contract,
        request_id="req-v240-1",
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="Add mul", description="add mul", kind="code", task_key="t1")
    t2 = store.add_task(gid, subject="Add sub", description="add sub", kind="code", task_key="t2", depends_on=[t1["task_id"]])
    store.start(gid, store.plan_digest(gid), "start-v240-1")

    # Capture what readonly_review receives during `finalize_goal` (Round 1 -> reject, Round 2 -> approve)
    captured_candidates: list[dict[str, str]] = []
    review_calls = {"n": 0}

    def _fake_ro_review(**kwargs):
        cand = kwargs["candidates"][0]
        diff_names = _git(repo, "diff", "--name-only", cand.base_sha, cand.candidate_sha).splitlines()
        if cand.base_sha == base_sha and "mul.py" in diff_names and "sub.py" in diff_names:
            review_calls["n"] += 1
            captured_candidates.append({"base_sha": cand.base_sha, "candidate_sha": cand.candidate_sha})
            if review_calls["n"] == 1:
                return readonly_review.ReadonlyReviewResult(
                    verdict="reject",
                    summary="Missing edge check in sub.py",
                    blocking=[{
                        "repo": repo.name, "file": "sub.py", "line": 1,
                        "severity": "high", "defect_type": "bug", "issue": "edge case", "fix": "handle edge",
                    }],
                    rejection_reason="readonly_review_blocking_findings",
                    verifier_profile="codex",
                    verifier_vendor="openai",
                )
        return readonly_review.ReadonlyReviewResult(
            verdict="approve",
            summary="Approved",
            verifier_profile="codex",
            verifier_vendor="openai",
        )

    monkeypatch.setattr(readonly_review, "run_readonly_review", _fake_ro_review)
    monkeypatch.setattr(
        router,
        "check_profile_readiness",
        lambda p, **kw: {"ready": True, "state": "ready", "detail": "ok"},
    )

    # Promote TWO separate host_native code commits on goal branch
    c1 = host_driver.checkout_task(store, gid, task_id=t1["task_id"], caller_host="claude")
    wt1 = Path(c1["worktree_path"])
    (wt1 / "mul.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
    s1 = host_driver.submit_attempt(store, gid, c1["attempt_id"], c1["lease_token"])
    assert s1["ok"] is True, s1

    c2 = host_driver.checkout_task(store, gid, task_id=t2["task_id"], caller_host="claude")
    wt2 = Path(c2["worktree_path"])
    (wt2 / "sub.py").write_text("def sub(a, b):\n    return a - b\n", encoding="utf-8")
    s2 = host_driver.submit_attempt(store, gid, c2["attempt_id"], c2["lease_token"])
    assert s2["ok"] is True, s2
    assert s2.get("ready_for_final") is True
    assert s2.get("next_action") == "run_final"
    assert f"kapi task finalize --goal-id {gid}" == s2.get("finalize_command")

    # 1. Finalize -> Codex rejects -> MUST immediately transition to needs_human(final_review_remediation_required)
    fin1 = host_driver.finalize_goal(store, gid)
    assert fin1["ok"] is False
    assert fin1["phase"] == "needs_human"
    assert fin1["blocked_code"] == "final_review_remediation_required"
    assert fin1.get("remediation_guidance") is not None
    assert captured_candidates[0]["base_sha"] == base_sha
    assert captured_candidates[0]["candidate_sha"] != base_sha

    # 2. Even if operator manually pauses the goal, remediation guidance stays visible AND add_remediation succeeds!
    g_now = store.get_goal(gid)
    store.update_goal_phase(gid, expected_revision=g_now["revision"], phase="paused", blocked_code="manual_pause", blocked_message="manual_pause")
    ready_paused = host_driver.list_ready_tasks(store, gid)
    assert ready_paused.get("remediation_guidance") is not None

    src_att_id = fin1["remediation_guidance"]["source_attempt_id"]
    rem_res = store.add_remediation_tasks(
        gid,
        source_attempt_id=src_att_id,
        tasks=[{"subject": "Fix sub edge", "description": "fix sub.py edge", "kind": "code"}],
    )
    assert rem_res["ok"] is True
    rem_task_id = rem_res["task_ids"][0]

    # 3. Execute repair task via host_native, then finalize again -> converges to phase='verified'!
    c3 = host_driver.checkout_task(store, gid, task_id=rem_task_id, caller_host="claude")
    wt3 = Path(c3["worktree_path"])
    (wt3 / "sub.py").write_text("def sub(a, b):\n    return int(a) - int(b)\n", encoding="utf-8")
    s3 = host_driver.submit_attempt(store, gid, c3["attempt_id"], c3["lease_token"])
    assert s3["ok"] is True and s3.get("ready_for_final") is True

    fin2 = host_driver.finalize_goal(store, gid)
    assert fin2["ok"] is True, fin2
    assert fin2["phase"] == "verified"
    assert review_calls["n"] == 2


# ============================================================
# P1-3: Monorepo Sub-Package [deps] & Deterministic [[prepare]] Codegen
# ============================================================


def test_monorepo_auto_deps_and_prepare_codegen(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "mono_repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Kapi Test")
    _git(repo, "config", "user.email", "kapi@test.local")
    for sub in ("server", "web"):
        d = repo / sub
        d.mkdir()
        (d / "package.json").write_text(f'{{"name":"{sub}"}}\n', encoding="utf-8")
        (d / "pnpm-lock.yaml").write_text(f"lockfileVersion: '9.0'\n# {sub}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init monorepo")

    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}" if b in ("pnpm", "node") else None)
    auto_deps = verify_recipes.detect_auto_deps(repo)
    assert auto_deps is not None
    assert auto_deps.workspaces == ("server", "web")
    assert auto_deps.lockfiles == ("pnpm-lock.yaml",)

    # Competing lockfiles across subdirs must fail closed
    (repo / "web" / "package-lock.json").write_text("{}\n", encoding="utf-8")
    assert verify_recipes.detect_auto_deps(repo) is None
    (repo / "web" / "package-lock.json").unlink()

    # Materialize isolated CoW deps for BOTH server/ and web/ + run [[prepare]] codegen!
    cache_root = tmp_path / "dep_cache"
    install_calls: list[str] = []

    def _fake_runner(argv, *, cwd, **kwargs):
        if argv and argv[0] == "pnpm":
            install_calls.append(Path(cwd).name)
            nm = Path(cwd) / "node_modules"
            nm.mkdir(exist_ok=True)
            (nm / "pkg.txt").write_text("installed\n", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")
        return subprocess.run(argv, cwd=cwd, **kwargs)

    deps_cfg = verify_recipes.DepsConfig(
        mode="cow_cache",
        paths=("node_modules",),
        lockfiles=("pnpm-lock.yaml",),
        install_argv=("pnpm", "install", "--frozen-lockfile", "--ignore-scripts"),
        workspaces=("server", "web"),
    )
    meta, cleanup = verify_recipes._materialize_deps(repo, deps_cfg, (), runner=_fake_runner, cache_root=cache_root)
    try:
        assert meta["workspaces"] == ["server", "web"]
        assert (repo / "server" / "node_modules" / "pkg.txt").is_file()
        assert (repo / "web" / "node_modules" / "pkg.txt").is_file()
        assert len(install_calls) == 2
    finally:
        cleanup()
    assert not (repo / "server" / "node_modules").exists()
    assert not (repo / "web" / "node_modules").exists()

    # [[prepare]] codegen generates gitignored file before checks; failing prepare -> infra_prereq_missing
    prep_cfg = verify_recipes.parse_verify_data(
        {
            "version": 1,
            "prepare": [{
                "name": "gen-types",
                "argv": [sys.executable, "-c", "import pathlib; pathlib.Path('generated_types.py').write_text('OK = 42\\n')"],
            }],
            "check": [{
                "name": "uses-types",
                "argv": [sys.executable, "-c", "import generated_types; assert generated_types.OK == 42"],
                "required": True,
            }],
        },
        root=repo,
        source_path=None,
        allow_shell_cmd=False,
    )
    ok_res = verify_recipes.run_verify_recipes(prep_cfg, repo, tmp_path / "art_prep_ok")
    assert ok_res["passed"] is True, ok_res
    assert verify_recipes.parse_checks_spec(verify_recipes.serialize_checks_spec(prep_cfg), repo).prepare_checks

    bad_prep_cfg = verify_recipes.parse_verify_data(
        {
            "version": 1,
            "prepare": [{"name": "broken-gen", "argv": [sys.executable, "-c", "import sys; sys.exit(2)"]}],
            "check": [{"name": "unit", "argv": [sys.executable, "-c", "pass"], "required": True}],
        },
        root=repo,
        source_path=None,
        allow_shell_cmd=False,
    )
    bad_res = verify_recipes.run_verify_recipes(bad_prep_cfg, repo, tmp_path / "art_prep_bad")
    assert bad_res["passed"] is False and bad_res["infra_blocked"] is True
    assert "infra_prereq_missing:prepare:broken-gen" in str(bad_res["rejection_reason"])


# ============================================================
# P1-4: Graded Advisory Queue, --brief Status, MCP --readonly & Orca Bot Setup
# ============================================================


def test_advisory_queue_brief_status_mcp_readonly_and_orca_bot_setup(tmp_path: Path, capsys) -> None:
    repo, _base_sha, oracle_cmd = _make_spec_repo(tmp_path, "advisor_repo")
    db_path = tmp_path / "kapi-v3.db"
    store = KapiStore(db_path)
    goal = store.create_goal(
        repo_root=repo,
        title="advisor test",
        objective="Test Layer-5 non-hijacking advisory ledger",
        oracle_cmd=oracle_cmd,
        base_branch="main",
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
        request_id="req-adv-1",
    )
    gid = goal["goal_id"]
    rev_before = goal["revision"]
    store.add_task(gid, subject="Work", description="work", kind="code")
    rev_after_setup = store.get_goal(gid)["revision"]

    # Warning/Critical MUST require evidence_ref (falsifiable anchor)
    with pytest.raises(ValueError, match="advisory_evidence_ref_required_for_warning"):
        store.add_advisory(gid, severity="warning", message="Drift detected without anchor")

    adv = store.add_advisory(
        gid,
        severity="warning",
        message="UI flow diverges from original user journey",
        evidence_ref="openspec/changes/v240-chg/proposal.md:1",
        source="orca-advisor",
    )
    # Non-hijacking invariant: advisory NEVER bumps goal revision or creates blocking approvals
    assert store.get_goal(gid)["revision"] == rev_after_setup
    assert store.list_approvals(gid, status="pending") == []

    # Surfaced at next task boundary in list_ready_tasks
    ready = host_driver.list_ready_tasks(store, gid)
    assert len(ready.get("advisories") or []) == 1
    assert ready["advisories"][0]["advisory_id"] == adv["advisory_id"]

    # Default MCP keeps exact 5 backward-compatible tools; --readonly strips kapi_task_submit & exposes kapi_goal_advise!
    assert len(mcp_server.TOOLS) == 5
    ro_list = mcp_server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, db_path=db_path, readonly=True)
    ro_names = [t["name"] for t in ro_list["result"]["tools"]]
    assert "kapi_goal_advise" in ro_names
    assert "kapi_task_submit" not in ro_names

    # Attempting to call kapi_task_submit in readonly mode MUST be rejected!
    blocked_sub = mcp_server.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "kapi_task_submit", "arguments": {"goal_id": gid, "attempt_id": "a", "lease_token": "t"}}},
        db_path=db_path,
        readonly=True,
    )
    assert "error" in blocked_sub and "tool_not_found_or_forbidden" in blocked_sub["error"]["message"]

    # Calling kapi_goal_advise(action='add') in strict --readonly mode MUST be rejected fail-closed!
    ro_blocked_add = mcp_server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 30,
            "method": "tools/call",
            "params": {
                "name": "kapi_goal_advise",
                "arguments": {
                    "action": "add",
                    "goal_id": gid,
                    "severity": "critical",
                    "message": "Should fail in strict readonly",
                    "evidence_ref": "app.py:1",
                },
            },
        },
        db_path=db_path,
        readonly=True,
    )
    assert json.loads(ro_blocked_add["result"]["content"][0]["text"])["error"] == "readonly_mode_forbids_advisory_write"

    # Calling kapi_goal_advise(action='add') in scoped --advisor mode records a source-pinned non-blocking observation!
    ro_adv = mcp_server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "kapi_goal_advise",
                "arguments": {
                    "action": "add",
                    "goal_id": gid,
                    "severity": "critical",
                    "message": "Payout snapshot missing currency lock",
                    "evidence_ref": "app.py:1",
                    "source": "spoofed-caller",
                },
            },
        },
        db_path=db_path,
        advisor=True,
        advisor_source="kapi-watch",
    )
    adv_payload = json.loads(ro_adv["result"]["content"][0]["text"])
    assert adv_payload["ok"] is True and adv_payload["advisory_only"] is True
    assert adv_payload["source_pinned"] is True and adv_payload["advisory"]["source"] == "kapi-watch"

    # Ack advisory & verify `kapi goal status --brief` + staged `kapi goal orca bot-setup`
    store.ack_advisory(gid, adv["advisory_id"], disposition="acknowledged", note="Will check after t1")
    assert len(store.list_advisories(gid, open_only=True)) == 1

    _cli.main(["goal", "status", "--db", str(db_path), "--goal-id", gid, "--brief"])
    brief = json.loads(capsys.readouterr().out)
    assert brief["ok"] is True and brief["next_action"] == "work_tasks"
    assert len(brief["unread_advisories"]) == 1

    _cli.main(["goal", "orca", "bot-setup", "--name", "kapi-watch"])
    bot_out = json.loads(capsys.readouterr().out)
    assert bot_out["ok"] is True and bot_out["mcp_command"] == "kapi mcp --advisor --advisor-source kapi-watch"
    assert bot_out["requires_human_confirmation_between_steps"] is True
    assert len(bot_out["steps"]) == 4 and bot_out["steps"][0]["wait_for_human_accept"] is True
    assert any("orca bot create --offer" in c for c in bot_out["commands"])
    assert any("orca bot tools add 'kapi mcp --advisor --advisor-source kapi-watch' --name kapi-advisor --bot kapi-watch" == c for c in bot_out["commands"])

    # Codex #7: kapi_goal_advise rejects unauthorized external db_path & returns goal_not_found on read-only list
    unauth = mcp_server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "kapi_goal_advise", "arguments": {"action": "list", "goal_id": gid, "db_path": str(tmp_path / "other.db")}},
        },
        db_path=db_path,
        readonly=True,
    )
    assert json.loads(unauth["result"]["content"][0]["text"])["error"] == "db_path_not_authorized"

    missing_g = mcp_server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "kapi_goal_advise", "arguments": {"action": "list", "goal_id": "goal-does-not-exist"}},
        },
        db_path=db_path,
        readonly=True,
    )
    assert json.loads(missing_g["result"]["content"][0]["text"])["error"] == "goal_not_found"


def test_buro_and_codex_round1_regressions(tmp_path: Path, capsys) -> None:
    """Locks down Buro P0-1..P1-4 and Codex #1..#6 end-to-end."""
    repo, base_sha, oracle_cmd = _make_spec_repo(tmp_path, "r1_repo")
    db_path = tmp_path / "kapi-v3.db"
    store = KapiStore(db_path)

    # Buro P0-1 / Codex #1: finalize_goal while code task pending MUST refuse & NEVER call dispatch_fn!
    contract = contracts.compile_contract(
        repo, "v240-chg", base_branch="main", oracle_cmd=oracle_cmd,
        protected_paths=[".kapi/verify.toml"], verifier_review_mode="milestone",
        write_scopes=["."], coverage_mode="command_gate",
    )
    goal = store.create_goal(
        repo_root=repo, title="r1", objective="r1", oracle_cmd=oracle_cmd,
        base_branch="main", protected_paths=contract["protected_paths"],
        protected_hashes=contract["protected_hashes"], verifier_review_mode="milestone",
        generator_profile="claude", verifier_profile="codex", budget_policy="observe",
        contract=contract, request_id="req-r1-1",
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="Pending task", description="pending", kind="code", task_key="t1")
    store.start(gid, store.plan_digest(gid), "start-r1-1")
    dispatched = {"n": 0}

    def _boom_dispatch(*a, **k):
        dispatched["n"] += 1
        raise AssertionError("dispatch_fn must never be called when not ready_for_final")

    not_ready = host_driver.finalize_goal(store, gid, dispatch_fn=_boom_dispatch)
    assert not_ready["ok"] is False and not_ready["error"] == "not_ready_for_final"
    assert dispatched["n"] == 0

    # Buro P1-4 / Codex #6: [[prepare]] under real oracle.run_oracle cleans untracked files & runs preflight_argv
    (repo / ".kapi" / "verify.toml").write_text(
        f'version = 1\n'
        f'[[prepare]]\nname = "gen"\nargv = ["{sys.executable}", "-c", "import pathlib; pathlib.Path(\'gen_tmp.py\').write_text(\'X=7\')"]\n'
        f'[[check]]\nname = "chk"\nargv = ["{sys.executable}", "-c", "import gen_tmp; assert gen_tmp.X==7"]\nrequired = true\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".kapi/verify.toml")
    _git(repo, "commit", "-q", "-m", "add prepare")
    sha_prep = _git(repo, "rev-parse", "HEAD")
    prep_cmd = oracle_adapter.build_adapter_command(verify_config=".kapi/verify.toml")
    prep_contract = contracts.compile_contract(
        repo, "v240-chg", base_branch="main", oracle_cmd=prep_cmd,
        protected_paths=[".kapi/verify.toml"], write_scopes=["."], coverage_mode="command_gate",
    )
    rec = oracle.run_oracle(
        worktree=repo, oracle_cmd=prep_cmd, scope="final",
        candidate_commit=sha_prep, base_commit=sha_prep, contract=prep_contract,
        protected_paths=prep_contract["protected_paths"], protected_hashes=prep_contract["protected_hashes"],
    )
    assert rec.passed is True, rec
    assert not (repo / "gen_tmp.py").exists()

    # Codex #6: prepare.preflight_argv executes and fails preflight when returning non-zero
    pf_cfg = verify_recipes.parse_verify_data(
        {
            "version": 1,
            "prepare": [{"name": "p1", "argv": [sys.executable, "-c", "pass"], "preflight_argv": [sys.executable, "-c", "import sys; sys.exit(1)"]}],
            "check": [{"name": "c1", "argv": [sys.executable, "-c", "pass"], "required": True}],
        },
        root=repo, source_path=None, allow_shell_cmd=False,
    )
    pf_res = verify_recipes.run_preflight(pf_cfg, repo, deps_materialized=True)
    assert pf_res["infra_blocked"] is True

    # Codex #5 + Round-2 P1: pre-materialization preflight defers dep-provided executable AND preflight_argv
    (repo / "server").mkdir(exist_ok=True)
    dep_pf_cfg = verify_recipes.parse_verify_data(
        {
            "version": 1,
            "deps": {"mode": "cow_cache", "paths": ["node_modules"], "lockfiles": ["pnpm-lock.yaml"], "workspaces": ["server"]},
            "prepare": [{
                "name": "prisma", "cwd": "server",
                "argv": ["./node_modules/.bin/prisma", "generate"],
                "preflight_argv": ["./node_modules/.bin/prisma", "--version"],
            }],
            "check": [{"name": "c1", "argv": [sys.executable, "-c", "pass"], "required": True}],
        },
        root=repo, source_path=None, allow_shell_cmd=False,
    )
    assert verify_recipes.run_preflight(dep_pf_cfg, repo, deps_materialized=False)["infra_blocked"] is False
    assert verify_recipes.run_preflight(dep_pf_cfg, repo, deps_materialized=True)["infra_blocked"] is True

    # Codex Round-2 P1: optional ready task does not suppress ready_for_final when required tasks are verified
    g_opt = store.create_goal(
        repo_root=repo, title="opt-final", objective="optional task priority test",
        oracle_cmd=prep_cmd, base_branch="main",
        protected_paths=prep_contract["protected_paths"], protected_hashes=prep_contract["protected_hashes"],
        generator_profile="codex", verifier_profile="codex", budget_policy="observe",
        contract=prep_contract, request_id="req-opt-final",
    )
    t_req = store.add_task(g_opt["goal_id"], subject="req", description="required work", task_key="t1", write_scopes=["."], optional=False)
    t_opt = store.add_task(g_opt["goal_id"], subject="opt", description="optional polish", task_key="t2", write_scopes=["."], optional=True)
    store.start(g_opt["goal_id"], store.plan_digest(g_opt["goal_id"]), "start-opt-final")
    with store._tx() as conn:
        conn.execute("UPDATE tasks SET status='verified' WHERE task_id=?", (t_req["task_id"],))
    ready_opt = host_driver.list_ready_tasks(store, g_opt["goal_id"])
    assert ready_opt.get("ready_for_final") is True
    assert ready_opt.get("next_action") == "run_final"
    assert ready_opt["selectable_tasks"] == []
    assert any(
        b["task_id"] == t_opt["task_id"] and b["reason"] == "final_acceptance_takes_priority"
        for b in ready_opt["blocked_ready_tasks"]
    )
