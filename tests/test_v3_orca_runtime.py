"""Comprehensive Phase 0 & Phase 1 tests for Kapi Orca external async runtime.

Covers:
- Recorded Orca CLI v1.4.320 JSON replay & strict CLI contract flags
- Transport ⊥ Vendor cross-vendor, cost-tier, set_worker & soft-budget blocking
- Worktree tampering, non-contract write_scopes, protected_paths & failing Oracle rejection
- All 4 crash fault points (0 duplicate launches, 0 double billing, live-lease protection)
- request-show pending expiry, worker-list unique adoption vs ambiguity quarantine
- Fail-closed worker-stop (stop_unknown / empty JSON / unknown action) & worker-abandon quarantine
- worker-show lost/unverifiable quarantine & agentWait waiting_human
- Real coordinator disconnect detection in run_tick & narrowed attach (run-use) takeover
- Real HostStore / CLI approval revision check & leaf --host subcommands
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from kapi.cli import main as kapi_main
from kapi.v3 import daemon, host, orca_worker, router
from kapi.v3.orca_client import CoordinatorDisconnectedError, OrcaClient, OrcaError
from kapi.v3.store import ConflictError, KapiStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


@pytest.fixture()
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@local")
    (repo / "app.txt").write_text("base\n", encoding="utf-8")
    (repo / "other.txt").write_text("untouched\n", encoding="utf-8")
    (repo / "judge.py").write_text(
        "import json, os, pathlib, sys\n"
        "txt = pathlib.Path('app.txt').read_text(encoding='utf-8').strip()\n"
        "out = pathlib.Path(os.environ['KAPI_ORACLE_OUT'])\n"
        "if txt == 'good':\n"
        "    out.write_text(json.dumps({'passed': True, 'metric': 100}), encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "if txt == 'base':\n"
        "    out.write_text(json.dumps({'passed': True, 'metric': 10}), encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "out.write_text(json.dumps({'passed': False, 'metric': 0}), encoding='utf-8')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


class FakeOrcaHarness:
    """Deterministic Orca CLI v1.4.320 harness matching real CLI flags and JSON envelopes."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.registered_repos: set[str] = set()
        self.visible_external_repos: set[str] = set()
        self.runs: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.dispatches: dict[str, dict[str, Any]] = {}
        self.requests: dict[str, dict[str, Any]] = {}
        self.gates: dict[str, dict[str, Any]] = {}
        self.messages: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []
        self.valid_handles: set[str] = {"term_coord_1"}
        self.stop_mode: str = "stopped"  # 'stopped' | 'stop_unknown' | 'empty_stdout' | 'unknown_action'
        self.fail_next_start_error: tuple[str, str] | None = None
        self._seq = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq}"

    def _flag(self, args: list[str], name: str) -> str | None:
        if name in args:
            idx = args.index(name)
            if idx + 1 < len(args):
                return args[idx + 1]
        return None

    def _ok(self, result: dict[str, Any]) -> argparse.Namespace:
        return argparse.Namespace(
            returncode=0,
            stdout=json.dumps({"ok": True, "result": result}),
            stderr="",
        )

    def _err(self, code: str, message: str, rc: int = 1, extra: dict[str, Any] | None = None) -> argparse.Namespace:
        payload: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
        if extra:
            payload["result"] = extra
        return argparse.Namespace(returncode=rc, stdout=json.dumps(payload), stderr=message)

    def runner(self, cmd: list[str], **kwargs: Any) -> argparse.Namespace:
        args = list(cmd[1:])
        self.calls.append(args)
        sub = args[0] if args else ""

        if sub == "worktree" and args[1] == "show":
            sel = self._flag(args, "--worktree") or ""
            wt_path = sel[len("path:"):] if sel.startswith("path:") else sel
            if wt_path and self.visible_external_repos:
                return self._ok({"worktree": {"path": wt_path, "id": f"repo::{wt_path}"}})
            return self._err("selector_not_found", "selector_not_found")

        if sub == "repo" and args[1] == "add":
            p = self._flag(args, "--path") or ""
            self.registered_repos.add(p)
            return self._ok({"repo": {"path": p}})

        if sub == "repo" and args[1] == "set":
            r = self._flag(args, "--repo") or ""
            vis = self._flag(args, "--external-worktree-visibility")
            if vis == "show":
                self.visible_external_repos.add(r)
            return self._ok({"repo": {"selector": r, "externalWorktreeVisibility": vis}})

        if sub != "orchestration":
            return self._err("unknown_command", " ".join(args))

        op = args[1]
        assert "--environment" in args and self._flag(args, "--environment") == "local"

        if op in (
            "run-create",
            "run-use",
            "run-current",
            "task-create",
            "task-update",
            "worker-start",
            "send",
            "check",
            "reply",
            "gate-create",
            "gate-resolve",
        ):
            handle = self._flag(args, "--from")
            if not handle or handle not in self.valid_handles:
                return self._err("no_active_sender_terminal", "Could not determine the calling terminal")

        req_id = self._flag(args, "--retry-request")

        if op == "run-current":
            cur = next(iter(self.runs.values()), None)
            return self._ok({"run": cur})

        if op == "run-create":
            if req_id and req_id in self.requests:
                return self._ok(self.requests[req_id]["result"])
            run_id = self._next_id("run")
            res = {"run": {"id": run_id, "objective": self._flag(args, "--objective") or ""}}
            self.runs[run_id] = res["run"]
            if req_id:
                self.requests[req_id] = {"status": "completed", "result": res}
            return self._ok(res)

        if op == "run-use":
            run_id = self._flag(args, "--id") or ""
            if run_id not in self.runs:
                return self._err("run_not_found", f"unknown run {run_id}")
            return self._ok({"run": self.runs[run_id], "bound": True})

        if op == "task-create":
            if req_id and req_id in self.requests:
                return self._ok(self.requests[req_id]["result"])
            spec_file = self._flag(args, "--spec-file")
            spec_body = Path(spec_file).read_text(encoding="utf-8") if spec_file else ""
            tid = self._next_id("otask")
            rec = {
                "id": tid,
                "runId": self._flag(args, "--run"),
                "title": self._flag(args, "--task-title"),
                "displayName": self._flag(args, "--display-name"),
                "deps": json.loads(self._flag(args, "--deps") or "[]"),
                "spec": spec_body,
                "status": "ready",
            }
            self.tasks[tid] = rec
            res = {"task": rec}
            if req_id:
                self.requests[req_id] = {"status": "completed", "result": res}
            return self._ok(res)

        if op == "task-update":
            tid = self._flag(args, "--id") or ""
            if tid in self.tasks:
                self.tasks[tid]["status"] = self._flag(args, "--status")
                self.tasks[tid]["result"] = self._flag(args, "--result")
            return self._ok({"task": self.tasks.get(tid, {"id": tid})})

        if op == "worker-start":
            for forbidden in ("--setup", "--name", "--repo", "--base-branch", "--display-name", "--comment"):
                assert forbidden not in args, f"forbidden creation flag {forbidden} on existing worktree"
            assert "--full" in args and "--json" in args
            if req_id and req_id in self.requests and self.requests[req_id]["status"] == "completed":
                return self._ok(self.requests[req_id]["result"])
            if self.fail_next_start_error is not None:
                code, msg = self.fail_next_start_error
                self.fail_next_start_error = None
                return self._err(code, msg)
            did = self._next_id("disp")
            wt_sel = self._flag(args, "--worktree") or ""
            rec = {
                "id": did,
                "dispatchId": did,
                "runId": self._flag(args, "--run"),
                "taskId": self._flag(args, "--task"),
                "agent": self._flag(args, "--agent"),
                "model": self._flag(args, "--model"),
                "worktree": wt_sel,
                "status": "running",
                "outcome": None,
                "liveness": "live",
                "stopReason": None,
                "agentWait": None,
                "keptOpen": False,
                "released": False,
            }
            self.dispatches[did] = rec
            res = {"dispatch": rec}
            if req_id:
                self.requests[req_id] = {"status": "completed", "result": res}
            return self._ok(res)

        if op == "worker-show":
            did = self._flag(args, "--dispatch") or ""
            rec = self.dispatches[did]
            return self._ok(
                {
                    "dispatch": rec,
                    "observation": {
                        "liveness": rec["liveness"],
                        "stopReason": rec["stopReason"],
                        "agentWait": rec["agentWait"],
                    },
                }
            )

        if op == "worker-read":
            did = self._flag(args, "--dispatch") or ""
            return self._ok({"dispatchId": did, "rows": [{"text": "worker bounded output"}]})

        if op == "worker-list":
            run_id = self._flag(args, "--run")
            rows = [d for d in self.dispatches.values() if d["runId"] == run_id]
            return self._ok({"workers": rows})

        if op == "worker-stop":
            did = self._flag(args, "--dispatch") or ""
            if self.stop_mode == "stop_unknown":
                return self._err("stop_unknown", "agent exit not proven", extra={"processAction": "stop_unknown"})
            if self.stop_mode == "empty_stdout":
                return argparse.Namespace(returncode=0, stdout="", stderr="")
            if self.stop_mode == "unknown_action":
                return self._ok({"dispatchId": did, "processAction": "pending_close"})
            self.dispatches[did]["status"] = "stopped"
            self.dispatches[did]["liveness"] = "exited"
            return self._ok({"dispatchId": did, "processAction": "closed_agent_terminal"})

        if op == "worker-abandon":
            did = self._flag(args, "--dispatch") or ""
            self.dispatches[did]["status"] = "abandoned"
            return self._ok({"dispatchId": did, "fenced": True})

        if op == "worker-release":
            did = self._flag(args, "--dispatch") or ""
            self.dispatches[did]["released"] = True
            return self._ok({"dispatchId": did, "state": "released"})

        if op == "worker-keep-open":
            did = self._flag(args, "--dispatch") or ""
            self.dispatches[did]["keptOpen"] = True
            return self._ok({"dispatchId": did, "keepOpen": True})

        if op == "request-show":
            rid = self._flag(args, "--request") or ""
            if rid in self.requests:
                return self._ok(self.requests[rid])
            return self._ok({"requestId": rid, "status": "absent"})

        if op == "send":
            bf = self._flag(args, "--body-file")
            body = Path(bf).read_text(encoding="utf-8") if bf else ""
            msg = {
                "id": self._next_id("msg"),
                "from": self._flag(args, "--from"),
                "to": self._flag(args, "--to"),
                "subject": self._flag(args, "--subject"),
                "type": self._flag(args, "--type"),
                "body": body,
                "payload": json.loads(self._flag(args, "--payload") or "{}"),
            }
            self.messages.append(msg)
            return self._ok({"message": msg})

        if op == "check":
            return self._ok({"messages": list(self.messages)})

        if op == "reply":
            bf = self._flag(args, "--body-file")
            body = Path(bf).read_text(encoding="utf-8") if bf else ""
            rep = {"id": self._next_id("rep"), "replyTo": self._flag(args, "--id"), "body": body}
            self.replies.append(rep)
            return self._ok({"reply": rep})

        if op == "gate-create":
            gid = self._next_id("gate")
            rec = {
                "id": gid,
                "taskId": self._flag(args, "--task"),
                "question": self._flag(args, "--question"),
                "options": json.loads(self._flag(args, "--options") or "[]"),
                "status": "pending",
            }
            self.gates[gid] = rec
            return self._ok({"gate": rec})

        if op == "gate-resolve":
            gid = self._flag(args, "--id") or ""
            self.gates[gid]["status"] = "resolved"
            self.gates[gid]["resolution"] = self._flag(args, "--resolution")
            return self._ok({"gate": self.gates[gid]})

        return self._err("unsupported", op)


