"""Tests for Kapi v3.2.0: 0-token `kapi pulse` / MCP `kapi_project_pulse`,
fresh-base `kapi start`, gate-verified `kapi land`, and `from_spec`/`gate` freshness guards.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from kapi.cli import main as cli_main
from kapi.v3 import from_spec as _from_spec
from kapi.v3 import gate as _gate
from kapi.v3 import gate_format as _gate_format
from kapi.v3 import lifecycle as _lifecycle
from kapi.v3 import mcp_server as _mcp_server


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_origin(tmp_path: Path, name: str = "demo-repo") -> tuple[Path, Path]:
    """Create a bare `origin` remote and a local clone on `main` with initial commit."""
    origin = tmp_path / f"{name}.git"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(origin)], check=True, capture_output=True)

    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.name", "Kapi Test")
    _git(repo, "config", "user.email", "kapi-test@example.com")
    _git(repo, "remote", "add", "origin", str(origin))

    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "test_app.py").write_text("from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "push", "-u", "origin", "main")
    return repo, origin


def _push_upstream_commit(tmp_path: Path, origin: Path, filename: str, content: str, message: str) -> str:
    """Push a new commit directly to bare `origin` from a separate clone so local `main` falls behind."""
    other = tmp_path / f"upstream-clone-{abs(hash((filename, message))) % 100000}"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
    _git(other, "config", "user.name", "Upstream Dev")
    _git(other, "config", "user.email", "upstream@example.com")
    (other / filename).write_text(content, encoding="utf-8")
    _git(other, "add", filename)
    _git(other, "commit", "-m", message)
    _git(other, "push", "-q", "origin", "main")
    return _git(other, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# 1. `kapi pulse` — Cross-worktree situational awareness
# ---------------------------------------------------------------------------


def test_project_pulse_surfaces_sibling_worktrees_branches_openspec_and_gate_receipts(tmp_path: Path) -> None:
    repo, origin = _init_repo_with_origin(tmp_path, "luna-demo")
    gate_db = tmp_path / "gate_sessions.db"

    # Create a sibling worktree with an unmerged feature commit and a passing gate receipt
    wt_wechat = tmp_path / "luna-demo-wechat"
    _git(repo, "worktree", "add", "-b", "feat/wechat-channel", str(wt_wechat), "main")
    (wt_wechat / "wechat.py").write_text("CHANNEL = 'wechat'\n", encoding="utf-8")
    _git(wt_wechat, "add", "wechat.py")
    _git(wt_wechat, "commit", "-m", "feat: add wechat channel")

    gate_res = _gate.run_gate(
        wt_wechat,
        test_cmd=f"{sys.executable} -c \"import wechat; assert wechat.CHANNEL == 'wechat'\"",
        review_engine="off",
        gate_db_path=gate_db,
    )
    assert gate_res["passed"] is True
    assert gate_res["merge_eligible"] is True

    # Add an active OpenSpec change in main
    chg_dir = repo / "openspec" / "changes" / "wechat-bot"
    chg_dir.mkdir(parents=True)
    (chg_dir / "tasks.md").write_text("- [ ] 1.1 Add webhook handler\n", encoding="utf-8")

    # Push an upstream commit and fetch so main is behind origin/main
    _push_upstream_commit(tmp_path, origin, "UPSTREAM.md", "hello\n", "docs: upstream update")
    _git(repo, "fetch", "origin")

    pulse = _lifecycle.build_project_pulse(repo, gate_db_path=gate_db)
    assert pulse["ok"] is True
    assert pulse["base_branch"] == "main"
    assert pulse["base_freshness"]["behind"] == 1
    assert any(w["branch"] == "feat/wechat-channel" and w["name"] == "luna-demo-wechat" for w in pulse["worktrees"])
    assert any(b["branch"] == "feat/wechat-channel" and not b["merged_into_base"] for b in pulse["recent_branches"])
    assert "wechat-bot" in pulse["active_openspec_changes"]
    assert any(g["repo_name"] == "luna-demo-wechat" and g["merge_eligible"] for g in pulse["recent_gate_runs"])
    assert any("behind" in h for h in pulse["hints"])
    assert any("ready to land" in h.lower() for h in pulse["hints"])

    md = _lifecycle.format_pulse_markdown(pulse)
    assert "# Kapi Project Pulse" in md
    assert "luna-demo-wechat" in md
    assert "feat/wechat-channel" in md
    assert "wechat-bot" in md
    assert "BEHIND 1" in md


# ---------------------------------------------------------------------------
# 2. `kapi start` — Fresh-base pull & isolated worktree creation
# ---------------------------------------------------------------------------


def test_start_workspace_fetches_fast_forwards_base_and_creates_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, origin = _init_repo_with_origin(tmp_path, "proj-start")
    telem_dir = tmp_path / "telemetry"
    monkeypatch.setenv("KAPI_TELEMETRY_ROOT", str(telem_dir))

    upstream_sha = _push_upstream_commit(tmp_path, origin, "README.md", "v2\n", "chore: upstream v2")
    local_before = _git(repo, "rev-parse", "main")
    assert local_before != upstream_sha

    res = _lifecycle.start_workspace(repo, branch_name="feat/payments")
    assert res["ok"] is True
    assert res["dry_run"] is False
    assert res["sync"]["fetched"] is True
    assert res["sync"]["base_updated"] is True
    assert res["sync"]["before_sha"] == local_before
    assert res["sync"]["after_sha"] == upstream_sha
    assert res["base_sha"] == upstream_sha

    wt_path = Path(res["worktree_path"])
    assert wt_path.is_dir()
    assert (wt_path / "README.md").read_text(encoding="utf-8") == "v2\n"
    assert _git(wt_path, "rev-parse", "HEAD") == upstream_sha
    assert _git(repo, "rev-parse", "main") == upstream_sha

    events_file = telem_dir / "events.ndjson"
    assert events_file.is_file()
    rows = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("kind") == "workspace.started" and r.get("branch") == "feat/payments" for r in rows)


def test_start_workspace_fails_closed_on_dirty_or_diverged_base_or_bad_paths(tmp_path: Path) -> None:
    repo, origin = _init_repo_with_origin(tmp_path, "proj-guard")
    _push_upstream_commit(tmp_path, origin, "upstream.txt", "remote\n", "remote change")

    # 1. Dirty base blocks fast-forward
    (repo / "dirty.txt").write_text("wip\n", encoding="utf-8")
    with pytest.raises(ValueError, match="base_worktree_dirty"):
        _lifecycle.start_workspace(repo, branch_name="feat/clean-only")
    (repo / "dirty.txt").unlink()

    # 2. Diverged base blocks fast-forward
    (repo / "local.txt").write_text("local\n", encoding="utf-8")
    _git(repo, "add", "local.txt")
    _git(repo, "commit", "-m", "local diverged commit")
    with pytest.raises(ValueError, match="base_branch_diverged"):
        _lifecycle.start_workspace(repo, branch_name="feat/diverged")

    # 3. Protected or invalid branch names rejected
    with pytest.raises(ValueError, match="invalid_start_branch"):
        _lifecycle.start_workspace(repo, branch_name="main")
    with pytest.raises(ValueError, match="invalid_start_branch"):
        _lifecycle.start_workspace(repo, branch_name="--evil")

    # 4. Path inside main repo rejected
    with pytest.raises(ValueError, match="worktree_path_must_be_outside_existing_worktrees"):
        _lifecycle.start_workspace(repo, branch_name="feat/nested", worktree_path=repo / "subwt", pull_base=False)

    # 5. Dry-run does not mutate git state
    dry = _lifecycle.start_workspace(repo, branch_name="feat/dry", dry_run=True)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert not Path(dry["worktree_path"]).exists()


# ---------------------------------------------------------------------------
# 3. `kapi land` — Gate-verified merge, cleanup, conflict abort, push guard
# ---------------------------------------------------------------------------


def test_land_branch_enforces_gate_receipt_merges_cleans_up_and_never_pushes_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, origin = _init_repo_with_origin(tmp_path, "proj-land")
    gate_db = tmp_path / "gate_sessions.db"
    telem_dir = tmp_path / "telemetry-land"
    monkeypatch.setenv("KAPI_TELEMETRY_ROOT", str(telem_dir))

    started = _lifecycle.start_workspace(repo, branch_name="feat/new-api", gate_db_path=gate_db)
    wt = Path(started["worktree_path"])
    (wt / "api.py").write_text("API_VERSION = 2\n", encoding="utf-8")
    _git(wt, "add", "api.py")
    _git(wt, "commit", "-m", "feat: add api module")

    # 1. Fail-closed without a passing gate receipt
    unverified = _lifecycle.land_branch(wt, gate_db_path=gate_db)
    assert unverified["ok"] is False
    assert unverified["landed"] is False
    assert unverified["rejection_reason"] == "land_gate_receipt_missing"

    # 2. Dirty target worktree rejected
    (wt / "scratch.tmp").write_text("dirty\n", encoding="utf-8")
    dirty_res = _lifecycle.land_branch(wt, gate_db_path=gate_db)
    assert dirty_res["ok"] is False
    assert dirty_res["rejection_reason"] == "target_worktree_dirty"
    (wt / "scratch.tmp").unlink()

    # 3. Run real `kapi gate` on sibling worktree (produces merge_eligible=True receipt)
    gres = _gate.run_gate(
        wt,
        test_cmd=f"{sys.executable} -c \"import api; assert api.API_VERSION == 2\"",
        review_engine="off",
        gate_db_path=gate_db,
    )
    assert gres["passed"] is True
    assert gres["merge_eligible"] is True

    # 4. Upstream moves forward non-conflictingly -> `land` must sync base first, merge, clean worktree & branch, NOT push!
    upstream_sha = _push_upstream_commit(tmp_path, origin, "CHANGELOG.md", "v1\n", "docs: changelog")
    origin_before_land = _git(origin, "rev-parse", "main")
    assert origin_before_land == upstream_sha

    landed = _lifecycle.land_branch(wt, gate_db_path=gate_db)
    assert landed["ok"] is True
    assert landed["landed"] is True
    assert landed["sync"]["base_updated"] is True
    assert landed["strategy"] == "merge"
    assert landed["pushed"] is False
    assert landed["branch_deleted"] is True
    assert landed["worktree_removed"] == str(wt)
    assert not wt.exists()
    assert (repo / "api.py").is_file()
    assert (repo / "CHANGELOG.md").is_file()
    # Origin was NOT pushed because push=False by default!
    assert _git(origin, "rev-parse", "main") == origin_before_land
    # Feature branch ref was deleted
    branches = _git(repo, "branch", "--list", "feat/new-api")
    assert branches == ""

    events = [json.loads(line) for line in (telem_dir / "events.ndjson").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("kind") == "workspace.landed" and r.get("branch") == "feat/new-api" and r.get("gate_verified") for r in events)


def test_land_branch_conflict_auto_aborts_cleanly_and_supports_squash_push_and_already_merged(tmp_path: Path) -> None:
    repo, origin = _init_repo_with_origin(tmp_path, "proj-conflict")
    gate_db = tmp_path / "gate_sessions.db"

    # Case A: Merge conflict must auto-abort leaving base worktree completely clean!
    s_conf = _lifecycle.start_workspace(repo, branch_name="feat/conflict", gate_db_path=gate_db)
    wt_conf = Path(s_conf["worktree_path"])
    (wt_conf / "app.py").write_text("def add(a, b):\n    return a + b + 100\n", encoding="utf-8")
    _git(wt_conf, "add", "app.py")
    _git(wt_conf, "commit", "-m", "feat: conflicting change")

    _push_upstream_commit(tmp_path, origin, "app.py", "def add(a, b):\n    return a + b + 200\n", "upstream conflicting change")

    conf_res = _lifecycle.land_branch(wt_conf, require_gate=False, gate_db_path=gate_db)
    assert conf_res["ok"] is False
    assert conf_res["landed"] is False
    assert conf_res["rejection_reason"] == "merge_conflict"
    assert "app.py" in conf_res["conflict_files"]
    assert _git(repo, "status", "--porcelain") == ""

    # Clean up conflicted worktree before next cases
    _git(repo, "worktree", "remove", "--force", str(wt_conf))
    _git(repo, "branch", "-D", "feat/conflict")

    # Case B: Squash strategy + explicit push=True
    s_sq = _lifecycle.start_workspace(repo, branch_name="feat/squash-me", gate_db_path=gate_db)
    wt_sq = Path(s_sq["worktree_path"])
    (wt_sq / "f1.txt").write_text("one\n", encoding="utf-8")
    _git(wt_sq, "add", "f1.txt")
    _git(wt_sq, "commit", "-m", "commit 1")
    (wt_sq / "f2.txt").write_text("two\n", encoding="utf-8")
    _git(wt_sq, "add", "f2.txt")
    _git(wt_sq, "commit", "-m", "commit 2")

    sq_res = _lifecycle.land_branch(wt_sq, strategy="squash", require_gate=False, push=True, gate_db_path=gate_db)
    assert sq_res["ok"] is True
    assert sq_res["landed"] is True
    assert sq_res["strategy"] == "squash"
    assert sq_res["pushed"] is True
    assert sq_res["branch_deleted"] is True
    assert not wt_sq.exists()
    assert _git(origin, "rev-parse", "main") == sq_res["merged_sha"]

    # Case C: Already-merged worktree cleans up cleanly even with require_gate=True
    s_am = _lifecycle.start_workspace(repo, branch_name="feat/already-in", gate_db_path=gate_db)
    wt_am = Path(s_am["worktree_path"])
    am_res = _lifecycle.land_branch(wt_am, require_gate=True, gate_db_path=gate_db)
    assert am_res["ok"] is True
    assert am_res["already_merged"] is True
    assert am_res["branch_deleted"] is True
    assert not wt_am.exists()

    # Case D: Single-worktree branch (checked out directly in main_wt) lands without removing main_wt
    _git(repo, "checkout", "-b", "feat/in-main-wt")
    (repo / "single.txt").write_text("ok\n", encoding="utf-8")
    _git(repo, "add", "single.txt")
    _git(repo, "commit", "-m", "feat: single worktree branch")
    sw_res = _lifecycle.land_branch(repo, require_gate=False, gate_db_path=gate_db)
    assert sw_res["ok"] is True
    assert sw_res["landed"] is True
    assert sw_res["worktree_removed"] is None
    assert sw_res["branch_deleted"] is True
    assert repo.is_dir()
    assert _git(repo, "symbolic-ref", "--short", "HEAD") == "main"


# ---------------------------------------------------------------------------
# 4. `from_spec` & `gate` Base-Freshness Awareness
# ---------------------------------------------------------------------------


def test_from_spec_warns_when_base_behind_remote_and_sync_base_updates_it(tmp_path: Path) -> None:
    repo, origin = _init_repo_with_origin(tmp_path, "proj-spec")
    chg = repo / "openspec" / "changes" / "demo-fresh"
    spec_dir = chg / "specs" / "core"
    spec_dir.mkdir(parents=True)
    (chg / "proposal.md").write_text("# Demo\n\n## Why\nTest base sync.\n\n## What Changes\n- Update app\n", encoding="utf-8")
    (spec_dir / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: Add numbers\nSystem SHALL add numbers.\n\n#### Scenario: Basic add\n- **WHEN** adding 1 and 2\n- **THEN** result is 3\n",
        encoding="utf-8",
    )
    (chg / "tasks.md").write_text("- [ ] 1.1 Update app\n", encoding="utf-8")
    _git(repo, "add", "openspec")
    _git(repo, "commit", "-m", "chore: add openspec")
    _git(repo, "push", "origin", "main")

    upstream_sha = _push_upstream_commit(tmp_path, origin, "UPSTREAM_NOTE.md", "new\n", "docs: upstream note")
    _git(repo, "fetch", "origin")

    prev = _from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-fresh",
        test_cmd=f"{sys.executable} -c \"assert True\"",
        protected_paths=["test_app.py"],
        skip_preflight=True,
        yes=False,
    )
    assert prev["ok"] is True
    assert any(w.get("code") == "base_branch_behind_remote" and w.get("behind_commits") == 1 for w in prev["warnings"])

    synced = _from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-fresh",
        test_cmd=f"{sys.executable} -c \"assert True\"",
        protected_paths=["test_app.py"],
        skip_preflight=True,
        sync_base=True,
        yes=False,
    )
    assert synced["ok"] is True
    assert synced["preview"]["base_sha"] == upstream_sha
    assert synced["preview"]["base_sync"]["base_updated"] is True
    assert not any(w.get("code") == "base_branch_behind_remote" for w in synced["warnings"])


def test_gate_attaches_base_behind_remote_and_markdown_renders_warning(tmp_path: Path) -> None:
    repo, origin = _init_repo_with_origin(tmp_path, "proj-gate-fresh")
    gate_db = tmp_path / "gate.db"

    _git(repo, "checkout", "-b", "feat/work")
    (repo / "work.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", "work.py")
    _git(repo, "commit", "-m", "feat: work")

    _push_upstream_commit(tmp_path, origin, "UP.md", "up\n", "upstream")
    _git(repo, "fetch", "origin")

    res = _gate.run_gate(
        repo,
        test_cmd=f"{sys.executable} -c \"assert True\"",
        review_engine="off",
        gate_db_path=gate_db,
    )
    assert res["passed"] is True
    assert res.get("base_behind_remote") == 1
    md = _gate_format.format_gate_markdown(res)
    assert "Base Freshness Warning" in md


# ---------------------------------------------------------------------------
# 5. MCP `kapi_project_pulse` & CLI `kapi pulse` / `start` / `land`
# ---------------------------------------------------------------------------


def test_mcp_project_pulse_respects_5_tool_default_and_readonly_gate_mode(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path, "proj-mcp-pulse")

    # Default MCP stays strictly at 5 core tools
    assert len(_mcp_server.TOOLS) == 5
    default_list = _mcp_server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert default_list is not None
    default_names = {t["name"] for t in default_list["result"]["tools"]}
    assert len(default_names) == 5
    assert "kapi_project_pulse" not in default_names

    # `--gate` exposes kapi_project_pulse; `--readonly --gate` exposes read-only pulse & gate_status (forbids gate_run)
    ro_list = _mcp_server.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        readonly=True,
        include_gate=True,
    )
    assert ro_list is not None
    ro_names = {t["name"] for t in ro_list["result"]["tools"]}
    assert "kapi_project_pulse" in ro_names
    assert "kapi_gate_status" in ro_names
    assert "kapi_gate_run" not in ro_names

    call_json = _mcp_server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "kapi_project_pulse", "arguments": {"repo_root": str(repo), "format": "json"}},
        },
        readonly=True,
        include_gate=True,
    )
    assert call_json is not None
    payload = json.loads(call_json["result"]["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["repo_name"] == "proj-mcp-pulse"

    call_md = _mcp_server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "kapi_project_pulse", "arguments": {"repo_root": str(repo), "format": "markdown"}},
        },
        include_gate=True,
    )
    assert call_md is not None
    assert "# Kapi Project Pulse" in call_md["result"]["content"][0]["text"]


def test_cli_pulse_start_and_land_smoke(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, _ = _init_repo_with_origin(tmp_path, "proj-cli")

    cli_main(["pulse", "--repo", str(repo), "--format", "markdown"])
    out_p = capsys.readouterr().out
    assert "# Kapi Project Pulse" in out_p
    assert "proj-cli" in out_p

    cli_main(["start", "feat/cli-wt", "--repo", str(repo), "--dry-run"])
    out_s: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert out_s["ok"] is True
    assert out_s["dry_run"] is True
    assert out_s["branch"] == "feat/cli-wt"

    cli_main(["start", "feat/cli-real", "--repo", str(repo)])
    out_sr: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert out_sr["ok"] is True
    wt_real = Path(out_sr["worktree_path"])
    assert wt_real.is_dir()

    cli_main(["land", "--repo", str(wt_real), "--dry-run", "--skip-gate-check"])
    out_ld: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert out_ld["ok"] is True
    assert out_ld["dry_run"] is True
    assert out_ld["target_branch"] == "feat/cli-real"

    cli_main(["land", "--repo", str(wt_real), "--skip-gate-check"])
    out_l: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert out_l["ok"] is True
    assert out_l["landed"] is True
    assert not wt_real.exists()


# ---------------------------------------------------------------------------
# 6. Adversarial Security & Atomicity Regressions (Buro + Codex Audit)
# ---------------------------------------------------------------------------


def test_land_rejects_narrowed_base_receipt_and_shadowed_newer_gate_failure(tmp_path: Path) -> None:
    """Buro P0-1 & P1-1: narrowed `--base HEAD~1` receipt and newer failing run on same head_sha must fail closed."""
    repo, _ = _init_repo_with_origin(tmp_path, "proj-sec-gate")
    gate_db = tmp_path / "gate_sec.db"

    started = _lifecycle.start_workspace(repo, branch_name="feat/two-commits", gate_db_path=gate_db)
    wt = Path(started["worktree_path"])
    (wt / "c1.py").write_text("C1 = 1\n", encoding="utf-8")
    _git(wt, "add", "c1.py")
    _git(wt, "commit", "-m", "commit 1")
    (wt / "c2.py").write_text("C2 = 2\n", encoding="utf-8")
    _git(wt, "add", "c2.py")
    _git(wt, "commit", "-m", "commit 2")

    # Narrowed `--base HEAD~1` only verifies commit 2 -> MUST NOT satisfy land into `main`!
    narrow = _gate.run_gate(
        wt,
        base_ref="HEAD~1",
        test_cmd=f"{sys.executable} -c \"assert True\"",
        review_engine="off",
        gate_db_path=gate_db,
    )
    assert narrow["passed"] is True
    assert narrow["merge_eligible"] is True

    rej_narrow = _lifecycle.land_branch(wt, require_gate=True, dry_run=True, gate_db_path=gate_db)
    assert rej_narrow["ok"] is False
    assert rej_narrow["rejection_reason"] == "land_gate_receipt_missing"

    # Full base (`main`) passes -> eligible
    full_pass = _gate.run_gate(
        wt,
        base_ref="main",
        test_cmd=f"{sys.executable} -c \"assert True\"",
        review_engine="off",
        gate_db_path=gate_db,
    )
    assert full_pass["passed"] is True
    ok_dry = _lifecycle.land_branch(wt, require_gate=True, dry_run=True, gate_db_path=gate_db)
    assert ok_dry["ok"] is True

    # Newer FAILING run on the exact same head_sha MUST override the older passing run!
    newer_fail = _gate.run_gate(
        wt,
        base_ref="main",
        test_cmd=f"{sys.executable} -c \"assert False\"",
        review_engine="off",
        gate_db_path=gate_db,
    )
    assert newer_fail["passed"] is False
    rej_shadowed = _lifecycle.land_branch(wt, require_gate=True, dry_run=True, gate_db_path=gate_db)
    assert rej_shadowed["ok"] is False
    assert rej_shadowed["rejection_reason"] == "land_gate_receipt_missing"


def test_start_rejects_dirty_base_when_equal_ahead_or_originless_and_pulse_does_not_touch_index(tmp_path: Path) -> None:
    """Codex P1-01 & P1-06 / Buro P1-5: dirty base fails closed even when equal/ahead/originless; pulse never rewrites git index."""
    # 1. Equal to origin
    repo, _ = _init_repo_with_origin(tmp_path, "proj-dirty-eq")
    (repo / "wip.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(ValueError, match="base_worktree_dirty"):
        _lifecycle.start_workspace(repo, branch_name="feat/eq-dirty")
    (repo / "wip.txt").unlink()

    # 2. Ahead of origin
    (repo / "ahead.txt").write_text("ahead\n", encoding="utf-8")
    _git(repo, "add", "ahead.txt")
    _git(repo, "commit", "-m", "local ahead")
    (repo / "wip2.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(ValueError, match="base_worktree_dirty"):
        _lifecycle.start_workspace(repo, branch_name="feat/ahead-dirty")
    (repo / "wip2.txt").unlink()

    # 3. Originless repo
    local_only = tmp_path / "proj-no-origin"
    local_only.mkdir()
    _git(local_only, "init", "--initial-branch=main")
    _git(local_only, "config", "user.name", "Test")
    _git(local_only, "config", "user.email", "t@example.com")
    (local_only / "a.txt").write_text("a\n", encoding="utf-8")
    _git(local_only, "add", "a.txt")
    _git(local_only, "commit", "-m", "init")
    (local_only / "dirty.txt").write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="base_worktree_dirty"):
        _lifecycle.start_workspace(local_only, branch_name="feat/no-origin-dirty")
    (local_only / "dirty.txt").unlink()

    # 4. Pulse must NEVER mutate sibling `.git/index` mtime or contents (`--no-optional-locks` / `GIT_OPTIONAL_LOCKS=0`)
    started = _lifecycle.start_workspace(repo, branch_name="feat/ro-index")
    wt = Path(started["worktree_path"])
    git_dir_s = _git(wt, "rev-parse", "--git-dir")
    idx_file = (wt / git_dir_s / "index") if not Path(git_dir_s).is_absolute() else (Path(git_dir_s) / "index")
    # Touch tracked file mtime without changing contents — without --no-optional-locks, `git status` rewrites index!
    import os

    st_before = idx_file.stat()
    bytes_before = idx_file.read_bytes()
    app_f = wt / "app.py"
    os.utime(app_f, (st_before.st_atime + 10, st_before.st_mtime + 10))

    pulse = _lifecycle.build_project_pulse(repo)
    assert pulse["ok"] is True
    st_after = idx_file.stat()
    assert st_after.st_mtime_ns == st_before.st_mtime_ns
    assert idx_file.read_bytes() == bytes_before


def test_land_cwd_relocation_missing_origin_push_bare_repo_and_mcp_days_clamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Buro P1-3, P1-4, P1-6, P2-1: CWD inside removed wt relocates safely; --push without origin fails; bare repo handled; huge days clamped."""
    # 1. Local-only repo: land from INSIDE target worktree CWD + explicit push=True must fail-closed with remote_origin_not_found
    repo = tmp_path / "proj-local-land"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "t@example.com")
    (repo / "f.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-m", "init")

    started = _lifecycle.start_workspace(repo, branch_name="feat/cwd-test")
    wt = Path(started["worktree_path"])
    (wt / "new.txt").write_text("ok\n", encoding="utf-8")
    _git(wt, "add", "new.txt")
    _git(wt, "commit", "-m", "feat: new")

    monkeypatch.chdir(wt)
    res = _lifecycle.land_branch(Path("."), require_gate=False, push=True)
    assert res["landed"] is True
    assert res["ok"] is False
    assert res["pushed"] is False
    assert res["push_error"] == "remote_origin_not_found"
    assert res["worktree_removed"] == str(wt)
    assert res["next_command"] == f"cd {repo}"
    assert Path.cwd().resolve() == repo.resolve()

    # 2. Bare repo + linked worktree topology
    bare = tmp_path / "bare-repo.git"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True)
    _git(seed, "config", "user.name", "Test")
    _git(seed, "config", "user.email", "t@example.com")
    (seed / "a.txt").write_text("a\n", encoding="utf-8")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-m", "init")
    _git(seed, "push", "-q", "origin", "main")

    bare_wt = tmp_path / "bare-feat"
    _git(bare, "worktree", "add", "-b", "feat/bare-work", str(bare_wt), "main")
    bpulse = _lifecycle.build_project_pulse(bare_wt)
    assert bpulse["ok"] is True
    bare_entry = next(w for w in bpulse["worktrees"] if w["is_main"])
    assert bare_entry["bare"] is True
    assert bare_entry["dirty_count"] == 0

    bland = _lifecycle.land_branch(bare_wt, require_gate=False)
    assert bland["ok"] is False
    assert bland["rejection_reason"] == "base_branch_not_checked_out_in_bare_repo"

    # 3. MCP kapi_project_pulse with huge days does not overflow
    huge_call = _mcp_server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "kapi_project_pulse", "arguments": {"repo_root": str(repo), "days": 10**308}},
        },
        include_gate=True,
    )
    assert huge_call is not None
    assert "result" in huge_call
    assert json.loads(huge_call["result"]["content"][0]["text"])["ok"] is True


