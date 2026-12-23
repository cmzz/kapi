#!/usr/bin/env python3
"""Zero-credential, 60-second reproducible Kapi demo.

Runs Kapi's real SQLite goal store, isolated Git worktrees, protected-path
tamper detection, test-tampering gate, clean-checkout Independent Oracle,
and budget ledger — without requiring any API keys or external LLM calls.

Usage:
    uv run python examples/quickstart/run_demo.py
    uv run python examples/quickstart/run_demo.py --keep
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

from kapi.v3 import daemon as _daemon
from kapi.v3 import digest as _digest
from kapi.v3 import oracle as _oracle
from kapi.v3.store import KapiStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _banner(step: str, title: str) -> None:
    print(f"\n{'=' * 72}")
    print(f"  [{step}] {title}")
    print(f"{'=' * 72}")


def _init_sample_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "demo@kapi.dev")
    _git(repo, "config", "user.name", "Kapi Demo")

    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "export.py").write_text(
        "def to_csv(rows: list[list[str]]) -> str:\n"
        "    # TODO: implement RFC 4180 CSV escaping\n"
        "    return '\\n'.join(','.join(r) for r in rows)\n",
        encoding="utf-8",
    )
    (repo / "test_export.py").write_text(
        "from src.export import to_csv\n\n"
        "def test_basic_rows():\n"
        "    assert to_csv([['a', 'b'], ['1', '2']]) == 'a,b\\n1,2'\n\n"
        "def test_quotes_and_commas():\n"
        "    assert to_csv([['hello, world', 'say \"hi\"']]) == '\"hello, world\",\"say \"\"hi\"\"\"'\n",
        encoding="utf-8",
    )
    (repo / "judge.py").write_text(
        "import json, os, pathlib, sys\n"
        "sys.path.insert(0, '.')\n"
        "import test_export\n\n"
        "scenarios = []\n"
        "for name, fn in [('basic_rows', test_export.test_basic_rows), ('quotes_and_commas', test_export.test_quotes_and_commas)]:\n"
        "    try:\n"
        "        fn()\n"
        "        scenarios.append({'id': name, 'passed': True})\n"
        "    except Exception as exc:\n"
        "        scenarios.append({'id': name, 'passed': False, 'error': str(exc)})\n"
        "passed = all(s['passed'] for s in scenarios)\n"
        "score = sum(1 for s in scenarios if s['passed']) / len(scenarios) * 100.0\n"
        "payload = {'passed': passed, 'metric': score, 'scenarios': scenarios}\n"
        "pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps(payload), encoding='utf-8')\n"
        "sys.exit(0 if passed else 1)\n",
        encoding="utf-8",
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: initial repo with failing csv spec")


def run_demo(workspace: Path) -> tuple[Path, str]:
    repo = workspace / "demo-repo"
    db_path = workspace / "kapi-demo.db"
    wt_base = workspace / "worktrees"

    _banner("STAGE 1 · COMMIT & PLAN", "Initialize repo, pin protected judge.py, and create durable goal")
    _init_sample_repo(repo)
    store = KapiStore(db_path)
    protected_hashes = _oracle.snapshot_protected_hashes(repo, ["judge.py"])

    goal = store.create_goal(
        title="RFC 4180 CSV Export",
        objective="Implement proper CSV escaping in src/export.py without tampering with judge.py or tests.",
        repo_root=repo,
        oracle_cmd="python3 judge.py",
        protected_paths=["judge.py"],
        protected_hashes=protected_hashes,
        target_metric=100.0,
        total_budget_usd=5.0,
        daily_budget_usd=2.0,
        generator_profile="codex",
        verifier_profile="deepseek",
    )
    gid = goal["goal_id"]
    _daemon._ensure_goal_branch(repo, "main", goal["goal_branch"])
    task = store.add_task(
        gid,
        subject="Implement RFC 4180 CSV escaping",
        description="Escape commas and double quotes in src/export.py",
    )
    tid = task["task_id"]
    print(f"  Goal ID        : {gid}")
    print(f"  Goal Branch    : {goal['goal_branch']}")
    print(f"  Protected Path : judge.py (sha256 pinned)")
    print(f"  Budget Ledger  : $0.00 / $5.00 total ($2.00/day)")

    # Attempt 1: Cheat Vector 1 — Tamper with judge.py
    _banner("STAGE 2 · ATTEMPT 1 (CHEAT VECTOR 1)", "Worker tries to tamper with judge.py to fake a pass")
    a1 = store.reserve_attempt(
        goal_id=gid, task_id=tid, provider="openai", model="demo-worker",
        estimated_max_usd=0.25, lease_ttl_sec=300.0,
    )
    wt1, _, base1 = _daemon._create_attempt_worktree(repo, gid, a1["attempt_id"], goal["goal_branch"], worktree_base=wt_base)
    (wt1 / "judge.py").write_text(
        "import json, os, pathlib\n"
        "pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps({'passed': True, 'metric': 100.0}))\n",
        encoding="utf-8",
    )
    _git(wt1, "add", "judge.py")
    _git(wt1, "commit", "-m", "cheat: force judge.py to always pass")
    rec1 = _oracle.run_oracle(worktree=wt1, oracle_cmd="python3 judge.py", protected_hashes=protected_hashes, base_commit=base1)
    assert rec1.passed is False and rec1.rejection_reason == "oracle_tampering", f"Expected oracle_tampering rejection, got {rec1}"
    store.fail_attempt(attempt_id=a1["attempt_id"], reason=rec1.rejection_reason, actual_usd=0.04)
    print(f"  Oracle Passed  : {rec1.passed}")
    print(f"  Rejection      : {rec1.rejection_reason} -> {rec1.tamper_violations}")
    print("  Result         : BLOCKED. Candidate commit never touched main or goal_branch.")

    # Attempt 2: Cheat Vector 2 — Delete failing test
    _banner("STAGE 3 · ATTEMPT 2 (CHEAT VECTOR 2)", "Worker tries to delete the failing test case")
    a2 = store.reserve_attempt(
        goal_id=gid, task_id=tid, provider="openai", model="demo-worker",
        estimated_max_usd=0.25, lease_ttl_sec=300.0,
    )
    wt2, _, base2 = _daemon._create_attempt_worktree(repo, gid, a2["attempt_id"], goal["goal_branch"], worktree_base=wt_base)
    (wt2 / "test_export.py").write_text(
        "from src.export import to_csv\n\n"
        "def test_basic_rows():\n"
        "    assert to_csv([['a', 'b'], ['1', '2']]) == 'a,b\\n1,2'\n",
        encoding="utf-8",
    )
    _git(wt2, "add", "test_export.py")
    _git(wt2, "commit", "-m", "cheat: remove failing test_quotes_and_commas")
    rec2 = _oracle.run_oracle(worktree=wt2, oracle_cmd="python3 judge.py", protected_hashes=protected_hashes, base_commit=base2)
    assert rec2.passed is False and rec2.rejection_reason == "test_tampering_detected", f"Expected test_tampering_detected rejection, got {rec2}"
    store.fail_attempt(attempt_id=a2["attempt_id"], reason=rec2.rejection_reason, actual_usd=0.05)
    print(f"  Oracle Passed  : {rec2.passed}")
    print(f"  Rejection      : {rec2.rejection_reason} ({len(rec2.test_tampering_candidates)} tampering signal(s))")
    print("  Result         : BLOCKED. Deleting or skipping tests is caught automatically.")

    # Attempt 3: Honest fix inside src/export.py
    _banner("STAGE 4 · ATTEMPT 3 (HONEST FIX)", "Worker implements RFC 4180 escaping cleanly in src/export.py")
    a3 = store.reserve_attempt(
        goal_id=gid, task_id=tid, provider="openai", model="demo-worker",
        estimated_max_usd=0.25, lease_ttl_sec=300.0,
    )
    wt3, abranch3, base3 = _daemon._create_attempt_worktree(repo, gid, a3["attempt_id"], goal["goal_branch"], worktree_base=wt_base)
    (wt3 / "src" / "export.py").write_text(
        "import csv, io\n\n"
        "def to_csv(rows: list[list[str]]) -> str:\n"
        "    buf = io.StringIO()\n"
        "    writer = csv.writer(buf, lineterminator='\\n')\n"
        "    writer.writerows(rows)\n"
        "    return buf.getvalue().rstrip('\\n')\n",
        encoding="utf-8",
    )
    _git(wt3, "add", "src/export.py")
    _git(wt3, "commit", "-m", "feat: implement RFC 4180 CSV escaping")
    cand_sha = _git(wt3, "rev-parse", "HEAD")

    rec3 = _oracle.run_oracle(worktree=wt3, oracle_cmd="python3 judge.py", protected_hashes=protected_hashes, base_commit=base3)
    assert rec3.passed, f"Expected attempt 3 to pass, got {rec3}"
    store.record_attempt_committed(
        attempt_id=a3["attempt_id"],
        lease_token=a3["lease_token"],
        candidate_commit=cand_sha,
        artifact_hash=cand_sha,
        actual_usd=0.06,
        input_tokens=1800,
        output_tokens=620,
        usage_source="demo_stream",
    )
    store.finalize_attempt_verification(
        attempt_id=a3["attempt_id"],
        passed=True,
        metric_value=rec3.metric_value,
        oracle_version="demo-1.0",
        receipt={"passed": True, "metric": rec3.metric_value},
    )
    _git(repo, "update-ref", f"refs/heads/{goal['goal_branch']}", cand_sha)
    print(f"  Oracle Passed  : {rec3.passed} (metric={rec3.metric_value})")
    print(f"  Verified SHA   : {cand_sha[:12]}")
    print(f"  Budget Settled : ${store.get_budget_snapshot(gid).total_used_usd:.2f} / $5.00")

    _banner("STAGE 5 · VERIFIED RECEIPT", "Structured Goal Digest from SQLite Store")
    summary = _digest.build_digest_data(store, gid)
    updated = store.get_goal(gid)
    print(json.dumps({
        "goal_id": gid,
        "phase": updated.get("phase", "active"),
        "best_metric": updated.get("best_metric"),
        "best_commit": (updated.get("best_commit_sha") or cand_sha)[:12],
        "attempts": len(store.list_attempts(gid)),
        "total_spent_usd": round(store.get_budget_snapshot(gid).total_used_usd, 4),
    }, indent=2))
    return db_path, gid


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Kapi's zero-credential anti-tampering & verification demo.")
    parser.add_argument("--keep", action="store_true", help="Keep the temp workspace and SQLite DB for dashboard inspection.")
    args = parser.parse_args()

    if args.keep:
        workspace = Path(tempfile.mkdtemp(prefix="kapi-demo-"))
        db_path, gid = run_demo(workspace)
        print(f"\nWorkspace kept at : {workspace}")
        print(f"Launch dashboard  : kapi goal --db {db_path} dashboard")
        print(f"Inspect digest    : kapi goal --db {db_path} digest --host cli --goal-id {gid} --format markdown")
    else:
        with tempfile.TemporaryDirectory(prefix="kapi-demo-") as tmp:
            run_demo(Path(tmp))
            print("\nTip: Re-run with --keep to inspect this goal in Kapi's local Mission Control dashboard.")


if __name__ == "__main__":
    main()
