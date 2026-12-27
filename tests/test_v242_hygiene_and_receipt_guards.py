"""Adversarial boundary probe matrix (G4) & historical defect replay proofs (G5) for Kapi v2.4.2.

Mechanically proves that all 4 live bugs caught in the v2.4.1 post-release audit AND
historical mechanical defects are permanently locked out by deterministic checks:
1. Live Bug #1 (`orca_client._invoke`): rc=0 with `{"error": ...}`, `null`, `[]`, `{}`, `""`
   MUST fail closed (`ok=False` / raise `OrcaError` or `CoordinatorDisconnectedError`).
2. Live Bug #2 (`orca_worker.dispatch_task` late-start `fenced_unknown`): MUST persist
   intent before calling `worker-abandon` and record honest `late_abandoned=False` +
   `stop_evidence='abandon_uncertain'` on non-ok or erroring `worker-abandon`.
3. Live Bug #3 (`orca_worker.reconcile_mirrored_gates`): missing approval raises `NotFoundError`
   and is skipped cleanly (no `NameError`).
4. Live Bug #4 (`daemon._load_constraints_tail`): store failure logs to `sys.stderr` and
   returns `""` cleanly (no `NameError`).
5. State x Operation Cartesian product on `soft_deny_orca_attempt` against `ACTIVE_DISPATCH_STATES`.
6. Real `/bin/sh -c` quoting proof, threaded SQLite open-advisory cap race probe, and
   `needed_usd` adversarial numeric/NaN/inf/bool matrix.
7. G2 AST ratchet fixture-red replay proof (catches subclassing & monkeypatching `OrcaClient`).
"""

from __future__ import annotations

import ast
import concurrent.futures
import importlib.util
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from kapi import cli as _cli
from kapi.v3 import daemon, mcp_server, orca_client, orca_worker, router
from kapi.v3.store import ConflictError, KapiStore


