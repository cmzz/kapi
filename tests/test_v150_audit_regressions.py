"""Regression tests for Round-1 Buro + Codex dual-audit P1/P2 findings (Kapi v1.5.0).

Covers:
- P1-01: verifier_review='final' runs cross-vendor LLM review strictly ONCE (only on kind='final'),
         never on intermediate or last code tasks, even when target_metric is met.
- P1-02: run_async_scheduler_loop strictly bounds reservations/inflight futures to pool_size
         and distributes admission fairly across Goals without starvation.
- P1-03: Startup reconcile_goal and unmeasured baseline run asynchronously off the orchestration
         thread so a slow Goal A never head-of-line blocks sibling Goal B.
- P1-04: With KAPI_ENABLE_SELF_EVOLUTION unset, daemon hot path makes ZERO calls to optional
         learning.selection / inject / observe / drain hooks.
- P1-05: Hub decision idempotency command_digest is persisted atomically in SQLite events;
         deleting the JSON journal still replays matching commands and rejects conflicting
         payloads with ConflictError('idempotency_command_conflict').
- P1-06: Local Hub routing honors store_id embedded in item_id, rejects mismatched db_path/item_id,
         and raises ConflictError on ambiguous Goal-only resolution across duplicate local stores.
- P1-07: MCP kapi_decision_inspect CLI commands parse cleanly against the real cli_v3 parser;
         JSON-RPC 2.0 envelope validation rejects invalid version/id and suppresses notification replies.
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import (
    cli_v3 as _cli_v3,
    contracts as _contracts,
    daemon as _daemon,
    hub as _hub,
    learning as _learning,
    mcp_server as _mcp,
    oracle as _oracle,
    router as _router,
    scheduler as _scheduler,
)
from kapi.v3.store import ConflictError, KapiStore


def _git(args: list[str], cwd: Path) -> str:
    res = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init", "-b", "main"], repo)
    _git(["config", "user.email", "test@kapi.local"], repo)
    _git(["config", "user.name", "Kapi Test"], repo)
    (repo / "a.txt").write_text("0\n", encoding="utf-8")
    (repo / "b.txt").write_text("0\n", encoding="utf-8")
    (repo / "c.txt").write_text("0\n", encoding="utf-8")
    (repo / "judge.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "if 'KAPI_ORACLE_OUT' in os.environ:\n"
        "    req = json.loads(Path(os.environ['KAPI_ORACLE_INPUT']).read_text())\n"
        "    out = Path(os.environ['KAPI_ORACLE_OUT'])\n"
        "    scope = os.environ['KAPI_ORACLE_SCOPE']\n"
        "    supported = ['core/final-only-review/s1']\n"
        "    if scope == 'describe':\n"
        "        out.write_text(json.dumps({'version': 2, 'scenario_ids': supported}))\n"
        "        raise SystemExit(0)\n"
        "    checks = []\n"
        "    for i, label in enumerate(req['scenario_ids']):\n"
        "        art = out.parent / f'ev-{i}.txt'\n"
        "        art.write_text(f'{label} verified=True')\n"
        "        checks.append({'id': label, 'passed': True, 'evidence': art.name})\n"
        "    metric = 0.0 if scope == 'baseline' else 1.0\n"
        "    out.write_text(json.dumps({'version': 2, 'metric': metric, 'checks': checks, 'passed': scope != 'baseline'}))\n"
        "else:\n"
        "    print(json.dumps({'passed': True, 'metric_value': 1.0, 'oracle_version': '1'}))\n",
        encoding="utf-8",
    )
    _git(["add", "."], repo)
    _git(["commit", "-m", "init"], repo)
    return repo


def _mock_profiles() -> dict[str, _router.ModelProfile]:
    return {
        "claude": _router.ModelProfile(
            name="claude",
            adapter="cli",
            vendor="anthropic",
            model="claude-sonnet",
            cli_bin="claude",
            tier="strong",
            input_usd_per_1m=0.0,
            output_usd_per_1m=0.0,
        ),
        "codex": _router.ModelProfile(
            name="codex",
            adapter="openai_compat",
            vendor="openai",
            model="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key_env="OPENAI_API_KEY",
            tier="strong",
            input_usd_per_1m=0.0,
            output_usd_per_1m=0.0,
        ),
    }


def _make_claim(scenario_id: str) -> dict[str, Any]:
    return {
        "id": scenario_id,
        "statement": "verified",
        "source_url": "oracle://result",
        "source_excerpt": f"{scenario_id} verified=True",
        "evidence_strength": "strong",
        "challenge_status": "upheld",
    }


# ---------------------------------------------------------------------------
# P1-01: verifier_review="final" runs LLM review strictly ONCE (only on final)
# ---------------------------------------------------------------------------


def test_p1_01_verifier_review_final_runs_exactly_once_on_final_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path)
    spec_dir = repo / "openspec" / "changes" / "final-only-change" / "specs" / "core"
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "spec.md").write_text(
        "# Core\n\n## ADDED Requirements\n\n### Requirement: Final Only Review\nThe system SHALL verify cleanly.\n\n"
        "#### Scenario: s1\n- WHEN judge runs\n- THEN it passes\n",
        encoding="utf-8",
    )
    _git(["add", "openspec"], repo)
    _git(["commit", "-m", "add openspec"], repo)

    store = KapiStore(tmp_path / "final-only.db")
    profiles = _router.load_goal_profiles(repo)
    gen_name = "claude"
    ver_name = "qwen" if "qwen" in profiles else "codex"

    contract = _contracts.compile_contract(
        repo,
        "final-only-change",
        base_branch="main",
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        write_scopes=["a.txt", "b.txt", "c.txt"],
        target_metric=1.0,
        verifier_review_mode="milestone",
        policy={"verifier_review": "final"},
    )

    goal = store.create_goal(
        title="Three-Task Final-Only Goal",
        objective="Ensure LLM evidence review runs strictly once at final acceptance",
        repo_root=repo,
        base_branch="main",
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        contract=contract,
        target_metric=1.0,
        generator_profile=gen_name,
        profile_hash=_router.profile_fingerprint(profiles[gen_name]),
        verifier_profile=ver_name,
        verifier_review_mode="milestone",
        budget_policy="observe",
        total_budget_usd=20.0,
        daily_budget_usd=20.0,
        max_rounds=10,
    )
    gid = goal["goal_id"]
    sids = contract["scenario_ids"]
    t1 = store.add_task(gid, subject="Edit a", description="Update a.txt", write_scopes=["a.txt"], scenario_ids=sids, task_key="t1")
    t2 = store.add_task(gid, subject="Edit b", description="Update b.txt", write_scopes=["b.txt"], scenario_ids=sids, task_key="t2")
    t3 = store.add_task(gid, subject="Edit c", description="Update c.txt", write_scopes=["c.txt"], scenario_ids=sids, task_key="t3")
    store.start(gid, store.plan_digest(gid), "start-p101")

    oracle_calls: list[str] = []
    worker_calls: list[str] = []
    review_calls: list[str] = []
    real_run_oracle = _oracle.run_oracle

    def counting_oracle(*args: Any, **kwargs: Any) -> _oracle.OracleReceipt:
        oracle_calls.append(str(kwargs.get("scope") or "stage"))
        return real_run_oracle(*args, **kwargs)

    file_for_idx = ["a.txt", "b.txt", "c.txt"]

    def fake_dispatch(
        profile: _router.ModelProfile,
        *,
        prompt: str,
        cwd: Path,
        enable_tools: bool = True,
        max_budget_usd: float | None = None,
        **kw: Any,
    ):
        if enable_tools:
            idx = len(worker_calls)
            worker_calls.append(prompt)
            fname = file_for_idx[min(idx, len(file_for_idx) - 1)]
            (Path(cwd) / fname).write_text(f"updated-{idx + 1}\n", encoding="utf-8")
            return _router.ExecutionResult(True, "done", 0, profile.name, profile.model, actual_usd=0.0)
        review_calls.append(prompt)
        verdict = json.dumps(
            {
                "verdict": "approve",
                "reason": "all scenarios verified on final acceptance",
                "claims": [_make_claim(sid) for sid in sids],
            }
        )
        return _router.ExecutionResult(True, verdict, 0, profile.name, profile.model, actual_usd=0.0)

    _daemon.run_daemon(
        store,
        goal_id=gid,
        profiles=profiles,
        max_ticks=8,
        dispatch_fn=fake_dispatch,
        oracle_fn=counting_oracle,
        replan_fn=None,
        use_async_scheduler=False,
    )

    final_goal = store.get_goal(gid)
    assert final_goal["phase"] == "verified", f"expected verified, got {final_goal}"
    assert len(worker_calls) == 3
    # 1 baseline (target_metric=1.0) + 3 stage Oracles + 1 final Oracle = 5, or 4 without baseline
    assert len(review_calls) == 1, f"expected EXACTLY 1 cross-vendor LLM review on final task, got {len(review_calls)}"
    assert store.get_task(t1["task_id"])["status"] == "verified"
    assert store.get_task(t2["task_id"])["status"] == "verified"
    assert store.get_task(t3["task_id"])["status"] == "verified"


# ---------------------------------------------------------------------------
# P1-02: Async scheduler strictly bounds reservations to pool_size & fairness
# ---------------------------------------------------------------------------


def test_p1_02_scheduler_bounds_reservations_to_pool_size_and_fair_goals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo_a = _init_repo(tmp_path, "repo_a")
    repo_b = _init_repo(tmp_path, "repo_b")
    store = KapiStore(tmp_path / "slots.db")
    profiles = _mock_profiles()

    g_a = store.create_goal(
        title="Goal A",
        objective="Parallel A",
        repo_root=repo_a,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo_a, ["judge.py"]),
        generator_profile="claude",
        verifier_profile="codex",
        verifier_review_mode="off",
        budget_policy="observe",
        max_concurrency=4,
    )
    g_b = store.create_goal(
        title="Goal B",
        objective="Parallel B",
        repo_root=repo_b,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo_b, ["judge.py"]),
        generator_profile="claude",
        verifier_profile="codex",
        verifier_review_mode="off",
        budget_policy="observe",
        max_concurrency=4,
    )
    for gid in (g_a["goal_id"], g_b["goal_id"]):
        for fname in ("a.txt", "b.txt", "c.txt"):
            store.add_task(gid, subject=f"Edit {fname}", description=f"Modify {fname}", write_scopes=[fname])

    pool_size = 3
    lock = threading.Lock()
    active_count = 0
    max_active_seen = 0
    max_reserved_in_db = 0
    first_wave_goals: list[str] = []

    def bounded_dispatch(profile: _router.ModelProfile, *, prompt: str, cwd: Path, **kw: Any):
        nonlocal active_count, max_active_seen, max_reserved_in_db
        with lock:
            active_count += 1
            max_active_seen = max(max_active_seen, active_count)
            # Count active reserved/running attempts across ALL goals in SQLite!
            with store._ro() as conn:
                cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM attempts WHERE status IN ('reserved', 'running')"
                    ).fetchone()[0]
                )
            max_reserved_in_db = max(max_reserved_in_db, cnt)
            if len(first_wave_goals) < pool_size:
                first_wave_goals.append("A" if "Goal A" in prompt else "B")
        try:
            time.sleep(0.15)
            for fname in ("a.txt", "b.txt", "c.txt"):
                if f"Edit {fname}" in prompt:
                    (Path(cwd) / fname).write_text("done\n", encoding="utf-8")
                    break
            return _router.ExecutionResult(True, "ok", 0, profile.name, profile.model, actual_usd=0.0)
        finally:
            with lock:
                active_count -= 1

    res = _scheduler.run_async_scheduler_loop(
        store,
        max_goal_workers=pool_size,
        poll_sec=0.05,
        max_ticks=20,
        dispatch_fn=bounded_dispatch,
        profiles=profiles,
        worktree_base=tmp_path / "wts",
    )
    assert res["ok"] is True
    assert max_active_seen <= pool_size
    assert max_reserved_in_db <= pool_size, (
        f"scheduler over-reserved {max_reserved_in_db} attempts for pool_size={pool_size}"
    )
    assert "A" in first_wave_goals and "B" in first_wave_goals, (
        f"expected fair cross-goal admission in first wave, got {first_wave_goals}"
    )


# ---------------------------------------------------------------------------
# P1-03: Startup reconcile_goal & baseline do not block sibling Goals
# ---------------------------------------------------------------------------


def test_p1_03_async_prep_reconcile_and_baseline_do_not_block_sibling_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo_a = _init_repo(tmp_path, "repo_slow")
    repo_b = _init_repo(tmp_path, "repo_fast")
    store = KapiStore(tmp_path / "hol.db")
    profiles = _mock_profiles()

    g_slow = store.create_goal(
        title="Slow Reconcile Goal",
        objective="Slow startup reconcile",
        repo_root=repo_a,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo_a, ["judge.py"]),
        generator_profile="claude",
        verifier_profile="codex",
        verifier_review_mode="off",
        budget_policy="observe",
        target_metric=1.0,
        max_concurrency=2,
    )
    # Unmeasured baseline goal MUST NOT be eligible for inline parallel dispatch
    store.add_task(g_slow["goal_id"], subject="Edit a.txt", description="a", write_scopes=["a.txt"])
    assert _scheduler._goal_eligible_for_local_parallel(store, store.get_goal(g_slow["goal_id"])) is False

    g_fast = store.create_goal(
        title="Fast Sibling Goal",
        objective="Fast sibling runs during slow reconcile",
        repo_root=repo_b,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo_b, ["judge.py"]),
        generator_profile="claude",
        verifier_profile="codex",
        verifier_review_mode="off",
        budget_policy="observe",
        max_concurrency=2,
    )
    store.add_task(g_fast["goal_id"], subject="Edit a.txt", description="fast", write_scopes=["a.txt"])

    timestamps: dict[str, float] = {}
    real_reconcile = _daemon.reconcile_goal

    def slow_reconcile(st: KapiStore, gid: str, **kw: Any) -> dict[str, Any]:
        if gid == g_slow["goal_id"]:
            time.sleep(0.45)
            timestamps["slow_reconcile_end"] = time.monotonic()
        return real_reconcile(st, gid, **kw)

    monkeypatch.setattr(_daemon, "reconcile_goal", slow_reconcile)

    def fast_dispatch(profile: _router.ModelProfile, *, prompt: str, cwd: Path, **kw: Any):
        if "Fast Sibling Goal" in prompt:
            timestamps.setdefault("fast_started", time.monotonic())
        (Path(cwd) / "a.txt").write_text("ok\n", encoding="utf-8")
        return _router.ExecutionResult(True, "ok", 0, profile.name, profile.model, actual_usd=0.0)

    stop_ev = threading.Event()

    def stopper() -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if "fast_started" in timestamps and "slow_reconcile_end" in timestamps:
                stop_ev.set()
                return
            time.sleep(0.02)
        stop_ev.set()

    t_stop = threading.Thread(target=stopper, daemon=True)
    t_stop.start()

    _scheduler.run_async_scheduler_loop(
        store,
        max_goal_workers=3,
        poll_sec=0.05,
        dispatch_fn=fast_dispatch,
        profiles=profiles,
        worktree_base=tmp_path / "wts",
        stop_event=stop_ev,
    )
    t_stop.join(timeout=2.0)

    assert "fast_started" in timestamps and "slow_reconcile_end" in timestamps
    assert timestamps["fast_started"] < timestamps["slow_reconcile_end"], (
        "fast sibling Goal B was head-of-line blocked by Goal A's slow startup reconcile!"
    )


# ---------------------------------------------------------------------------
# P1-04: KAPI_ENABLE_SELF_EVOLUTION unset makes ZERO optional learning calls
# ---------------------------------------------------------------------------


def test_p1_04_self_evolution_disabled_makes_zero_learning_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KAPI_ENABLE_SELF_EVOLUTION", raising=False)

    repo = _init_repo(tmp_path)
    store = KapiStore(tmp_path / "nolearn.db")
    profiles = _mock_profiles()
    g = store.create_goal(
        title="No Learning Hot Path",
        objective="Verify zero learning hooks run when disabled",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["judge.py"]),
        generator_profile="claude",
        verifier_profile="codex",
        verifier_review_mode="off",
        budget_policy="observe",
    )
    store.add_task(g["goal_id"], subject="Edit a.txt", description="a", write_scopes=["a.txt"])

    calls: list[str] = []

    def boom(name: str):
        def _fn(*_a: Any, **_kw: Any) -> Any:
            calls.append(name)
            raise AssertionError(f"optional learning.{name} MUST NOT be called when KAPI_ENABLE_SELF_EVOLUTION is unset")
        return _fn

    monkeypatch.setattr(_learning, "selection", boom("selection"))
    monkeypatch.setattr(_learning, "inject", boom("inject"))
    monkeypatch.setattr(_learning, "observe", boom("observe"))
    monkeypatch.setattr(_learning, "drain", boom("drain"))

    def ok_dispatch(profile: _router.ModelProfile, *, prompt: str, cwd: Path, **kw: Any):
        (Path(cwd) / "a.txt").write_text("clean\n", encoding="utf-8")
        return _router.ExecutionResult(True, "ok", 0, profile.name, profile.model, actual_usd=0.0)

    res = _daemon.run_tick(
        store,
        g["goal_id"],
        profiles=profiles,
        dispatch_fn=ok_dispatch,
        worktree_base=tmp_path / "wts",
    )
    assert res["ok"] is True
    assert calls == [], f"unexpected learning calls on hot path: {calls}"


# ---------------------------------------------------------------------------
# P1-05: Durable SQLite idempotency conflict survives JSON journal deletion
# ---------------------------------------------------------------------------


def test_p1_05_durable_sqlite_idempotency_conflict_survives_journal_loss(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    db_path = tmp_path / "durable-idem.db"
    store = KapiStore(db_path)
    g = store.create_goal(
        title="Durable Idempotency",
        objective="Survive journal loss",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["judge.py"]),
        total_budget_usd=10.0,
        daily_budget_usd=10.0,
    )
    g_paused, apr = store.pause_with_approval(
        goal_id=g["goal_id"],
        expected_revision=g["revision"],
        phase="paused_budget",
        blocked_code="budget_exceeded",
        blocked_message="Need budget",
        approval_kind="budget_increase",
        approval_title="Need budget",
        details={"needed_usd": 3.0},
    )

    first = _hub.execute_hub_decision(
        node_id="local",
        db_path=db_path,
        goal_id=g["goal_id"],
        decision_id=apr["approval_id"],
        decision="approved",
        expected_revision=g_paused["revision"],
        idempotency_key="idem-durable-001",
        add_total_budget_usd=5.0,
        resume_goal=True,
    )
    assert first["ok"] is True
    assert first["goal"]["total_budget_usd"] == pytest.approx(15.0)

    # Simulate process crash before JSON journal write (or >500 eviction) by deleting the journal!
    _, journal_path = _hub._idempotency_paths(db_path)
    if journal_path.exists():
        journal_path.unlink()

    # Exact same command payload MUST replay idempotently from SQLite durable events!
    replay = _hub.execute_hub_decision(
        node_id="local",
        db_path=db_path,
        goal_id=g["goal_id"],
        decision_id=apr["approval_id"],
        decision="approved",
        expected_revision=g_paused["revision"],
        idempotency_key="idem-durable-001",
        add_total_budget_usd=5.0,
        resume_goal=True,
    )
    assert replay["ok"] is True
    assert replay["idempotent_replay"] is True
    assert store.get_goal(g["goal_id"])["total_budget_usd"] == pytest.approx(15.0)

    # Delete journal again and send SAME key + SAME decision='approved' with DIFFERENT budget bump!
    if journal_path.exists():
        journal_path.unlink()
    with pytest.raises(ConflictError, match="idempotency_command_conflict"):
        _hub.execute_hub_decision(
            node_id="local",
            db_path=db_path,
            goal_id=g["goal_id"],
            decision_id=apr["approval_id"],
            decision="approved",
            expected_revision=g_paused["revision"],
            idempotency_key="idem-durable-001",
            add_total_budget_usd=25.0,
            resume_goal=True,
        )


# ---------------------------------------------------------------------------
# P1-06: Local owner routing uses item_id store_id and rejects ambiguity
# ---------------------------------------------------------------------------


def test_p1_06_local_owner_routing_disambiguates_duplicate_goal_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_hub, "is_ephemeral_repo_path", lambda _p: False)
    repo = _init_repo(tmp_path)
    dir1 = tmp_path / "store1"
    dir2 = tmp_path / "store2"
    dir1.mkdir()
    dir2.mkdir()
    db1 = dir1 / "kapi-v3.db"
    db2 = dir2 / "kapi-v3.db"

    s1 = KapiStore(db1)
    g = s1.create_goal(
        title="Duplicated Goal",
        objective="Test store disambiguation",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["judge.py"]),
    )
    s1.update_goal_phase(
        g["goal_id"],
        expected_revision=g["revision"],
        phase="needs_human",
        blocked_code="worker_stalled",
        blocked_message="Paused",
    )
    # Clone exact SQLite DB into store2 so BOTH stores contain the identical goal_id & revision
    shutil.copy2(db1, db2)

    reg_path = tmp_path / "hub.toml"
    _hub.register_local_store(db1, repo, label="store-one", registry_path=reg_path)
    _hub.register_local_store(db2, repo, label="store-two", registry_path=reg_path)

    g_cur = s1.get_goal(g["goal_id"])
    # 1. Ambiguous Goal-only resolution without db_path or item_id MUST fail closed!
    with pytest.raises(ConflictError, match="ambiguous_local_goal_owner"):
        _hub.execute_hub_decision(
            node_id="local",
            goal_id=g["goal_id"],
            decision="resume",
            expected_revision=g_cur["revision"],
            idempotency_key="idem-ambig-1",
            registry_path=reg_path,
        )

    # 2. Providing item_id targeting store2 MUST route exclusively to store2 and leave store1 untouched!
    sid2 = _hub._store_id_for_path(db2)
    item_id_2 = f"local:{sid2}:blocker:{g['goal_id']}"
    res = _hub.execute_hub_decision(
        item_id=item_id_2,
        node_id="local",
        goal_id=g["goal_id"],
        decision="resume",
        expected_revision=g_cur["revision"],
        idempotency_key="idem-disambig-2",
        registry_path=reg_path,
    )
    assert res["ok"] is True
    assert KapiStore(db2).get_goal(g["goal_id"])["phase"] == "active"
    assert KapiStore(db1).get_goal(g["goal_id"])["phase"] == "needs_human"

    # 3. Mismatched explicit db_path vs item_id store_id MUST raise ConflictError
    with pytest.raises(ConflictError, match="item_store_mismatch"):
        _hub.execute_hub_decision(
            item_id=item_id_2,
            node_id="local",
            db_path=db1,
            goal_id=g["goal_id"],
            decision="resume",
            expected_revision=g_cur["revision"],
            idempotency_key="idem-mismatch-3",
            registry_path=reg_path,
        )


# ---------------------------------------------------------------------------
# P1-07: MCP decision inspect CLI commands parse against real cli_v3 + JSON-RPC 2.0
# ---------------------------------------------------------------------------


def test_p1_07_mcp_cli_commands_parse_against_real_cli_and_jsonrpc_envelope() -> None:
    def fake_provider(**_kw: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "items": [
                {
                    "item_id": "mac-mini:st1:approval:apr-123",
                    "decision_id": "apr-123",
                    "approval_id": "apr-123",
                    "node_id": "mac-mini",
                    "goal_id": "goal-xyz",
                    "goal_revision": 7,
                    "priority": 0,
                    "category": "approval",
                    "kind": "budget_increase",
                    "title": "Budget top-up",
                    "facts_digest": "sha256:deadbeef",
                    "details": {"needed_usd": 4.0, "suggested_add_usd": 10.0},
                    "allowed_actions": ["approved", "rejected"],
                },
                {
                    "item_id": "local:st2:blocker:goal-blk",
                    "decision_id": None,
                    "node_id": "local",
                    "goal_id": "goal-blk",
                    "goal_revision": 3,
                    "priority": 1,
                    "category": "blocker",
                    "kind": "worker_stalled",
                    "title": "Worker stalled",
                    "facts_digest": "sha256:cafebabe",
                    "allowed_actions": ["resume", "retry_failed"],
                },
            ],
        }

    parser = argparse.ArgumentParser(prog="kapi")
    sub = parser.add_subparsers(dest="command", required=True)
    _cli_v3.register_v3_parsers(sub)

    for item_id in ("mac-mini:st1:approval:apr-123", "local:st2:blocker:goal-blk"):
        resp = _mcp.handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "kapi_decision_inspect", "arguments": {"item_id": item_id}},
            },
            inbox_provider=fake_provider,
        )
        assert resp is not None and resp["result"]["isError"] is False
        data = json.loads(resp["result"]["content"][0]["text"])
        instr = data["instructions"]
        for cmd_str in [
            c for c in [instr["cli_approve"], instr["cli_reject"], *instr["cli_commands"].values()] if c
        ]:
            tokens = shlex.split(cmd_str)
            assert tokens[0] == "kapi"
            parsed = parser.parse_args(tokens[1:])
            assert parsed.inbox_cmd == "decide"
            assert parsed.decision in ("approved", "rejected", "resume", "retry_failed", "pause")
            assert parsed.goal_id == data["goal_id"]
            assert parsed.revision == data["goal_revision"]
            assert parsed.idempotency_key

    # JSON-RPC 2.0 envelope validation
    bad_ver = _mcp.handle_jsonrpc_message({"jsonrpc": "1.0", "id": 2, "method": "ping"})
    assert bad_ver is not None and bad_ver["error"]["code"] == -32600

    bad_id = _mcp.handle_jsonrpc_message({"jsonrpc": "2.0", "id": True, "method": "ping"})
    assert bad_id is not None and bad_id["error"]["code"] == -32600

    # Valid notifications without "id" MUST suppress responses across all methods
    assert _mcp.handle_jsonrpc_message({"jsonrpc": "2.0", "method": "ping"}) is None
    assert _mcp.handle_jsonrpc_message({"jsonrpc": "2.0", "method": "tools/list"}) is None


# ---------------------------------------------------------------------------
# P1-R2-01: End-to-end remote Hub decision rewrites <node>: -> local: cleanly
# ---------------------------------------------------------------------------


def test_p1_r2_01_remote_hub_decision_roundtrip_and_node_mismatch(tmp_path: Path) -> None:
    from kapi.v3 import remote_node as _remote_node

    repo = _init_repo(tmp_path)
    remote_db = tmp_path / "remote-node.db"
    remote_store = KapiStore(remote_db)
    g = remote_store.create_goal(
        title="Remote Approval Goal",
        objective="Test end-to-end remote item_id routing",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["judge.py"]),
        total_budget_usd=10.0,
        daily_budget_usd=10.0,
    )
    g_paused, apr = remote_store.pause_with_approval(
        goal_id=g["goal_id"],
        expected_revision=g["revision"],
        phase="paused_budget",
        blocked_code="budget_exceeded",
        blocked_message="Need more budget",
        approval_kind="budget_increase",
        approval_title="Need budget",
        details={"needed_usd": 4.0},
    )

    nodes_toml = tmp_path / "nodes.toml"
    _remote_node.save_node(
        _remote_node.NodeConfig(name="macmini", transport="ssh", ssh_target="ethan@100.64.0.2"),
        path=nodes_toml,
    )

    class _InProcessRemoteTransport:
        def list_decisions(self, *, include_delivered: bool = True, goal_id: str | None = None) -> dict[str, Any]:
            return _hub.collect_inbox(
                local_stores=[remote_db],
                include_remote=False,
                include_delivered=include_delivered,
                goal_id=goal_id,
            )

        def decide_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
            # Executes the REAL destination handler (`remote_node.remote_decide`), which runs with node_id="local"
            return _remote_node.remote_decide(store=remote_store, payload=payload)

    inbox = _hub.collect_inbox(
        local_stores=[],
        nodes_path=nodes_toml,
        include_remote=True,
        transport_factory=lambda _cfg: _InProcessRemoteTransport(),
    )
    assert len(inbox["items"]) == 1
    rem_item = inbox["items"][0]
    assert rem_item["node_id"] == "macmini"
    assert rem_item["item_id"].startswith("macmini:")

    # 1. Forged cross-node item_id MUST fail closed BEFORE transport dispatch
    with pytest.raises(ConflictError, match="item_node_mismatch"):
        _hub.execute_hub_decision(
            item_id=rem_item["item_id"].replace("macmini:", "other-node:", 1),
            node_id="macmini",
            goal_id=rem_item["goal_id"],
            decision_id=rem_item["decision_id"],
            decision="approved",
            expected_revision=rem_item["goal_revision"],
            facts_digest=rem_item["facts_digest"],
            idempotency_key="idem-rem-mismatch",
            nodes_path=nodes_toml,
            transport_factory=lambda _cfg: _InProcessRemoteTransport(),
        )

    # 2. Legitimate remote item_id MUST translate macmini: -> local: and succeed end-to-end!
    res = _hub.execute_hub_decision(
        item_id=rem_item["item_id"],
        node_id="macmini",
        goal_id=rem_item["goal_id"],
        decision_id=rem_item["decision_id"],
        decision="approved",
        expected_revision=rem_item["goal_revision"],
        facts_digest=rem_item["facts_digest"],
        idempotency_key="idem-rem-ok-1",
        add_total_budget_usd=6.0,
        resume_goal=True,
        nodes_path=nodes_toml,
        transport_factory=lambda _cfg: _InProcessRemoteTransport(),
    )
    assert res["ok"] is True
    assert res["node_id"] == "macmini"
    assert KapiStore(remote_db).get_goal(g["goal_id"])["phase"] == "active"
    assert KapiStore(remote_db).get_goal(g["goal_id"])["total_budget_usd"] == pytest.approx(16.0)


# ---------------------------------------------------------------------------
# P1-R2-02: Durable SQLite idempotency conflict is database-wide across Goals
# ---------------------------------------------------------------------------


def test_p1_r2_02_durable_idempotency_database_wide_cross_goal_conflict(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    db_path = tmp_path / "cross-goal-idem.db"
    store = KapiStore(db_path)

    g_a = store.create_goal(
        title="Goal A",
        objective="Pause A",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["judge.py"]),
    )
    g_b = store.create_goal(
        title="Goal B",
        objective="Pause B",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=_oracle.snapshot_protected_hashes(repo, ["judge.py"]),
    )

    first = _hub.execute_hub_decision(
        node_id="local",
        db_path=db_path,
        goal_id=g_a["goal_id"],
        decision="pause",
        expected_revision=g_a["revision"],
        idempotency_key="same-db-wide-key",
    )
    assert first["ok"] is True
    assert store.get_goal(g_a["goal_id"])["phase"] == "paused"

    # Delete JSON journal to simulate crash before journal write or >500 eviction!
    _, journal_path = _hub._idempotency_paths(db_path)
    if journal_path.exists():
        journal_path.unlink()

    # Reusing the SAME key on Goal B MUST fail closed with ConflictError, leaving Goal B active!
    with pytest.raises(ConflictError, match="idempotency_command_conflict"):
        _hub.execute_hub_decision(
            node_id="local",
            db_path=db_path,
            goal_id=g_b["goal_id"],
            decision="pause",
            expected_revision=g_b["revision"],
            idempotency_key="same-db-wide-key",
        )
    assert store.get_goal(g_b["goal_id"])["phase"] == "active"
