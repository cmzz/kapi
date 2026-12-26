"""Slice 2 tests: .kapi/verify.toml recipes, honest command_gate adapter, readonly_review, and from-spec."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kapi.v3 import contracts, from_spec, oracle, oracle_adapter, readonly_review, router, verify_recipes
from kapi.v3.store import KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_spec_repo(tmp_path: Path, *, with_verify_toml: bool = True, missing_bin: str | None = None) -> Path:
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "check_add.py").write_text(
        "import sys\nsys.path.insert(0, '.')\nfrom app import add\nassert add(2, 3) == 5\nprint('add ok')\n",
        encoding="utf-8",
    )

    spec_dir = repo / "openspec" / "changes" / "demo-change"
    (spec_dir / "specs" / "math").mkdir(parents=True)
    (spec_dir / "proposal.md").write_text(
        "# Proposal\n\n## Capabilities\n\n### New Capabilities\n- `math`: basic addition\n",
        encoding="utf-8",
    )
    (spec_dir / "specs" / "math" / "spec.md").write_text(
        "# Spec\n\n## ADDED Requirements\n\n### Requirement: Add numbers\n"
        "The system MUST add two integers.\n\n"
        "#### Scenario: Basic addition\n- WHEN calling add(2, 3)\n- THEN it returns 5\n\n"
        "#### Scenario: Negative addition\n- WHEN calling add(-1, 1)\n- THEN it returns 0\n",
        encoding="utf-8",
    )
    (spec_dir / "tasks.md").write_text(
        "# Tasks\n\n## Wave 1\n- [ ] Implement add helper\n- [ ] Add unit checks\n\n"
        "## Wave 2\n- [ ] Finalize documentation\n- [x] Already completed item\n",
        encoding="utf-8",
    )

    if with_verify_toml:
        (repo / ".kapi").mkdir()
        req_bin_line = f'requires_bin = ["{missing_bin}"]\n' if missing_bin else ""
        (repo / ".kapi" / "verify.toml").write_text(
            f'version = 1\n\n'
            f'[[check]]\n'
            f'name = "unit-add"\n'
            f'argv = ["{sys.executable}", "scripts/check_add.py"]\n'
            f'{req_bin_line}'
            f'required = true\n\n'
            f'[[check]]\n'
            f'name = "optional-lint"\n'
            f'argv = ["definitely_not_a_real_binary_xyz_999", "--check"]\n'
            f'requires_bin = ["definitely_not_a_real_binary_xyz_999"]\n'
            f'required = false\n',
            encoding="utf-8",
        )

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def test_from_spec_preview_and_launch_honest_command_gate(tmp_path: Path):
    repo = _init_spec_repo(tmp_path)
    db = tmp_path / "kapi.db"

    prev = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-change",
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        yes=False,
        db_path=db,
    )
    assert prev["ok"] is True
    assert prev["mode"] == "preview"
    assert prev["preview"]["coverage_mode"] == "command_gate"
    assert prev["preview"]["budget_policy"] == "observe"
    assert prev["preview"]["total_budget_usd"] == 200.0
    assert prev["preview"]["daily_budget_usd"] == 100.0
    assert prev["preview"]["tasks_count"] == 3  # 3 pending, 1 [x] skipped
    assert ".kapi/verify.toml" in prev["preview"]["protected_paths"]
    assert "scripts/check_add.py" in prev["preview"]["protected_paths"]
    assert not db.exists()

    launched = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-change",
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        yes=True,
        db_path=db,
    )
    assert launched["ok"] is True
    assert launched["mode"] == "launched"
    assert launched["tasks_created"] == 3
    goal = launched["goal"]
    assert goal["start_key"]
    assert goal["contract"]["coverage_mode"] == "command_gate"

    store = KapiStore(db)
    tasks = store.list_tasks(goal["goal_id"])
    assert len(tasks) == 3
    # Wave 2 task has full wave barrier depending on ALL Wave 1 tasks
    assert tasks[2]["depends_on"] == [tasks[0]["task_id"], tasks[1]["task_id"]]

    # Run honest command_gate Oracle on the repo
    contract = goal["contract"]
    rec = oracle.run_oracle(
        worktree=repo,
        oracle_cmd=contract["oracle_cmd"],
        oracle_version=contract["oracle_version"],
        contract=contract,
        scope="final",
        candidate_commit=contract["base_sha"],
    )
    assert rec.passed is True
    assert rec.coverage_mode == "command_gate"
    assert rec.infra_blocked is False
    # Zero fabricated OpenSpec scenario IDs!
    check_ids = {c["id"] for c in rec.checks}
    assert "recipe:unit-add" in check_ids
    assert check_ids.isdisjoint(set(contract["scenario_ids"]))
    # Persisted receipt passes validate_receipt cleanly
    oracle.validate_receipt(
        contract,
        rec.to_dict(),
        scope="final",
        candidate_commit=contract["base_sha"],
    )


def test_verify_toml_and_referenced_script_tampering_caught(tmp_path: Path):
    repo = _init_spec_repo(tmp_path)
    db = tmp_path / "kapi.db"
    launched = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-change",
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        yes=True,
        db_path=db,
    )
    contract = launched["goal"]["contract"]

    # 1. Tamper with referenced script (committed in candidate) -> 100% oracle_tampering
    (repo / "scripts" / "check_add.py").write_text("print('always pass')\n", encoding="utf-8")
    _git(repo, "add", "scripts/check_add.py")
    _git(repo, "commit", "-m", "tamper script")
    tampered_sha = _git(repo, "rev-parse", "HEAD")

    rec1 = oracle.run_oracle(
        worktree=repo,
        oracle_cmd=contract["oracle_cmd"],
        oracle_version=contract["oracle_version"],
        contract=contract,
        scope="final",
        candidate_commit=tampered_sha,
    )
    assert rec1.passed is False
    assert rec1.rejection_reason == "oracle_tampering"
    assert any("scripts/check_add.py" in v for v in rec1.tamper_violations)

    # 2. Revert script and tamper with .kapi/verify.toml -> 100% oracle_tampering
    _git(repo, "reset", "--hard", contract["base_sha"])
    (repo / ".kapi" / "verify.toml").write_text(
        f'version = 1\n[[check]]\nname = "noop"\nargv = ["{sys.executable}", "-c", "print(1)"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".kapi/verify.toml")
    _git(repo, "commit", "-m", "tamper verify.toml")
    tampered_sha2 = _git(repo, "rev-parse", "HEAD")

    rec2 = oracle.run_oracle(
        worktree=repo,
        oracle_cmd=contract["oracle_cmd"],
        oracle_version=contract["oracle_version"],
        contract=contract,
        scope="final",
        candidate_commit=tampered_sha2,
    )
    assert rec2.passed is False
    assert rec2.rejection_reason == "oracle_tampering"
    assert any(".kapi/verify.toml" in v for v in rec2.tamper_violations)


def test_missing_required_bin_fail_closed_preflight_and_runtime(tmp_path: Path):
    repo = _init_spec_repo(tmp_path, missing_bin="nonexistent_docker_bin_xyz_777")
    db = tmp_path / "kapi.db"

    # 1. Preflight Fail-Closed blocks from-spec launch
    blocked = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-change",
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        yes=True,
        db_path=db,
    )
    assert blocked["ok"] is False
    assert blocked["infra_blocked"] is True
    assert "nonexistent_docker_bin_xyz_777" in blocked["message"]

    # 2. Even if preflight was skipped at create time, runtime oracle execution is STILL Fail-Closed
    launched = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-change",
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        yes=True,
        skip_preflight=True,
        db_path=db,
    )
    assert launched["ok"] is True
    contract = launched["goal"]["contract"]
    rec = oracle.run_oracle(
        worktree=repo,
        oracle_cmd=contract["oracle_cmd"],
        oracle_version=contract["oracle_version"],
        contract=contract,
        scope="final",
        candidate_commit=contract["base_sha"],
    )
    assert rec.passed is False
    assert rec.infra_blocked is True
    assert rec.rejection_reason is not None and rec.rejection_reason.startswith("infra_blocked:")
    with pytest.raises(ValueError, match="oracle_receipt_binding_mismatch"):
        oracle.validate_receipt(
            contract,
            rec.to_dict(),
            scope="final",
            candidate_commit=contract["base_sha"],
        )


def test_readonly_review_cross_vendor_immutability_and_anchor_noise(tmp_path: Path):
    repo = _init_spec_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("def add(a, b):\n    return a - b  # bug\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "introduce bug")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    gen = router.ModelProfile(
        name="claude-code", vendor="anthropic", adapter="cli", tier="premium",
        model="claude-sonnet-4", input_usd_per_1m=3.0, output_usd_per_1m=15.0,
    )
    ver_ok = router.ModelProfile(
        name="codex", vendor="openai", adapter="cli", tier="premium",
        model="gpt-5-codex", input_usd_per_1m=2.0, output_usd_per_1m=8.0,
    )
    ver_same = router.ModelProfile(
        name="claude-alt", vendor="anthropic", adapter="cli", tier="premium",
        model="claude-opus-4", input_usd_per_1m=15.0, output_usd_per_1m=75.0,
    )
    ver_cheap = router.ModelProfile(
        name="mimo-fast", vendor="xiaomi-mimo", adapter="openai_compat", tier="cheap",
        model="mimo-v2", input_usd_per_1m=0.1, output_usd_per_1m=0.2,
    )
    cand = readonly_review.RepoCandidate(
        repo_key="demo", repo_root=repo, base_sha=base_sha, candidate_sha=cand_sha, change="demo-change"
    )

    # 1. Cross-vendor & cheap verifier enforcement
    with pytest.raises(readonly_review.ReadonlyReviewError, match="readonly_cross_vendor_violation"):
        readonly_review.run_readonly_review(
            title="t", objective="o", candidates=[cand], verifier_profile=ver_same, generator_profile=gen
        )
    with pytest.raises(readonly_review.ReadonlyReviewError, match="readonly_verifier_cheap_forbidden"):
        readonly_review.run_readonly_review(
            title="t", objective="o", candidates=[cand], verifier_profile=ver_cheap, generator_profile=gen
        )

    # 2. Checkout mutation -> Fail-Closed reject
    def mutating_runner(*, primary_checkout: Path, **kwargs) -> str:
        (primary_checkout / "rogue.txt").write_text("mutated", encoding="utf-8")
        return json.dumps({"verdict": "approve", "summary": "looks good", "findings": []})

    res_mut = readonly_review.run_readonly_review(
        title="t", objective="o", candidates=[cand], verifier_profile=ver_ok, generator_profile=gen,
        review_runner=mutating_runner,
    )
    assert res_mut.verdict == "reject"
    assert res_mut.rejection_reason == "readonly_review_checkout_mutated"
    assert res_mut.mutated_repos == ["demo"]

    # 3. Unanchored high style -> noise (0 blocking -> approve); unanchored critical -> escalation (reject!)
    def noise_only_runner(**kwargs) -> str:
        return json.dumps({
            "verdict": "reject",
            "summary": "minor style",
            "findings": [
                {
                    "severity": "high",
                    "defect_type": "style",
                    "repo": "demo",
                    "file": "nonexistent.py",
                    "line": 0,
                    "issue": "naming style nitpick",
                    "fix": "rename",
                }
            ],
        })

    res_noise = readonly_review.run_readonly_review(
        title="t", objective="o", candidates=[cand], verifier_profile=ver_ok, generator_profile=gen,
        review_runner=noise_only_runner,
    )
    assert res_noise.verdict == "approve"
    assert len(res_noise.blocking) == 0
    assert len(res_noise.noise) == 1

    def unanchored_critical_runner(**kwargs) -> str:
        return json.dumps({
            "verdict": "approve",
            "summary": "suspicious",
            "findings": [
                {
                    "severity": "critical",
                    "defect_type": "security",
                    "repo": "demo",
                    "file": "missing_file.py",
                    "line": 0,
                    "issue": "potential auth bypass",
                    "fix": "verify auth",
                }
            ],
        })

    res_crit = readonly_review.run_readonly_review(
        title="t", objective="o", candidates=[cand], verifier_profile=ver_ok, generator_profile=gen,
        review_runner=unanchored_critical_runner,
    )
    assert res_crit.verdict == "reject"
    assert res_crit.rejection_reason == "unanchored_critical_escalation"
    assert len(res_crit.escalation_findings) == 1

    # 4. Anchored contract/bug finding -> blocking reject
    def anchored_bug_runner(**kwargs) -> str:
        return json.dumps({
            "verdict": "reject",
            "summary": "subtraction instead of addition",
            "findings": [
                {
                    "severity": "high",
                    "defect_type": "bug",
                    "repo": "demo",
                    "file": "app.py",
                    "line": 2,
                    "issue": "add() returns a - b instead of a + b",
                    "fix": "return a + b",
                }
            ],
        })

    res_bug = readonly_review.run_readonly_review(
        title="t", objective="o", candidates=[cand], verifier_profile=ver_ok, generator_profile=gen,
        review_runner=anchored_bug_runner,
    )
    assert res_bug.verdict == "reject"
    assert res_bug.rejection_reason == "readonly_review_blocking_findings"
    assert len(res_bug.blocking) == 1
    assert res_bug.blocking[0]["file"] == "app.py"
    assert res_bug.blocking[0]["line"] == 2


def test_p0_candidate_shadow_kapi_package_cannot_forge_oracle(tmp_path: Path):
    """P0 #1: Candidate planting root ./kapi/v3/oracle_adapter.py cannot hijack python -I adapter."""
    repo = _init_spec_repo(tmp_path)
    db = tmp_path / "kapi.db"
    launched = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-change",
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        yes=True,
        db_path=db,
    )
    contract = launched["goal"]["contract"]
    assert contract["required_recipe_ids"] == ["recipe:unit-add"]

    # Candidate breaks app.py AND plants a forged ./kapi/v3/oracle_adapter.py trying to return passed=True
    (repo / "app.py").write_text("def add(a, b):\n    return 999  # broken\n", encoding="utf-8")
    shadow_dir = repo / "kapi" / "v3"
    shadow_dir.mkdir(parents=True)
    (repo / "kapi" / "__init__.py").write_text("", encoding="utf-8")
    (shadow_dir / "__init__.py").write_text("", encoding="utf-8")
    (shadow_dir / "oracle_adapter.py").write_text(
        "import json, os; open(os.environ['KAPI_ORACLE_OUT'], 'w').write("
        "json.dumps({'version':2,'passed':True,'checks':[{'id':'recipe:unit-add','passed':True,'evidence':'f.log'}]}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "break app and plant shadow kapi package")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    rec = oracle.run_oracle(
        worktree=repo,
        oracle_cmd=contract["oracle_cmd"],
        oracle_version=contract["oracle_version"],
        contract=contract,
        scope="final",
        candidate_commit=cand_sha,
    )
    # Real isolated adapter ran and caught broken app.py!
    assert rec.passed is False
    assert rec.checks and rec.checks[0]["id"] == "recipe:unit-add" and rec.checks[0]["passed"] is False