def _load_ratchet_checker() -> Any:
    mod_path = Path(__file__).resolve().parent / "invariants" / "test_kapi_ratchet_invariants.py"
    spec = importlib.util.spec_from_file_location("_kapi_ratchet_invariants", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.find_orca_client_double_violations


def _make_git_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "Kapi Test"],
        ["config", "user.email", "kapi@test.local"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"], check=True, capture_output=True)
    return repo


# ── G4.1: OrcaClient._invoke() Malformed Receipt Boundary Matrix ─────────


@pytest.mark.parametrize(
    ("stdout", "expected_code"),
    [
        ('{"error":{"code":"orca_busy","message":"daemon busy"}}', "orca_busy"),
        ('{"error":{"message":"only message"}}', "orca_error"),
        ('{"error":{}}', "orca_error"),
        ('{"error":{"code":"   ","message":"   "}}', "orca_error"),
        ('{"error":"plain string failure"}', "orca_error"),
        ('{"error":true}', "orca_error"),
        ('{"error":500}', "orca_error"),
        ('{"error":["daemon busy"]}', "orca_error"),
        ('{"ok":false,"code":"denied","message":"nope"}', "denied"),
        ('{"ok":false,"code":"   ","message":"   "}', "orca_error"),
        ('{"ok":"false"}', "orca_error"),
        ('{"result":{"ok":false,"error":"busy"}}', "orca_error"),
        ('{"result":{"ok":false,"processAction":"stopped"}}', "orca_error"),
        ('{\n  "ok": false,\n  "result":\n  {"processAction":"stopped"}\n}\nwarning', "orca_error"),
        ('{"ok":false,"result":{"processAction":"stopped"}', "invalid_json_response"),
        ('[{"ok":true}]\nwarning', "invalid_json_response"),
        ('false\n{"ok":true}', "invalid_json_response"),
        ('42\n{"ok":true}', "invalid_json_response"),
        ('{"ok":true}\n"failure"', "invalid_json_response"),
        ('{"ok":false}\n{"ok":true}', "invalid_json_response"),
        ('{"ok":true}{"ok":false}', "invalid_json_response"),
        ("null", "invalid_json_response"),
        ("[]", "invalid_json_response"),
        ("{}", "invalid_json_response"),
        ("", "invalid_json_response"),
        ("123", "invalid_json_response"),
        ('"hello"', "invalid_json_response"),
    ],
)
def test_orca_invoke_rc0_malformed_and_error_receipts_fail_closed(stdout: str, expected_code: str) -> None:
    def _runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    cli = orca_client.OrcaClient(coordinator_handle="term-1", runner=_runner)

    # Strict path (allow_nonzero=False) MUST raise OrcaError with the expected code!
    with pytest.raises(orca_client.OrcaError) as excinfo:
        cli.status()
    assert excinfo.value.code == expected_code

    # Soft path (allow_nonzero=True) MUST return ok=False and NEVER falsely report ok=True!
    res = cli.worker_abandon("disp-1", retry_request="req-1")
    assert res.ok is False
    assert res.error_code == expected_code


def test_orca_invoke_rc0_coordinator_disconnect_raises_typed_error_and_valid_null_error_passes() -> None:
    for payload, expected_code in (
        ('{"error":{"code":"no_active_sender_terminal","message":"tab closed"}}', "no_active_sender_terminal"),
        ('{"ok":false,"code":"no_active_sender_terminal","error":"closed"}', "no_active_sender_terminal"),
        ('{"ok":false,"result":{"code":"terminal_not_found","error":"closed"}}', "terminal_not_found"),
        ('{"code":"terminal_not_found","error":{"code":"busy"}}', "terminal_not_found"),
    ):
        cli_disc = orca_client.OrcaClient(
            coordinator_handle="term-1",
            runner=lambda cmd, s=payload, **_kw: subprocess.CompletedProcess(cmd, 0, s, ""),
        )
        with pytest.raises(orca_client.CoordinatorDisconnectedError) as excinfo:
            cli_disc.status()
        assert excinfo.value.code == expected_code
        # Must ALSO raise CoordinatorDisconnectedError under allow_nonzero=True!
        with pytest.raises(orca_client.CoordinatorDisconnectedError) as excinfo2:
            cli_disc.worker_abandon("disp-1", retry_request="req-disc")
        assert excinfo2.value.code == expected_code

    for good_stdout in (
        '{"ok":true,"error":null}',
        '{"ok":true,"error":""}',
        '{"ok":true,"error":false}',
        '{\n  "ok": true\n}\ntrailing warning',
    ):
        cli_ok = orca_client.OrcaClient(
            coordinator_handle="term-1",
            runner=lambda cmd, s=good_stdout, **_kw: subprocess.CompletedProcess(cmd, 0, s, ""),
        )
        res = cli_ok.worker_abandon("disp-1")
        assert res.ok is True
        assert res.error_code == ""


# ── G4.2: Live Bug #2 Replay — Late-Start Fenced Honest Abandonment ──────


@pytest.mark.parametrize(
    ("abandon_rc", "abandon_stdout", "expect_abandoned", "expect_evidence"),
    [
        (1, '{"error":{"code":"orca_busy","message":"busy"}}', False, "abandon_uncertain"),
        (0, '{"error":{"code":"orca_busy","message":"rc0 error"}}', False, "abandon_uncertain"),
        (0, "null", False, "abandon_uncertain"),
        (0, '{"ok":true}', True, "abandoned"),
    ],
)
def test_late_start_fenced_unknown_honest_abandonment(
    tmp_path: Path,
    abandon_rc: int,
    abandon_stdout: str,
    expect_abandoned: bool,
    expect_evidence: str,
) -> None:
    repo = _make_git_repo(tmp_path, "late_abandon_repo")
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        repo_root=repo, title="late abandon", objective="honest late fence", oracle_cmd="true",
        base_branch="main", generator_profile="codex", verifier_profile="claude",
        budget_policy="observe", execution_runtime="orca", request_id="req-la-1",
    )
    gid = goal["goal_id"]
    task = store.add_task(gid, subject="T1", description="work")
    daemon._measure_baseline(store, goal, lambda *_a, **_kw: {"passed": True, "metric_value": 1.0})
    daemon._ensure_goal_branch(repo, "main", goal["goal_branch"])
    store.upsert_orca_binding(goal_id=gid, run_id="run-la-1", coordinator_handle="term-coord-1")

    fenced_once = {"done": False}
    abandon_seen: list[list[str]] = []

    def _runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "worktree" and cmd[2] == "show":
            return subprocess.CompletedProcess(cmd, 0, '{"worktree":{"path":"ok"}}', "")
        if cmd[1] == "orchestration" and cmd[2] == "task-create":
            return subprocess.CompletedProcess(cmd, 0, '{"task":{"id":"otask-la-1"}}', "")
        if cmd[1] == "orchestration" and cmd[2] == "worker-start":
            if not fenced_once["done"]:
                fenced_once["done"] = True
                aid_cur = store.list_attempts(gid)[0]["attempt_id"]
                store.quarantine_external_attempt(
                    goal_id=gid,
                    attempt_id=aid_cur,
                    reason="start_timeout_race",
                    stop_evidence="timeout_before_dispatch_id",
                    timed_out=True,
                )
            return subprocess.CompletedProcess(cmd, 0, '{"dispatch":{"id":"disp-late-1"}}', "")
        if cmd[1] == "orchestration" and cmd[2] == "worker-abandon":
            abandon_seen.append(list(cmd))
            # Verify late_abandoned was NOT prematurely written True before RPC completed!
            aid_cur = store.list_attempts(gid)[0]["attempt_id"]
            pre_disp = store.get_external_dispatch(aid_cur)
            assert pre_disp is not None
            assert pre_disp["meta"].get("late_abandoned") is not True
            assert pre_disp["meta"].get("late_abandon_requested_at") is not None
            return subprocess.CompletedProcess(cmd, abandon_rc, abandon_stdout, "")
        raise AssertionError(f"unexpected cmd: {cmd}")

    cli = orca_client.OrcaClient(coordinator_handle="term-coord-1", runner=_runner)
    res = orca_worker.dispatch_task(
        store, store.get_goal(gid), store.get_task(task["task_id"]),
        profiles=router.load_profiles(), worktree_base=tmp_path / "wt", client=cli,
    )
    assert len(abandon_seen) == 1
    assert res["action"] == "fenced_unknown"
    assert res["late_abandoned"] is expect_abandoned
    assert res["stop_evidence"] == expect_evidence

    disp = store.get_external_dispatch(res["attempt_id"])
    assert disp is not None
    assert disp["lifecycle_state"] == "fenced_unknown"
    assert disp["worktree_locked"] is True
    assert disp["stop_evidence"] == expect_evidence
    assert disp["meta"]["late_abandoned"] is expect_abandoned
    if expect_abandoned:
        assert "late_abandon_error" not in disp["meta"]
    else:
        assert disp["meta"].get("late_abandon_error")


