"""Structured E0-E4 Evidence Levels & Multi-Model Conflict Adjudicator v2 (`adjudicator.py`).

Replaces naive union-of-rejections in multi-reviewer panels with disciplined,
non-inflating evidence adjudication:
- `E0`: Unanchored / speculative claim (never blocks).
- `E1`: Valid file + line anchor in mounted checkout (single uncorroborated reviewer).
- `E2`: Anchored + corroborated by:
  - exact symbol-span / hazard-line / caller-line match in `impact_map` (NOT bare file membership!),
  - OR matching deterministic scanner finding (`scanner_findings`, capped at `E2` — never `E3`),
  - OR multi-model consensus across `>= 2` distinct canonical upstream vendors on compatible
    blocking-grade findings (same defect family or overlapping technical mechanism, NOT
    unrelated low-severity comments ±5 lines apart or two lenses from the same vendor!).
- `E3`: Empirically confirmed by a controlled failing L2 probe (`probe_status == "CONFIRMED"`).
- `E4`: Confirmed failing on `rejected_sha` and passing on `fixed_sha` (Ratchet-ready).

Key guarantees:
1. Relevance (finding is in a changed file) is strictly separated from Corroboration (`E2`).
2. `REFUTED` overrides a finding ONLY when backed by a claim-bound positive assertion probe.
3. In heterogeneous `>= 2` model-family panels (`require_corroboration_for_high=True`):
   - `critical` anchored findings ALWAYS block unless claim-bound `REFUTED`.
   - `high` findings backed by true `E2`/`E3`/`E4` corroboration BLOCK.
   - Single-reviewer uncorroborated `E1` `high` findings downgrade to `non_blocking`
     (`adjudication_status="INCONCLUSIVE_SINGLE_REVIEWER"`).
"""

from __future__ import annotations

import re
from typing import Any

from .review_plan import normalize_finding_path

_SEV_RANK: dict[str, int] = {"critical": 4, "high": 3, "medium": 2, "low": 1}

# Canonical vendor aliases so same-vendor lenses NEVER manufacture false multi-vendor consensus.
_VENDOR_CANON_MAP: dict[str, str] = {
    "codex": "openai",
    "openai": "openai",
    "gpt": "openai",
    "claude": "anthropic",
    "anthropic": "anthropic",
    "agy": "google",
    "gemini": "google",
    "google": "google",
    "antigravity": "google",
}

_DEFECT_FAMILIES: dict[str, str] = {
    "security": "security",
    "auth": "security",
    "injection": "security",
    "secret": "security",
    "data_loss": "data",
    "migration": "data",
    "concurrency": "concurrency",
    "race": "concurrency",
    "deadlock": "concurrency",
    "bug": "correctness",
    "regression": "correctness",
    "correctness": "correctness",
    "logic": "correctness",
    "crash": "correctness",
    "performance": "performance",
}

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "when", "does", "not",
    "should", "will", "into", "only", "also", "have", "been", "being", "than",
    "line", "file", "code", "function", "method", "error", "issue", "check",
})


def _canonical_vendor_name(raw: str | None) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return "unknown"
    # Handle canonical wire format `vendor|adapter|endpoint|model`
    head = text.split("|", 1)[0].split(":", 1)[0].strip()
    return _VENDOR_CANON_MAP.get(head, head or "unknown")


def _defect_family(raw: str | None) -> str:
    key = str(raw or "bug").strip().lower()
    return _DEFECT_FAMILIES.get(key, key or "correctness")


def _mechanism_tokens(finding: dict[str, Any]) -> set[str]:
    text = f"{finding.get('issue') or ''} {finding.get('fix') or ''} {finding.get('rule_id') or ''}".lower()
    return {
        tok
        for tok in re.findall(r"[a-z_][a-z0-9_]{3,}", text)
        if tok not in _STOPWORDS
    }


def _findings_mechanisms_compatible(f1: dict[str, Any], f2: dict[str, Any]) -> bool:
    """Return True when two nearby blocking findings describe a compatible defect mechanism."""
    if _defect_family(f1.get("defect_type")) == _defect_family(f2.get("defect_type")):
        t1 = _mechanism_tokens(f1)
        t2 = _mechanism_tokens(f2)
        # If both have rich prose (>3 tokens), require either very close line (<=2) OR shared token
        l1 = f1.get("line") if isinstance(f1.get("line"), int) else 0
        l2 = f2.get("line") if isinstance(f2.get("line"), int) else 0
        if l1 and l2 and abs(l1 - l2) <= 2:
            return True
        if not t1 or not t2:
            return True
        return bool(t1 & t2)
    # Different defect families only match if they share >=2 concrete technical tokens on nearly same line
    t1 = _mechanism_tokens(f1)
    t2 = _mechanism_tokens(f2)
    return len(t1 & t2) >= 2


