"""Explicit Bounded Convergence Loop (`convergence.py` -> `kapi converge`).

Preserves strict separation of concerns:
- `kapi gate` stays 100% read-only and side-effect-free on your repo.
- `kapi converge --max-rounds 2` explicitly runs a bounded verify -> fix -> re-verify
  loop inside an ISOLATED candidate branch/worktree (never mutates your current branch
  directly and NEVER auto-merges).
- Every remediation round delivers a structured `KAPI_REMEDIATION_FILE` JSON packet
  containing anchored E1-E3 blocking findings, `impact_map` callers/siblings, and
  failing Oracle check tails, and re-proves the new candidate commit via `gate.run_gate`.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from . import daemon as _daemon
from . import gate as _gate


def _git_out(repo: Path, args: list[str]) -> tuple[int, str, str]:
    proc = _daemon._git(["-c", "core.hooksPath=/dev/null", *args], repo)
    return int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _infer_fixer_vendor(fixer_cmd: str | list[str] | None, fixer_vendor: str | None) -> str | None:
    if fixer_vendor and fixer_vendor.strip():
        return fixer_vendor.strip()
    if not fixer_cmd:
        return None
    raw = " ".join(str(x) for x in fixer_cmd) if isinstance(fixer_cmd, list) else str(fixer_cmd)
    low = raw.lower()
    for token, vendor in (
        ("codex", "openai"),
        ("claude", "anthropic"),
        ("agy", "google"),
        ("gemini", "google"),
        ("antigravity", "google"),
        ("kimi", "moonshot"),
        ("mcode", "minimax"),
    ):
        if token in low:
            return vendor
    return None


def run_convergence(
    repo_root: str | Path,
    *,
    fixer_cmd: str | list[str] | None = None,
    fixer_runner: Callable[..., int] | None = None,
    fixer_vendor: str | None = None,
    max_rounds: int = 2,
    base_ref: str | None = None,
    verify_config_rel: str | None = None,
    test_cmd: str | None = None,
    auto_deps: bool = False,
    review_engine: str = "off",
    panel_mode: str = "off",
    author_vendor: str | None = None,
    protected_paths: list[str] | None = None,
    allow_kapi_source_edits: bool = False,
    review_runner: Callable[..., str] | None = None,
    review_effort: str = "auto",
    deep_review: bool = False,
    empirical: bool = False,
    intent_text: str | None = None,
    intent_file: str | Path | None = None,
    spec_change: str | None = None,
    fixer_timeout_sec: int = 600,
    gate_db_path: Path | None = None,
    keep_worktree: bool = False,
) -> dict[str, Any]:
    """Run a bounded verify -> fix -> re-verify convergence loop in an isolated branch/worktree."""
    t0 = time.monotonic()
    rounds_cap = max(0, min(int(max_rounds), 3))
    if fixer_cmd is None and fixer_runner is None and rounds_cap > 0:
        raise ValueError("converge_requires_fixer_cmd_or_runner")

    raw_repo = Path(repo_root).resolve()
    rc_top, top_out, top_err = _git_out(raw_repo, ["rev-parse", "--show-toplevel"])
    if rc_top != 0 or not top_out:
        return {"ok": False, "converged": False, "reason": f"converge_not_a_git_repo:{top_err}"}
    repo = Path(top_out).resolve()

    rc_st, dirty_out, _ = _git_out(repo, ["status", "--porcelain"])
    if rc_st != 0 or dirty_out:
        return {
            "ok": False,
            "converged": False,
            "reason": "dirty_worktree_forbidden",
            "dirty_files": [ln for ln in (dirty_out or "").splitlines() if ln.strip()][:20],
        }

    rc_h, start_sha, err_h = _git_out(repo, ["rev-parse", "--verify", "HEAD^{commit}"])
    if rc_h != 0 or not start_sha:
        return {"ok": False, "converged": False, "reason": f"converge_invalid_head:{err_h}"}

    try:
        base_sha = _gate._resolve_base_sha(repo, base_ref, start_sha)
    except ValueError as exc:
        return {"ok": False, "converged": False, "reason": str(exc)}

    branch_name = f"kapi/converge-{uuid.uuid4().hex[:8]}"
    tmp_parent = Path(tempfile.mkdtemp(prefix="kapi-converge-"))
    conv_wt = tmp_parent / "worktree"
    remediation_dir = tmp_parent / "remediation"
    worktree_created = False

    rounds_trace: list[dict[str, Any]] = []
    converged = False
    final_gate: dict[str, Any] = {}
    final_sha = start_sha
    escalation_reason: str | None = None

    inferred_fixer_vendor = _infer_fixer_vendor(fixer_cmd, fixer_vendor)
    extra_idents: list[str] = [inferred_fixer_vendor] if inferred_fixer_vendor else []

    def _run_one_gate(after_fixer: bool = False) -> dict[str, Any]:
        return _gate.run_gate(
            conv_wt,
            base_ref=base_sha,
            verify_config_rel=verify_config_rel,
            test_cmd=test_cmd,
            auto_deps=auto_deps,
            review_engine=review_engine,
            panel_mode=panel_mode,
            author_vendor=author_vendor,
            extra_author_identities=extra_idents if after_fixer else None,
            protected_paths=protected_paths,
            allow_kapi_source_edits=allow_kapi_source_edits,
            review_runner=review_runner,
            review_effort=review_effort,
            deep_review=deep_review,
            empirical=empirical,
            intent_text=intent_text,
            intent_file=intent_file,
            spec_change=spec_change,
            gate_db_path=gate_db_path,
            session_repo_root=repo,
        )

    try:
        remediation_dir.mkdir(parents=True, exist_ok=True)
        add_rc, _, add_err = _git_out(repo, ["worktree", "add", "-b", branch_name, str(conv_wt), start_sha])
        if add_rc != 0:
            return {"ok": False, "converged": False, "reason": f"converge_worktree_failed:{add_err}"}
        worktree_created = True
        for rnd in range(rounds_cap + 1):
            _, cur_sha, _ = _git_out(conv_wt, ["rev-parse", "--verify", "HEAD^{commit}"])
            final_sha = cur_sha or final_sha
            gres = _run_one_gate(after_fixer=(rnd > 0))
            final_gate = gres
            rev_raw = gres.get("review")
            rev: dict[str, Any] = rev_raw if isinstance(rev_raw, dict) else {}
            rounds_trace.append(
                {
                    "round": rnd,
                    "head_sha": final_sha,
                    "passed": bool(gres.get("passed")),
                    "rejection_reason": gres.get("rejection_reason"),
                    "blocking_count": len(rev.get("blocking") or []),
                    "gate_digest": gres.get("gate_digest"),
                }
            )
            if gres.get("passed"):
                converged = True
                break
            if rnd >= rounds_cap:
                escalation_reason = "max_convergence_rounds_reached"
                break

            # Build structured remediation packet in temp file (never heredoc!)
            packet = {
                "round": rnd + 1,
                "max_rounds": rounds_cap,
                "base_sha": base_sha,
                "rejected_sha": final_sha,
                "rejection_reason": gres.get("rejection_reason"),
                "blocking_findings": list(rev.get("blocking") or []),
                "escalation_findings": list(rev.get("escalation_findings") or []),
                "failed_checks": [c for c in (gres.get("checks") or []) if not c.get("passed")],
                "impact_map": gres.get("impact_map") or {},
                "coverage_receipt": gres.get("coverage_receipt") or {},
            }
            packet_path = remediation_dir / f"round-{rnd + 1}.json"
            packet_path.write_text(json.dumps(packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            if fixer_runner is not None:
                fx_rc = int(fixer_runner(worktree=conv_wt, remediation_file=packet_path, packet=packet, round_index=rnd + 1))
            else:
                argv = list(fixer_cmd) if isinstance(fixer_cmd, list) else shlex.split(str(fixer_cmd))
                env = dict(os.environ)
                env["KAPI_REMEDIATION_FILE"] = str(packet_path)
                env["KAPI_CONVERGE_ROUND"] = str(rnd + 1)
                env["KAPI_CONVERGE_BASE_SHA"] = base_sha
                env["KAPI_CONVERGE_WORKTREE"] = str(conv_wt)
                proc = subprocess.run(
                    argv,
                    cwd=str(conv_wt),
                    env=env,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=max(10, int(fixer_timeout_sec)),
                    check=False,
                )
                fx_rc = int(proc.returncode)

            if fx_rc != 0:
                escalation_reason = f"fixer_failed:rc={fx_rc}"
                break

            # If fixer edited files without committing, stage safely (never raw git add -A) & commit on isolated branch
            _, wt_dirty, _ = _git_out(conv_wt, ["status", "--porcelain"])
            if wt_dirty:
                _git_out(conv_wt, ["add", "-u"])
                ls_rc, ls_out, _ = _git_out(conv_wt, ["ls-files", "--others", "--exclude-standard", "-z"])
                if ls_rc == 0 and ls_out:
                    safe_new = [
                        rel
                        for rel in ls_out.split("\0")
                        if rel
                        and not rel.startswith(".kapi/")
                        and not Path(rel).name.startswith(".env")
                        and not rel.endswith((".pem", ".key"))
                    ]
                    if safe_new:
                        _git_out(conv_wt, ["add", "--", *safe_new])
                c_rc, _, c_err = _git_out(
                    conv_wt,
                    [
                        "-c",
                        "user.name=Kapi Converge",
                        "-c",
                        "user.email=converge@kapi.local",
                        "-c",
                        "commit.gpgsign=false",
                        "commit",
                        "-m",
                        f"kapi converge: remediation round {rnd + 1}",
                    ],
                )
                if c_rc != 0:
                    escalation_reason = f"converge_commit_failed:{c_err}"
                    break

            _, post_sha, _ = _git_out(conv_wt, ["rev-parse", "--verify", "HEAD^{commit}"])
            if post_sha == final_sha:
                escalation_reason = "fixer_made_no_commit_progress"
                break
            final_sha = post_sha

        return {
            "ok": converged,
            "converged": converged,
            "base_sha": base_sha,
            "start_sha": start_sha,
            "final_sha": final_sha,
            "branch": branch_name,
            "rounds_used": max(0, len(rounds_trace) - 1),
            "max_rounds": rounds_cap,
            "escalation_reason": None if converged else escalation_reason,
            "rounds": rounds_trace,
            "final_gate": final_gate,
            "worktree": str(conv_wt) if keep_worktree else None,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }
    finally:
        if not keep_worktree:
            if worktree_created or conv_wt.exists():
                _git_out(repo, ["worktree", "remove", "--force", str(conv_wt)])
                _git_out(repo, ["worktree", "prune"])
            if not converged:
                _git_out(repo, ["branch", "-D", branch_name])
            shutil.rmtree(tmp_parent, ignore_errors=True)
