"""Slice 3 tests: Arch A Multi-Repo Workspace Coordinator & non-Git `kapi status` support."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from kapi import status as kapi_status
from kapi.v3 import workspace


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_repo(root: Path, *, name: str, api_field: str, is_backend: bool) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")

    if is_backend:
        (root / "api.py").write_text(
            f'def get_summary():\n    return {{"{api_field}": 0.15}}\n',
            encoding="utf-8",
        )
        (root / "check.py").write_text(
            f'import api\nres = api.get_summary()\nassert "{api_field}" in res\nprint("backend ok")\n',
            encoding="utf-8",
        )
    else:
        (root / "client.py").write_text(
            f'EXPECTED_FIELD = "{api_field}"\ndef read_rate(payload):\n    return payload[EXPECTED_FIELD]\n',
            encoding="utf-8",
        )
        (root / "check.py").write_text(
            f'import client\nassert client.read_rate({{"{api_field}": 0.15}}) == 0.15\nprint("frontend ok")\n',
            encoding="utf-8",
        )

    (root / ".kapi").mkdir()
    (root / ".kapi" / "verify.toml").write_text(
        f'version = 1\n\n[[check]]\nname = "{name}-unit"\nargv = ["{sys.executable}", "check.py"]\nrequired = true\n',
        encoding="utf-8",
    )

    spec_dir = root / "openspec" / "changes" / "rate-v2"
    (spec_dir / "specs" / "summary").mkdir(parents=True)
    (spec_dir / "proposal.md").write_text(
        "# Proposal\n\n## Capabilities\n\n### New Capabilities\n- `summary`: commission rate field\n",
        encoding="utf-8",
    )
    (spec_dir / "specs" / "summary" / "spec.md").write_text(
        "# Spec\n\n## ADDED Requirements\n\n### Requirement: Commission summary field\n"
        "Expose commission summary rate.\n\n"
        "#### Scenario: Read rate\n- WHEN summary is queried\n- THEN rate is returned\n",
        encoding="utf-8",
    )
    (spec_dir / "tasks.md").write_text(
        f"# Tasks\n\n- [ ] Update {name} summary contract\n",
        encoding="utf-8",
    )

    _git(root, "add", "-A")
    _git(root, "commit", "-m", f"init {name}")
    return root


def _setup_virtual_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a non-Git parent dir with a direct backend repo and a symlinked frontend repo."""
    ws_dir = tmp_path / "referral-workspace"
    ws_dir.mkdir()

    backend = _create_repo(ws_dir / "backend", name="backend", api_field="commission_rate", is_backend=True)
    # Create frontend outside and symlink it into ws_dir (mirrors PikPak Referral real layout!)
    external_frontend = _create_repo(
        tmp_path / "external_repos" / "frontend", name="frontend", api_field="commission_rate", is_backend=False
    )
    (ws_dir / "frontend").symlink_to(external_frontend)
    return ws_dir, backend, external_frontend


def test_non_git_workspace_status_zero_env_missing(tmp_path: Path, monkeypatch, capsys):
    ws_dir, _, _ = _setup_virtual_workspace(tmp_path)
    monkeypatch.chdir(ws_dir)

    # Zero-config auto-discovery without even running `workspace init`
    kapi_status.run(argparse.Namespace())
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["mode"] == "workspace"
    assert out["config_source"] == "auto-discovered"
    assert out["repos_count"] == 2
    assert {r["key"] for r in out["repos"]} == {"backend", "frontend"}

    # Explicit `workspace init` creates .kapi/workspace.toml
    init_res = workspace.init_workspace(ws_dir, name="referral")
    assert init_res["ok"] is True
    assert (ws_dir / ".kapi" / "workspace.toml").is_file()

    st = workspace.workspace_status(ws_dir)
    assert st["ok"] is True
    assert st["config_source"] == "workspace.toml"
    assert st["workspace_name"] == "referral"


