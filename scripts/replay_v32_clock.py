"""A 72-hour simulated UTC timeline, with a fresh scheduler process on each tick."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from replay_v32_history import REPO, clean_env, git, require, rev, snapshot

sys.path.insert(0, str(REPO / "src"))

from kapi.v3 import contracts, daemon, oracle, router
from kapi.v3.store import ConflictError, KapiStore

START = datetime(2026, 12, 16, tzinfo=timezone.utc).timestamp()
SCENARIO = "score/restore/threshold"
JUDGE = '''import json, os
from pathlib import Path
request = json.loads(Path(os.environ["KAPI_ORACLE_INPUT"]).read_text())
out = Path(os.environ["KAPI_ORACLE_OUT"])
if request["scope"] == "describe":
    out.write_text(json.dumps({"version":2, "scenario_ids":["score/restore/threshold"]}))
    raise SystemExit()
value = int(Path("score").read_text())
(out.parent / "score.txt").write_text(f"measured score = {value}")
checks = [{"id":key, "passed":value >= 30, "evidence":"score.txt"} for key in request["scenario_ids"]]
out.write_text(json.dumps({"version":2, "metric":value, "passed":value >= 30, "checks":checks}))
'''


def rates():
    cap = router.estimate_max_reservation_usd(router.resolve_profile("deepseek"))
    review = router.estimate_max_reservation_usd(router.resolve_profile("qwen"),
                                                 max_input_tokens=16_000, max_output_tokens=2_000)
    require(cap > 3 * review > 0, "update synthetic rate fixture for local profiles")
    return cap, review


def seed(root):
    repo = root / "main"
    repo.mkdir()
    (repo / "judge.py").write_text(JUDGE)
    (repo / "score").write_text("10")
    spec = repo / "openspec/changes/demo/specs/score/spec.md"
    spec.parent.mkdir(parents=True)
    spec.write_text("## ADDED Requirements\n### Requirement: Restore\nScore MUST reach 30.\n"
                    "#### Scenario: Threshold\n- **WHEN** measured\n- **THEN** score >= 30\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Start")
    store = KapiStore(root / "clock.db")
    opts = dict(oracle_cmd=f"{shlex.quote(sys.executable)} judge.py", protected_paths=["judge.py"],
                verifier_review_mode="always", target_metric=30)
    contract = contracts.compile_contract(repo, "demo", write_scopes=["score"], **opts)
    cap, _ = rates()
    store.create_goal(goal_id="delivery", title="Restore", objective="Reach 30", repo_root=repo,
                      max_rounds=2, contract=contract, verifier_profile="qwen",
                      daily_budget_usd=cap, total_budget_usd=cap * 3, **opts)
    store.add_task("delivery", task_key="patch", subject="Restore", description="Reach 30", scenario_ids=[SCENARIO])
    store.start("delivery", store.plan_digest("delivery"), "launch")
    return contract["base_sha"]


def calls(root):
    log = root / "calls"
    return log.read_text().splitlines() if log.exists() else []


def schedule(root):
    def record(label):
        with (root / "calls").open("a") as out:
            print(label, file=out)

    def verify(**kwargs):
        record(kwargs["scope"])
        return oracle.run_oracle(**kwargs)

    def dispatch(profile, prompt, cwd, max_budget_usd, enable_tools=True, **kwargs):
        cap, review = rates()
        if enable_tools:
            record("writer")
            (Path(cwd) / "score").write_text("30")
            return router.ExecutionResult(True, "complete", 0, profile.name, profile.model,
                                          actual_usd=cap - review / 2)
        record("review")
        if calls(root).count("review") == 1:
            return router.ExecutionResult(False, "", 503, profile.name, profile.model,
                                          actual_usd=review, error="offline fixture outage")
        result = {"verdict":"approve", "reason":"measurement verified", "claims":[{
            "id":SCENARIO, "statement":"Threshold met", "source_url":"oracle://score",
            "source_excerpt":"measured score = 30", "evidence_strength":"strong", "challenge_status":"upheld",
        }]}
        return router.ExecutionResult(True, json.dumps(result), 0, profile.name, profile.model, actual_usd=review)

    store = KapiStore(root / "clock.db")
    tick = daemon.run_tick(store, "delivery", worktree_base=root / "trees", dispatch_fn=dispatch,
                           oracle_fn=verify, replan_fn=None)
    return tick["action"]


def slow_call(root, now):
    # Separate attempt to make a forced expiry independent of delivery recovery.
    now[0] = START + 3600
    repo = root / "slow"
    git(root, "clone", "-q", "--no-local", str(root / "main"), str(repo))
    store = KapiStore(root / "clock.db")
    gid = "slow"
    store.create_goal(goal_id=gid, title="Slow", objective="Exercise deadline",
                      repo_root=repo, oracle_cmd="unused", daily_budget_usd=2, total_budget_usd=3)
    task = store.add_task(gid, subject="slow", description="observe")
    item = store.reserve_attempt(goal_id=gid, task_id=task["task_id"], provider="fixture", model="fixture",
                                 estimated_max_usd=1, lease_ttl_sec=90, initial_lease_sec=45)
    aid, token = item["attempt_id"], item["lease_token"]
    store.mark_attempt_running(aid, token)
    poll = daemon._progress_callback(store, item, repo, rev(repo, "HEAD"), 45)
    for sec, content, renewals in [(12, "10", 0), (24, "20", 1), (36, "20", 1), (48, "30", 2)]:
        now[0] = START + 3600 + sec
        (repo / "score").write_text(content)
        require(poll() and store.count_events(gid, "attempt.renewed") == renewals, "bad renewal")
    require(store.get_attempt(aid)["lease_expires_at"] == item["dispatch_deadline"], "renewed past hard cap")
    now[0] = START + 3600 + 100
    require(not poll(), "expired attempt retained ownership")
    daemon.reconcile_goal(KapiStore(root / "clock.db"), gid)
    require(store.get_attempt(aid)["status"] == "timed_out", "orphan not closed on first reconciliation")
    for _ in range(2):
        try:
            store.record_attempt_committed(attempt_id=aid, lease_token=token, candidate_commit=rev(repo, "HEAD"),
                                           artifact_hash="late", actual_usd=1)
        except ConflictError:
            pass
        else:
            raise AssertionError("expired delivery accepted")
    require(store.get_latest_checkpoint(gid) is None, "late call promoted")
    cost = store.get_budget_snapshot(gid)
    require(cost.total_reserved_usd == 0 and cost.total_committed_usd == 1, "lost or duplicated unknown cost")
    return {"renewals": 2, "expired_results_rejected": 2, "retained_usd": cost.total_committed_usd}


def drill(root):
    now = [START]
    ticks = []
    with patch("time.time", side_effect=lambda: now[0]):
        initial = seed(root)
        store = KapiStore(root / "clock.db")
        gid = "delivery"

        def tick(hour):
            now[0] = START + hour * 3600
            proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--tick", str(root),
                                   "--hour", str(hour)], env=clean_env(root / "home"), text=True,
                                  capture_output=True, timeout=180)
            require(proc.returncode == 0, proc.stderr[-1000:])
            goal = store.get_goal(gid)
            budget = store.get_budget_snapshot(gid)
            require(budget.today_committed_usd <= budget.daily_budget_usd + 1e-9, "daily limit exceeded")
            require(budget.total_committed_usd <= budget.total_budget_usd + 1e-9, "total limit exceeded")
            ticks.append(dict(hour=hour, action=proc.stdout.strip(), phase=goal["phase"],
                              wait=goal["wait_kind"], ledger=budget.total_committed_usd, calls=calls(root)))
            return goal

        wait = tick(0)
        require(wait["wait_kind"] == "daily" and wait["wake_at"] == START + 86400, ticks)
        expected = ["baseline", "writer", "stage"]
        require(calls(root) == expected, ticks)
        attempt, = store.list_attempts(gid)
        receipt = attempt["oracle_receipt"]
        require(receipt and receipt["passed"], "failed to persist paid candidate")
        slow = slow_call(root, now)
        for h in (6, 12, 18, 23):
            require(tick(h)["wait_kind"] == "daily" and calls(root) == expected, ticks)
        tick(24)
        require(calls(root) == expected + ["review"], ticks)
        after = store.get_attempt(attempt["attempt_id"])
        require(after["oracle_receipt"] == receipt and after["evidence_review"]["infra_failures"] == 1, ticks)
        now[0] += 60
        paused = store.update_goal_phase(gid, phase="paused", expected_revision=store.get_goal(gid)["revision"])
        for h in (30, 36, 42, 48):
            require(tick(h)["phase"] == "paused" and calls(root) == expected + ["review"], ticks)
        active = store.update_goal_phase(gid, phase="active", expected_revision=paused["revision"], add_max_rounds=1)
        require(active["max_rounds"] == 3, "explicit adjustment not applied")
        for cycle in (1, 2):
            if tick(48 + cycle / 60)["phase"] == "verified":
                break
        require(store.get_goal(gid)["phase"] == "verified", ticks)
        expected += ["review", "review", "final", "review"]
        for h in (54, 60, 66, 72):
            require(tick(h)["phase"] == "verified" and calls(root) == expected, ticks)
        stages = store.list_attempts(gid)
        require(len(stages) == 2 and len({a["candidate_commit"] for a in stages}) == 1, "split delivery")
        final, = [a for a in stages if a["oracle_receipt"]["scope"] == "final"]
        require(final["evidence_review"]["status"] == "approve", "missing final review")
        require(rev(root / "main", "main") == initial, "primary branch moved")
        ledger = store.get_budget_snapshot(gid)
        cap, review = rates()
        require(abs(ledger.total_used_usd - (cap + 2.5 * review)) < 1e-8 and ledger.total_reserved_usd == 0,
                "stale reservation or duplicated charge")
        return dict(simulated_hours=(now[0] - START) / 3600, recovery_cycles=cycle, ticks=ticks, slow=slow,
                    delivery_usd=ledger.total_used_usd, model_calls=0, primary_branch_unchanged=True,
                    commit=final["candidate_commit"], result_digest=final["oracle_receipt"]["result_digest"],
                    runtime=snapshot(Path(daemon.__file__).parent))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--tick", type=Path, help=argparse.SUPPRESS)
    cli.add_argument("--hour", type=float, help=argparse.SUPPRESS)
    args = cli.parse_args()
    if args.tick:
        with patch("time.time", return_value=START + args.hour * 3600):
            print(schedule(args.tick))
        return
    start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kapi-clock-") as td:
        root = Path(td).resolve()
        with patch.dict(os.environ, clean_env(root / "home"), clear=True):
            data = drill(root)
    data["actual_seconds"] = round(time.perf_counter() - start, 3)
    report = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(report)
    else:
        print(report, end="")


if __name__ == "__main__":
    main()