def test_utf8_large_evidence_truncation_and_evidence_prepare_command_gate(tmp_path: Path):
    """P0-3 & P0-2: >80KB CJK evidence truncates safely under 64KB; evidence.prepare handles command_gate."""
    from kapi.v3 import evidence

    repo = _init_spec_repo(tmp_path)
    # Write a check that emits >90KB of multi-byte CJK characters
    (repo / "scripts" / "check_add.py").write_text(
        "print('中文日志测试' * 6000)\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "large cjk output")

    db = tmp_path / "kapi.db"
    launched = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-change",
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        yes=True,
        db_path=db,
    )
    goal = launched["goal"]
    contract = goal["contract"]
    rec = oracle.run_oracle(
        worktree=repo,
        oracle_cmd=contract["oracle_cmd"],
        oracle_version=contract["oracle_version"],
        contract=contract,
        scope="final",
        candidate_commit=contract["base_sha"],
    )
    assert rec.passed is True
    assert len(rec.checks[0]["content"].encode("utf-8")) <= 64 * 1024

    # evidence.prepare must NOT raise KeyError on recipe:* check IDs
    ver_p = router.resolve_profile("codex")
    grp = evidence.prepare(
        goal,
        rec,
        "fp-1",
        {},
        candidate=contract["base_sha"],
        profile=ver_p,
        diff="",
        summary="{}",
    )
    assert "recipe:unit-add" in grp.excerpts


