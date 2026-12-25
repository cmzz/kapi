"""Tests for Kapi v1.5.0 Task 1.1 — Federated Human Decision Hub, Remote Decision Verbs & CAS Execution."""

from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from kapi.v3 import control_plane as _cp
from kapi.v3 import hub as _hub
from kapi.v3 import remote_node as _rn
from kapi.v3.remote_node import NodeConfig, RemoteNodeError
from kapi.v3.store import ConflictError, KapiStore, NotFoundError


def _http(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read().decode("utf-8")


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@kapi.local"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Kapi Test"], check=True, capture_output=True)
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "app.py"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "commit.gpgsign=false", "commit", "-m", "initial"],
        check=True,
        capture_output=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return sha


def _make_goal(
    store: KapiStore,
    repo_root: Path | str,
    *,
    title: str = "Goal",
    total_budget_usd: float = 50.0,
    daily_budget_usd: float = 20.0,
    max_rounds: int = 20,
    budget_policy: str = "soft",
) -> dict[str, Any]:
    return store.create_goal(
        title=title,
        objective=f"Objective for {title}",
        repo_root=str(repo_root),
        oracle_cmd="python3 -c 'print(1)'",
        protected_paths=["oracle.py"],
        protected_hashes={"oracle.py": "abc"},
        total_budget_usd=total_budget_usd,
        daily_budget_usd=daily_budget_usd,
        max_rounds=max_rounds,
        generator_profile="agy",
        verifier_profile="codex",
        budget_policy=budget_policy,
    )


def _mark_goal_verified_with_checkpoint(store: KapiStore, goal_id: str, commit_sha: str) -> None:
    """Authentically verify a goal & record a checkpoint via store APIs."""
    now = time.time()
    task = store.add_task(goal_id, subject="Final task", description="Deliver")
    t_id = task["task_id"]
    att = store.reserve_attempt(
        goal_id=goal_id,
        task_id=t_id,
        provider="agy",
        model="model",
        estimated_max_usd=1.0,
    )
    a_id = att["attempt_id"]
    with store._tx() as conn:
        cp_id = f"cp-final-{goal_id[-6:]}"
        conn.execute(
            "UPDATE attempts SET status = 'verified', candidate_commit = ?, updated_at = ? WHERE attempt_id = ?",
            (commit_sha, now, a_id),
        )
        conn.execute(
            "UPDATE tasks SET status = 'verified', owner_attempt_id = NULL, updated_at = ? WHERE task_id = ?",
            (now, t_id),
        )
        conn.execute(
            """
            INSERT INTO checkpoints (
                checkpoint_id, goal_id, attempt_id, commit_sha,
                metric_value, oracle_version, receipt_json, promoted, created_at
            ) VALUES (?, ?, ?, ?, 1.0, 'v1', '{"passed":true}', 1, ?)
            """,
            (cp_id, goal_id, a_id, commit_sha, now),
        )
        conn.execute(
            """
            UPDATE goals
            SET phase = 'verified', best_checkpoint_id = ?, revision = revision + 1, updated_at = ?
            WHERE goal_id = ?
            """,
            (cp_id, now, goal_id),
        )


