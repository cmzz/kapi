"""Tests for Kapi v1.5.0 T1.2 — Async Local Parallel Scheduler & Selective Notifications."""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import notifications as _ntf
from kapi.v3 import oracle as _oracle
from kapi.v3 import router as _router
from kapi.v3 import scheduler as _sched
from kapi.v3.store import KapiStore


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgSign=false",
            "-c",
            "user.name=KapiTest",
            "-c",
            "user.email=kapi-test@local",
            "-C",
            str(cwd),
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}"
    return proc


def _init_test_repo(tmp_path: Path, name: str = "repo") -> tuple[Path, str, dict[str, str]]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init", "-b", "main"], repo)
    oracle_file = repo / "oracle_check.py"
    oracle_file.write_text("print('ok')\n", encoding="utf-8")
    (repo / "README.md").write_text("# test repo\n", encoding="utf-8")
    _git(["add", "oracle_check.py", "README.md"], repo)
    _git(["commit", "-m", "initial commit"], repo)
    base_sha = _git(["rev-parse", "HEAD"], repo).stdout.strip()
    ohash = hashlib.sha256(oracle_file.read_bytes()).hexdigest()
    return repo, base_sha, {"oracle_check.py": ohash}


def _make_profiles() -> dict[str, _router.ModelProfile]:
    return {
        "worker_a": _router.ModelProfile(
            name="worker_a",
            vendor="anthropic",
            adapter="cli",
            tier="premium",
            model="claude-sonnet-4-6",
            input_usd_per_1m=0.0,
            output_usd_per_1m=0.0,
            cli_bin="claude",
        ),
        "verifier_b": _router.ModelProfile(
            name="verifier_b",
            vendor="openai",
            adapter="cli",
            tier="premium",
            model="gpt-5.3-codex",
            input_usd_per_1m=0.0,
            output_usd_per_1m=0.0,
            cli_bin="codex",
        ),
    }


def _insert_outbox_row(
    store: KapiStore,
    *,
    goal_id: str,
    event_kind: str,
    payload: dict[str, Any],
    approval_id: str | None = None,
    created_at: float | None = None,
) -> str:
    oid = f"ntf-{uuid.uuid4().hex[:10]}"
    now = float(created_at) if created_at is not None else time.time()
    with store._tx() as conn:
        conn.execute(
            """
            INSERT INTO notification_outbox (
                outbox_id, dedupe_key, goal_id, approval_id, event_kind,
                payload_json, status, attempts, next_attempt_at,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
            """,
            (
                oid,
                f"test:{oid}",
                goal_id,
                approval_id,
                event_kind,
                json.dumps(payload),
                now - 1.0,
                now,
                now,
            ),
        )
    return oid