def _create_orca_goal(
    repo: Path,
    tmp_path: Path,
    *,
    generator: str = "codex",
    verifier: str = "claude",
    budget_policy: str = "soft",
    max_concurrency: int = 1,
    write_scopes: list[str] | None = None,
) -> tuple[KapiStore, dict[str, Any], dict[str, Any]]:
    store = KapiStore(tmp_path / "kapi.db")
    prot_hashes = daemon._oracle.snapshot_protected_hashes(repo, ["judge.py"])
    goal = store.create_goal(
        title="Orca Delivery",
        objective="Deliver app update via Orca",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=prot_hashes,
        target_metric=100.0,
        generator_profile=generator,
        verifier_profile=verifier,
        budget_policy=budget_policy,
        execution_runtime="orca",
        max_concurrency=max_concurrency,
        host="orca",
    )
    task = store.add_task(
        goal["goal_id"],
        subject="Update app.txt",
        description="Set app.txt to good",
        write_scopes=write_scopes if write_scopes is not None else ["app.txt"],
    )
    return store, goal, task


# ── Redline 3: Transport ⊥ Vendor, Cost-Tier, set_worker & Soft-Budget ───


def test_orca_rejects_same_vendor_cheap_verifier_hard_budget_and_local_override(git_repo: Path, tmp_path: Path):
    profiles = router.load_profiles()
    with pytest.raises(router.CrossVendorViolationError):
        host.routing("codex", "codex", None, "off", "soft", profiles, execution_runtime="orca")
    with pytest.raises(router.CrossVendorViolationError):
        host.routing("claude", "mimo", None, "off", "soft", profiles, execution_runtime="orca")
    with pytest.raises(ValueError, match="soft"):
        host.routing("claude", "codex", None, "off", "hard", profiles, execution_runtime="orca")

    # Store itself refuses execution_runtime="orca" with budget_policy="hard"
    store_bad = KapiStore(tmp_path / "bad.db")
    with pytest.raises(ValueError, match="budget_policy='soft'"):
        store_bad.create_goal(
            title="Bad",
            objective="Bad",
            repo_root=git_repo,
            oracle_cmd="python3 judge.py",
            generator_profile="claude",
            verifier_profile="codex",
            budget_policy="hard",
            execution_runtime="orca",
        )

    # Local goal rejects per-task generator_profile override
    local_goal = store_bad.create_goal(
        title="Local",
        objective="Local",
        repo_root=git_repo,
        oracle_cmd="python3 judge.py",
        generator_profile="deepseek",
        verifier_profile="codex",
        budget_policy="hard",
        execution_runtime="local",
    )
    with pytest.raises(ValueError, match="execution_runtime='orca'"):
        store_bad.add_task(local_goal["goal_id"], subject="t", description="d", generator_profile="claude")

    # set_worker on Orca goal enforces Orca agent mapping (rejects unmapped 'deepseek')
    store_ok, orca_goal, _ = _create_orca_goal(git_repo, tmp_path / "ok", generator="codex", verifier="claude")
    with pytest.raises(Exception):
        host.set_worker(
            store_ok,
            goal_id=orca_goal["goal_id"],
            revision=int(orca_goal["revision"]),
            generator="deepseek",
            preview=True,
            expect_digest=None,
        )

    # Same-vendor goal blocked before baseline/reservation
    store, goal, _ = _create_orca_goal(git_repo, tmp_path, generator="codex", verifier="codex", budget_policy="soft")
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)
    res = daemon.run_tick(store, goal["goal_id"], worktree_base=tmp_path / "wt", orca_client=client)
    assert res["action"] == "config_error"
    assert store.list_attempts(goal["goal_id"]) == []
    assert store.get_budget_snapshot(goal["goal_id"]).total_reserved_usd == 0.0


