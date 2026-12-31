"""Risk-Gated Heterogeneous Cross-Model Review Panel (`review_panel.py`).

Beats any single-vendor manual review (`AGY + Codex` or `Orca + Buro`) by combining:
1. Tier-A Fast Path (`panel_mode="auto"` on `low`/`medium` risk diffs):
   1 cross-vendor read-only verifier + 0-token `impact_map` (zero extra latency/cost).
2. Tier-B Heterogeneous Panel (`panel_mode="auto"` on `high` risk diffs, or explicit `panel_mode="heterogeneous"`):
   2 genuinely orthogonal upstream model families (verified via `router.identities_conflict`,
   e.g. `codex` [openai] + `claude` [anthropic], or `codex` [openai] + `agy` [google])
   running in parallel over identical immutable detached checkouts.
3. Evidence-Adjudicated Synthesis (`adjudicator.adjudicate_findings` with `require_corroboration_for_high=True`):
   - Anchored `critical` findings ALWAYS block.
   - `high` findings backed by multi-model consensus (`E2`), `impact_map` corroboration (`E2`),
     or empirical L2 probe (`E3`) BLOCK.
   - Single-reviewer uncorroborated `E1` `high` findings are downgraded to non-blocking
     (`INCONCLUSIVE_SINGLE_REVIEWER`) instead of causing false union-veto storms!
4. Transparent Degradation: If no second orthogonal verifier binary is available locally,
   explicitly reports `panel_degraded_reason` and falls back to dual-lens (`deep_review=True`)
   on the primary verifier instead of silently pretending heterogeneity.
"""

from __future__ import annotations

import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from . import adjudicator as _adjudicator
from . import readonly_review as _ro_review
from . import router as _router


_PANEL_PREFERRED_ORDER: tuple[str, ...] = ("claude", "codex", "agy", "agy-claude")


def _is_panel_fallback_eligible_error(exc: Exception) -> bool:
    """Return True ONLY for classified provider/engine infra failures eligible for orthogonal fallback.

    Strictly rejects schema/JSON validation errors, checkout mutations, or empty output so a
    malformed rejection or immutability violation can NEVER be masked by switching reviewers.
    """
    if not isinstance(exc, _ro_review.ReadonlyReviewError):
        return False
    msg = str(exc or "").strip()
    msg_l = msg.lower()
    if msg_l.startswith(("readonly_review_binary_missing:", "readonly_review_policy_refusal:")):
        return True
    if not msg_l.startswith("readonly_review_engine_failed:"):
        return False
    detail = msg_l[len("readonly_review_engine_failed:"):]
    auth_markers = (
        "oauth session",
        "failed to authenticate",
        "authentication_error",
        "authentication failed",
        "auth_required",
        "not logged in",
        "login required",
        "please log in",
        "invalid api key",
        "401 unauthorized",
    )
    if any(m in detail for m in auth_markers):
        return True
    return ("api key" in detail and ("missing" in detail or "expired" in detail or "invalid" in detail))


def _is_profile_runnable(profile: _router.ModelProfile, which_fn: Callable[[str], str | None]) -> bool:
    if not _ro_review.supports_readonly_review(profile):
        return False
    raw_bin = (profile.cli_bin or profile.name).strip()
    if not raw_bin:
        return False
    if "/" in raw_bin:
        resolved = raw_bin if Path(raw_bin).is_file() else None
    else:
        resolved = which_fn(raw_bin)
    if resolved is None:
        return False
    if which_fn is shutil.which and Path(resolved).name == "claude":
        return _router.is_claude_cli_logged_in(resolved)
    return True


