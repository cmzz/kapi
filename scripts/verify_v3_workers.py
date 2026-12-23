"""Run one real bounded generation per selected worker against a throwaway Git repository.

Only the synthetic project and prompt are sent. Never persist CLI text, headers, env or raw
errors. The separate verifier process reopens the record, materializes the exact SHA and
runs a protected oracle. This proves worker integration, not host approval or daemon uptake.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kapi.v3 import daemon, oracle, router

CHECK = """import json, os, pathlib
path = pathlib.Path('labels.json')
actual = json.loads(path.read_text(encoding='utf-8'))
passed = actual == {'ready': 'Ready', 'waiting': 'Waiting'}
pathlib.Path(os.environ['KAPI_ORACLE_OUT']).write_text(json.dumps({'passed':passed}))
"""
PROMPT = """Make one actual local file change now. In labels.json keep the ready label
unchanged and add key "waiting" with value "Waiting". Use your edit tool. Modify only
labels.json. No commits, other files, commands, external actions or questions. Finish with DONE."""


def git(root: Path, *args: str) -> str:
    result = daemon._git_hermetic_worktree(list(args), root)
    if result.returncode:
        raise RuntimeError("git_failed_" + args[0])
    return result.stdout.strip()


def write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def reopen(folder: Path) -> None:
    record = json.loads((folder / "candidate.json").read_text())
    verify = folder / "verified"
    sha = record["candidate"]
    if not re.fullmatch("[0-9a-f]{40,64}", sha):
        raise ValueError("invalid SHA")
    git(folder / "repo", "worktree", "add", "--detach", str(verify), sha)
    if git(verify, "rev-parse", "HEAD") != sha or git(verify, "status", "--porcelain"):
        raise RuntimeError("not clean")
    receipt = oracle.run_oracle(
        worktree=verify, oracle_cmd="python3 check.py", protected_paths=["check.py"],
        protected_hashes={"check.py": hashlib.sha256(CHECK.encode()).hexdigest()},
        base_commit=record["base"], candidate_commit=sha, timeout_sec=25,
    )
    write(folder / "receipt.json", {
        "candidate": sha, "passed": receipt.passed, "exit_code": receipt.exit_code,
        "oracle_sha256": oracle.sha256_file(verify / "check.py"),
        "evidence_sha256": oracle.sha256_file(verify / "labels.json"),
    })


def classify(error: str) -> str:
    for text, code in (
        ("auth", "auth_required"), ("login", "login_required"), ("sign in", "login_required"),
        ("credential", "auth_required"), ("api key", "missing_api_key"), ("401", "auth_required"),
        ("403", "forbidden"), ("quota", "quota"), ("credit", "credit"), ("429", "rate_limit"),
        ("timeout", "timeout"), ("timed out", "timeout"), ("budget", "budget"),
        ("model_identity_drift", "model_identity_drift"), ("model", "model_error"),
        ("permission", "permission"), ("not found", "not_found"), ("thread", "thread_error"),
    ):
        if text in error.lower():
            return code
    return "worker_failed"


def run(profile: router.ModelProfile, folder: Path, cap: float, timeout: int) -> dict:
    info = router.check_profile_readiness(profile, budget_policy="soft")
    record = {"profile": profile.name, "fingerprint": info["fingerprint"],
              "model": info["requested_model"], "vendor": info["upstream"],
              "passed": False, "state": info["state"], "budget_policy": "soft", "limit": cap,
              "attempt": folder.name, "dispatched": False}
    if not info["ready"]:
        return {**record, "reason": info["detail"]}
    if profile.cli_bin:
        try:
            version = subprocess.run([profile.cli_bin, "--version"], stdin=subprocess.DEVNULL, timeout=8,
                                     capture_output=True, text=True, check=False)
            match = re.search(r"\b\d+\.\d+\.\d+", version.stdout)
            record["version"] = match[0] if match else "unreported"
        except (OSError, subprocess.TimeoutExpired):
            record["version"] = "unreported"
    repo = folder / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Kapi Worker Check")
    git(repo, "config", "user.email", "worker@localhost")
    (repo / "labels.json").write_text('{"ready":"Ready"}\n')
    (repo / "check.py").write_text(CHECK)
    git(repo, "add", "labels.json", "check.py")
    git(repo, "commit", "-m", "Base labels")
    base = git(repo, "rev-parse", "HEAD")
    wt = folder / "candidate"
    git(repo, "worktree", "add", "-b", "candidate", str(wt), base)
    protected = oracle.snapshot_protected_hashes(repo, ["check.py"])
    record.update(state="dispatch_intent", base=base)
    write(folder / "intent.json", record)
    result = router.dispatch_profile(profile, prompt=PROMPT, cwd=wt, timeout_sec=timeout,
                                     max_budget_usd=cap, attempt_id=folder.name, session_path=folder / "thread.json")
    record.update(dispatched=result.dispatched, uncertain=result.uncertain, exit_code=result.exit_code,
                  actual_usd=result.actual_usd, usage_source=result.usage_source, input_tokens=result.input_tokens,
                  cached_input_tokens=result.cached_input_tokens, output_tokens=result.output_tokens)
    if not result.ok:
        return {**record, "state": "blocked", "reason": classify(result.error)}
    _, tamper, transient = daemon._seal_uncommitted_worktree_candidate(
        repo, wt, "candidate", folder.name, protected_paths=["check.py"], protected_hashes=protected,
    )
    if tamper or transient:
        return {**record, "state": "rejected", "reason": "sealing_failed"}
    sha = git(wt, "rev-parse", "HEAD")
    if sha == base:
        return {**record, "state": "rejected", "reason": "no_edit"}
    if (git(repo, "rev-parse", "main") != base or
            git(wt, "diff", "--name-only", base, sha) != "labels.json" or
            not git(wt, "ls-tree", sha, "labels.json").startswith("100644 blob ")):
        return {**record, "state": "rejected", "reason": "scope_changed"}
    record.update(candidate=sha, state="candidate")
    write(folder / "candidate.json", record)
    check = subprocess.run([sys.executable, __file__, "--reopen", str(folder)], capture_output=True, timeout=45)
    if check.returncode:
        return {**record, "state": "verification_error"}
    receipt = json.loads((folder / "receipt.json").read_text())
    if receipt["candidate"] == sha and receipt["passed"] is True:
        record.update(state="verified", passed=True)
    else:
        record.update(state="rejected", reason="oracle")
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", action="append")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--reopen", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--budget-usd", type=float, default=0.5, help="per worker soft reservation")
    args = parser.parse_args()
    if args.reopen:
        reopen(args.reopen)
        return 0
    if not args.profile or not args.out or not 0 < args.budget_usd < float("inf") or args.timeout < 1:
        parser.error("pass --profile, --out and a positive finite --budget-usd and --timeout")
    if args.config and not args.config.is_file():
        parser.error("config not found")
    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    profiles = router.load_profiles(args.config)
    failed = False
    for name in dict.fromkeys(args.profile):
        folder = Path(tempfile.mkdtemp(prefix="worker-", dir=args.out.resolve()))
        try:
            profile = router.resolve_profile(name, profiles)
            record = run(profile, folder, args.budget_usd, args.timeout)
        except Exception as exc:
            record = {"profile": name, "passed": False, "state": "error", "reason": type(exc).__name__}
        write(folder / "result.json", record)
        print(json.dumps(record), flush=True)
        failed |= not record["passed"]
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