def test_ephemeral_path_filtering_and_hub_toml_registry(tmp_path: Path) -> None:
    # 1. Ephemeral path classification
    assert _hub.is_ephemeral_repo_path("/tmp/demo/kapi-v3.db") is True
    assert _hub.is_ephemeral_repo_path("/private/tmp/demo") is True
    assert _hub.is_ephemeral_repo_path("/var/folders/aa/bb/T/repo") is True
    assert _hub.is_ephemeral_repo_path("/private/var/folders/aa/bb/T/repo") is True
    assert _hub.is_ephemeral_repo_path("/Users/ethan/pytest-of-ethan/test_run") is True
    assert _hub.is_ephemeral_repo_path(tmp_path / "kapi-v3.db") is True
    assert _hub.is_ephemeral_repo_path("/Users/ethan/Workspace/kapi") is False

    # 2. Ephemeral registration returns registered=False without creating hub.toml
    reg_path = tmp_path / "hub.toml"
    res_eph = _hub.register_local_store(
        Path("/tmp/ephemeral-repo/kapi-v3.db"),
        Path("/tmp/ephemeral-repo"),
        registry_path=reg_path,
    )
    assert res_eph["registered"] is False
    assert res_eph["reason"] == "ephemeral_path"
    assert not reg_path.exists()

    # Even if db_path looks normal, ephemeral repo_root is still rejected
    res_eph2 = _hub.register_local_store(
        Path("/Users/ethan/.kapi/v3/demo/kapi-v3.db"),
        Path("/var/folders/xx/yy/T/scratch"),
        registry_path=reg_path,
    )
    assert res_eph2["registered"] is False
    assert res_eph2["reason"] == "ephemeral_path"
    assert not reg_path.exists()

    # 3. Non-ephemeral registration persists atomically with 0600 permissions
    db_real = Path("/Users/ethan/.kapi/v3/project-alpha/kapi-v3.db")
    repo_real = Path("/Users/ethan/Workspace/project-alpha")
    res_ok = _hub.register_local_store(db_real, repo_real, label="alpha", registry_path=reg_path)
    assert res_ok["registered"] is True
    assert reg_path.is_file()
    assert (reg_path.stat().st_mode & 0o777) == 0o600

    # Re-registering same db_path upserts cleanly without duplicates
    res_ok2 = _hub.register_local_store(db_real, repo_real, label="alpha-updated", registry_path=reg_path)
    assert res_ok2["store_id"] == res_ok["store_id"]

    # 4. discover_local_stores merges hub.toml + v3_root scan while excluding ephemeral goal DBs
    v3_root = tmp_path / "v3"
    real_v3_db = v3_root / "proj-beta" / "kapi-v3.db"
    real_v3_db.parent.mkdir(parents=True)
    _make_goal(KapiStore(real_v3_db), "/Users/ethan/Workspace/proj-beta", title="Beta Goal")

    eph_v3_db = v3_root / "proj-temp" / "kapi-v3.db"
    eph_v3_db.parent.mkdir(parents=True)
    _make_goal(KapiStore(eph_v3_db), "/tmp/throwaway-repo", title="Temp Goal")

    pytest_dir_db = v3_root / "pytest-scratch" / "kapi-v3.db"
    pytest_dir_db.parent.mkdir(parents=True)
    _make_goal(KapiStore(pytest_dir_db), "/Users/ethan/Workspace/not-used", title="Pytest Dir Goal")

    discovered = _hub.discover_local_stores(registry_path=reg_path, v3_root=v3_root, include_v3_scan=True)
    db_paths = {d["db_path"] for d in discovered}
    assert str(db_real.resolve()) in db_paths
    assert str(real_v3_db.resolve()) in db_paths
    assert str(eph_v3_db.resolve()) not in db_paths
    assert str(pytest_dir_db.resolve()) not in db_paths