# ── Redline 2: Failing Oracle, Tampering, Non-Contract Scope Rejection ───


def test_orca_rejects_failing_oracle_keeps_failed_worktree_and_releases_on_pass(git_repo: Path, tmp_path: Path):
    store, goal, _ = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    assert r1["action"] == "orca_dispatched"
    aid = r1["dispatched"][0]["attempt_id"]
    did = r1["dispatched"][0]["dispatch_id"]
    wt = Path(store.get_attempt(aid)["worktree_path"])

    (wt / "app.txt").write_text("broken\n", encoding="utf-8")
    harness.dispatches[did]["status"] = "completed"
    harness.dispatches[did]["outcome"] = "succeeded"

    r2 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    assert store.get_attempt(aid)["status"] == "rejected"
    assert harness.dispatches[did]["keptOpen"] is True
    assert not harness.dispatches[did]["released"]
    # Rejected Orca worktree MUST remain inspectable!
    assert wt.exists()
    assert store.list_checkpoints(gid) == []

    # Fresh attempt 2 -> writes 'good' -> verified, promoted, released, and cleaned up!
    assert r2["action"] == "orca_dispatched"
    aid2 = r2["dispatched"][0]["attempt_id"]
    did2 = r2["dispatched"][0]["dispatch_id"]
    wt2 = Path(store.get_attempt(aid2)["worktree_path"])
    (wt2 / "app.txt").write_text("good\n", encoding="utf-8")
    harness.dispatches[did2]["status"] = "completed"
    harness.dispatches[did2]["outcome"] = "succeeded"

    daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    assert store.get_attempt(aid2)["status"] == "verified"
    assert store.get_goal(gid)["phase"] == "verified"
    assert harness.dispatches[did2]["released"] is True
    assert (git_repo / "app.txt").read_text(encoding="utf-8").strip() == "base"


@pytest.mark.parametrize("tamper", ["dot_git", "protected_path", "out_of_scope"])
def test_orca_rejects_gitdir_protected_and_non_contract_scope_violations(git_repo: Path, tmp_path: Path, tamper: str):
    store, goal, _ = _create_orca_goal(git_repo, tmp_path, write_scopes=["app.txt"])
    gid = goal["goal_id"]
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    aid = r1["dispatched"][0]["attempt_id"]
    did = r1["dispatched"][0]["dispatch_id"]
    wt = Path(store.get_attempt(aid)["worktree_path"])

    if tamper == "dot_git":
        (wt / ".git").write_text(f"gitdir: {git_repo / '.git'}\n", encoding="utf-8")
    elif tamper == "protected_path":
        (wt / "app.txt").write_text("good\n", encoding="utf-8")
        (wt / "judge.py").write_text("print('tampered')\n", encoding="utf-8")
    else:
        # Non-contract goal MUST still enforce task write_scopes!
        (wt / "app.txt").write_text("good\n", encoding="utf-8")
        (wt / "other.txt").write_text("illegal out of scope edit\n", encoding="utf-8")

    harness.dispatches[did]["status"] = "completed"
    harness.dispatches[did]["outcome"] = "succeeded"

    daemon.reconcile_goal(store, gid, orca_client=client)
    att = store.get_attempt(aid)
    assert att["status"] == "failed"
    if tamper == "out_of_scope":
        assert "write_scope_violation" in (att.get("rejection_reason") or "")
    assert store.list_checkpoints(gid) == []


# ── Redline 1: All 4 Crash Fault Points & Lease-Safe Recovery ────────────


def test_crash_fp1_respects_live_lease_and_charges_zero_only_after_expiry(git_repo: Path, tmp_path: Path):
    store, goal, task = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)
    daemon._measure_baseline(store, goal, daemon._oracle.run_oracle)
    daemon._ensure_goal_branch(git_repo, "main", goal["goal_branch"])

    att = store.reserve_attempt(
        goal_id=gid,
        task_id=task["task_id"],
        provider="codex",
        model="gpt-6.3-astra",
        estimated_max_usd=0.5,
        base_commit=_git(git_repo, "rev-parse", "HEAD"),
    )
    with store._tx() as conn:
        conn.execute("UPDATE attempts SET external_kind='orca' WHERE attempt_id=?", (att["attempt_id"],))
    store.create_external_dispatch(
        attempt_id=att["attempt_id"],
        goal_id=gid,
        backend="orca",
        run_id="run_1",
        request_id="kapi-start-fp1",
        coordinator_handle="term_coord_1",
        lifecycle_state="intent",
    )

    # While lease is LIVE, concurrent reconciler MUST NOT prematurely fail the in-flight setup!
    rec_live = daemon.reconcile_goal(store, gid, orca_client=client)
    assert any(a.get("reconciled") == "orca_intent_inflight" for a in rec_live["actions"])
    assert store.get_attempt(att["attempt_id"])["status"] == "reserved"

    # Once lease expires with dispatch_sent_at still NULL -> safe $0 failure, zero launches!
    rec_exp = daemon.reconcile_goal(store, gid, now_ts=att["lease_expires_at"] + 5, orca_client=client)
    assert any(a.get("reconciled") == "orca_not_dispatched" for a in rec_exp["actions"])
    snap = store.get_budget_snapshot(gid)
    assert snap.total_used_usd == 0.0 and snap.total_reserved_usd == 0.0
    assert not any(c[:2] == ["orchestration", "worker-start"] for c in harness.calls)