def test_intra_goal_4way_local_concurrency_with_barrier_and_merge_queue(tmp_path: Path) -> None:
    repo, base_sha, phashes = _init_test_repo(tmp_path, "repo_4way")
    store = KapiStore(tmp_path / "kapi-4way.db")
    profiles = _make_profiles()

    goal = store.create_goal(
        title="4-Way Parallel Goal",
        objective="Run 4 independent wildcard tasks concurrently",
        repo_root=repo,
        base_branch="main",
        oracle_cmd="python3 oracle_check.py",
        protected_paths=["oracle_check.py"],
        protected_hashes=phashes,
        generator_profile="worker_a",
        verifier_profile="verifier_b",
        budget_policy="observe",
        total_budget_usd=50.0,
        daily_budget_usd=50.0,
        max_concurrency=4,
        max_rounds=10,
        verifier_review_mode="off",
        execution_runtime="local",
    )
    gid = goal["goal_id"]
    for idx in range(1, 5):
        store.add_task(
            gid,
            subject=f"Worker Task {idx}",
            description=f"Create mod_{idx}.py",
            write_scopes=[],  # optimistic wildcard parallelism
        )

    barrier = threading.Barrier(4, timeout=10.0)
    thread_ids: set[int] = set()
    observed_scratch_dirs: list[Path] = []
    scratch_lock = threading.Lock()
    oracle_saw_live_scratch: list[bool] = []

    def parallel_dispatch(
        profile: _router.ModelProfile,
        *,
        prompt: str,
        cwd: Path,
        scratch_dir: Path | None = None,
        max_budget_usd: float | None = None,
        timeout_sec: int | None = None,
        progress_callback: Any = None,
    ) -> _router.ExecutionResult:
        # All 4 workers MUST reach this barrier simultaneously to prove true 4-way concurrency!
        with scratch_lock:
            thread_ids.add(threading.get_ident())
            if scratch_dir is not None:
                assert scratch_dir.is_dir()
                (scratch_dir / "ephemeral.tmp").write_text("scratch", encoding="utf-8")
                observed_scratch_dirs.append(scratch_dir)
        barrier.wait()

        # Identify task index from prompt and write an uncommitted file (sealed by scheduler).
        task_num = next(i for i in range(1, 5) if f"Create mod_{i}.py" in prompt)
        (cwd / f"mod_{task_num}.py").write_text(f"VALUE = {task_num}\n", encoding="utf-8")
        return _router.ExecutionResult(
            ok=True,
            output=f"created mod_{task_num}.py",
            exit_code=0,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            dispatched=True,
        )

    def clean_oracle(**kwargs: Any) -> _oracle.OracleReceipt:
        # Verify scratch dirs created by workers that finished are destroyed before Oracle runs.
        wt = Path(kwargs["worktree"])
        assert wt.is_dir()
        with scratch_lock:
            oracle_saw_live_scratch.append(any(sd.exists() for sd in observed_scratch_dirs))
        return _oracle.OracleReceipt(
            passed=True,
            exit_code=0,
            metric_value=None,
            duration_ms=5,
            oracle_cmd=str(kwargs.get("oracle_cmd") or "python3 oracle_check.py"),
            oracle_version=str(kwargs.get("oracle_version") or "v1"),
            stdout_tail="ok",
            stderr_tail="",
        )

    wt_base = tmp_path / "worktrees"
    res = _sched.run_async_scheduler_loop(
        store,
        goal_id=gid,
        max_goal_workers=4,
        poll_sec=30.0,
        dispatch_fn=parallel_dispatch,
        oracle_fn=clean_oracle,
        profiles=profiles,
        worktree_base=wt_base,
    )

    assert res["ok"] is True
    assert res["phase"] == "verified"
    assert len(thread_ids) == 4, f"Expected 4 concurrent worker threads, saw {len(thread_ids)}"
    assert len(observed_scratch_dirs) == 4
    assert all(not sd.exists() for sd in observed_scratch_dirs), "Scratch directories must be destroyed"

    # All 4 tasks must be verified and all 4 files must be present on goal_branch after serial rebase!
    tasks = store.list_tasks(gid)
    assert len(tasks) == 4
    assert all(t["status"] == "verified" for t in tasks)

    goal_after = store.get_goal(gid)
    ls_tree = _git(["ls-tree", "--name-only", goal_after["goal_branch"]], repo).stdout.splitlines()
    for idx in range(1, 5):
        assert f"mod_{idx}.py" in ls_tree, f"mod_{idx}.py missing from {goal_after['goal_branch']}: {ls_tree}"

    # Zero leaked worktrees under wt_base/<gid>/
    goal_wt_dir = wt_base / gid
    if goal_wt_dir.exists():
        assert list(goal_wt_dir.iterdir()) == [], f"Leaked worktrees found: {list(goal_wt_dir.iterdir())}"


