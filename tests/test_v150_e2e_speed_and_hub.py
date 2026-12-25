"""E2E tests for Kapi v1.5.0: Hot-Path Decoupling, Prefix Cache, Host Driver, From-Spec & Hub/MCP CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import daemon as _daemon
from kapi.v3 import experience as _experience
from kapi.v3 import from_spec as _from_spec
from kapi.v3 import host_driver as _host_driver
from kapi.v3 import hub as _hub
from kapi.v3 import learning as _learning
from kapi.v3 import oracle as _oracle
from kapi.v3 import router as _router
from kapi.v3.store import KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Kapi Test")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "oracle.py").write_text(
        "import json\nprint(json.dumps({'passed': True, 'metric_value': 1.0}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", "app.py", "oracle.py")
    _git(repo, "commit", "-m", "init")
    return repo


def _init_openspec_repo(tmp_path: Path, change: str = "speed-feature") -> Path:
    repo = _init_repo(tmp_path, name="spec-repo")
    cdir = repo / "openspec" / "changes" / change
    (cdir / "specs" / "core").mkdir(parents=True, exist_ok=True)
    (cdir / "proposal.md").write_text("# Speed Feature\n", encoding="utf-8")
    (cdir / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: Fast\n\n#### Scenario: Fast path\n- WHEN invoked\n- THEN fast\n",
        encoding="utf-8",
    )
    (cdir / "tasks.md").write_text(
        "## 1. Wave 1\n- [ ] 1.1 Build alpha\n- [ ] 1.2 Build beta\n",
        encoding="utf-8",
    )
    (repo / ".kapi").mkdir(parents=True, exist_ok=True)
    (repo / ".kapi" / "verify.toml").write_text(
        'version = 1\n\n[[check]]\nname = "unit"\nargv = ["python3", "-c", "print(1)"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", "openspec", ".kapi/verify.toml")
    _git(repo, "commit", "-m", "add openspec")
    return repo


def _run_kapi_cli(
    args: list[str],
    *,
    stdin_text: str | None = None,
    cwd: Path | None = None,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["OPENSPEC_TELEMETRY"] = "0"
    if env_extra:
        env.update(env_extra)
    kapi_bin = Path(sys.executable).parent / "kapi"
    cmd = [str(kapi_bin), *args] if kapi_bin.is_file() else [sys.executable, "-c", "from kapi.cli import main; main()", *args]
    return subprocess.run(
        cmd,
        input=stdin_text,
        capture_output=True,
        text=True,
        cwd=str(cwd) if cwd else None,
        env=env,
        timeout=30,
        check=False,
    )


def _create_seeded_goal(
    store: KapiStore,
    repo: Path,
    *,
    title: str = "Seeded Goal",
    budget_policy: str = "observe",
    total_budget_usd: float = 20.0,
) -> dict[str, Any]:
    hashes = _oracle.snapshot_protected_hashes(repo, ["oracle.py"])
    return store.create_goal(
        repo_root=repo,
        title=title,
        objective="Deliver v1.5.0 changes cleanly",
        oracle_cmd="python3 oracle.py",
        protected_paths=["oracle.py"],
        protected_hashes=hashes,
        total_budget_usd=total_budget_usd,
        daily_budget_usd=10.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy=budget_policy,
        verifier_review_mode="off",
        max_concurrency=2,
    )


# ---------------------------------------------------------------------------
# 1. Hot-Path Self-Evolution Gate in daemon.py
# ---------------------------------------------------------------------------


def test_self_evolution_hot_path_gate_default_off_and_skips_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KAPI_ENABLE_SELF_EVOLUTION", raising=False)
    assert _daemon.self_evolution_hot_path_enabled() is False

    for falsy in ("", "0", "false", "no", "off", "random"):
        monkeypatch.setenv("KAPI_ENABLE_SELF_EVOLUTION", falsy)
        assert _daemon.self_evolution_hot_path_enabled() is False

    for truthy in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv("KAPI_ENABLE_SELF_EVOLUTION", truthy)
        assert _daemon.self_evolution_hot_path_enabled() is True

    # Verify reconcile_goal and run_tick skip learning.drain and audit_repo_experiences when disabled
    monkeypatch.delenv("KAPI_ENABLE_SELF_EVOLUTION", raising=False)
    repo = _init_repo(tmp_path)
    store = KapiStore(tmp_path / "hotpath.db")
    goal = _create_seeded_goal(store, repo)
    gid = goal["goal_id"]
    # Pause goal so run_tick returns cleanly after reconcile without calling an external LLM
    store.update_goal_phase(gid, expected_revision=goal["revision"], phase="paused", blocked_code="manual")

    drain_calls: list[Any] = []
    audit_calls: list[Any] = []

    def spy_drain(*a: Any, **kw: Any) -> None:
        drain_calls.append((a, kw))

    def spy_audit(*a: Any, **kw: Any) -> None:
        audit_calls.append((a, kw))

    monkeypatch.setattr(_learning, "drain", spy_drain)
    monkeypatch.setattr(_experience, "audit_repo_experiences", spy_audit)

    # Trigger an expired auxiliary reservation so reconcile_goal has actions != []
    _daemon.reconcile_goal(store, gid)
    _daemon.run_tick(store, gid)
    assert drain_calls == []
    assert audit_calls == []

    # Now opt in via KAPI_ENABLE_SELF_EVOLUTION=1 -> learning.drain MUST be called on run_tick
    monkeypatch.setenv("KAPI_ENABLE_SELF_EVOLUTION", "1")
    _daemon.run_tick(store, gid)
    assert len(drain_calls) == 1


# ---------------------------------------------------------------------------
# 2. Prefix-Cache Stability in daemon._build_worker_prompt
# ---------------------------------------------------------------------------


def test_build_worker_prompt_prefix_cache_byte_identical_across_tasks_and_retries(tmp_path: Path) -> None:
    goal_base: dict[str, Any] = {
        "goal_id": "goal-prefix1",
        "title": "Prefix Stability Goal",
        "objective": "Keep static system/goal prefix byte-identical",
        "metric_direction": "higher",
        "best_metric": 0.25,
        "target_metric": 0.95,
        "protected_paths": ["oracle.py", ".kapi/verify.toml"],
        "contract": {
            "scenario_ids": ["s1", "s2", "s3"],
        },
    }
    task_a: dict[str, Any] = {
        "task_id": "task-aaa",
        "subject": "Implement Module Alpha",
        "description": "Write src/alpha.py cleanly.",
        "write_scopes": ["src/alpha.py"],
        "scenario_ids": ["s1"],
        "depends_on": [],
        "retry_count": 0,
        "max_retries": 3,
        "last_error": "",
    }
    task_b: dict[str, Any] = {
        "task_id": "task-bbb",
        "subject": "Implement Module Beta",
        "description": "Write src/beta.py with full tests.",
        "write_scopes": ["src/beta.py"],
        "scenario_ids": ["s2", "s3"],
        "depends_on": ["task-aaa"],
        "retry_count": 2,
        "max_retries": 3,
        "last_error": "AssertionError: expected 42 got 41",
    }

    goal_retry = {**goal_base, "best_metric": 0.80}
    prior = [
        {"attempt_id": "att-old1", "status": "rejected", "candidate_commit": "abcdef1234567890", "rejection_reason": "test failed"}
    ]
    falsified = [{"commit_sha": "11112222", "summary": "broken approach"}]

    p1 = _daemon._build_worker_prompt(
        goal_base, task_a, [], prior_attempts=None, adapter="cli", scratch_dir=tmp_path / "sc1"
    )
    p2 = _daemon._build_worker_prompt(
        goal_retry, task_b, falsified, prior_attempts=prior, adapter="cli", scratch_dir=tmp_path / "sc2"
    )

    marker = "# Kapi Autonomous Task:"
    assert marker in p1 and marker in p2
    prefix_1, tail_1 = p1.split(marker, 1)
    prefix_2, tail_2 = p2.split(marker, 1)

    # Immutable Zero-Trust delivery boundaries + Goal metadata prefix MUST be byte-identical!
    assert prefix_1 == prefix_2
    assert prefix_1.startswith("## Delivery Boundaries (Zero-Trust Hard Rules)")
    assert "Goal: Prefix Stability Goal" in prefix_1
    assert "Protected Paths (DO NOT MODIFY)" in prefix_1
    assert "Required IDs: ['s1', 's2', 's3']" in prefix_1

    # Volatile fields MUST live strictly after the task section
    assert "Current Best Metric:" not in prefix_1
    assert "sc1" not in prefix_1 and "sc2" not in prefix_2
    assert "Prior Attempt Diagnostics" not in prefix_2
    assert "Previously Falsified Routes" not in prefix_2
    assert "Current Best Metric: 0.25" in tail_1
    assert "Current Best Metric: 0.8" in tail_2
    assert "Prior Attempt Diagnostics (Retry 2/3" in tail_2
    assert "Previously Falsified Routes" in tail_2
    assert tail_2.index("## Task Instructions") < tail_2.index("Current Best Metric: 0.8")
    assert tail_2.index("Current Best Metric: 0.8") < tail_2.index("## Experimentation Scratchpad")
    assert tail_2.index("## Experimentation Scratchpad") < tail_2.index("## Prior Attempt Diagnostics")


# ---------------------------------------------------------------------------
# 3. Host Driver: Full 1800s Lease & 4k Bounded Completion Reports
# ---------------------------------------------------------------------------


def test_host_driver_checkout_full_1800s_lease_and_4k_bounded_report_summary(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    store = KapiStore(tmp_path / "hostdrv.db")
    goal = _create_seeded_goal(store, repo, budget_policy="observe")
    gid = goal["goal_id"]
    task = store.add_task(gid, subject="Edit app", description="Change VALUE", write_scopes=["app.py"])

    profiles = {
        "claude": _router.ModelProfile(
            name="claude",
            adapter="cli",
            vendor="anthropic",
            model="claude-sonnet",
            cli_bin="claude",
            tier="strong",
            input_usd_per_1m=3.0,
            output_usd_per_1m=15.0,
        ),
        "codex": _router.ModelProfile(
            name="codex",
            adapter="cli",
            vendor="openai",
            model="gpt-5",
            cli_bin="codex",
            tier="strong",
            input_usd_per_1m=2.0,
            output_usd_per_1m=8.0,
        ),
    }

    t0 = time.time()
    co = _host_driver.checkout_task(
        store,
        gid,
        task_id=task["task_id"],
        lease_sec=1800.0,
        profiles=profiles,
        worktree_base=tmp_path / "wts",
    )
    att = store.get_attempt(co["attempt_id"])
    # Must NOT be capped at 600s!
    lease_remaining = float(att["lease_expires_at"]) - t0
    assert lease_remaining >= 1700.0, f"expected ~1800s initial lease, got {lease_remaining:.1f}s"

    # Make an edit in the worktree and submit against a noisy failing Oracle (25KB output)
    wt = Path(co["worktree_path"])
    (wt / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    huge_stdout = "START_MARKER\n" + ("x" * 18000) + "\nEND_STDOUT_MARKER"
    huge_stderr = "ERR_HEAD\n" + ("e" * 12000) + "\nERR_TAIL_MARKER"

    def noisy_failing_oracle(*_a: Any, **_kw: Any) -> _oracle.OracleReceipt:
        return _oracle.OracleReceipt(
            passed=False,
            exit_code=1,
            metric_value=None,
            duration_ms=42,
            oracle_cmd="python3 oracle.py",
            oracle_version="1",
            stdout_tail=huge_stdout,
            stderr_tail=huge_stderr,
            rejection_reason="oracle_failed:noisy",
        )

    sub = _host_driver.submit_attempt(
        store,
        gid,
        co["attempt_id"],
        co["lease_token"],
        oracle_fn=noisy_failing_oracle,
        profiles=profiles,
    )
    assert sub["ok"] is False
    assert sub["archived_patch"] is not None
    assert Path(sub["archived_patch"]).is_file()
    assert "report_summary" in sub
    assert isinstance(sub["report_summary"], str)
    assert len(sub["report_summary"]) <= 4000
    assert sub["archived_patch"] in sub["report_summary"]
    assert co["attempt_id"] in sub["report_summary"]
    # Oracle receipt returned to coordinator must also have bounded tails
    assert len(sub["oracle_receipt"]["stdout_tail"]) <= 1200
    assert len(sub["oracle_receipt"]["stderr_tail"]) <= 1200

    # Also test standalone format_bounded_report_summary directly with giant payload
    direct = _host_driver.format_bounded_report_summary(
        {
            "attempt_id": "att-giant",
            "task_id": "t-1",
            "status": "rejected",
            "candidate_commit": "deadbeef12345678",
            "rejection_reason": "test_failure",
            "oracle_receipt": {
                "passed": False,
                "exit_code": 2,
                "duration_ms": 99,
                "stdout_tail": "A" * 20000,
                "stderr_tail": "B" * 20000,
            },
        },
        archived_patch="/path/to/rejected-patches/g_att-giant.patch",
        max_chars=4000,
    )
    assert len(direct) <= 4000
    assert "/path/to/rejected-patches/g_att-giant.patch" in direct


# ---------------------------------------------------------------------------
# 4. from_spec Default verifier_review="final" & Non-Ephemeral Hub Registration
# ---------------------------------------------------------------------------


def test_from_spec_defaults_verifier_review_final_and_hub_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_openspec_repo(tmp_path)
    reg_file = tmp_path / "hub.toml"
    monkeypatch.setattr(_hub, "DEFAULT_HUB_REGISTRY_PATH", reg_file)

    # Preview defaults to verifier_review="final"
    prev = _from_spec.launch_from_spec(
        repo_root=repo,
        change="speed-feature",
        generator="claude",
        verifier="codex",
        execution_runtime="local",
        yes=False,
        skip_preflight=True,
    )
    assert prev["ok"] is True
    assert prev["preview"]["verifier_review"] == "final"

    # Launching in ephemeral tmp_path MUST succeed and MUST NOT pollute hub.toml
    db_ephemeral = tmp_path / "ephemeral.db"
    launched = _from_spec.launch_from_spec(
        repo_root=repo,
        change="speed-feature",
        generator="claude",
        verifier="codex",
        execution_runtime="local",
        yes=True,
        db_path=db_ephemeral,
        skip_preflight=True,
    )
    assert launched["ok"] is True
    assert launched["preview"]["verifier_review"] == "final"
    assert launched["goal"]["contract"]["policy"]["verifier_review"] == "final"
    assert not reg_file.exists()

    # Non-ephemeral store registration: verify launch_from_spec invokes register_local_store
    # and when paths are non-ephemeral, hub.toml records the store.
    reg_calls: list[tuple[Path, Path | None]] = []
    real_register = _hub.register_local_store

    def spy_register(db_p: Path, root_p: Path | None = None, **kw: Any) -> dict[str, Any]:
        reg_calls.append((Path(db_p), Path(root_p) if root_p is not None else None))
        return real_register(db_p, root_p, **kw)

    monkeypatch.setattr(_hub, "register_local_store", spy_register)
    monkeypatch.setattr(_hub, "is_ephemeral_repo_path", lambda _p: False)

    db_real = tmp_path / "real-store" / "kapi-v3.db"
    launched2 = _from_spec.launch_from_spec(
        repo_root=repo,
        change="speed-feature",
        generator="claude",
        verifier="codex",
        execution_runtime="local",
        yes=True,
        db_path=db_real,
        request_id="req-real-reg",
        skip_preflight=True,
    )
    assert launched2["ok"] is True
    assert len(reg_calls) == 1
    assert reg_file.is_file()
    assert str(db_real.resolve()) in reg_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. E2E CLI: kapi inbox, kapi inbox decide, kapi remote decisions/decide, kapi mcp
# ---------------------------------------------------------------------------


def test_cli_inbox_list_and_decide_e2e(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    db_path = tmp_path / "inbox-e2e.db"
    store = KapiStore(db_path)

    # Goal 1: pending approval (P0)
    g1 = _create_seeded_goal(store, repo, title="Budget Approval Goal", total_budget_usd=10.0)
    apr = store.request_human_approval(
        goal_id=g1["goal_id"],
        kind="budget_increase",
        title="Need +$15 budget",
        details={"needed_usd": 12.0, "suggested_add_usd": 15.0},
    )
    g1_after = store.get_goal(g1["goal_id"])

    # Goal 2: non-approval blocker (P1)
    g2 = _create_seeded_goal(store, repo, title="Blocked Goal")
    store.update_goal_phase(
        g2["goal_id"],
        expected_revision=g2["revision"],
        phase="needs_human",
        blocked_code="awaiting_coordinator",
        blocked_message="Coordinator disconnected",
    )

    # Goal 3: verified deliverable (P2)
    g3 = _create_seeded_goal(store, repo, title="Verified Deliverable")
    with store._tx() as conn:
        conn.execute("UPDATE goals SET phase = 'verified' WHERE goal_id = ?", (g3["goal_id"],))

    # 1) kapi inbox --db <db> --json
    proc = _run_kapi_cli(["inbox", "--db", str(db_path), "--json"])
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["summary"]["needs_you"] == 2
    assert data["summary"]["delivered"] == 1
    priorities = [it["priority"] for it in data["items"]]
    assert priorities == [0, 1, 2]

    p0 = data["items"][0]
    assert p0["category"] == "approval"
    assert p0["approval_id"] == apr["approval_id"]
    assert p0["details"]["needed_usd"] == 12.0
    assert p0["facts_digest"]

    # 2) kapi inbox --db <db> --no-delivered --json excludes P2
    proc_nd = _run_kapi_cli(["inbox", "--db", str(db_path), "--no-delivered", "--json"])
    assert proc_nd.returncode == 0
    data_nd = json.loads(proc_nd.stdout)
    assert [it["priority"] for it in data_nd["items"]] == [0, 1]

    # 3) kapi inbox decide (approve + bump budget + facts_digest CAS)
    dec_proc = _run_kapi_cli(
        [
            "inbox",
            "decide",
            "--db",
            str(db_path),
            "--goal-id",
            g1["goal_id"],
            "--approval-id",
            apr["approval_id"],
            "--decision",
            "approved",
            "--revision",
            str(g1_after["revision"]),
            "--idempotency-key",
            "idem-cli-1",
            "--facts-digest",
            p0["facts_digest"],
            "--add-budget-usd",
            "15.0",
            "--note",
            "Approved via CLI E2E",
        ]
    )
    assert dec_proc.returncode == 0, f"stdout={dec_proc.stdout} stderr={dec_proc.stderr}"
    dec_out = json.loads(dec_proc.stdout)
    assert dec_out["ok"] is True
    assert dec_out["decision"] == "approved"
    assert dec_out["goal"]["total_budget_usd"] == pytest.approx(25.0)
    assert dec_out["goal"]["phase"] == "active"

    # 4) Replay same idempotency-key + same command -> idempotent_replay=True
    rep_proc = _run_kapi_cli(
        [
            "inbox",
            "decide",
            "--db",
            str(db_path),
            "--goal-id",
            g1["goal_id"],
            "--approval-id",
            apr["approval_id"],
            "--decision",
            "approved",
            "--revision",
            str(g1_after["revision"]),
            "--idempotency-key",
            "idem-cli-1",
            "--facts-digest",
            p0["facts_digest"],
            "--add-budget-usd",
            "15.0",
            "--note",
            "Approved via CLI E2E",
        ]
    )
    assert rep_proc.returncode == 0
    assert json.loads(rep_proc.stdout)["idempotent_replay"] is True

    # 5) Same idempotency-key with conflicting command -> non-zero conflict error
    conf_proc = _run_kapi_cli(
        [
            "inbox",
            "decide",
            "--db",
            str(db_path),
            "--goal-id",
            g1["goal_id"],
            "--approval-id",
            apr["approval_id"],
            "--decision",
            "approved",
            "--revision",
            str(g1_after["revision"]),
            "--idempotency-key",
            "idem-cli-1",
            "--add-budget-usd",
            "50.0",
        ]
    )
    assert conf_proc.returncode != 0
    assert "conflict" in conf_proc.stdout.lower() or "conflict" in conf_proc.stderr.lower()


def test_cli_remote_decisions_and_decide_e2e(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    db_path = tmp_path / "remote-dec.db"
    store = KapiStore(db_path)
    g = _create_seeded_goal(store, repo, title="Remote Decision Goal", total_budget_usd=10.0)
    apr = store.request_human_approval(
        goal_id=g["goal_id"],
        kind="budget_increase",
        title="Remote budget request",
        details={"needed_usd": 5.0},
    )
    g_cur = store.get_goal(g["goal_id"])

    # 1) kapi remote decisions --db <db> --json (via stdin JSON like SSH/Orca transport)
    proc_list = _run_kapi_cli(
        ["remote", "decisions", "--db", str(db_path), "--json"],
        stdin_text=json.dumps({"include_delivered": True}),
    )
    assert proc_list.returncode == 0, f"stderr={proc_list.stderr}"
    listed = json.loads(proc_list.stdout)
    assert listed["ok"] is True
    assert len(listed["items"]) == 1
    item = listed["items"][0]
    assert item["approval_id"] == apr["approval_id"]

    # 2) kapi remote decide --db <db> --payload-file <file>
    payload_file = tmp_path / "decide-payload.json"
    payload_file.write_text(
        json.dumps(
            {
                "goal_id": g["goal_id"],
                "decision_id": apr["approval_id"],
                "decision": "approved",
                "expected_revision": g_cur["revision"],
                "facts_digest": item["facts_digest"],
                "idempotency_key": "rem-idem-1",
                "add_total_budget_usd": 10.0,
                "resume_goal": True,
                "note": "Remote CLI approval",
            }
        ),
        encoding="utf-8",
    )
    proc_dec = _run_kapi_cli(
        ["remote", "decide", "--db", str(db_path), "--payload-file", str(payload_file)]
    )
    assert proc_dec.returncode == 0, f"stdout={proc_dec.stdout} stderr={proc_dec.stderr}"
    dec_res = json.loads(proc_dec.stdout)
    assert dec_res["ok"] is True
    assert dec_res["goal"]["total_budget_usd"] == pytest.approx(20.0)
    assert dec_res["goal"]["phase"] == "active"


def test_cli_mcp_stdio_handshake_five_tools_and_forbids_approval(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    db_path = tmp_path / "mcp-e2e.db"
    store = KapiStore(db_path)
    g = _create_seeded_goal(store, repo, title="MCP E2E Goal")
    t1 = store.add_task(g["goal_id"], subject="Task One", description="Do task one", write_scopes=["app.py"])

    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "kapi_task_next", "arguments": {"goal_id": g["goal_id"]}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "kapi_approve", "arguments": {"goal_id": g["goal_id"], "decision": "approved"}},
        },
    ]
    stdin_payload = "\n".join(json.dumps(m) for m in messages) + "\n"
    proc = _run_kapi_cli(
        ["mcp", "--db", str(db_path), "--registry", str(tmp_path / "empty-hub.toml")],
        stdin_text=stdin_payload,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    # Notification produces no response -> exactly 4 JSON-RPC responses
    assert len(responses) == 4
    by_id = {r["id"]: r for r in responses}

    assert by_id[1]["result"]["serverInfo"]["name"] == "kapi-mcp"
    tool_names = [t["name"] for t in by_id[2]["result"]["tools"]]
    assert tool_names == [
        "kapi_inbox_list",
        "kapi_decision_inspect",
        "kapi_goal_status",
        "kapi_task_next",
        "kapi_task_submit",
    ]
    assert len(tool_names) == 5

    next_payload = json.loads(by_id[3]["result"]["content"][0]["text"])
    assert next_payload["ok"] is True
    assert next_payload["selectable_tasks"][0]["task_id"] == t1["task_id"]

    # Forbidden approval tool MUST return JSON-RPC -32601 error
    assert by_id[4]["error"]["code"] == -32601
    assert "tool_not_found_or_forbidden" in by_id[4]["error"]["message"]


def test_cli_help_flags_for_hub_daemon_and_from_spec() -> None:
    p_hub = _run_kapi_cli(["hub", "--help"])
    assert p_hub.returncode == 0
    for flag in ("--bind", "--port", "--token-file", "--init-token", "--all-nodes", "--allow-unsafe-bind"):
        assert flag in p_hub.stdout

    p_dr = _run_kapi_cli(["daemon", "run", "--help"])
    assert p_dr.returncode == 0
    assert "--sync" in p_dr.stdout
    assert "--max-goal-workers" in p_dr.stdout

    p_gfs = _run_kapi_cli(["goal", "from-spec", "--help"])
    assert p_gfs.returncode == 0
    assert "final" in p_gfs.stdout
