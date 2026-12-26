"""Zero-Mock verification tests for Kapi v2.3.0 (The Velocity Release).

Covers all 4 Velocity Pillars & Codex Zero-Trust Invariants:
1. `kapi gate`: one-shot clean-checkout verification, dirty-tree fail-closed,
   base->HEAD protected-path anti-tamper, AST test-tampering detection, cross-vendor
   review enforcement, and zero leftover worktrees.
2. Two-Tier Stage vs Final Oracle: `tier = "stage" | "final" | "both"` in verify.toml,
   vacuous-tier rejection, stage fast execution vs full final enforcement in contracts/oracle.
3. `--batch-by-section`: DAG contraction preserving dependencies & separating mixed
   scoped/unscoped authorization boundaries without widening scopes or introducing cycles.
4. `--auto-deps`: unambiguous JS/TS lockfile CoW dep detection (`--ignore-scripts`),
   competing lockfile fail-closed, and serialization preservation.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kapi.v3 import contracts, from_spec, gate, oracle, oracle_adapter, router, verify_recipes


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _make_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "kapi@test.local")
    _git(repo, "config", "user.name", "Kapi Test")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (repo / ".kapi").mkdir()
    (repo / ".kapi" / "verify.toml").write_text(
        f'version = 1\n[[check]]\nname = "unit"\nargv = ["{sys.executable}", "-c", "import app; assert app.add(1,2)==3"]\nrequired = true\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


# ============================================================
# Pillar 1: kapi gate — one-shot zero-trust fast-track verifier
# ============================================================


def test_gate_clean_pass_dirty_fail_and_anti_tamper(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "gate_repo")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # 1. Dirty working tree fails closed
    (repo / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
    dirty_res = gate.run_gate(repo, base_ref=base_sha)
    assert dirty_res["passed"] is False
    assert dirty_res["rejection_reason"] == "dirty_worktree_forbidden"
    (repo / "uncommitted.txt").unlink()

    # 2. Clean valid feature commit passes in one shot and leaves 0 extra worktrees
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "feat: add mul")
    ok_res = gate.run_gate(repo, base_ref=base_sha)
    assert ok_res["passed"] is True, ok_res
    assert ok_res["gate_digest"]
    assert len(_git(repo, "worktree", "list", "--porcelain").splitlines()) <= 4

    # 3. AST test-tampering (deleting an assertion) is rejected EVEN with Kapi-Test-Refactor trailer when review=off
    (repo / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", "test_app.py")
    _git(repo, "commit", "-q", "-m", "refactor tests\n\nKapi-Test-Refactor: trying to bypass without verifier")
    tt_res = gate.run_gate(repo, base_ref=base_sha)
    assert tt_res["passed"] is False
    assert tt_res["rejection_reason"] == "test_tampering_detected"
    assert tt_res["test_tampering_candidates"]
    # Restore test_app.py before checking protected verify.toml tampering
    _git(repo, "reset", "--hard", "HEAD~1")

    # 4. Protected verify.toml tampering between base..HEAD is caught and rejected
    (repo / ".kapi" / "verify.toml").write_text(
        f'version = 1\n[[check]]\nname = "unit"\nargv = ["{sys.executable}", "-c", "pass"]\nrequired = true\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".kapi/verify.toml")
    _git(repo, "commit", "-q", "-m", "weaken verify")
    tamper_res = gate.run_gate(repo, base_ref=base_sha)
    assert tamper_res["passed"] is False
    assert tamper_res["rejection_reason"] == "protected_path_tampered"


def test_gate_cross_vendor_review_enforcement(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "gate_rev_repo")
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n# ok\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "change")

    # Self-review blocked when author_vendor matches verifier vendor (openai == codex)
    self_res = gate.run_gate(repo, base_ref=base_sha, review_engine="codex", author_vendor="openai")
    assert self_res["passed"] is False
    assert "readonly_cross_vendor_violation" in str(self_res["rejection_reason"])

    # Cross-vendor review anchored blocking finding rejects gate
    def _reject_runner(**kwargs):
        return json.dumps({
            "verdict": "reject",
            "summary": "Found real P0",
            "findings": [{
                "repo": "gate_rev_repo",
                "file": "app.py",
                "line": 1,
                "severity": "high",
                "defect_type": "bug",
                "issue": "bad return",
                "fix": "fix return",
            }],
        })

    rej_res = gate.run_gate(repo, base_ref=base_sha, review_engine="codex", author_vendor="anthropic", review_runner=_reject_runner)
    assert rej_res["passed"] is False
    assert rej_res["rejection_reason"] == "readonly_review_blocking_findings"
    assert len(rej_res["review"]["blocking"]) == 1

    # Cross-vendor approval passes gate
    def _approve_runner(**kwargs):
        return json.dumps({"verdict": "approve", "summary": "LGTM", "findings": []})

    app_res = gate.run_gate(repo, base_ref=base_sha, review_engine="codex", author_vendor="anthropic", review_runner=_approve_runner)
    assert app_res["passed"] is True
    assert app_res["review"]["verdict"] == "approve"


# ============================================================
# Pillar 2: Two-Tier Stage vs Final Oracle
# ============================================================


def test_two_tier_stage_vs_final_oracle_and_vacuous_guard(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "tier_repo")
    heavy_marker = tmp_path / "heavy_ran.txt"
    cfg = verify_recipes.parse_verify_data(
        {
            "version": 1,
            "check": [
                {"name": "fast-unit", "argv": [sys.executable, "-c", "print('fast')"], "required": True, "tier": "stage"},
                {
                    "name": "heavy-e2e",
                    "argv": [sys.executable, "-c", f"open({str(heavy_marker)!r},'w').write('ran')"],
                    "required": True,
                    "tier": "final",
                },
            ],
        },
        root=repo,
        source_path=None,
        allow_shell_cmd=False,
    )
    assert cfg.required_recipe_ids("stage") == ["recipe:fast-unit"]
    assert cfg.required_recipe_ids("final") == ["recipe:fast-unit", "recipe:heavy-e2e"]

    # Stage scope runs ONLY fast-unit (skips heavy-e2e -> 10x faster!)
    st_res = verify_recipes.run_verify_recipes(cfg, repo, tmp_path / "art_stage", scope="stage")
    assert st_res["passed"] is True
    assert [c["id"] for c in st_res["checks"]] == ["recipe:fast-unit"]
    assert not heavy_marker.exists()

    # Final scope ALWAYS runs BOTH fast-unit AND heavy-e2e!
    fn_res = verify_recipes.run_verify_recipes(cfg, repo, tmp_path / "art_final", scope="final")
    assert fn_res["passed"] is True
    assert {c["id"] for c in fn_res["checks"]} == {"recipe:fast-unit", "recipe:heavy-e2e"}
    assert heavy_marker.exists()

    # Invalid scope fails closed
    bad_sc = verify_recipes.run_verify_recipes(cfg, repo, tmp_path / "art_bad", scope="spoofed")
    assert bad_sc["passed"] is False and bad_sc["infra_blocked"] is True

    # Serialization preserves tier metadata
    ser = verify_recipes.serialize_checks_spec(cfg)
    rt = verify_recipes.parse_checks_spec(ser, repo)
    assert rt.required_recipe_ids("stage") == ["recipe:fast-unit"]
    assert rt.required_recipe_ids("final") == ["recipe:fast-unit", "recipe:heavy-e2e"]

    # Vacuous stage tier (final-only checks, zero stage checks) rejected fail-closed!
    with pytest.raises(verify_recipes.VerifyRecipeError, match="verify_tier_missing_required_stage_checks"):
        verify_recipes.parse_verify_data(
            {"version": 1, "check": [{"name": "only-final", "argv": [sys.executable, "-c", "pass"], "required": True, "tier": "final"}]},
            root=repo,
            source_path=None,
            allow_shell_cmd=False,
        )


# ============================================================
# Pillar 3: Section Batching (--batch-by-section)
# ============================================================


def test_batch_by_section_contracts_hot_tasks_without_scope_widening() -> None:
    tasks_md = """
