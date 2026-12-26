"""Dual-speed diagnostic benchmark slice for Kapi v2.0.0 (`kapi bench run`).

Exercises core Meta-Harness invariants & operational hot paths inside a local
ephemeral sandbox in seconds (zero external API spend).
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import constraints as _constraints
from . import providers as _providers
from .store import KapiStore


def _run_case(name: str, fn: Any) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        detail = fn()
        return {
            "id": name,
            "passed": True,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "detail": detail if isinstance(detail, dict) else {"note": str(detail)},
        }
    except Exception as exc:
        return {
            "id": name,
            "passed": False,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "error": str(exc),
        }


def run_benchmark_slice(*, cli_bin: str = "kapi") -> dict[str, Any]:
    """Run all deterministic v2.0.0 Meta-Harness diagnostic checks."""
    results: list[dict[str, Any]] = []

    def _case_warm_retry_gate() -> dict[str, Any]:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        _providers.record_provider_session(
            conn,
            goal_id="bg1",
            task_id="bt1",
            attempt_id="ba1",
            provider="codex",
            provider_instance="inst-1",
            native_session_id="ns-1",
            native_turn_id="nt-1",
            parent_attempt_id="ba1",
            goal_revision=1,
            base_commit="abc",
            worktree_identity="/wt/1",
            permission_fingerprint="tools",
            model_identity="openai:gpt-6.3-astra",
        )
        prior = _providers.latest_provider_session(conn, goal_id="bg1", task_id="bt1")
        ctx = {
            "provider_instance": "inst-1",
            "parent_attempt_id": "ba1",
            "goal_revision": 1,
            "base_commit": "abc",
            "worktree_identity": "/wt/1",
            "permission_fingerprint": "tools",
            "model_identity": "openai:gpt-6.3-astra",
        }
        warm = _providers.evaluate_warm_retry_eligibility(prior, current_context=ctx)
        cold = _providers.evaluate_warm_retry_eligibility(prior, current_context={**ctx, "base_commit": "def"})
        ctrl = _providers.evaluate_warm_retry_eligibility(prior, current_context=ctx, control_rate=1.0)
        assert warm.eligible and warm.strategy == "warm_resume"
        assert not cold.eligible and cold.strategy == "cold_forced"
        assert not ctrl.eligible and ctrl.strategy == "cold_control"
        return {"warm": warm.strategy, "cold": cold.strategy, "control": ctrl.strategy}

    def _case_usage_limit_quota_vs_429() -> dict[str, Any]:
        now = time.time()
        q = _providers.classify_usage_limit("usage_limit", {"resetAt": now + 1800}, now=now)
        r = _providers.classify_usage_limit("HTTP 429 Too Many Requests", now=now)
        assert q.auto_resumable and q.wait_kind == "quota"
        assert not r.auto_resumable and r.kind == "rate_limit_429"
        return {"quota_auto": q.auto_resumable, "bare_429_auto": r.auto_resumable}

    def _case_runaway_guard() -> dict[str, Any]:
        g = _providers.RunawayGuard(action_threshold=3, polling_threshold=3)
        g.record_action("read_file", {"p": "x.py"})
        g.record_action("read_file", {"p": "x.py"})
        sig = g.record_action("read_file", {"p": "x.py"})
        assert sig is not None and sig.kind == "exact_action_repeat"
        return {"detected": sig.kind, "count": sig.count}

    def _case_task_local_blocking() -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="kapi-bench-") as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "b@e.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "B"], check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            store = KapiStore(root / "bench.db")
            g = store.create_goal(
                title="Bench Local Block",
                objective="Test task-level blocking",
                repo_root=repo,
                base_branch="main",
                oracle_cmd="true",
                protected_paths=[],
                generator_profile="codex",
                verifier_profile="claude",
                budget_policy="observe",
            )
            t1 = store.add_task(g["goal_id"], subject="T1", description="Task 1", write_scopes=["a.py"])
            t2 = store.add_task(g["goal_id"], subject="T2", description="Task 2", write_scopes=["b.py"])
            store.block_task_locally(
                g["goal_id"],
                t1["task_id"],
                kind="task_decision",
                title="Need clarification on T1",
            )
            ready = [t["task_id"] for t in store.list_ready_tasks(g["goal_id"])]
            assert t1["task_id"] not in ready
            assert t2["task_id"] in ready
            assert store.get_goal(g["goal_id"])["phase"] != "needs_human"
            return {"blocked_task": t1["task_id"], "runnable_sibling": t2["task_id"]}

    def _case_constraints_ledger_cap() -> dict[str, Any]:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        c1 = _constraints.add_constraint(conn, goal_id="g1", body="Always preserve API backward compatibility.")
        _constraints.add_constraint(
            conn,
            goal_id="g1",
            body="Use SQLite WAL mode with lazy table creation.",
            supersedes_id=c1["constraint_id"],
        )
        for i in range(12):
            _constraints.add_constraint(
                conn,
                goal_id="g1",
                body=f"Constraint #{i}: " + ("important invariant detail " * 8),
            )
        rendered = _constraints.render_constraints_tail(conn, "g1", max_tokens=500)
        assert rendered["tokens"] <= 500
        assert rendered["truncated"] is True
        return {"tokens": rendered["tokens"], "included": len(rendered["included_ids"]), "truncated": rendered["truncated"]}

    def _case_attempt_hidden_checkpoint() -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="kapi-bench-ckpt-") as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "b@e.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "B"], check=True)
            (repo / "f.py").write_text("v = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "f.py"], check=True)
            subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            head0 = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
            (repo / "wip.py").write_text("wip = 1\n", encoding="utf-8")
            ckpt = _providers.create_attempt_checkpoint(repo, goal_id="bg", attempt_id="att1")
            head1 = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
            assert ckpt["ok"] and ckpt["oracle_valid"] is False and head0 == head1
            return {"ref": ckpt["ref"], "oracle_valid": ckpt["oracle_valid"]}

    def _case_cli_startup_latency() -> dict[str, Any]:
        t0 = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-c", "from kapi.cli import main; main(['--version'])"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        ms = int((time.monotonic() - t0) * 1000)
        assert "kapi" in (proc.stdout + proc.stderr).lower()
        return {"startup_ms": ms, "version": (proc.stdout or proc.stderr).strip()}

    cases = [
        ("warm_retry_9_field_gate_and_cold_control", _case_warm_retry_gate),
        ("usage_limit_quota_vs_bare_429", _case_usage_limit_quota_vs_429),
        ("runaway_guard_early_stop", _case_runaway_guard),
        ("task_local_blocking_sibling_parallelism", _case_task_local_blocking),
        ("constraints_ledger_500_token_cap", _case_constraints_ledger_cap),
        ("attempt_hidden_git_checkpoint", _case_attempt_hidden_checkpoint),
        ("cli_startup_latency_ms", _case_cli_startup_latency),
    ]
    for cid, fn in cases:
        results.append(_run_case(cid, fn))

    failed = [r for r in results if not r["passed"]]
    return {
        "ok": True,
        "passed": len(failed) == 0,
        "total": len(results),
        "failed": len(failed),
        "results": results,
    }