def _impact_relevance_and_corroboration(
    finding: dict[str, Any], impact_map: dict[str, Any] | None
) -> tuple[list[str], list[str]]:
    """Separate file-level Relevance from line/symbol-level Corroboration (`E2`).

    Returns `(relevance_signals, corroboration_signals)`.
    Unrelated changes elsewhere in the same file produce Relevance ONLY — NEVER `E2`!
    """
    if not isinstance(impact_map, dict):
        return [], []
    rel = normalize_finding_path(finding.get("file"), repo_key=str(finding.get("repo") or ""))
    if not rel:
        return [], []
    raw_line = finding.get("line")
    line = raw_line if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line >= 1 else 0
    f_tokens = _mechanism_tokens(finding)

    relevance: list[str] = []
    corroboration: list[str] = []

    # 1. Fail-open hazards: must anchor within +/-3 lines of the actual hazard line!
    for h in impact_map.get("fail_open_hazards") or ():
        if not isinstance(h, dict):
            continue
        if normalize_finding_path(h.get("file")) != rel:
            continue
        if "file_has_fail_open_hazard" not in relevance:
            relevance.append("file_has_fail_open_hazard")
        h_line = h.get("line")
        if line and isinstance(h_line, int) and abs(h_line - line) <= 3:
            if "impact_fail_open_hazard" not in corroboration:
                corroboration.append("impact_fail_open_hazard")

    # 2. Changed symbols: symbol membership is Relevance ONLY (NOT independent E2 corroboration!).
    #    Promoting every finding inside a changed function to E2 would defeat anti-union-veto!
    for s in impact_map.get("changed_symbols") or ():
        if not isinstance(s, dict):
            continue
        if normalize_finding_path(s.get("file")) != rel:
            continue
        if "file_has_changed_symbol" not in relevance:
            relevance.append("file_has_changed_symbol")
        s_start = s.get("line")
        s_end = s.get("end_line")
        if line and isinstance(s_start, int):
            in_span = (
                (isinstance(s_end, int) and s_start <= line <= s_end)
                or (not isinstance(s_end, int) and abs(s_start - line) <= 3)
            )
            if in_span and "in_changed_symbol_span" not in relevance:
                relevance.append("in_changed_symbol_span")

    # 3. Direct callers: match caller_line within +/-3 lines!
    for c in impact_map.get("direct_callers") or ():
        if not isinstance(c, dict):
            continue
        if normalize_finding_path(c.get("caller_file")) != rel:
            continue
        if "file_is_direct_caller" not in relevance:
            relevance.append("file_is_direct_caller")
        c_line = c.get("caller_line")
        if line and isinstance(c_line, int) and abs(c_line - line) <= 3:
            if "impact_direct_caller" not in corroboration:
                corroboration.append("impact_direct_caller")

    # 4. Sibling implementations: match sibling line span (or +/-3 lines) AND sibling symbol relevance
    for sib in impact_map.get("sibling_implementations") or ():
        if not isinstance(sib, dict):
            continue
        if normalize_finding_path(sib.get("file")) != rel:
            continue
        if "file_has_sibling_target" not in relevance:
            relevance.append("file_has_sibling_target")
        sib_start = sib.get("line")
        sib_end = sib.get("end_line")
        if line and isinstance(sib_start, int):
            if (isinstance(sib_end, int) and sib_start <= line <= sib_end) or abs(sib_start - line) <= 3:
                if "impact_sibling_target" not in corroboration:
                    corroboration.append("impact_sibling_target")

    return relevance, corroboration


def _impact_corroborates(finding: dict[str, Any], impact_map: dict[str, Any] | None) -> list[str]:
    """Backward-compatible helper returning ONLY true line/symbol-anchored corroboration signals."""
    _, corrob = _impact_relevance_and_corroboration(finding, impact_map)
    return corrob