## Backend API
- [ ] 1.1 Add schema (`write_scope: server/db/`)
- [ ] 1.2 Add route (`write_scope: server/routes/`)
- [ ] 1.3 Update docs

## Frontend UI
- [ ] 2.1 Add button (`write_scope: web/components/`)
- [ ] 2.2 Add page (`write_scope: web/pages/`)
"""
    batched = from_spec.parse_spec_tasks_dag(tasks_md, change="chg-fast", section_barriers=True, batch_by_section=True)
    # Backend scoped (1.1 + 1.2) batched together; Backend unscoped (1.3) kept SEPARATE (no silent widening!);
    # Frontend scoped (2.1 + 2.2) batched together and depends on BOTH Backend tasks!
    assert len(batched) == 3
    by_subj = {t["subject"]: t for t in batched}
    be_scoped = next(t for t in batched if t["section"] == "Backend API" and t["write_scopes"])
    be_unscoped = next(t for t in batched if t["section"] == "Backend API" and not t["write_scopes"])
    fe_scoped = next(t for t in batched if t["section"] == "Frontend UI")
    assert be_scoped["write_scopes"] == ["server/db", "server/routes"]
    assert be_unscoped["write_scopes"] == []
    assert fe_scoped["write_scopes"] == ["web/components", "web/pages"]
    assert set(fe_scoped["depends_on"]) == {be_scoped["task_key"], be_unscoped["task_key"]}


# ============================================================
# Pillar 4: --auto-deps detection
# ============================================================


def test_detect_auto_deps_unambiguous_vs_ambiguous(tmp_path: Path, monkeypatch) -> None:
    repo = _make_repo(tmp_path, "js_auto_repo")
    (repo / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}" if b in ("pnpm", "npm", "node") else None)

    deps = verify_recipes.detect_auto_deps(repo)
    assert deps is not None
    assert deps.mode == "cow_cache"
    assert deps.lockfiles == ("pnpm-lock.yaml",)
    assert "--ignore-scripts" in (deps.install_argv or ())

    # Adding competing package-lock.json must fail closed (return None)
    (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")
    assert verify_recipes.detect_auto_deps(repo) is None


def test_two_tier_contract_and_oracle_receipt_enforcement(tmp_path: Path) -> None:
    """Prove `stage_required_recipe_ids` is frozen into contract & enforced by oracle.run_oracle."""
    repo = _make_repo(tmp_path, "tier_contract_repo")
    heavy_marker = tmp_path / "final_tier_ran.txt"
    (repo / ".kapi" / "verify.toml").write_text(
        f'version = 1\n'
        f'[[check]]\nname = "fast"\nargv = ["{sys.executable}", "-c", "print(1)"]\nrequired = true\ntier = "stage"\n'
        f'[[check]]\nname = "heavy"\nargv = ["{sys.executable}", "-c", "open({str(heavy_marker)!r}, \'w\').write(\'1\')"]\nrequired = true\ntier = "final"\n',
        encoding="utf-8",
    )
    (repo / "openspec" / "changes" / "fast-chg" / "specs" / "core").mkdir(parents=True)
    (repo / "openspec" / "changes" / "fast-chg" / "proposal.md").write_text("# Fast\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "fast-chg" / "design.md").write_text("# Design\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "fast-chg" / "tasks.md").write_text("- [ ] 1.1 Do work\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "fast-chg" / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n### Requirement: Fast\n#### Scenario: ok\n- WHEN run\n- THEN pass\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add two-tier verify")
    base_sha = _git(repo, "rev-parse", "HEAD")

    oracle_cmd = oracle_adapter.build_adapter_command(verify_config=".kapi/verify.toml")
    contract = contracts.compile_contract(
        repo,
        "fast-chg",
        base_branch="main",
        oracle_cmd=oracle_cmd,
        oracle_version="v2",
        protected_paths=[".kapi/verify.toml"],
        coverage_mode="command_gate",
    )
    assert contract["stage_required_recipe_ids"] == ["recipe:fast"]
    assert contract["required_recipe_ids"] == ["recipe:fast", "recipe:heavy"]

    # Stage run executes ONLY fast recipe and validates cleanly against stage_required_recipe_ids
    st_receipt = oracle.run_oracle(
        worktree=repo,
        oracle_cmd=oracle_cmd,
        oracle_version="v2",
        scope="stage",
        candidate_commit=base_sha,
        base_commit=base_sha,
        contract=contract,
        protected_paths=contract["protected_paths"],
        protected_hashes=contract["protected_hashes"],
    )
    assert st_receipt.passed is True, st_receipt
    assert [c["id"] for c in st_receipt.checks] == ["recipe:fast"]
    assert not heavy_marker.exists()

    # Final run MUST execute BOTH fast and heavy recipes!
    fn_receipt = oracle.run_oracle(
        worktree=repo,
        oracle_cmd=oracle_cmd,
        oracle_version="v2",
        scope="final",
        candidate_commit=base_sha,
        base_commit=base_sha,
        contract=contract,
        protected_paths=contract["protected_paths"],
        protected_hashes=contract["protected_hashes"],
    )
    assert fn_receipt.passed is True, fn_receipt
    assert {c["id"] for c in fn_receipt.checks} == {"recipe:fast", "recipe:heavy"}
    assert heavy_marker.exists()

    # Forging a stage-only receipt into final validation MUST be rejected!
    forged_final = st_receipt.to_dict()
    forged_final["scope"] = "final"
    with pytest.raises(ValueError):
        oracle.validate_receipt(forged_final, contract, scope="final", candidate_commit=base_sha)

    # Goal composition (compile_contract with predecessor + validate_composition) must accept two-tier contracts!
    (repo / "openspec" / "changes" / "fast-chg-2" / "specs" / "core").mkdir(parents=True)
    (repo / "openspec" / "changes" / "fast-chg-2" / "proposal.md").write_text("# Fast 2\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "fast-chg-2" / "design.md").write_text("# Design 2\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "fast-chg-2" / "tasks.md").write_text("- [ ] 1.1 More\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "fast-chg-2" / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n### Requirement: Fast2\n#### Scenario: ok2\n- WHEN run2\n- THEN pass2\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add fast-chg-2")
    head2 = _git(repo, "rev-parse", "HEAD")
    pred_goal = {"goal_id": "goal-pred", "revision": 1, "repo_root": str(repo.resolve()), "working_sha": head2, "contract": contract, "holdout_dir": None}
    child_contract = contracts.compile_contract(
        repo,
        "fast-chg-2",
        base_branch="main",
        oracle_cmd=oracle_cmd,
        oracle_version="v2",
        protected_paths=[".kapi/verify.toml"],
        coverage_mode="command_gate",
        predecessor=pred_goal,
    )
    contracts.validate_composition(pred_goal, child_contract)


def test_buro_and_codex_round1_security_and_edge_regressions(tmp_path: Path, monkeypatch) -> None:
    """Covers all 12 Buro + Codex Round-1 P0/P1 findings end-to-end."""
    repo = _make_repo(tmp_path, "sec_repo")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # P0-1: explicit --base HEAD fails closed; default base on main falls back to HEAD~1 (catches tamper!)
    (repo / ".kapi" / "verify.toml").write_text(
        f'version = 1\n[[check]]\nname = "unit"\nargv = ["{sys.executable}", "-c", "pass"]\nrequired = true\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".kapi/verify.toml")
    _git(repo, "commit", "-q", "-m", "tamper on main")
    assert gate.run_gate(repo, base_ref="HEAD")["rejection_reason"] == "gate_base_equals_head_forbidden"
    default_main = gate.run_gate(repo)
    assert default_main["passed"] is False and default_main["rejection_reason"] == "protected_path_tampered"
    _git(repo, "reset", "--hard", base_sha)

    # P0-2 + Codex R2: newly added .kapi/v3-router.toml in HEAD is caught even when review=off!
    (repo / ".kapi" / "v3-router.toml").write_text(
        '[profiles.codex]\nvendor = "google"\nmodel = "fake"\ncli_bin = "codex"\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".kapi/v3-router.toml")
    _git(repo, "commit", "-q", "-m", "poison router")
    hijack = gate.run_gate(repo, base_ref=base_sha, review_engine="codex", author_vendor="openai")
    assert hijack["passed"] is False
    assert "readonly_cross_vendor_violation" in str(hijack["rejection_reason"])
    hijack_off = gate.run_gate(repo, base_ref=base_sha, review_engine="off")
    assert hijack_off["passed"] is False
    assert hijack_off["rejection_reason"] == "protected_path_tampered"
    assert "protected_router_config_tampered:.kapi/v3-router.toml" in hijack_off["tamper_violations"]
    _git(repo, "reset", "--hard", base_sha)

    # Codex R2 P0: candidate-added .kapi/verify.toml when base has NO config/stack must fail closed!
    bare = tmp_path / "bare_repo"
    bare.mkdir()
    _git(bare, "init", "-q", "-b", "main")
    _git(bare, "config", "user.email", "kapi@test.local")
    _git(bare, "config", "user.name", "Kapi Test")
    (bare / "README.md").write_text("bare\n", encoding="utf-8")
    _git(bare, "add", ".")
    _git(bare, "commit", "-q", "-m", "init bare")
    bare_base = _git(bare, "rev-parse", "HEAD")
    (bare / ".kapi").mkdir()
    (bare / ".kapi" / "verify.toml").write_text(
        f'version = 1\n[[check]]\nname = "self-pass"\nargv = ["{sys.executable}", "-c", "pass"]\nrequired = true\n',
        encoding="utf-8",
    )
    _git(bare, "add", ".")
    _git(bare, "commit", "-q", "-m", "candidate adds self-passing verify")
    bare_res = gate.run_gate(bare, base_ref=bare_base)
    assert bare_res["passed"] is False
    assert "gate_base_missing_verify_config" in str(bare_res["rejection_reason"])

    # P0-3 / Codex P1-01: kapi gate --test-cmd works cleanly without AttributeError
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n# ok\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "safe edit")
    tc_res = gate.run_gate(repo, base_ref=base_sha, test_cmd=f'"{sys.executable}" -c "import app; assert app.add(1,2)==3"')
    assert tc_res["passed"] is True, tc_res

    # Codex final sign-off: recipe creating .kapi/v3-router.toml during execution is rejected post-run!
    post_res = gate.run_gate(
        repo,
        base_ref=base_sha,
        test_cmd=f'"{sys.executable}" -c "import pathlib; pathlib.Path(\'.kapi/v3-router.toml\').write_text(\'x=1\')"',
    )
    assert post_res["passed"] is False and post_res["rejection_reason"] == "post_run_protected_tampered"
    assert "protected_file_added:.kapi/v3-router.toml" in post_res["tamper_violations"]

    # P1-11: subdirectory invocation works cleanly + env author vendor auto-inference blocks self-review
    sub = repo / "sub"
    sub.mkdir()
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-self-1")
    self_env = gate.run_gate(sub, base_ref=base_sha, review_engine="codex")
    assert self_env["passed"] is False and "readonly_cross_vendor_violation" in str(self_env["rejection_reason"])
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    sub.rmdir()

    # P0-4: non-ASCII filename under src/kapi/ is caught (not bypassed by git C-quoting)
    (repo / "src" / "kapi").mkdir(parents=True)
    (repo / "src" / "kapi" / "é.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "src/kapi/é.py")
    _git(repo, "commit", "-q", "-m", "non-ascii kapi edit")
    kapi_res = gate.run_gate(repo, base_ref=base_sha)
    assert kapi_res["passed"] is False and kapi_res["rejection_reason"] == "protected_path_tampered"
    _git(repo, "reset", "--hard", base_sha)

    # Codex P1-02 + R2: missing final-only binary (in check OR preflight.checks) must NOT infra_block stage!
    tier_cfg = verify_recipes.parse_verify_data(
        {
            "version": 1,
            "preflight": {
                "checks": [
                    {"name": "final-pf", "argv": ["nonexistent-pf-bin-xyz"], "required": True, "tier": "final"},
                ],
            },
            "check": [
                {"name": "fast", "argv": [sys.executable, "-c", "print(1)"], "required": True, "tier": "stage"},
                {"name": "final-missing", "argv": ["nonexistent-final-only-bin-xyz"], "required": True, "tier": "final"},
            ],
        },
        root=repo,
        source_path=None,
        allow_shell_cmd=False,
    )
    st_only = verify_recipes.run_verify_recipes(tier_cfg, repo, tmp_path / "art_st_p102", scope="stage")
    assert st_only["passed"] is True, st_only
    fn_only = verify_recipes.run_verify_recipes(tier_cfg, repo, tmp_path / "art_fn_p102", scope="final")
    assert fn_only["passed"] is False and fn_only["infra_blocked"] is True

    # Buro P1-8: wildcard `.` never merges with narrow scope; interleaved sandwich DAG stays acyclic!
    tricky_md = """
