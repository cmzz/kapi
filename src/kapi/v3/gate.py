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

import ast
import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace as _dc_replace
from pathlib import Path
from typing import Any, Callable

from .. import check_tampering as _check_tampering
from .. import ratchet as _ratchet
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
        if _vr.is_ratchet_only_verify_config(cfg):
            baseline = _vr._detect_baseline_without_verify_toml(worktree)
            if baseline is not None:
                cfg = _vr.compose_verify_configs(baseline, cfg)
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
            cfg = _dc_replace(cfg, deps=detected_deps)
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
    if any(
        os.environ.get(k)
        for k in (
            "ANTIGRAVITY_CONVERSATION_ID",
            "ANTIGRAVITY_SESSION_ID",
            "ANTIGRAVITY_AGENT",
            "AGY_CONVERSATION_ID",
            "AGY_SESSION_ID",
        )
    ):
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


def _create_ephemeral_preflight_commit(repo: Path, head_sha: str, tmp_dir: Path) -> str:
    """Create a non-mutating ephemeral Git commit object capturing tracked + untracked edits.

    Uses an isolated temporary `GIT_INDEX_FILE` inside `tmp_dir`, so the repository's real
    `.git/index`, working tree, stash list, and branch refs are NEVER modified.
    """
    tmp_index = tmp_dir / "preflight.index"
    env = dict(os.environ)
    env["GIT_INDEX_FILE"] = str(tmp_index)

    def _run(args: list[str], stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
            check=False,
        )

    p_rt = _run(["read-tree", head_sha])
    if p_rt.returncode != 0:
        raise ValueError(f"preflight_read_tree_failed:{p_rt.stderr.strip()[:200]}")
    p_au = _run(["add", "-u"])
    if p_au.returncode != 0:
        raise ValueError(f"preflight_index_add_failed:{p_au.stderr.strip()[:200]}")
    p_ls = _run(["ls-files", "--others", "--exclude-standard", "-z"])
    if p_ls.returncode == 0 and p_ls.stdout:
        safe_untracked = [
            rel
            for rel in p_ls.stdout.split("\0")
            if rel
            and not rel.startswith(".kapi/")
            and not Path(rel).name.startswith(".env")
            and not rel.endswith((".pem", ".key"))
        ]
        if safe_untracked:
            p_add = _run(["add", "--", *safe_untracked])
            if p_add.returncode != 0:
                raise ValueError(f"preflight_index_add_untracked_failed:{p_add.stderr.strip()[:200]}")
    p_wt = _run(["write-tree"])
    if p_wt.returncode != 0 or not p_wt.stdout.strip():
        raise ValueError(f"preflight_write_tree_failed:{p_wt.stderr.strip()[:200]}")
    tree_sha = p_wt.stdout.strip()
    p_ct = _run(
        [
            "-c",
            "user.name=Kapi Preflight",
            "-c",
            "user.email=preflight@kapi.local",
            "-c",
            "commit.gpgsign=false",
            "commit-tree",
            tree_sha,
            "-p",
            head_sha,
        ],
        stdin_text="kapi preflight ephemeral snapshot (advisory only, merge_eligible=false)\n",
    )
    if p_ct.returncode != 0 or not p_ct.stdout.strip():
        raise ValueError(f"preflight_commit_tree_failed:{p_ct.stderr.strip()[:200]}")
    return p_ct.stdout.strip()