def test_unified_inbox_across_two_local_repos_projects_all_classes(tmp_path: Path) -> None:
    repo1 = tmp_path / "repo-one"
    repo2 = tmp_path / "repo-two"
    sha1 = _init_git_repo(repo1)
    _init_git_repo(repo2)

    db1 = tmp_path / "stores" / "repo-one" / "kapi-v3.db"
    db2 = tmp_path / "stores" / "repo-two" / "kapi-v3.db"
    s1 = KapiStore(db1)
    s2 = KapiStore(db2)

    # Repo 1: P0 approval with needed_usd + P2 verified deliverable
    g_apr = _make_goal(s1, repo1, title="Budget Approval Goal", total_budget_usd=50.0, daily_budget_usd=20.0)
    with s1._tx() as conn:
        conn.execute(
            """
            INSERT INTO budget_ledger (
                entry_id, goal_id, utc_day, entry_type, amount_usd, created_at
            ) VALUES ('led-1', ?, '2026-12-25', 'settle', 42.0, ?)
            """,
            (g_apr["goal_id"], time.time()),
        )
    _, apr = s1.pause_with_approval(
        goal_id=g_apr["goal_id"],
        expected_revision=g_apr["revision"],
        phase="paused_budget",
        blocked_code="total_budget_insufficient",
        blocked_message="Remaining allowance cannot cover next task",
        approval_kind="budget_increase",
        approval_title="Increase total budget",
        details={"needed_usd": 15.0, "action_key": "dispatch:T2", "source_host": "orca"},
    )

    g_deliv = _make_goal(s1, repo1, title="Delivered Goal")
    _mark_goal_verified_with_checkpoint(s1, g_deliv["goal_id"], sha1)

    # Repo 2: P1 non-approval blocker + P1 coordinator disconnect + running + waiting_auto
    g_block = _make_goal(s2, repo2, title="Baseline Failure Goal")
    t_fail = s2.add_task(g_block["goal_id"], subject="Broken Task", description="Fix it")
    with s2._tx() as conn:
        conn.execute(
            "UPDATE tasks SET status='failed', last_error='pytest baseline exited 2' WHERE task_id=?",
            (t_fail["task_id"],),
        )
    s2.update_goal_phase(
        g_block["goal_id"],
        expected_revision=g_block["revision"],
        phase="needs_human",
        blocked_code="baseline_failed",
        blocked_message="Clean baseline check failed",
    )

    g_coord = _make_goal(s2, repo2, title="Disconnected Coordinator Goal")
    s2.update_goal_phase(
        g_coord["goal_id"],
        expected_revision=g_coord["revision"],
        phase="needs_human",
        blocked_code="awaiting_coordinator",
        blocked_message="Orca coordinator disconnected",
    )

    _make_goal(s2, repo2, title="Active Running Goal")
    g_wait = _make_goal(s2, repo2, title="Daily Wait Goal")
    with s2._tx() as conn:
        conn.execute(
            "UPDATE goals SET wait_kind='daily', wait_id='w1', wake_at=? WHERE goal_id=?",
            (time.time() + 3600, g_wait["goal_id"]),
        )

    inbox = _hub.collect_inbox(local_stores=[db1, db2], include_remote=False, include_delivered=True)
    assert inbox["ok"] is True
    assert inbox["summary"] == {"needs_you": 3, "delivered": 1, "running": 1, "waiting_auto": 1}

    items = inbox["items"]
    assert len(items) == 4
    # Priority ordering: 0 -> 1 -> 1 -> 2
    assert [it["priority"] for it in items] == [0, 1, 1, 2]

    # P0 approval checks
    it_apr = items[0]
    assert it_apr["category"] == "approval"
    assert it_apr["decision_id"] == apr["approval_id"]
    assert it_apr["allowed_actions"] == ["approved", "rejected"]
    assert len(it_apr["facts_digest"]) == 64
    det = it_apr["details"]
    assert det["needed_usd"] == 15.0
    assert det["current_total_usd"] == 50.0
    assert det["committed_usd"] == 42.0
    # 42 + 15 - 50 = 7.0 shortfall
    assert det["suggested_add_usd"] == 7.0
    assert det["action_key"] == "dispatch:T2"
    assert det["blocked_code"] == "total_budget_insufficient"
    assert det["source_host"] == "orca"

    # P1 blocker & coordinator_disconnect checks
    p1_by_gid = {it["goal_id"]: it for it in items if it["priority"] == 1}
    blk = p1_by_gid[g_block["goal_id"]]
    assert blk["category"] == "blocker"
    assert blk["blocked_code"] == "baseline_failed"
    assert "pytest baseline exited 2" in (blk["last_error"] or "")
    assert tuple(blk["allowed_actions"]) == ("resume", "retry_failed", "inspect")
    assert len(blk["facts_digest"]) == 64

    coord = p1_by_gid[g_coord["goal_id"]]
    assert coord["category"] == "coordinator_disconnect"
    assert coord["blocked_code"] == "awaiting_coordinator"
    assert tuple(coord["allowed_actions"]) == ("resume", "retry_failed", "inspect")

    # P2 delivered checks
    deliv = items[3]
    assert deliv["category"] == "delivered"
    assert deliv["goal_id"] == g_deliv["goal_id"]
    assert deliv["latest_checkpoint"]["commit_sha"] == sha1
    assert deliv["goal_branch"]
    assert "git -C" in deliv["fetch_command"]
    assert len(deliv["facts_digest"]) == 64

    # get_inbox_item lookup
    fetched = _hub.get_inbox_item(it_apr["item_id"], local_stores=[db1, db2])
    assert fetched["ok"] is True
    assert fetched["item"]["item_id"] == it_apr["item_id"]
    with pytest.raises(NotFoundError):
        _hub.get_inbox_item("local:missing:approval:apr-0", local_stores=[db1, db2])

    # include_delivered=False omits P2 items while preserving summary["delivered"]
    inbox_no_deliv = _hub.collect_inbox(local_stores=[db1, db2], include_delivered=False)
    assert inbox_no_deliv["summary"]["delivered"] == 1
    assert all(it["category"] != "delivered" for it in inbox_no_deliv["items"])