def test_workspace_goal_and_cross_repo_contract_break_detection(tmp_path: Path):
    ws_dir, backend, frontend = _setup_virtual_workspace(tmp_path)
    workspace.init_workspace(ws_dir, name="referral")

    ws_db = tmp_path / "ws.db"
    repo_dbs = tmp_path / "repo-dbs"
    repo_dbs.mkdir()

    # 1. Preview & Launch coordinated per-repo Goals (Arch A)
    prev = workspace.launch_workspace_goal(
        ws_dir,
        change="rate-v2",
        yes=False,
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        db_path=ws_db,
        repo_db_dir=repo_dbs,
    )
    assert prev["ok"] is True
    assert prev["mode"] == "preview"
    assert set(prev["matched_repos"]) == {"backend", "frontend"}

    launched = workspace.launch_workspace_goal(
        ws_dir,
        change="rate-v2",
        yes=True,
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        db_path=ws_db,
        repo_db_dir=repo_dbs,
    )
    assert launched["ok"] is True
    assert launched["mode"] == "launched"
    ws_goal_id = launched["workspace_goal"]["ws_goal_id"]
    assert len(launched["workspace_goal"]["repo_goals"]) == 2

    # Bound ws_goal_id with pending/unverified child goals MUST be rejected fail-closed!
    ver_pending = workspace.verify_workspace(
        ws_dir,
        ws_goal_id=ws_goal_id,
        verifier="codex",
        review_runner=lambda **kw: json.dumps({"verdict": "approve", "summary": "should not run", "findings": []}),
        db_path=ws_db,
    )
    assert ver_pending["verified"] is False
    assert ver_pending["rejection_reason"].startswith("workspace_child_goals_not_verified:")

    # 2. Backend changes field `commission_rate` -> `rate_v2` AND updates its own unit test (single-repo GREEN!).
    #    Frontend stays on `commission_rate` (single-repo GREEN!).
    (backend / "api.py").write_text('def get_summary():\n    return {"rate_v2": 0.15}\n', encoding="utf-8")
    (backend / "check.py").write_text(
        'import api\nres = api.get_summary()\nassert "rate_v2" in res\nprint("backend ok")\n',
        encoding="utf-8",
    )
    _git(backend, "add", "-A")
    _git(backend, "commit", "-m", "rename commission_rate to rate_v2")
    backend_broken_sha = _git(backend, "rev-parse", "HEAD")
    frontend_old_sha = _git(frontend, "rev-parse", "HEAD")

    # Helper to mark child goals verified at exact candidate SHAs (simulating completed child daemon runs)
    def _mark_child_verified(repo_key: str, sha: str) -> None:
        from kapi.v3.store import KapiStore

        rg = next(r for r in launched["workspace_goal"]["repo_goals"] if r["repo_key"] == repo_key)
        cstore = KapiStore(rg["repo_db_path"])
        final_payload = json.dumps({"attempt_id": "att-final", "receipt": {"passed": True, "candidate_commit": sha}})
        with cstore._tx() as conn:
            conn.execute("UPDATE goals SET phase='verified', final_json=? WHERE goal_id=?", (final_payload, rg["goal_id"]))

    _mark_child_verified("backend", backend_broken_sha)
    _mark_child_verified("frontend", frontend_old_sha)

    # Independent cross-repo verifier reads BOTH mounted read-only checkouts directly!
    def contract_inspecting_runner(*, mounted: dict[str, Path], **kwargs) -> str:
        assert set(mounted.keys()) == {"backend", "frontend"}
        be_code = (mounted["backend"] / "api.py").read_text(encoding="utf-8")
        fe_code = (mounted["frontend"] / "client.py").read_text(encoding="utf-8")
        be_has_v2 = '"rate_v2"' in be_code
        fe_has_v2 = '"rate_v2"' in fe_code
        if be_has_v2 != fe_has_v2:
            return json.dumps({
                "verdict": "reject",
                "summary": "Backend emits rate_v2 while frontend still reads commission_rate",
                "findings": [
                    {
                        "severity": "critical",
                        "defect_type": "contract-break",
                        "repo": "frontend",
                        "file": "client.py",
                        "line": 1,
                        "issue": "Frontend reads commission_rate which backend renamed to rate_v2",
                        "fix": "Update EXPECTED_FIELD in client.py to rate_v2",
                    }
                ],
            })
        return json.dumps({"verdict": "approve", "summary": "Cross-repo contracts aligned", "findings": []})

    ver_broken = workspace.verify_workspace(
        ws_dir,
        ws_goal_id=ws_goal_id,
        verifier="codex",
        review_runner=contract_inspecting_runner,
        db_path=ws_db,
    )
    assert ver_broken["ok"] is True
    assert ver_broken["verified"] is False
    assert ver_broken["checkpoint"]["status"] == "rejected"
    assert ver_broken["checkpoint"]["promotion_state"] == "pending"
    blocking = ver_broken["cross_repo_review"]["blocking"]
    assert len(blocking) == 1
    assert blocking[0]["repo"] == "frontend"
    assert blocking[0]["file"] == "client.py"
    assert blocking[0]["line"] == 1

    # 3. Frontend aligns to `rate_v2` -> Cross-Repo Verifier approves -> Composite Checkpoint `verified`!
    (frontend / "client.py").write_text(
        'EXPECTED_FIELD = "rate_v2"\ndef read_rate(payload):\n    return payload[EXPECTED_FIELD]\n',
        encoding="utf-8",
    )
    (frontend / "check.py").write_text(
        'import client\nassert client.read_rate({"rate_v2": 0.15}) == 0.15\nprint("frontend ok")\n',
        encoding="utf-8",
    )
    _git(frontend, "add", "-A")
    _git(frontend, "commit", "-m", "align frontend to rate_v2")
    frontend_fixed_sha = _git(frontend, "rev-parse", "HEAD")
    _mark_child_verified("frontend", frontend_fixed_sha)

    ver_ok = workspace.verify_workspace(
        ws_dir,
        ws_goal_id=ws_goal_id,
        verifier="codex",
        review_runner=contract_inspecting_runner,
        db_path=ws_db,
    )
    assert ver_ok["ok"] is True
    assert ver_ok["verified"] is True
    assert ver_ok["checkpoint"]["status"] == "verified"
    assert ver_ok["checkpoint"]["promotion_state"] == "verified"
    assert ver_ok["checkpoint"]["commits"] == {
        "backend": backend_broken_sha,
        "frontend": frontend_fixed_sha,
    }

    # 4. Unified Executive Digest aggregates child repos + verified composite checkpoint
    dig = workspace.workspace_digest(ws_dir, ws_goal_id=ws_goal_id, db_path=ws_db)
    assert dig["ok"] is True
    assert len(dig["per_repo"]) == 2
    assert dig["latest_checkpoint"]["status"] == "verified"
    assert dig["workspace_goal"]["phase"] == "verified"