def test_cross_goal_zero_hol_and_independent_outbox_pump(tmp_path: Path) -> None:
    repo_a, sha_a, ph_a = _init_test_repo(tmp_path, "repo_a")
    repo_b, sha_b, ph_b = _init_test_repo(tmp_path, "repo_b")
    store = KapiStore(tmp_path / "kapi-hol.db")

    goal_a = store.create_goal(
        title="Slow Goal A",
        objective="Blocks for 1.5s",
        repo_root=repo_a,
        base_branch="main",
        oracle_cmd="python3 oracle_check.py",
        protected_paths=["oracle_check.py"],
        protected_hashes=ph_a,
        generator_profile="worker_a",
        verifier_profile="verifier_b",
        budget_policy="soft",
    )
    goal_b = store.create_goal(
        title="Fast Goal B",
        objective="Finishes fast while Goal A is busy",
        repo_root=repo_b,
        base_branch="main",
        oracle_cmd="python3 oracle_check.py",
        protected_paths=["oracle_check.py"],
        protected_hashes=ph_b,
        generator_profile="worker_a",
        verifier_profile="verifier_b",
        budget_policy="soft",
    )
    gid_a = goal_a["goal_id"]
    gid_b = goal_b["goal_id"]

    goal_a_entered = threading.Event()
    goal_a_started_at: list[float] = []
    goal_b_done_at: list[float] = []
    goal_a_done_at: list[float] = []
    approval_enqueued_at: list[float] = []
    webhook_received_at: list[float] = []
    stop_event = threading.Event()

    def custom_tick(st: KapiStore, gid: str) -> dict[str, Any]:
        if gid == gid_a:
            try:
                goal_a_started_at.append(time.monotonic())
                goal_a_entered.set()
                # Enqueue an urgent approval notification while Goal A is mid-execution!
                approval_enqueued_at.append(time.monotonic())
                _insert_outbox_row(
                    st,
                    goal_id=gid_a,
                    event_kind="approval.requested",
                    payload={"goal_id": gid_a, "kind": "budget_bump", "title": "Approve urgent spend", "revision": 1},
                )
                time.sleep(1.5)
                goal_a_done_at.append(time.monotonic())
                with st._tx() as conn:
                    conn.execute("UPDATE goals SET phase='verified', revision=revision+1 WHERE goal_id=?", (gid_a,))
                return {"ok": True, "goal_id": gid_a, "action": "goal_verified"}
            finally:
                stop_event.set()

        if gid == gid_b:
            # Wait briefly so Goal A is definitely occupying worker slot 1.
            assert goal_a_entered.wait(timeout=3.0)
            time.sleep(0.05)
            with st._tx() as conn:
                conn.execute("UPDATE goals SET phase='verified', revision=revision+1 WHERE goal_id=?", (gid_b,))
            goal_b_done_at.append(time.monotonic())
            return {"ok": True, "goal_id": gid_b, "action": "goal_verified"}

        return {"ok": True, "goal_id": gid, "action": "idle"}

    captured_hooks: list[dict[str, Any]] = []

    def recording_opener(req: Any, timeout: float) -> tuple[int, str]:
        webhook_received_at.append(time.monotonic())
        captured_hooks.append(json.loads(req.data.decode("utf-8")))
        return 200, "ok"

    cfg = _ntf.NotifyConfig(webhook_url="https://hooks.example/kapi", selective_interruption=True)
    res = _sched.run_async_scheduler_loop(
        store,
        max_goal_workers=4,
        poll_sec=5.0,
        notify_config=cfg,
        notify_opener=recording_opener,
        outbox_poll_sec=0.1,
        tick_fn=custom_tick,
        stop_event=stop_event,
    )

    assert res["ok"] is True
    assert goal_a_started_at and goal_b_done_at and goal_a_done_at
    # Goal B finished in < 0.5s after Goal A started AND well BEFORE Goal A finished!
    goal_b_latency = goal_b_done_at[0] - goal_a_started_at[0]
    assert goal_b_latency < 0.5, f"Goal B was HOL-blocked: {goal_b_latency:.3f}s"
    assert goal_b_done_at[0] < goal_a_done_at[0] - 0.8

    # Outbox approval alert fired in < 0.5s while Goal A was STILL busy!
    assert webhook_received_at, "Outbox notification did not fire"
    outbox_latency = webhook_received_at[0] - approval_enqueued_at[0]
    assert outbox_latency < 0.5, f"Outbox pump delayed by slow worker: {outbox_latency:.3f}s"
    assert webhook_received_at[0] < goal_a_done_at[0] - 0.5
    assert any(h.get("event_kind") == "approval.requested" for h in captured_hooks)


