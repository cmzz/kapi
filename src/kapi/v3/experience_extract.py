"""Deterministic-first, evidence-bound project experience extraction.

Extracts compact, project-specific experiences ONLY from:
1. Verified before/after repairs (an independent Oracle rejection followed by a
   verified fix on the same base commit within a valid delivered goal), or
2. Confirmed ``kapi goal challenge`` improvements with zero regressions.

Trivial first-pass successes never trigger extraction. Raw transcripts, secrets,
emails, absolute local paths, and unanchored generic advice are rejected.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import posixpath
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

from .. import _io
from .. import _legacy
from . import capabilities, contracts, remember

MAX_EXTRACTION_USD = 0.25
MAX_CARD_TOKENS = 400
# At <= 800 UTF-8 bytes, worst-case 2 bytes/token guarantees <= 400 BPE tokens.
MAX_CARD_BYTES = 800

EXPERIENCE_KINDS = (
    "failure_pattern",
    "repair_procedure",
    "project_invariant",
    "regression_example",
)

MODEL_EDITABLE_FIELDS = frozenset(
    {"domain", "trigger", "failure_signature", "invariant", "remedy", "applicability"}
)

CANONICAL_DIGEST_KEYS = (
    "project",
    "role",
    "config",
    "kind",
    "family",
    "domain",
    "write_scopes",
    "scenario_ids",
    "components",
    "failed_checks",
    "signature_tokens",
    "trigger",
    "failure_signature",
    "invariant",
    "remedy",
    "counterexample",
    "applicability",
    "source_ids",
    "goal_ids",
    "source_task_shas",
    "capability_binding",
    "body",
    "evidence_refs",
)

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"(?i)\b(?:api[_-]?key|secret|password|passwd|token|access[_-]?key)\s*[:=]\s*[^\s,;\"')]+"),
    re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"https?://[^\s/@]+:[^\s/@]+@[^\s]+"),
    re.compile(r"(?:/Users/|/home/|C:\\Users\\)[^\s\"'`]+"),
    re.compile(r"\b[0-9a-fA-F]{32,64}\b"),
)
_SAFE_CHECK_ID_RE = re.compile(r"^[A-Za-z0-9_.:/\-]{1,64}$")
_APPROVED_REJECTION_CODES = frozenset(
    {
        "oracle_failed",
        "scenario_failed",
        "metric_below_target",
        "metric_above_target",
        "metric_missing",
        "metric_regression",
        "no_changes_committed",
        "scope_exceeded",
        "protected_file_tampered",
        "test_tampering_detected",
        "contract_snapshot_tampered",
        "oracle_timeout",
        "worker_timeout",
        "evidence_review_rejected",
        "cli_capability_check_failed",
        "cli_capability_not_invoked",
        "effect_without_durable_intent",
        "duplicate_durable_effect",
        "orphan_receipt_binding",
        "unresolved_pending_intents",
        "effect_before_intent",
        "receipt_before_effect",
        "revoked_operation_executed",
        "event_ledger_mismatch",
        "unexpected_request_effect",
        "empty_committed_stream",
        "duplicate_sequence_committed",
        "missing_sequence_gap",
        "out_of_order_commit",
        "unhandled_truncated_tail",
        "discontinuous_transition_chain",
        "illegal_state_regression",
        "withdrawn_source_cited",
        "dangling_evidence_reference",
        "out_of_scope_modification",
        "lost_records_on_migration",
        "unexpected_extra_records_on_migration",
    }
)
_STRUCTURED_CATEGORY_DESCRIPTORS: dict[str, tuple[str, str]] = {
    "recovery": (
        "durable recovery intent, receipt replay, and idempotent restart",
        "persist durable outbox intent before side effects and reconcile pending receipts on restart or replay",
    ),
    "regression": (
        "regression reproduction, baseline control, and targeted replay",
        "isolate failing check against baseline control and verify zero regression across replay checks",
    ),
    "migration": (
        "schema migration, upgrade backfill, and rollback conservation",
        "preserve record conservation across upgrade, second startup, and rollback verification",
    ),
    "scoped-change": (
        "bounded contract modification and stage check verification",
        "keep modifications strictly within authorized paths and replay all bound scenario checks",
    ),
}
_RESERVED_TOP_DIRS = {".git", ".kapi", _legacy.LEGACY_HOME_DIRNAME, "__pycache__", ".venv", "node_modules"}
_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}")
_HEX_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def estimate_tokens(text: str) -> int:
    """Conservative BPE upper bound across ASCII words, punctuation runs, and multi-byte UTF-8."""
    if not text:
        return 0
    utf8_floor = math.ceil(len(text.encode("utf-8")) / 2.5)
    total = 0
    for m in re.finditer(r"[A-Za-z]+|[0-9]+|\s+|[\x21-\x2f\x3a-\x40\x5b-\x60\x7b-\x7e]+|[^\x00-\x7f]+", text):
        seg = m.group(0)
        first = seg[0]
        if first.isascii() and first.isalnum():
            total += math.ceil(len(seg) / 3.0)
        elif first.isascii() and first.isspace():
            if len(seg) > 1:
                total += math.ceil((len(seg) - 1) / 2.0)
        elif first.isascii():
            # Count every punctuation char conservatively (merging only identical repeated pairs like `--` or `**`)
            runs = sum(1 for idx, ch in enumerate(seg) if idx == 0 or ch != seg[idx - 1])
            total += max(runs, math.ceil(len(seg) / 2.0))
        else:
            total += math.ceil(len(seg.encode("utf-8")) / 1.5)
    return max(1, utf8_floor, total)


def _contains_sensitive_marker(text: str) -> bool:
    if "@" in text or any(ord(c) < 32 or ord(c) == 127 for c in text):
        return True
    return any(pat.search(text) is not None for pat in _SECRET_PATTERNS)


def normalize_write_scopes(scopes: list[str] | tuple[str, ...]) -> list[str]:
    """Losslessly validate and deduplicate safe, privacy-clean repo-relative POSIX write scopes."""
    reserved_lower = {d.casefold() for d in _RESERVED_TOP_DIRS}
    cleaned: set[str] = set()
    for raw in scopes or []:
        if not isinstance(raw, str) or _io.has_lone_surrogate(raw):
            continue
        if (
            not raw
            or raw != raw.strip()
            or "\\" in raw
            or raw.startswith("/")
            or raw.endswith("/")
            or ":" in raw
            or _contains_sensitive_marker(raw)
        ):
            continue
        parts = raw.split("/")
        if any(not p or p in (".", "..") for p in parts):
            continue
        if any(p.casefold() == ".git" for p in parts) or parts[0].casefold() in reserved_lower:
            continue
        cleaned.add(raw)
    return sorted(cleaned)


def validate_lossless_write_scopes(scopes: Any) -> list[str] | None:
    """Return sorted deduplicated scopes iff every input element is a lossless valid POSIX scope."""
    if not isinstance(scopes, (list, tuple)):
        return None
    for item in scopes:
        if not isinstance(item, str) or normalize_write_scopes([item]) != [item]:
            return None
    return sorted(set(scopes))


def validate_declared_task_scopes(scopes: Any) -> list[str] | None:
    """Validate lossless POSIX task/contract write_scopes while permitting canonical root wildcard ``'.'``."""
    if not isinstance(scopes, (list, tuple)):
        return None
    cleaned: set[str] = set()
    for item in scopes:
        if not isinstance(item, str):
            return None
        if item == ".":
            cleaned.add(".")
            continue
        if validate_lossless_write_scopes([item]) != [item]:
            return None
        cleaned.add(item)
    return sorted(cleaned)


def sanitize_claim_text(text: str, *, max_len: int = 180) -> str:
    """Strip secrets, emails, local paths, hex tokens, and control chars."""
    if not isinstance(text, str):
        return ""
    if _io.has_lone_surrogate(text):
        text = _io.escape_lone_surrogates(text)
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[redacted]", out)
    out = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", " ", out)
    out = re.sub(r"\s+", " ", out).strip()
    if len(out) > max_len:
        out = out[: max_len - 1].rstrip() + "…"
    return out


def extract_domain_tokens(*texts: str) -> list[str]:
    """Extract normalized domain/component keywords excluding trivial stopwords."""
    stop = {
        "the", "and", "for", "with", "from", "that", "this", "into", "when", "then",
        "fix", "add", "update", "change", "task", "goal", "code", "file", "test",
        "true", "false", "none", "null", "redacted",
    }
    found: set[str] = set()
    for t in texts:
        if not isinstance(t, str):
            continue
        for tok in _TOKEN_RE.findall(t.casefold()):
            if len(tok) >= 2 and tok not in stop and not tok.isdigit():
                found.add(tok)
    return sorted(found)[:24]


def _git_raw_changed_paths(repo_root: str, old_sha: str, new_sha: str) -> list[str] | None:
    if not old_sha or not new_sha or old_sha == new_sha:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", repo_root, "diff", "--no-renames", "--name-only", "-z", old_sha, new_sha, "--"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        out: list[str] = []
        for entry in proc.stdout.split(b"\x00"):
            if not entry:
                continue
            out.append(entry.decode("utf-8", errors="strict"))
        return out
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None


def _git_changed_paths(repo_root: str, old_sha: str, new_sha: str) -> list[str]:
    raw = _git_raw_changed_paths(repo_root, old_sha, new_sha)
    if not raw:
        return []
    return normalize_write_scopes(raw)


def _clean_structured_check_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or _contains_sensitive_marker(s) or not _SAFE_CHECK_ID_RE.fullmatch(s):
        return None
    return s


def _clean_approved_rejection_code(raw: Any) -> str | None:
    """Allow ONLY known Kapi/capability machine rejection codes — never arbitrary free-form tokens."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s in _APPROVED_REJECTION_CODES:
        return s
    for prefix in ("tool_failed:", "tool_incomplete:"):
        if s.startswith(prefix):
            tail = s[len(prefix) :].strip()
            if tail in _APPROVED_REJECTION_CODES:
                return f"{prefix}{tail}"
    return None