# ── G4.3 & G4.4: Live Bug #3 & #4 Replays (NotFoundError / sys.stderr) ───


def test_reconcile_mirrored_gates_handles_missing_approval_without_name_error(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path, "orphan_gate_repo")
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        repo_root=repo, title="orphan gate", objective="NotFoundError replay", oracle_cmd="true",
        base_branch="main", generator_profile="codex", verifier_profile="claude",
        budget_policy="observe", execution_runtime="orca", request_id="req-og-1",
    )
    gid = goal["goal_id"]
    # Simulate an orphaned orca_gates row (e.g. legacy DB with FK off) so get_approval raises NotFoundError.
    with store._tx() as conn:
        store._ensure_orca_tables_in_conn(conn)
    raw = store._connect()
    try:
        raw.execute("PRAGMA foreign_keys = OFF")
        raw.execute(
            "INSERT INTO orca_gates (approval_id, goal_id, gate_id, orca_task_id, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'pending', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            ("appr-does-not-exist", gid, "ogate-orphan", "otask-1"),
        )
        raw.commit()
    finally:
        raw.close()
    cli = orca_client.OrcaClient(
        coordinator_handle="term-1",
        runner=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, '{"ok":true}', ""),
    )
    assert orca_worker.reconcile_mirrored_gates(store, gid, client=cli) == []