def test_immediate_wakeup_wave2_no_poll_lag(tmp_path: Path) -> None:
    repo, base_sha, phashes = _init_test_repo(tmp_path, "repo_waves")
    store = KapiStore(tmp_path / "kapi-waves.db")
    profiles = _make_profiles()

    goal = store.create_goal(
        title="Two-Wave DAG Goal",
        objective="Wave 2 wakes immediately after Wave 1 without poll_sec lag",
        repo_root=repo,
        base_branch="main",
        oracle_cmd="python3 oracle_check.py",
        protected_paths=["oracle_check.py"],
        protected_hashes=phashes,
        generator_profile="worker_a",
        verifier_profile="verifier_b",
        budget_policy="observe",
        total_budget_usd=50.0,
        daily_budget_usd=50.0,
        max_concurrency=2,
        max_rounds=10,
        verifier_review_mode="off",
        execution_runtime="local",
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="Wave 1A", description="Write w1a.txt", write_scopes=["w1a.txt"])
    t2 = store.add_task(gid, subject="Wave 1B", description="Write w1b.txt", write_scopes=["w1b.txt"])
    store.add_task(
        gid,
        subject="Wave 2",
        description="Write w2.txt",
        depends_on=[t1["task_id"], t2["task_id"]],
        write_scopes=["w2.txt"],
    )

    ts_lock = threading.Lock()
    wave1_end_times: list[float] = []
    wave2_start_times: list[float] = []

    def wave_dispatch(
        profile: _router.ModelProfile,
        *,
        prompt: str,
        cwd: Path,
        scratch_dir: Path | None = None,
        max_budget_usd: float | None = None,
        timeout_sec: int | None = None,
        progress_callback: Any = None,
    ) -> _router.ExecutionResult:
        if "Write w2.txt" in prompt:
            with ts_lock:
                wave2_start_times.append(time.monotonic())
            (cwd / "w2.txt").write_text("wave2\n", encoding="utf-8")
        elif "Write w1a.txt" in prompt:
            time.sleep(0.08)
            (cwd / "w1a.txt").write_text("w1a\n", encoding="utf-8")
            with ts_lock:
                wave1_end_times.append(time.monotonic())
        else:
            time.sleep(0.08)
            (cwd / "w1b.txt").write_text("w1b\n", encoding="utf-8")
            with ts_lock:
                wave1_end_times.append(time.monotonic())
        return _router.ExecutionResult(
            ok=True,
            output="done",
            exit_code=0,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            dispatched=True,
        )

    def fast_oracle(**kwargs: Any) -> _oracle.OracleReceipt:
        return _oracle.OracleReceipt(
            passed=True,
            exit_code=0,
            metric_value=None,
            duration_ms=2,
            oracle_cmd=str(kwargs.get("oracle_cmd") or "python3 oracle_check.py"),
            oracle_version=str(kwargs.get("oracle_version") or "v1"),
            stdout_tail="ok",
            stderr_tail="",
        )

    t0 = time.monotonic()
    res = _sched.run_async_scheduler_loop(
        store,
        goal_id=gid,
        max_goal_workers=2,
        poll_sec=30.0,  # Huge poll_sec to prove immediate Condition wake-up!
        dispatch_fn=wave_dispatch,
        oracle_fn=fast_oracle,
        profiles=profiles,
        worktree_base=tmp_path / "wt_waves",
    )
    total_elapsed = time.monotonic() - t0

    assert res["ok"] is True
    assert res["phase"] == "verified"
    assert len(wave1_end_times) == 2
    assert len(wave2_start_times) == 1
    wake_gap = wave2_start_times[0] - max(wave1_end_times)
    assert wake_gap < 1.0, f"Wave 2 suffered poll lag: {wake_gap:.3f}s"
    assert total_elapsed < 5.0