def _extract_failed_checks(receipt: dict[str, Any]) -> list[str]:
    failed: list[str] = []
    scenarios = receipt.get("scenarios")
    if isinstance(scenarios, dict):
        for k, v in sorted(scenarios.items()):
            if v is False or (isinstance(v, dict) and v.get("passed") is False):
                cid = _clean_structured_check_id(str(k))
                if cid:
                    failed.append(cid)
    checks = receipt.get("checks")
    if isinstance(checks, dict):
        for k, v in sorted(checks.items()):
            if v is False:
                cid = _clean_structured_check_id(str(k))
                if cid:
                    failed.append(cid)
    elif isinstance(checks, list):
        for item in checks:
            if isinstance(item, dict) and item.get("passed") is False and item.get("id"):
                cid = _clean_structured_check_id(str(item["id"]))
                if cid:
                    failed.append(cid)
    reason = receipt.get("rejection_reason") or receipt.get("reason")
    cid_reason = _clean_approved_rejection_code(reason)
    if cid_reason:
        failed.append(cid_reason)
    return sorted(set(failed))[:8]


def _normalize_capability_binding(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or not {"capability", "spec"} <= set(raw) or not set(raw) <= {"capability", "spec", "observation_file"}:
        raise ValueError("invalid_capability_binding")
    cap_name = raw.get("capability")
    spec = raw.get("spec")
    if not isinstance(cap_name, str) or cap_name not in capabilities.REGISTRY or not isinstance(spec, dict):
        raise ValueError("invalid_capability_binding")
    # Dry-run empty payload to verify spec schema validity immediately
    capabilities.REGISTRY[cap_name](spec, {"expected_requests": ["probe"]} if cap_name == "recovery.ledger.v1" else {})
    out: dict[str, Any] = {
        "capability": cap_name,
        "spec": json.loads(json.dumps(spec, sort_keys=True, allow_nan=False)),
    }
    if raw.get("observation_file") is not None:
        obs_raw = raw["observation_file"]
        if not isinstance(obs_raw, str):
            raise ValueError("invalid_capability_binding")
        norm_obs = normalize_write_scopes([obs_raw])
        if len(norm_obs) != 1:
            raise ValueError("invalid_capability_binding")
        out["observation_file"] = norm_obs[0]
    return out


def render_experience_card(record: dict[str, Any]) -> str:
    """Render a compact, project-specific Markdown card strictly <= 400 tokens (<= 800 UTF-8 bytes)."""
    raw_scopes = ", ".join(record["write_scopes"][:4]) or "scoped-module"
    raw_scenarios = ", ".join(record["scenario_ids"][:3])
    raw_skips = ", ".join(record["applicability"]["excludes"][:3])

    def _clip(val: str, lim: int, tok_lim: int | None = None) -> str:
        t_cap = tok_lim if tok_lim is not None else lim
        out = val if len(val) <= lim else (val[: max(1, lim - 1)].rstrip() + "…")
        while len(out) > 1 and estimate_tokens(out) > t_cap:
            base_s = out[:-1] if out.endswith("…") else out
            if len(base_s) <= 1:
                return "…"
            out = base_s[:-1].rstrip() + "…"
        return out

    def _assemble(trig: str, fail: str, inv: str, rem: str, *, sc_lim: int, sn_lim: int, dom_lim: int, sk_lim: int) -> str:
        scopes_s = _clip(raw_scopes, sc_lim, sc_lim)
        scenarios_s = _clip(raw_scenarios, sn_lim, sn_lim) if raw_scenarios else ""
        dom_s = _clip(str(record["domain"]), dom_lim, dom_lim)
        skips_s = _clip(raw_skips, sk_lim, sk_lim)
        lines = [
            f"### Project Experience · {dom_s} ({record['kind']})",
            f"- **Paths**: `{scopes_s}`" + (f" · **Scenarios**: `{scenarios_s}`" if scenarios_s else ""),
            f"- **Trigger**: {trig}",
            f"- **Failure**: {fail}",
            f"- **Invariant**: {inv}",
            f"- **Remedy**: {rem}",
            f"- **Skip**: {skips_s}",
            f"- **Evidence**: `{record['evidence_refs'][0][:16]}`",
        ]
        return "\n".join(lines) + "\n"

    # Reserve headroom (<= 590 bytes and <= 300 tokens) so optional skill_tool + --dispatch + stdin hint fits <= 800 bytes / <= 400 tokens!
    max_base_bytes = 590
    max_base_tokens = 300
    card = _assemble(
        record["trigger"],
        record["failure_signature"],
        record["invariant"],
        record["remedy"],
        sc_lim=140,
        sn_lim=110,
        dom_lim=56,
        sk_lim=96,
    )
    if len(card.encode("utf-8")) <= max_base_bytes and estimate_tokens(card) <= max_base_tokens:
        return card
    for prose_lim, sc_lim, sn_lim, dom_lim, sk_lim in (
        (90, 110, 84, 48, 84),
        (68, 84, 64, 40, 72),
        (48, 60, 44, 32, 56),
        (32, 42, 30, 24, 42),
        (20, 28, 20, 18, 30),
        (12, 16, 12, 12, 18),
    ):
        card = _assemble(
            _clip(record["trigger"], prose_lim, prose_lim),
            _clip(record["failure_signature"], prose_lim, prose_lim),
            _clip(record["invariant"], prose_lim, prose_lim),
            _clip(record["remedy"], prose_lim, prose_lim),
            sc_lim=sc_lim,
            sn_lim=sn_lim,
            dom_lim=dom_lim,
            sk_lim=sk_lim,
        )
        if len(card.encode("utf-8")) <= max_base_bytes and estimate_tokens(card) <= max_base_tokens:
            return card
    raise ValueError("experience_card_too_large")


def effective_experience_body(
    record: dict[str, Any],
    *,
    deployed_mode: str = "skill",
    dispatch_id: str | None = None,
) -> str:
    """Return the exact prompt body for ``skill`` or ``skill_tool`` deployment, strictly <= 400 tokens / 800 bytes."""
    base = str(record["body"])
    if deployed_mode != "skill_tool":
        if len(base.encode("utf-8")) > MAX_CARD_BYTES or estimate_tokens(base) > MAX_CARD_TOKENS:
            raise ValueError("experience_card_too_large")
        return base
    cap = record.get("capability_binding")
    if not isinstance(cap, dict):
        raise ValueError("skill_tool_requires_capability_binding")
    if dispatch_id is not None and (not isinstance(dispatch_id, str) or len(dispatch_id) > 80):
        raise ValueError("experience_card_too_large")
    disp_arg = f" --dispatch {dispatch_id}" if dispatch_id else ""
    obs_hint = (
        f"; pipe JSON from `{cap['observation_file']}` on stdin"
        if cap.get("observation_file")
        else "; pipe observation JSON on stdin"
    )
    candidates_rendered = (
        base
        + f"- **Diagnostic Tool**: `{cap['capability']}` "
        + f"(`kapi learn check-capability --repo . --experience {record['id']}{disp_arg}`){obs_hint}\n",
        base
        + f"- **Diagnostic Tool**: `{cap['capability']}` "
        + f"(`kapi learn check-capability --repo . --experience {record['id']}{disp_arg}`) (JSON on stdin)\n",
        base
        + f"- **Tool**: `{cap['capability']}` "
        + f"(`kapi learn check-capability --repo . --experience {record['id']}{disp_arg}`) (JSON on stdin)\n",
        base
        + f"- **Tool**: `{cap['capability']}` "
        + f"(`kapi learn check-capability --experience {record['id']}{disp_arg}`) (JSON on stdin)\n",
        base
        + f"- (`kapi learn check-capability --experience {record['id']}{disp_arg}`) (JSON on stdin)\n",
        base
        + f"- (`kapi learn check-capability --experience {record['id']}{disp_arg}`) (stdin JSON)\n",
    )
    combined = candidates_rendered[-1]
    for cand_r in candidates_rendered:
        if len(cand_r.encode("utf-8")) <= MAX_CARD_BYTES and estimate_tokens(cand_r) <= MAX_CARD_TOKENS:
            combined = cand_r
            break
    if len(combined.encode("utf-8")) > MAX_CARD_BYTES or estimate_tokens(combined) > MAX_CARD_TOKENS:
        raise ValueError("experience_card_too_large")
    return combined


def _extract_counterexample_shas(payload: dict[str, Any]) -> dict[str, str | None]:
    nested = payload.get("counterexample") if isinstance(payload.get("counterexample"), dict) else {}
    out: dict[str, str | None] = {}
    for key in ("rejected_sha", "verified_sha", "base_sha"):
        val = nested.get(key) if nested.get(key) is not None else payload.get(key)
        if val is None:
            out[key] = None
        elif isinstance(val, str) and _HEX_SHA_RE.fullmatch(val):
            out[key] = val
        else:
            raise ValueError(f"invalid_counterexample_{key}")
    return out


def merge_model_extraction(
    deterministic_record: dict[str, Any],
    model_output: dict[str, Any],
) -> dict[str, Any]:
    """Allowlist ONLY prose fields from model extraction; provenance stays immutable."""
    if not isinstance(deterministic_record, dict) or not isinstance(model_output, dict):
        raise ValueError("invalid_model_extraction_output")
    if set(model_output) - MODEL_EDITABLE_FIELDS:
        raise ValueError("model_extraction_attempted_provenance_override")
    provenance_snapshot = {
        k: copy.deepcopy(v)
        for k, v in deterministic_record.items()
        if k not in MODEL_EDITABLE_FIELDS
    }
    merged = copy.deepcopy(deterministic_record)
    for key in MODEL_EDITABLE_FIELDS:
        if key in model_output:
            merged[key] = copy.deepcopy(model_output[key])
    for pk, pv in provenance_snapshot.items():
        if merged.get(pk) != pv:
            raise ValueError("model_extraction_attempted_provenance_override")
    return merged


def validate_experience_payload(
    payload: dict[str, Any],
    *,
    allowed_evidence_refs: set[str],
) -> dict[str, Any]:
    """Enforce evidence traceability, authentic project anchoring, privacy, and token bounds."""
    if not isinstance(payload, dict):
        raise ValueError("invalid_experience_payload")
    kind = payload.get("kind")
    if kind not in EXPERIENCE_KINDS:
        raise ValueError("invalid_experience_kind")
    role = payload.get("role")
    if role not in ("worker", "planner"):
        raise ValueError("invalid_experience_role")

    raw_decl_payload = payload.get("declared_write_scopes") if "declared_write_scopes" in payload else []
    raw_scopes_payload = payload.get("write_scopes") if "write_scopes" in payload else []
    declared_scopes = validate_declared_task_scopes(raw_decl_payload if raw_decl_payload is not None else [])
    scopes = validate_lossless_write_scopes(raw_scopes_payload if raw_scopes_payload is not None else [])
    if declared_scopes is None or scopes is None:
        raise ValueError("invalid_experience_write_scopes")
    scenarios = sorted(
        {
            sanitize_claim_text(str(s), max_len=80)
            for s in (payload.get("scenario_ids") or [])
            if isinstance(s, str) and s.strip() and not _contains_sensitive_marker(s)
        }
    )
    if not scopes and not scenarios:
        raise ValueError("missing_project_anchor")

    refs = sorted(
        {
            str(r)
            for r in (payload.get("evidence_refs") or [])
            if isinstance(r, str) and re.fullmatch(r"[0-9a-f]{64}", r)
        }
    )
    if not refs or not set(refs) <= allowed_evidence_refs:
        raise ValueError("unverified_evidence_reference")

    domain = sanitize_claim_text(str(payload.get("domain") or ""), max_len=56)
    trigger = sanitize_claim_text(str(payload.get("trigger") or ""), max_len=140)
    failure_sig = sanitize_claim_text(str(payload.get("failure_signature") or ""), max_len=140)
    invariant = sanitize_claim_text(str(payload.get("invariant") or ""), max_len=150)
    remedy = sanitize_claim_text(str(payload.get("remedy") or ""), max_len=160)
    if not all((domain, trigger, failure_sig, invariant, remedy)):
        raise ValueError("incomplete_experience_fields")

    failed_checks = sorted(
        {
            sanitize_claim_text(str(c), max_len=64)
            for c in (payload.get("failed_checks") or [])
            if isinstance(c, str) and c.strip() and sanitize_claim_text(str(c), max_len=64) != "[redacted]"
        }
    )[:8]

    # Reject unanchored boilerplate rather than manufacturing a fake prefix!
    specificity_corpus = " ".join([domain, trigger, failure_sig, invariant, remedy]).casefold()
    anchor_stems = (
        {Path(p).stem.casefold() for p in scopes if Path(p).stem}
        | {s.casefold() for s in scenarios}
        | {c.casefold() for c in failed_checks}
    )
    if not anchor_stems or not any(
        stem in specificity_corpus
        or any(len(tok) >= 3 and tok in specificity_corpus for tok in _TOKEN_RE.findall(stem))
        for stem in anchor_stems
    ):
        raise ValueError("generic_unanchored_experience")

    raw_app = payload.get("applicability") or {}
    if not isinstance(raw_app, dict):
        raise ValueError("invalid_experience_applicability")
    requires = sorted(
        {
            sanitize_claim_text(str(x), max_len=64)
            for x in (raw_app.get("requires") or [])
            if isinstance(x, str) and x.strip()
        }
    )[:8]
    excludes = sorted(
        {
            sanitize_claim_text(str(x), max_len=64)
            for x in (
                raw_app.get("excludes")
                or ["read_only_inspection", "verifier_or_judge_role", "unrelated_write_scopes"]
            )
            if isinstance(x, str) and x.strip()
        }
    )[:8]
    if "read_only_inspection" not in excludes:
        excludes = sorted({*excludes, "read_only_inspection"})

    counterexample = _extract_counterexample_shas(payload)
    cap_binding = _normalize_capability_binding(payload.get("capability_binding"))
    deployed_mode = str(payload.get("deployed_mode") or "skill")
    if deployed_mode not in ("skill", "skill_tool"):
        raise ValueError("invalid_deployed_mode")
    if deployed_mode == "skill_tool" and cap_binding is None:
        raise ValueError("skill_tool_requires_capability_binding")
    if role == "planner" and (cap_binding is not None or deployed_mode == "skill_tool"):
        raise ValueError("planner_role_forbids_capability_binding")

    source_task_shas = sorted(
        {
            str(h)
            for h in (payload.get("source_task_shas") or [])
            if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h)
        }
    )
    components = sorted(
        {
            tok
            for p in scopes
            for part in p.split("/")
            for tok in _TOKEN_RE.findall(Path(part).stem.casefold())
            if len(tok) >= 2
        }
    )
    signature_tokens = extract_domain_tokens(
        domain,
        trigger,
        failure_sig,
        invariant,
        remedy,
        " ".join(scenarios),
        " ".join(failed_checks),
    )

    project_root = str(Path(payload["project"]).resolve())
    config_fp = str(payload["config"])
    family = contracts.digest(
        [
            project_root,
            role,
            config_fp,
            kind,
            scopes,
            scenarios,
        ]
    )

    normalized: dict[str, Any] = {
        "schema": 1,
        "project": project_root,
        "role": role,
        "config": config_fp,
        "kind": kind,
        "family": family,
        "domain": domain,
        "declared_write_scopes": declared_scopes,
        "write_scopes": scopes,
        "scenario_ids": scenarios,
        "components": components,
        "failed_checks": failed_checks,
        "signature_tokens": signature_tokens,
        "trigger": trigger,
        "failure_signature": failure_sig,
        "invariant": invariant,
        "remedy": remedy,
        "counterexample": counterexample,
        "applicability": {
            "requires": requires,
            "excludes": excludes,
        },
        "source_ids": sorted({str(s) for s in (payload.get("source_ids") or []) if s}),
        "goal_ids": sorted({str(g) for g in (payload.get("goal_ids") or []) if g}),
        "source_task_shas": source_task_shas,
        "capability_binding": cap_binding,
        "deployed_mode": deployed_mode,
        "evidence_refs": refs,
    }
    body = render_experience_card(normalized)
    if len(body.encode("utf-8")) > MAX_CARD_BYTES or estimate_tokens(body) > MAX_CARD_TOKENS:
        raise ValueError("experience_card_too_large")
    normalized["body"] = body
    normalized["token_estimate"] = estimate_tokens(body)
    normalized["id"] = contracts.digest({k: normalized[k] for k in CANONICAL_DIGEST_KEYS})
    if cap_binding is not None:
        # Guarantee deployed `skill_tool` body + max production dispatch ID also fits <= 400 tokens / 800 bytes!
        effective_experience_body(
            normalized,
            deployed_mode="skill_tool",
            dispatch_id="att-" + ("0" * 40),
        )
    return normalized