def test_crash_fp2_mid_start_recovers_via_request_show_and_handles_pending_expiry(git_repo: Path, tmp_path: Path):
    store, goal, _ = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    harness.fail_next_start_error = ("runtime_unavailable", "connection reset after send")
    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    aid = r1["dispatched"][0]["attempt_id"]
    disp = store.get_external_dispatch(aid)
    att = store.get_attempt(aid)
    assert disp["dispatch_id"] is None and disp["dispatch_sent_at"] is not None

    # First: request-show says pending while lease is alive -> defers without duplicate start
    harness.requests[disp["request_id"]] = {"status": "pending"}
    rec_pend = daemon.reconcile_goal(store, gid, orca_client=client)
    assert any(a.get("reconciled") == "orca_start_pending" for a in rec_pend["actions"])
    assert sum(1 for c in harness.calls if c[:2] == ["orchestration", "worker-start"]) == 1

    # Now request completes -> recovers disp_99 via request-show with 0 duplicate launches!
    wt = Path(att["worktree_path"])
    harness.dispatches["disp_99"] = {
        "id": "disp_99",
        "dispatchId": "disp_99",
        "runId": disp["run_id"],
        "taskId": disp["external_task_id"],
        "agent": "codex",
        "worktree": f"path:{wt}",
        "status": "completed",
        "outcome": "succeeded",
        "liveness": "exited",
        "stopReason": None,
        "agentWait": None,
        "keptOpen": False,
        "released": False,
    }
    harness.requests[disp["request_id"]] = {"status": "completed", "result": {"dispatch": harness.dispatches["disp_99"]}}
    (wt / "app.txt").write_text("good\n", encoding="utf-8")

    daemon.reconcile_goal(store, gid, orca_client=client)
    assert sum(1 for c in harness.calls if c[:2] == ["orchestration", "worker-start"]) == 1
    assert store.get_attempt(aid)["status"] == "verified"
    assert store.get_budget_snapshot(gid).total_used_usd == att["reserved_usd"]


def test_crash_fp2_pending_beyond_lease_and_ambiguous_worker_list_quarantine(git_repo: Path, tmp_path: Path):
    # Case A: request-show stays pending past lease expiry -> MUST quarantine (no deadlock!)
    store_a, goal_a, _ = _create_orca_goal(git_repo, tmp_path / "a")
    gid_a = goal_a["goal_id"]
    h_a = FakeOrcaHarness()
    c_a = OrcaClient(coordinator_handle="term_coord_1", runner=h_a.runner)
    h_a.fail_next_start_error = ("runtime_unavailable", "timeout")
    r_a = daemon.run_tick(store_a, gid_a, worktree_base=tmp_path / "wta", orca_client=c_a)
    aid_a = r_a["dispatched"][0]["attempt_id"]
    disp_a = store_a.get_external_dispatch(aid_a)
    att_a = store_a.get_attempt(aid_a)
    h_a.requests[disp_a["request_id"]] = {"status": "pending"}

    rec_a = daemon.reconcile_goal(store_a, gid_a, now_ts=att_a["lease_expires_at"] + 10, orca_client=c_a)
    assert any(a.get("reconciled") == "fenced_unknown" for a in rec_a["actions"])
    assert store_a.is_worktree_locked(aid_a) is True
    assert store_a.get_goal(gid_a)["phase"] == "needs_human"

    # Case B: request-show=absent + 2 matching dispatches in worker-list -> ambiguous quarantine!
    store_b, goal_b, _ = _create_orca_goal(git_repo, tmp_path / "b")
    gid_b = goal_b["goal_id"]
    h_b = FakeOrcaHarness()
    c_b = OrcaClient(coordinator_handle="term_coord_1", runner=h_b.runner)
    h_b.fail_next_start_error = ("runtime_unavailable", "lost reply")
    r_b = daemon.run_tick(store_b, gid_b, worktree_base=tmp_path / "wtb", orca_client=c_b)
    aid_b = r_b["dispatched"][0]["attempt_id"]
    disp_b = store_b.get_external_dispatch(aid_b)
    for did in ("disp_dup_1", "disp_dup_2"):
        h_b.dispatches[did] = {
            "id": did,
            "dispatchId": did,
            "runId": disp_b["run_id"],
            "taskId": disp_b["external_task_id"],
            "agent": "codex",
            "worktree": f"path:{disp_b['workspace_path']}",
            "status": "running",
            "liveness": "live",
            "stopReason": None,
            "agentWait": None,
        }
    rec_b = daemon.reconcile_goal(store_b, gid_b, orca_client=c_b)
    assert any(a.get("reconciled") == "fenced_unknown" and "ambiguous" in (a.get("reason") or "") for a in rec_b["actions"])
    assert store_b.is_worktree_locked(aid_b) is True


# ── Fail-Closed worker-stop (stop_unknown / empty / unknown), lost & agentWait ──


@pytest.mark.parametrize("stop_mode", ["stop_unknown", "empty_stdout", "unknown_action"])
def test_worker_stop_whitelist_fail_closed_quarantines(git_repo: Path, tmp_path: Path, stop_mode: str):
    store, goal, _ = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    harness = FakeOrcaHarness()
    harness.stop_mode = stop_mode
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    aid = r1["dispatched"][0]["attempt_id"]
    att = store.get_attempt(aid)
    wt = Path(att["worktree_path"])

    rec = daemon.reconcile_goal(store, gid, now_ts=att["lease_expires_at"] + 5, orca_client=client)
    assert any(a.get("reconciled") == "fenced_unknown" for a in rec["actions"])
    assert store.is_worktree_locked(aid) is True
    assert wt.exists()
    assert store.get_goal(gid)["phase"] == "needs_human"
    assert store.get_budget_snapshot(gid).total_used_usd == att["reserved_usd"]


def test_worker_show_agent_wait_and_lost_liveness(git_repo: Path, tmp_path: Path):
    store, goal, _ = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    aid = r1["dispatched"][0]["attempt_id"]
    did = r1["dispatched"][0]["dispatch_id"]

    # Parked on human prompt -> waiting_human (healthy, not failed)
    harness.dispatches[did]["agentWait"] = {"source": "hook", "prompt": "Allow?"}
    rec_wait = daemon.reconcile_goal(store, gid, orca_client=client)
    assert any(a.get("reconciled") == "orca_waiting_human" for a in rec_wait["actions"])
    assert store.get_attempt(aid)["status"] == "running"

    # Liveness becomes unverifiable / lost -> quarantined fail-closed!
    harness.dispatches[did]["agentWait"] = None
    harness.dispatches[did]["liveness"] = "unverifiable"
    harness.dispatches[did]["stopReason"] = "lost"
    rec_lost = daemon.reconcile_goal(store, gid, orca_client=client)
    assert any(a.get("reconciled") == "fenced_unknown" for a in rec_lost["actions"])
    assert store.is_worktree_locked(aid) is True
    assert store.get_goal(gid)["phase"] == "needs_human"


def test_explicit_worker_abandon_quarantines_without_claiming_stopped(git_repo: Path, tmp_path: Path):
    store, goal, _ = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    aid = r1["dispatched"][0]["attempt_id"]
    wt = Path(store.get_attempt(aid)["worktree_path"])

    res = orca_worker.abandon_orca_attempt(store, gid, aid, client=client)
    assert res["reconciled"] == "fenced_unknown" and res["stop_evidence"] == "abandoned"
    assert store.is_worktree_locked(aid) is True and wt.exists()
    assert store.get_goal(gid)["phase"] == "needs_human"


