"""Human & Agent-Readable Markdown Formatters for `kapi gate` and `kapi converge` (`gate_format.py`).

Pure-stdlib, zero-dependency presentation layer for `--format markdown` while keeping
`--format json` as the default machine-consumable stdout contract.
"""

from __future__ import annotations

from typing import Any


def _fmt_ms(ms: Any) -> str:
    try:
        val = int(ms or 0)
    except (TypeError, ValueError):
        return "0ms"
    if val >= 1000:
        return f"{val / 1000:.1f}s"
    return f"{val}ms"


def format_gate_markdown(result: dict[str, Any]) -> str:
    """Render a `kapi gate` JSON receipt as a crisp, scannable Markdown report."""
    passed = bool(result.get("passed"))
    preflight = bool(result.get("preflight"))
    review_only = bool(result.get("review_only"))
    merge_eligible = bool(result.get("merge_eligible"))
    rej = result.get("rejection_reason")

    if passed and merge_eligible:
        badge = "PASS (merge_eligible=true)"
    elif passed and preflight and review_only:
        badge = "PREFLIGHT REVIEW-ONLY PASS (advisory_only, merge_eligible=false)"
    elif passed and preflight:
        badge = "PREFLIGHT PASS (advisory_only, merge_eligible=false)"
    elif passed and review_only:
        badge = "REVIEW-ONLY PASS (advisory_only, merge_eligible=false)"
    else:
        badge = f"REJECT ({rej or 'failed'})"

    base_sha = str(result.get("base_sha") or "")[:12]
    head_sha = str(result.get("head_sha") or "")[:12]
    risk = str(result.get("risk_level") or "unknown")
    changed_n = result.get("changed_files_count")
    dur = _fmt_ms(result.get("duration_ms"))
    oracle_dur = _fmt_ms(result.get("oracle_duration_ms"))
    par = "yes" if result.get("parallel_review") else "no"
    sid = str(result.get("session_id") or "")
    digest = str(result.get("gate_digest") or "")

    lines: list[str] = [
        f"# Kapi Gate — {badge}",
        "",
        f"- **Range**: `{base_sha or '?'}..{head_sha or '?'}` ({changed_n if changed_n is not None else '?'} file(s)) | **Risk**: `{risk}` | **Merge Eligible**: `{str(merge_eligible).lower()}`",
        f"- **Timing**: total `{dur}` (oracle `{oracle_dur}`, parallel_review=`{par}`)"
        + (f" | **Session**: `{sid}`" if sid else "")
        + (f" | **Digest**: `{digest}`" if digest else ""),
    ]
    if int(result.get("base_behind_remote") or 0) > 0:
        lines.append(
            f"- **Base Freshness Warning**: local base branch is `{int(result['base_behind_remote'])}` commit(s) behind remote; run `kapi land` or pull latest before merging."
        )
    if result.get("remediation_aware"):
        rem_round = int(result.get("remediation_round") or 0)
        rev_val = result.get("review")
        rev_raw: dict[str, Any] = rev_val if isinstance(rev_val, dict) else {}
        def_cnt = int(rev_raw.get("deferred_remediation_count") or 0)
        rem_note = f"Round {rem_round}" if rem_round > 0 else "Active"
        if def_cnt > 0:
            rem_note += f", deferred_advisories={def_cnt}"
        lines.append(f"- **Remediation Lineage**: {rem_note} (delta-prioritized against prior rejected ancestor)")

    # Tamper / early violations
    for label, key in (
        ("Protected-Path Tamper Violations", "tamper_violations"),
        ("Dirty Files", "dirty_files"),
    ):
        items = result.get(key) or []
        if items:
            lines.append("")
            lines.append(f"## {label}")
            for it in items[:20]:
                lines.append(f"- `{it}`")

    for label, key in (
        ("Check-Tampering Findings", "check_tampering_findings"),
        ("Test-Tampering Candidates", "test_tampering_candidates"),
    ):
        items = result.get(key) or []
        if items:
            lines.append("")
            lines.append(f"## {label}")
            for it in items[:20]:
                if isinstance(it, dict):
                    lines.append(f"- `{it.get('path', '?')}` [{it.get('signal', it.get('signals', '?'))}]: {it.get('detail', it.get('test_id', ''))}")
                else:
                    lines.append(f"- `{it}`")

    # Oracle checks & coverage receipt
    checks = result.get("checks") or []
    cov = result.get("coverage_receipt") if isinstance(result.get("coverage_receipt"), dict) else {}
    if checks or cov:
        lines.append("")
        lines.append("## Oracle Checks & Coverage Receipt")
        if review_only:
            lines.append("- *Skipped (`--review-only` advisory mode; `merge_eligible=false`)*")
        if checks:
            lines.append("| Check | Status | Exit | Duration |")
            lines.append("|---|---|---:|---:|")
            for c in checks:
                st = "SKIPPED" if c.get("skipped") else ("PASS" if c.get("passed") else "FAIL")
                lines.append(f"| `{c.get('id', '?')}` | **{st}** | `{c.get('exit_code', 0)}` | `{_fmt_ms(c.get('duration_ms'))}` |")
            for c in checks:
                if not c.get("passed") and not c.get("skipped") and c.get("failure_tail"):
                    lines.append("")
                    lines.append(f"### Failure Tail: `{c.get('id', '?')}`")
                    lines.append("```text")
                    lines.append(str(c["failure_tail"]).strip()[-1200:])
                    lines.append("```")
        if cov:
            ratchets = cov.get("ratchet_checks_run") or []
            auto_tests = cov.get("auto_ran_changed_tests") or []
            uncovered = cov.get("uncovered_changed_tests") or []
            missing_fam = cov.get("missing_runner_families") or {}
            full_fams = cov.get("full_suite_families") or []
            lines.append(
                f"- **Full Suites Executed**: `{', '.join(full_fams) or 'none'}` | "
                f"**Active Ratchets Executed**: `{len(ratchets)}` | "
                f"**Auto-Ran Changed Tests**: `{len(auto_tests)}`"
            )
            if uncovered:
                lines.append(f"- **Uncovered Changed Tests**: {', '.join(f'`{u}`' for u in uncovered[:10])}")
            if missing_fam:
                lines.append(f"- **Missing Runner Families**: `{missing_fam}`")

    # 0-Token Attack-Surface Impact Map
    imap = result.get("impact_map") if isinstance(result.get("impact_map"), dict) else {}
    if imap:
        syms = imap.get("changed_symbols") or []
        callers = imap.get("caller_files") or []
        hazards = imap.get("fail_open_hazards") or []
        sibs = imap.get("sibling_implementations") or []
        lines.append("")
        lines.append("## 0-Token Attack-Surface Impact Map")
        lines.append(
            f"- **Changed Symbols**: `{len(syms)}` | **1-Hop Caller Files**: `{len(callers)}` | "
            f"**Sibling Targets**: `{len(sibs)}` | **Fail-Open Hazards**: `{len(hazards)}`"
        )
        if callers:
            lines.append("- **Top Callers**: " + ", ".join(f"`{c}`" for c in callers[:8]))
        if hazards:
            for h in hazards[:6]:
                if isinstance(h, dict):
                    lines.append(f"- **Hazard** `{h.get('file', '?')}:{h.get('line', '?')}` [{h.get('kind', '?')}]: `{str(h.get('snippet', ''))[:80]}`")

    # Independent Review & E0-E4 Adjudication
    rev = result.get("review") if isinstance(result.get("review"), dict) else None
    if rev:
        lines.append("")
        lines.append("## Independent Cross-Vendor Review & E0-E4 Adjudication")
        v_prof = rev.get("verifier_profile") or rev.get("engine") or "unknown"
        p_tier = rev.get("panel_tier") or "single"
        effort = rev.get("reasoning_effort") or "medium"
        rdur = _fmt_ms(rev.get("duration_ms"))
        lines.append(
            f"- **Verdict**: `{rev.get('verdict', '?')}` | **Verifier(s)**: `{v_prof}` | "
            f"**Panel Tier**: `{p_tier}` | **Effort**: `{effort}` | **Duration**: `{rdur}`"
        )
        active_packs = rev.get("active_domain_packs") or []
        repo_focus = rev.get("repo_focus") if isinstance(rev.get("repo_focus"), dict) else None
        if active_packs or repo_focus:
            meta_parts: list[str] = []
            if active_packs:
                meta_parts.append(f"**Domain Packs**: `{', '.join(str(p) for p in active_packs)}`")
            if repo_focus:
                rf_repos = repo_focus.get("repos")
                if isinstance(rf_repos, list) and len(rf_repos) > 1:
                    rf_list = ", ".join(
                        f"`{e.get('repo', '?')}:{e.get('path', '.kapi/review-focus.md')}@{str(e.get('policy_base_sha') or '')[:10]}`"
                        for e in rf_repos[:6]
                        if isinstance(e, dict)
                    )
                    meta_parts.append(f"**Repo Focus**: {rf_list}")
                else:
                    meta_parts.append(f"**Repo Focus**: `{repo_focus.get('path', '.kapi/review-focus.md')}` @ `{str(repo_focus.get('policy_base_sha') or '')[:10]}`")
            lines.append("- " + " | ".join(meta_parts))
        if rev.get("disputed_downgraded_count") or rev.get("refuted_count"):
            lines.append(
                f"- **Adjudication**: downgraded_single_reviewer=`{rev.get('disputed_downgraded_count', 0)}`, "
                f"empirically_refuted=`{rev.get('refuted_count', 0)}`"
            )
        if rev.get("panel_degraded_reason"):
            lines.append(f"- **Panel Note**: `{rev['panel_degraded_reason']}`")
        if rev.get("error"):
            lines.append(f"- **Error**: `{rev['error']}`")
        if rev.get("summary"):
            lines.append(f"- **Summary**: {str(rev['summary']).strip()[:600]}")

        def _render_findings(heading: str, rows: list[Any]) -> None:
            if not rows:
                return
            lines.append("")
            lines.append(f"### {heading} ({len(rows)})")
            for f in rows[:25]:
                if not isinstance(f, dict):
                    continue
                ev = f.get("evidence_level") or "E1"
                adj_st = f.get("adjudication_status") or ""
                sev = str(f.get("severity") or "?").upper()
                dt = str(f.get("defect_type") or "bug")
                loc = f"{f.get('file', '?')}:{f.get('line', '?')}"
                tag = f"[{ev}/{adj_st}]" if adj_st else f"[{ev}]"
                lines.append(f"- **{sev}** {tag} `{loc}` (`{dt}`): {str(f.get('issue') or '').strip()}")
                if f.get("fix"):
                    lines.append(f"  - Fix: {str(f['fix']).strip()}")

        _render_findings("Blocking Findings", list(rev.get("blocking") or []))
        _render_findings("Escalation Findings", list(rev.get("escalation_findings") or []))
        _render_findings("Non-Blocking / Advisory Findings", list(rev.get("non_blocking") or []))

    return "\n".join(lines).rstrip() + "\n"