def public_experience_view(record: dict[str, Any]) -> dict[str, Any]:
    """Privacy-safe summary view for CLI output (omits internal repo paths, goal IDs, and raw source text)."""
    cap = record.get("capability_binding")
    return {
        "id": record["id"],
        "family": record.get("family"),
        "kind": record.get("kind"),
        "domain": record.get("domain"),
        "role": record.get("role"),
        "state": record.get("state"),
        "canary_percent": int(record.get("canary_percent") or 0),
        "deployed_mode": record.get("deployed_mode", "skill"),
        "capability": cap["capability"] if isinstance(cap, dict) else None,
        "write_scopes": list(record.get("write_scopes") or []),
        "scenario_ids": list(record.get("scenario_ids") or []),
        "token_estimate": int(record.get("token_estimate") or 0),
        "evidence_count": len(record.get("evidence_refs") or []),
        "parent": record.get("parent"),
        "reason": record.get("reason"),
        "created": record.get("created"),
        "activated": record.get("activated"),
    }


def build_deterministic_experience(
    *,
    repo_root: str,
    role: str,
    config: str,
    source: dict[str, Any],
    task_row: dict[str, Any],
    rejected_attempt: dict[str, Any] | None,
    challenge_pair: dict[str, Any] | None,
    capability_binding: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Deterministically build a structured experience from a verified repair or challenge diff."""
    from . import skill_trial

    if (
        rejected_attempt is not None
        and challenge_pair is not None
        and rejected_attempt.get("candidate_commit") != challenge_pair.get("base_sha")
    ):
        raise ValueError("mixed_counterexample_evidence")
    raw_declared = task_row.get("write_scopes") if task_row.get("write_scopes") is not None else []
    declared_scopes = validate_declared_task_scopes(raw_declared)
    if declared_scopes is None:
        return None
    prior_counterexample_sha = (
        (rejected_attempt or {}).get("candidate_commit")
        or (challenge_pair or {}).get("base_sha")
        or task_row.get("base_commit")
        or ""
    )
    raw_diff = _git_raw_changed_paths(
        repo_root,
        prior_counterexample_sha,
        source["candidate_sha"],
    )
    if raw_diff is None or len(raw_diff) == 0:
        return None
    norm_diff = validate_lossless_write_scopes(raw_diff)
    # Every modified file in the repair diff must match its exact canonical POSIX git path verbatim!
    if not norm_diff or set(norm_diff) != set(raw_diff):
        return None
    if declared_scopes:
        if not all(
            any(contracts._inside(d, s) for s in declared_scopes)
            for d in norm_diff
        ):
            return None
    scopes = norm_diff
    scenarios = [
        str(s)
        for s in (task_row.get("scenario_ids") or [])
        if isinstance(s, str) and s.strip() and not _contains_sensitive_marker(s)
    ]
    if not scopes and not scenarios:
        return None

    failed_checks: list[str] = []
    rejected_sha: str | None = None
    kind = "repair_procedure"
    if rejected_attempt is not None:
        rejected_sha = rejected_attempt.get("candidate_commit")
        try:
            rec = json.loads(rejected_attempt["oracle_receipt_json"] or "{}")
        except ValueError:
            rec = {}
        failed_checks.extend(_extract_failed_checks(rec))
        cid_rej = _clean_approved_rejection_code(rejected_attempt.get("rejection_reason"))
        if cid_rej:
            failed_checks.append(cid_rej)
    if challenge_pair is not None:
        kind = "failure_pattern"
        rejected_sha = rejected_sha or challenge_pair.get("base_sha")
        fixed = challenge_pair.get("fixed")
        if isinstance(fixed, list):
            for x in fixed:
                cid_fx = _clean_structured_check_id(str(x))
                if cid_fx:
                    failed_checks.append(cid_fx)
        elif isinstance(fixed, int) and fixed > 0:
            failed_checks.append(f"challenge_fixed_{fixed}")

    failed_checks = sorted(set(failed_checks))
    primary_scope = scopes[0] if scopes else (scenarios[0] if scenarios else "module")
    domain_stem = Path(primary_scope).stem or primary_scope
    method_category = (
        remember.method_for(
            {
                "kind": "code",
                "subject": task_row.get("subject") or "",
                "description": task_row.get("description") or "",
                "scenario_ids": scenarios,
                "write_scopes": scopes,
            }
        )
        or "scoped-change"
    )
    cat_trigger, cat_remedy = _STRUCTURED_CATEGORY_DESCRIPTORS.get(
        method_category, _STRUCTURED_CATEGORY_DESCRIPTORS["scoped-change"]
    )
    checks_label = ", ".join(failed_checks[:3]) if failed_checks else (
        ", ".join(scenarios[:3]) if scenarios else "oracle_stage_check"
    )

    raw_texts = [
        str(task_row.get("subject") or "").strip(),
        str(task_row.get("description") or "").strip(),
        f"{task_row.get('subject') or ''} {task_row.get('description') or ''}".strip(),
        str(source.get("task_id") or "").strip(),
        str(task_row.get("task_id") or "").strip(),
    ]
    source_task_shas = sorted(
        {
            h
            for t in raw_texts
            if t
            for h in (_sha256_str(t), _sha256_str(skill_trial._normalize(t)))
        }
    )

    raw_payload = {
        "project": repo_root,
        "role": role,
        "config": config,
        "kind": kind,
        "domain": domain_stem,
        "declared_write_scopes": declared_scopes,
        "write_scopes": scopes,
        "scenario_ids": scenarios,
        "failed_checks": failed_checks,
        "trigger": f"Editing `{primary_scope}` for {cat_trigger}",
        "failure_signature": f"Prior attempt failed `{checks_label}` on `{primary_scope}`",
        "invariant": (
            f"Edits to `{', '.join(scopes[:3]) or primary_scope}` must satisfy "
            f"`{', '.join(scenarios[:3]) or checks_label}` atomically"
        ),
        "remedy": (
            f"On `{primary_scope}`, {cat_remedy}; verify `{', '.join(scopes[:3]) or primary_scope}` "
            f"and replay `{checks_label}`"
        ),
        "counterexample": {
            "rejected_sha": rejected_sha,
            "verified_sha": source["candidate_sha"],
            "base_sha": task_row.get("base_commit"),
        },
        "applicability": {
            "requires": scopes[:4] or scenarios[:4],
            "excludes": [
                "read_only_inspection",
                "verifier_or_judge_role",
                "unrelated_write_scopes",
            ],
        },
        "source_ids": [source["source_id"]],
        "goal_ids": [source["goal_id"]],
        "source_task_shas": source_task_shas,
        "capability_binding": capability_binding,
        "deployed_mode": "skill",
        "evidence_refs": [source["evidence_digest"]],
    }
    return validate_experience_payload(
        raw_payload, allowed_evidence_refs={source["evidence_digest"]}
    )


ModelExtractorFn = Callable[[dict[str, Any], float], tuple[dict[str, Any], float | None]]