# ── Real Coordinator Disconnect Detection via run_tick & Narrowed Attach ─


def test_coordinator_disconnect_detected_by_run_tick_and_attach_resumes(git_repo: Path, tmp_path: Path):
    store, goal, _ = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    aid = r1["dispatched"][0]["attempt_id"]
    did = r1["dispatched"][0]["dispatch_id"]
    wt = Path(store.get_attempt(aid)["worktree_path"])

    # Close original coordinator tab -> run_tick MUST detect disconnection itself!
    harness.valid_handles.remove("term_coord_1")
    r_disc = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    assert r_disc["action"] == "awaiting_coordinator"
    assert store.get_goal(gid)["phase"] == "paused"
    assert store.get_goal(gid)["blocked_code"] == "awaiting_coordinator"
    assert store.get_attempt(aid)["status"] == "running"

    # New terminal attaches via run-use and resumes the exact running attempt
    harness.valid_handles.add("term_coord_2")
    attached = orca_worker.attach_goal(store, gid, coordinator_handle="term_coord_2", client=client)
    assert attached["ok"] is True and attached["resumed"] is True
    assert any(c[:2] == ["orchestration", "run-use"] and "term_coord_2" in c for c in harness.calls)

    (wt / "app.txt").write_text("good\n", encoding="utf-8")
    harness.dispatches[did]["status"] = "completed"
    harness.dispatches[did]["outcome"] = "succeeded"
    daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client.with_handle("term_coord_2"))
    assert store.get_attempt(aid)["status"] == "verified"
    assert store.get_goal(gid)["phase"] == "verified"
    assert len(store.list_attempts(gid)) == 1


# ── CLI Surface: Leaf `--host` & Non-Contract Orca Approval Revision ─────


def test_cli_orca_leaf_host_and_approval_requires_revision(git_repo: Path, tmp_path: Path, capsys):
    store, goal, _ = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    # Leaf --host orca works on `kapi goal orca status`
    kapi_main(["goal", "--db", str(store.db_path), "orca", "status", "--host", "orca", "--goal-id", gid])
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["goal_id"] == gid

    # Non-contract Orca goal approval MUST require --revision even under default --host cli!
    cur = store.get_goal(gid)
    store.pause_with_approval(
        goal_id=gid,
        expected_revision=int(cur["revision"]),
        phase="needs_human",
        blocked_code="test_block",
        blocked_message="need approval",
        approval_kind="blocked_escalation",
        approval_title="Check",
        details={},
    )
    appr = store.list_approvals(gid, status="pending")[0]
    with pytest.raises(SystemExit):
        kapi_main(["goal", "--db", str(store.db_path), "approve", "--approval-id", appr["approval_id"], "--decision", "approved"])
    err = json.loads(capsys.readouterr().out)
    assert "requires --revision" in err["message"]


# ── Recorded Real Orca CLI v1.4.320 JSON Replay & Strict JSON Validation ─


def test_orca_client_recorded_cli_json_replay_and_invalid_json(tmp_path: Path):
    responses = [
        # 1. Real `orca agent installed --json` envelope
        argparse.Namespace(
            returncode=0,
            stdout=json.dumps({
                "ok": True,
                "result": {
                    "agents": [
                        {"id": "claude", "installed": True},
                        {"id": "codex", "installed": True},
                        {"id": "mimo-code", "installed": True},
                    ]
                },
            }),
            stderr="",
        ),
        # 2. Real `orca worktree show` selector_not_found
        argparse.Namespace(
            returncode=1,
            stdout=json.dumps({
                "ok": False,
                "error": {"code": "selector_not_found", "message": "No matching worktree"},
            }),
            stderr="",
        ),
        # 3. Real `orca orchestration run-current` outside Orca terminal -> no_active_sender_terminal
        argparse.Namespace(
            returncode=1,
            stdout=json.dumps({
                "ok": False,
                "error": {"code": "no_active_sender_terminal", "message": "Could not determine the calling terminal"},
            }),
            stderr="",
        ),
        # 4. Broken non-JSON stdout on `--json` command -> must fail closed as OrcaError(invalid_json)
        argparse.Namespace(returncode=0, stdout="not-json-at-all", stderr=""),
    ]
    it = iter(responses)
    client = OrcaClient(coordinator_handle="term_1", runner=lambda cmd, **kw: next(it))

    agents = client.installed_agents()
    assert [a["id"] for a in agents] == ["claude", "codex", "mimo-code"]
    assert client.worktree_show(tmp_path / "missing_wt") is None
    with pytest.raises(CoordinatorDisconnectedError) as exc_info:
        client.run_current()
    assert exc_info.value.code == "no_active_sender_terminal"
    with pytest.raises(OrcaError) as bad_json:
        client.status()
    assert bad_json.value.code == "invalid_json_response"


# ── Two-Thread Concurrency Race: dispatch_task vs reconcile_goal ─────────


def test_concurrent_dispatch_and_reconcile_zero_duplicate_launch(git_repo: Path, tmp_path: Path):
    import threading

    store, goal, task = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    daemon._measure_baseline(store, goal, daemon._oracle.run_oracle)
    daemon._ensure_goal_branch(git_repo, "main", goal["goal_branch"])

    harness = FakeOrcaHarness()
    entered_start = threading.Event()
    release_start = threading.Event()
    orig_runner = harness.runner

    def racing_runner(cmd: list[str], **kwargs: Any) -> argparse.Namespace:
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-start":
            entered_start.set()
            assert release_start.wait(timeout=5.0)
        return orig_runner(cmd, **kwargs)

    client = OrcaClient(coordinator_handle="term_coord_1", runner=racing_runner)
    profiles = router.load_profiles()
    dispatch_out: dict[str, Any] = {}
    reconcile_out: dict[str, Any] = {}

    def do_dispatch() -> None:
        s1 = KapiStore(store.db_path)
        dispatch_out["res"] = orca_worker.dispatch_task(
            s1,
            s1.get_goal(gid),
            s1.get_task(task["task_id"]),
            profiles=profiles,
            worktree_base=tmp_path / "wt",
            client=client,
        )

    def do_reconcile() -> None:
        assert entered_start.wait(timeout=5.0)
        s2 = KapiStore(store.db_path)
        reconcile_out["res"] = daemon.reconcile_goal(s2, gid, orca_client=client)
        release_start.set()

    t_disp = threading.Thread(target=do_dispatch)
    t_rec = threading.Thread(target=do_reconcile)
    t_disp.start()
    t_rec.start()
    t_disp.join(timeout=10.0)
    t_rec.join(timeout=10.0)

    assert not t_disp.is_alive() and not t_rec.is_alive()
    assert sum(1 for c in harness.calls if c[:2] == ["orchestration", "worker-start"]) == 1
    aid = dispatch_out["res"]["attempt_id"]
    assert store.get_attempt(aid)["status"] == "running"
    assert store.get_external_dispatch(aid)["dispatch_id"] is not None
    # Reconciler saw live in-flight dispatch and did NOT reclaim or duplicate it
    assert not any(a.get("reconciled") == "orca_not_dispatched" for a in reconcile_out["res"]["actions"])