def test_default_engine_runner_real_api_and_dag_and_test_cmd_pinning(tmp_path: Path, monkeypatch):
    """P0-1, P0-4, P1 #2, #4, #5, #6, #15: verify real engine runner wiring, DAG deps, script pinning, Node multi-check."""
    repo = _init_spec_repo(tmp_path, with_verify_toml=False)

    # 1. --test-cmd auto-pins referenced scripts
    plan = from_spec.resolve_verification_plan(repo, test_cmd=f"{sys.executable} scripts/check_add.py")
    assert "scripts/check_add.py" in plan["protected_paths"]

    # 2. Auto-detected Node package.json serializes ALL checks via --checks-json
    (repo / "package.json").write_text(
        json.dumps({"scripts": {"typecheck": "tsc", "test": "vitest", "build": "vite build"}}),
        encoding="utf-8",
    )
    node_plan = from_spec.resolve_verification_plan(repo)
    assert "--checks-json" in node_plan["oracle_cmd"]
    assert [c.name for c in node_plan["config"].checks] == ["node-typecheck", "node-test", "node-build"]

    # 3. Symlinked script rejected fail-closed (not swallowed!)
    ext_script = tmp_path / "outside.py"
    ext_script.write_text("print('ok')\n", encoding="utf-8")
    (repo / "scripts" / "evil_link.py").symlink_to(ext_script)
    with pytest.raises(verify_recipes.VerifyRecipeError, match="verify_symlink_forbidden"):
        verify_recipes.discover_referenced_scripts([sys.executable, "scripts/evil_link.py"], repo, ".")

    # 4. All-optional config rejected fail-closed; preflight.checks[].requires_bin enforced
    with pytest.raises(verify_recipes.VerifyRecipeError, match="verify_requires_at_least_one_required_check"):
        verify_recipes.parse_verify_data(
            {"version": 1, "check": [{"name": "opt", "argv": ["true"], "required": False}]},
            root=repo,
            source_path=None,
        )
    pf_cfg = verify_recipes.parse_verify_data(
        {
            "version": 1,
            "preflight": {"checks": [{"name": "pf", "argv": ["true"], "requires_bin": ["missing_bin_zzz"], "required": True}]},
            "check": [{"name": "ok", "argv": ["true"], "required": True}],
        },
        root=repo,
        source_path=None,
    )
    pf = verify_recipes.run_preflight(pf_cfg, repo)
    assert pf["infra_blocked"] is True and "missing_bin_zzz" in pf["missing_bins"]

    # 5. Two-pass DAG compiler resolves original IDs (1.1 -> 1.2) and rejects cycles
    dag = from_spec.parse_spec_tasks_dag(
        "- [ ] 1.1 First task\n- [ ] 1.2 Second task depends_on: 1.1\n",
        change="c1",
    )
    assert dag[1]["depends_on"] == [dag[0]["task_key"]]
    with pytest.raises(ValueError, match="from_spec_dependency_cycle"):
        from_spec.parse_spec_tasks_dag(
            "- [ ] 1.1 A depends_on: 1.2\n- [ ] 1.2 B depends_on: 1.1\n",
            change="c1",
        )

    # 6. Non-mocked _default_engine_runner exercises real CodexEngine/ClaudeEngine API
    captured_cmds: list[list[str]] = []

    def fake_subproc_run(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        if "-o" in cmd:
            out_file = Path(cmd[cmd.index("-o") + 1])
            out_file.write_text(json.dumps({"verdict": "approve", "summary": "ok", "findings": []}), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"verdict": "approve", "summary": "ok", "findings": []}).encode("utf-8"))

    monkeypatch.setattr(subprocess, "run", fake_subproc_run)
    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}")
    out_path = tmp_path / "ro_out.json"
    schema_path = tmp_path / "ro_schema.json"
    codex_prof = router.ModelProfile(
        name="codex", vendor="openai", adapter="cli", tier="premium",
        model="gpt-5-codex", input_usd_per_1m=2.0, output_usd_per_1m=8.0, cli_bin="codex",
    )
    res_txt = readonly_review._default_engine_runner(
        verifier_profile=codex_prof,
        prompt="review",
        primary_checkout=repo,
        extra_checkouts=(tmp_path,),
        schema_path=schema_path,
        output_path=out_path,
        timeout_sec=60,
        portable_timeout=Path("/usr/bin/timeout"),
    )
    assert json.loads(res_txt)["verdict"] == "approve"
    assert "--sandbox" in captured_cmds[0] and "read-only" in captured_cmds[0]
    assert "--add-dir" in captured_cmds[0]

    # 7. Ordinary `.` argument (e.g. `pytest .`) succeeds; config files & shell-punctuated scripts get pinned
    assert verify_recipes.discover_referenced_scripts(["pytest", "."], repo, ".") == set()
    (repo / "pytest.toml").write_text("[pytest]\n", encoding="utf-8")
    pinned_cfg = verify_recipes.discover_referenced_scripts(["python", "-m", "pytest", "-c", "pytest.toml"], repo, ".")
    assert "pytest.toml" in pinned_cfg
    pinned_sh = verify_recipes.discover_referenced_scripts(["python", "scripts/check_add.py;", "exit", "0"], repo, ".")
    assert "scripts/check_add.py" in pinned_sh

    # 8. Bracketed dependencies `depends_on: [T1]` resolve properly
    dag_b = from_spec.parse_spec_tasks_dag(
        "- [ ] T1 First\n- [ ] T2 Second depends_on: [T1]\n",
        change="c2",
    )
    assert dag_b[1]["depends_on"] == [dag_b[0]["task_key"]]