## Backend
- [ ] 1.1 Narrow db (`write_scope: server/db/`)
- [ ] 1.2 Wildcard (`write_scope: .`, depends_on: 1.1)
- [ ] 1.3 Narrow api (`write_scope: server/api/`, depends_on: 1.2)
"""
    batched = from_spec.parse_spec_tasks_dag(tricky_md, change="chg-acyclic", section_barriers=False, batch_by_section=True)
    assert len(batched) == 3
    assert all(not (set(t["write_scopes"]) > {"."}) for t in batched)

    # Buro P1-10: bun.lockb competing lockfile fails closed
    js_repo = _make_repo(tmp_path, "js_bun_repo")
    (js_repo / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    (js_repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (js_repo / "bun.lockb").write_bytes(b"bun")
    assert verify_recipes.detect_auto_deps(js_repo) is None

    # Codex P1-03: preview next_command preserves --batch-by-section and --auto-deps
    (repo / "openspec" / "changes" / "prev-chg" / "specs" / "core").mkdir(parents=True)
    (repo / "openspec" / "changes" / "prev-chg" / "proposal.md").write_text("# P\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "prev-chg" / "design.md").write_text("# D\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "prev-chg" / "tasks.md").write_text("## S1\n- [ ] 1.1 A\n- [ ] 1.2 B\n", encoding="utf-8")
    (repo / "openspec" / "changes" / "prev-chg" / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n### Requirement: P\n#### Scenario: ok\n- WHEN x\n- THEN y\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add prev-chg")
    prev = from_spec.launch_from_spec(
        repo_root=repo, change="prev-chg", yes=False, batch_by_section=True, auto_deps=True, skip_preflight=True
    )
    assert prev["ok"] is True
    assert "--batch-by-section" in prev["next_command"]
    assert "--auto-deps" in prev["next_command"]
