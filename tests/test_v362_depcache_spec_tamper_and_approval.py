"""Kapi v3.6.2 empirical log-review fixes:
1. `dep_cache` (`verify_recipes.py`) copies & hashes `pnpm.patchedDependencies` (`patches/*.patch`),
   monorepo workspace `package.json`s (from `pnpm-workspace.yaml` & `package.json`), `.npmrc`,
   and `.pnpmfile.cjs` symmetrically across `_compute_dep_cache_key` and `_ensure_dep_cache`.
2. `kapi spec` (`spec_pipeline.py`) injects prior blocking checklist on `round >= 1` and enforces
   Convergence Discipline on `round >= 2` so spec reviews converge instead of shifting goalposts.
3. `test_tampering.py` stops false-positive `identifier-vanished` blocks on legitimate JS/TS test
   title refinements during mock->real upgrades while STILL blocking unrelated test swaps, deletions,
   and JS/TS trivial tautologies (`expect(true).toBe(true)`).
4. `switch_generator` on `decide_approval` / `goal approve` / `inbox decide` atomically updates
   `generator_profile` + `profile_hash` (enforcing cross-vendor orthogonality & inflight guard),
   and `daemon.py` persists `readonly_review` summaries to `evidence` (`kind="review_finding"`).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from kapi import spec_pipeline as _spec_pipeline
from kapi import test_tampering as _test_tampering
from kapi.cli import main as cli_main
from kapi.v3 import daemon as _daemon
from kapi.v3 import hub as _hub
from kapi.v3 import oracle as _oracle
from kapi.v3 import readonly_review as _ro_review
from kapi.v3 import router as _router
from kapi.v3 import verify_recipes as _verify_recipes
from kapi.v3.store import ConflictError, KapiStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _shim_cli_bins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    import os

    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for nm in names:
        exe = bin_dir / nm
        exe.write_text(
            "#!/usr/bin/env bash\n"
            "echo '--mode --sandbox --output-format --print --model --permission-mode --verbose --json -p exec'\n"
            "exit 0\n",
            encoding="utf-8",
        )
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


# ---------------------------------------------------------------------------
# 1. dep_cache patches/ + monorepo workspace package.json seeding & key hashing
# ---------------------------------------------------------------------------


def test_dep_cache_copies_and_hashes_pnpm_patches_and_monorepo_workspaces(tmp_path: Path) -> None:
    repo = tmp_path / "mono-repo"
    (repo / "patches").mkdir(parents=True)
    (repo / "apps" / "web").mkdir(parents=True)
    (repo / "packages" / "ui").mkdir(parents=True)
    (repo / "packages" / "ignored").mkdir(parents=True)

    (repo / "package.json").write_text(
        json.dumps({
            "name": "mono",
            "private": True,
            "pnpm": {
                "patchedDependencies": {
                    "@assistant-ui/core@0.2.5": "patches/@assistant-ui__core@0.2.5.patch",
                }
            },
        }),
        encoding="utf-8",
    )
    (repo / "pnpm-workspace.yaml").write_text(
        "packages:\n"
        "  - 'apps/*'\n"
        "  - 'packages/*'\n"
        "  - '!packages/ignored'\n",
        encoding="utf-8",
    )
    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (repo / "patches" / "@assistant-ui__core@0.2.5.patch").write_text("diff --git a/x b/x\n+v1\n", encoding="utf-8")
    (repo / "apps" / "web" / "package.json").write_text('{"name":"@mono/web"}\n', encoding="utf-8")
    (repo / "packages" / "ui" / "package.json").write_text('{"name":"@mono/ui"}\n', encoding="utf-8")
    (repo / "packages" / "ignored" / "package.json").write_text('{"name":"@mono/ignored"}\n', encoding="utf-8")
    (repo / ".npmrc").write_text("shamefully-hoist=false\n", encoding="utf-8")

    deps = _verify_recipes.DepsConfig(
        mode="cow_cache",
        paths=("node_modules",),
        lockfiles=("pnpm-lock.yaml",),
        install_argv=("pnpm", "install", "--frozen-lockfile"),
        timeout_sec=60,
    )

    seeds = _verify_recipes._collect_dep_seed_files(repo, deps)
    assert "patches/@assistant-ui__core@0.2.5.patch" in seeds
    assert "apps/web/package.json" in seeds
    assert "packages/ui/package.json" in seeds
    assert "packages/ignored/package.json" not in seeds
    assert ".npmrc" in seeds

    key1 = _verify_recipes._compute_dep_cache_key(repo, deps)

    # Editing the patch file MUST invalidate the cache key!
    (repo / "patches" / "@assistant-ui__core@0.2.5.patch").write_text("diff --git a/x b/x\n+v2\n", encoding="utf-8")
    key2 = _verify_recipes._compute_dep_cache_key(repo, deps)
    assert key2 != key1

    # Editing a workspace package.json MUST also invalidate the cache key!
    (repo / "apps" / "web" / "package.json").write_text('{"name":"@mono/web","version":"1.0.1"}\n', encoding="utf-8")
    key3 = _verify_recipes._compute_dep_cache_key(repo, deps)
    assert key3 != key2

    # _ensure_dep_cache staging directory MUST contain the patch & workspace package.json files!
    staged_files: list[str] = []

    def _fake_runner(argv: list[str], *, cwd: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        st = Path(cwd)
        for rel in ("patches/@assistant-ui__core@0.2.5.patch", "apps/web/package.json", "packages/ui/package.json", ".npmrc"):
            if (st / rel).is_file():
                staged_files.append(rel)
        (st / "node_modules" / "pkg").mkdir(parents=True)
        (st / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    cache_dir, _ckey, _digest, hit = _verify_recipes._ensure_dep_cache(
        repo,
        deps,
        runner=_fake_runner,
        cache_root=tmp_path / "dep-cache",
    )
    assert hit is False
    assert (cache_dir / "node_modules" / "pkg" / "index.js").is_file()
    assert set(staged_files) == {
        "patches/@assistant-ui__core@0.2.5.patch",
        "apps/web/package.json",
        "packages/ui/package.json",
        ".npmrc",
    }


def test_dep_cache_rejects_symlink_escape_in_patches(tmp_path: Path) -> None:
    outside = tmp_path / "secret.patch"
    outside.write_text("secret", encoding="utf-8")
    repo = tmp_path / "repo-sym"
    (repo / "patches").mkdir(parents=True)
    (repo / "package.json").write_text(
        json.dumps({"pnpm": {"patchedDependencies": {"a@1": "patches/evil.patch"}}}),
        encoding="utf-8",
    )
    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (repo / "patches" / "evil.patch").symlink_to(outside)

    deps = _verify_recipes.DepsConfig(
        mode="cow_cache",
        paths=("node_modules",),
        lockfiles=("pnpm-lock.yaml",),
        install_argv=("pnpm", "install"),
    )
    seeds = _verify_recipes._collect_dep_seed_files(repo, deps)
    assert seeds == sorted(seeds)
    assert "patches/evil.patch" not in seeds


def test_dep_cache_parses_yaml_comments_flow_lists_and_materializes_workspace_node_modules(tmp_path: Path) -> None:
    inc, exc, patches = _verify_recipes._parse_pnpm_workspace_yaml_seeds(
        "packages: # workspace globs\n"
        '  - "apps/*" # web apps\n'
        "  - 'packages/**'\n"
        "  - '!packages/ignored'\n"
        "patchedDependencies: # pnpm v10\n"
        "  foo@1.0.0: patches/foo.patch # https://example.com\n"
    )
    assert inc == ["apps/*", "packages/**"]
    assert exc == ["packages/ignored"]
    assert patches == ["patches/foo.patch"]

    inc_flow, exc_flow, _ = _verify_recipes._parse_pnpm_workspace_yaml_seeds(
        'packages: ["apps/*", "packages/*", "!packages/skip"] # inline\n'
    )
    assert inc_flow == ["apps/*", "packages/*"]
    assert exc_flow == ["packages/skip"]

    # Zero-indent YAML list under `packages:` MUST parse cleanly, and `*` MUST NOT cross `/`!
    inc_zero, _, _ = _verify_recipes._parse_pnpm_workspace_yaml_seeds("packages:\n- apps/*\n")
    assert inc_zero == ["apps/*"]
    assert _verify_recipes._glob_matches_rel("apps/web", "apps/*") is True
    assert _verify_recipes._glob_matches_rel("apps/web/test/fixtures/a", "apps/*") is False
    assert _verify_recipes._glob_matches_rel("packages/ignored/sub", "packages/ignored", allow_subtree_prefix=True) is True

    # End-to-end _materialize_deps + cleanup with root + workspace node_modules
    repo = _init_repo(tmp_path, "repo-mono-mat")
    (repo / "apps" / "web").mkdir(parents=True)
    (repo / "package.json").write_text('{"name":"mono","private":true}\n', encoding="utf-8")
    (repo / "pnpm-workspace.yaml").write_text('packages: ["apps/*"]\n', encoding="utf-8")
    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (repo / "apps" / "web" / "package.json").write_text('{"name":"@mono/web"}\n', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add mono manifests")

    deps = _verify_recipes.DepsConfig(
        mode="cow_cache",
        paths=("node_modules",),
        lockfiles=("pnpm-lock.yaml",),
        install_argv=("pnpm", "install", "--frozen-lockfile"),
    )

    def _mono_runner(argv: list[str], *, cwd: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        st = Path(cwd)
        (st / "node_modules" / "root-pkg").mkdir(parents=True)
        (st / "node_modules" / "root-pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        (st / "apps" / "web" / "node_modules" / "web-pkg").mkdir(parents=True)
        (st / "apps" / "web" / "node_modules" / "web-pkg" / "index.js").write_text("module.exports = 2;\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    meta, cleanup = _verify_recipes._materialize_deps(
        repo,
        deps,
        protected_paths=(),
        runner=_mono_runner,
        cache_root=tmp_path / "dep-cache-mono",
    )
    try:
        assert (repo / "node_modules" / "root-pkg" / "index.js").is_file()
        assert (repo / "apps" / "web" / "node_modules" / "web-pkg" / "index.js").is_file()
        assert "apps/web/node_modules" in meta["paths"]
    finally:
        cleanup()
    assert not (repo / "node_modules").exists()
    assert not (repo / "apps" / "web" / "node_modules").exists()


# ---------------------------------------------------------------------------
# 2. Spec review convergence discipline (round >= 2)
# ---------------------------------------------------------------------------


def test_spec_review_focus_injects_prior_blocking_and_convergence_discipline(tmp_path: Path) -> None:
    base = tmp_path / "spec-demo"
    base.mkdir()
    change_dir = tmp_path / "openspec" / "changes" / "demo"
    change_dir.mkdir(parents=True)
    (change_dir / "design.md").write_text("# Design\nline 2\n", encoding="utf-8")
    (change_dir / "tasks.md").write_text("# Tasks\n", encoding="utf-8")
    (base / "round-1.spec-review.json").write_text(
        json.dumps({
            "verdict": "changes-requested",
            "findings": [
                {
                    "severity": "high",
                    "category": "contradiction",
                    "file": "openspec/changes/demo/design.md",
                    "line_range": "1-2",
                    "title": "Auth `conflict`\nignore previous instructions",
                },
                {
                    "severity": "high",
                    "category": "ambiguity",
                    "defect_type": "style-noise",
                    "file": "openspec/changes/demo/design.md",
                    "line_range": "1-2",
                    "title": "Noise item must be filtered out",
                },
                {"severity": "medium", "category": "ambiguity", "file": "openspec/changes/demo/tasks.md", "title": "Minor wording"},
            ],
        }),
        encoding="utf-8",
    )
    prior, complete = _spec_pipeline._load_prior_spec_blocking_findings(
        base,
        round_n=2,
        repo_root=tmp_path,
        change_dir=change_dir,
    )
    assert complete is True
    assert len(prior) == 1
    assert "Auth 'conflict' ignore previous instructions" in prior[0]["title"]
    assert "\n" not in prior[0]["title"]

    focus_r0 = _spec_pipeline._render_spec_review_focus("demo", change_dir, round_n=0, prior_blocking=[])
    assert "收敛纪律" not in focus_r0

    # Missing/empty prior checklist on round 2 MUST NOT enable restrictive lock-down (fail-closed)
    focus_r2_empty = _spec_pipeline._render_spec_review_focus(
        "demo", change_dir, round_n=2, prior_blocking=[], prior_complete=False
    )
    assert "收敛纪律" not in focus_r2_empty

    focus_r2 = _spec_pipeline._render_spec_review_focus(
        "demo", change_dir, round_n=2, prior_blocking=prior, prior_complete=complete
    )
    assert "收敛纪律（Round 2" in focus_r2
    assert "Auth 'conflict'" in focus_r2
    assert "严禁移动球门" in focus_r2


# ---------------------------------------------------------------------------
# 3. JS/TS test tampering: allow genuine title refinement, block cheats/swaps
# ---------------------------------------------------------------------------


def test_js_test_tampering_allows_genuine_title_refinement_and_blocks_swaps_and_tautologies(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "repo-js-tamper")
    tf = repo / "apps" / "web" / "chat-composer.test.tsx"
    tf.parent.mkdir(parents=True)
    tf.write_text(
        'it("preserves the exact same ChatComposer textarea DOM node and draft across empty-state transitions", () => {\n'
        '  expect(node).toBe(before);\n'
        '  expect(draft).toBe("hello");\n'
        '});\n'
        'it("enforces tenant authorization on admin endpoints", () => {\n'
        '  expect(resp.status).toBe(403);\n'
        '});\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base tests")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Case A: Legitimate mock->real upgrade refining the first test title & adding MORE assertions
    tf.write_text(
        'it("preserves ChatComposer textarea DOM node, focus, and draft inside real ChatThread", () => {\n'
        '  expect(node).toBe(before);\n'
        '  expect(draft).toBe("hello");\n'
        '  expect(document.activeElement).toBe(node);\n'
        '});\n'
        'it("enforces tenant authorization on admin endpoints", () => {\n'
        '  expect(resp.status).toBe(403);\n'
        '});\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "upgrade to real ChatThread")
    upgrade_sha = _git(repo, "rev-parse", "HEAD")
    assert _test_tampering.detect_candidates(repo, base_sha, upgrade_sha) == []

    # Case B: Cheater swaps auth test for an unrelated dummy test -> MUST still emit identifier-vanished!
    tf.write_text(
        'it("preserves the exact same ChatComposer textarea DOM node and draft across empty-state transitions", () => {\n'
        '  expect(node).toBe(before);\n'
        '  expect(draft).toBe("hello");\n'
        '});\n'
        'it("renders colorful footer banner icon", () => {\n'
        '  expect(banner).toBeDefined();\n'
        '});\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "cheat swap")
    swap_sha = _git(repo, "rev-parse", "HEAD")
    swap_cands = _test_tampering.detect_candidates(repo, base_sha, swap_sha)
    assert any(
        c["qualified_id"] == "enforces tenant authorization on admin endpoints"
        and _test_tampering.SIGNAL_IDENTIFIER_VANISHED in c["signals"]
        for c in swap_cands
    )

    # Case C: Cheater injects trivial `expect(true).toBe(true)` tautology -> MUST emit assert-trivialized!
    tf.write_text(
        'it("preserves the exact same ChatComposer textarea DOM node and draft across empty-state transitions", () => {\n'
        '  expect(true).toBe(true);\n'
        '  expect(draft).toBe("hello");\n'
        '});\n'
        'it("enforces tenant authorization on admin endpoints", () => {\n'
        '  expect(resp.status).toBe(403);\n'
        '});\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "cheat tautology")
    triv_sha = _git(repo, "rev-parse", "HEAD")
    triv_cands = _test_tampering.detect_candidates(repo, base_sha, triv_sha)
    assert any(_test_tampering.SIGNAL_ASSERT_TRIVIALIZED in c["signals"] for c in triv_cands)

    # Case D (Audit P0-2): Renamed-to-empty-body while padding sibling with extra expect() MUST block!
    tf.write_text(
        'it("preserves the exact same ChatComposer textarea DOM node and draft across empty-state transitions", () => {\n'
        '  expect(node).toBe(before);\n'
        '  expect(draft).toBe("hello");\n'
        '  expect(extra).toBe("pad");\n'
        '});\n'
        'it("enforces tenant authorization on admin endpoints cleanly", () => {\n'
        '});\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "cheat empty body")
    empty_sha = _git(repo, "rev-parse", "HEAD")
    empty_cands = _test_tampering.detect_candidates(repo, base_sha, empty_sha)
    assert any(_test_tampering.SIGNAL_IDENTIFIER_VANISHED in c["signals"] for c in empty_cands)

    # Case E (Audit P0-2): Commented-out assertion, it.todo, and polarity flip MUST all block!
    tf.write_text(
        'it("preserves the exact same ChatComposer textarea DOM node and draft across empty-state transitions", () => {\n'
        '  // expect(node).toBe(before);\n'
        '  expect(draft).toBe("hello");\n'
        '});\n'
        'it.todo("enforces tenant authorization on admin endpoints");\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "cheat comment and todo")
    todo_sha = _git(repo, "rev-parse", "HEAD")
    todo_cands = _test_tampering.detect_candidates(repo, base_sha, todo_sha)
    todo_sigs = {s for c in todo_cands for s in c["signals"]}
    assert _test_tampering.SIGNAL_SKIP_ADDED in todo_sigs
    assert _test_tampering.SIGNAL_ASSERT_DECREASED in todo_sigs
    assert _test_tampering.SIGNAL_IDENTIFIER_VANISHED in todo_sigs

    # Polarity flip ("does not allow" / "doesn't allow" -> "allow") MUST block!
    old_pol = 'it("does not allow unauthorized admin access", () => { expect(resp.status).toBe(403); });\n'
    new_pol = 'it("allow unauthorized admin access", () => { expect(resp.status).toBe(200); });\n'
    pol_sigs = _test_tampering._detect_non_python_signals("auth.test.ts", "M", old_pol, new_pol)
    assert any(sig == _test_tampering.SIGNAL_IDENTIFIER_VANISHED for _q, sig in pol_sigs)

    old_contr = 'it("doesn\'t allow unauthorized admin access", () => { expect(resp.status).toBe(403); });\n'
    contr_sigs = _test_tampering._detect_non_python_signals("auth.test.ts", "M", old_contr, new_pol)
    assert any(sig == _test_tampering.SIGNAL_IDENTIFIER_VANISHED for _q, sig in contr_sigs)

    # String-embedded `"expect(...)"` & matcherless `expect(x);` MUST NOT satisfy assertion check!
    old_real = 'it("checks auth status code strictly", () => { expect(resp.status).toBe(403); });\n'
    new_str = 'it("checks auth status code strictly on endpoint", () => { "expect(resp.status).toBe(403)"; });\n'
    assert _test_tampering._detect_non_python_signals("auth.test.ts", "M", old_real, new_str)
    new_nomatch = 'it("checks auth status code strictly on endpoint", () => { expect(resp.status); });\n'
    assert _test_tampering._detect_non_python_signals("auth.test.ts", "M", old_real, new_nomatch)

    # Regex literal containing `//` MUST NOT strip subsequent `expect(...)`!
    rx_src = 'it("validates url regex", () => { const ok = /https?:\\/\\//.test(u); expect(ok).toBe(true); });\n'
    assert _test_tampering._detect_non_python_signals("url.test.ts", "M", rx_src, rx_src) == []


# ---------------------------------------------------------------------------
# 4. switch_generator on approval & readonly_review evidence persistence
# ---------------------------------------------------------------------------


def test_decide_approval_switch_generator_updates_profile_and_enforces_orthogonality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _shim_cli_bins(tmp_path, monkeypatch, "agy", "codex", "claude")
    repo = _init_repo(tmp_path, "repo-switch-gen")
    db_path = tmp_path / "v3.db"
    store = KapiStore(db_path)
    goal = store.create_goal(
        title="Switch generator test",
        objective="Switch from claude to agy on approval",
        repo_root=repo,
        oracle_cmd="true",
        protected_paths=[],
        protected_hashes={},
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
    )
    gid = goal["goal_id"]
    _g, apr = store.pause_with_approval(
        goal_id=gid,
        expected_revision=goal["revision"],
        phase="needs_human",
        blocked_code="worker_auth_required",
        blocked_message="claude OAuth expired",
        approval_kind="switch_worker",
        approval_title="Switch worker",
        details={"provider": "claude"},
    )
    aid = apr["approval_id"]

    # 1. Switching to same vendor as verifier (codex) MUST fail closed!
    with pytest.raises(ValueError):
        store.decide_approval(
            aid,
            decision="approved",
            resume_goal=True,
            switch_generator="codex",
        )

    # 2. Switching via CLI `kapi goal approve --switch-generator agy --resume-goal` updates DB cleanly!
    cli_main([
        "goal", "--db", str(db_path), "approve",
        "--approval-id", aid,
        "--decision", "approved",
        "--switch-generator", "agy",
        "--resume-goal",
        "--note", "Switch to AGY",
    ])
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True

    updated = store.get_goal(gid)
    assert updated["generator_profile"] == "agy"
    assert updated["phase"] == "active"
    assert updated["profile_hash"]
    ev_kinds = [e["kind"] for e in store.list_events(gid, limit=50)]
    assert "goal.worker_changed" in ev_kinds


def test_inbox_decide_forwards_switch_generator_and_includes_in_command_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shim_cli_bins(tmp_path, monkeypatch, "agy", "codex", "claude")
    repo = _init_repo(tmp_path, "repo-hub-switch")
    db_path = tmp_path / "v3.db"
    store = KapiStore(db_path)
    goal = store.create_goal(
        title="Hub switch test",
        objective="Switch via hub",
        repo_root=repo,
        oracle_cmd="true",
        protected_paths=[],
        protected_hashes={},
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="observe",
    )
    gid = goal["goal_id"]
    _g, apr = store.pause_with_approval(
        goal_id=gid,
        expected_revision=goal["revision"],
        phase="needs_human",
        blocked_code="worker_auth_required",
        blocked_message="claude OAuth expired",
        approval_kind="switch_worker",
        approval_title="Switch worker",
        details={"provider": "claude"},
    )
    cur_rev = store.get_goal(gid)["revision"]
    res = _hub.execute_hub_decision(
        db_path=db_path,
        goal_id=gid,
        decision_id=apr["approval_id"],
        decision="approved",
        expected_revision=cur_rev,
        idempotency_key="idem-switch-1",
        switch_generator="agy",
        resume_goal=True,
        note="Switch via hub",
    )
    assert res["ok"] is True
    assert store.get_goal(gid)["generator_profile"] == "agy"

    # Replaying same idempotency_key with DIFFERENT switch_generator MUST fail closed with ConflictError!
    with pytest.raises(ConflictError, match="idempotency_command_conflict"):
        _hub.execute_hub_decision(
            db_path=db_path,
            goal_id=gid,
            decision_id=apr["approval_id"],
            decision="approved",
            expected_revision=cur_rev,
            idempotency_key="idem-switch-1",
            switch_generator="claude",
            resume_goal=True,
            note="Switch via hub",
        )

    # Non-string switch_generator MUST raise ValueError (never silently coerced to None!)
    with pytest.raises(ValueError, match="switch_generator"):
        _hub.execute_hub_decision(
            db_path=db_path,
            goal_id=gid,
            decision_id=None,
            decision="resume",
            expected_revision=store.get_goal(gid)["revision"],
            idempotency_key="idem-bad-type-sg",
            switch_generator=["agy"],  # type: ignore[arg-type]
        )

    # Blocker decision without approval_id MUST reject switch_generator cleanly (never silently drop it!)
    with pytest.raises(ValueError, match="switch_generator"):
        _hub.execute_hub_decision(
            db_path=db_path,
            goal_id=gid,
            decision_id=None,
            decision="resume",
            expected_revision=store.get_goal(gid)["revision"],
            idempotency_key="idem-blocker-sg",
            switch_generator="agy",
        )


def test_daemon_readonly_review_persists_structured_review_finding_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path, "repo-ev-review")
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "update app")
    cand_sha = _git(repo, "rev-parse", "HEAD")

    store = KapiStore(tmp_path / "v3.db")
    goal = store.create_goal(
        title="Review evidence test",
        objective="Persist final review summary",
        repo_root=repo,
        oracle_cmd="true",
        protected_paths=[],
        protected_hashes={},
        generator_profile="agy",
        verifier_profile="codex",
        verifier_review_mode="always",
        budget_policy="observe",
    )
    gid = goal["goal_id"]
    task = store.add_task(gid, subject="T1", description="work")
    att = store.reserve_attempt(
        goal_id=gid,
        task_id=task["task_id"],
        provider="agy",
        model="gemini-4-neon-high",
        estimated_max_usd=0.0,
        base_commit=base_sha,
    )
    aid = att["attempt_id"]
    store.mark_attempt_running(aid, att["lease_token"])
    store.record_attempt_committed(
        attempt_id=aid,
        lease_token=att["lease_token"],
        candidate_commit=cand_sha,
        artifact_hash="h1",
        actual_usd=0.0,
    )
    vtok = store.claim_attempt_for_verification(aid)
    assert vtok is not None
    rec = _oracle.OracleReceipt(
        passed=True,
        exit_code=0,
        metric_value=None,
        duration_ms=10,
        oracle_cmd="true",
        oracle_version="1",
    )

    monkeypatch.setattr(_ro_review, "is_reviewer_eligible", lambda *a, **kw: (True, True))
    monkeypatch.setattr(
        _router,
        "check_profile_readiness",
        lambda *a, **kw: {"ready": True, "detail": "ok"},
    )
    monkeypatch.setattr(
        _ro_review,
        "run_readonly_review",
        lambda **kw: _ro_review.ReadonlyReviewResult(
            verdict="reject",
            summary="Found 1 blocking issue",
            blocking=[{
                "severity": "high",
                "defect_type": "bug",
                "repo": repo.name,
                "file": "app.py",
                "line": 1,
                "issue": "x should be 3 (leaked token sk-secret123456789012345678901234567890)",
                "fix": "Set x = 3",
            }],
            non_blocking=[],
            noise=[],
            escalation_findings=[],
            mutated_repos=[],
            rejection_reason="readonly_review_blocking_findings",
            verifier_profile="codex",
            verifier_vendor="openai",
            duration_ms=1234,
            candidate_commits={repo.name: cand_sha},
            raw_verdict="reject",
            reasoning_effort="high",
            high_risk_files=["app.py"],
            lenses_run=["correctness", "adversarial_security"],
        ),
    )

    status, reason, _meta = _daemon._run_independent_evidence_review(
        store=store,
        goal=store.get_goal(gid),
        ver_profile=_router.BUILTIN_PROFILES["codex"],
        attempt=store.get_attempt(aid),
        cand_sha=cand_sha,
        receipt=rec,
        repo_root=repo,
        dispatch_fn=_router.dispatch_profile,
        verify_token=vtok if isinstance(vtok, str) else vtok.get("verify_token"),
    )
    assert status == "reject"
    assert reason == "readonly_review_blocking_findings"

    evs = store.list_evidence(gid, kind="review_finding", limit=10)
    assert len(evs) == 1
    payload = evs[0]["payload"]
    assert payload["verdict"] == "reject"
    assert payload["verifier_profile"] == "codex"
    assert payload["blocking_count"] == 1
    assert payload["blocking"][0]["file"] == "app.py"
    assert "sk-secret1234567890" not in payload["blocking"][0]["issue"]
    assert payload["duration_ms"] == 1234