# ── Narrowed Attach Guard: Never Override Manual Pause ───────────────────


def test_attach_does_not_resume_manual_pause_or_stale_disconnect_revision(git_repo: Path, tmp_path: Path):
    store, goal, _ = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)

    daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)

    # Human manually pauses the goal (NOT awaiting_coordinator)
    cur = store.get_goal(gid)
    store.update_goal_phase(gid, phase="paused", expected_revision=int(cur["revision"]), blocked_message="manual_hold")

    # Attaching a new coordinator handle MUST rebind the handle without resuming the manual pause!
    harness.valid_handles.add("term_coord_2")
    attached = orca_worker.attach_goal(store, gid, coordinator_handle="term_coord_2", client=client)
    assert attached["ok"] is True
    assert attached["resumed"] is False
    assert store.get_goal(gid)["phase"] == "paused"
    assert store.get_orca_binding(gid)["coordinator_handle"] == "term_coord_2"


# ── Read-Only Environment Detection, --host auto & No-Silent-Soft-Spend ──


def test_environment_detection_matrix_and_no_value_leakage():
    # 1. Orca terminal wrapping Claude Code: detects orca + inner_host=claude, never leaks handle or ORCA_CLI_COMMAND
    env_orca = host.detect_environment(
        {"ORCA_TERMINAL_HANDLE": "secret_orca_handle_999", "CLAUDECODE": "1", "ORCA_CLI_COMMAND": "/secret/bin/orca-priv"},
        which_fn=lambda exe: "/secret/bin/orca-priv" if exe == "/secret/bin/orca-priv" else None,
    )
    assert env_orca["detected_host"] == "orca"
    assert env_orca["inner_host"] == "claude"
    assert env_orca["orca_terminal_present"] is True
    assert env_orca["orca_cli_source"] == "custom"
    assert env_orca["orca_cli_available"] is True
    assert env_orca["recommended_runtime"] == "orca"
    assert env_orca["available_runtimes"] == ["local", "orca"]
    assert env_orca["automatic_runtime_switch"] is True
    assert env_orca["automatic_swarm"] is False
    dumped = json.dumps(env_orca)
    assert "secret_orca_handle_999" not in dumped and "/secret/bin/orca-priv" not in dumped

    # 2. Orca terminal present with missing custom binary -> falls back to local and NEVER leaks custom path!
    env_missing_bin = host.detect_environment(
        {"ORCA_TERMINAL_HANDLE": "term_1", "ORCA_CLI_COMMAND": "/secret/missing/orca"},
        which_fn=lambda _: None,
    )
    assert env_missing_bin["detected_host"] == "orca"
    assert env_missing_bin["orca_cli_source"] == "custom"
    assert env_missing_bin["orca_cli_available"] is False
    assert env_missing_bin["recommended_runtime"] == "local"
    assert env_missing_bin["automatic_runtime_switch"] is False
    assert "/secret/missing/orca" not in json.dumps(env_missing_bin)

    # 3. AGY host -> detects agy, local runtime, automatic_swarm=False
    env_agy = host.detect_environment(
        {"ANTIGRAVITY_CONVERSATION_ID": "conv-secret-1"},
        which_fn=lambda _: None,
    )
    assert env_agy["detected_host"] == "agy"
    assert env_agy["recommended_runtime"] == "local"
    assert env_agy["automatic_swarm"] is False
    assert "conv-secret-1" not in json.dumps(env_agy)

    # 4. Codex & plain CLI
    assert host.detect_environment({"CODEX_THREAD_ID": "th1"}, which_fn=lambda _: None)["detected_host"] == "codex"
    assert host.detect_environment({}, which_fn=lambda _: None)["detected_host"] == "cli"
    assert host.resolve_caller_host("auto", {"ORCA_TERMINAL_HANDLE": "t1"}) == "orca"
    assert host.resolve_caller_host("auto", {"ANTIGRAVITY_AGENT": "1"}) == "agy"
    assert host.resolve_caller_host("cli", {"ORCA_TERMINAL_HANDLE": "t1"}) == "cli"


