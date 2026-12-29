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
import signal
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .. import _legacy as _legacy
from .. import engines as _engines
from . import daemon as _daemon
from . import gate as _gate
from . import readonly_review as _ro_review
from . import review_panel as _review_panel
from . import router as _router

BUILTIN_FIXERS: dict[str, tuple[str, str]] = {
    "codex": ("codex", "openai"),
    "claude": ("claude", "anthropic"),
    "agy": ("agy", "google"),
}


def _build_builtin_fixer_invocation(
    fixer_name: str,
    *,
    worktree: Path,
    packet_path: Path,
    round_index: int,
    max_rounds: int,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> tuple[list[str], str]:
    """Build verified native CLI argv + stdin prompt for built-in `--fixer codex|claude|agy`."""
    name = fixer_name.strip().lower()
    if name not in BUILTIN_FIXERS:
        raise ValueError(f"converge_invalid_builtin_fixer:{fixer_name!r}")
    default_bin, _ = BUILTIN_FIXERS[name]
    resolved = which_fn(default_bin)
    if not resolved:
        raise ValueError(f"converge_fixer_binary_missing:{default_bin}")

    prompt = (
        f"# Kapi Converge Remediation — Round {round_index}/{max_rounds}\n\n"
        f"You are operating inside an isolated Git worktree at `{worktree}`.\n"
        f"Read the structured JSON remediation packet at `{packet_path}` (also in `$KAPI_REMEDIATION_FILE`).\n\n"
        "## Rules\n"
        "1. Fix EVERY anchored `blocking_findings` item, `escalation_findings` item, and `failed_checks` failure listed in the packet.\n"
        "2. Check `impact_map` callers and sibling targets to prevent regressions or partial fixes.\n"
        "3. Do NOT weaken/skip/delete tests, add lint-ignore comments, or modify protected paths.\n"
        "4. Run relevant unit checks locally to verify your fix and leave clean edits in the worktree (do NOT push or switch branches).\n"
    )
    rem_dir = str(packet_path.parent.resolve())
    if name == "codex":
        argv = [
            resolved,
            "exec",
            "--cd",
            str(worktree),
            "--sandbox",
            "workspace-write",
            "--skip-git-repo-check",
            *_engines.codex_disable_mcp_args(allow_env_allowlist=True),
            "--add-dir",
            rem_dir,
            "-",
        ]
    elif name == "claude":
        argv = [
            resolved,
            "-p",
            "--permission-mode",
            "acceptEdits",
            "--output-format",
            "text",
            "--add-dir",
            rem_dir,
        ]
    else:  # agy
        argv = [
            resolved,
            "--mode",
            "auto",
            "--sandbox",
            "--output-format",
            "text",
            "--add-dir",
            rem_dir,
            "--print",
        ]
    return argv, prompt


def _git_out(repo: Path, args: list[str]) -> tuple[int, str, str]:
    proc = _daemon._git(["-c", "core.hooksPath=/dev/null", *args], repo)
    return int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _run_fixer_in_process_group(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int,
    stdin_text: str | None = None,
) -> tuple[int, bool]:
    """Run fixer in an isolated process group and SIGKILL the entire group on timeout."""
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    try:
        proc.communicate(input=stdin_text, timeout=max(10, int(timeout_sec)))
        return int(proc.returncode or 0), False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        return 124, True


def _load_trusted_base_profiles(repo: Path, base_sha: str) -> dict[str, _router.ModelProfile]:
    """Load router profiles strictly from trusted `base_sha` (never candidate HEAD or launch CWD!)."""
    chk = _daemon._git(
        ["-c", "core.hooksPath=/dev/null", "cat-file", "-e", f"{base_sha}:.kapi/v3-router.toml"],
        repo,
    )
    if chk.returncode == 0:
        proc = _daemon._git(
            ["-c", "core.hooksPath=/dev/null", "show", f"{base_sha}:.kapi/v3-router.toml"],
            repo,
        )
        if proc.returncode != 0:
            raise ValueError(f"trusted_base_router_unreadable:{proc.stderr.strip()[:160]}")
        with tempfile.TemporaryDirectory(prefix="kapi-conv-router-") as rtmp:
            cfg_p = Path(rtmp) / "v3-router.toml"
            cfg_p.write_text(proc.stdout, encoding="utf-8")
            return _router.load_profiles(cfg_p)
    return _router.load_profiles(_legacy.user_config_dir() / "v3-router.toml")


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
    fixer: str | None = None,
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
    focus_text: str | None = None,
    focus_file: str | Path | None = None,
    parallel_review: bool = True,
    fixer_timeout_sec: int = 600,
    gate_db_path: Path | None = None,
    keep_worktree: bool = False,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """Run a bounded verify -> fix -> re-verify convergence loop in an isolated branch/worktree."""
    t0 = time.monotonic()
    rounds_cap = max(0, min(int(max_rounds), 3))
    builtin_fixer = (fixer or "").strip().lower() or None
    if builtin_fixer is not None and builtin_fixer not in BUILTIN_FIXERS:
        raise ValueError(f"converge_invalid_builtin_fixer:{fixer!r}")
    if builtin_fixer is not None and fixer_cmd is not None:
        raise ValueError("converge_cannot_combine_fixer_and_fixer_cmd")
    if builtin_fixer is None and fixer_cmd is None and fixer_runner is None and rounds_cap > 0:
        raise ValueError("converge_requires_fixer_or_fixer_cmd")

    inferred_fixer_vendor = (
        BUILTIN_FIXERS[builtin_fixer][1]
        if builtin_fixer is not None
        else _infer_fixer_vendor(fixer_cmd, fixer_vendor)
    )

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

    # Fail fast BEFORE Round 0 using trusted `base_sha` router profiles AND full inferred author + fixer identities!
    if rounds_cap > 0 and review_engine != "off":
        try:
            goal_profiles = _load_trusted_base_profiles(repo, base_sha)
            rev_prof = _router.resolve_profile(review_engine, goal_profiles)
        except (_router.RouterError, ValueError, KeyError, OSError) as exc:
            raise ValueError(f"converge_trusted_router_profile_invalid:{exc}") from exc
        msg_rc, log_msgs, _ = _git_out(repo, ["log", "--format=%B", f"{base_sha}..{start_sha}"])
        inferred_authors = _gate._infer_author_identities(author_vendor, log_msgs if msg_rc == 0 else "")
        raw_comb: list[str] = list(inferred_authors)
        if inferred_fixer_vendor:
            raw_comb.append(inferred_fixer_vendor)
        combined_idents: list[str] = list(dict.fromkeys(raw_comb))
        # Validate primary reviewer against BOTH author AND fixer identities BEFORE Round 0!
        try:
            _ro_review._validate_verifier_policy([], rev_prof, generator_identities=combined_idents)
        except _ro_review.ReadonlyReviewError as exc:
            raise ValueError(f"converge_fixer_verifier_conflict:{exc}") from exc
        if panel_mode == "heterogeneous":
            plan_chk = _review_panel.select_panel_verifiers(
                goal_profiles,
                primary_profile=rev_prof,
                generator_identities=combined_idents,
                panel_mode="heterogeneous",
                risk_level="high",
                which_fn=which_fn,
                allow_unavailable_for_custom_runner=(review_runner is not None),
            )
            if plan_chk.get("missing_required_panel"):
                raise ValueError(
                    f"converge_panel_infeasible_after_fixer:review={review_engine},excluded={combined_idents}"
                )

    # Freeze `--focus` + `--focus-file` ONCE in memory BEFORE creating temp directories so invalid
    # focus files never leak temp dirs and no fixer can mutate external focus files across rounds!
    frozen_focus_text: str | None = focus_text
    if focus_file is not None:
        frozen_focus_text = _gate._load_focus_checklist(
            focus_text, focus_file, repo_root=repo, policy_base_sha=base_sha
        ) or None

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
            focus_text=frozen_focus_text,
            focus_file=None,
            parallel_review=parallel_review,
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
            if gres.get("infra_blocked") or str(gres.get("rejection_reason") or "").startswith("gate_review_failed:"):
                escalation_reason = str(gres.get("rejection_reason") or "gate_infra_blocked")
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
            elif builtin_fixer is not None:
                try:
                    argv, fx_prompt = _build_builtin_fixer_invocation(
                        builtin_fixer,
                        worktree=conv_wt,
                        packet_path=packet_path,
                        round_index=rnd + 1,
                        max_rounds=rounds_cap,
                        which_fn=which_fn,
                    )
                except ValueError as exc:
                    escalation_reason = str(exc)
                    break
                env = dict(os.environ)
                env["KAPI_REMEDIATION_FILE"] = str(packet_path)
                env["KAPI_CONVERGE_ROUND"] = str(rnd + 1)
                env["KAPI_CONVERGE_BASE_SHA"] = base_sha
                env["KAPI_CONVERGE_WORKTREE"] = str(conv_wt)
                env["KAPI_INTERNAL_SUBPROCESS"] = "converge-fixer"
                fx_rc, timed_out = _run_fixer_in_process_group(
                    argv,
                    cwd=conv_wt,
                    env=env,
                    timeout_sec=fixer_timeout_sec,
                    stdin_text=fx_prompt,
                )
                if timed_out:
                    escalation_reason = f"fixer_timed_out:{fixer_timeout_sec}s"
                    break
            else:
                argv = list(fixer_cmd) if isinstance(fixer_cmd, list) else shlex.split(str(fixer_cmd))
                env = dict(os.environ)
                env["KAPI_REMEDIATION_FILE"] = str(packet_path)
                env["KAPI_CONVERGE_ROUND"] = str(rnd + 1)
                env["KAPI_CONVERGE_BASE_SHA"] = base_sha
                env["KAPI_CONVERGE_WORKTREE"] = str(conv_wt)
                env["KAPI_INTERNAL_SUBPROCESS"] = "converge-fixer"
                fx_rc, timed_out = _run_fixer_in_process_group(
                    argv,
                    cwd=conv_wt,
                    env=env,
                    timeout_sec=fixer_timeout_sec,
                )
                if timed_out:
                    escalation_reason = f"fixer_timed_out:{fixer_timeout_sec}s"
                    break

            if fx_rc != 0:
                escalation_reason = f"fixer_failed:rc={fx_rc}"
                break

            # Verify fixer stayed on expected convergence branch (never switched branch or detached HEAD!)
            sym_rc, sym_branch, _ = _git_out(conv_wt, ["symbolic-ref", "--short", "HEAD"])
            if sym_rc != 0 or sym_branch != branch_name:
                escalation_reason = f"fixer_branch_drift:expected={branch_name},actual={sym_branch or 'detached'}"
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
            _, tip_sha, _ = _git_out(repo, ["rev-parse", "--verify", f"refs/heads/{branch_name}^{{commit}}"])
            anc_rc, _, _ = _git_out(conv_wt, ["merge-base", "--is-ancestor", final_sha, post_sha])
            if post_sha == final_sha:
                escalation_reason = "fixer_made_no_commit_progress"
                break
            if tip_sha != post_sha or anc_rc != 0:
                escalation_reason = "fixer_non_descendant_or_branch_mismatch"
                break
            final_sha = post_sha

        return {
            "ok": converged,
            "converged": converged,
            "fixer": builtin_fixer or ("custom_runner" if fixer_runner is not None else "custom_cmd"),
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