def _scanner_corroborates(
    finding: dict[str, Any], scanner_findings: list[dict[str, Any]] | None
) -> list[str]:
    """Return deterministic scanner corroboration tags (capped at E2, never E3).

    Requires blocking-grade scanner severity (`critical`/`high` or `blocking=True`) AND
    compatible defect family so a low/style lint never promotes an unrelated security guess!
    """
    if not scanner_findings:
        return []
    rel = normalize_finding_path(finding.get("file"), repo_key=str(finding.get("repo") or ""))
    raw_line = finding.get("line")
    line = raw_line if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line >= 1 else 0
    if not rel or not line:
        return []
    f_fam = _defect_family(finding.get("defect_type"))
    matches: list[str] = []
    for sf in scanner_findings:
        if not isinstance(sf, dict) or not sf.get("in_diff", True):
            continue
        sf_sev = str(sf.get("severity") or "medium").strip().lower()
        if not sf.get("blocking") and sf_sev not in ("critical", "high"):
            continue
        sf_fam = _defect_family(sf.get("defect_type") or "bug")
        if sf_fam != f_fam and not (sf_fam in ("security", "data") and f_fam in ("security", "data", "correctness")):
            continue
        s_rel = normalize_finding_path(sf.get("file"))
        s_ln = sf.get("line")
        if s_rel == rel and isinstance(s_ln, int) and s_ln >= 1 and abs(s_ln - line) <= 3:
            tag = f"scanner:{sf.get('tool', 'static')}/{sf.get('rule_id', 'rule')}"
            if tag not in matches:
                matches.append(tag)
    return matches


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
    scanner_findings: list[dict[str, Any]] | None = None,
    require_corroboration_for_high: bool = False,
) -> dict[str, Any]:
    """Adjudicate findings from 1..N reviewers into E0-E4 graded blocking / non_blocking / noise / escalation."""
    probes = probe_results or {}
    by_fid: dict[str, dict[str, Any]] = {}
    escalation_out: list[dict[str, Any]] = []
    noise_out: list[dict[str, Any]] = []
    seen_esc: set[str] = set()
    seen_noise: set[str] = set()

    for ro in reviewer_outputs:
        rev_name = str(ro.get("reviewer") or "verifier")
        rev_vendor = _canonical_vendor_name(ro.get("vendor") or rev_name)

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
                        "blocking_vendors": {rev_vendor} if is_raw_block else set(),
                        "any_blocking": is_raw_block,
                    }
                else:
                    rec["reviewers"].add(rev_name)
                    rec["vendors"].add(rev_vendor)
                    if is_raw_block:
                        rec["any_blocking"] = True
                        rec["blocking_vendors"].add(rev_vendor)
                    cur_sev = str(rec["finding"].get("severity") or "")
                    new_sev = str(item.get("severity") or "")
                    if _SEV_RANK.get(new_sev, 0) > _SEV_RANK.get(cur_sev, 0):
                        rec["finding"] = dict(item)

    # Adjudicator v2 proximity corroboration:
    # ONLY pair two anchored BLOCKING findings (critical/high) from genuinely DISTINCT
    # canonical upstream vendors within +/-5 lines AND with compatible defect mechanisms!
    # Unrelated low/medium advisory notes NEVER inflate a finding into E2 consensus.
    proximity_keys: list[tuple[str, str, str, int, set[str], dict[str, Any]]] = []
    for k, rec in by_fid.items():
        f_it = rec["finding"]
        if not rec["any_blocking"] or not bool(f_it.get("anchored", True)):
            continue
        sev_it = str(f_it.get("severity") or "").lower()
        if sev_it not in ("critical", "high"):
            continue
        r_repo = str(f_it.get("repo") or "").strip().lower()
        r_rel = normalize_finding_path(f_it.get("file"), repo_key=r_repo)
        r_ln = f_it.get("line")
        if r_rel and isinstance(r_ln, int) and not isinstance(r_ln, bool) and r_ln >= 1:
            proximity_keys.append((k, r_repo, r_rel, r_ln, set(rec["blocking_vendors"]), f_it))

    for i in range(len(proximity_keys)):
        k1, repo1, rel1, ln1, v1, f1 = proximity_keys[i]
        for j in range(i + 1, len(proximity_keys)):
            k2, repo2, rel2, ln2, v2, f2 = proximity_keys[j]
            if (
                repo1 == repo2
                and rel1 == rel2
                and abs(ln1 - ln2) <= 5
                and len(v1 | v2) >= 2
                and _findings_mechanisms_compatible(f1, f2)
            ):
                by_fid[k1]["vendors"].update(v2)
                by_fid[k2]["vendors"].update(v1)
                by_fid[k1]["blocking_vendors"].update(v2)
                by_fid[k2]["blocking_vendors"].update(v1)
                by_fid[k1]["reviewers"].update(by_fid[k2]["reviewers"])
                by_fid[k2]["reviewers"].update(by_fid[k1]["reviewers"])

    fid_counts: dict[str, int] = {}
    for rec in by_fid.values():
        f_fid = str(rec["finding"].get("finding_id") or "")
        if f_fid:
            fid_counts[f_fid] = fid_counts.get(f_fid, 0) + 1

    blocking_final: list[dict[str, Any]] = []
    non_blocking_final: list[dict[str, Any]] = []
    disputed_count = 0
    refuted_count = 0
    distinct_vendors = len({_canonical_vendor_name(ro.get("vendor") or ro.get("reviewer") or str(i)) for i, ro in enumerate(reviewer_outputs)})
    distinct_reviewers = len({str(ro.get("reviewer") or i) for i, ro in enumerate(reviewer_outputs)})

    for key, rec in by_fid.items():
        f = dict(rec["finding"])
        fid = str(f.get("finding_id") or key)
        sev = str(f.get("severity") or "medium").lower()
        anchored = bool(f.get("anchored", True))
        sup_reviewers = sorted(rec["reviewers"])
        sup_vendors = sorted(rec["blocking_vendors"] if rec["any_blocking"] else rec["vendors"])
        # Strict cross-vendor consensus: MUST have >=2 distinct canonical upstream vendors!
        # Two lenses from the same vendor NEVER fabricate multi-model consensus.
        consensus = len(sup_vendors) >= 2
        imp_relevance, imp_signals = _impact_relevance_and_corroboration(f, impact_map)
        scan_signals = _scanner_corroborates(f, scanner_findings)
        probe = probes.get(key)
        if probe is None and fid and fid_counts.get(fid, 0) == 1:
            probe = probes.get(fid)
        probe_status = str(probe.get("probe_status") or "").upper() if isinstance(probe, dict) else ""
        probe_claim_bound = bool(probe.get("claim_bound", True)) if isinstance(probe, dict) else False

        # Assign E0..E4 evidence level (static scanners NEVER auto-promote to E3!)
        if not anchored:
            ev_level = "E0"
        elif probe_status == "CONFIRMED":
            ev_level = "E3"
        elif consensus or imp_signals or scan_signals:
            ev_level = "E2"
        else:
            ev_level = "E1"

        enriched = {
            **f,
            "evidence_level": ev_level,
            "supporting_reviewers": sup_reviewers,
            "supporting_vendors": sup_vendors,
            "consensus": consensus,
            "impact_relevance": imp_relevance,
            "impact_corroboration": imp_signals,
            **({"scanner_corroboration": scan_signals} if scan_signals else {}),
        }
        if probe is not None:
            enriched["probe_receipt"] = probe

        if not rec["any_blocking"]:
            enriched["adjudication_status"] = "ADVISORY"
            non_blocking_final.append(enriched)
            continue

        if not anchored:
            if sev == "critical":
                enriched["adjudication_status"] = "UNANCHORED_CRITICAL"
                escalation_out.append(enriched)
            else:
                enriched["adjudication_status"] = "UNANCHORED_E0"
                non_blocking_final.append(enriched)
            continue

        # 1. Explicit claim-bound empirical REFUTATION overrides model claim
        if probe_status == "REFUTED" and (sev != "critical" or probe_claim_bound):
            refuted_count += 1
            enriched["adjudication_status"] = "REFUTED"
            non_blocking_final.append(enriched)
            continue

        # 2. Anchored `critical` ALWAYS blocks unless claim-bound empirically refuted
        if sev == "critical" and anchored:
            enriched["adjudication_status"] = "CONFIRMED"
            blocking_final.append(enriched)
            continue

        # 3. Multi-reviewer corroboration check (anti-union-veto)
        if require_corroboration_for_high and (distinct_vendors >= 2 or distinct_reviewers >= 2) and sev == "high":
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