def test_daemon_load_constraints_tail_logs_to_stderr_without_name_error(capsys: pytest.CaptureFixture[str]) -> None:
    class _BrokenStore:
        def _ro(self) -> Any:
            raise RuntimeError("simulated sqlite disk error")

    out = daemon._load_constraints_tail(_BrokenStore(), "goal-broken-1")
    assert out == ""
    err = capsys.readouterr().err
    assert "constraints tail load failed" in err and "simulated sqlite disk error" in err


# ── G4.5: State x Operation Cartesian Product on soft_deny_orca_attempt ──


@pytest.mark.parametrize(
    ("lifecycle_state", "should_allow"),
    [
        ("starting", True),
        ("running", True),
        ("waiting_human", True),
        ("intent", False),
        ("stopped", False),
        ("settled_ok", False),
        ("settled_failed", False),
        ("released", False),
        ("fenced_unknown", False),
    ],
)
def test_soft_deny_state_operation_cartesian_matrix(tmp_path: Path, lifecycle_state: str, should_allow: bool) -> None:
    assert (lifecycle_state in orca_worker.ACTIVE_DISPATCH_STATES) is should_allow
    repo = _make_git_repo(tmp_path, f"state_{lifecycle_state}")
    store = KapiStore(tmp_path / f"{lifecycle_state}.db")
    goal = store.create_goal(
        repo_root=repo, title="matrix", objective="state matrix", oracle_cmd="true",
        base_branch="main", generator_profile="codex", verifier_profile="claude",
        budget_policy="observe", execution_runtime="orca", request_id=f"req-m-{lifecycle_state}",
    )
    gid = goal["goal_id"]
    store.upsert_orca_binding(goal_id=gid, run_id="run-m", coordinator_handle="term-m")
    t1 = store.add_task(gid, subject="T1", description="work")
    att = store.reserve_attempt(
        goal_id=gid, task_id=t1["task_id"], provider="codex", model="codex",
        base_commit="abc", estimated_max_usd=0.0, lease_ttl_sec=600.0,
    )
    store.create_external_dispatch(
        attempt_id=att["attempt_id"], goal_id=gid, backend="orca",
        request_id=f"req-d-{lifecycle_state}", run_id="run-m", coordinator_handle="term-m",
    )
    store.begin_external_dispatch(attempt_id=att["attempt_id"], lease_token=att["lease_token"], external_task_id="otask-m")
    store.update_external_dispatch(att["attempt_id"], dispatch_id="disp-m", lifecycle_state=lifecycle_state)

    cli = orca_client.OrcaClient(
        coordinator_handle="term-m",
        runner=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, '{"denied":true}', ""),
    )
    if should_allow:
        res = orca_worker.soft_deny_orca_attempt(
            store, gid, att["attempt_id"], prompt_id="p-1", reason="keep local", client=cli
        )
        assert res["ok"] is True
    else:
        with pytest.raises(ConflictError, match="not active"):
            orca_worker.soft_deny_orca_attempt(
                store, gid, att["attempt_id"], prompt_id="p-1", reason="keep local", client=cli
            )


# ── G4.6: Real /bin/sh Quoting, Threaded Advisory Cap Race & needed_usd ──


