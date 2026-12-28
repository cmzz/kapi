"""Structured E0-E4 Evidence Levels & Multi-Model Conflict Adjudicator (`adjudicator.py`).

Replaces naive union-of-rejections in multi-reviewer panels with disciplined evidence adjudication:
- `E0`: Unanchored / speculative claim (never blocks).
- `E1`: Valid file + line anchor in mounted checkout (single uncorroborated reviewer).
- `E2`: Anchored + corroborated by deterministic `impact_map` (changed symbol / 1-hop caller /
  fail-open hazard) OR multi-model consensus (`>= 2` independent model families).
- `E3`: Empirically confirmed by a controlled failing L2 probe (`probe_status == "CONFIRMED"`).
- `E4`: Confirmed failing on `rejected_sha` and passing on `fixed_sha` (Ratchet-ready).

Key guarantees:
1. Any finding explicitly `REFUTED` by a controlled L2 probe is downgraded out of `blocking`.
2. In heterogeneous `>= 2` model-family panels (`require_corroboration_for_high=True`):
   - `critical` anchored findings ALWAYS block.
   - `high` findings backed by consensus (`>= 2` reviewers), `E3` L2 proof, OR `E2` impact-map
     corroboration BLOCK.
   - Single-reviewer uncorroborated `E1` `high` findings are downgraded to `non_blocking`
     (`adjudication_status="INCONCLUSIVE_SINGLE_REVIEWER"`) instead of inflating false blocks!
"""

from __future__ import annotations

from typing import Any

from .review_plan import normalize_finding_path

_SEV_RANK: dict[str, int] = {"critical": 4, "high": 3, "medium": 2, "low": 1}


def _impact_corroborates(finding: dict[str, Any], impact_map: dict[str, Any] | None) -> list[str]:
    """Return deterministic corroboration signals from `impact_map` for a finding."""
    if not isinstance(impact_map, dict):
        return []
    rel = normalize_finding_path(finding.get("file"), repo_key=str(finding.get("repo") or ""))
    if not rel:
        return []
    reasons: list[str] = []
    sym_files = {normalize_finding_path(s.get("file")) for s in (impact_map.get("changed_symbols") or ()) if isinstance(s, dict)}
    caller_files = {normalize_finding_path(c) for c in (impact_map.get("caller_files") or ()) if c}
    sib_files = {normalize_finding_path(s.get("file")) for s in (impact_map.get("sibling_implementations") or ()) if isinstance(s, dict)}
    hazard_files = {normalize_finding_path(h.get("file")) for h in (impact_map.get("fail_open_hazards") or ()) if isinstance(h, dict)}
    if rel in hazard_files:
        reasons.append("impact_fail_open_hazard")
    if rel in sym_files:
        reasons.append("impact_changed_symbol")
    if rel in caller_files:
        reasons.append("impact_direct_caller")
    if rel in sib_files:
        reasons.append("impact_sibling_target")
    return reasons


def _adjudication_key(item: dict[str, Any]) -> str:
    """Distinct identity key for adjudication so two defects at different lines NEVER collapse."""
    repo = str(item.get("repo") or "").strip().lower()
    rel = normalize_finding_path(item.get("file"), repo_key=repo)
    raw_line = item.get("line")
    line_s = str(raw_line) if isinstance(raw_line, int) and not isinstance(raw_line, bool) else "0"
    dtype = str(item.get("defect_type") or "bug").strip().lower()
    issue_norm = " ".join(str(item.get("issue") or "").lower().split())[:80]
    return f"{repo}|{rel}|{line_s}|{dtype}|{issue_norm}"


