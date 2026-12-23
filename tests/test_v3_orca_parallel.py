"""Phase 2 tests: per-task heterogeneous routing, disjoint-scope parallelism,
v3 serial Merge Queue (ref-pinning, revision-revocation safety, conflict & regression
eviction), structured messaging (send/poll/reply), and Kapi-authoritative Gate mirror.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kapi.v3 import daemon, host, merge_queue_v3, orca_worker, router
from kapi.v3.orca_client import OrcaClient
from kapi.v3.store import ConflictError, KapiStore
from test_v3_orca_runtime import FakeOrcaHarness, _git


@pytest.fixture()
def monorepo(tmp_path: Path) -> Path:
    repo = tmp_path / "monorepo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@local")
    (repo / "frontend").mkdir()
    (repo / "backend").mkdir()
    (repo / "integration").mkdir()
    (repo / "frontend" / "ui.txt").write_text("fe:0\n", encoding="utf-8")
    (repo / "backend" / "api.txt").write_text("be:0\n", encoding="utf-8")
    (repo / "integration" / "e2e.txt").write_text("e2e:0\n", encoding="utf-8")
    (repo / "judge.py").write_text(
        "import json, os, pathlib, sys\n"
        "out = pathlib.Path(os.environ['KAPI_ORACLE_OUT'])\n"
        "fe = pathlib.Path('frontend/ui.txt').read_text().strip()\n"
        "be = pathlib.Path('backend/api.txt').read_text().strip()\n"
        "e2e = pathlib.Path('integration/e2e.txt').read_text().strip()\n"
        "if 'BAD_COMBO' in (fe + be) or (fe == 'fe:v2' and be == 'be:v2_incompatible'):\n"
        "    out.write_text(json.dumps({'passed': False, 'metric': 0}), encoding='utf-8')\n"
        "    sys.exit(1)\n"
        "score = 10\n"
        "if fe == 'fe:v2': score += 30\n"
        "if be == 'be:v2': score += 30\n"
        "if e2e == 'e2e:ok' and fe == 'fe:v2' and be == 'be:v2': score += 30\n"
        "out.write_text(json.dumps({'passed': True, 'metric': score}), encoding='utf-8')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init monorepo")
    return repo


# ── Disjoint Scope Unit Matrix ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (["frontend"], ["backend"], True),
        (["./frontend/"], ["backend/src"], True),
        (["src/api"], ["src/api/auth.py"], False),
        (["src/api/auth.py"], ["src/api"], False),
        (["src/a.py"], ["src/a.py"], False),
        ([], ["backend"], False),
        (["."], ["backend"], False),
        (["*"], ["frontend"], False),
        (["frontend", "shared"], ["backend", "shared/types.ts"], False),
        (["frontend/a.ts", "frontend/b.ts"], ["backend/a.py", "docs/readme.md"], True),
    ],
)
def test_scopes_disjoint_canonical_matrix(a: list[str], b: list[str], expected: bool):
    assert merge_queue_v3.scopes_disjoint(a, b) is expected


# ── Flagship Scenario: Dual-Harness Parallel FE + BE -> Integration Dep ──


def test_parallel_heterogeneous_harnesses_and_serial_merge_queue(monorepo: Path, tmp_path: Path):
    store = KapiStore(tmp_path / "kapi.db")
    prot = daemon._oracle.snapshot_protected_hashes(monorepo, ["judge.py"])
    goal = store.create_goal(
        title="Org Asset Migration",
        objective="FE (claude) + BE (codex) in parallel, then integration (mimo)",
        repo_root=monorepo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=prot,
        target_metric=100.0,
        generator_profile="claude",
        verifier_profile="agy",
        budget_policy="soft",
        execution_runtime="orca",
        max_concurrency=2,
        host="orca",
    )
    gid = goal["goal_id"]
    profiles = router.load_profiles()

    t_fe = store.add_task(
        gid,
        subject="Frontend migration UI",
        description="Update frontend/ui.txt",
        write_scopes=["frontend"],
        generator_profile="claude",
        generator_profile_hash=router.profile_fingerprint(profiles["claude"]),
    )
    t_be = store.add_task(
        gid,
        subject="Backend migration API",
        description="Update backend/api.txt",
        write_scopes=["backend"],
        generator_profile="codex",
        generator_profile_hash=router.profile_fingerprint(profiles["codex"]),
    )
    t_int = store.add_task(
        gid,
        subject="Integration verification",
        description="Update integration/e2e.txt",
        depends_on=[t_fe["task_id"], t_be["task_id"]],
        write_scopes=["integration"],
        generator_profile="mimo",
        generator_profile_hash=router.profile_fingerprint(profiles["mimo"]),
    )

    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    assert r1["action"] == "orca_dispatched" and len(r1["dispatched"]) == 2
    by_task = {d["task_id"]: d for d in r1["dispatched"]}
    assert by_task[t_fe["task_id"]]["agent_id"] == "claude"
    assert by_task[t_be["task_id"]]["agent_id"] == "codex"
    assert store.get_task(t_int["task_id"])["status"] == "pending"

    fe_att = store.get_attempt(by_task[t_fe["task_id"]]["attempt_id"])
    be_att = store.get_attempt(by_task[t_be["task_id"]]["attempt_id"])
    assert fe_att["base_commit"] == be_att["base_commit"]

    (Path(fe_att["worktree_path"]) / "frontend" / "ui.txt").write_text("fe:v2\n", encoding="utf-8")
    (Path(be_att["worktree_path"]) / "backend" / "api.txt").write_text("be:v2\n", encoding="utf-8")

    harness.dispatches[by_task[t_fe["task_id"]]["dispatch_id"]]["status"] = "completed"
    harness.dispatches[by_task[t_fe["task_id"]]["dispatch_id"]]["outcome"] = "succeeded"
    daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    assert store.get_task(t_fe["task_id"])["status"] == "verified"
    assert store.get_task(t_int["task_id"])["status"] == "pending"

    harness.dispatches[by_task[t_be["task_id"]]["dispatch_id"]]["status"] = "completed"
    harness.dispatches[by_task[t_be["task_id"]]["dispatch_id"]]["outcome"] = "succeeded"
    r3 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    assert store.get_task(t_be["task_id"])["status"] == "verified"
    assert any(a.get("reconciled") == "merge_queue_verified" for a in r3["reconciled"])
    # Temporary pinned merge candidate ref was cleanly removed after verification
    ref_chk = subprocess.run(
        ["git", "-C", str(monorepo), "show-ref", "--verify", merge_queue_v3.merge_candidate_ref(gid, be_att["attempt_id"])],
        capture_output=True,
    )
    assert ref_chk.returncode != 0

    assert r3["action"] == "orca_dispatched"
    int_disp = r3["dispatched"][0]
    assert int_disp["task_id"] == t_int["task_id"] and int_disp["agent_id"] == "mimo-code"
    orca_int_task = harness.tasks[int_disp["orca_task_id"]]
    assert len(orca_int_task["deps"]) == 2 and "Verified Upstream Commits" in orca_int_task["spec"]

    int_att = store.get_attempt(int_disp["attempt_id"])
    int_wt = Path(int_att["worktree_path"])
    assert (int_wt / "frontend" / "ui.txt").read_text().strip() == "fe:v2"
    assert (int_wt / "backend" / "api.txt").read_text().strip() == "be:v2"

    (int_wt / "integration" / "e2e.txt").write_text("e2e:ok\n", encoding="utf-8")
    harness.dispatches[int_disp["dispatch_id"]]["status"] = "completed"
    harness.dispatches[int_disp["dispatch_id"]]["outcome"] = "succeeded"
    daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)

    assert store.get_task(t_int["task_id"])["status"] == "verified"
    assert store.get_goal(gid)["phase"] == "verified"
    assert store.get_goal(gid)["best_metric"] == 100.0


# ── Overlapping Write Scopes Strictly Serialized ─────────────────────────


def test_overlapping_write_scopes_block_parallel_dispatch(monorepo: Path, tmp_path: Path):
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        title="Overlap Test",
        objective="Verify overlapping scopes stay serial",
        repo_root=monorepo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=100.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
        execution_runtime="orca",
        max_concurrency=2,
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="Edit frontend", description="d1", write_scopes=["frontend"])
    t2 = store.add_task(gid, subject="Edit frontend ui", description="d2", write_scopes=["frontend/ui.txt"])

    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)
    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)

    assert len(r1["dispatched"]) == 1 and r1["dispatched"][0]["task_id"] == t1["task_id"]
    assert store.get_task(t2["task_id"])["status"] == "pending"

    with pytest.raises(ConflictError, match="overlapping write_scopes"):
        store.reserve_attempt(
            goal_id=gid,
            task_id=t2["task_id"],
            provider="claude",
            model="claude-sonnet-4-6",
            estimated_max_usd=0.5,
        )


# ── Redline 4: Merge Queue Conflict, Ref Pinning, Revision Safety & Regression ─


def test_merge_queue_rebase_pins_ref_and_evicts_real_git_conflict(monorepo: Path, tmp_path: Path):
    base_sha = _git(monorepo, "rev-parse", "HEAD")
    _git(monorepo, "branch", "kapi-v3/goal-mq", base_sha)

    # Create two diverged commits editing the same file to test real rebase conflict cleanly
    wt_a = tmp_path / "wt_a"
    wt_b = tmp_path / "wt_b"
    _git(monorepo, "worktree", "add", "-b", "br-a", str(wt_a), base_sha)
    _git(monorepo, "worktree", "add", "-b", "br-b", str(wt_b), base_sha)

    (wt_a / "frontend" / "ui.txt").write_text("fe:branchA\n", encoding="utf-8")
    _git(wt_a, "add", ".")
    _git(wt_a, "commit", "-m", "commit A")
    sha_a = _git(wt_a, "rev-parse", "HEAD")
    _git(monorepo, "update-ref", "refs/heads/kapi-v3/goal-mq", sha_a)

    # Branch B cleanly edits backend -> rebase succeeds and PINS refs/kapi/merge-candidates/...
    (wt_b / "backend" / "api.txt").write_text("be:branchB\n", encoding="utf-8")
    _git(wt_b, "add", ".")
    _git(wt_b, "commit", "-m", "commit B clean")
    sha_b_clean = _git(wt_b, "rev-parse", "HEAD")

    rb_ok = merge_queue_v3.rebase_candidate_onto_goal_branch(
        repo_root=monorepo,
        goal_id="goal-mq",
        attempt_id="att-clean",
        goal_branch="kapi-v3/goal-mq",
        old_base_sha=base_sha,
        candidate_commit=sha_b_clean,
    )
    assert rb_ok.status == "rebased" and rb_ok.pinned_ref
    pinned_sha = _git(monorepo, "rev-parse", "--verify", rb_ok.pinned_ref)
    assert pinned_sha == rb_ok.candidate_commit
    merge_queue_v3.cleanup_merge_candidate_ref(monorepo, "goal-mq", "att-clean")

    # Branch B conflicting commit on frontend/ui.txt -> conflict detected, goal_branch untouched!
    (wt_b / "frontend" / "ui.txt").write_text("fe:branchB_CONFLICT\n", encoding="utf-8")
    _git(wt_b, "add", ".")
    _git(wt_b, "commit", "-m", "commit B conflict")
    sha_b_conf = _git(wt_b, "rev-parse", "HEAD")

    rb_conf = merge_queue_v3.rebase_candidate_onto_goal_branch(
        repo_root=monorepo,
        goal_id="goal-mq",
        attempt_id="att-conf",
        goal_branch="kapi-v3/goal-mq",
        old_base_sha=base_sha,
        candidate_commit=sha_b_conf,
    )
    assert rb_conf.status == "conflict"
    assert "frontend/ui.txt" in rb_conf.conflict_files
    assert _git(monorepo, "rev-parse", "refs/heads/kapi-v3/goal-mq") == sha_a


def test_merge_queue_refuses_to_reauthorize_revoked_goal_revision(monorepo: Path, tmp_path: Path):
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        title="Revoked Revision Guard",
        objective="Ensure rebase never refreshes stale goal_revision",
        repo_root=monorepo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=100.0,
        generator_profile="claude",
        verifier_profile="agy",
        budget_policy="soft",
        execution_runtime="orca",
        max_concurrency=2,
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="FE", description="d1", write_scopes=["frontend"])
    t2 = store.add_task(gid, subject="BE", description="d2", write_scopes=["backend"])

    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)
    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    by_task = {d["task_id"]: d for d in r1["dispatched"]}

    att1 = store.get_attempt(by_task[t1["task_id"]]["attempt_id"])
    att2 = store.get_attempt(by_task[t2["task_id"]]["attempt_id"])
    (Path(att1["worktree_path"]) / "frontend" / "ui.txt").write_text("fe:v2\n", encoding="utf-8")
    (Path(att2["worktree_path"]) / "backend" / "api.txt").write_text("be:v2\n", encoding="utf-8")

    # Promote t1, commit t2
    harness.dispatches[by_task[t1["task_id"]]["dispatch_id"]]["status"] = "completed"
    harness.dispatches[by_task[t1["task_id"]]["dispatch_id"]]["outcome"] = "succeeded"
    daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)

    harness.dispatches[by_task[t2["task_id"]]["dispatch_id"]]["status"] = "completed"
    harness.dispatches[by_task[t2["task_id"]]["dispatch_id"]]["outcome"] = "succeeded"
    # Seal t2 into committed, then bump goal revision (pause + resume) BEFORE Merge Queue runs
    with daemon._goal_git_lock(store, gid):
        from kapi.v3 import external

        external._seal_external(store, store.get_goal(gid), store.get_attempt(att2["attempt_id"]))
    cur_g = store.get_goal(gid)
    store.update_goal_phase(gid, phase="paused", expected_revision=int(cur_g["revision"]))
    cur_g2 = store.get_goal(gid)
    store.update_goal_phase(gid, phase="active", expected_revision=int(cur_g2["revision"]))

    # Rebase MUST NOT re-authorize att2 under the new revision!
    vtoken = store.claim_attempt_for_verification(att2["attempt_id"])
    assert vtoken
    cur_att2 = store.get_attempt(att2["attempt_id"])
    with pytest.raises(ConflictError, match="goal authorization changed"):
        store.update_attempt_rebased_candidate(
            attempt_id=att2["attempt_id"],
            verify_token=vtoken,
            expected_old_base=cur_att2["base_commit"],
            expected_old_candidate=cur_att2["candidate_commit"],
            expected_goal_revision=int(cur_att2["goal_revision"]),
            new_base_commit=_git(monorepo, "rev-parse", goal["goal_branch"]),
            new_candidate_commit=cur_att2["candidate_commit"],
            new_artifact_hash="deadbeef",
        )


def test_merge_queue_evicts_post_rebase_oracle_regression(monorepo: Path, tmp_path: Path):
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        title="Regression Eviction",
        objective="Ensure post-rebase Oracle failure evicts without polluting goal_branch",
        repo_root=monorepo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=100.0,
        generator_profile="claude",
        verifier_profile="agy",
        budget_policy="soft",
        execution_runtime="orca",
        max_concurrency=2,
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="FE", description="d1", write_scopes=["frontend"])
    t2 = store.add_task(gid, subject="BE", description="d2", write_scopes=["backend"])

    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)
    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    by_task = {d["task_id"]: d for d in r1["dispatched"]}

    att1 = store.get_attempt(by_task[t1["task_id"]]["attempt_id"])
    att2 = store.get_attempt(by_task[t2["task_id"]]["attempt_id"])

    (Path(att1["worktree_path"]) / "frontend" / "ui.txt").write_text("fe:v2\n", encoding="utf-8")
    (Path(att2["worktree_path"]) / "backend" / "api.txt").write_text("be:v2_incompatible\n", encoding="utf-8")

    harness.dispatches[by_task[t1["task_id"]]["dispatch_id"]]["status"] = "completed"
    harness.dispatches[by_task[t1["task_id"]]["dispatch_id"]]["outcome"] = "succeeded"
    daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    head_after_t1 = _git(monorepo, "rev-parse", goal["goal_branch"])

    harness.dispatches[by_task[t2["task_id"]]["dispatch_id"]]["status"] = "completed"
    harness.dispatches[by_task[t2["task_id"]]["dispatch_id"]]["outcome"] = "succeeded"
    daemon.reconcile_goal(store, gid, orca_client=client)

    att2_final = store.get_attempt(att2["attempt_id"])
    assert att2_final["status"] == "rejected"
    assert "merge_queue_regression" in (att2_final.get("rejection_reason") or "")
    assert _git(monorepo, "rev-parse", goal["goal_branch"]) == head_after_t1


# ── Structured Messaging (send/poll/reply) & HostStore Gate Mirror ───────


def test_structured_messaging_and_hoststore_gate_mirror_authority(monorepo: Path, tmp_path: Path):
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        title="Gates & Mail",
        objective="Verify structured mail and Kapi-authoritative gate resolution via HostStore",
        repo_root=monorepo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=100.0,
        generator_profile="claude",
        verifier_profile="codex",
        budget_policy="soft",
        execution_runtime="orca",
        max_concurrency=1,
    )
    gid = goal["goal_id"]
    store.add_task(gid, subject="Step 1", description="d1", write_scopes=["frontend"])

    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)
    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    did = r1["dispatched"][0]["dispatch_id"]

    # 1. Structured send / poll / reply
    msg_res = orca_worker.send_structured_message(
        store,
        gid,
        to=f"dispatch:{did}",
        subject="Contract handoff",
        msg_type="handoff",
        contract_ref="openspec/changes/orca-runtime",
        commit_sha="abc1234",
        evidence_path="logs/oracle.json",
        client=client,
    )
    assert msg_res["ok"] is True
    polled = orca_worker.poll_structured_messages(store, gid, peek=True, client=client)
    assert len(polled["messages"]) == 1
    msg_id = polled["messages"][0]["id"]
    rep = orca_worker.reply_structured_message(
        store, gid, message_id=msg_id, commit_sha="def5678", client=client
    )
    assert rep["ok"] is True and len(harness.replies) == 1

    # 2. Mirror pending Kapi approval to Orca Decision Gate & resolve via SAME HostStore instance!
    cur = store.get_goal(gid)
    store.pause_with_approval(
        goal_id=gid,
        expected_revision=int(cur["revision"]),
        phase="needs_human",
        blocked_code="budget_check",
        blocked_message="Need human decision",
        approval_kind="blocked_escalation",
        approval_title="Approve next step",
        details={"attempt_id": r1["dispatched"][0]["attempt_id"]},
    )
    appr = store.list_approvals(gid, status="pending")[0]
    gates = orca_worker.sync_approvals_to_gates(store, gid, client=client)
    assert len(gates) == 1
    gate_id = gates[0]["gate_id"]
    assert harness.gates[gate_id]["status"] == "pending"

    with pytest.raises(ConflictError, match="must be committed in Kapi"):
        orca_worker.resolve_mirrored_gate(store, appr["approval_id"], client=client)

    cur2 = store.get_goal(gid)
    hstore = host.HostStore(
        store.db_path, "orca", approval_id=appr["approval_id"], revision=int(cur2["revision"])
    )
    hstore.decide_approval(appr["approval_id"], decision="approved", note="LGTM", resume_goal=False)
    # Passing the SAME HostStore MUST succeed (proves P1-11 fix)!
    resolved = orca_worker.resolve_mirrored_gate(hstore, appr["approval_id"], client=client)
    assert resolved["status"] == "resolved"
    assert harness.gates[gate_id]["status"] == "resolved"
    assert store.get_orca_gate(appr["approval_id"])["status"] == "resolved"


# ── Multi-Fenced Parallel Workers Create Distinct Approvals ──────────────


def test_multi_fenced_parallel_workers_both_create_distinct_approvals(monorepo: Path, tmp_path: Path):
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        title="Multi-Fence",
        objective="Ensure every fenced parallel attempt produces its own approval",
        repo_root=monorepo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=100.0,
        generator_profile="claude",
        verifier_profile="agy",
        budget_policy="soft",
        execution_runtime="orca",
        max_concurrency=2,
    )
    gid = goal["goal_id"]
    store.add_task(gid, subject="FE", description="d1", write_scopes=["frontend"])
    store.add_task(gid, subject="BE", description="d2", write_scopes=["backend"])

    harness = FakeOrcaHarness()
    harness.stop_mode = "stop_unknown"
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    assert len(r1["dispatched"]) == 2
    a1 = store.get_attempt(r1["dispatched"][0]["attempt_id"])
    a2 = store.get_attempt(r1["dispatched"][1]["attempt_id"])
    later = max(float(a1["lease_expires_at"]), float(a2["lease_expires_at"])) + 10

    rec = daemon.reconcile_goal(store, gid, now_ts=later, orca_client=client)
    fenced = [a for a in rec["actions"] if a.get("reconciled") == "fenced_unknown"]
    assert len(fenced) == 2
    assert store.is_worktree_locked(a1["attempt_id"]) is True
    assert store.is_worktree_locked(a2["attempt_id"]) is True
    assert Path(a1["worktree_path"]).exists() and Path(a2["worktree_path"]).exists()

    approvals = store.list_approvals(gid, status="pending")
    assert len(approvals) == 2
    appr_aids = {a["details"].get("attempt_id") for a in approvals}
    assert appr_aids == {a1["attempt_id"], a2["attempt_id"]}
    assert store.get_goal(gid)["phase"] == "needs_human"


# ── Contract Goal Parallel Merge Queue + Cross-Vendor Evidence Review ────


def test_contract_goal_parallel_merge_queue_evidence_review_and_final_serial(monorepo: Path, tmp_path: Path):
    from kapi.v3 import contracts

    # Write a real v2 contract oracle in monorepo supporting describe + scenario checks
    (monorepo / "judge.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "req = json.loads(Path(os.environ['KAPI_ORACLE_INPUT']).read_text())\n"
        "out = Path(os.environ['KAPI_ORACLE_OUT'])\n"
        "scope = os.environ['KAPI_ORACLE_SCOPE']\n"
        "supported = ['core/parallel/s1', 'core/parallel/s2']\n"
        "if scope == 'describe':\n"
        "    out.write_text(json.dumps({'version': 2, 'scenario_ids': supported}))\n"
        "    raise SystemExit(0)\n"
        "fe_ok = Path('frontend/ui.txt').read_text().strip() == 'fe:v2'\n"
        "be_ok = Path('backend/api.txt').read_text().strip() == 'be:v2'\n"
        "status = {'core/parallel/s1': fe_ok, 'core/parallel/s2': be_ok}\n"
        "checks = []\n"
        "for i, sid in enumerate(req['scenario_ids']):\n"
        "    ok = bool(status.get(sid, False))\n"
        "    ev = out.parent / f'ev-{i}.txt'\n"
        "    ev.write_text(f'{sid} verified={ok}')\n"
        "    checks.append({'id': sid, 'passed': ok, 'evidence': ev.name})\n"
        "score = 10.0 + (45.0 if fe_ok else 0.0) + (45.0 if be_ok else 0.0)\n"
        "passed = scope != 'baseline' and all(c['passed'] for c in checks)\n"
        "out.write_text(json.dumps({'version': 2, 'metric': score, 'checks': checks, 'passed': passed}))\n",
        encoding="utf-8",
    )
    # Add an OpenSpec change in monorepo so contract validation passes cleanly
    change_dir = monorepo / "openspec" / "changes" / "orca-parallel-e2e"
    (change_dir / "specs" / "core").mkdir(parents=True)
    (change_dir / "proposal.md").write_text("## Non-Goals\n\nNone\n\n## Impact\n\nNone\n", encoding="utf-8")
    (change_dir / "tasks.md").write_text("- [ ] FE\n- [ ] BE\n", encoding="utf-8")
    (change_dir / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: Parallel\n\nParallel work MUST pass.\n\n"
        "#### Scenario: S1\n- **WHEN** fe\n- **THEN** ok\n\n"
        "#### Scenario: S2\n- **WHEN** be\n- **THEN** ok\n",
        encoding="utf-8",
    )
    _git(monorepo, "add", "judge.py", "openspec")
    _git(monorepo, "commit", "-m", "add openspec change and v2 judge")

    contract = contracts.compile_contract(
        monorepo,
        "orca-parallel-e2e",
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        target_metric=100.0,
        verifier_review_mode="always",
        write_scopes=["frontend", "backend", "integration"],
    )
    store = KapiStore(tmp_path / "kapi.db")
    prot = daemon._oracle.snapshot_protected_hashes(monorepo, ["judge.py"])
    goal = store.create_goal(
        title="Contract Parallel MQ",
        objective="Parallel code tasks + Merge Queue Evidence Review + serial final",
        repo_root=monorepo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=prot,
        target_metric=100.0,
        generator_profile="claude",
        verifier_profile="gemini_ver",
        verifier_review_mode="always",
        budget_policy="soft",
        execution_runtime="orca",
        max_concurrency=2,
        contract=contract,
    )
    gid = goal["goal_id"]
    from dataclasses import replace

    profiles = dict(router.load_profiles())
    profiles["gemini_ver"] = replace(
        profiles["deepseek"],
        name="gemini_ver",
        vendor="google",
        tier="strong",
        model="gemini-3-pro",
    )
    sids = contract["scenario_ids"]

    t_fe = store.add_task(
        gid,
        task_key="fe",
        subject="FE",
        description="update fe",
        scenario_ids=[sids[0]],
        write_scopes=["frontend"],
        generator_profile="claude",
        generator_profile_hash=router.profile_fingerprint(profiles["claude"]),
    )
    t_be = store.add_task(
        gid,
        task_key="be",
        subject="BE",
        description="update be",
        scenario_ids=[sids[1]],
        write_scopes=["backend"],
        generator_profile="codex",
        generator_profile_hash=router.profile_fingerprint(profiles["codex"]),
    )
    t_ver = store.add_task(
        gid,
        task_key="ver",
        kind="verify",
        subject="Verify check",
        description="serial verify step",
        scenario_ids=sids,
    )
    store.start(gid, store.plan_digest(gid), "start contract parallel")

    reviewed_calls: list[tuple[str, str]] = []

    def fake_review_dispatch(profile, prompt="", **kwargs):
        import json as _json

        reviewed_calls.append((profile.name, profile.vendor))
        claims = [
            {
                "id": sid,
                "statement": f"Scenario {sid} verified",
                "source_url": "oracle://evidence",
                "source_excerpt": f"{sid} verified=True",
                "evidence_strength": "strong",
                "challenge_status": "upheld",
            }
            for sid in sids
            if f"{sid} verified=True" in prompt
        ]
        verdict = _json.dumps(
            {
                "verdict": "approve",
                "reason": "verified rebased diff and grounded oracle evidence",
                "claims": claims,
            }
        )
        return router.ExecutionResult(
            True, verdict, 0, profile.name, profile.model, input_tokens=10, output_tokens=10
        )

    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    # Tick 1: dispatches ONLY the 2 disjoint code tasks (NOT verify, even though verify has no depends_on!)
    r1 = daemon.run_tick(
        store, gid, worktree_base=tmp_path / "wt", profiles=profiles, dispatch_fn=fake_review_dispatch, orca_client=client
    )
    assert r1["action"] == "orca_dispatched", r1
    by_task = {d["task_id"]: d for d in r1["dispatched"]}
    assert set(by_task.keys()) == {t_fe["task_id"], t_be["task_id"]}
    assert store.get_task(t_ver["task_id"])["status"] == "pending"

    fe_att = store.get_attempt(by_task[t_fe["task_id"]]["attempt_id"])
    be_att = store.get_attempt(by_task[t_be["task_id"]]["attempt_id"])
    (Path(fe_att["worktree_path"]) / "frontend" / "ui.txt").write_text("fe:v2\n", encoding="utf-8")
    (Path(be_att["worktree_path"]) / "backend" / "api.txt").write_text("be:v2\n", encoding="utf-8")

    # Complete FE -> standard Evidence Review runs -> promoted
    harness.dispatches[by_task[t_fe["task_id"]]["dispatch_id"]]["status"] = "completed"
    harness.dispatches[by_task[t_fe["task_id"]]["dispatch_id"]]["outcome"] = "succeeded"
    r2 = daemon.run_tick(
        store, gid, worktree_base=tmp_path / "wt", profiles=profiles, dispatch_fn=fake_review_dispatch, orca_client=client
    )
    att_after = store.get_attempt(fe_att["attempt_id"])
    assert store.get_task(t_fe["task_id"])["status"] == "verified", (
        att_after["status"],
        att_after.get("rejection_reason"),
        att_after.get("evidence_review"),
    )
    assert len(reviewed_calls) == 1 and reviewed_calls[0][0] == "gemini_ver"

    # Complete BE -> Merge Queue rebases onto FE commit AND runs cross-vendor Evidence Review -> promoted!
    harness.dispatches[by_task[t_be["task_id"]]["dispatch_id"]]["status"] = "completed"
    harness.dispatches[by_task[t_be["task_id"]]["dispatch_id"]]["outcome"] = "succeeded"
    daemon.run_tick(
        store, gid, worktree_base=tmp_path / "wt", profiles=profiles, dispatch_fn=fake_review_dispatch, orca_client=client
    )
    assert store.get_task(t_be["task_id"])["status"] == "verified"
    # After both parallel code tasks are verified, the previously-held serial `verify` task runs and passes too!
    assert store.get_task(t_ver["task_id"])["status"] == "verified"
    assert len(reviewed_calls) == 3 and all(c[0] == "gemini_ver" for c in reviewed_calls)
    be_after = store.get_attempt(be_att["attempt_id"])
    assert be_after.get("evidence_review") and be_after["evidence_review"]["status"] == "approve"


# ── Round-2 Merge Queue & Scope Hardening Tests (P1-06, P1-07, P1-09, Buro P1-1) ─


def test_exact_posix_git_path_and_strict_scope_declaration():
    # Codex P1-06: leading whitespace and literal backslashes MUST NOT alias into 'frontend'
    with pytest.raises(ValueError, match="write_scope_violation"):
        merge_queue_v3.check_paths_against_task(
            [" frontend/file.txt"], write_scopes=["frontend"], protected_paths=[]
        )
    with pytest.raises(ValueError, match="write_scope_violation"):
        merge_queue_v3.check_paths_against_task(
            ["frontend\\file.txt"], write_scopes=["frontend"], protected_paths=[]
        )
    # Invalid traversal scope '../frontend' MUST be rejected explicitly (never wildcard!)
    with pytest.raises(ValueError, match="invalid_write_scope"):
        merge_queue_v3.check_paths_against_task(
            ["other.txt"], write_scopes=["../frontend"], protected_paths=[]
        )
    # Valid exact POSIX match succeeds
    merge_queue_v3.check_paths_against_task(
        ["frontend/ui.txt"], write_scopes=["./frontend/"], protected_paths=["judge.py"]
    )


def test_merge_queue_stale_revision_finalizes_cleanly_without_livelock(monorepo: Path, tmp_path: Path):
    # Buro P1-1: paused + resumed goal before Merge Queue runs must cleanly reject stale attempt, not leak verifying lease
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        title="No Livelock", objective="Test stale revision cleanup",
        repo_root=monorepo, oracle_cmd="python3 judge.py", protected_paths=["judge.py"],
        target_metric=100.0, generator_profile="claude", verifier_profile="agy",
        budget_policy="soft", execution_runtime="orca", max_concurrency=2,
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="FE", description="d1", write_scopes=["frontend"])
    t2 = store.add_task(gid, subject="BE", description="d2", write_scopes=["backend"])
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    by_task = {d["task_id"]: d for d in r1["dispatched"]}
    att1 = store.get_attempt(by_task[t1["task_id"]]["attempt_id"])
    att2 = store.get_attempt(by_task[t2["task_id"]]["attempt_id"])
    (Path(att1["worktree_path"]) / "frontend" / "ui.txt").write_text("fe:v2\n", encoding="utf-8")
    (Path(att2["worktree_path"]) / "backend" / "api.txt").write_text("be:v2\n", encoding="utf-8")

    harness.dispatches[by_task[t1["task_id"]]["dispatch_id"]]["status"] = "completed"
    harness.dispatches[by_task[t1["task_id"]]["dispatch_id"]]["outcome"] = "succeeded"
    daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)

    from kapi.v3 import external

    with daemon._goal_git_lock(store, gid):
        external._seal_external(store, store.get_goal(gid), store.get_attempt(att2["attempt_id"]))
    cur = store.get_goal(gid)
    store.update_goal_phase(gid, phase="paused", expected_revision=int(cur["revision"]))
    cur2 = store.get_goal(gid)
    store.update_goal_phase(gid, phase="active", expected_revision=int(cur2["revision"]))

    rec = daemon.reconcile_goal(store, gid, orca_client=client)
    assert rec.get("branch_clean", True) is True
    att2_fin = store.get_attempt(att2["attempt_id"])
    assert att2_fin["status"] == "rejected"
    assert "stale_goal_revision" in (att2_fin.get("rejection_reason") or "")


def test_orca_evidence_review_blocks_cheap_verifier_drift(monorepo: Path, tmp_path: Path):
    # Codex P1-09: even during recovery/review, cheap verifier on Orca goal MUST be blocked!
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        title="Cheap Verifier Drift", objective="Guard Orca review",
        repo_root=monorepo, oracle_cmd="python3 judge.py", protected_paths=["judge.py"],
        target_metric=100.0, generator_profile="claude", verifier_profile="deepseek",
        verifier_review_mode="always", budget_policy="soft", execution_runtime="orca", max_concurrency=1,
    )
    with pytest.raises(router.CrossVendorViolationError, match="Orca cost-tier"):
        daemon._resolve_review_verifier(goal, {"provider": "claude"}, router.load_profiles())


def test_merge_queue_retries_cleanly_when_sibling_advances_after_evidence_review(monorepo: Path, tmp_path: Path):
    # Codex P1-07: if goal_branch advances AFTER Oracle/Review, _promote_and_finalize raises
    # merge_queue_base_advanced inside _goal_git_lock -> reset receipt -> re-rebase -> promote!
    store = KapiStore(tmp_path / "kapi.db")
    goal = store.create_goal(
        title="Post-Review TOCTOU", objective="Retry rebase on post-review advance",
        repo_root=monorepo, oracle_cmd="python3 judge.py", protected_paths=["judge.py"],
        target_metric=100.0, generator_profile="claude", verifier_profile="agy",
        budget_policy="soft", execution_runtime="orca", max_concurrency=2,
    )
    gid = goal["goal_id"]
    t1 = store.add_task(gid, subject="FE", description="d1", write_scopes=["frontend"])
    t2 = store.add_task(gid, subject="BE", description="d2", write_scopes=["backend"])
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    by_task = {d["task_id"]: d for d in r1["dispatched"]}
    att1 = store.get_attempt(by_task[t1["task_id"]]["attempt_id"])
    att2 = store.get_attempt(by_task[t2["task_id"]]["attempt_id"])
    (Path(att1["worktree_path"]) / "frontend" / "ui.txt").write_text("fe:v2\n", encoding="utf-8")
    (Path(att2["worktree_path"]) / "backend" / "api.txt").write_text("be:v2\n", encoding="utf-8")

    # Promote FE first
    harness.dispatches[by_task[t1["task_id"]]["dispatch_id"]]["status"] = "completed"
    harness.dispatches[by_task[t1["task_id"]]["dispatch_id"]]["outcome"] = "succeeded"
    daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)

    # Seal BE into committed
    from kapi.v3 import external

    with daemon._goal_git_lock(store, gid):
        external._seal_external(store, store.get_goal(gid), store.get_attempt(att2["attempt_id"]))

    # Wrap promote_fn: on call 1, advance goal_branch with an extra harmless commit right BEFORE calling real promote_fn!
    calls = {"n": 0}
    orig_promote = daemon._promote_and_finalize

    def racing_promote(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            wt_extra = tmp_path / "wt_extra"
            _git(monorepo, "worktree", "add", "-b", "br-extra", str(wt_extra), goal["goal_branch"])
            (wt_extra / "integration" / "e2e.txt").write_text("e2e:sibling\n", encoding="utf-8")
            _git(wt_extra, "add", ".")
            _git(wt_extra, "commit", "-m", "sibling advance during review")
            new_head = _git(wt_extra, "rev-parse", "HEAD")
            _git(monorepo, "update-ref", f"refs/heads/{goal['goal_branch']}", new_head)
            _git(monorepo, "worktree", "remove", "--force", str(wt_extra))
            # Record sibling commit as authoritative promoted checkpoint so _reconcile_goal_branch_locked keeps it
            with store._tx() as conn:
                conn.execute(
                    "UPDATE checkpoints SET commit_sha = ? WHERE goal_id = ?",
                    (new_head, gid),
                )
        return orig_promote(**kwargs)

    fin, synced = merge_queue_v3.verify_and_promote_rebased_candidate(
        store=store,
        goal=store.get_goal(gid),
        attempt=store.get_attempt(att2["attempt_id"]),
        task=store.get_task(t2["task_id"]),
        oracle_fn=daemon._oracle.run_oracle,
        promote_fn=racing_promote,
        profiles=router.load_profiles(),
    )
    assert calls["n"] == 2
    assert synced is True
    assert fin["status"] == "verified"