def format_converge_markdown(result: dict[str, Any]) -> str:
    """Render a `kapi converge` JSON result as a crisp Markdown report."""
    conv = bool(result.get("converged"))
    badge = "CONVERGED" if conv else f"ESCALATED ({result.get('escalation_reason') or result.get('reason') or 'failed'})"
    lines = [
        f"# Kapi Converge — {badge}",
        "",
        f"- **Branch**: `{result.get('branch', '?')}` | **Commits**: `{str(result.get('start_sha') or '')[:12]} -> {str(result.get('final_sha') or '')[:12]}`",
        f"- **Rounds**: `{result.get('rounds_used', 0)} / {result.get('max_rounds', 0)}` | **Fixer**: `{result.get('fixer') or 'custom'}` | **Duration**: `{_fmt_ms(result.get('duration_ms'))}`",
    ]
    rounds = result.get("rounds") or []
    if rounds:
        lines.append("")
        lines.append("## Convergence Trace")
        lines.append("| Round | Commit | Passed | Blocking | Reason |")
        lines.append("|---:|---|---:|---:|---|")
        for r in rounds:
            lines.append(
                f"| `{r.get('round')}` | `{str(r.get('head_sha') or '')[:12]}` | "
                f"`{str(bool(r.get('passed'))).lower()}` | `{r.get('blocking_count', 0)}` | "
                f"`{r.get('rejection_reason') or '-'}` |"
            )
    final_gate = result.get("final_gate")
    if isinstance(final_gate, dict) and final_gate:
        lines.append("")
        lines.append("---")
        lines.append("")
        lines.append(format_gate_markdown(final_gate).rstrip())
    return "\n".join(lines).rstrip() + "\n"
