"""One-shot zero-trust Fast-Track verification gate (`kapi gate`).

Lets developers and native agents work at full speed inside a hot session (zero
cold-start multi-worktree waterfall), then verify their branch in ONE shot before
merging or shipping:
1. Fails closed on a dirty working tree (no unverified uncommitted edits).
2. Resolves a trusted ancestor base commit (`--base` or merge-base with main/master,
   never silently `base == head`), checks cumulative `base..HEAD` protected-path
   integrity (using `-z` paths), router-config immutability, & AST test tampering.
3. Materializes a clean detached checkout of `HEAD`, runs full `final`-tier
   `.kapi/verify.toml` (with optional `--auto-deps` CoW dependency cache), and
   always cleans up in `finally` (zero leftover worktrees).
4. Optionally runs 1 isolated OS-readonly cross-vendor review (`--review codex|claude`)
   via `readonly_review.run_readonly_review` using profiles loaded strictly from
   trusted `base_sha`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from .. import test_tampering as _test_tampering
from . import contracts as _contracts
from . import daemon as _daemon
from . import oracle as _oracle
from . import oracle_adapter as _oracle_adapter
from . import readonly_review as _ro_review
from . import router as _router
from . import verify_recipes as _vr


def _git_out(repo: Path, args: list[str]) -> tuple[int, str, str]:
    proc = _daemon._git(["-c", "core.hooksPath=/dev/null", *args], repo)
    return int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _resolve_base_sha(repo: Path, base_ref: str | None, head_sha: str) -> str:
    if base_ref is not None:
        if not base_ref.strip() or base_ref.strip().startswith("-"):
            raise ValueError(f"gate_invalid_base_ref:{base_ref}")
        rc, sha, err = _git_out(repo, ["rev-parse", "--verify", f"{base_ref}^{{commit}}"])
        if rc != 0 or not sha:
            raise ValueError(f"gate_invalid_base_ref:{base_ref}:{err}")
        rc_anc, _, _ = _git_out(repo, ["merge-base", "--is-ancestor", sha, head_sha])
        if rc_anc != 0:
            rc_mb, mb_sha, _ = _git_out(repo, ["merge-base", sha, head_sha])
            if rc_mb != 0 or not mb_sha:
                raise ValueError(f"gate_base_no_merge_base:{base_ref}")
            return mb_sha
        return sha
    for cand in ("origin/main", "main", "origin/master", "master"):
        rc, mb_sha, _ = _git_out(repo, ["merge-base", cand, head_sha])
        if rc == 0 and mb_sha and mb_sha != head_sha:
            return mb_sha
    rc_p, parent_sha, _ = _git_out(repo, ["rev-parse", "--verify", "HEAD~1^{commit}"])
    if rc_p == 0 and parent_sha and parent_sha != head_sha:
        return parent_sha
    raise ValueError("gate_base_unresolvable: pass --base <ancestor_ref>")


def _resolve_gate_verify_config(
    worktree: Path,
    *,
    verify_config_rel: str | None,
    test_cmd: str | None,
    auto_deps: bool,
) -> _vr.VerifyConfig:
    cfg: _vr.VerifyConfig | None
    if verify_config_rel:
        cfg = _vr.load_verify_config(worktree, verify_config_rel)
    elif test_cmd:
        cfg = _oracle_adapter.resolve_config_for_adapter(
            worktree,
            test_cmd=test_cmd,
            use_shell=_vr.has_unquoted_shell_ops(test_cmd),
        )
    else:
        cfg = _vr.detect_default_verify_config(worktree)
    if cfg is None:
        raise _vr.VerifyRecipeError("gate_no_verify_config_or_detected_checks")
    if auto_deps and cfg.deps is None:
        detected_deps = _vr.detect_auto_deps(worktree)
        if detected_deps is not None:
            cfg = _vr.VerifyConfig(
                version=cfg.version,
                source_path=cfg.source_path,
                checks=cfg.checks,
                preflight_requires_bin=cfg.preflight_requires_bin,
                preflight_checks=cfg.preflight_checks,
                prepare_checks=cfg.prepare_checks,
                protected_paths=cfg.protected_paths,
                detected_stack=cfg.detected_stack,
                deps=detected_deps,
            )
    return cfg


def _extract_refactor_declaration(log_msgs: str) -> str:
    lines = [ln.strip() for ln in log_msgs.splitlines() if "Kapi-Test-Refactor:" in ln]
    return "\n".join(lines).strip()


def _infer_author_identities(author_vendor: str | None, log_msgs: str) -> list[str]:
    idents: list[str] = []
    if author_vendor and author_vendor.strip():
        idents.append(author_vendor.strip())
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        idents.append("anthropic")
    if os.environ.get("CODEX_CI") or os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SANDBOX"):
        idents.append("openai")
    if os.environ.get("ANTIGRAVITY_AGENT") or os.environ.get("AGY_SESSION_ID"):
        idents.append("google")
    if os.environ.get("KIMI_CODE"):
        idents.append("moonshot")
    for m in re.finditer(r"(?im)^Co-Authored-By:\s*(.+)$", log_msgs or ""):
        val = m.group(1).lower()
        if "claude" in val or "anthropic" in val:
            idents.append("anthropic")
        elif "codex" in val or "openai" in val or "gpt-" in val:
            idents.append("openai")
        elif "gemini" in val or "antigravity" in val:
            idents.append("google")
    return list(dict.fromkeys(idents))


def run_gate(
    repo_root: str | Path,
    *,
    base_ref: str | None = None,
    verify_config_rel: str | None = None,
    test_cmd: str | None = None,
    auto_deps: bool = False,
    review_engine: str = "off",
    author_vendor: str | None = None,
    protected_paths: list[str] | None = None,
    allow_kapi_source_edits: bool = False,
    review_runner: Callable[..., str] | None = None,
    review_effort: str = "auto",
    deep_review: bool = False,
    auto_changed_tests: bool = True,
) -> dict[str, Any]:
    """Execute one-shot zero-trust verification on committed HEAD of ``repo_root``."""
    t0 = time.monotonic()
    raw_repo = Path(repo_root).resolve()
    if review_engine not in ("off", "codex", "claude"):
        raise ValueError(f"gate_invalid_review_engine:{review_engine!r}")
    if deep_review and review_engine == "off":
        raise ValueError("gate_deep_review_requires_review_engine: pass --review codex or --review claude")

    rc_top, top_out, top_err = _git_out(raw_repo, ["rev-parse", "--show-toplevel"])
    if rc_top != 0 or not top_out:
        return {"ok": False, "passed": False, "rejection_reason": f"gate_not_a_git_repo:{top_err}"}
    repo = Path(top_out).resolve()

    if allow_kapi_source_edits:
        try:
            _contracts.assert_external_kapi_install(repo)
        except ValueError as exc:
            return {"ok": False, "passed": False, "rejection_reason": str(exc), "duration_ms": int((time.monotonic() - t0) * 1000)}

    # 1. Fail-closed on dirty working tree
    rc_st, dirty_out, dirty_err = _git_out(repo, ["status", "--porcelain"])
    if rc_st != 0:
        return {"ok": False, "passed": False, "rejection_reason": f"git_status_failed:{dirty_err}"}
    if dirty_out:
        return {
            "ok": False,
            "passed": False,
            "rejection_reason": "dirty_worktree_forbidden",
            "dirty_files": [ln for ln in dirty_out.splitlines() if ln.strip()][:20],
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    rc_h, head_sha, err_h = _git_out(repo, ["rev-parse", "--verify", "HEAD^{commit}"])
    if rc_h != 0 or not head_sha:
        return {"ok": False, "passed": False, "rejection_reason": f"gate_invalid_head:{err_h}"}
    try:
        base_sha = _resolve_base_sha(repo, base_ref, head_sha)
    except ValueError as exc:
        return {"ok": False, "passed": False, "rejection_reason": str(exc)}
    if base_sha == head_sha:
        return {
            "ok": False,
            "passed": False,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "rejection_reason": "gate_base_equals_head_forbidden",
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    ok_df, changed_files = _oracle._git_changed_files(repo, base_sha, head_sha)
    if not ok_df:
        return {"ok": False, "passed": False, "rejection_reason": f"gate_git_diff_unreadable:{changed_files}"}

    msg_rc, log_msgs, _ = _git_out(repo, ["log", "--format=%B", f"{base_sha}..{head_sha}"])
    log_text = log_msgs if msg_rc == 0 else ""
    gen_idents = _infer_author_identities(author_vendor, log_text) or None

    with tempfile.TemporaryDirectory(prefix="kapi-gate-") as tmpdir:
        tmp = Path(tmpdir)
        verify_wt = tmp / "checkout"
        art_dir = tmp / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        add_rc, _, add_err = _git_out(repo, ["worktree", "add", "--detach", str(verify_wt), head_sha])
        if add_rc != 0:
            _git_out(repo, ["worktree", "prune"])
            return {"ok": False, "passed": False, "rejection_reason": f"gate_checkout_failed:{add_err}"}
        try:
            # Resolve trusted verify config, verifier profiles & protected hashes STRICTLY from base_sha!
            base_wt = tmp / "base_ref"
            base_cfg: _vr.VerifyConfig | None = None
            ver_prof: _router.ModelProfile | None = None
            prot_hashes: dict[str, str] = {}
            explicit_prot = list(protected_paths or [])
            all_prot: list[str] = list(explicit_prot)
            existing_prot: list[str] = []
            absent_prot: list[str] = []
            b_rc, _, b_err = _git_out(repo, ["worktree", "add", "--detach", str(base_wt), base_sha])
            if b_rc != 0:
                _git_out(repo, ["worktree", "prune"])
                return {
                    "ok": False,
                    "passed": False,
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                    "rejection_reason": f"gate_base_checkout_failed:{b_err}",
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }
            try:
                if review_engine != "off":
                    try:
                        ver_prof = _router.resolve_profile(review_engine, _router.load_goal_profiles(base_wt))
                        _ro_review._validate_verifier_policy([], ver_prof, generator_identities=gen_idents)
                    except (_ro_review.ReadonlyReviewError, ValueError, KeyError) as exc:
                        return {
                            "ok": False,
                            "passed": False,
                            "base_sha": base_sha,
                            "head_sha": head_sha,
                            "rejection_reason": str(exc),
                            "duration_ms": int((time.monotonic() - t0) * 1000),
                        }

                for ep in explicit_prot:
                    target_ep = base_wt / ep
                    if target_ep.is_symlink() or not target_ep.exists():
                        return {
                            "ok": False,
                            "passed": False,
                            "base_sha": base_sha,
                            "head_sha": head_sha,
                            "rejection_reason": f"gate_protected_path_invalid:{ep}",
                            "duration_ms": int((time.monotonic() - t0) * 1000),
                        }

                # Strictly resolve verify config from trusted base_sha (never fall back to candidate HEAD recipes!)
                try:
                    base_cfg = _resolve_gate_verify_config(
                        base_wt, verify_config_rel=verify_config_rel, test_cmd=test_cmd, auto_deps=auto_deps
                    )
                except (_vr.VerifyRecipeError, FileNotFoundError) as exc:
                    return {
                        "ok": False,
                        "passed": False,
                        "infra_blocked": True,
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "rejection_reason": f"infra_blocked:gate_base_missing_verify_config:{exc}",
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                    }

                for p in base_cfg.protected_paths:
                    if p not in all_prot:
                        all_prot.append(p)
                if ".kapi/v3-router.toml" not in all_prot:
                    all_prot.append(".kapi/v3-router.toml")

                for p in all_prot:
                    tp = base_wt / p
                    if tp.is_symlink():
                        return {
                            "ok": False,
                            "passed": False,
                            "base_sha": base_sha,
                            "head_sha": head_sha,
                            "rejection_reason": f"protected_file_symlink_forbidden:{p}",
                            "duration_ms": int((time.monotonic() - t0) * 1000),
                        }
                    if tp.exists():
                        existing_prot.append(p)
                    else:
                        absent_prot.append(p)
                if existing_prot:
                    prot_hashes = _oracle.snapshot_protected_hashes(base_wt, existing_prot)
            finally:
                _git_out(repo, ["worktree", "remove", "--force", str(base_wt)])

            cfg = base_cfg

            # Verify protected hashes, absent-path immutability, router-config immutability & kernel self-edit boundary
            tamper_violations = _oracle.verify_protected_hashes(
                verify_wt,
                prot_hashes,
                protected_paths=existing_prot,
                changed_files=changed_files,
                allow_kapi_source_edits=allow_kapi_source_edits,
            )
            for ap in absent_prot:
                if (verify_wt / ap).exists() or (verify_wt / ap).is_symlink():
                    tamper_violations.append(f"protected_file_added:{ap}")
            if any(cf.replace("\\", "/").removeprefix("./").casefold() == ".kapi/v3-router.toml" for cf in changed_files):
                if "protected_file_modified:.kapi/v3-router.toml" not in tamper_violations:
                    tamper_violations.append("protected_router_config_tampered:.kapi/v3-router.toml")

            # AST test-tampering check across base_sha..head_sha (zero auto-exemption for Kapi-Test-Refactor!)
            test_tamper: list[dict[str, Any]] = []
            test_adjudication: dict[str, Any] | None = None
            try:
                raw_tt = _test_tampering.detect_candidates(verify_wt, base_sha, head_sha)
            except _test_tampering.RangeUnreadableError as exc:
                return {
                    "ok": False,
                    "passed": False,
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                    "rejection_reason": f"test_tampering_range_unreadable:{exc}",
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }
            test_tamper = [dict(x) if isinstance(x, dict) else {"detail": str(x)} for x in raw_tt]
            if test_tamper and ver_prof is not None:
                decl = _extract_refactor_declaration(log_text)
                if decl:
                    try:
                        adj = _ro_review.run_readonly_review(
                            title="Test Refactor Semantic Equivalence Adjudication",
                            objective=(
                                "Adjudicate whether test changes preserve or strengthen coverage without weakening.\n"
                                f"Declaration:\n{decl[:1000]}\nCandidates:\n{json.dumps(test_tamper, ensure_ascii=False)}"
                            ),
                            candidates=[
                                _ro_review.RepoCandidate(
                                    repo_key=repo.name,
                                    repo_root=repo,
                                    base_sha=base_sha,
                                    candidate_sha=head_sha,
                                )
                            ],
                            verifier_profile=ver_prof,
                            generator_identities=gen_idents,
                            timeout_sec=180,
                            review_runner=review_runner,
                            empirical=False,
                        )
                        test_adjudication = adj.to_dict()
                        if adj.verdict == "approve" and not adj.blocking and not adj.escalation_findings:
                            test_tamper = []
                    except _ro_review.ReadonlyReviewError as exc:
                        test_adjudication = {"verdict": "reject", "error": str(exc)}

            if tamper_violations or test_tamper:
                reason = "protected_path_tampered" if tamper_violations else "test_tampering_detected"
                return {
                    "ok": False,
                    "passed": False,
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                    "changed_files_count": len(changed_files),
                    "rejection_reason": reason,
                    "tamper_violations": tamper_violations,
                    "test_tampering_candidates": test_tamper,
                    **({"test_adjudication": test_adjudication} if test_adjudication else {}),
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }

            # Surpass #1: Changed-Test Coverage Guard — detect newly added/modified test files
            # omitted from narrowed `.kapi/verify.toml` commands and auto-execute Python pytest files
            # inside the SAME clean detached checkout so PRs cannot sneak past narrow verify configs!
            from . import review_plan as _review_plan

            risk_level, high_risk_files = _review_plan.classify_diff_risk(changed_files)
            cfg_cmd_strings: list[str] = []
            cfg_cmd_cwds: list[str] = []
            pytest_prefix_argv: tuple[str, ...] | None = None
            pytest_cwd: str = "."
            for chk in cfg.checks:
                cmd_s = " ".join(chk.argv) if chk.argv else (chk.shell_cmd or "")
                chk_cwd = str(getattr(chk, "cwd", ".") or ".")
                if cmd_s:
                    cfg_cmd_strings.append(cmd_s)
                    cfg_cmd_cwds.append(chk_cwd)
                if pytest_prefix_argv is None and cmd_s:
                    try:
                        toks = list(chk.argv) if chk.argv else shlex.split(cmd_s)
                    except ValueError:
                        toks = []
                    if "pytest" in toks:
                        p_idx = toks.index("pytest")
                        start_idx = 0
                        for op_i in range(p_idx - 1, -1, -1):
                            if toks[op_i] in ("&&", "||", ";", "|"):
                                start_idx = op_i + 1
                                break
                        cand_prefix = toks[start_idx : p_idx + 1]
                        if cand_prefix and not any(t in ("cd", "export", "env") or "=" in t for t in cand_prefix[:-1]):
                            pytest_prefix_argv = tuple([*cand_prefix, "-q"])
                            pytest_cwd = chk_cwd

            uncovered_changed_tests = _review_plan.detect_uncovered_changed_tests(
                changed_files, cfg_cmd_strings, command_cwds=cfg_cmd_cwds
            )
            auto_ran_changed_tests: list[str] = []
            if auto_changed_tests and uncovered_changed_tests and pytest_prefix_argv is not None:
                norm_cwd = _review_plan.normalize_finding_path(pytest_cwd) if pytest_cwd not in (".", "./", "") else ""
                py_uncovered_repo: list[str] = []
                py_uncovered_rel: list[str] = []
                for tf in uncovered_changed_tests:
                    if not tf.endswith(".py") or not (verify_wt / tf).is_file():
                        continue
                    if norm_cwd:
                        if tf.startswith(norm_cwd + "/"):
                            py_uncovered_repo.append(tf)
                            py_uncovered_rel.append(tf[len(norm_cwd) + 1 :])
                    else:
                        py_uncovered_repo.append(tf)
                        py_uncovered_rel.append(tf)
                if py_uncovered_rel:
                    auto_chk = _vr.VerifyCheck(
                        name="auto-changed-tests",
                        argv=(*pytest_prefix_argv, *py_uncovered_rel),
                        cwd=pytest_cwd,
                        required=True,
                        tier="final",
                        timeout_sec=300,
                    )
                    cfg = _vr.VerifyConfig(
                        version=cfg.version,
                        source_path=cfg.source_path,
                        checks=(*cfg.checks, auto_chk),
                        preflight_requires_bin=cfg.preflight_requires_bin,
                        preflight_checks=cfg.preflight_checks,
                        prepare_checks=cfg.prepare_checks,
                        protected_paths=cfg.protected_paths,
                        detected_stack=cfg.detected_stack,
                        deps=cfg.deps,
                    )
                    auto_ran_changed_tests = list(py_uncovered_repo)
                    uncovered_changed_tests = [tf for tf in uncovered_changed_tests if tf not in set(py_uncovered_repo)]

            # Execute full final-tier verification recipes on clean checkout
            oracle_res = _vr.run_verify_recipes(cfg, verify_wt, art_dir, scope="final")
            post_tamper = _oracle.verify_protected_hashes(
                verify_wt,
                prot_hashes,
                protected_paths=existing_prot,
                changed_files=changed_files,
                allow_kapi_source_edits=allow_kapi_source_edits,
            )
            for ap in absent_prot:
                if (verify_wt / ap).exists() or (verify_wt / ap).is_symlink():
                    post_tamper.append(f"protected_file_added:{ap}")
            if post_tamper:
                return {
                    "ok": False,
                    "passed": False,
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                    "rejection_reason": "post_run_protected_tampered",
                    "tamper_violations": post_tamper,
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }

            passed = bool(oracle_res.get("passed")) and not bool(oracle_res.get("infra_blocked"))
            rej_reason = oracle_res.get("rejection_reason")
            review_out: dict[str, Any] | None = None

            # Optional independent OS-readonly cross-vendor review on clean detached checkout
            if passed and ver_prof is not None:
                oracle_note = f"final-tier checks passed ({len(oracle_res.get('checks') or [])} checks)"
                if auto_ran_changed_tests:
                    oracle_note += f"; auto-executed {len(auto_ran_changed_tests)} changed test file(s): {', '.join(auto_ran_changed_tests[:6])}"
                if uncovered_changed_tests:
                    oracle_note += f"; WARNING: uncovered changed test file(s) NOT run by Oracle: {', '.join(uncovered_changed_tests[:6])}"
                try:
                    rr = _ro_review.run_readonly_review(
                        title=f"Pre-Merge Zero-Trust Gate ({repo.name})",
                        objective=(
                            f"Independent read-only audit of {base_sha[:10]}..{head_sha[:10]} "
                            f"({len(changed_files)} changed file(s)). Report ONLY anchored P0/P1 blocking defects."
                        ),
                        candidates=[
                            _ro_review.RepoCandidate(
                                repo_key=repo.name,
                                repo_root=repo,
                                base_sha=base_sha,
                                candidate_sha=head_sha,
                                oracle_summary=oracle_note,
                            )
                        ],
                        verifier_profile=ver_prof,
                        generator_identities=gen_idents,
                        timeout_sec=300,
                        review_runner=review_runner,
                        reasoning_effort=review_effort,
                        deep_review=deep_review,
                    )
                    review_out = rr.to_dict()
                    if rr.verdict != "approve":
                        passed = False
                        rej_reason = rr.rejection_reason or "readonly_review_blocking_findings"
                except _ro_review.ReadonlyReviewError as exc:
                    passed = False
                    rej_reason = f"gate_review_failed:{exc}"
                    review_out = {"verdict": "reject", "engine": review_engine, "error": str(exc)}

            checks_summary = []
            for row in oracle_res.get("checks") or []:
                ev_path = art_dir / str(row.get("evidence") or "")
                excerpt = ""
                if not row.get("passed") and ev_path.is_file():
                    excerpt = ev_path.read_text(encoding="utf-8", errors="replace")[-1600:]
                checks_summary.append({
                    "id": row["id"],
                    "passed": bool(row["passed"]),
                    "required": bool(row.get("required", True)),
                    "exit_code": int(row.get("exit_code", 0)),
                    "duration_ms": int(row.get("duration_ms", 0)),
                    **({"failure_tail": excerpt} if excerpt else {}),
                })

            result: dict[str, Any] = {
                "ok": passed,
                "passed": passed,
                "infra_blocked": bool(oracle_res.get("infra_blocked")),
                "base_sha": base_sha,
                "head_sha": head_sha,
                "changed_files_count": len(changed_files),
                "risk_level": risk_level,
                "high_risk_files": high_risk_files,
                "auto_ran_changed_tests": auto_ran_changed_tests,
                "uncovered_changed_tests": uncovered_changed_tests,
                "rejection_reason": rej_reason if not passed else None,
                "oracle_duration_ms": int(oracle_res.get("duration_ms") or 0),
                "checks": checks_summary,
                "deps": oracle_res.get("deps"),
                "review": review_out,
                **({"test_adjudication": test_adjudication} if test_adjudication else {}),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
            result["gate_digest"] = hashlib.sha256(
                json.dumps(
                    {k: result[k] for k in ("passed", "base_sha", "head_sha", "checks", "review")},
                    sort_keys=True,
                    ensure_ascii=True,
                ).encode("utf-8")
            ).hexdigest()[:24]
            return result
        finally:
            _git_out(repo, ["worktree", "remove", "--force", str(verify_wt)])
            _git_out(repo, ["worktree", "prune"])