def select_panel_verifiers(
    profiles: dict[str, _router.ModelProfile],
    *,
    primary_profile: _router.ModelProfile,
    generator_identities: list[str] | None = None,
    panel_mode: str = "auto",
    risk_level: str = "medium",
    which_fn: Callable[[str], str | None] = shutil.which,
    allow_unavailable_for_custom_runner: bool = False,
) -> dict[str, Any]:
    """Select 1 (Tier-A) or 2 orthogonal (Tier-B) cross-vendor read-only verifiers."""
    mode = str(panel_mode or "off").strip().lower()
    if mode not in ("off", "auto", "heterogeneous"):
        raise ValueError(f"invalid_panel_mode:{mode!r}")

    want_panel = mode == "heterogeneous" or (mode == "auto" and str(risk_level).lower() == "high")
    if not want_panel:
        return {
            "verifiers": [primary_profile],
            "panel_mode": mode,
            "panel_tier": "tier_a_single",
            "degraded_reason": None,
            "fallback_deep": False,
        }

    prim_ident = _router.canonical_profile_identity(primary_profile)
    # Preferred deterministic order for selecting a second orthogonal premium verifier
    # (includes `agy-claude` so users with only `agy` + `codex` still get full 3-vendor orthogonality)
    ordered_names = [n for n in _PANEL_PREFERRED_ORDER if n in profiles] + [
        n for n in sorted(profiles) if n not in _PANEL_PREFERRED_ORDER
    ]

    secondary: _router.ModelProfile | None = None
    for name in ordered_names:
        cand = profiles[name]
        if cand.name == primary_profile.name:
            continue
        if not _ro_review.supports_readonly_review(cand):
            continue
        if _router.identities_conflict(prim_ident, cand):
            continue
        if any(_router.identities_conflict(gi, cand) for gi in (generator_identities or ()) if str(gi or "").strip()):
            continue
        if not allow_unavailable_for_custom_runner and not _is_profile_runnable(cand, which_fn):
            continue
        secondary = cand
        break

    if secondary is not None:
        return {
            "verifiers": [primary_profile, secondary],
            "panel_mode": mode,
            "panel_tier": "tier_b_heterogeneous",
            "degraded_reason": None,
            "fallback_deep": False,
        }

    if mode == "heterogeneous":
        return {
            "verifiers": [primary_profile],
            "panel_mode": mode,
            "panel_tier": "tier_b_unavailable",
            "degraded_reason": "no_orthogonal_secondary_verifier_available",
            "fallback_deep": False,
            "missing_required_panel": True,
        }

    return {
        "verifiers": [primary_profile],
        "panel_mode": mode,
        "panel_tier": "tier_a_dual_lens_fallback",
        "degraded_reason": "no_orthogonal_secondary_verifier_available",
        "fallback_deep": True,
        "missing_required_panel": False,
    }