def _has_collectible_python_tests(path: Path) -> bool:
    """Return True if a Python file defines pytest-collectible tests (`def test_*`, `class Test*`, or `unittest.TestCase` subclass)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return True  # fail-safe: let pytest surface syntax errors in test files!
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            return True
        if isinstance(node, ast.ClassDef):
            if node.name.startswith("Test"):
                return True
            for base in node.bases:
                bname = base.attr if isinstance(base, ast.Attribute) else (base.id if isinstance(base, ast.Name) else "")
                if bname in ("TestCase", "IsolatedAsyncioTestCase"):
                    return True
    return False


def _load_focus_checklist(
    focus_text: str | None,
    focus_file: str | Path | None,
    *,
    repo_root: Path | None = None,
    policy_base_sha: str | None = None,
) -> str:
    from . import review_policy as _review_policy

    parts: list[str] = []
    if focus_text and focus_text.strip():
        parts.append(_oracle._redact(focus_text.strip()))
    if focus_file is not None:
        if repo_root is not None and policy_base_sha:
            info = _review_policy.resolve_focus_file_trusted(repo_root, policy_base_sha, focus_file)
            body = str(info.get("text") or "").strip()
            if body:
                parts.append(body)
        else:
            p = Path(focus_file).expanduser()
            if not p.is_file():
                raise FileNotFoundError(f"gate_focus_file_not_found:{p}")
            body = p.read_text(encoding="utf-8", errors="replace").strip()
            if body:
                parts.append(_oracle._redact(body))
    return "\n\n".join(parts)[:8000]


def run_gate(
    repo_root: str | Path,
    *,
    base_ref: str | None = None,
    verify_config_rel: str | None = None,
    test_cmd: str | None = None,
    auto_deps: bool = False,
    review_engine: str = "off",
    review_model: str | None = None,
    panel_mode: str = "off",
    author_vendor: str | None = None,
    extra_author_identities: list[str] | None = None,
    protected_paths: list[str] | None = None,
    allow_kapi_source_edits: bool = False,
    review_runner: Callable[..., str] | None = None,
    review_effort: str = "auto",
    deep_review: bool = False,
    auto_changed_tests: bool = True,
    intent_text: str | None = None,
    intent_file: str | Path | None = None,
    spec_change: str | None = None,
    focus_text: str | None = None,
    focus_file: str | Path | None = None,
    empirical: bool = False,
    preflight: bool = False,
    review_only: bool = False,
    parallel_review: bool = True,
    secret_scan: bool = True,
    mutate_mode: str = "off",
    mutant_budget: int = 12,
    gate_db_path: Path | None = None,
    record_session: bool = True,
    session_repo_root: Path | None = None,
    allow_unreviewed: bool = False,
) -> dict[str, Any]:
    """Execute one-shot zero-trust verification on committed HEAD (or ephemeral --preflight snapshot)."""
    t0 = time.monotonic()
    raw_repo = Path(repo_root).resolve()
    eff_review_engine = str(review_engine or "off").strip()
    if not eff_review_engine:
        raise ValueError(f"gate_invalid_review_engine:{review_engine!r}")
    if panel_mode not in ("off", "auto", "heterogeneous"):
        raise ValueError(f"gate_invalid_panel_mode:{panel_mode!r}")
    if mutate_mode not in ("off", "sampled", "full"):
        raise ValueError(f"gate_invalid_mutate_mode:{mutate_mode!r}")
    if deep_review and eff_review_engine == "off":
        raise ValueError("gate_deep_review_requires_review_engine: pass --review <profile>")
    if panel_mode != "off" and eff_review_engine == "off":
        raise ValueError("gate_panel_requires_review_engine: pass --review <profile>")
    if review_only and eff_review_engine == "off":
        raise ValueError("gate_review_only_requires_review_engine: pass --review <profile>")
    focus_checklist = _load_focus_checklist(focus_text, None)

    is_advisory_mode = bool(preflight or review_only)

    def _early_fail(payload: dict[str, Any]) -> dict[str, Any]:
        out = {
            "ok": False,
            "passed": False,
            "preflight": bool(preflight),
            "review_only": bool(review_only),
            "merge_eligible": False,
            **({"advisory_only": True} if is_advisory_mode else {}),
            **payload,
        }
        out.setdefault("duration_ms", int((time.monotonic() - t0) * 1000))
        return out

    rc_top, top_out, top_err = _git_out(raw_repo, ["rev-parse", "--show-toplevel"])
    if rc_top != 0 or not top_out:
        return _early_fail({"rejection_reason": f"gate_not_a_git_repo:{top_err}"})
    repo = Path(top_out).resolve()

    if allow_kapi_source_edits:
        try:
            _contracts.assert_external_kapi_install(repo)
        except ValueError as exc:
            return _early_fail({"rejection_reason": str(exc)})

    # 1. Fail-closed on dirty working tree (unless explicit non-mutating --preflight advisory)
    rc_st, dirty_out, dirty_err = _git_out(repo, ["status", "--porcelain"])
    if rc_st != 0:
        return _early_fail({"rejection_reason": f"git_status_failed:{dirty_err}"})
    if dirty_out and not preflight:
        return _early_fail(
            {
                "rejection_reason": "dirty_worktree_forbidden",
                "dirty_files": [ln for ln in dirty_out.splitlines() if ln.strip()][:20],
            }
        )

    rc_h, committed_head_sha, err_h = _git_out(repo, ["rev-parse", "--verify", "HEAD^{commit}"])
    if rc_h != 0 or not committed_head_sha:
        return _early_fail({"rejection_reason": f"gate_invalid_head:{err_h}"})

    with tempfile.TemporaryDirectory(prefix="kapi-gate-") as tmpdir:
        tmp = Path(tmpdir)
        head_sha = committed_head_sha
        if preflight and dirty_out:
            try:
                head_sha = _create_ephemeral_preflight_commit(repo, committed_head_sha, tmp)
            except ValueError as exc:
                return {
                    "ok": False,
                    "passed": False,
                    "merge_eligible": False,
                    "preflight": True,
                    "advisory_only": True,
                    "rejection_reason": str(exc),
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }

        try:
            base_sha = _resolve_base_sha(repo, base_ref, committed_head_sha)
        except ValueError as exc:
            # P0-4: Only fall back to committed_head_sha when --base was NOT explicitly supplied
            if preflight and base_ref is None and head_sha != committed_head_sha:
                base_sha = committed_head_sha
            else:
                return {"ok": False, "passed": False, "merge_eligible": False, "preflight": bool(preflight), "rejection_reason": str(exc)}
        if base_sha == head_sha:
            return {
                "ok": False,
                "passed": False,
                "merge_eligible": False,
                "preflight": bool(preflight),
                "base_sha": base_sha,
                "head_sha": head_sha,
                "rejection_reason": "gate_base_equals_head_forbidden",
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }

        ok_df, changed_files = _oracle._git_changed_files(repo, base_sha, head_sha)
        if not ok_df:
            return {"ok": False, "passed": False, "merge_eligible": False, "preflight": bool(preflight), "rejection_reason": f"gate_git_diff_unreadable:{changed_files}"}

        # Resolve `--focus-file` AFTER base_sha so repo-internal focus files are strictly read from trusted base_sha!
        if focus_file is not None:
            focus_checklist = _load_focus_checklist(
                focus_text, focus_file, repo_root=repo, policy_base_sha=base_sha
            )

        msg_rc, log_msgs, _ = _git_out(repo, ["log", "--format=%B", f"{base_sha}..{head_sha}"])
        log_text = log_msgs if msg_rc == 0 else ""
        raw_idents = _infer_author_identities(author_vendor, log_text)
        for ei in extra_author_identities or ():
            if str(ei or "").strip() and str(ei).strip() not in raw_idents:
                raw_idents.append(str(ei).strip())
        gen_idents = raw_idents or None

        verify_wt = tmp / "checkout"
        art_dir = tmp / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        add_rc, _, add_err = _git_out(repo, ["worktree", "add", "--detach", str(verify_wt), head_sha])
        if add_rc != 0:
            _git_out(repo, ["worktree", "prune"])
            return {"ok": False, "passed": False, "merge_eligible": False, "preflight": bool(preflight), "rejection_reason": f"gate_checkout_failed:{add_err}"}
        try:
            # Resolve trusted verify config, verifier profiles, ratchet checks & protected hashes STRICTLY from base_sha!
            base_wt = tmp / "base_ref"
            base_cfg: _vr.VerifyConfig | None = None
            base_profiles: dict[str, _router.ModelProfile] = {}
            ver_prof: _router.ModelProfile | None = None
            ratchet_checks_extra: list[_vr.VerifyCheck] = []
            ratchet_checks_run: list[str] = []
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
                    "merge_eligible": False,
                    "preflight": bool(preflight),
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                    "rejection_reason": f"gate_base_checkout_failed:{b_err}",
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }
            try:
                if eff_review_engine != "off":
                    try:
                        base_profiles = _router.load_goal_profiles(base_wt)
                        ver_prof = _router.resolve_profile(eff_review_engine, base_profiles)
                        if review_model:
                            ver_prof = _router.with_model_override(ver_prof, review_model)
                        if not _ro_review.supports_readonly_review(ver_prof):
                            raise ValueError(f"gate_invalid_review_engine:{eff_review_engine!r}")
                        _ro_review._validate_verifier_policy([], ver_prof, generator_identities=gen_idents)
                    except (_router.RouterError, _ro_review.ReadonlyReviewError, ValueError, KeyError) as exc:
                        return {
                            "ok": False,
                            "passed": False,
                            "merge_eligible": False,
                            "preflight": bool(preflight),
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
                            "merge_eligible": False,
                            "preflight": bool(preflight),
                            "base_sha": base_sha,
                            "head_sha": head_sha,
                            "rejection_reason": f"gate_protected_path_invalid:{ep}",
                            "duration_ms": int((time.monotonic() - t0) * 1000),
                        }

                # Strictly resolve verify config from trusted base_sha (optional ONLY in --review-only advisory mode!)
                try:
                    base_cfg = _resolve_gate_verify_config(
                        base_wt, verify_config_rel=verify_config_rel, test_cmd=test_cmd, auto_deps=auto_deps
                    )
                except (_vr.VerifyRecipeError, FileNotFoundError) as exc:
                    if review_only:
                        base_cfg = None
                    else:
                        return {
                            "ok": False,
                            "passed": False,
                            "merge_eligible": False,
                            "preflight": bool(preflight),
                            "review_only": False,
                            "infra_blocked": True,
                            "base_sha": base_sha,
                            "head_sha": head_sha,
                            "rejection_reason": f"infra_blocked:gate_base_missing_verify_config:{exc}",
                            "duration_ms": int((time.monotonic() - t0) * 1000),
                        }

                # Pillar 4: Always include active `.kapi/checks/manifest.toml` ratchet checks from trusted base_sha
                # P0-4: Fail CLOSED if manifest.toml exists in base_wt and fails to parse!
                manifest_path_base = base_wt / _ratchet.MANIFEST_REL
                if manifest_path_base.is_file():
                    try:
                        manifest = _ratchet.load_manifest(base_wt)
                    except Exception as exc:
                        return {
                            "ok": False,
                            "passed": False,
                            "merge_eligible": False,
                            "preflight": bool(preflight),
                            "review_only": bool(review_only),
                            "base_sha": base_sha,
                            "head_sha": head_sha,
                            "rejection_reason": f"gate_base_manifest_invalid:{exc}",
                            "duration_ms": int((time.monotonic() - t0) * 1000),
                        }
                    base_cfg_checks = list(base_cfg.checks) if base_cfg is not None else []
                    existing_check_names = {c.name for c in base_cfg_checks}
                    existing_required_argvs = {
                        tuple(c.argv)
                        for c in base_cfg_checks
                        if c.argv and bool(getattr(c, "required", True)) and str(getattr(c, "cwd", ".") or ".") in (".", "./")
                    }
                    has_active_ast_grep = False
                    for rchk in manifest.get("checks") or []:
                        if rchk.get("status", "active") != "active":
                            continue
                        rid = str(rchk.get("id") or "").strip()
                        rcmd = tuple(str(x) for x in (rchk.get("command") or ()) if str(x))
                        if not rid or not rcmd:
                            return _early_fail(
                                {
                                    "infra_blocked": True,
                                    "base_sha": base_sha,
                                    "head_sha": head_sha,
                                    "rejection_reason": f"gate_base_manifest_invalid:active_check_missing_id_or_command:{rid or '?'}",
                                }
                            )
                        if str(rchk.get("engine") or "").strip().lower() == "ast-grep":
                            has_active_ast_grep = True
                        rname = f"ratchet-{rid}"
                        ratchet_checks_run.append(rid)
                        for rf in rchk.get("files") or ():
                            if rf not in all_prot:
                                all_prot.append(str(rf))
                        if _ratchet.MANIFEST_REL not in all_prot:
                            all_prot.append(_ratchet.MANIFEST_REL)
                        if not review_only and rcmd not in existing_required_argvs:
                            eff_rname = rname if rname not in existing_check_names else f"manifest-{rname}"
                            b_ms = int(rchk.get("budget_ms") or 5000)
                            ratchet_checks_extra.append(
                                _vr.VerifyCheck(
                                    name=eff_rname,
                                    argv=rcmd,
                                    cwd=".",
                                    required=True,
                                    tier="final",
                                    timeout_sec=max(30, (b_ms // 1000) * 5 + 30),
                                )
                            )
                    if has_active_ast_grep and (base_wt / _ratchet.SGCONFIG_REL).is_file():
                        if _ratchet.SGCONFIG_REL not in all_prot:
                            all_prot.append(_ratchet.SGCONFIG_REL)

                # P0-4: Load authoritative --spec intent STRICTLY from trusted base_wt (never candidate HEAD!)
                from . import intent as _intent_mod

                try:
                    intent_brief = _intent_mod.load_intent_brief(
                        intent_text=intent_text,
                        intent_file=intent_file,
                        spec_change=spec_change,
                        repo_root=base_wt,
                        commit_log=log_text,
                    )
                except (ValueError, FileNotFoundError) as exc:
                    return {
                        "ok": False,
                        "passed": False,
                        "merge_eligible": False,
                        "preflight": bool(preflight),
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "rejection_reason": f"gate_invalid_intent:{exc}",
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                    }

                from . import review_policy as _review_policy

                try:
                    _base_rf = _review_policy.load_base_review_focus(repo, base_sha)
                except _review_policy.ReviewPolicyError as exc:
                    return {
                        "ok": False,
                        "passed": False,
                        "merge_eligible": False,
                        "preflight": bool(preflight),
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "rejection_reason": f"gate_invalid_review_focus:{exc}",
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                    }

                for p in (base_cfg.protected_paths if base_cfg is not None else ()):
                    if p not in all_prot:
                        all_prot.append(p)
                if ".kapi/v3-router.toml" not in all_prot:
                    all_prot.append(".kapi/v3-router.toml")
                if _review_policy.REVIEW_FOCUS_REL not in all_prot:
                    all_prot.append(_review_policy.REVIEW_FOCUS_REL)

                for p in all_prot:
                    tp = base_wt / p
                    if tp.is_symlink():
                        return {
                            "ok": False,
                            "passed": False,
                            "merge_eligible": False,
                            "preflight": bool(preflight),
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
            if cfg is not None and ratchet_checks_extra:
                cfg = _dc_replace(cfg, checks=(*cfg.checks, *ratchet_checks_extra))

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
            if any(cf.replace("\\", "/").removeprefix("./").casefold() == ".kapi/review-focus.md" for cf in changed_files):
                if "protected_file_modified:.kapi/review-focus.md" not in tamper_violations and "protected_file_added:.kapi/review-focus.md" not in tamper_violations:
                    tamper_violations.append("protected_review_focus_tampered:.kapi/review-focus.md")

            # AST test-tampering check across base_sha..head_sha (zero auto-exemption for Kapi-Test-Refactor!)
            test_tamper: list[dict[str, Any]] = []
            test_adjudication: dict[str, Any] | None = None
            try:
                raw_tt = _test_tampering.detect_candidates(verify_wt, base_sha, head_sha)
            except _test_tampering.RangeUnreadableError as exc:
                return _early_fail(
                    {
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "rejection_reason": f"test_tampering_range_unreadable:{exc}",
                    }
                )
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
                        if (
                            adj.verdict == "approve"
                            and adj.raw_verdict == "approve"
                            and not adj.blocking
                            and not adj.escalation_findings
                            and not adj.mutated_repos
                        ):
                            test_tamper = []
                    except _ro_review.ReadonlyReviewError as exc:
                        test_adjudication = {"verdict": "reject", "error": str(exc)}

            # Wire Check-Tampering Gate v2 (noqa / eslint-disable / manifest.toml / verify.toml weakening)
            check_tamper: list[dict[str, Any]] = []
            try:
                check_tamper = _check_tampering.detect_weakening(repo, base_sha, head_sha)
            except _check_tampering.CheckTamperingError as exc:
                check_tamper = [{"signal": "check_tampering_unreadable", "path": ".", "detail": str(exc)}]

            if tamper_violations or test_tamper or check_tamper:
                reason = (
                    "protected_path_tampered"
                    if tamper_violations
                    else ("check_tampering_detected" if check_tamper else "test_tampering_detected")
                )
                return _early_fail(
                    {
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "changed_files_count": len(changed_files),
                        "rejection_reason": reason,
                        "tamper_violations": tamper_violations,
                        "test_tampering_candidates": test_tamper,
                        "check_tampering_findings": check_tamper,
                        **({"test_adjudication": test_adjudication} if test_adjudication else {}),
                    }
                )

            # Surpass #1: Multi-Language Changed-Test Coverage Guard + Truthful Coverage Receipt
            from . import impact_map as _impact_map_mod
            from . import review_plan as _review_plan
            from . import scanner_evidence as _scanner_ev

            risk_level, high_risk_files = _review_plan.classify_diff_risk(changed_files)
            # Fast-path optimization: only build the impact map when review is enabled!
            if ver_prof is not None:
                impact = _impact_map_mod.build_impact_map(repo, base_sha, head_sha, changed_files=changed_files)
            else:
                impact = {
                    "changed_files_count": len(changed_files),
                    "changed_symbols": [],
                    "direct_callers": [],
                    "caller_files": [],
                    "sibling_implementations": [],
                    "fail_open_hazards": [],
                    "analysis_gaps": ["skipped_review_off"],
                }

            # Diff-scoped deterministic secret gate (always-on by default, strictly redacted!)
            # + optional base-configured SARIF/JSON scanners.
            diff_added_lines = _scanner_ev.extract_added_diff_lines(repo, base_sha, head_sha)
            secret_scan_res: dict[str, Any] = (
                _scanner_ev.run_diff_secret_scan(repo, base_sha, head_sha, diff_lines=diff_added_lines)
                if secret_scan
                else {"tool": "secret-gate", "engine": "disabled", "status": "skipped", "passed": True, "findings": [], "duration_ms": 0}
            )
            declared_scanners = tuple(getattr(cfg, "scanners", ()) or ()) if cfg is not None else ()
            configured_scanner_res: dict[str, Any] = (
                _scanner_ev.run_configured_scanners(
                    verify_wt,
                    base_sha,
                    head_sha,
                    declared_scanners,
                    changed_files=changed_files,
                    diff_lines=diff_added_lines,
                )
                if declared_scanners
                else {"passed": True, "infra_blocked": False, "rejection_reason": None, "scanners": [], "findings": [], "blocking_findings": [], "duration_ms": 0}
            )
            all_scanner_findings: list[dict[str, Any]] = [
                *(secret_scan_res.get("findings") or []),
                *(configured_scanner_res.get("findings") or []),
            ]
            if not secret_scan_res.get("passed", True):
                return _early_fail(
                    {
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "changed_files_count": len(changed_files),
                        "risk_level": risk_level,
                        "rejection_reason": "secret_leak_detected",
                        "secret_scan": secret_scan_res,
                        "scanner_evidence": configured_scanner_res,
                    }
                )
            if not configured_scanner_res.get("passed", True):
                return _early_fail(
                    {
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "changed_files_count": len(changed_files),
                        "risk_level": risk_level,
                        "infra_blocked": bool(configured_scanner_res.get("infra_blocked")),
                        "rejection_reason": configured_scanner_res.get("rejection_reason") or "scanner_blocking_findings",
                        "secret_scan": secret_scan_res,
                        "scanner_evidence": configured_scanner_res,
                    }
                )
            cfg_cmd_strings: list[str] = []
            cfg_cmd_cwds: list[str] = []
            pytest_prefix_argv: tuple[str, ...] | None = None
            pytest_cwd: str = "."
            js_runner_prefix: tuple[str, ...] | None = None
            js_runner_cwd: str = "."
            go_runner_prefix: tuple[str, ...] | None = None
            go_runner_cwd: str = "."
            for chk in (cfg.checks if cfg is not None else ()):
                cmd_s = " ".join(chk.argv) if chk.argv else (chk.shell_cmd or "")
                chk_cwd = str(getattr(chk, "cwd", ".") or ".")
                if cmd_s:
                    cfg_cmd_strings.append(cmd_s)
                    cfg_cmd_cwds.append(chk_cwd)
                if cmd_s:
                    try:
                        toks = list(chk.argv) if chk.argv else shlex.split(cmd_s)
                    except ValueError:
                        toks = []
                    for runner_name, target_var in (("pytest", "py"), ("vitest", "js"), ("jest", "js")):
                        if runner_name in toks:
                            p_idx = toks.index(runner_name)
                            start_idx = 0
                            for op_i in range(p_idx - 1, -1, -1):
                                if toks[op_i] in ("&&", "||", ";", "|"):
                                    start_idx = op_i + 1
                                    break
                            cand_prefix = toks[start_idx : p_idx + 1]
                            try:
                                _cand_env, cand_cmd = _vr.split_leading_env_argv(cand_prefix)
                            except _vr.VerifyRecipeError:
                                cand_cmd = ()
                            if cand_cmd and not any(t in ("cd", "export", "env") or "=" in t for t in cand_cmd[:-1]):
                                if target_var == "py" and pytest_prefix_argv is None:
                                    pytest_prefix_argv = tuple([*cand_prefix, "-q"])
                                    pytest_cwd = chk_cwd
                                elif target_var == "js" and js_runner_prefix is None:
                                    extra = ["run"] if runner_name == "vitest" else []
                                    js_runner_prefix = tuple([*cand_prefix, *extra])
                                    js_runner_cwd = chk_cwd
                    if go_runner_prefix is None and "go" in toks:
                        g_idx = toks.index("go")
                        if g_idx + 1 < len(toks) and toks[g_idx + 1] == "test":
                            go_runner_prefix = ("go", "test")
                            go_runner_cwd = chk_cwd

            cov_gaps = _review_plan.detect_test_coverage_gaps(
                changed_files, cfg_cmd_strings, command_cwds=cfg_cmd_cwds
            )
            # Filter out non-test production Python modules whose filename starts with `test_` (e.g. `src/kapi/test_tampering.py`)
            # while keeping genuine colocated tests (`src/pkg/parser_test.py`) AND `unittest.TestCase` subclasses!
            uncovered_changed_tests = [
                tf
                for tf in cov_gaps["uncovered_changed_tests"]
                if not (
                    tf.endswith(".py")
                    and (verify_wt / tf).is_file()
                    and not _has_collectible_python_tests(verify_wt / tf)
                )
            ]
            missing_runner_families = dict(cov_gaps["missing_runner_families"])
            full_suite_families = list(cov_gaps["full_suite_families"])
            planned_auto_tests_by_recipe: dict[str, list[str]] = {}
            planned_auto_changed_tests: list[str] = []
            extra_checks: list[_vr.VerifyCheck] = []

            if not review_only and auto_changed_tests and uncovered_changed_tests:
                # Auto-run uncovered Python pytest files (verify file actually contains pytest test defs so we never hit exit 5!)
                if pytest_prefix_argv is not None:
                    norm_cwd = _review_plan.normalize_finding_path(pytest_cwd) if pytest_cwd not in (".", "./", "") else ""
                    py_repo: list[str] = []
                    py_rel: list[str] = []
                    for tf in uncovered_changed_tests:
                        tpath = verify_wt / tf
                        if not tf.endswith(".py") or not tpath.is_file() or not _has_collectible_python_tests(tpath):
                            continue
                        if norm_cwd:
                            if tf.startswith(norm_cwd + "/"):
                                py_repo.append(tf)
                                py_rel.append(tf[len(norm_cwd) + 1 :])
                        else:
                            py_repo.append(tf)
                            py_rel.append(tf)
                    if py_rel:
                        extra_checks.append(
                            _vr.VerifyCheck(
                                name="auto-changed-tests",
                                argv=(*pytest_prefix_argv, *py_rel),
                                cwd=pytest_cwd,
                                required=True,
                                tier="final",
                                timeout_sec=300,
                            )
                        )
                        planned_auto_tests_by_recipe["recipe:auto-changed-tests"] = list(py_repo)
                        planned_auto_changed_tests.extend(py_repo)

                # Auto-run uncovered JS/TS vitest/jest files
                if js_runner_prefix is not None:
                    norm_js_cwd = _review_plan.normalize_finding_path(js_runner_cwd) if js_runner_cwd not in (".", "./", "") else ""
                    js_repo: list[str] = []
                    js_rel: list[str] = []
                    for tf in uncovered_changed_tests:
                        if not tf.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")) or not (verify_wt / tf).is_file():
                            continue
                        if norm_js_cwd:
                            if tf.startswith(norm_js_cwd + "/"):
                                js_repo.append(tf)
                                js_rel.append(tf[len(norm_js_cwd) + 1 :])
                        else:
                            js_repo.append(tf)
                            js_rel.append(tf)
                    if js_rel:
                        extra_checks.append(
                            _vr.VerifyCheck(
                                name="auto-changed-tests-js",
                                argv=(*js_runner_prefix, *js_rel),
                                cwd=js_runner_cwd,
                                required=True,
                                tier="final",
                                timeout_sec=300,
                            )
                        )
                        planned_auto_tests_by_recipe["recipe:auto-changed-tests-js"] = list(js_repo)
                        planned_auto_changed_tests.extend(js_repo)

                # Auto-run uncovered Go test packages
                if go_runner_prefix is not None:
                    norm_go_cwd = _review_plan.normalize_finding_path(go_runner_cwd) if go_runner_cwd not in (".", "./", "") else ""
                    go_repo: list[str] = []
                    go_pkgs: set[str] = set()
                    for tf in uncovered_changed_tests:
                        if not tf.endswith("_test.go") or not (verify_wt / tf).is_file():
                            continue
                        rel_tf = tf[len(norm_go_cwd) + 1 :] if (norm_go_cwd and tf.startswith(norm_go_cwd + "/")) else (tf if not norm_go_cwd else "")
                        if rel_tf:
                            go_repo.append(tf)
                            pkg_dir = str(Path(rel_tf).parent)
                            go_pkgs.add("./" if pkg_dir in ("", ".") else f"./{pkg_dir}")
                    if go_pkgs:
                        extra_checks.append(
                            _vr.VerifyCheck(
                                name="auto-changed-tests-go",
                                argv=(*go_runner_prefix, *sorted(go_pkgs)),
                                cwd=go_runner_cwd,
                                required=True,
                                tier="final",
                                timeout_sec=300,
                            )
                        )
                        planned_auto_tests_by_recipe["recipe:auto-changed-tests-go"] = list(go_repo)
                        planned_auto_changed_tests.extend(go_repo)

                if extra_checks and cfg is not None:
                    cfg = _dc_replace(cfg, checks=(*cfg.checks, *extra_checks))
                    ran_set = set(planned_auto_changed_tests)
                    uncovered_changed_tests = [tf for tf in uncovered_changed_tests if tf not in ran_set]

            # Prepare remediation lineage + review callable BEFORE launching Oracle so both can run IN PARALLEL!
            from . import gate_session as _gate_session
            from . import review_panel as _review_panel

            sess_repo = Path(session_repo_root).resolve() if session_repo_root is not None else repo
            rem_ctx: dict[str, Any] | None = None
            if ver_prof is not None and record_session and not preflight:
                try:
                    rem_ctx = _gate_session.load_gate_remediation_context(
                        repo_root=sess_repo,
                        base_sha=base_sha,
                        head_sha=head_sha,
                        db_path=gate_db_path,
                    )
                except Exception:
                    rem_ctx = None

            def _build_oracle_note(prefix: str, *, concurrent: bool = False) -> str:
                note = prefix
                if planned_auto_changed_tests:
                    verb = "planned for concurrent execution" if concurrent else "auto-executed"
                    note += f"; {verb} {len(planned_auto_changed_tests)} changed test file(s): {', '.join(planned_auto_changed_tests[:6])}"
                if uncovered_changed_tests:
                    note += f"; WARNING: uncovered changed test file(s) NOT run by Oracle: {', '.join(uncovered_changed_tests[:6])}"
                if missing_runner_families:
                    note += f"; WARNING: changed test file(s) have NO configured runner: {json.dumps(missing_runner_families, ensure_ascii=False)[:240]}"
                return note

            def _execute_review(oracle_note: str) -> tuple[bool, str | None, dict[str, Any]]:
                assert ver_prof is not None
                rev_t0 = time.monotonic()
                cand_list = [
                    _ro_review.RepoCandidate(
                        repo_key=repo.name,
                        repo_root=repo,
                        base_sha=base_sha,
                        candidate_sha=head_sha,
                        oracle_summary=oracle_note,
                    )
                ]
                try:
                    if panel_mode != "off":
                        out_d = _review_panel.run_review_panel(
                            title=f"Pre-Merge Zero-Trust Gate ({repo.name})",
                            objective=(
                                f"Independent read-only audit of {base_sha[:10]}..{head_sha[:10]} "
                                f"({len(changed_files)} changed file(s)). Report ONLY anchored P0/P1 blocking defects."
                            ),
                            candidates=cand_list,
                            profiles=base_profiles,
                            primary_profile=ver_prof,
                            generator_identities=gen_idents,
                            panel_mode=panel_mode,
                            risk_level=risk_level,
                            timeout_sec=300,
                            review_runner=review_runner,
                            reasoning_effort=review_effort,
                            deep_review=deep_review,
                            impact_map=impact,
                            intent_brief=intent_brief,
                            focus_checklist=focus_checklist,
                            remediation_context=rem_ctx,
                            scanner_findings=all_scanner_findings,
                            empirical=empirical,
                        )
                        ok_rev = out_d.get("verdict") == "approve"
                        return ok_rev, (None if ok_rev else (out_d.get("rejection_reason") or "readonly_review_blocking_findings")), out_d
                    rr = _ro_review.run_readonly_review(
                        title=f"Pre-Merge Zero-Trust Gate ({repo.name})",
                        objective=(
                            f"Independent read-only audit of {base_sha[:10]}..{head_sha[:10]} "
                            f"({len(changed_files)} changed file(s)). Report ONLY anchored P0/P1 blocking defects."
                        ),
                        candidates=cand_list,
                        verifier_profile=ver_prof,
                        generator_identities=gen_idents,
                        timeout_sec=300,
                        review_runner=review_runner,
                        reasoning_effort=review_effort,
                        deep_review=deep_review,
                        impact_map=impact,
                        intent_brief=intent_brief,
                        focus_checklist=focus_checklist,
                        remediation_context=rem_ctx,
                        scanner_findings=all_scanner_findings,
                        empirical=empirical,
                    )
                    out_d = rr.to_dict()
                    ok_rev = rr.verdict == "approve"
                    return ok_rev, (None if ok_rev else (rr.rejection_reason or "readonly_review_blocking_findings")), out_d
                except _ro_review.ReadonlyReviewError as exc:
                    elapsed_rev_ms = int((time.monotonic() - rev_t0) * 1000)
                    err_str = _oracle._redact(str(exc))[:400]
                    is_infra = bool(getattr(exc, "infra_blocked", False)) or any(
                        tok in str(exc)
                        for tok in (
                            "review_engine_timeout",
                            "review_engine_transient_error",
                            "readonly_review_engine_failed",
                            "readonly_review_binary_missing",
                        )
                    )
                    return False, f"gate_review_failed:{err_str}", {
                        "verdict": "reject",
                        "engine": review_engine,
                        "verifier_profile": ver_prof.name,
                        "verifier_vendor": ver_prof.vendor,
                        "panel_mode": panel_mode if panel_mode != "off" else None,
                        "infra_blocked": is_infra,
                        "retryable": bool(getattr(exc, "retryable", False)),
                        "duration_ms": elapsed_rev_ms,
                        "error": err_str,
                    }

            did_parallel_review = False
            review_out: dict[str, Any] | None = None
            review_ok = True
            review_rej: str | None = None

            if review_only:
                oracle_res: dict[str, Any] = {"passed": True, "infra_blocked": False, "checks": [], "duration_ms": 0}
                review_ok, review_rej, review_out = _execute_review(
                    "review-only fast-track (Oracle checks skipped; advisory_only, merge_eligible=false)"
                )
            elif ver_prof is not None and parallel_review and cfg is not None:
                # v3.1.0 Velocity Breakthrough: Run Oracle (verify_wt) and Cross-Vendor Review (separate OS-readonly clone) IN PARALLEL!
                # Collect both futures independently so an exception in one never discards the sibling or skips post-run integrity checks!
                did_parallel_review = True
                par_note = _build_oracle_note(
                    f"Oracle final-tier checks running concurrently on separate clean checkout ({len(cfg.checks)} check(s))",
                    concurrent=True,
                )
                with ThreadPoolExecutor(max_workers=2) as gate_pool:
                    o_fut = gate_pool.submit(_vr.run_verify_recipes, cfg, verify_wt, art_dir, scope="final")
                    r_fut = gate_pool.submit(_execute_review, par_note)
                    try:
                        oracle_res = o_fut.result()
                    except Exception as exc:
                        oracle_res = {
                            "passed": False,
                            "infra_blocked": True,
                            "checks": [],
                            "duration_ms": 0,
                            "rejection_reason": f"oracle_execution_error:{exc}",
                        }
                    try:
                        review_ok, review_rej, review_out = r_fut.result()
                    except Exception as exc:
                        review_ok = False
                        err_s = _oracle._redact(str(exc))[:400]
                        review_rej = f"gate_review_failed:{err_s}"
                        review_out = {
                            "verdict": "reject",
                            "infra_blocked": True,
                            "engine": review_engine,
                            "verifier_profile": ver_prof.name,
                            "verifier_vendor": ver_prof.vendor,
                            "panel_mode": panel_mode if panel_mode != "off" else None,
                            "duration_ms": int((time.monotonic() - t0) * 1000),
                            "error": err_s,
                        }
            else:
                assert cfg is not None
                oracle_res = _vr.run_verify_recipes(cfg, verify_wt, art_dir, scope="final")

            # Post-run checkout HEAD & protected-path immutability check (fail-closed!)
            if not review_only:
                rc_post_head, post_head_sha, _ = _git_out(verify_wt, ["rev-parse", "--verify", "HEAD^{commit}"])
                if rc_post_head != 0 or post_head_sha != head_sha:
                    return {
                        "ok": False,
                        "passed": False,
                        "preflight": bool(preflight),
                        "review_only": False,
                        "merge_eligible": False,
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "rejection_reason": "post_run_head_mutated",
                        "tamper_violations": [f"checkout_head_changed:{head_sha[:12]}->{post_head_sha[:12]}"],
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                    }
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
                        "preflight": bool(preflight),
                        "review_only": False,
                        "merge_eligible": False,
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "rejection_reason": "post_run_protected_tampered",
                        "tamper_violations": post_tamper,
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                    }

            oracle_passed = bool(oracle_res.get("passed")) and not bool(oracle_res.get("infra_blocked"))
            if not review_only and not did_parallel_review and oracle_passed and ver_prof is not None:
                seq_note = _build_oracle_note(
                    f"final-tier checks passed ({len(oracle_res.get('checks') or [])} checks)"
                )
                review_ok, review_rej, review_out = _execute_review(seq_note)

            passed = oracle_passed and review_ok
            rej_reason = (
                oracle_res.get("rejection_reason")
                if not oracle_passed
                else (review_rej if not review_ok else None)
            )

            checks_summary = []
            skipped_recipe_ids: set[str] = set()
            executed_recipe_ids: set[str] = set()
            for row in oracle_res.get("checks") or []:
                is_skipped = bool(row.get("skipped", False))
                rid_s = str(row["id"])
                if is_skipped:
                    skipped_recipe_ids.add(rid_s)
                else:
                    executed_recipe_ids.add(rid_s)
                ev_path = art_dir / str(row.get("evidence") or "")
                excerpt = ""
                if not row.get("passed") and not is_skipped and ev_path.is_file():
                    excerpt = ev_path.read_text(encoding="utf-8", errors="replace")[-1600:]
                checks_summary.append({
                    "id": rid_s,
                    "passed": bool(row["passed"]),
                    "skipped": is_skipped,
                    "required": bool(row.get("required", True)),
                    "exit_code": int(row.get("exit_code", 0)),
                    "duration_ms": int(row.get("duration_ms", 0)),
                    **({"failure_tail": excerpt} if excerpt else {}),
                })

            executed_cmds: list[str] = []
            executed_cwds: list[str] = []
            for chk in (cfg.checks if cfg is not None else ()):
                rid = f"recipe:{chk.name}"
                if rid not in executed_recipe_ids:
                    continue
                cmd_s = " ".join(chk.argv) if chk.argv else (chk.shell_cmd or "")
                if cmd_s:
                    executed_cmds.append(cmd_s)
                    executed_cwds.append(str(getattr(chk, "cwd", ".") or "."))
            executed_gaps = _review_plan.detect_test_coverage_gaps(
                changed_files, executed_cmds, command_cwds=executed_cwds
            )
            executed_full_suite_families = list(executed_gaps["full_suite_families"])
            executed_uncovered = [
                tf
                for tf in executed_gaps["uncovered_changed_tests"]
                if not (
                    tf.endswith(".py")
                    and (verify_wt / tf).is_file()
                    and not _has_collectible_python_tests(verify_wt / tf)
                )
            ]

            executed_auto_changed_tests: list[str] = []
            for rec_id, tfiles in planned_auto_tests_by_recipe.items():
                if rec_id in executed_recipe_ids:
                    executed_auto_changed_tests.extend(tfiles)
            if executed_auto_changed_tests:
                auto_ran_set = set(executed_auto_changed_tests)
                executed_uncovered = [tf for tf in executed_uncovered if tf not in auto_ran_set]

            allow_uncovered = bool(getattr(cfg, "allow_uncovered_changed_tests", False)) if cfg is not None else False
            uncovered_fail = bool((not review_only) and executed_uncovered and (not allow_uncovered))
            if uncovered_fail and passed:
                passed = False
                rej_reason = "uncovered_changed_tests"

            # v3.5.0 Opt-in Diff-Scoped Mutation Adequacy Deep Lane (never taxes default gate!)
            mutation_res: dict[str, Any] | None = None
            if mutate_mode != "off" and not review_only and oracle_passed:
                from . import mutation as _mutation_mod

                mut_argv: list[str] | None = None
                mut_cwd: str = "."
                if pytest_prefix_argv is not None:
                    mut_argv = list(pytest_prefix_argv)
                    mut_cwd = pytest_cwd
                elif cfg is not None:
                    for chk in cfg.checks:
                        if chk.argv and any("pytest" in tok for tok in chk.argv):
                            mut_argv = list(chk.argv)
                            mut_cwd = chk.cwd
                            break
                mutation_res = _mutation_mod.run_diff_mutation_suite(
                    repo,
                    base_sha,
                    head_sha,
                    mode=mutate_mode,
                    mutant_budget=mutant_budget,
                    test_argv=mut_argv,
                    test_cwd=mut_cwd,
                )
                if mutation_res.get("survivors"):
                    mutation_res["ratchet_hardening_candidates"] = _mutation_mod.draft_ratchet_candidates_from_mutants(mutation_res)

            is_advisory = bool(preflight or review_only)
            prior_review_fail: dict[str, Any] | None = None
            if (
                passed
                and not is_advisory
                and ver_prof is None
                and record_session
                and not allow_unreviewed
            ):
                prior_review_fail = _gate_session.session_has_unresolved_review_failure(
                    repo_root=sess_repo,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    db_path=gate_db_path,
                )
                if prior_review_fail is not None:
                    passed = False
                    rej_reason = "review_required_after_prior_review_failure"
            verify_src = (
                "review-only"
                if review_only
                else (
                    (cfg.source_path or (f"auto:{cfg.detected_stack}" if cfg.detected_stack else "test-cmd"))
                    if cfg is not None
                    else "none"
                )
            )
            base_behind_remote = 0
            try:
                from . import lifecycle as _lifecycle

                bname_chk: str | None = None
                if base_ref and base_ref.strip():
                    cand_b = base_ref.strip()
                    if not cand_b.startswith("-"):
                        rc_lb, _, _ = _git_out(repo, ["show-ref", "--verify", f"refs/heads/{cand_b}"])
                        if rc_lb == 0:
                            bname_chk = cand_b
                else:
                    bname_chk = _lifecycle._detect_base_branch(repo, allow_head_fallback=False)
                if bname_chk:
                    fresh_chk = _lifecycle._branch_behind_ahead(repo, bname_chk)
                    base_behind_remote = int(fresh_chk.get("behind") or 0)
            except Exception:
                base_behind_remote = 0

            result: dict[str, Any] = {
                "ok": passed,
                "passed": passed,
                "preflight": bool(preflight),
                "review_only": bool(review_only),
                "parallel_review": bool(did_parallel_review),
                "merge_eligible": bool(passed and not is_advisory),
                **({"advisory_only": True} if is_advisory else {}),
                **({"base_behind_remote": base_behind_remote} if base_behind_remote > 0 else {}),
                "infra_blocked": bool(oracle_res.get("infra_blocked")) or bool((review_out or {}).get("infra_blocked")),
                "base_sha": base_sha,
                "head_sha": head_sha,
                "changed_files_count": len(changed_files),
                "risk_level": risk_level,
                "high_risk_files": high_risk_files,
                "impact_map": impact,
                "secret_scan": secret_scan_res,
                "scanner_evidence": configured_scanner_res,
                **({"mutation_adequacy": mutation_res} if mutation_res is not None else {}),
                "remediation_aware": bool(rem_ctx),
                "remediation_round": int((rem_ctx or {}).get("remediation_round") or 0),
                "auto_ran_changed_tests": executed_auto_changed_tests,
                "uncovered_changed_tests": executed_uncovered,
                "coverage_receipt": {
                    "verify_source": verify_src,
                    "planned_full_suite_families": full_suite_families,
                    "full_suite_families": executed_full_suite_families,
                    "full_test_suite_run": bool(executed_full_suite_families),
                    "planned_auto_changed_tests": planned_auto_changed_tests,
                    "auto_ran_changed_tests": executed_auto_changed_tests,
                    "uncovered_changed_tests": executed_uncovered,
                    "missing_runner_families": missing_runner_families,
                    "ratchet_checks_run": [
                        rid for rid in ratchet_checks_run
                        if f"recipe:ratchet-{rid}" in executed_recipe_ids or f"recipe:manifest-ratchet-{rid}" in executed_recipe_ids
                    ],
                    "skipped_checks": sorted(skipped_recipe_ids),
                    "check_statuses": [
                        {
                            "id": c["id"],
                            "status": "SKIPPED"
                            if c.get("skipped")
                            else ("PASSED" if c["passed"] else "FAILED"),
                        }
                        for c in checks_summary
                    ],
                },
                "rejection_reason": rej_reason if not passed else None,
                "oracle_duration_ms": int(oracle_res.get("duration_ms") or 0),
                "checks": checks_summary,
                "deps": oracle_res.get("deps"),
                "review": review_out,
                **({"prior_review_failure": prior_review_fail} if prior_review_fail is not None else {}),
                **({"test_adjudication": test_adjudication} if test_adjudication else {}),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
            result["gate_digest"] = hashlib.sha256(
                json.dumps(
                    {k: result[k] for k in ("passed", "preflight", "review_only", "merge_eligible", "base_sha", "head_sha", "checks", "review")},
                    sort_keys=True,
                    ensure_ascii=True,
                ).encode("utf-8")
            ).hexdigest()[:24]
            if record_session:
                must_enforce_review_guard = bool(not is_advisory and ver_prof is None and not allow_unreviewed)
                try:
                    sess_meta = _gate_session.record_gate_run(
                        repo_root=sess_repo,
                        base_sha=base_sha,
                        head_sha=head_sha,
                        result=result,
                        preflight=bool(preflight),
                        db_path=gate_db_path,
                        enforce_no_unresolved_review_failure=must_enforce_review_guard,
                    )
                    result["session_id"] = sess_meta["session_id"]
                    result["run_id"] = sess_meta["run_id"]
                    result["run_count"] = sess_meta["run_count"]
                    passed = bool(result["passed"])
                except Exception as exc:
                    if must_enforce_review_guard and bool(result.get("passed")):
                        passed = False
                        result["ok"] = False
                        result["passed"] = False
                        result["merge_eligible"] = False
                        result["rejection_reason"] = f"gate_session_record_failed:{exc}"
                # Best-effort unified telemetry stream (`events.ndjson`) ONLY for explicit test overrides
                # or real non-ephemeral, non-mocked CLI/MCP runs (never pollute user telemetry from tests).
                from . import hub as _hub

                should_emit_telemetry = bool(os.environ.get("KAPI_TELEMETRY_ROOT")) or (
                    gate_db_path is None
                    and review_runner is None
                    and not _hub.is_ephemeral_repo_path(sess_repo)
                )
                if should_emit_telemetry:
                    try:
                        from .. import telemetry as _telemetry

                        rev_d = review_out if isinstance(review_out, dict) else {}
                        safe_rej = (
                            _oracle._redact(str(result.get("rejection_reason")))[:600]
                            if result.get("rejection_reason")
                            else None
                        )
                        canon_proj_name = sess_repo.name
                        try:
                            from . import lifecycle as _lc_tel

                            topo_tel = _lc_tel._resolve_repo_topology(sess_repo)
                            mw = topo_tel.get("main_wt")
                            if isinstance(mw, Path) and mw.name:
                                canon_proj_name = mw.name
                        except Exception:
                            pass
                        _telemetry.emit_event(
                            {
                                "kind": "gate.run",
                                "proj_key": canon_proj_name,
                                "canonical_proj_key": canon_proj_name,
                                "session_id": result.get("session_id"),
                                "run_id": result.get("run_id"),
                                "passed": bool(passed),
                                "preflight": bool(preflight),
                                "review_only": bool(review_only),
                                "merge_eligible": bool(result.get("merge_eligible", False)),
                                "risk_level": risk_level,
                                "panel_mode": rev_d.get("panel_mode"),
                                "remediation_round": int(result.get("remediation_round") or 0),
                                "blocking_count": len(rev_d.get("blocking") or []),
                                "deferred_count": int(rev_d.get("deferred_remediation_count") or 0),
                                "duration_ms": int(result.get("duration_ms") or 0),
                                "oracle_duration_ms": int(result.get("oracle_duration_ms") or 0),
                                "review_duration_ms": int(rev_d.get("duration_ms") or 0),
                                "rejection_reason": safe_rej,
                                "verifier_profile": rev_d.get("verifier_profile"),
                            }
                        )
                    except Exception:
                        pass
            return result
        finally:
            _git_out(repo, ["worktree", "remove", "--force", str(verify_wt)])
            _git_out(repo, ["worktree", "prune"])