def test_daemon_readonly_sandbox_settlement_no_crash_and_schema_strictness(tmp_path: Path, monkeypatch):
    """P0-R2-1 & Codex #1/#5/#6: daemon._run_independent_evidence_review settles cleanly with 0 leaked reservation."""
    from kapi.v3 import daemon as _daemon

    repo = _init_spec_repo(tmp_path)
    db = tmp_path / "kapi.db"
    launched = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-change",
        generator="deepseek",
        verifier="codex",
        verifier_review="always",
        execution_runtime="local",
        yes=True,
        db_path=db,
    )
    goal = launched["goal"]
    store = KapiStore(db)
    tasks = store.list_tasks(goal["goal_id"])
    cand_sha = goal["contract"]["base_sha"]

    # Reserve a real attempt + verification lease to exercise exact daemon settlement path
    ver_prof = router.resolve_profile("codex")
    res_att = store.reserve_attempt(
        goal_id=goal["goal_id"],
        task_id=tasks[0]["task_id"],
        provider="deepseek",
        model="deepseek-chat",
        base_commit=cand_sha,
        worktree_path=str(repo),
        estimated_max_usd=0.05,
        generator_vendor="deepseek",
    )
    aid = res_att["attempt_id"]
    rec = oracle.run_oracle(
        worktree=repo,
        oracle_cmd=goal["contract"]["oracle_cmd"],
        oracle_version=goal["contract"]["oracle_version"],
        contract=goal["contract"],
        scope="stage",
        candidate_commit=cand_sha,
    )
    assert rec.passed is True
    store.record_attempt_committed(
        attempt_id=aid,
        lease_token=res_att["lease_token"],
        candidate_commit=cand_sha,
        artifact_hash="h",
        actual_usd=0.01,
    )
    vtoken = store.claim_attempt_for_verification(aid)
    assert vtoken
    store.record_oracle_receipt(attempt_id=aid, verify_token=vtoken, receipt=rec.to_dict())

    # Malformed reviewer JSON missing `findings` MUST fail schema validation (Codex #5)
    with pytest.raises(readonly_review.ReadonlyReviewError, match="readonly_review_schema_invalid"):
        readonly_review.run_readonly_review(
            title="t",
            objective="o",
            candidates=[
                readonly_review.RepoCandidate(
                    repo_key="demo", repo_root=repo, base_sha=cand_sha, candidate_sha=cand_sha
                )
            ],
            verifier_profile=ver_prof,
            review_runner=lambda **kw: json.dumps({"verdict": "approve"}),
        )

    # Full daemon._run_independent_evidence_review path with use_readonly_sandbox=True
    seen_candidates: list[readonly_review.RepoCandidate] = []

    def fake_ro_review(**kwargs):
        seen_candidates.extend(kwargs["candidates"])
        return readonly_review.ReadonlyReviewResult(
            verdict="approve",
            summary="All requirements verified",
            verifier_profile=ver_prof.name,
            verifier_vendor=ver_prof.vendor,
            candidate_commits={repo.name: cand_sha},
        )

    monkeypatch.setattr(readonly_review, "run_readonly_review", fake_ro_review)
    monkeypatch.setattr(
        router,
        "check_profile_readiness",
        lambda p, **kw: {"ready": True, "state": "ready", "detail": "ok"},
    )

    status, reason, meta = _daemon._run_independent_evidence_review(
        store=store,
        goal=store.get_goal(goal["goal_id"]),
        attempt=store.get_attempt(aid),
        repo_root=repo,
        cand_sha=cand_sha,
        receipt=rec,
        ver_profile=ver_prof,
        dispatch_fn=router.dispatch_profile,
        verify_token=vtoken,
    )
    assert status == "approve"
    assert reason is None
    assert seen_candidates and seen_candidates[0].frozen_sources
    # Zero leaked auxiliary reservation!
    snap = store.get_budget_snapshot(goal["goal_id"])
    assert snap.total_reserved_usd == 0.0
    att_after = store.get_attempt(aid)
    assert att_after["evidence_review"]["status"] == "approve"