def run_review_panel(
    *,
    title: str,
    objective: str,
    candidates: list[_ro_review.RepoCandidate],
    profiles: dict[str, _router.ModelProfile],
    primary_profile: _router.ModelProfile,
    generator_identities: list[str] | None = None,
    panel_mode: str = "auto",
    risk_level: str = "medium",
    timeout_sec: int = 300,
    review_runner: Callable[..., str] | None = None,
    empirical: bool = False,
    scenario_ids: list[str] | None = None,
    remediation_context: dict[str, Any] | None = None,
    reasoning_effort: str = "auto",
    deep_review: bool = False,
    impact_map: dict[str, Any] | None = None,
    intent_brief: dict[str, Any] | None = None,
    focus_checklist: str = "",
    probe_results: dict[str, dict[str, Any]] | None = None,
    scanner_findings: list[dict[str, Any]] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """Execute 1-verifier Tier-A or 2-vendor parallel Tier-B review panel with E0-E4 adjudication."""
    t0 = time.monotonic()
    plan = select_panel_verifiers(
        profiles,
        primary_profile=primary_profile,
        generator_identities=generator_identities,
        panel_mode=panel_mode,
        risk_level=risk_level,
        which_fn=which_fn,
        allow_unavailable_for_custom_runner=review_runner is not None,
    )
    verifiers: list[_router.ModelProfile] = list(plan["verifiers"])
    if plan.get("missing_required_panel"):
        return {
            "verdict": "reject",
            "infra_blocked": True,
            "summary": "Explicit heterogeneous panel requires 2 orthogonal model families, but no secondary verifier is available.",
            "blocking": [],
            "non_blocking": [],
            "noise": [],
            "escalation_findings": [],
            "mutated_repos": [],
            "rejection_reason": "review_panel_missing_orthogonal_verifier",
            "verifier_profile": primary_profile.name,
            "verifier_vendor": primary_profile.vendor,
            "panel_mode": plan["panel_mode"],
            "panel_tier": plan["panel_tier"],
            "panel_verifiers": [primary_profile.name],
            "panel_vendors": [_router.canonical_profile_identity(primary_profile)],
            "panel_degraded_reason": plan["degraded_reason"],
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "candidate_commits": {c.repo_key: c.candidate_sha for c in candidates},
        }
    eff_deep = bool(deep_review or plan["fallback_deep"])

    if len(verifiers) == 1:
        rr = _ro_review.run_readonly_review(
            title=title,
            objective=objective,
            candidates=candidates,
            verifier_profile=verifiers[0],
            generator_identities=generator_identities,
            timeout_sec=timeout_sec,
            review_runner=review_runner,
            empirical=empirical,
            scenario_ids=scenario_ids,
            remediation_context=remediation_context,
            reasoning_effort=reasoning_effort,
            deep_review=eff_deep,
            impact_map=impact_map,
            intent_brief=intent_brief,
            focus_checklist=focus_checklist,
            probe_results=probe_results,
            scanner_findings=scanner_findings,
            require_corroboration_for_high=False,
        )
        out = rr.to_dict()
        out.update(
            {
                "panel_mode": plan["panel_mode"],
                "panel_tier": plan["panel_tier"],
                "panel_verifiers": [verifiers[0].name],
                "panel_vendors": [_router.canonical_profile_identity(verifiers[0])],
                "panel_degraded_reason": plan["degraded_reason"],
            }
        )
        return out

    # Parallel Tier-B heterogeneous execution across 2 genuinely orthogonal model families
    def _run_member(vp: _router.ModelProfile) -> _ro_review.ReadonlyReviewResult:
        return _ro_review.run_readonly_review(
            title=title,
            objective=objective,
            candidates=candidates,
            verifier_profile=vp,
            generator_identities=generator_identities,
            timeout_sec=timeout_sec,
            review_runner=review_runner,
            empirical=empirical,
            scenario_ids=scenario_ids,
            remediation_context=remediation_context,
            reasoning_effort=reasoning_effort,
            deep_review=deep_review,
            impact_map=impact_map,
            intent_brief=intent_brief,
            focus_checklist=focus_checklist,
            probe_results=None,
            scanner_findings=scanner_findings,
            require_corroboration_for_high=False,
        )

    from . import oracle as _oracle

    results: list[_ro_review.ReadonlyReviewResult] = []
    succeeded_vps: list[_router.ModelProfile] = []
    failed_members: list[tuple[_router.ModelProfile, Exception, str]] = []
    errors: list[str] = []
    panel_fallbacks: list[dict[str, str]] = []
    any_infra_error = False
    any_retryable = False
    with ThreadPoolExecutor(max_workers=len(verifiers)) as pool:
        futs = [(vp, pool.submit(_run_member, vp)) for vp in verifiers]
        for vp, fut in futs:
            try:
                results.append(fut.result())
                succeeded_vps.append(vp)
            except Exception as exc:
                err_str = f"{vp.name}:{_oracle._redact(str(exc))[:300]}"
                failed_members.append((vp, exc, err_str))

    if failed_members:
        attempted_names = {vp.name for vp in verifiers}
        active_identities = [_router.canonical_profile_identity(vp) for vp in succeeded_vps]
        ordered_candidates = [n for n in _PANEL_PREFERRED_ORDER if n in profiles] + [
            n for n in sorted(profiles) if n not in _PANEL_PREFERRED_ORDER
        ]
        allow_unavail = review_runner is not None
        for failed_vp, exc, err_str in failed_members:
            fallback_vp: _router.ModelProfile | None = None
            if _is_panel_fallback_eligible_error(exc):
                failed_ident = _router.canonical_profile_identity(failed_vp)
                prioritized = sorted(
                    ordered_candidates,
                    key=lambda cn: (
                        0 if _router.canonical_profile_identity(profiles[cn]) == failed_ident else 1,
                        ordered_candidates.index(cn),
                    ),
                )
                for cname in prioritized:
                    if cname in attempted_names:
                        continue
                    cand = profiles[cname]
                    if not _ro_review.supports_readonly_review(cand):
                        continue
                    if any(
                        _router.identities_conflict(gi, cand)
                        for gi in (generator_identities or ())
                        if str(gi or "").strip()
                    ):
                        continue
                    if any(_router.identities_conflict(ai, cand) for ai in active_identities):
                        continue
                    if not allow_unavail and not _is_profile_runnable(cand, which_fn):
                        continue
                    fallback_vp = cand
                    break
            if fallback_vp is not None:
                attempted_names.add(fallback_vp.name)
                try:
                    fb_res = _run_member(fallback_vp)
                    results.append(fb_res)
                    succeeded_vps.append(fallback_vp)
                    active_identities.append(_router.canonical_profile_identity(fallback_vp))
                    panel_fallbacks.append({
                        "from": failed_vp.name,
                        "to": fallback_vp.name,
                        "reason": err_str,
                    })
                    continue
                except Exception as fb_exc:
                    if bool(getattr(exc, "infra_blocked", False)) or bool(getattr(fb_exc, "infra_blocked", False)):
                        any_infra_error = True
                    if bool(getattr(exc, "retryable", False)) or bool(getattr(fb_exc, "retryable", False)):
                        any_retryable = True
                    errors.append(err_str)
                    errors.append(f"{fallback_vp.name}(fallback):{_oracle._redact(str(fb_exc))[:300]}")
                    continue
            if bool(getattr(exc, "infra_blocked", False)):
                any_infra_error = True
            if bool(getattr(exc, "retryable", False)):
                any_retryable = True
            errors.append(err_str)

    if not results:
        raise _ro_review.ReadonlyReviewError(
            f"review_panel_all_verifiers_failed:{'; '.join(errors)}",
            infra_blocked=any_infra_error,
            retryable=any_retryable,
        )

    # P1-03 & Buro P1-6: On ANY escalated Tier-B panel (`heterogeneous` OR `auto` high-risk),
    # a partial verifier failure MUST fail closed rather than silently approving below the dual-lens floor!
    if errors:
        rej_code = (
            "review_panel_incomplete_heterogeneous"
            if plan["panel_mode"] == "heterogeneous"
            else "review_panel_partial_failure"
        )
        return {
            "verdict": "reject",
            "infra_blocked": any_infra_error,
            "retryable": any_retryable,
            "summary": f"Tier-B heterogeneous panel incomplete ({len(results)}/{len(verifiers)} completed): {'; '.join(errors)}",
            "blocking": [b for r in results for b in r.blocking],
            "non_blocking": [nb for r in results for nb in r.non_blocking],
            "noise": [n for r in results for n in r.noise],
            "escalation_findings": [e for r in results for e in r.escalation_findings],
            "mutated_repos": sorted({m for r in results for m in r.mutated_repos}),
            "rejection_reason": rej_code,
            "verifier_profile": "+".join(r.verifier_profile for r in results),
            "verifier_vendor": "+".join(r.verifier_vendor for r in results),
            "panel_mode": plan["panel_mode"],
            "panel_tier": "tier_b_incomplete_failed_closed",
            "panel_verifiers": [r.verifier_profile for r in results],
            "panel_vendors": sorted({r.verifier_vendor for r in results}),
            "panel_degraded_reason": "; ".join(errors),
            **({"panel_fallbacks": panel_fallbacks} if panel_fallbacks else {}),
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "candidate_commits": results[0].candidate_commits,
        }

    # Fail closed immediately if ANY verifier mutated a checkout
    mutated = sorted({m for r in results for m in r.mutated_repos})
    if mutated:
        return {
            "verdict": "reject",
            "summary": f"Panel checkout mutated: {', '.join(mutated)}",
            "blocking": [],
            "non_blocking": [],
            "noise": [],
            "escalation_findings": [],
            "mutated_repos": mutated,
            "rejection_reason": "readonly_review_checkout_mutated",
            "verifier_profile": "+".join(r.verifier_profile for r in results),
            "verifier_vendor": "+".join(r.verifier_vendor for r in results),
            "panel_mode": plan["panel_mode"],
            "panel_tier": plan["panel_tier"],
            "panel_verifiers": [r.verifier_profile for r in results],
            "panel_vendors": sorted({r.verifier_vendor for r in results}),
            "panel_degraded_reason": "; ".join(errors) if errors else None,
            **({"panel_fallbacks": panel_fallbacks} if panel_fallbacks else {}),
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "candidate_commits": results[0].candidate_commits,
        }

    reviewer_buckets = [
        {
            "reviewer": r.verifier_profile,
            "vendor": r.verifier_vendor,
            "blocking": r.blocking,
            "non_blocking": r.non_blocking,
            "noise": r.noise,
            "escalation": r.escalation_findings,
        }
        for r in results
    ]
    adj = _adjudicator.adjudicate_findings(
        reviewer_buckets,
        impact_map=impact_map,
        probe_results=probe_results,
        scanner_findings=scanner_findings,
        require_corroboration_for_high=(len(results) >= 2),
    )

    # v3.5.0 Empirical E3 Probe Wiring: when `empirical=True` and no caller-supplied probes
    # were given, run up to 2 bounded trusted test probes for disputed uncorroborated high findings.
    auto_probe_receipts: dict[str, dict[str, Any]] = {}
    if empirical and not probe_results and candidates:
        disputed_highs = [
            nb
            for nb in (adj.get("non_blocking") or ())
            if isinstance(nb, dict) and nb.get("adjudication_status") == "INCONCLUSIVE_SINGLE_REVIEWER"
        ]
        if disputed_highs:
            import tempfile as _tempfile
            from . import verification_runtime as _vr_rt

            cand_by_key = {c.repo_key: c for c in candidates}
            grouped: dict[str, list[dict[str, Any]]] = {}
            for df in disputed_highs:
                rk = str(df.get("repo") or candidates[0].repo_key)
                if rk not in cand_by_key:
                    rk = candidates[0].repo_key
                grouped.setdefault(rk, []).append(df)

            remaining_probes = 2
            for rk, sub_findings in grouped.items():
                if remaining_probes <= 0:
                    break
                target_cand = cand_by_key[rk]
                with _tempfile.TemporaryDirectory(prefix="kapi-panel-probe-") as p_td:
                    p_root = Path(p_td)
                    co_dir = p_root / "co"
                    sc_dir = p_root / "scratch"
                    cl = _ro_review._git(target_cand.repo_root, "clone", "--quiet", "--shared", "--no-checkout", "--", str(target_cand.repo_root.resolve()), str(co_dir))
                    if cl.returncode == 0:
                        co = _ro_review._git(co_dir, "checkout", "--quiet", "--detach", target_cand.candidate_sha)
                        if co.returncode == 0:
                            _ro_review._set_tree_readonly(co_dir, True)
                            try:
                                sub_receipts = _vr_rt.run_disputed_finding_probes(
                                    repo_root=target_cand.repo_root,
                                    checkout_dir=co_dir,
                                    scratch_dir=sc_dir,
                                    findings=sub_findings,
                                    max_probes=remaining_probes,
                                    timeout_sec=20,
                                )
                                auto_probe_receipts.update(sub_receipts)
                                remaining_probes -= len(sub_receipts)
                            finally:
                                _ro_review._set_tree_readonly(co_dir, False)

            # Fail closed immediately if ANY empirical probe mutated the read-only checkout!
            if any(
                isinstance(pr, dict) and (pr.get("probe_status") == "MUTATED" or pr.get("checkout_immutable") is False)
                for pr in auto_probe_receipts.values()
            ):
                return {
                    "verdict": "reject",
                    "summary": "Empirical probe mutated read-only candidate checkout",
                    "blocking": [],
                    "non_blocking": [],
                    "noise": [],
                    "escalation_findings": [],
                    "mutated_repos": sorted(grouped.keys()),
                    "rejection_reason": "readonly_review_checkout_mutated",
                    "verifier_profile": "+".join(r.verifier_profile for r in results),
                    "verifier_vendor": "+".join(r.verifier_vendor for r in results),
                    "panel_mode": plan["panel_mode"],
                    "panel_tier": plan["panel_tier"],
                    "panel_verifiers": [r.verifier_profile for r in results],
                    "panel_vendors": sorted({r.verifier_vendor for r in results}),
                    "panel_degraded_reason": "; ".join(errors) if errors else None,
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    "candidate_commits": results[0].candidate_commits,
                }
            if auto_probe_receipts:
                adj = _adjudicator.adjudicate_findings(
                    reviewer_buckets,
                    impact_map=impact_map,
                    probe_results=auto_probe_receipts,
                    scanner_findings=scanner_findings,
                    require_corroboration_for_high=(len(results) >= 2),
                )

    final_verdict = str(adj["verdict"])
    final_rej = adj["rejection_reason"]
    # P1-02: Preserve explicit unexplained rejection across BOTH lens and panel aggregation stages!
    has_any_unexplained = any(
        bool(getattr(r, "has_unexplained_reject", False))
        or (r.verdict != "approve" and not r.blocking and not r.escalation_findings)
        for r in results
    )
    if final_verdict == "approve" and has_any_unexplained:
        final_verdict = "reject"
        final_rej = "readonly_review_rejected"

    deferred_rem_cnt = sum(
        1
        for it in (adj.get("non_blocking") or [])
        if isinstance(it, dict) and str(it.get("remediation_scope") or "").endswith("_deferred")
    )
    rem_round = max((int(getattr(r, "remediation_round", 0) or 0) for r in results), default=0)
    merged_packs = list(dict.fromkeys(p for r in results for p in (getattr(r, "active_domain_packs", None) or ())))
    merged_rf = next((r.repo_focus for r in results if getattr(r, "repo_focus", None)), None)

    return {
        "verdict": final_verdict,
        "summary": " | ".join(f"[{r.verifier_profile}] {r.summary}" for r in results),
        "blocking": adj["blocking"],
        "non_blocking": adj["non_blocking"],
        "noise": adj["noise"],
        "escalation_findings": adj["escalation_findings"],
        "mutated_repos": [],
        "rejection_reason": final_rej,
        "verifier_profile": "+".join(r.verifier_profile for r in results),
        "verifier_vendor": "+".join(r.verifier_vendor for r in results),
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "candidate_commits": results[0].candidate_commits,
        "reasoning_effort": results[0].reasoning_effort,
        "high_risk_files": results[0].high_risk_files,
        "lenses_run": sorted({ln for r in results for ln in r.lenses_run}),
        "disputed_downgraded_count": int(adj.get("disputed_downgraded_count") or 0),
        "refuted_count": int(adj.get("refuted_count") or 0),
        "deferred_remediation_count": deferred_rem_cnt,
        "remediation_round": rem_round,
        **({"active_domain_packs": merged_packs} if merged_packs else {}),
        **({"repo_focus": merged_rf} if merged_rf else {}),
        "panel_mode": plan["panel_mode"],
        "panel_tier": plan["panel_tier"] if not errors else "tier_a_partial_panel_fallback",
        "panel_verifiers": [r.verifier_profile for r in results],
        "panel_vendors": sorted({r.verifier_vendor for r in results}),
        "panel_degraded_reason": "; ".join(errors) if errors else plan["degraded_reason"],
        **({"panel_fallbacks": panel_fallbacks} if panel_fallbacks else {}),
        "per_verifier": [
            {
                "verifier_profile": r.verifier_profile,
                "verifier_vendor": r.verifier_vendor,
                "verdict": r.verdict,
                "blocking_count": len(r.blocking),
                "duration_ms": r.duration_ms,
            }
            for r in results
        ],
    }