def test_exit_on_block_and_worker_exception_cleanup(tmp_path: Path) -> None:
    repo, base_sha, phashes = _init_test_repo(tmp_path, "repo_block")
    store = KapiStore(tmp_path / "kapi-block.db")
    profiles = _make_profiles()

    # 1. exit_on_block=True returns {"blocked": True, "exit_code": 3, ...}
    blocked_goal = store.create_goal(
        title="Blocked Goal",
        objective="Needs human",
        repo_root=repo,
        base_branch="main",
        oracle_cmd="python3 oracle_check.py",
        protected_paths=["oracle_check.py"],
        protected_hashes=phashes,
        generator_profile="worker_a",
        verifier_profile="verifier_b",
        budget_policy="soft",
    )
    bgid = blocked_goal["goal_id"]

    def block_tick(st: KapiStore, gid: str) -> dict[str, Any]:
        with st._tx() as conn:
            conn.execute(
                "UPDATE goals SET phase='needs_human', blocked_code='manual_check', revision=revision+1 WHERE goal_id=?",
                (gid,),
            )
        return {"ok": True, "goal_id": gid, "action": "needs_human"}

    res = _sched.run_async_scheduler_loop(
        store,
        goal_id=bgid,
        max_goal_workers=2,
        poll_sec=5.0,
        exit_on_block=True,
        tick_fn=block_tick,
    )
    assert res["blocked"] is True
    assert res["exit_code"] == 3
    assert res["phase"] == "needs_human"

    # 2. dispatch_local_parallel_batch exception cleans up scratch dir & worktree and marks attempt failed!
    err_goal = store.create_goal(
        title="Error Cleanup Goal",
        objective="Verify cleanup on crash",
        repo_root=repo,
        base_branch="main",
        oracle_cmd="python3 oracle_check.py",
        protected_paths=["oracle_check.py"],
        protected_hashes=phashes,
        generator_profile="worker_a",
        verifier_profile="verifier_b",
        budget_policy="observe",
        total_budget_usd=50.0,
        daily_budget_usd=50.0,
        max_concurrency=2,
        execution_runtime="local",
    )
    egid = err_goal["goal_id"]
    store.add_task(egid, subject="Crash Task", description="Throws RuntimeError")

    seen_scratch: list[Path] = []
    completed_events: list[dict[str, Any]] = []

    def crashing_dispatch(profile: _router.ModelProfile, *, prompt: str, cwd: Path, scratch_dir: Path | None = None, **kw: Any) -> _router.ExecutionResult:
        if scratch_dir is not None:
            seen_scratch.append(scratch_dir)
            (scratch_dir / "temp.txt").write_text("x", encoding="utf-8")
        raise RuntimeError("simulated_worker_crash")

    wt_base = tmp_path / "wt_err"
    inflight: dict[str, Future] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        dispatched = _sched.dispatch_local_parallel_batch(
            store,
            egid,
            executor=pool,
            inflight_futures=inflight,
            dispatch_fn=crashing_dispatch,
            profiles=profiles,
            worktree_base=wt_base,
            on_complete=completed_events.append,
        )
        assert len(dispatched) == 1
        out = [f.result(timeout=10) for f in inflight.values()]

    assert out[0]["ok"] is False
    assert out[0]["action"] == "worker_exception"
    assert len(completed_events) == 1
    assert completed_events[0]["action"] == "worker_exception"
    assert seen_scratch and not seen_scratch[0].exists()
    atts = store.list_attempts(egid)
    assert len(atts) == 1 and atts[0]["status"] == "failed"
    if (wt_base / egid).exists():
        assert list((wt_base / egid).iterdir()) == []


