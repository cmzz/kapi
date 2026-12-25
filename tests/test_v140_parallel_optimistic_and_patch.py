"""Tests for Kapi v1.4.0 optimistic wildcard parallelism, wave diagnostics, and rejected-patch archival."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from kapi.v3 import from_spec as _from_spec
from kapi.v3 import host_driver as _host_driver
from kapi.v3 import merge_queue_v3 as _mq
from kapi.v3.store import ConflictError, KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "kapi-par@example.com")
    _git(repo, "config", "user.name", "Kapi Parallel Test")
    (repo / "README.md").write_text("# Demo\nline-1\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8")
    _git(repo, "add", "README.md", "pyproject.toml")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


def _add_spec(repo: Path, change: str, tasks_md: str) -> str:
    cdir = repo / "openspec" / "changes" / change
    sdir = cdir / "specs" / "core"
    sdir.mkdir(parents=True, exist_ok=True)
    (cdir / "proposal.md").write_text(f"# {change}\n\n## Why\nTest parallel worktrees.\n", encoding="utf-8")
    (cdir / "tasks.md").write_text(tasks_md, encoding="utf-8")
    (sdir / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: Parallel\nWorks.\n\n"
        "#### Scenario: ok\n- WHEN run\n- THEN passes\n",
        encoding="utf-8",
    )
    _git(repo, "add", "openspec")
    _git(repo, "commit", "-m", f"add spec {change}")
    return _git(repo, "rev-parse", "HEAD")


def test_optimistic_wildcard_scopes_unlock_4way_parallel_from_spec(tmp_path: Path) -> None:
    repo = tmp_path / "repo-4way"
    _init_repo(repo)
    change = "four-way-wildcard"
    tasks_md = (
        "## 1. Wave 1\n\n"
        "- [ ] 1.1 Add SQL baseline migrations\n"
        "- [ ] 1.2 Add migrate script runner\n"
        "- [ ] 1.3 Add R2 and S3 object store adapters\n"
        "- [ ] 1.4 Add HTML rewriter adapters\n"
    )
    _add_spec(repo, change, tasks_md)
    db_path = tmp_path / "kapi-4way.db"

    # 1. Preview defaults to max_concurrency=4 and exposes parallel wave diagnostics
    prev = _from_spec.launch_from_spec(
        repo_root=repo,
        change=change,
        test_cmd="python3 -c 'print(1)'",
        generator="claude",
        verifier="codex",
        verifier_review="off",
        yes=False,
        db_path=db_path,
        skip_preflight=True,
    )
    assert prev["ok"] is True
    assert prev["preview"]["max_concurrency"] == 4
    assert prev["preview"]["parallelism"]["max_wave_width"] == 4
    assert prev["preview"]["parallelism"]["optimistic_wildcards"] is True
    assert prev["preview"]["parallelism"]["serial_reasons"] == []

    # 2. Launch and check `list_ready_tasks`: ALL 4 wildcard `["."]` tasks selectable in parallel!
    launched = _from_spec.launch_from_spec(
        repo_root=repo,
        change=change,
        test_cmd="python3 -c 'print(1)'",
        generator="claude",
        verifier="codex",
        verifier_review="off",
        yes=True,
        db_path=db_path,
        skip_preflight=True,
    )
    assert launched["ok"] is True
    goal_id = launched["goal"]["goal_id"]
    store = KapiStore(db_path)

    ready = _host_driver.list_ready_tasks(store, goal_id)
    assert ready["max_concurrency"] == 4
    assert ready["optimistic_wildcards"] is True
    assert len(ready["selectable_tasks"]) == 4
    assert ready["blocked_ready_tasks"] == []

    # 3. Checkout ALL 4 concurrently into 4 isolated Git Worktrees!
    checkouts = []
    for item in ready["selectable_tasks"]:
        co = _host_driver.checkout_task(
            store,
            goal_id,
            task_id=item["task_id"],
            worktree_base=tmp_path / "wt",
        )
        assert co["ok"] is True
        checkouts.append(co)
    assert len(checkouts) == 4
    assert len({c["worktree_path"] for c in checkouts}) == 4

    # 4. Each worker edits a distinct file in its own worktree, then submit all 4 through Merge Queue!
    files = [
        ("migrations/001.sql", "CREATE TABLE t(id INT);\n"),
        ("scripts/migrate.mjs", "export const ok = true;\n"),
        ("src/r2.ts", "export const r2 = true;\n"),
        ("src/rewriter.ts", "export const rw = true;\n"),
    ]
    for co, (rel, content) in zip(checkouts, files, strict=True):
        wt = Path(co["worktree_path"])
        target = wt / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    for co in checkouts:
        sub = _host_driver.submit_attempt(
            store,
            goal_id,
            co["attempt_id"],
            co["lease_token"],
        )
        assert sub["ok"] is True, f"submit failed: {sub}"
        assert sub["attempt_status"] == "verified"

    # All 4 files cleanly rebased & promoted onto goal_branch!
    goal = store.get_goal(goal_id)
    tree_files = _git(repo, "ls-tree", "-r", "--name-only", goal["goal_branch"]).splitlines()
    for rel, _ in files:
        assert rel in tree_files


def test_explicit_overlapping_write_scopes_still_serialized_with_diagnostics(tmp_path: Path) -> None:
    repo = tmp_path / "repo-explicit"
    _init_repo(repo)
    change = "explicit-overlap"
    tasks_md = (
        "## 1. Wave 1\n\n"
        "- [ ] 1.1 Auth module write_scope: src/auth\n"
        "- [ ] 1.2 Auth login write_scope: src/auth/login.py\n"
        "- [ ] 1.3 Billing module write_scope: src/billing\n"
    )
    _add_spec(repo, change, tasks_md)
    db_path = tmp_path / "kapi-explicit.db"

    launched = _from_spec.launch_from_spec(
        repo_root=repo,
        change=change,
        test_cmd="python3 -c 'print(1)'",
        generator="claude",
        verifier="codex",
        verifier_review="off",
        yes=True,
        db_path=db_path,
        skip_preflight=True,
    )
    goal_id = launched["goal"]["goal_id"]
    store = KapiStore(db_path)

    # Pure math scopes_disjoint remains strictly False for wildcards
    assert _mq.scopes_disjoint(["."], ["src/auth"]) is False
    assert _mq.scopes_allow_concurrent(["."], ["src/auth"]) is True
    assert _mq.scopes_allow_concurrent(["src/auth"], ["src/auth/login.py"]) is False

    ready = _host_driver.list_ready_tasks(store, goal_id)
    selected_keys = [t["task_key"] for t in ready["selectable_tasks"]]
    assert len(selected_keys) == 2
    assert any("auth-module" in k for k in selected_keys)
    assert any("billing-module" in k for k in selected_keys)
    assert len(ready["blocked_ready_tasks"]) == 1
    assert ready["blocked_ready_tasks"][0]["reason"] == "explicit_write_scope_overlap"

    # Checking out auth-module blocks direct checkout of overlapping auth-login
    auth_tid = ready["selectable_tasks"][0]["task_id"]
    overlap_tid = ready["blocked_ready_tasks"][0]["task_id"]
    _host_driver.checkout_task(store, goal_id, task_id=auth_tid, worktree_base=tmp_path / "wt")
    with pytest.raises(ConflictError):
        _host_driver.checkout_task(store, goal_id, task_id=overlap_tid, worktree_base=tmp_path / "wt")


def test_wildcard_parallel_git_conflict_and_seal_failure_archive_rejected_patches(tmp_path: Path) -> None:
    repo = tmp_path / "repo-conflict"
    _init_repo(repo)
    change = "conflict-and-patch"
    tasks_md = (
        "## 1. Wave 1\n\n"
        "- [ ] 1.1 Update README section A\n"
        "- [ ] 1.2 Update README section B\n"
    )
    _add_spec(repo, change, tasks_md)
    db_path = tmp_path / "kapi-conflict.db"

    launched = _from_spec.launch_from_spec(
        repo_root=repo,
        change=change,
        test_cmd="python3 -c 'print(1)'",
        generator="claude",
        verifier="codex",
        verifier_review="off",
        yes=True,
        db_path=db_path,
        skip_preflight=True,
    )
    goal_id = launched["goal"]["goal_id"]
    store = KapiStore(db_path)

    ready = _host_driver.list_ready_tasks(store, goal_id)
    assert len(ready["selectable_tasks"]) == 2
    co1 = _host_driver.checkout_task(store, goal_id, task_id=ready["selectable_tasks"][0]["task_id"], worktree_base=tmp_path / "wt")
    co2 = _host_driver.checkout_task(store, goal_id, task_id=ready["selectable_tasks"][1]["task_id"], worktree_base=tmp_path / "wt")

    # Both edit the EXACT same line of README.md to force a real Git rebase conflict
    (Path(co1["worktree_path"]) / "README.md").write_text("# Demo\nworker-1-change\n", encoding="utf-8")
    (Path(co2["worktree_path"]) / "README.md").write_text("# Demo\nworker-2-conflicting-change\n", encoding="utf-8")

    # Worker 1 promotes cleanly
    sub1 = _host_driver.submit_attempt(store, goal_id, co1["attempt_id"], co1["lease_token"])
    assert sub1["ok"] is True

    # Worker 2 hits real rebase conflict -> cleanly rejected AND its diff is archived before worktree cleanup!
    sub2 = _host_driver.submit_attempt(store, goal_id, co2["attempt_id"], co2["lease_token"])
    assert sub2["ok"] is False
    assert sub2["archived_patch"] is not None
    patch_file = Path(sub2["archived_patch"])
    assert patch_file.is_file()
    assert stat.S_IMODE(os.stat(patch_file).st_mode) == 0o600
    patch_text = patch_file.read_text(encoding="utf-8")
    assert "worker-2-conflicting-change" in patch_text
    assert not Path(co2["worktree_path"]).exists()

    # Now re-checkout Task 2 and trigger a pre-commit seal failure (tampering protected pyproject.toml)
    co2_retry = _host_driver.checkout_task(
        store, goal_id, task_id=ready["selectable_tasks"][1]["task_id"], worktree_base=tmp_path / "wt"
    )
    (Path(co2_retry["worktree_path"]) / "NEW_FEATURE.txt").write_text("precious work\n", encoding="utf-8")
    (Path(co2_retry["worktree_path"]) / "pyproject.toml").write_text("# tampered\n", encoding="utf-8")

    sub2_seal_fail = _host_driver.submit_attempt(
        store, goal_id, co2_retry["attempt_id"], co2_retry["lease_token"]
    )
    assert sub2_seal_fail["ok"] is False
    assert sub2_seal_fail["archived_patch"] is not None
    seal_patch = Path(sub2_seal_fail["archived_patch"])
    assert seal_patch.is_file()
    assert "precious work" in seal_patch.read_text(encoding="utf-8")


def test_preview_diagnoses_separate_section_wave_barriers(tmp_path: Path) -> None:
    repo = tmp_path / "repo-sections"
    _init_repo(repo)
    change = "section-barriers"
    tasks_md = (
        "## 1. Step A\n\n- [ ] 1.1 Do A\n\n"
        "## 2. Step B\n\n- [ ] 2.1 Do B\n\n"
        "## 3. Step C\n\n- [ ] 3.1 Do C\n"
    )
    _add_spec(repo, change, tasks_md)
    prev = _from_spec.launch_from_spec(
        repo_root=repo,
        change=change,
        test_cmd="python3 -c 'print(1)'",
        generator="claude",
        verifier="codex",
        yes=False,
        skip_preflight=True,
    )
    par = prev["preview"]["parallelism"]
    assert par["max_wave_width"] == 1
    assert any("each_task_in_separate_section_wave_barrier" in r for r in par["serial_reasons"])