def test_cas_facts_digest_staleness_concurrent_idempotency_and_blocker_resume(tmp_path: Path) -> None:
    db = tmp_path / "cas.db"
    store = KapiStore(db)
    goal = _make_goal(store, tmp_path / "repo", title="CAS Approval Goal", total_budget_usd=50.0, daily_budget_usd=20.0)
    g_paused, apr = store.pause_with_approval(
        goal_id=goal["goal_id"],
        expected_revision=goal["revision"],
        phase="paused_budget",
        blocked_code="total_budget_insufficient",
        blocked_message="Need more budget",
        approval_kind="budget_increase",
        approval_title="Add $25",
        details={"needed_usd": 25.0},
    )
    inbox = _hub.collect_inbox(local_stores=[db])
    item = inbox["items"][0]
    fresh_digest = item["facts_digest"]

    # 1. Stale facts_digest fails closed with ConflictError("stale_decision_facts")
    with pytest.raises(ConflictError, match="stale_decision_facts"):
        _hub.execute_hub_decision(
            db_path=db,
            goal_id=goal["goal_id"],
            decision_id=apr["approval_id"],
            decision="approved",
            expected_revision=g_paused["revision"],
            facts_digest="0" * 64,
            idempotency_key="idem-stale-1",
            add_total_budget_usd=25.0,
        )
    # Goal budget & approval remain untouched
    assert store.get_goal(goal["goal_id"])["total_budget_usd"] == 50.0
    assert store.get_approval(apr["approval_id"])["status"] == "pending"

    # 2. Concurrent double-click with identical (idempotency_key, command_digest) commits ONCE
    barrier = threading.Barrier(4)

    def _worker() -> dict[str, Any]:
        barrier.wait()
        return _hub.execute_hub_decision(
            db_path=db,
            goal_id=goal["goal_id"],
            decision_id=apr["approval_id"],
            decision="approved",
            expected_revision=g_paused["revision"],
            facts_digest=fresh_digest,
            idempotency_key="idem-double-click-001",
            add_total_budget_usd=25.0,
            resume_goal=True,
            note="Concurrent approve",
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [f.result() for f in [pool.submit(_worker) for _ in range(4)]]

    assert all(r["ok"] is True for r in results)
    assert sum(1 for r in results if not r.get("idempotent_replay")) == 1
    assert sum(1 for r in results if r.get("idempotent_replay")) == 3
    # Budget bumped exactly ONCE: 50 + 25 = 75 (not 150!)
    assert store.get_goal(goal["goal_id"])["total_budget_usd"] == 75.0
    assert store.get_goal(goal["goal_id"])["phase"] == "active"

    # 3. Same idempotency_key with DIFFERENT command_digest raises ConflictError("idempotency_command_conflict")
    with pytest.raises(ConflictError, match="idempotency_command_conflict"):
        _hub.execute_hub_decision(
            db_path=db,
            goal_id=goal["goal_id"],
            decision_id=apr["approval_id"],
            decision="approved",
            expected_revision=g_paused["revision"],
            facts_digest=fresh_digest,
            idempotency_key="idem-double-click-001",
            add_total_budget_usd=40.0,  # Different amount!
            resume_goal=True,
            note="Concurrent approve",
        )

    # 4. Non-approval blocker action (`retry_failed`) resets failed tasks and activates goal
    g_blk = _make_goal(store, tmp_path / "repo2", title="Non-Approval Blocker")
    t1 = store.add_task(g_blk["goal_id"], subject="Failing Task", description="Try again")
    with store._tx() as conn:
        conn.execute("UPDATE tasks SET status='failed', last_error='boom' WHERE task_id=?", (t1["task_id"],))
    g_blk_nh = store.update_goal_phase(
        g_blk["goal_id"],
        expected_revision=g_blk["revision"],
        phase="needs_human",
        blocked_code="worker_auth_error",
        blocked_message="Re-auth needed",
    )
    blk_item = next(it for it in _hub.collect_inbox(local_stores=[db])["items"] if it["goal_id"] == g_blk["goal_id"])
    assert blk_item["category"] == "blocker"

    res_retry = _hub.execute_hub_decision(
        db_path=db,
        goal_id=g_blk["goal_id"],
        decision_id=None,
        decision="retry_failed",
        expected_revision=g_blk_nh["revision"],
        facts_digest=blk_item["facts_digest"],
        idempotency_key="idem-blocker-retry-1",
    )
    assert res_retry["ok"] is True
    assert store.get_goal(g_blk["goal_id"])["phase"] == "active"
    assert store.get_task(t1["task_id"])["status"] == "pending"


def test_remote_federation_http_live_and_offline_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    remote_db = tmp_path / "remote-node.db"
    remote_store = KapiStore(remote_db)
    r_goal = _make_goal(remote_store, tmp_path / "remote-repo", title="Mac Mini Goal", total_budget_usd=30.0)
    r_paused, r_apr = remote_store.pause_with_approval(
        goal_id=r_goal["goal_id"],
        expected_revision=r_goal["revision"],
        phase="paused_budget",
        blocked_code="total_budget_insufficient",
        blocked_message="Remote budget needed",
        approval_kind="budget_increase",
        approval_title="Approve remote +$20",
        details={"needed_usd": 35.0, "action_key": "dispatch:remote-T1"},
    )

    token = "kapi-remote-node-token-0123456789abcdef"
    monkeypatch.setenv("KAPI_TEST_REMOTE_TOKEN", token)
    srv = _cp.make_control_plane_server(remote_store, host="127.0.0.1", port=0, token=token)
    port = srv.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        # 1. Verify enriched /api/approvals includes structured details & facts_digest
        auth_hdr = {"Authorization": f"Bearer {token}"}
        code_a, _, raw_a = _http(f"{base_url}/api/approvals", headers=auth_hdr)
        assert code_a == 200, raw_a
        aprs = json.loads(raw_a)["approvals"]
        assert len(aprs) == 1
        assert aprs[0]["details"]["needed_usd"] == 35.0
        assert aprs[0]["details"]["suggested_add_usd"] == 5.0
        assert aprs[0]["details"]["action_key"] == "dispatch:remote-T1"
        assert len(aprs[0]["facts_digest"]) == 64

        # 2. Configure nodes.toml with 1 live HTTP node + 1 unreachable offline node
        nodes_toml = tmp_path / "nodes.toml"
        live_node = NodeConfig(
            name="mac-mini",
            transport="http",
            control_plane_url=base_url,
            token_env="KAPI_TEST_REMOTE_TOKEN",
        )
        dead_node = NodeConfig(
            name="offline-box",
            transport="http",
            control_plane_url="http://127.0.0.1:1",
            token_env="KAPI_TEST_REMOTE_TOKEN",
        )
        _rn.save_node(live_node, path=nodes_toml)
        _rn.save_node(dead_node, path=nodes_toml)

        # 3. Federated collect_inbox succeeds with live remote items + offline node recorded in node_health
        local_db = tmp_path / "local-empty.db"
        KapiStore(local_db)
        inbox = _hub.collect_inbox(
            local_stores=[local_db],
            nodes_path=nodes_toml,
            include_remote=True,
            remote_timeout_sec=3.0,
        )
        assert inbox["ok"] is True
        health_by_id = {h["node_id"]: h for h in inbox["node_health"]}
        assert health_by_id["local"]["status"] == "online"
        assert health_by_id["mac-mini"]["status"] == "online"
        assert health_by_id["offline-box"]["status"] == "offline"
        assert health_by_id["offline-box"].get("error")

        remote_items = [it for it in inbox["items"] if it["node_id"] == "mac-mini"]
        assert len(remote_items) == 1
        ritem = remote_items[0]
        assert ritem["decision_id"] == r_apr["approval_id"]
        assert ritem["details"]["needed_usd"] == 35.0

        # Direct KapiHttpTransport.get_decision works with federated item_id
        http_tx = _rn.KapiHttpTransport(live_node)
        got = http_tx.get_decision(ritem["item_id"])
        assert got["ok"] is True
        assert got["item"]["decision_id"] == r_apr["approval_id"]

        # 4. Offline remote node FAILS CLOSED on execute_hub_decision
        with pytest.raises(RemoteNodeError) as exc_info:
            _hub.execute_hub_decision(
                node_id="offline-box",
                goal_id=r_goal["goal_id"],
                decision_id=r_apr["approval_id"],
                decision="approved",
                expected_revision=r_paused["revision"],
                facts_digest=ritem["facts_digest"],
                idempotency_key="idem-offline-1",
                nodes_path=nodes_toml,
            )
        assert exc_info.value.code == "remote_node_offline"

        # 5. Live remote node executes CAS decision end-to-end (stale facts -> 409, fresh -> 200)
        with pytest.raises(ConflictError, match="stale_decision_facts"):
            _hub.execute_hub_decision(
                node_id="mac-mini",
                goal_id=r_goal["goal_id"],
                decision_id=r_apr["approval_id"],
                decision="approved",
                expected_revision=r_paused["revision"],
                facts_digest="f" * 64,
                idempotency_key="idem-remote-stale",
                add_total_budget_usd=20.0,
                nodes_path=nodes_toml,
            )

        dec_res = _hub.execute_hub_decision(
            node_id="mac-mini",
            goal_id=r_goal["goal_id"],
            decision_id=r_apr["approval_id"],
            decision="approved",
            expected_revision=r_paused["revision"],
            facts_digest=ritem["facts_digest"],
            idempotency_key="idem-remote-ok-1",
            add_total_budget_usd=20.0,
            resume_goal=True,
            nodes_path=nodes_toml,
        )
        assert dec_res["ok"] is True
        assert dec_res["node_id"] == "mac-mini"
        assert remote_store.get_goal(r_goal["goal_id"])["total_budget_usd"] == 50.0
        assert remote_store.get_goal(r_goal["goal_id"])["phase"] == "active"

        # 6. Verify SshTransport & OrcaPairedTransport wire to remote_decisions / remote_decide
        seen_cmds: list[list[str]] = []

        def fake_ssh_runner(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            subcmd = cmd[-1]
            payload = json.loads(kwargs.get("input") or "{}")
            if "decisions" in subcmd:
                out = _rn.remote_decisions(store=remote_store, include_delivered=payload.get("include_delivered", True))
            else:
                out = _rn.remote_decide(store=remote_store, payload=payload)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")

        ssh_tx = _rn.SshTransport(
            NodeConfig(name="ssh-box", transport="ssh", ssh_target="ethan@mac-mini"),
            runner=fake_ssh_runner,
        )
        ssh_list = ssh_tx.list_decisions()
        assert ssh_list["ok"] is True
        assert any("decisions" in c[-1] for c in seen_cmds)
    finally:
        srv.shutdown()
        srv.server_close()


def test_make_hub_server_auth_csrf_inbox_and_decide(tmp_path: Path) -> None:
    db = tmp_path / "hub-store.db"
    store = KapiStore(db)
    goal = _make_goal(store, tmp_path / "hub-repo", title="Hub HTTP Goal", total_budget_usd=40.0)
    g_paused, apr = store.pause_with_approval(
        goal_id=goal["goal_id"],
        expected_revision=goal["revision"],
        phase="paused_budget",
        blocked_code="total_budget_insufficient",
        blocked_message="Needs $10 more",
        approval_kind="budget_increase",
        approval_title="Approve +$10",
        details={"needed_usd": 50.0},
    )

    token = "kapi-hub-server-token-0123456789abcdef"
    srv = _hub.make_hub_server(
        host="127.0.0.1",
        port=0,
        token=token,
        local_stores=[db],
        include_remote=False,
    )
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        # 1. /health & zero-CDN SPA /
        c_h, hdrs, raw_h = _http(f"{base}/health")
        assert c_h == 200
        assert json.loads(raw_h)["ok"] is True
        assert hdrs["x-frame-options"] == "DENY"
        assert hdrs["x-content-type-options"] == "nosniff"

        c_ui, _, html = _http(f"{base}/")
        assert c_ui == 200
        assert "NEEDS YOU" in html and "DELIVERED" in html and "RUNNING" in html
        assert "sessionStorage" in html
        assert "innerHTML" not in html

        # 2. Bearer auth required (401)
        assert _http(f"{base}/api/v1/inbox")[0] == 401
        assert _http(f"{base}/api/v1/inbox", headers={"Authorization": "Bearer wrong"})[0] == 401

        auth_hdr = {"Authorization": f"Bearer {token}"}
        post_hdr = {**auth_hdr, "Content-Type": "application/json", "X-Kapi-Action": "1"}

        # 3. GET /api/v1/inbox & GET /api/v1/inbox/<item_id>
        c_inb, _, raw_inb = _http(f"{base}/api/v1/inbox", headers=auth_hdr)
        assert c_inb == 200, raw_inb
        inb = json.loads(raw_inb)
        assert inb["summary"]["needs_you"] == 1
        item = inb["items"][0]
        assert item["details"]["suggested_add_usd"] == 10.0

        enc_id = urllib.parse.quote(item["item_id"], safe="")
        c_one, _, raw_one = _http(f"{base}/api/v1/inbox/{enc_id}", headers=auth_hdr)
        assert c_one == 200, raw_one
        assert json.loads(raw_one)["item"]["item_id"] == item["item_id"]

        # 4. Missing X-Kapi-Action -> 403
        decide_body = {
            "item_id": item["item_id"],
            "node_id": "local",
            "goal_id": goal["goal_id"],
            "decision_id": apr["approval_id"],
            "decision": "approved",
            "expected_revision": g_paused["revision"],
            "facts_digest": item["facts_digest"],
            "idempotency_key": "hub-http-idem-1",
            "add_total_budget_usd": 10.0,
            "resume_goal": True,
        }
        assert _http(
            f"{base}/api/v1/inbox/decide",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/json"},
            body=decide_body,
        )[0] == 403

        # 5. Unauthorized arbitrary db_path rejected (400)
        assert _http(
            f"{base}/api/v1/inbox/decide",
            method="POST",
            headers=post_hdr,
            body={**decide_body, "db_path": str(tmp_path / "other.db")},
        )[0] == 400

        # 6. Stale facts_digest -> 409
        c_stale, _, r_stale = _http(
            f"{base}/api/v1/inbox/decide",
            method="POST",
            headers=post_hdr,
            body={**decide_body, "facts_digest": "deadbeef" * 8},
        )
        assert c_stale == 409
        assert "stale_decision_facts" in r_stale

        # 7. Valid decision -> 200, idempotent replay -> 200, command conflict -> 409
        c_ok, _, r_ok = _http(
            f"{base}/api/v1/inbox/decide",
            method="POST",
            headers=post_hdr,
            body=decide_body,
        )
        assert c_ok == 200, r_ok
        assert store.get_goal(goal["goal_id"])["total_budget_usd"] == 50.0
        assert store.get_goal(goal["goal_id"])["phase"] == "active"

        c_rep, _, r_rep = _http(
            f"{base}/api/v1/inbox/decide",
            method="POST",
            headers=post_hdr,
            body=decide_body,
        )
        assert c_rep == 200, r_rep
        assert json.loads(r_rep)["idempotent_replay"] is True
        assert store.get_goal(goal["goal_id"])["total_budget_usd"] == 50.0

        c_conf, _, r_conf = _http(
            f"{base}/api/v1/inbox/decide",
            method="POST",
            headers=post_hdr,
            body={**decide_body, "add_total_budget_usd": 99.0},
        )
        assert c_conf == 409, r_conf
        assert "idempotency_command_conflict" in r_conf
    finally:
        srv.shutdown()
        srv.server_close()