def test_selective_interruption_tiers_50_silent_3_digest_1_immediate_and_dedup(tmp_path: Path) -> None:
    # 1. Verify interruption tier classification contract
    for k in (
        "approval.requested",
        "approval.pending",
        "goal.needs_human",
        "goal.paused_budget",
        "goal.failed",
        "goal.aborted",
        "worker.auth_blocked",
        "human_approval",
        "coordinator.disconnected",
    ):
        assert _ntf.classify_interruption_tier(k) == "immediate", k

    for k in ("goal.verified", "checkpoint.verified", "task.verified"):
        assert _ntf.classify_interruption_tier(k) == "digest", k

    for k in (
        "attempt.started",
        "attempt.failed",
        "attempt.rejected",
        "goal.daily_wait",
        "attempt.renewed",
        "progress",
        "heartbeat",
    ):
        assert _ntf.classify_interruption_tier(k) == "silent", k

    # 2. Enqueue 50 silent + 3 goal.verified digest + 1 approval.requested immediate -> EXACTLY 2 outbound pushes!
    store = KapiStore(tmp_path / "kapi-selective.db")
    goals = []
    for i in range(1, 4):
        g = store.create_goal(
            title=f"Delivery Goal {i}",
            objective=f"Deliver item {i}",
            repo_root=tmp_path,
            oracle_cmd="python3 -c 'print(1)'",
            protected_paths=["o.py"],
            protected_hashes={"o.py": "h"},
            generator_profile="worker_a",
            verifier_profile="verifier_b",
            budget_policy="soft",
        )
        goals.append(g)

    silent_kinds = (
        "attempt.started",
        "attempt.failed",
        "attempt.rejected",
        "goal.daily_wait",
        "attempt.renewed",
    )
    now = time.time()
    for idx in range(50):
        _insert_outbox_row(
            store,
            goal_id=goals[idx % 3]["goal_id"],
            event_kind=silent_kinds[idx % len(silent_kinds)],
            payload={"goal_id": goals[idx % 3]["goal_id"], "seq": idx},
            created_at=now - 10.0 + idx * 0.01,
        )

    for g in goals:
        _insert_outbox_row(
            store,
            goal_id=g["goal_id"],
            event_kind="goal.verified",
            payload={"goal_id": g["goal_id"], "title": g["title"], "phase": "verified", "revision": g["revision"]},
            created_at=now - 5.0,
        )

    _insert_outbox_row(
        store,
        goal_id=goals[0]["goal_id"],
        event_kind="approval.requested",
        approval_id="apr-urgent-1",
        payload={
            "goal_id": goals[0]["goal_id"],
            "approval_id": "apr-urgent-1",
            "kind": "budget_bump",
            "title": "Approve +$5 budget",
            "revision": goals[0]["revision"],
        },
        created_at=now - 2.0,
    )

    sent_payloads: list[dict[str, Any]] = []

    def recording_opener(req: Any, timeout: float) -> tuple[int, str]:
        sent_payloads.append(json.loads(req.data.decode("utf-8")))
        return 200, "ok"

    cfg = _ntf.NotifyConfig(webhook_url="https://hooks.example/kapi")
    res = _ntf.drain_outbox(store, cfg, limit=100, now_ts=now + 1.0, opener=recording_opener, selective=True)

    assert res["claimed"] == 54
    assert res["silenced"] == 50
    assert res["sent"] == 2
    assert res["digest_sent"] == 1
    assert res["digest_items"] == 3
    assert res["coalesced"] == 2
    assert res["retried"] == 0
    assert len(sent_payloads) == 2

    # First outbound push is the immediate approval alert; second is the grouped 3-delivery digest!
    assert sent_payloads[0]["event_kind"] == "approval.requested"
    assert "Approve +$5 budget" in sent_payloads[0]["body"]
    assert sent_payloads[1]["event_kind"] == "digest.summary"
    assert "3 deliveries" in sent_payloads[1]["subject"]
    for i in range(1, 4):
        assert f"Delivery Goal {i}" in sent_payloads[1]["body"]

    # Zero pending rows left
    assert store.list_notifications(status="pending", limit=200) == []

    # 3. Persistent incident deduplication: duplicate (goal_id, approval.requested, revision) is NOT re-sent!
    _insert_outbox_row(
        store,
        goal_id=goals[0]["goal_id"],
        event_kind="approval.requested",
        approval_id="apr-urgent-1",
        payload={
            "goal_id": goals[0]["goal_id"],
            "approval_id": "apr-urgent-1",
            "kind": "budget_bump",
            "title": "Approve +$5 budget",
            "revision": goals[0]["revision"],
        },
        created_at=now + 2.0,
    )
    res_dup = _ntf.drain_outbox(store, cfg, limit=100, now_ts=now + 3.0, opener=recording_opener, selective=True)
    assert res_dup["claimed"] == 1
    assert res_dup["sent"] == 0
    assert res_dup["coalesced"] == 1
    assert len(sent_payloads) == 2