def test_workspace_two_phase_preflight_no_orphans_and_status_preserves_explicit_env_missing(
    tmp_path: Path, monkeypatch, capsys
):
    """P1 #19 & #20: Failed 2nd-repo preflight leaves 0 orphan DBs; explicit --run-ts inside child repo preserves env_missing."""
    import pytest

    ws_dir, backend, frontend = _setup_virtual_workspace(tmp_path)
    workspace.init_workspace(ws_dir, name="referral")

    # Break frontend's verify.toml with a missing required binary
    (frontend / ".kapi" / "verify.toml").write_text(
        'version = 1\n[[check]]\nname = "fe"\nargv = ["missing_bin_ws_999"]\nrequires_bin = ["missing_bin_ws_999"]\nrequired = true\n',
        encoding="utf-8",
    )
    _git(frontend, "add", "-A")
    _git(frontend, "commit", "-m", "require missing bin")

    repo_dbs = tmp_path / "repo-dbs"
    repo_dbs.mkdir()
    res = workspace.launch_workspace_goal(
        ws_dir,
        change="rate-v2",
        yes=True,
        generator="deepseek",
        verifier="codex",
        execution_runtime="local",
        db_path=tmp_path / "ws.db",
        repo_db_dir=repo_dbs,
    )
    assert res["ok"] is False
    assert res["infra_blocked"] is True
    # ZERO orphan DBs created for backend!
    assert not (repo_dbs / "backend.db").exists()
    assert not (tmp_path / "ws.db").exists()

    # Inside child Git repo with explicit --run-ts -> MUST exit 3 env_missing (never masked by parent workspace!)
    monkeypatch.chdir(backend)
    with pytest.raises(SystemExit) as exc:
        kapi_status.run(argparse.Namespace(run_ts="nonexistent-ts"))
    assert exc.value.code == 3
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["error"] == "env_missing"