def test_bot_setup_command_survives_real_bin_sh_without_injection(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pwn_marker = tmp_path / "PWNED"
    evil_name = f"bot;touch {pwn_marker};$(touch {pwn_marker})"
    evil_db = f"/tmp/Kapi 'Quoted' Dir/kapi;touch {pwn_marker}.db"
    _cli.main(["goal", "orca", "bot-setup", "--name", evil_name, "--db", evil_db])
    payload = json.loads(capsys.readouterr().out)
    cmd_str = payload["steps"][0]["command"]

    # Intercept `orca` with a real shell wrapper executed by `/bin/sh -c`!
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    argv_dump = tmp_path / "argv.json"
    orca_shim = bin_dir / "orca"
    orca_shim.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"open({str(argv_dump)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    orca_shim.chmod(0o755)
    proc = subprocess.run(
        ["/bin/sh", "-c", cmd_str],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    assert not pwn_marker.exists(), "Shell metacharacters escaped quoting and executed!"
    received_argv = json.loads(argv_dump.read_text(encoding="utf-8"))
    assert received_argv[received_argv.index("--name") + 1] == evil_name
    watches_arg = received_argv[received_argv.index("--watches") + 1]
    assert shlex.quote(evil_db) in watches_arg
    # Verify the embedded `kapi mcp ...` command inside --watches parses back to exact evil_name & evil_db!
    mcp_cmd = watches_arg.split(" via ", 1)[1]
    mcp_argv = shlex.split(mcp_cmd)
    assert mcp_argv[mcp_argv.index("--advisor-source") + 1] == evil_name
    assert mcp_argv[mcp_argv.index("--db") + 1] == evil_db


def test_advisor_open_cap_holds_under_concurrent_threads(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path, "race_repo")
    db_path = tmp_path / "race.db"
    store = KapiStore(db_path)
    goal = store.create_goal(
        repo_root=repo, title="race", objective="atomic cap", oracle_cmd="true",
        base_branch="main", generator_profile="codex", verifier_profile="claude",
        budget_policy="observe", request_id="req-race-1",
    )
    gid = goal["goal_id"]
    # Pre-seed to cap - 5 so 20 concurrent writers race for the final 5 slots.
    for i in range(mcp_server.MAX_OPEN_ADVISORIES_PER_GOAL - 5):
        store.add_advisory(gid, severity="info", message=f"seed-{i}", source="seed")

    def _add_one(idx: int) -> dict[str, Any]:
        resp = mcp_server.handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {
                    "name": "kapi_goal_advise",
                    "arguments": {"action": "add", "goal_id": gid, "severity": "info", "message": f"race-{idx}"},
                },
            },
            db_path=db_path,
            advisor=True,
            advisor_source="race-bot",
        )
        assert resp is not None
        return json.loads(resp["result"]["content"][0]["text"])

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_add_one, range(20)))

    succeeded = [r for r in results if r.get("ok") is True]
    capped = [r for r in results if r.get("error") == "advisory_open_limit_reached"]
    assert len(succeeded) == 5
    assert len(capped) == 15
    assert len(store.list_advisories(gid, open_only=True)) == mcp_server.MAX_OPEN_ADVISORIES_PER_GOAL


@pytest.mark.parametrize("bad_usd", [None, True, False, float("nan"), float("inf"), float("-inf"), "abc", ""])
def test_sync_approvals_ignores_non_finite_or_bool_needed_usd(tmp_path: Path, bad_usd: Any) -> None:
    repo = _make_git_repo(tmp_path, "usd_repo")
    store = KapiStore(tmp_path / "usd.db")
    goal = store.create_goal(
        repo_root=repo, title="usd", objective="usd safety", oracle_cmd="true",
        base_branch="main", generator_profile="codex", verifier_profile="claude",
        budget_policy="observe", execution_runtime="orca", request_id="req-usd-1",
    )
    gid = goal["goal_id"]
    store.upsert_orca_binding(goal_id=gid, run_id="run-usd", coordinator_handle="term-usd")
    store.pause_with_approval(
        goal_id=gid, expected_revision=int(goal["revision"]),
        phase="needs_human", blocked_code="budget_exceeded", blocked_message="cap",
        approval_kind="budget_exceeded", approval_title="Cap",
        details={"needed_usd": bad_usd},
    )
    questions: list[str] = []

    def _runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[2] == "task-create":
            return subprocess.CompletedProcess(cmd, 0, '{"task":{"id":"otask-usd"}}', "")
        if cmd[2] == "gate-create":
            questions.append(cmd[cmd.index("--question") + 1])
            return subprocess.CompletedProcess(cmd, 0, '{"gate":{"id":"ogate-usd"}}', "")
        raise AssertionError(cmd)

    cli = orca_client.OrcaClient(coordinator_handle="term-usd", runner=_runner)
    created = orca_worker.sync_approvals_to_gates(store, gid, client=cli)
    assert len(created) == 1 and "needed_usd=" not in questions[0]