def adjudicate_findings(
    reviewer_outputs: list[dict[str, Any]],
    *,
    impact_map: dict[str, Any] | None = None,
    probe_results: dict[str, dict[str, Any]] | None = None,
    require_corroboration_for_high: bool = False,
) -> dict[str, Any]:
    """Adjudicate findings from 1..N reviewers into E0-E4 graded blocking / non_blocking / noise / escalation.

    Each item in `reviewer_outputs` has:
    - `reviewer`: label/name (e.g. `"codex:correctness"`, `"claude:adversarial"`)
    - `vendor`: canonical upstream vendor/family
    - `blocking`, `non_blocking`, `noise`, `escalation`: lists of finding dicts (from `filter_readonly_findings`)
    """
    probes = probe_results or {}
    by_fid: dict[str, dict[str, Any]] = {}
    escalation_out: list[dict[str, Any]] = []
    noise_out: list[dict[str, Any]] = []
    seen_esc: set[str] = set()
    seen_noise: set[str] = set()

    for ro in reviewer_outputs:
        rev_name = str(ro.get("reviewer") or "verifier")
        rev_vendor = str(ro.get("vendor") or rev_name)

        for esc in ro.get("escalation") or ():
            ekey = _adjudication_key(esc)
            if ekey in seen_esc:
                continue
            seen_esc.add(ekey)
            escalation_out.append({**esc, "evidence_level": "E0", "adjudication_status": "UNANCHORED_CRITICAL", "reviewer": rev_name})

        for ns in ro.get("noise") or ():
            nkey = _adjudication_key(ns)
            if nkey in seen_noise:
                continue
            seen_noise.add(nkey)
            noise_out.append({**ns, "evidence_level": "E0", "adjudication_status": "NOISE", "reviewer": rev_name})

        for bucket_name, is_raw_block in (("blocking", True), ("non_blocking", False)):
            for item in ro.get(bucket_name) or ():
                key = _adjudication_key(item)
                rec = by_fid.get(key)
                if rec is None:
                    by_fid[key] = {
                        "finding": dict(item),
                        "reviewers": {rev_name},
                        "vendors": {rev_vendor},
                        "any_blocking": is_raw_block,
                    }
                else:
                    rec["reviewers"].add(rev_name)
                    rec["vendors"].add(rev_vendor)
                    if is_raw_block:
                        rec["any_blocking"] = True
                    # Always preserve strictly higher severity
                    cur_sev = str(rec["finding"].get("severity") or "")
                    new_sev = str(item.get("severity") or "")
                    if _SEV_RANK.get(new_sev, 0) > _SEV_RANK.get(cur_sev, 0):
                        rec["finding"] = dict(item)

    # Buro P1-1: Cross-vendor proximity corroboration pass — if two distinct upstream vendors
    # anchor to the same (repo, file) within +/-5 lines (positive line numbers), treat both as
    # multi-model consensus even when their prose descriptions differ!
    proximity_keys: list[tuple[str, str, str, int, set[str]]] = []
    for k, rec in by_fid.items():
        f_it = rec["finding"]
        if not bool(f_it.get("anchored", True)):
            continue
        r_repo = str(f_it.get("repo") or "").strip().lower()
        r_rel = normalize_finding_path(f_it.get("file"), repo_key=r_repo)
        r_ln = f_it.get("line")
        if r_rel and isinstance(r_ln, int) and not isinstance(r_ln, bool) and r_ln >= 1:
            proximity_keys.append((k, r_repo, r_rel, r_ln, set(rec["vendors"])))
    for i in range(len(proximity_keys)):
        k1, repo1, rel1, ln1, v1 = proximity_keys[i]
        for j in range(i + 1, len(proximity_keys)):
            k2, repo2, rel2, ln2, v2 = proximity_keys[j]
            if repo1 == repo2 and rel1 == rel2 and abs(ln1 - ln2) <= 5 and (v1 | v2) and len(v1 | v2) >= 2:
                by_fid[k1]["vendors"].update(v2)
                by_fid[k2]["vendors"].update(v1)
                by_fid[k1]["reviewers"].update(by_fid[k2]["reviewers"])
                by_fid[k2]["reviewers"].update(by_fid[k1]["reviewers"])

    # Count occurrences of each `finding_id` so ambiguous probe receipts cannot refute two distinct lines!
    fid_counts: dict[str, int] = {}
    for rec in by_fid.values():
        f_fid = str(rec["finding"].get("finding_id") or "")
        if f_fid:
            fid_counts[f_fid] = fid_counts.get(f_fid, 0) + 1

    blocking_final: list[dict[str, Any]] = []
    non_blocking_final: list[dict[str, Any]] = []
    disputed_count = 0
    refuted_count = 0
    distinct_reviewers = len({str(ro.get("reviewer") or i) for i, ro in enumerate(reviewer_outputs)})

    for key, rec in by_fid.items():
        f = dict(rec["finding"])
        fid = str(f.get("finding_id") or key)
        sev = str(f.get("severity") or "medium").lower()
        anchored = bool(f.get("anchored", True))
        sup_reviewers = sorted(rec["reviewers"])
        sup_vendors = sorted(rec["vendors"])
        consensus = len(sup_vendors) >= 2 or len(sup_reviewers) >= 2
        imp_signals = _impact_corroborates(f, impact_map)
        probe = probes.get(key)
        if probe is None and fid and fid_counts.get(fid, 0) == 1:
            probe = probes.get(fid)
        probe_status = str(probe.get("probe_status") or "").upper() if isinstance(probe, dict) else ""

        # Assign E0..E4 evidence level
        if not anchored:
            ev_level = "E0"
        elif probe_status == "CONFIRMED":
            ev_level = "E3"
        elif consensus or imp_signals:
            ev_level = "E2"
        else:
            ev_level = "E1"

        enriched = {
            **f,
            "evidence_level": ev_level,
            "supporting_reviewers": sup_reviewers,
            "supporting_vendors": sup_vendors,
            "consensus": consensus,
            "impact_corroboration": imp_signals,
        }
        if probe is not None:
            enriched["probe_receipt"] = probe

        if not rec["any_blocking"]:
            enriched["adjudication_status"] = "ADVISORY"
            non_blocking_final.append(enriched)
            continue

        # Buro P1-1: E0 (unanchored) NEVER enters `blocking_final`
        if not anchored:
            if sev == "critical":
                enriched["adjudication_status"] = "UNANCHORED_CRITICAL"
                escalation_out.append(enriched)
            else:
                enriched["adjudication_status"] = "UNANCHORED_E0"
                non_blocking_final.append(enriched)
            continue

        # Blocking candidate adjudication:
        # 1. Explicit empirical REFUTATION overrides model claim!
        if probe_status == "REFUTED":
            refuted_count += 1
            enriched["adjudication_status"] = "REFUTED"
            non_blocking_final.append(enriched)
            continue

        # 2. Anchored `critical` ALWAYS blocks unless empirically refuted
        if sev == "critical" and anchored:
            enriched["adjudication_status"] = "CONFIRMED"
            blocking_final.append(enriched)
            continue

        # 3. Multi-reviewer corroboration check (anti-union-veto)
        if require_corroboration_for_high and distinct_reviewers >= 2 and sev == "high":
            if ev_level in ("E2", "E3", "E4"):
                enriched["adjudication_status"] = "CONFIRMED"
                blocking_final.append(enriched)
            else:
                disputed_count += 1
                enriched["adjudication_status"] = "INCONCLUSIVE_SINGLE_REVIEWER"
                non_blocking_final.append(enriched)
            continue

        enriched["adjudication_status"] = "CONFIRMED"
        blocking_final.append(enriched)

    verdict = "reject" if (blocking_final or escalation_out) else "approve"
    rej_reason = (
        "readonly_review_blocking_findings"
        if blocking_final
        else ("unanchored_critical_escalation" if escalation_out else None)
    )
    return {
        "verdict": verdict,
        "rejection_reason": rej_reason,
        "blocking": blocking_final,
        "non_blocking": non_blocking_final,
        "noise": noise_out,
        "escalation_findings": escalation_out,
        "disputed_downgraded_count": disputed_count,
        "refuted_count": refuted_count,
    }