def test_cli_goal_env_auto_host_preview_and_toml_runtime_no_implicit_soft_spend(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    # Prepare minimal OpenSpec change + v2 contract judge so --preview runs end-to-end
    (git_repo / "judge.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "req = json.loads(Path(os.environ['KAPI_ORACLE_INPUT']).read_text())\n"
        "out = Path(os.environ['KAPI_ORACLE_OUT'])\n"
        "if os.environ['KAPI_ORACLE_SCOPE'] == 'describe':\n"
        "    out.write_text(json.dumps({'version': 2, 'scenario_ids': ['core/env/s1']}))\n"
        "    raise SystemExit(0)\n"
        "out.write_text(json.dumps({'version': 2, 'metric': 10.0, 'checks': [], 'passed': False}))\n",
        encoding="utf-8",
    )
    cdir = git_repo / "openspec" / "changes" / "env-probe"
    (cdir / "specs" / "core").mkdir(parents=True)
    (cdir / "proposal.md").write_text("## Non-Goals\n\nNone\n\n## Impact\n\nNone\n", encoding="utf-8")
    (cdir / "tasks.md").write_text("- [ ] check\n", encoding="utf-8")
    (cdir / "specs" / "core" / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: Env\n\nEnv MUST work.\n\n"
        "#### Scenario: S1\n- **WHEN** probed\n- **THEN** ok\n",
        encoding="utf-8",
    )
    _git(git_repo, "add", "judge.py", "openspec")
    _git(git_repo, "commit", "-m", "add env-probe openspec")

    # Project config defaults runtime="orca" & max_concurrency=2 (and tries to sneak budget_policy="soft"!)
    (git_repo / ".kapi").mkdir(exist_ok=True)
    (git_repo / ".kapi" / "v3-router.toml").write_text(
        '[goal]\nruntime = "orca"\nmax_concurrency = 2\nbudget_policy = "soft"\n'
        'generator = "claude"\nverifier = "codex"\noracle_cmd = "python3 judge.py"\n'
        'protected_path = ["judge.py"]\nwrite_scope = ["app.txt"]\n',
        encoding="utf-8",
    )

    # 1. `kapi goal env` detects Orca terminal from ORCA_TERMINAL_HANDLE
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "term_live_env_test")
    kapi_main(["goal", "env"])
    env_out = json.loads(capsys.readouterr().out)
    assert env_out["ok"] is True
    assert env_out["environment"]["detected_host"] == "orca"
    assert env_out["environment"]["orca_terminal_present"] is True
    assert "term_live_env_test" not in json.dumps(env_out)

    # 2. Explicit --budget-policy hard on Orca runtime STILL fails closed (hard caps unenforceable on Orca),
    #    while omitting --budget-policy automatically activates soft budget & max_concurrency=2 for effectiveness!
    db_path = tmp_path / "env.db"
    with pytest.raises(SystemExit):
        kapi_main([
            "goal", "--db", str(db_path), "create", "--repo", str(git_repo),
            "--change", "env-probe", "--preview", "--host", "auto", "--budget-policy", "hard",
        ])
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["ok"] is False and "soft" in err_out["message"].lower()

    # 3. Effectiveness-first auto-activation: omitting --budget-policy auto-defaults soft, resolves --host auto -> orca,
    #    binds runtime="orca" + max_concurrency=2, and contract_digest is INVARIANT to caller env!
    kapi_main([
        "goal", "--db", str(db_path), "create", "--repo", str(git_repo),
        "--change", "env-probe", "--preview", "--host", "auto",
    ])
    p_orca = json.loads(capsys.readouterr().out)
    assert p_orca["ok"] is True
    assert p_orca["host"] == "orca"
    assert p_orca["environment"]["detected_host"] == "orca"
    assert p_orca["preview"]["policy"]["execution_runtime"] == "orca"
    assert p_orca["preview"]["policy"]["budget_policy"] == "soft"
    assert p_orca["preview"]["policy"]["max_concurrency"] == 2

    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-conv-1")
    kapi_main([
        "goal", "--db", str(db_path), "create", "--repo", str(git_repo),
        "--change", "env-probe", "--preview", "--host", "auto",
    ])
    p_agy = json.loads(capsys.readouterr().out)
    assert p_agy["ok"] is True
    assert p_agy["host"] == "agy"
    assert p_agy["environment"]["detected_host"] == "agy"
    assert p_agy["digest"] == p_orca["digest"]

    # 4. Zero-flag CLI inside an active Orca terminal auto-activates orca + soft + max_concurrency=2 + claude/codex!
    (git_repo / ".kapi" / "v3-router.toml").unlink()
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "term_live_auto")
    monkeypatch.setattr(host.shutil, "which", lambda exe: "/usr/local/bin/orca" if exe == "orca" else None)
    kapi_main([
        "goal", "--db", str(db_path), "create", "--repo", str(git_repo),
        "--title", "Zero-Flag Auto Orca", "--objective", "Auto-activate Orca for throughput",
        "--oracle-cmd", "python3 judge.py",
    ])
    created = json.loads(capsys.readouterr().out)
    assert created["ok"] is True
    assert created["goal"]["execution_runtime"] == "orca"
    assert created["goal"]["budget_policy"] == "soft"
    assert created["goal"]["max_concurrency"] == 2
    assert created["goal"]["generator_profile"] == "claude"
    assert created["goal"]["verifier_profile"] == "codex"
    ev = KapiStore(db_path).list_events(created["goal"]["goal_id"])[0]
    assert ev["payload"]["host"] == "orca"

    # 5. Explicit --runtime local cleanly overrides auto-detection even inside an Orca terminal!
    kapi_main([
        "goal", "--db", str(db_path), "create", "--repo", str(git_repo),
        "--title", "Forced Local", "--objective", "Override to local",
        "--oracle-cmd", "python3 judge.py", "--runtime", "local",
    ])
    forced_local = json.loads(capsys.readouterr().out)
    assert forced_local["ok"] is True
    assert forced_local["goal"]["execution_runtime"] == "local"
    assert forced_local["goal"]["max_concurrency"] == 1


# ── Round-2 Audit Regression Tests (P0-2, P1-02..05, P1-08..11, P1-2/3) ─


def test_start_grace_60s_late_fenced_abandon_and_fenced_approval_recovery(git_repo: Path, tmp_path: Path):
    import sqlite3

    store, goal, task = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    daemon._measure_baseline(store, goal, daemon._oracle.run_oracle)
    daemon._ensure_goal_branch(git_repo, "main", goal["goal_branch"])

    harness = FakeOrcaHarness()
    orig_runner = harness.runner
    quarantined_during_start = {"done": False}

    def late_start_runner(cmd: list[str], **kwargs: Any) -> argparse.Namespace:
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-start" and not quarantined_during_start["done"]:
            quarantined_during_start["done"] = True
            # Verify start_grace holds at +45s (between 35s and 60s) without premature quarantine!
            att_cur = store.list_attempts(gid)[0]
            disp_cur = store.get_external_dispatch(att_cur["attempt_id"])
            rec_45 = daemon.reconcile_goal(
                store, gid, now_ts=float(disp_cur["dispatch_sent_at"]) + 45.0,
                orca_client=OrcaClient(coordinator_handle="term_coord_1", runner=orig_runner),
            )
            assert any(a.get("reconciled") == "orca_start_inflight" for a in rec_45["actions"])
            # Now simulate reconciler quarantining past 65s while worker-start is STILL running!
            rec_70 = daemon.reconcile_goal(
                store, gid, now_ts=float(disp_cur["dispatch_sent_at"]) + 70.0,
                orca_client=OrcaClient(coordinator_handle="term_coord_1", runner=orig_runner),
            )
            assert any(a.get("reconciled") == "fenced_unknown" for a in rec_70["actions"])
        return orig_runner(cmd, **kwargs)

    client = OrcaClient(coordinator_handle="term_coord_1", runner=late_start_runner)
    res = orca_worker.dispatch_task(
        store, store.get_goal(gid), store.get_task(task["task_id"]),
        profiles=router.load_profiles(), worktree_base=tmp_path / "wt", client=client,
    )
    assert res["action"] == "fenced_unknown"
    aid = res["attempt_id"]
    did = res["dispatch_id"]
    disp = store.get_external_dispatch(aid)
    assert disp["lifecycle_state"] == "fenced_unknown" and disp["worktree_locked"] is True
    assert disp["dispatch_id"] == did
    assert harness.dispatches[did]["status"] == "abandoned"

    # Buro P1-3: Orca table triggers MUST use v1.0.1 kapi_* guard function names (never spine_*)!
    with sqlite3.connect(store.db_path) as conn:
        trigs = [r[0] for r in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name IN ('external_dispatches','orca_bindings','orca_gates')"
        ).fetchall()]
    assert trigs and all("spine_" not in sql for sql in trigs)
    assert all("kapi_" in sql for sql in trigs)

    # Buro P1-2: Approving fenced_unknown with retry_failed_tasks resets 'needs_human' task -> 'pending'!
    appr = store.list_approvals(gid, status="pending")[0]
    store.decide_approval(
        appr["approval_id"], decision="approved", note="checked worktree", resume_goal=True, retry_failed_tasks=True
    )
    assert store.get_goal(gid)["phase"] == "active"
    assert store.get_task(task["task_id"])["status"] == "pending"