def test_land_handles_merge_timeout_and_gate_does_not_flag_feature_branch_as_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P1-05 & Buro P1-7: merge timeout returns merge_timeout cleanly; gate ignores feature branch on non-main repos."""
    # 1. Timeout during merge triggers cleanup and returns merge_timeout cleanly
    repo, _ = _init_repo_with_origin(tmp_path, "proj-timeout")
    started = _lifecycle.start_workspace(repo, branch_name="feat/slow-merge")
    wt = Path(started["worktree_path"])
    (wt / "m.txt").write_text("m\n", encoding="utf-8")
    _git(wt, "add", "m.txt")
    _git(wt, "commit", "-m", "feat: m")

    real_git_out = _lifecycle._git_out

    def _fake_git_out(r: Path, args: list[str], *, timeout: int = 60, read_only: bool = False) -> tuple[int, str, str]:
        if args and args[0] == "merge":
            raise subprocess.TimeoutExpired(cmd=["git", "merge"], timeout=timeout)
        return real_git_out(r, args, timeout=timeout, read_only=read_only)

    monkeypatch.setattr(_lifecycle, "_git_out", _fake_git_out)
    t_res = _lifecycle.land_branch(wt, require_gate=False)
    assert t_res["ok"] is False
    assert t_res["rejection_reason"] == "merge_timeout"
    assert _git(repo, "status", "--porcelain") == ""

    # 2. Gate on a `develop`-only repo with a feature branch behind origin/feat does NOT report feature lag as base lag
    dev_origin = tmp_path / "dev-repo.git"
    subprocess.run(["git", "init", "--bare", "--initial-branch=develop", str(dev_origin)], check=True, capture_output=True)
    dev_repo = tmp_path / "dev-repo"
    dev_repo.mkdir()
    _git(dev_repo, "init", "--initial-branch=develop")
    _git(dev_repo, "config", "user.name", "Test")
    _git(dev_repo, "config", "user.email", "t@example.com")
    _git(dev_repo, "remote", "add", "origin", str(dev_origin))
    (dev_repo / "d.py").write_text("D = 1\n", encoding="utf-8")
    _git(dev_repo, "add", "d.py")
    _git(dev_repo, "commit", "-m", "init develop")
    _git(dev_repo, "push", "-u", "origin", "develop")
    _git(dev_repo, "checkout", "-b", "feat/sub")
    (dev_repo / "s.py").write_text("S = 1\n", encoding="utf-8")
    _git(dev_repo, "add", "s.py")
    _git(dev_repo, "commit", "-m", "feat: sub")

    gres = _gate.run_gate(
        dev_repo,
        base_ref="HEAD~1",
        test_cmd=f"{sys.executable} -c \"assert True\"",
        review_engine="off",
        gate_db_path=tmp_path / "dev_gate.db",
    )
    assert gres["passed"] is True
    assert "base_behind_remote" not in gres


def test_round2_regressions_squash_keep_wt_ignored_env_preexisting_merge_and_removed_wt_failure(tmp_path: Path) -> None:
    """Buro P1-R2-1 + Codex P1-01..06: squash keep-worktree, ignored .env guard, pre-existing MERGE_HEAD, mergeOptions=--no-commit, removed-worktree failure."""
    repo, _ = _init_repo_with_origin(tmp_path, "proj-r2")
    gate_db = tmp_path / "gate_r2.db"

    # 1. Squash with cleanup_worktree=False must NOT delete still-checked-out branch (preserves valid HEAD!)
    s1 = _lifecycle.start_workspace(repo, branch_name="feat/sq-keep", gate_db_path=gate_db)
    wt1 = Path(s1["worktree_path"])
    (wt1 / "sq1.txt").write_text("one\n", encoding="utf-8")
    _git(wt1, "add", "sq1.txt")
    _git(wt1, "commit", "-m", "feat: sq1")

    r1 = _lifecycle.land_branch(wt1, strategy="squash", require_gate=False, cleanup_worktree=False, delete_branch=True)
    assert r1["ok"] is True
    assert r1["landed"] is True
    assert r1["branch_deleted"] is False
    assert any("branch_delete_skipped_checked_out" in w for w in r1.get("warnings") or [])
    # Surviving worktree HEAD must remain valid (NOT broken unborn ref!)
    assert len(_git(wt1, "rev-parse", "HEAD")) == 40
    _git(repo, "worktree", "remove", "--force", str(wt1))
    _git(repo, "branch", "-D", "feat/sq-keep")

    # 2. Ignored user file (`.env`) prevents silent deletion of worktree
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "chore: ignore .env")
    s2 = _lifecycle.start_workspace(repo, branch_name="feat/has-env", gate_db_path=gate_db)
    wt2 = Path(s2["worktree_path"])
    (wt2 / "feat2.txt").write_text("two\n", encoding="utf-8")
    _git(wt2, "add", "feat2.txt")
    _git(wt2, "commit", "-m", "feat: two")
    (wt2 / ".env").write_text("SECRET=1\n", encoding="utf-8")

    r2 = _lifecycle.land_branch(wt2, require_gate=False)
    assert r2["ok"] is True
    assert r2["landed"] is True
    assert r2["worktree_removed"] is None
    assert (wt2 / ".env").is_file()
    assert any("worktree_remove_skipped_ignored_files" in w and ".env" in w for w in r2.get("warnings") or [])
    (wt2 / ".env").unlink()
    _git(repo, "worktree", "remove", str(wt2))
    _git(repo, "branch", "-d", "feat/has-env")

    # 3. Pre-existing MERGE_HEAD on base_wt is rejected fail-closed and NEVER aborted
    s3 = _lifecycle.start_workspace(repo, branch_name="feat/pre-merge", gate_db_path=gate_db)
    wt3 = Path(s3["worktree_path"])
    (wt3 / "m3.txt").write_text("three\n", encoding="utf-8")
    _git(wt3, "add", "m3.txt")
    _git(wt3, "commit", "-m", "feat: three")
    merge_head_file = repo / ".git" / "MERGE_HEAD"
    merge_head_file.write_text(_git(wt3, "rev-parse", "HEAD") + "\n", encoding="utf-8")
    r3 = _lifecycle.land_branch(wt3, require_gate=False)
    assert r3["ok"] is False
    assert r3["rejection_reason"] == "base_worktree_git_operation_in_progress"
    assert merge_head_file.is_file()
    merge_head_file.unlink()

    # 4. branch.main.mergeOptions=--no-commit still lands cleanly via explicit `--commit`
    _git(repo, "config", "branch.main.mergeOptions", "--no-commit")
    r3_ok = _lifecycle.land_branch(wt3, strategy="merge", require_gate=False)
    assert r3_ok["ok"] is True
    assert r3_ok["landed"] is True
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    _git(repo, "config", "--unset", "branch.main.mergeOptions")

    # 5. Newer failed gate run on a sibling worktree that is later removed STILL blocks older passing receipt
    s4 = _lifecycle.start_workspace(repo, branch_name="feat/wt-removed-fail", gate_db_path=gate_db)
    wt4 = Path(s4["worktree_path"])
    (wt4 / "f4.txt").write_text("four\n", encoding="utf-8")
    _git(wt4, "add", "f4.txt")
    _git(wt4, "commit", "-m", "feat: four")
    f4_sha = _git(wt4, "rev-parse", "HEAD")

    g_pass = _gate.run_gate(wt4, base_ref="main", test_cmd=f"{sys.executable} -c \"assert True\"", review_engine="off", gate_db_path=gate_db)
    assert g_pass["passed"] is True

    # Detached sibling worktree at exact same commit records a newer FAILED gate run, then is removed
    wt4_tmp = tmp_path / "proj-r2-detached-check"
    _git(repo, "worktree", "add", "--detach", str(wt4_tmp), f4_sha)
    g_fail = _gate.run_gate(wt4_tmp, base_ref="main", test_cmd=f"{sys.executable} -c \"assert False\"", review_engine="off", gate_db_path=gate_db)
    assert g_fail["passed"] is False
    _git(repo, "worktree", "remove", "--force", str(wt4_tmp))

    r4 = _lifecycle.land_branch(wt4, require_gate=True, dry_run=True, gate_db_path=gate_db)
    assert r4["ok"] is False
    assert r4["rejection_reason"] == "land_gate_receipt_missing"


