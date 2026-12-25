"""Tests for v1.3.0 track-only budget_policy='observe' (record spend, never block work)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

from kapi.cli import main as kapi_main
from kapi.v3 import daemon, from_spec, router, store as v3_store


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@kapi.dev")
    _git(repo, "config", "user.name", "Kapi Test")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "judge.py").write_text(
        "import json, os, pathlib, sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == '--describe':\n"
        "    print(json.dumps({'oracle_version': '1', 'scenarios': ['s1']}))\n"
        "    raise SystemExit(0)\n"
        "ok = 'VALUE = 2' in pathlib.Path('app.py').read_text(encoding='utf-8')\n"
        "rec = {'passed': ok, 'metric': 1.0 if ok else 0.0, 'oracle_version': '1', "
        "'checks': [{'id': 's1', 'passed': ok}]}\n"
        "rp = os.environ.get('KAPI_ORACLE_OUT')\n"
        "if rp:\n"
        "    pathlib.Path(rp).write_text(json.dumps(rec), encoding='utf-8')\n"
        "print(json.dumps(rec))\n",
        encoding="utf-8",
    )
    _git(repo, "add", "app.py", "judge.py")
    _git(repo, "commit", "-m", "init")
    return repo


def test_observe_policy_tracks_spend_above_codex_cap_and_total_cap_without_blocking(tmp_path: Path):
    """Reproduces the Codex $0.36 per-call cap block and verifies observe records spend without blocking."""
    repo = _init_repo(tmp_path)
    st = v3_store.KapiStore(tmp_path / "observe.db")
    # Intentionally tiny budget caps ($0.10 total / $0.05 daily) — must NEVER block under observe!
    goal = st.create_goal(
        title="Observe Coding Plan Goal",
        objective="Update VALUE to 2 without budget blocking",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        generator_profile="codex",
        verifier_profile="claude",
        verifier_review_mode="off",
        budget_policy="observe",
        total_budget_usd=0.10,
        daily_budget_usd=0.05,
    )
    st.add_task(
        goal_id=goal["goal_id"],
        subject="Update app.py",
        description="Set VALUE = 2",
        write_scopes=["app.py"],
    )

    seen_kwargs: dict[str, object] = {}

    def fake_codex_dispatch(profile, *, prompt, cwd, max_budget_usd=None, timeout_sec=600,
                            progress_callback=None, scratch_dir=None, enforce_budget_cap=True):
        seen_kwargs["max_budget_usd"] = max_budget_usd
        seen_kwargs["enforce_budget_cap"] = enforce_budget_cap
        (Path(cwd) / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        # Spend $2.50 — far above codex's $0.36 estimate AND far above $0.10 total / $0.05 daily caps!
        return router.ExecutionResult(
            ok=True,
            output="done",
            exit_code=0,
            provider=profile.name,
            model=profile.model,
            input_tokens=400_000,
            output_tokens=150_000,
            actual_usd=2.50,
            usage_source="measured",
        )

    res = daemon.run_tick(
        st,
        goal["goal_id"],
        dispatch_fn=fake_codex_dispatch,
    )
    assert res["ok"] is True
    assert res["action"] == "promoted", json.dumps(res, indent=2)
    assert seen_kwargs["max_budget_usd"] is None
    assert seen_kwargs["enforce_budget_cap"] is False

    g_after = st.get_goal(goal["goal_id"])
    assert g_after["phase"] == "verified"
    assert g_after["budget_policy"] == "observe"
    snap = st.get_budget_snapshot(goal["goal_id"])
    assert snap.total_committed_usd >= 2.50
    assert len(st.list_approvals(goal["goal_id"], status="pending")) == 0


def test_goal_resume_can_switch_paused_budget_goal_to_observe(tmp_path: Path, capsys):
    """Existing paused_budget goals can be unblocked in 1 command via `goal resume --budget-policy observe`."""
    repo = _init_repo(tmp_path)
    db = tmp_path / "resume.db"
    st = v3_store.KapiStore(db)
    goal = st.create_goal(
        title="Legacy Paused Goal",
        objective="Unblock via observe",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        generator_profile="codex",
        verifier_profile="claude",
        verifier_review_mode="off",
        budget_policy="soft",
        total_budget_usd=0.20,
        daily_budget_usd=0.10,
    )
    # Force into paused_budget with a pending budget_increase approval
    st.pause_with_approval(
        goal_id=goal["goal_id"],
        expected_revision=int(goal["revision"]),
        phase="paused_budget",
        blocked_code="budget_cap_exceeded",
        blocked_message="Actual spend exceeded $0.36",
        approval_kind="budget_increase",
        approval_title="Budget cap hit",
    )
    assert st.get_goal(goal["goal_id"])["phase"] == "paused_budget"

    kapi_main([
        "goal", "--db", str(db), "resume",
        "--goal-id", goal["goal_id"],
        "--budget-policy", "observe",
    ])
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["goal"]["phase"] == "active"
    assert out["goal"]["budget_policy"] == "observe"
    assert st.list_approvals(goal["goal_id"], status="pending") == []


def test_from_spec_defaults_to_observe_policy(tmp_path: Path):
    """from_spec defaults to track-only budget_policy='observe'."""
    repo = _init_repo(tmp_path)
    change_dir = repo / "openspec" / "changes" / "demo-observe"
    (change_dir / "specs" / "demo").mkdir(parents=True)
    (change_dir / "proposal.md").write_text("# Demo\n", encoding="utf-8")
    (change_dir / "specs" / "demo" / "spec.md").write_text(
        "## ADDED Requirements\n### Requirement: Demo\n#### Scenario: s1\n- WHEN run\n- THEN pass\n",
        encoding="utf-8",
    )
    (change_dir / "tasks.md").write_text("- [ ] T1 Update app.py (`app.py`)\n", encoding="utf-8")
    _git(repo, "add", "openspec")
    _git(repo, "commit", "-m", "add spec")

    prev = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-observe",
        test_cmd="python3 judge.py",
        generator="codex",
        verifier="claude",
        yes=False,
        db_path=tmp_path / "fs.db",
        skip_preflight=True,
    )
    assert prev["ok"] is True
    assert prev["preview"]["budget_policy"] == "observe"


def test_from_spec_orca_runtime_accepts_default_observe_policy(tmp_path: Path):
    """Live Orca E2E regression: execution_runtime='orca' must work with default budget_policy='observe'."""
    repo = _init_repo(tmp_path)
    change_dir = repo / "openspec" / "changes" / "demo-orca-observe"
    (change_dir / "specs" / "demo").mkdir(parents=True)
    (change_dir / "proposal.md").write_text("# Demo Orca Observe\n", encoding="utf-8")
    (change_dir / "specs" / "demo" / "spec.md").write_text(
        "## ADDED Requirements\n### Requirement: Demo\n#### Scenario: s1\n- WHEN run\n- THEN pass\n",
        encoding="utf-8",
    )
    (change_dir / "tasks.md").write_text("- [ ] T1 Update app.py (`app.py`)\n", encoding="utf-8")
    _git(repo, "add", "openspec")
    _git(repo, "commit", "-m", "add orca spec")

    res = from_spec.launch_from_spec(
        repo_root=repo,
        change="demo-orca-observe",
        test_cmd="python3 judge.py",
        generator="codex",
        verifier="claude",
        verifier_review="off",
        execution_runtime="orca",
        yes=True,
        db_path=tmp_path / "fs-orca.db",
        skip_preflight=True,
    )
    assert res["ok"] is True
    assert res["goal"]["execution_runtime"] == "orca"
    assert res["goal"]["budget_policy"] == "observe"
