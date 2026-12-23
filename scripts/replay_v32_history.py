"""Offline historical patch replay.

Run from a full clone. No model or network is used. A frozen patch replaces
generation in every arm. Only the pre-existing historical tests judge behavior.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

REPO = Path(__file__).resolve().parents[1]
BASELINE31 = "6b19ddd8610b9f4864de52e8ddb915147279e2393649f0459a1a500d560ce00a"
# Change, category, first implementation, last included repair, capability,
# unique scenario title prefix, held-out node in the historical repair tree.
CASES = [
    ("parallel-dag-scheduling", "performance", "0740234", "828a2bf", "plan-dag-analysis",
     "两个不重叠", "plan_dag::test_dag_two_non_overlapping_same_layer"),
    ("spec-report-per-change", "feature", "27dd0d5", "27dd0d5", "spec-report",
     "一次过的 change", "spec_report::test_one_shot_true_when_blocking_zero_no_fix"),
    ("implement-phase-duration", "fix", "ada37ab", "ada37ab", "phase-duration",
     "二次 exit", "phase_duration::test_second_exit_preserves_duration"),
    ("aggregate-blocking-categories", "feature", "e968dc2", "e968dc2", "blocking-category-aggregation",
     "by-phase", "blocking_category_agg::test_aggregate_by_phase_blocking_categories"),
    ("spec-attribution-telemetry", "feature", "b572a6c", "51258ad", "spec-attribution",
     "混合归因", "review::test_parse_review_mixed_spec_attribution_counted"),
    ("doctor-shared-context-check", "feature", "fbdc95e", "fbdc95e", "doctor-shared-context-check",
     "文件缺失", "doctor::test_shared_context_missing_is_warn"),
    ("run-lessons-feedforward", "feature", "0efe9a9", "76832be", "run-lessons-extraction",
     "重复调用", "lessons::test_idempotent_repeat_call"),
    ("archive-verify-effect", "fix", "a7a1116", "799781e", "archive-error-contract",
     "归档命令退出码", "pipeline::test_archive_effect_happened_false_when_change_dir_still_present"),
    ("review-routing-backend-aware", "refactor", "4b426d7", "26f32d9", "review-routing-guard",
     "显式 override", "verify::test_resolver_override_wins"),
    ("worktree-owner-liveness", "fix", "e2a0f06", "91b1e82", "worktree-owner-liveness",
     "pid 存活但心跳过期", "owner::test_owner_alive_live_pid_stale_heartbeat_is_dead"),
    ("change-wall-clock-budget", "performance", "ec9cf5b", "a4e254b", "wall-clock-budget-gate",
     "自主运行档超限", "auto_decide_budget::test_budget_exhausted_does_not_consume_retry_counter"),
    ("cages-observation-surface-fix", "fix", "356a4b2", "4caad8a", "cage-retention-policy",
     "计数与 phase.exit", "telemetry_cages::test_summary_missing_and_commit_not_found_counted_from_phase_exit"),
]


def require(condition, reason):
    if not condition:
        raise RuntimeError(str(reason))


def git(root, *args, data=None):
    return subprocess.run(["git", "-C", root, "-c", "core.hooksPath=/dev/null", *args],
                          input=data, capture_output=True, check=True, timeout=60).stdout


def rev(root, expr):
    return git(root, "rev-parse", "--verify", expr).decode().strip()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def snapshot(path):
    files = {f.name: sha(f.read_bytes()) for f in sorted(path.glob("*.py"))}
    require("daemon.py" in files and "store.py" in files, f"Missing v3 snapshot under {path}")
    return sha(json.dumps(files, sort_keys=True).encode())


def clean_env(home):
    home.mkdir(exist_ok=True)
    return {
        "PATH": os.environ["PATH"], "HOME": str(home), "LANG": "en_US.UTF-8",
        "TMPDIR": tempfile.gettempdir(),
        "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Replay", "GIT_COMMITTER_NAME": "Replay",
        "GIT_AUTHOR_EMAIL": "replay@example.invalid", "GIT_COMMITTER_EMAIL": "replay@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONUTF8": "1",
    }


# This version is committed to each disposable project before the worker is
# admitted. The test file and assertion mapping stay outside all worktrees.
JUDGE = '''import json, os, sys
from pathlib import Path

hold = Path(os.environ["KAPI_HOLDOUT_DIR"])
scope = os.environ.get("KAPI_ORACLE_SCOPE", "audit")
out = Path(os.environ["KAPI_ORACLE_OUT"])
mapping = json.loads((hold / "nodes.json").read_text())
if scope == "describe":
    out.write_text(json.dumps({"version": 2, "scenario_ids": list(mapping)}))
    raise SystemExit()
root = (Path.cwd() / "app/src").resolve()
sys.path.insert(0, str(root))
import kapi, pytest
if not Path(kapi.__file__).resolve().is_relative_to(root):
    raise RuntimeError("not using historical package")
selected = json.loads(Path(os.environ["KAPI_ORACLE_INPUT"]).read_text())["scenario_ids"] if scope != "audit" else []
node, = mapping.values()
code = int(pytest.main(["-p", "no:cacheprovider", "-q", str(hold / node)]))
checks = []
for key in selected:
    if mapping[key] != node:
        raise RuntimeError("unexpected mapping")
    artifact = out.parent / "check.txt"
    artifact.write_text(f"{node} pytest_exit={code}")
    checks.append({"id":key, "passed": code == 0, "evidence":artifact.name})
out.write_text(json.dumps({"version":2, "passed":code == 0, "checks":checks, "pytest":code}))
'''


def prepare(folder, case):
    from kapi.v3 import contracts

    change, kind, first, last, capability, prefix, test = case
    before, target = rev(REPO, first + "^"), rev(REPO, last)
    product_tree = rev(REPO, target + ":src/kapi")
    repo = folder / "seed"
    repo.mkdir()
    # Historical product under app/ keeps it separate from the runtime's own
    # protected src/kapi. Never write to the checkout used to launch the study.
    bundle = git(REPO, "archive", before, "--", "src/kapi")
    with tarfile.open(fileobj=io.BytesIO(bundle)) as f:
        require(all(m.isdir() or m.isfile() for m in f), "non-regular product files")
        f.extractall(repo / "app", filter="data")
    patch = git(REPO, "diff", "--binary", "--no-renames", before, target, "--", "src/kapi")
    require(patch, f"empty patch {change}")
    (folder / "history.patch").write_bytes(patch)
    # Use the proposal known at implementation time, not the later archive.
    # Four changes first included their specs in the implementation commit.
    delta = f"openspec/changes/{change}/specs/{capability}/spec.md"
    spec_ref = before if git(REPO, "ls-tree", before, "--", delta) else rev(REPO, first)
    spec = git(REPO, "show", f"{spec_ref}:{delta}").decode()
    match, = re.finditer(r"^#### Scenario:\s*" + re.escape(prefix) + r".*?$", spec, re.M)
    heading = re.findall(r"^### Requirement: .+$", spec[:match.start()], re.M)[-1]
    context = spec[:match.start()].rsplit(heading, 1)[-1].split("#### Scenario:")[0].strip()
    case_body = re.split(r"(?m)^#{2,4} ", spec[match.end():], 1)[0].strip()
    # Explicit single-scenario projection. Do not count a whole change as accepted.
    dest = repo / "openspec/changes" / change / "specs" / capability / "spec.md"
    dest.parent.mkdir(parents=True)
    dest.write_text(f"## ADDED Requirements\n{heading}\n{context}\n{match.group()}\n{case_body}\n")
    row, = contracts._read_spec(repo, change)[1]
    hold = folder / "holdout"
    hold.mkdir()
    module, fn = test.split("::")
    file = f"test_{module}.py"
    hidden = git(REPO, "show", f"{target}:tests/{file}")
    (hold / file).write_bytes(hidden)
    (hold / "conftest.py").write_bytes(git(REPO, "show", f"{target}:tests/conftest.py"))
    (hold / "nodes.json").write_text(json.dumps({row["id"]: f"{file}::{fn}"}))
    (repo / "judge.py").write_text(JUDGE)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Replay seed")
    meta = dict(change=change, kind=kind, before=before, target=target, tree=product_tree,
                seed=rev(repo, "HEAD"), test=test, test_sha256=sha(hidden), scenario=row["id"],
                patch_sha256=sha(patch), spec_sha256=sha(dest.read_bytes()), spec_path=delta, spec_ref=spec_ref)
    (folder / "meta.json").write_text(json.dumps(meta))
    return meta


def audit(folder, repo):
    dest = folder / "audit.json"
    dest.unlink(missing_ok=True)
    env = clean_env(folder / "audit-home")
    env.update(KAPI_HOLDOUT_DIR=str(folder / "holdout"), KAPI_ORACLE_OUT=str(dest))
    proc = subprocess.run([sys.executable, "judge.py"], cwd=repo, env=env, capture_output=True,
                          timeout=60, text=True, check=True)
    verdict = json.loads(dest.read_text())
    if verdict["passed"] and verdict["pytest"] == 0:
        return "pass"
    if verdict["pytest"] == 1 and re.search(r"\b1 failed\b", proc.stdout):
        return "assertion_or_missing_api"
    if re.search(r"(?:ModuleNotFoundError|ImportError): .*kapi", proc.stdout):
        return "missing_api"
    raise RuntimeError(f"invalid test setup (pytest {verdict['pytest']}): {proc.stdout[-700:]}")


def apply_patch(folder, repo):
    git(repo, "apply", "--whitespace=nowarn", "--directory=app", "-", data=(folder / "history.patch").read_bytes())
    git(repo, "add", "app")
    git(repo, "commit", "-qm", "Frozen product patch")


def run_arm(folder, arm, baseline, current):
    import kapi
    expected = baseline if arm == "31" else current
    kapi.__path__.insert(0, str(expected.parent))
    from kapi.v3 import daemon, oracle, router
    from kapi.v3.store import KapiStore

    runtime = Path(daemon.__file__).resolve().parent
    require(runtime == expected.resolve(), f"wrong runtime {runtime}")
    meta = json.loads((folder / "meta.json").read_text())
    repo = folder / arm
    git(folder, "clone", "--quiet", "--no-local", str(folder / "seed"), str(repo))
    started = time.perf_counter()
    calls, actions = [], []
    accounting = None
    def produce(workspace):
        if not calls:
            apply_patch(folder, workspace)
            calls.append("patch")
        else:
            require(rev(workspace, "HEAD:app/src/kapi") == meta["tree"], "second step on wrong product")
            calls.append("no_change")

    if arm == "direct":
        produce(repo)
        produce(repo)
        verified = audit(folder, repo) == "pass"
        phase = "host_check_passed" if verified else "host_check_failed"
        commit = rev(repo, "HEAD")
    else:
        params = dict(oracle_cmd=f"{shlex.quote(sys.executable)} judge.py", protected_paths=["judge.py"],
                      holdout_dir=folder / "holdout")
        if arm != "31":
            from kapi.v3 import contracts
            c = contracts.compile_contract(repo, meta["change"], write_scopes=["app"], **params)
            require(c["scenario_ids"] == [meta["scenario"]], "scenario mapping changed")
            params["contract"] = c
        st = KapiStore(folder / f"{arm}.db")
        goal = st.create_goal(title=meta["change"], objective=meta["scenario"], repo_root=repo,
                              protected_hashes=oracle.snapshot_protected_hashes(repo, ["judge.py"]),
                              total_budget_usd=10, daily_budget_usd=10, max_rounds=2, **params)
        gid = goal["goal_id"]
        deps = []
        for i, title in enumerate(["Apply product change", "Ensure the requested behavior is present"]):
            extra = {} if arm == "31" else dict(task_key=str(i), scenario_ids=(
                [] if i == 1 and arm == "32-unbound" else [meta["scenario"]]))
            step = st.add_task(gid, subject=title, description=meta["scenario"], depends_on=deps,
                               max_retries=1, **extra)
            deps.append(step["task_id"])
        if arm != "31":
            st.start(gid, st.plan_digest(gid), "launch")

        def writer(profile, prompt, cwd, max_budget_usd=None, **kwargs):
            produce(Path(cwd))
            return router.ExecutionResult(True, "replayed", 0, profile.name, profile.model, actual_usd=0.0)

        for _ in range(3 if arm == "32" else 2):
            tick = daemon.run_tick(st, gid, dispatch_fn=writer, worktree_base=folder / "trees", replan_fn=None)
            actions.append([tick["action"], tick.get("error") or tick.get("rejection_reason")])
            if st.get_goal(gid)["phase"] == "verified":
                break
        phase = st.get_goal(gid)["phase"]
        verified = phase == "verified"
        commit = rev(repo, goal["goal_branch"])
        accounting = st.get_budget_snapshot(gid).total_committed_usd
    elapsed = round(time.perf_counter() - started, 3)
    tree = rev(repo, commit + ":app/src/kapi")
    git(repo, "checkout", "-q", "--detach", commit)
    passed = audit(folder, repo) == "pass"
    return dict(seconds=elapsed, actions=actions, calls=calls, phase=phase, verified=verified, commit=commit,
                tree_matches=tree == meta["tree"], passed=int(passed), ledger_usd=accounting,
                runtime=snapshot(runtime))


def replay(case, options):
    with tempfile.TemporaryDirectory(prefix="kapi-history-") as td:
        root = Path(td).resolve()
        env = clean_env(root / "home")
        # Child processes isolate both imports and the synthetic Git identity.
        def child(arm):
            args = [sys.executable, str(Path(__file__).resolve()), "--child", arm, "--root", str(root),
                    "--case", case[0], "--current", str(options.current)]
            if options.baseline:
                args += ["--baseline", str(options.baseline)]
            proc = subprocess.run(args, cwd=root, env=env, text=True, capture_output=True, timeout=180)
            require(proc.returncode == 0, f"{case[0]} {arm}: {proc.stderr[-1200:]}")
            return json.loads(proc.stdout)

        meta = child("prepare")
        negative = audit(root, root / "seed")
        require(negative != "pass", f"weak control {case[0]}")
        arms = ["direct"] if options.calibrate else ["direct", "31", "32-unbound", "32"]
        results = {arm: child(arm) for arm in arms}
        for name, row in results.items():
            require(row["tree_matches"] and row["passed"] == 1 and row["calls"] == ["patch", "no_change"],
                    f"{case[0]} {name} product mismatch {row}")
            require(row["verified"] == (name in ("direct", "32")), f"{case[0]} {name} unexpected outcome {row}")
            if name in ("31", "32-unbound"):
                require("no_code_commit_produced" in str(row["actions"]), f"unexpected reason {row}")
        return {**meta, "negative": negative, "arms": results}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--baseline", type=Path, help="Path to the frozen 3.1 v3/ directory")
    cli.add_argument("--case", action="append", choices=[row[0] for row in CASES])
    cli.add_argument("--jobs", type=int, default=1)
    cli.add_argument("--calibrate", action="store_true", help="Only run pre-patch and direct checks")
    cli.add_argument("--output", type=Path)
    cli.add_argument("--current", type=Path, help=argparse.SUPPRESS)
    cli.add_argument("--child", help=argparse.SUPPRESS)
    cli.add_argument("--root", type=Path, help=argparse.SUPPRESS)
    options = cli.parse_args()
    if options.baseline:
        options.baseline = options.baseline.resolve()
    cases = [row for row in CASES if not options.case or row[0] in options.case]
    if options.child:
        if options.child == "prepare":
            data = prepare(options.root, cases[0])
        else:
            data = run_arm(options.root, options.child, options.baseline, options.current)
        print(json.dumps(data))
        return
    if not options.calibrate and not options.baseline:
        cli.error("--baseline is required for comparisons. Use --calibrate to validate historical controls.")
    if not options.calibrate:
        require(snapshot(options.baseline) == BASELINE31, "not the recorded 3.1 source snapshot")
    start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kapi-frozen-") as td:
        # Keep all 3.2 arms on one immutable copy during a parallel implementation.
        source = REPO / "src/kapi/v3"
        current = Path(td).resolve() / "v3"
        shutil.copytree(source, current, ignore=shutil.ignore_patterns("__pycache__"))
        require(snapshot(current) == snapshot(source), "runtime changed during snapshot")
        options.current = current
        with ThreadPoolExecutor(max_workers=options.jobs) as pool:
            runs = list(pool.map(lambda case: replay(case, options), cases))
        require(all(arm["runtime"] == snapshot(current) for row in runs
                    for name, arm in row["arms"].items() if name != "31"), "mixed runtime versions")
    import pytest
    payload = dict(python=platform.python_version(), pytest=pytest.__version__,
                   git=git(REPO, "--version").decode().strip(), cases=runs, model_calls=0,
                   runtime_seconds=round(time.perf_counter() - start, 3))
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if options.output:
        options.output.write_text(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    sys.path.insert(0, str(REPO / "src"))
    main()