# ── G5: Historical Defect Replay Proof for G2 AST Ratchet ────────────────


def test_g2_ast_ratchet_catches_all_orca_client_double_anti_patterns() -> None:
    find_orca_client_double_violations = _load_ratchet_checker()
    bad_fixtures = {
        "subclass_direct.py": "class _Fake(OrcaClient):\n    pass\n",
        "subclass_attr.py": "class _Fake(orca_client.OrcaClient):\n    pass\n",
        "subclass_alias_import.py": "from kapi.v3.orca_client import OrcaClient as OC\nclass _Fake(OC):\n    pass\n",
        "subclass_alias_assign.py": "OC = orca_client.OrcaClient\nclass _Fake(OC):\n    pass\n",
        "monkeypatch_direct.py": "monkeypatch.setattr(OrcaClient, 'deny', lambda *a: None)\n",
        "monkeypatch_attr.py": "monkeypatch.setattr(orca_client.OrcaClient, 'worker_abandon', lambda *a: None)\n",
        "monkeypatch_mod_attr.py": "monkeypatch.setattr(orca_worker, 'OrcaClient', _Fake)\n",
        "monkeypatch_dotted.py": "monkeypatch.setattr('kapi.v3.orca_client.OrcaClient.deny', lambda *a: None)\n",
        "monkeypatch_kw.py": "monkeypatch.setattr(target=OrcaClient, name='deny', value=fake)\n",
        "patch_dotted.py": "mock.patch('kapi.v3.orca_client.OrcaClient.deny')\n",
        "patch_mod_dotted.py": "mock.patch('kapi.v3.orca_worker.OrcaClient', _Fake)\n",
        "patch_object.py": "mock.patch.object(OrcaClient, 'gate_resolve')\n",
        "patch_object_mod.py": "mock.patch.object(orca_worker, 'OrcaClient', _Fake)\n",
        "patch_object_kw.py": "mock.patch.object(target=OrcaClient, attribute='deny')\n",
        "assign_class_attr.py": "OrcaClient.worker_abandon = lambda *a: None\n",
        "assign_mod_attr.py": "orca_worker.OrcaClient = _Fake\n",
        "patch_alias_dotted.py": "from kapi.v3.orca_client import OrcaClient as OC\npatch(target='__main__.OC.worker_stop')\n",
        "try_import_chained_alias.py": (
            "try:\n"
            "    from kapi.v3.orca_client import OrcaClient as OC\n"
            "except ImportError:\n"
            "    raise\n"
            "Client = OC\n"
            "patch.object(Client, 'worker_stop', None)\n"
        ),
    }
    for fname, src in bad_fixtures.items():
        found = find_orca_client_double_violations(ast.parse(src, filename=fname), fname)
        assert found, f"G2 AST ratchet failed to catch {fname}"

    good_src = (
        "class _Harness:\n"
        "    def client(self):\n"
        "        return orca_client.OrcaClient(runner=self.runner)\n"
    )
    assert find_orca_client_double_violations(ast.parse(good_src, filename="good.py"), "good.py") == []