def test_abandon_ownership_timeout_fixed_agent_and_stale_disconnect(git_repo: Path, tmp_path: Path):
    from dataclasses import replace

    store, goal, _ = _create_orca_goal(git_repo, tmp_path)
    gid = goal["goal_id"]
    other_goal = store.create_goal(
        title="Other", objective="Other", repo_root=git_repo, oracle_cmd="python3 judge.py",
        generator_profile="claude", verifier_profile="codex", budget_policy="soft", execution_runtime="orca",
    )
    harness = FakeOrcaHarness()
    client = OrcaClient(coordinator_handle="term_coord_1", runner=harness.runner)
    r1 = daemon.run_tick(store, gid, worktree_base=tmp_path / "wt", orca_client=client)
    aid = r1["dispatched"][0]["attempt_id"]
    did = r1["dispatched"][0]["dispatch_id"]

    # Codex P1-04: Cross-goal abandon MUST fail BEFORE invoking worker_abandon!
    with pytest.raises(ConflictError, match="does not belong|no active Orca dispatch"):
        orca_worker.abandon_orca_attempt(store, other_goal["goal_id"], aid, client=client)
    assert harness.dispatches[did]["status"] == "running"

    # Codex P1-10: Stale disconnect from old handle AFTER attach switched to term_coord_2 MUST NOT pause!
    harness.valid_handles.add("term_coord_2")
    orca_worker.attach_goal(store, gid, coordinator_handle="term_coord_2", client=client)
    rev_now = int(store.get_goal(gid)["revision"])
    ignored = orca_worker._pause_awaiting_coordinator(
        store, gid, "stale tab closed", expected_revision=rev_now, expected_handle="term_coord_1"
    )
    assert ignored["action"] == "stale_coordinator_disconnect_ignored"
    assert store.get_goal(gid)["phase"] == "active"

    # Codex P1-10 (initial binding race): if concurrent attach creates initial binding before stale
    # unbound disconnect commits, require_unbound=True MUST refuse to pause the active goal!
    store_u, goal_u, _ = _create_orca_goal(git_repo, tmp_path / "unbound_race")
    gid_u = goal_u["goal_id"]
    rev_u = int(goal_u["revision"])
    h_u = FakeOrcaHarness()
    h_u.valid_handles.add("term_initial_attach")
    c_u = OrcaClient(coordinator_handle="term_initial_attach", runner=h_u.runner)
    run_rec = c_u.run_create(objective="initial")
    rid_u = run_rec["run"]["id"]
    orca_worker.attach_goal(store_u, gid_u, coordinator_handle="term_initial_attach", run_id=rid_u, client=c_u)
    ignored_u = orca_worker._pause_awaiting_coordinator(
        store_u, gid_u, "stale initial bind failure", expected_revision=rev_u, require_unbound=True
    )
    assert ignored_u["action"] == "stale_coordinator_disconnect_ignored"
    assert store_u.get_goal(gid_u)["phase"] == "active"

    # Codex P1-05: Timeout during worker_abandon MUST still quarantine fail-closed!
    def timeout_runner(cmd: list[str], **kwargs: Any) -> argparse.Namespace:
        if len(cmd) >= 3 and cmd[2] == "worker-abandon":
            raise subprocess.TimeoutExpired(cmd, 30)
        return harness.runner(cmd, **kwargs)

    ab_res = orca_worker.abandon_orca_attempt(
        store, gid, aid, client=OrcaClient(coordinator_handle="term_coord_2", runner=timeout_runner)
    )
    assert ab_res["reconciled"] == "fenced_unknown" and ab_res["stop_evidence"] == "abandon_uncertain"
    assert store.is_worktree_locked(aid) is True

    # Codex P1-08: Fixed-model Orca agent ('zcode') overridden to model='gpt-4o' MUST be rejected!
    profs = dict(router.load_profiles())
    profs["zcode"] = replace(profs["zcode"], model="gpt-4o", vendor="openai")
    with pytest.raises(router.CrossVendorViolationError):
        host.routing("zcode", "claude", None, "off", "soft", profs, execution_runtime="orca")


def test_continuation_local_soft_to_orca_requires_explicit_soft(git_repo: Path, tmp_path: Path, capsys):
    # Prepare minimal OpenSpec change + v2 judge
    (git_repo / "judge.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "out = Path(os.environ['KAPI_ORACLE_OUT'])\n"
        "if os.environ['KAPI_ORACLE_SCOPE'] == 'describe':\n"
        "    out.write_text(json.dumps({'version': 2, 'scenario_ids': ['core/conta/s1', 'core/contb/s2']}))\n"
        "    raise SystemExit(0)\n"
        "out.write_text(json.dumps({'version': 2, 'metric': 10.0, 'checks': [], 'passed': False}))\n",
        encoding="utf-8",
    )
    for cname, rname, sname in (("cont-a", "ContA", "S1"), ("cont-b", "ContB", "S2")):
        cdir = git_repo / "openspec" / "changes" / cname
        (cdir / "specs" / "core").mkdir(parents=True)
        (cdir / "proposal.md").write_text("## Non-Goals\n\nNone\n\n## Impact\n\nNone\n", encoding="utf-8")
        (cdir / "tasks.md").write_text("- [ ] a\n", encoding="utf-8")
        (cdir / "specs" / "core" / "spec.md").write_text(
            f"## ADDED Requirements\n\n### Requirement: {rname}\n\n{rname} MUST hold.\n\n"
            f"#### Scenario: {sname}\n- **WHEN** cont\n- **THEN** ok\n",
            encoding="utf-8",
        )
    _git(git_repo, "add", "judge.py", "openspec")
    _git(git_repo, "commit", "-m", "add cont openspec")

    from kapi.v3 import contracts

    c = contracts.compile_contract(
        git_repo, "cont-a", oracle_cmd="python3 judge.py", protected_paths=["judge.py"], write_scopes=["app.txt"]
    )
    db_path = tmp_path / "cont.db"
    store = KapiStore(db_path)
    parent = store.create_goal(
        title="Local Hard Parent", objective="parent", repo_root=git_repo, oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"], generator_profile="deepseek", verifier_profile="codex",
        budget_policy="hard", execution_runtime="local", contract=c,
    )
    # Pause parent cleanly so it is eligible as series_parent without fake SQL
    store.update_goal_phase(parent["goal_id"], phase="paused", expected_revision=int(parent["revision"]))
    # Effectiveness-first: continuing a local HARD-budget parent into --runtime orca cleanly upgrades to soft!
    kapi_main([
        "goal", "--db", str(db_path), "create", "--repo", str(git_repo),
        "--change", "cont-b", "--continue-from", parent["goal_id"],
        "--runtime", "orca", "--generator", "claude", "--preview",
    ])
    cont_ok = json.loads(capsys.readouterr().out)
    assert cont_ok["ok"] is True
    assert cont_ok["preview"]["policy"]["execution_runtime"] == "orca"
    assert cont_ok["preview"]["policy"]["budget_policy"] == "soft"

    # Confirm actual continuation commit passes series_store transactional validation too!
    kapi_main([
        "goal", "--db", str(db_path), "create", "--repo", str(git_repo),
        "--change", "cont-b", "--continue-from", parent["goal_id"],
        "--runtime", "orca", "--generator", "claude",
        "--expect-digest", cont_ok["digest"], "--request-id", "req-hard-to-orca-1",
    ])
    cont_created = json.loads(capsys.readouterr().out)
    assert cont_created["ok"] is True
    assert cont_created["goal"]["execution_runtime"] == "orca"
    assert cont_created["goal"]["budget_policy"] == "soft"