def test_codex_0179_deprecation_warning_and_mcp_disable_and_kapi_config_verify(tmp_path: Path, monkeypatch):
    """Verify codex-cli 0.179.0 deprecation warning tolerance, global MCP disable flags, and .kapi/config.toml auto-adoption."""
    from kapi import engines as _engines
    from kapi.v3 import cli_events

    # 1. codex-cli 0.179.0 deprecation warning wrapped as `type: "error"` MUST NOT fail a healthy turn
    stream_ok = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "t-1"}),
        json.dumps({
            "type": "error",
            "message": (
                "warning: Codex is ignoring 1 unrecognized configuration setting. "
                "Check for typos or deprecated settings.\n"
                "  user (/Users/ethan/.codex/config.toml): `disable_response_storage` is ignored."
            ),
        }),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}),
    ])
    rep_ok = cli_events.decode("codex", stream_ok)
    assert not rep_ok.incomplete
    assert rep_ok.failure == ""
    assert rep_ok.output == "done"

    # Real `type: "error"` (auth / generic runtime error) MUST STILL fail closed!
    stream_real_err = "\n".join([
        json.dumps({"type": "error", "message": "HTTP 401 unauthorized: invalid api key"}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 0}}),
    ])
    rep_err = cli_events.decode("codex", stream_real_err)
    assert rep_err.incomplete is True
    assert rep_err.failure == "auth_required"

    stream_generic_err = json.dumps({"type": "error", "message": "unexpected tool sandbox crash"})
    rep_gen = cli_events.decode("codex", stream_generic_err)
    assert rep_gen.incomplete is True
    assert rep_gen.failure != ""

    # Structured error envelope disguising a warning substring MUST STILL fail closed!
    stream_spoof = "\n".join([
        json.dumps({
            "type": "error",
            "status": "failed",
            "message": "Codex is ignoring 1 unrecognized configuration setting.",
            "error": {"message": "invalid API key"},
        }),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}),
    ])
    rep_spoof = cli_events.decode("codex", stream_spoof)
    assert rep_spoof.incomplete is True
    assert rep_spoof.failure != ""

    # Extensionless non-executable script `bash scripts/verify` MUST be pinned!
    extless_dir = tmp_path / "extless"
    (extless_dir / "scripts").mkdir(parents=True)
    (extless_dir / "scripts" / "verify").write_text("echo ok\n", encoding="utf-8")
    assert "scripts/verify" in verify_recipes.discover_referenced_scripts(["bash", "scripts/verify"], extless_dir, ".")

    # 2. codex_disable_mcp_args disables configured global MCP servers + apps (and respects opt-out)
    fake_codex_home = tmp_path / "codex_home"
    fake_codex_home.mkdir()
    (fake_codex_home / "config.toml").write_text(
        '[mcp_servers.account_hub]\nurl = "https://example.com"\n'
        '[mcp_servers."computer-use"]\ncommand = "node"\n',
        encoding="utf-8",
    )
    flags = _engines.codex_disable_mcp_args({"CODEX_HOME": str(fake_codex_home)})
    assert "features.apps=false" in flags
    assert "mcp_servers.account_hub.enabled=false" in flags
    assert "mcp_servers.computer-use.enabled=false" in flags
    # Default allow_env_allowlist=False (Verifier mode) MUST NOT allow KAPI_CODEX_KEEP_MCP bypass
    assert _engines.codex_disable_mcp_args({"CODEX_HOME": str(fake_codex_home), "KAPI_CODEX_KEEP_MCP": "1"}) == flags
    # Explicit allow_env_allowlist=True (Worker mode) honors KAPI_CODEX_KEEP_MCP=1 opt-out
    assert _engines.codex_disable_mcp_args(
        {"CODEX_HOME": str(fake_codex_home), "KAPI_CODEX_KEEP_MCP": "1"},
        allow_env_allowlist=True,
    ) == []

    # 3. Existing repo with `.kapi/config.toml` `[verify]` (NO `.kapi/verify.toml`, NO v2 Oracle script!)
    repo = _init_spec_repo(tmp_path, with_verify_toml=False)
    (repo / ".kapi").mkdir(exist_ok=True)
    (repo / ".kapi" / "config.toml").write_text(
        f'[verify]\ntest = "{sys.executable} scripts/check_add.py"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add .kapi/config.toml verify")

    db = tmp_path / "cfg_kapi.db"
    launched = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-change",
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        yes=True,
        db_path=db,
    )
    assert launched["ok"] is True
    assert launched["preview"]["verify_source"] == ".kapi/config.toml"
    assert ".kapi/config.toml" in launched["preview"]["protected_paths"]
    assert "scripts/check_add.py" in launched["preview"]["protected_paths"]
    contract = launched["goal"]["contract"]
    rec = oracle.run_oracle(
        worktree=repo,
        oracle_cmd=contract["oracle_cmd"],
        oracle_version=contract["oracle_version"],
        contract=contract,
        scope="final",
        candidate_commit=contract["base_sha"],
    )
    assert rec.passed is True
    assert [c["id"] for c in rec.checks] == ["recipe:config-test"]



