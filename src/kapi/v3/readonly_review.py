"""Read-Only Sandboxed Cross-Vendor Review for Kapi v1.1.

Replaces truncated 4.5KB tool-free diff review with full-codebase read-only
inspection over clean detached candidate commit checkouts (single-repo or
multi-repo simultaneously):
1. Clones immutable detached checkouts for every target repo at its exact
   ``candidate_sha`` inside an isolated temporary directory, and marks checkout
   trees read-only (``a-w``) during review.
2. Enforces Generation ⊥ Verification via canonical upstream identity comparison
   (``router.identities_conflict``) and universally forbids cheap/MiMo/Xiaomi
   verifiers (Constitution v3 Invariants 1 & 4).
3. Executes the REAL ``CodexEngine`` (``--sandbox read-only`` + strict output
   schema) or ``ClaudeEngine`` (``cwd=primary_checkout`` + ``readonly=True``
   with ``--permission-mode plan --disallowedTools Edit,Write,NotebookEdit,Bash``)
   via ``ReviewRunInputs`` and ``engine.run(inputs)``.
4. Enforces Fail-Closed content-sensitive pre/post immutability verification
   (``HEAD`` + ``status --porcelain=v1 -uall --ignored=matching`` + diff &
   file-content SHA-256) on every mounted checkout.
5. Applies deterministic Anchor + Noise filtering (critical evaluated before
   style-noise so unanchored criticals always escalate and force reject).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import jsonschema

from .. import engines as _engines
from .. import _proc as _proc_mod
from .. import schema as _schema
from . import oracle as _oracle
from . import router as _router

READONLY_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "summary", "findings"],
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "reject"]},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "defect_type", "repo", "file", "line", "issue", "fix"],
                "properties": {
                    "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                    "defect_type": {
                        "type": "string",
                        "enum": ["contract-break", "bug", "security", "missing-requirement", "regression", "infra-oracle-gap", "style", "noise"],
                    },
                    "repo": {"type": "string"},
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "issue": {"type": "string"},
                    "fix": {"type": "string"},
                    "check_proposal": {
                        "anyOf": [
                            {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["layer", "engine", "title", "rule_hint"],
                                "properties": {
                                    "layer": {"type": "string", "enum": ["L1", "L2", "L3"]},
                                    "engine": {"type": "string", "enum": ["ast-grep", "invariant-test", "ruff", "semgrep"]},
                                    "title": {"type": "string"},
                                    "rule_hint": {"type": "string"},
                                },
                            },
                            {"type": "null"},
                        ],
                    },
                },
            },
        },
    },
}

_STYLE_DEFECT_TYPES = frozenset({"style", "noise"})
_STYLE_ISSUE_RE = re.compile(r"(?i)\b(style|formatting|naming convention|nit|nitpick|whitespace|comment wording|typo)\b")


class ReadonlyReviewError(ValueError):
    """Raised when readonly sandboxed review configuration or execution fails."""

    def __init__(
        self,
        message: str,
        *,
        infra_blocked: bool = False,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.infra_blocked = bool(infra_blocked)
        self.retryable = bool(retryable)


_POLICY_REFUSAL_ENGINE_ERROR_RE = re.compile(
    r"(?i)(?:apply\s+for\s+daybreak\s+access|cyber\s+permissive\s+safeguards"
    r"|refused\s+to\s+comply\s+with\s+this\s+request|cannot\s+assist\s+with\s+this\s+request\s+due\s+to\s+safety)"
)
_TRANSIENT_ENGINE_ERROR_RE = re.compile(
    r"(?i)(?:workspace routing discovery failed|Reconnecting\.\.\.|Connection failed|"
    r"error sending request|stream disconnected|ECONNRESET|ETIMEDOUT|EAI_AGAIN|"
    r"502 Bad Gateway|503 Service Unavailable|504 Gateway Timeout|HTTP/?\d?\.?\d?\s*(?:429|502|503|504)|"
    r"rate.?limit|overloaded|temporarily unavailable|socket hang up|unexpected EOF)"
)
_PLAIN_ERROR_LINE_RE = re.compile(
    r"(?i)(?:\bERROR\b|\bfatal:|\bException\b|Connection failed|timed out|workspace routing|"
    r"Reconnecting\.\.\.|error sending request|rate.?limit|overloaded|unavailable|"
    r"ECONNRESET|ETIMEDOUT|EAI_AGAIN|socket hang up|unexpected EOF|"
    r"502 Bad Gateway|503 Service Unavailable|504 Gateway Timeout|"
    r"apply\s+for\s+daybreak\s+access|cyber\s+permissive\s+safeguards)"
)


_URL_CREDS_RE = re.compile(r"(?i)(https?://[^/\s:@]*:)([^/\s@]+)(@)")


def _extract_engine_error_summary(events_text: str, rc: int) -> tuple[bool, str]:
    """Classify verifier engine failure and return ``(is_transient, clean_redacted_summary)``.

    Strips echoed ClaudeEngine prompts, extracts structured JSONL error messages
    (`type=='error'`, `type=='turn.failed'`) or plain-text error lines while filtering out
    verbose JSONL tool-call noise, and redacts secrets including generic URL basic-auth credentials.
    """
    text = events_text or ""
    # Strip ClaudeEngine prompt echo header (`# --- prompt below --- ... # --- claude stdout below ---`)
    claude_marker = "# --- claude stdout below ---"
    if claude_marker in text:
        text = text.rsplit(claude_marker, 1)[-1]

    extracted: list[str] = []
    plain_fallback: list[str] = []
    agent_refusals: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(("# cmd:", "# ---", "# exit_code=")):
            continue
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            etype = str(obj.get("type") or "").lower()
            if etype == "error" and obj.get("message"):
                extracted.append(str(obj["message"]).strip())
            elif etype == "turn.failed":
                err_obj = obj.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    extracted.append(str(err_obj["message"]).strip())
                elif isinstance(err_obj, str) and err_obj.strip():
                    extracted.append(err_obj.strip())
            elif "error" in obj and not etype.startswith("item."):
                err_val = obj.get("error")
                if isinstance(err_val, dict) and err_val.get("message"):
                    extracted.append(str(err_val["message"]).strip())
                elif isinstance(err_val, str) and err_val.strip():
                    extracted.append(err_val.strip())
            elif etype == "item.completed" and isinstance(obj.get("item"), dict):
                item_obj = obj["item"]
                if str(item_obj.get("type") or "").lower() == "agent_message":
                    msg_txt = str(item_obj.get("text") or item_obj.get("message") or "").strip()
                    if msg_txt and _POLICY_REFUSAL_ENGINE_ERROR_RE.search(msg_txt):
                        agent_refusals.append(msg_txt)
            continue
        if _PLAIN_ERROR_LINE_RE.search(line):
            extracted.append(line)
        else:
            plain_fallback.append(line)

    # Deduplicate while preserving order, keeping the most informative recent messages
    deduped: list[str] = []
    for msg in extracted:
        if msg and msg not in deduped:
            deduped.append(msg)
    if deduped:
        raw_detail = " | ".join(deduped[-3:])
    elif plain_fallback:
        raw_detail = " | ".join(plain_fallback[-2:])
    elif agent_refusals:
        raw_detail = agent_refusals[-1]
    else:
        raw_detail = f"exit_code={rc}"

    def _scrub(part: str) -> str:
        s = _URL_CREDS_RE.sub(r"\1[redacted]\3", part)
        return _oracle._redact(s)

    redacted_parts = [_scrub(part) for part in raw_detail.split(" | ") if part.strip()]
    clean_detail = " | ".join(redacted_parts).strip() or f"exit_code={rc}"
    if len(clean_detail) > 260:
        clean_detail = clean_detail[-260:]

    # Build haystack strictly from explicit error/plain lines first (so a quoted Daybreak phrase in
    # a mid-stream agent_message never masks a genuine transient transport error).
    haystack = "\n".join(deduped[-5:] if deduped else plain_fallback[-5:])
    combined_plain = "\n".join((*deduped[-5:], *plain_fallback[-5:]))
    if rc == 124:
        return True, f"review_engine_timeout:rc=124:{clean_detail}"
    if rc == getattr(_engines, "CLAUDE_JSON_EXTRACT_FAILED_RC", 65):
        # rc=65 means the CLI exited 0 and emitted unparseable model output. Never misclassify
        # malformed JSON fragments containing auth/Daybreak words as fallback-eligible engine errors!
        stripped_body = text.strip()
        if stripped_body and "{" not in stripped_body and _POLICY_REFUSAL_ENGINE_ERROR_RE.search(stripped_body):
            return False, f"readonly_review_policy_refusal:rc={rc}:{clean_detail}"
        return False, f"readonly_review_json_extract_failed:rc={rc}:{clean_detail}"
    if combined_plain and _TRANSIENT_ENGINE_ERROR_RE.search(combined_plain):
        return True, f"review_engine_transient_error:rc={rc}:{clean_detail}"
    if haystack and _POLICY_REFUSAL_ENGINE_ERROR_RE.search(haystack):
        return False, f"readonly_review_policy_refusal:rc={rc}:{clean_detail}"
    if not deduped and agent_refusals:
        return False, f"readonly_review_policy_refusal:rc={rc}:{clean_detail}"
    return False, f"readonly_review_engine_failed:rc={rc}:{clean_detail}"


@dataclass(frozen=True)
class RepoCandidate:
    repo_key: str
    repo_root: Path
    base_sha: str
    candidate_sha: str
    change: str | None = None
    spec_summary: str = ""
    oracle_summary: str = ""
    frozen_sources: dict[str, str] = field(default_factory=dict)
    policy_base_sha: str | None = None


@dataclass
class ReadonlyReviewResult:
    verdict: str  # "approve" | "reject"
    summary: str
    blocking: list[dict[str, Any]] = field(default_factory=list)
    non_blocking: list[dict[str, Any]] = field(default_factory=list)
    noise: list[dict[str, Any]] = field(default_factory=list)
    escalation_findings: list[dict[str, Any]] = field(default_factory=list)
    mutated_repos: list[str] = field(default_factory=list)
    rejection_reason: str | None = None
    verifier_profile: str = ""
    verifier_vendor: str = ""
    duration_ms: int = 0
    candidate_commits: dict[str, str] = field(default_factory=dict)
    raw_verdict: str = ""
    reasoning_effort: str = "medium"
    high_risk_files: list[str] = field(default_factory=list)
    lenses_run: list[str] = field(default_factory=list)
    disputed_downgraded_count: int = 0
    refuted_count: int = 0
    deferred_remediation_count: int = 0
    remediation_round: int = 0
    empirical_runtime: dict[str, Any] | None = None
    has_unexplained_reject: bool = False
    active_domain_packs: list[str] = field(default_factory=list)
    repo_focus: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "summary": self.summary,
            "blocking": list(self.blocking),
            "non_blocking": list(self.non_blocking),
            "noise": list(self.noise),
            "escalation_findings": list(self.escalation_findings),
            "mutated_repos": list(self.mutated_repos),
            "rejection_reason": self.rejection_reason,
            "verifier_profile": self.verifier_profile,
            "verifier_vendor": self.verifier_vendor,
            "duration_ms": self.duration_ms,
            "candidate_commits": dict(self.candidate_commits),
            "reasoning_effort": self.reasoning_effort,
            "high_risk_files": list(self.high_risk_files),
            "lenses_run": list(self.lenses_run),
            "disputed_downgraded_count": self.disputed_downgraded_count,
            "refuted_count": self.refuted_count,
            "deferred_remediation_count": self.deferred_remediation_count,
            "remediation_round": self.remediation_round,
            "has_unexplained_reject": self.has_unexplained_reject,
            **({"active_domain_packs": list(self.active_domain_packs)} if self.active_domain_packs else {}),
            **({"repo_focus": dict(self.repo_focus)} if self.repo_focus else {}),
            **({"empirical_runtime": self.empirical_runtime} if self.empirical_runtime else {}),
        }


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        check=False,
    )


def _snapshot_checkout(wt: Path) -> tuple[str, str, str]:
    """Content-sensitive checkout snapshot (HEAD + full status including ignored + diff/file hashes)."""
    root = Path(wt).resolve()
    head = _git(root, "rev-parse", "HEAD")
    st = _git(root, "status", "--porcelain=v1", "-uall", "--ignored=matching")
    diff_p = subprocess.run(["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "diff", "HEAD"], capture_output=True, timeout=60, check=False)
    if head.returncode != 0 or st.returncode != 0 or diff_p.returncode != 0:
        raise ReadonlyReviewError(f"readonly_checkout_unreadable:{root}")

    h = hashlib.sha256()
    h.update(diff_p.stdout or b"")
    for line in sorted(st.stdout.splitlines()):
        if len(line) < 4:
            continue
        code = line[:2]
        rel = line[3:]
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1]
        target = root / rel
        h.update(code.encode("utf-8") + b":" + rel.encode("utf-8") + b"\0")
        try:
            if target.is_symlink():
                h.update(b"SYMLINK:" + os.readlink(target).encode("utf-8"))
            elif target.is_file():
                h.update(target.read_bytes())
            elif target.is_dir():
                for child in sorted(target.rglob("*")):
                    if ".git" in child.parts:
                        continue
                    crel = child.relative_to(root).as_posix()
                    h.update(b"DIRENT:" + crel.encode("utf-8") + b"\0")
                    if child.is_symlink():
                        h.update(b"SYMLINK:" + os.readlink(child).encode("utf-8"))
                    elif child.is_file():
                        h.update(child.read_bytes())
        except OSError as exc:
            raise ReadonlyReviewError(f"readonly_checkout_file_unreadable:{rel}:{exc}") from exc
    return head.stdout.strip(), st.stdout, h.hexdigest()


def _set_tree_readonly(root: Path, readonly: bool) -> None:
    """Toggle write permissions on a detached checkout working tree (preserving .git)."""
    for dirpath, dirnames, filenames in os.walk(root, topdown=not readonly):
        # Never touch .git internals so git status/rev-parse remain usable and cleanup succeeds
        if ".git" in dirnames:
            dirnames.remove(".git")
        for fn in filenames:
            p = Path(dirpath) / fn
            if p.is_symlink():
                continue
            try:
                mode = p.stat().st_mode
                new_mode = (mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)) if readonly else (mode | stat.S_IWUSR)
                os.chmod(p, new_mode)
            except OSError:
                pass
        dp = Path(dirpath)
        try:
            mode = dp.stat().st_mode
            new_mode = (mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)) if readonly else (mode | stat.S_IWUSR)
            os.chmod(dp, new_mode)
        except OSError:
            pass


def is_cheap_or_mimo_verifier(verifier_profile: _router.ModelProfile) -> bool:
    """Return True if profile is cheap-tier or resolves to Xiaomi/MiMo."""
    name_l = verifier_profile.name.lower()
    vendor_l = verifier_profile.vendor.lower()
    model_l = (verifier_profile.model or "").lower()
    if verifier_profile.tier == "cheap":
        return True
    if "mimo" in name_l or "mimo" in vendor_l or "mimo" in model_l:
        return True
    if _router.infer_underlying_vendor(verifier_profile) == "xiaomi":
        return True
    return False


def supports_readonly_review(verifier_profile: _router.ModelProfile) -> bool:
    """Return True if a non-cheap CLI profile can run read-only sandboxed review (Codex/Claude/Agy)."""
    if verifier_profile.adapter != "cli" or is_cheap_or_mimo_verifier(verifier_profile):
        return False
    vendor_l = verifier_profile.vendor.lower()
    bin_l = (verifier_profile.cli_bin or "").lower()
    return (
        "codex" in vendor_l
        or "codex" in bin_l
        or "anthropic" in vendor_l
        or "claude" in bin_l
        or "google" in vendor_l
        or "agy" in bin_l
    )


def is_reviewer_eligible(
    goal: dict[str, Any],
    ver_profile: _router.ModelProfile,
    *,
    is_default_dispatch: bool = True,
) -> tuple[bool, bool]:
    """Single source of truth for reviewer capability across host.py, orca_worker.py, external.py, and daemon.py.

    Returns ``(eligible, use_readonly_sandbox)``.
    Enables full-codebase read-only sandbox review for ``command_gate`` and soft-budget ``strict_v2`` goals
    ONLY when ``ver_profile`` is allowed under the goal's ``budget_policy``.
    """
    cov_mode = (goal.get("contract") or {}).get("coverage_mode", "strict_v2")
    bpol = goal.get("budget_policy", "hard")
    soft_budget = bpol in ("soft", "observe")
    if (
        (cov_mode == "command_gate" or soft_budget)
        and is_default_dispatch
        and supports_readonly_review(ver_profile)
        and _router.profile_allowed_for_budget_policy(ver_profile, bpol)
    ):
        return True, True
    if _router.supports_tool_free(ver_profile):
        return True, False
    return False, False


def _validate_verifier_policy(
    generator_profiles: list[_router.ModelProfile],
    verifier_profile: _router.ModelProfile,
    generator_identities: list[str] | None = None,
) -> None:
    """Enforce Generation ⊥ Verification (canonical upstream) and forbid cheap/MiMo/unpinned verifiers."""
    if is_cheap_or_mimo_verifier(verifier_profile):
        raise ReadonlyReviewError(f"readonly_verifier_cheap_forbidden:{verifier_profile.name} (tier={verifier_profile.tier})")
    if _router.infer_underlying_vendor(verifier_profile) is None:
        raise ReadonlyReviewError(f"readonly_verifier_unpinned_vendor:{verifier_profile.name}")
    for gp in generator_profiles:
        gen_ident = _router.canonical_profile_identity(gp)
        if _router.identities_conflict(gen_ident, verifier_profile):
            raise ReadonlyReviewError(f"readonly_cross_vendor_violation:generator={gp.name}({gen_ident}),verifier={verifier_profile.name}")
    for raw_ident in generator_identities or ():
        ident = str(raw_ident or "").strip()
        if ident and _router.identities_conflict(ident, verifier_profile):
            raise ReadonlyReviewError(f"readonly_cross_vendor_violation:generator_identity={ident},verifier={verifier_profile.name}")


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        raise ReadonlyReviewError("readonly_review_empty_output", infra_blocked=True)
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
            except json.JSONDecodeError as inner_exc:
                raise ReadonlyReviewError(f"readonly_review_invalid_json:{inner_exc}", infra_blocked=True) from inner_exc
        else:
            raise ReadonlyReviewError(f"readonly_review_invalid_json:{exc}", infra_blocked=True) from exc
    if not isinstance(parsed, dict):
        raise ReadonlyReviewError("readonly_review_non_object_json", infra_blocked=True)
    return parsed


def _resolve_finding_anchor_detail(
    finding: dict[str, Any],
    mounted: dict[str, Path],
    default_repo_key: str,
    *,
    frozen_spec_dirs: dict[str, Path] | None = None,
    scenario_ids: set[str] | None = None,
) -> tuple[bool, str, str]:
    """Return ``(anchored, resolved_repo_key, canonical_rel_path)`` using the exact resolved path."""
    from . import review_plan as _review_plan

    dtype = str(finding.get("defect_type") or "").lower()
    raw_file = finding.get("file")
    if dtype == "missing-requirement" and scenario_ids:
        valid_sids = {s for s in scenario_ids if isinstance(s, str) and s.strip()}
        if isinstance(raw_file, str) and raw_file.strip().startswith("openspec:"):
            sid = raw_file.strip()[len("openspec:") :].strip()
            if sid and sid in valid_sids:
                return True, default_repo_key, raw_file.strip()
    if not isinstance(raw_file, str) or not raw_file.strip() or raw_file.strip() in ("-", "N/A", "none"):
        return False, default_repo_key, ""
    raw_line = finding.get("line")
    if isinstance(raw_line, bool) or not isinstance(raw_line, int) or raw_line < 1:
        return False, default_repo_key, ""
    rel_clean = raw_file.strip().replace("\\", "/")
    repo_key = finding.get("repo")
    if not isinstance(repo_key, str) or repo_key not in mounted:
        matched_key = next((rk for rk in mounted if rel_clean.startswith(rk + "/")), None)
        repo_key = matched_key or default_repo_key
    root = mounted[repo_key].resolve()
    rel = rel_clean[len(repo_key) + 1 :] if rel_clean.startswith(repo_key + "/") else rel_clean
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        return False, repo_key, ""
    candidate = (root / p).resolve()
    try:
        rel_resolved = candidate.relative_to(root).as_posix()
    except ValueError:
        return False, repo_key, ""
    if candidate.is_file():
        # Verify cited 1-based line number is actually within the file's line count (prevents hallucinated lines)
        try:
            line_count = len(candidate.read_bytes().splitlines())
            if line_count > 0 and raw_line > line_count:
                return False, repo_key, _review_plan.normalize_finding_path(rel_resolved)
        except OSError:
            pass
        return True, repo_key, _review_plan.normalize_finding_path(rel_resolved)
    if dtype == "missing-requirement" and frozen_spec_dirs and repo_key in frozen_spec_dirs:
        froot = frozen_spec_dirs[repo_key].resolve()
        fcand = (froot / p).resolve()
        try:
            frel = fcand.relative_to(froot).as_posix()
        except ValueError:
            return False, repo_key, ""
        if fcand.is_file():
            return True, repo_key, _review_plan.normalize_finding_path(frel)
    return False, repo_key, _review_plan.normalize_finding_path(rel, repo_key=repo_key)


def _resolve_finding_anchor(
    finding: dict[str, Any],
    mounted: dict[str, Path],
    default_repo_key: str,
    *,
    frozen_spec_dirs: dict[str, Path] | None = None,
    scenario_ids: set[str] | None = None,
) -> bool:
    """Verify finding points to an existing file + positive line inside a mounted checkout,
    OR for `missing-requirement` findings, a valid frozen OpenSpec file or scenario ID."""
    anchored, _, _ = _resolve_finding_anchor_detail(
        finding, mounted, default_repo_key, frozen_spec_dirs=frozen_spec_dirs, scenario_ids=scenario_ids
    )
    return anchored


def filter_readonly_findings(
    raw_verdict: str,
    raw_findings: list[dict[str, Any]],
    mounted: dict[str, Path],
    default_repo_key: str,
    *,
    frozen_spec_dirs: dict[str, Path] | None = None,
    scenario_ids: set[str] | None = None,
    remediation_changed_files: set[str] | None = None,
    remediation_caller_files: set[str] | None = None,
    prior_finding_files: set[str] | None = None,
    remediation_round: int = 0,
    remediation_changed_lines: dict[str, list[tuple[int, int]]] | None = None,
    prior_finding_ids: set[str] | None = None,
    prior_finding_lines: dict[str, list[int]] | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Deterministically classify findings into blocking, non_blocking, noise, and escalation_findings.

    On remediation rounds (`remediation_changed_files is not None`):
    - Anchored `critical` and `high` (`missing-requirement` / `security` / `contract-break`) findings ALWAYS block.
    - Anchored `high` findings in caller files (`remediation_caller_files`) or matching unresolved `prior_finding_ids` ALWAYS block.
    - Round 1 (`remediation_round <= 1`): anchored `high` findings in untouched files outside prior findings are downgraded
      to `non_blocking` (`remediation_scope='untouched_file_deferred'`).
    - Round 2 (`remediation_round == 2`, with non-empty remediation delta): same-file `high` findings outside BOTH modified
      diff hunks (`±15` lines) AND unfixed prior finding line anchors (`±15` lines) are downgraded
      (`remediation_scope='same_file_untouched_hunk_deferred'`).
    - Round >= 3 (`remediation_round >= 3`, with non-empty remediation delta): brand-new speculative same-file `high` findings
      strictly inside `prior_files & rem_files` (NOT `critical`, NOT `security`/`contract-break`/`missing-requirement`, NOT
      in-hunk `regression`, NOT caller regressions, NOT matching `prior_finding_ids`, and NOT an untouched unfixed prior anchor)
      are downgraded to `non_blocking` advisories (`remediation_scope='convergence_cap_deferred'`).
    """
    from . import review_plan as _review_plan

    blocking: list[dict[str, Any]] = []
    non_blocking: list[dict[str, Any]] = []
    noise: list[dict[str, Any]] = []
    escalation: list[dict[str, Any]] = []
    deferred_remediation = 0
    valid_rows = 0
    prior_files = {_review_plan.normalize_finding_path(f) for f in (prior_finding_files or set()) if f}
    caller_files = {_review_plan.normalize_finding_path(f) for f in (remediation_caller_files or set()) if f}
    prior_ids = {str(fid) for fid in (prior_finding_ids or set()) if fid}
    rem_files = (
        {_review_plan.normalize_finding_path(f) for f in remediation_changed_files if f}
        if remediation_changed_files is not None
        else None
    )
    rem_lines_norm: dict[str, list[tuple[int, int]]] = {}
    if isinstance(remediation_changed_lines, dict):
        for fp, spans in remediation_changed_lines.items():
            nf = _review_plan.normalize_finding_path(fp)
            if nf and isinstance(spans, (list, tuple)):
                rem_lines_norm[nf] = [(int(s), int(e)) for s, e in spans]
    prior_lines_norm: dict[str, list[int]] = {}
    if isinstance(prior_finding_lines, dict):
        for fp, lns in prior_finding_lines.items():
            nf = _review_plan.normalize_finding_path(fp)
            if nf and isinstance(lns, (list, tuple, set)):
                vals = [int(x) for x in lns if isinstance(x, int) and x > 0]
                if vals:
                    prior_lines_norm[nf] = vals
    rem_round = max(0, int(remediation_round or 0))

    def _near_changed_hunk(norm_file: str, line_no: Any, margin: int = 15) -> bool:
        spans = rem_lines_norm.get(norm_file)
        if not spans:
            return True  # No hunk telemetry -> fail-closed (treat as in-hunk)
        try:
            ln = int(line_no)
        except (TypeError, ValueError):
            return True
        if ln <= 0:
            return True
        return any((lo - margin) <= ln <= (hi + margin) for lo, hi in spans)

    def _near_prior_anchor(norm_file: str, line_no: Any, margin: int = 15) -> bool:
        anchors = prior_lines_norm.get(norm_file)
        if not anchors:
            return False
        try:
            ln = int(line_no)
        except (TypeError, ValueError):
            return False
        if ln <= 0:
            return False
        return any(abs(ln - a) <= margin for a in anchors)

    for row in raw_findings:
        if not isinstance(row, dict):
            continue
        valid_rows += 1
        sev = str(row.get("severity") or "medium").lower()
        dtype = str(row.get("defect_type") or "bug").lower()
        issue = str(row.get("issue") or "")
        anchored, resolved_repo, rel_norm = _resolve_finding_anchor_detail(
            row, mounted, default_repo_key, frozen_spec_dirs=frozen_spec_dirs, scenario_ids=scenario_ids
        )
        is_style = dtype in _STYLE_DEFECT_TYPES or (dtype == "bug" and bool(_STYLE_ISSUE_RE.search(issue)) and not anchored)
        fid = _review_plan.fingerprint_finding({**row, "repo": resolved_repo, "file": rel_norm or row.get("file")}, default_repo_key=default_repo_key)

        enriched = {
            **row,
            "repo": resolved_repo,
            "file": rel_norm or row.get("file"),
            "severity": sev,
            "defect_type": dtype,
            "anchored": anchored,
            "finding_id": fid,
        }
        if sev == "critical":
            if anchored and not is_style:
                blocking.append(enriched)
            else:
                escalation.append({**enriched, "escalation_reason": "unanchored_or_unverified_critical"})
        elif sev == "high":
            if anchored and not is_style:
                near_hunk = _near_changed_hunk(rel_norm, row.get("line"), margin=15)
                directly_edited = _near_changed_hunk(rel_norm, row.get("line"), margin=2)
                near_prior = _near_prior_anchor(rel_norm, row.get("line"), margin=5)
                has_hunk_info = bool(rem_lines_norm.get(rel_norm))
                # An unfixed prior anchor whose lines were NOT directly edited in this remediation diff
                # (or when hunk telemetry is unavailable) MUST keep blocking even if the LLM rephrases the issue!
                untouched_prior_anchor = near_prior and (not has_hunk_info or not directly_edited)
                always_block = (
                    rem_files is None
                    or dtype in ("missing-requirement", "security", "contract-break")
                    or rel_norm in caller_files
                    or fid in prior_ids
                    or untouched_prior_anchor
                    or (dtype == "regression" and rel_norm in rem_files and near_hunk)
                )
                if always_block:
                    blocking.append(enriched)
                elif rel_norm not in rem_files and rel_norm not in prior_files:
                    deferred_remediation += 1
                    non_blocking.append({**enriched, "remediation_scope": "untouched_file_deferred"})
                elif rem_round >= 3 and bool(rem_files) and rel_norm in prior_files and rel_norm in rem_files:
                    deferred_remediation += 1
                    non_blocking.append({**enriched, "remediation_scope": "convergence_cap_deferred"})
                elif rem_round == 2 and bool(rem_files) and has_hunk_info and not near_hunk and not near_prior:
                    deferred_remediation += 1
                    non_blocking.append({**enriched, "remediation_scope": "same_file_untouched_hunk_deferred"})
                else:
                    blocking.append(enriched)
            else:
                noise.append({**enriched, "noise_reason": "style_or_unanchored_high"})
        elif sev in ("medium", "low"):
            if is_style:
                noise.append({**enriched, "noise_reason": "style_or_noise"})
            else:
                non_blocking.append(enriched)
        else:
            noise.append({**enriched, "noise_reason": "unknown_severity"})

    if blocking:
        return "reject", blocking, non_blocking, noise, escalation, "readonly_review_blocking_findings"
    if escalation:
        return "reject", blocking, non_blocking, noise, escalation, "unanchored_critical_escalation"
    if raw_verdict == "reject":
        if valid_rows > 0 and valid_rows == len(raw_findings) and (
            deferred_remediation > 0 or (len(non_blocking) + len(noise)) >= valid_rows
        ):
            return "approve", blocking, non_blocking, noise, escalation, None
        return "reject", blocking, non_blocking, noise, escalation, "readonly_review_rejected"
    return "approve", blocking, non_blocking, noise, escalation, None


def raw_findings_had_substance(raw_findings: list[dict[str, Any]], noise: list[dict[str, Any]]) -> bool:
    """Return True if raw_findings is empty (unexplained reject) or had non-noise entries."""
    if not raw_findings:
        return True
    return len(noise) < len(raw_findings)


def _build_review_prompt(
    *,
    title: str,
    objective: str,
    candidates: list[RepoCandidate],
    mounted: dict[str, Path],
    diff_stats: dict[str, str],
    frozen_spec_dirs: dict[str, Path] | None = None,
    remediation_context: dict[str, Any] | None = None,
    lens_focus: str = "",
    impact_brief: str = "",
    intent_brief_text: str = "",
    focus_checklist: str = "",
    domain_packs_text: str = "",
    repo_focus_text: str = "",
) -> str:
    multi = len(candidates) > 1
    lines = [
        "# Kapi Independent Read-Only Sandboxed Verification Review",
        f"Title: {title}",
        f"Objective: {objective}",
        "",
        "You are an independent read-only verifier with direct read access to clean detached",
        "checkouts of the candidate commit(s). Do NOT modify any file or Git state.",
    ]
    if multi:
        lines.append(
            "CRITICAL (Multi-Repo Cross-Verification): Inspect BOTH/ALL mounted repositories directly "
            "and verify cross-repo API schemas, HTTP paths, request/response field names, error codes, "
            "enums, and type contracts end-to-end. Flag any breaking contract mismatch as severity='critical' "
            "or 'high' with defect_type='contract-break' and exact repo/file/line anchor."
        )
    else:
        lines.append(
            "Inspect the changed files and surrounding code directly in the mounted checkout. "
            "Verify OpenSpec requirements, edge cases, regressions, and security boundaries."
        )
    lines.append("")
    lines.append("## Mounted Read-Only Checkouts")
    for cand in candidates:
        lines.append(f"### Repo `{cand.repo_key}`")
        lines.append(f"- Path: `{mounted[cand.repo_key]}`")
        lines.append(f"- Base SHA: `{cand.base_sha}`")
        lines.append(f"- Candidate SHA: `{cand.candidate_sha}`")
        if cand.change:
            lines.append(f"- OpenSpec Change: `{cand.change}`")
        if frozen_spec_dirs and cand.repo_key in frozen_spec_dirs:
            lines.append(f"- Frozen Authoritative OpenSpec Dir (read-only): `{frozen_spec_dirs[cand.repo_key]}`")
        if cand.spec_summary:
            lines.append(f"- Spec Summary:\n{cand.spec_summary[:4000]}")
        if cand.oracle_summary:
            lines.append(f"- Oracle Gate Summary:\n{cand.oracle_summary[:1500]}")
        stat_txt = diff_stats.get(cand.repo_key, "").strip()
        if stat_txt:
            lines.append(f"- Diff Stat (`{cand.base_sha[:12]}..{cand.candidate_sha[:12]}`):\n```\n{stat_txt[:2000]}\n```")
        lines.append("")

    if intent_brief_text:
        lines.append(intent_brief_text)
        lines.append("")
    if focus_checklist:
        clean_focus = _oracle._redact(focus_checklist.strip())[:8000]
        if clean_focus:
            lines.append("## Directed Verification Checklist (--focus)")
            lines.append(
                "Explicitly verify every item in this operator-supplied checklist against the mounted "
                "read-only checkout, in addition to general regressions and security invariants:"
            )
            lines.append(clean_focus)
            lines.append("")
    if repo_focus_text:
        lines.append(repo_focus_text)
        lines.append("")
    if domain_packs_text:
        lines.append(domain_packs_text)
        lines.append("")
    if impact_brief:
        lines.append(impact_brief)
        lines.append("")
    if remediation_context:
        prev_sha = str(remediation_context.get("prev_rejected_sha") or "")
        rem_stat = str(remediation_context.get("remediation_diff_stat") or "").strip()
        prior_findings = remediation_context.get("prior_findings") or []
        rem_round = int(remediation_context.get("remediation_round") or 0)
        lines.append(
            f"## Remediation Round Context (Round {rem_round or 1} — Delta-Prioritized Cumulative Review)"
        )
        lines.append(
            "This candidate follows a previous review rejection. Prioritize verifying that EVERY prior "
            "blocking finding below is resolved cleanly without introducing regressions in the remediation "
            "delta (`prev_rejected_sha..candidate_sha`) and its callers/callees. Retain cumulative safety "
            "authority over the full `base_sha..candidate_sha` diff for genuine `critical` security/data-loss "
            "defects, but do NOT raise new non-critical findings on untouched files outside prior findings."
        )
        if rem_round >= 2:
            lines.append(
                f"CONVERGENCE DISCIPLINE (Remediation Round {rem_round}): Earlier blocking findings have already "
                "undergone multiple fix cycles. Do NOT shift goalposts by inventing speculative new corner cases, "
                "synthetic server-misbehavior inputs, or deeper micro-interleavings on code that already passed "
                "previous rounds. Emit `severity='high'` ONLY if (a) a listed prior blocking finding is STILL "
                "unfixed, or (b) the remediation diff directly introduced an unambiguous regression or caller "
                "break. Report any residual hardening ideas as `severity='medium'` or `'low'` advisories."
            )
        if prev_sha:
            lines.append(f"- Previous Rejected SHA: `{prev_sha[:12]}`")
        if rem_stat:
            lines.append(f"- Remediation Delta Diff Stat:\n```\n{rem_stat[:1800]}\n```")
        if prior_findings:
            lines.append("- Prior Blocking Findings Checklist:")
            for pf in prior_findings[:20]:
                lines.append(
                    f"  - [{pf.get('finding_id', '')}] ({pf.get('severity')}/{pf.get('defect_type')}) "
                    f"`{pf.get('file')}:{pf.get('line')}` — {pf.get('issue')}"
                )
        lines.append("")

    lines.append(
        "## Mandatory Defensive Invariant Disciplines (Zero-Miss Verification)\n"
        "1. **Sibling-Invariant Sweep (MANDATORY)**: Whenever you identify ANY authorization, "
        "revocation, state-machine, concurrency, or fail-closed bug in the diff, you MUST immediately search "
        "the rest of the same file AND sibling classes/handlers/tools across the mounted checkout for the exact "
        "same anti-pattern or invariant violation, and report ALL affected siblings in this SAME pass.\n"
        "2. **Fail-Open & Silent-Fallback Audit**: Explicitly inspect every `if dep is not None:`, `getattr(..., None)`, "
        "`except:`, and fallback branch in and around the diff — verify that missing stores/dependencies, "
        "revoked/unverified revision IDs, tenant mismatches, or transient errors FAIL CLOSED instead of silently "
        "falling back to unfiltered, stale, or leaked data."
    )
    if lens_focus == "correctness":
        lines.append(
            "\n## Specialized Review Lens: Spec, Logic & Concurrency Correctness\n"
            "Focus deeply on OpenSpec requirement coverage, edge cases, state-transition ordering, "
            "transaction boundaries, idempotency, race conditions, and regression safety."
        )
    elif lens_focus == "adversarial_security":
        lines.append(
            "\n## Specialized Review Lens: Defensive Authorization, Fail-Open & Sibling-Invariant Sweep\n"
            "Adopt a rigorous defensive code-audit posture. Verify authorization and tenant isolation boundaries, "
            "revoked-record handling on fallback paths, fail-closed `if store is not None:` checks, input-integrity "
            "guarantees, and sweep EVERY sibling handler/tool in the same file and module for identical invariant gaps.\n"
            "False-Positive Exclusion Discipline: Do NOT emit blocking findings for purely theoretical resource exhaustion "
            "on trusted local CLI inputs, style/naming nits, already-validated/sanitized values, or test-only dummy "
            "fixtures unless a concrete production invariant violation or access-control gap exists."
        )
    lines.append("")
    lines.append(
        "Oracle & External Infrastructure Guidance: If the Oracle command passed (`passed=True`) "
        "but skipped tests requiring external containers/services (e.g. Docker, PostgreSQL, MySQL, MinIO, Redis) "
        "that cannot run inside a clean detached checkout, do NOT misclassify missing test containers as a code bug. "
        "If an unexecuted external verification blocks acceptance, explicitly report it with "
        'defect_type="infra-oracle-gap" and a concrete fix (e.g. updating `--test-cmd` or running external verification).'
    )
    lines.append("")
    lines.append("## Output Contract")
    lines.append(
        "Return ONLY valid JSON matching the schema: "
        '{"verdict":"approve"|"reject","summary":"...","findings":[{"severity":"critical"|"high"|"medium"|"low",'
        '"defect_type":"contract-break"|"bug"|"security"|"missing-requirement"|"regression"|"infra-oracle-gap"|"style"|"noise",'
        '"repo":"<repo_key>","file":"<repo-relative path>","line":<positive int>,"issue":"...","fix":"..."}]}. '
        "Every blocking finding MUST cite an exact existing file path and 1-based line number."
    )
    return "\n".join(lines)


def _default_engine_runner(
    *,
    verifier_profile: _router.ModelProfile,
    prompt: str,
    primary_checkout: Path,
    extra_checkouts: tuple[Path, ...],
    schema_path: Path,
    output_path: Path,
    timeout_sec: int,
    portable_timeout: Path | None = None,
    empirical_scratch: Path | None = None,
    reasoning_effort: str = "medium",
    readonly_runtime: dict[str, Any] | None = None,
    max_transient_retries: int | None = None,
    retry_backoff_sec: float = 2.0,
    mounted_candidates: tuple[tuple[str, Path, str, str], ...] = (),
) -> str:
    """Invoke the REAL CodexEngine or ClaudeEngine (L1 strict read-only, or L2 empirical scratch)."""
    vendor_l = verifier_profile.vendor.lower()
    bin_l = (verifier_profile.cli_bin or verifier_profile.name).lower()
    events_path = output_path.parent / f"{output_path.stem}.events.log"
    pt = portable_timeout or _proc_mod._portable_timeout_bin(None)
    eff_effort = reasoning_effort if reasoning_effort in ("low", "medium", "high") else "medium"

    # Check explicit CLI binary FIRST so multi-model host profiles (e.g. `agy-claude`
    # with cli_bin="agy" and model="claude-opus-5-5-high") always route to the right CLI engine.
    eff_model = _router._model(verifier_profile) or None
    if "agy" in bin_l:
        raw_bin = verifier_profile.cli_bin or "agy"
        resolved_bin = shutil.which(raw_bin) or (raw_bin if Path(raw_bin).is_file() else None)
        if not resolved_bin:
            raise ReadonlyReviewError(f"readonly_review_binary_missing:{raw_bin}", infra_blocked=True)
        engine: _engines.ReviewEngine = _engines.AgyEngine(resolved_bin, model=eff_model, reasoning_effort=eff_effort)
    elif "codex" in bin_l:
        raw_bin = verifier_profile.cli_bin or "codex"
        resolved_bin = shutil.which(raw_bin) or (raw_bin if Path(raw_bin).is_file() else None)
        if not resolved_bin:
            raise ReadonlyReviewError(f"readonly_review_binary_missing:{raw_bin}", infra_blocked=True)
        strict_schema = _schema.to_codex_strict_schema(READONLY_REVIEW_SCHEMA)
        schema_path.write_text(json.dumps(strict_schema, ensure_ascii=False), encoding="utf-8")
        engine = _engines.CodexEngine(resolved_bin, model=eff_model, reasoning_effort=eff_effort)
    elif "claude" in bin_l:
        raw_bin = verifier_profile.cli_bin or "claude"
        resolved_bin = shutil.which(raw_bin) or (raw_bin if Path(raw_bin).is_file() else None)
        if not resolved_bin:
            raise ReadonlyReviewError(f"readonly_review_binary_missing:{raw_bin}", infra_blocked=True)
        engine = _engines.ClaudeEngine(resolved_bin, model=eff_model)
    elif "codex" in vendor_l or "openai" in vendor_l:
        raw_bin = verifier_profile.cli_bin or "codex"
        resolved_bin = shutil.which(raw_bin) or (raw_bin if Path(raw_bin).is_file() else None)
        if not resolved_bin:
            raise ReadonlyReviewError(f"readonly_review_binary_missing:{raw_bin}", infra_blocked=True)
        strict_schema = _schema.to_codex_strict_schema(READONLY_REVIEW_SCHEMA)
        schema_path.write_text(json.dumps(strict_schema, ensure_ascii=False), encoding="utf-8")
        engine = _engines.CodexEngine(resolved_bin, model=eff_model, reasoning_effort=eff_effort)
    elif "anthropic" in vendor_l:
        raw_bin = verifier_profile.cli_bin or "claude"
        resolved_bin = shutil.which(raw_bin) or (raw_bin if Path(raw_bin).is_file() else None)
        if not resolved_bin:
            raise ReadonlyReviewError(f"readonly_review_binary_missing:{raw_bin}", infra_blocked=True)
        engine = _engines.ClaudeEngine(resolved_bin, model=eff_model)
    elif "google" in vendor_l:
        raw_bin = verifier_profile.cli_bin or "agy"
        resolved_bin = shutil.which(raw_bin) or (raw_bin if Path(raw_bin).is_file() else None)
        if not resolved_bin:
            raise ReadonlyReviewError(f"readonly_review_binary_missing:{raw_bin}", infra_blocked=True)
        engine = _engines.AgyEngine(resolved_bin, model=eff_model, reasoning_effort=eff_effort)
    else:
        raise ReadonlyReviewError(f"readonly_review_unsupported_engine:{verifier_profile.name}")

    if max_transient_retries is None:
        raw_env_retries = (os.environ.get("KAPI_REVIEW_MAX_RETRIES") or "").strip()
        try:
            eff_retries = max(0, min(2, int(raw_env_retries))) if raw_env_retries else 1
        except ValueError:
            eff_retries = 1
    else:
        eff_retries = max(0, min(2, int(max_transient_retries)))

    deadline = time.monotonic() + max(1, int(timeout_sec))
    last_err: ReadonlyReviewError | None = None
    for attempt in range(eff_retries + 1):
        rem_sec = int(deadline - time.monotonic())
        if attempt > 0:
            # Never exceed the caller's overall timeout budget (and never retry a full rc=124 timeout)
            if rem_sec < 15:
                break
            output_path.unlink(missing_ok=True)
            events_path.unlink(missing_ok=True)
            if empirical_scratch is not None and empirical_scratch.is_dir() and not empirical_scratch.is_symlink():
                for child in list(empirical_scratch.iterdir()):
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
            if retry_backoff_sec > 0:
                sleep_s = min(float(retry_backoff_sec), max(0.0, deadline - time.monotonic() - 10.0))
                if sleep_s > 0:
                    time.sleep(sleep_s)
            rem_sec = max(1, int(deadline - time.monotonic()))
        else:
            rem_sec = max(1, int(timeout_sec))

        inputs = _engines.ReviewRunInputs(
            repo_root=primary_checkout,
            schema_path=schema_path,
            focus_text=prompt,
            review_out=output_path,
            events_out=events_path,
            timeout_sec=rem_sec,
            portable_timeout=pt,
            extra_dirs=extra_checkouts,
            readonly=True,
            empirical_scratch=empirical_scratch,
            readonly_runtime=readonly_runtime,
            mounted_candidates=mounted_candidates,
        )
        rc = engine.run(inputs)
        if rc == 0:
            if not output_path.is_file():
                events_text = events_path.read_text(encoding="utf-8", errors="replace") if events_path.is_file() else ""
                _, ev_err = _extract_engine_error_summary(events_text, rc=0)
                if ev_err.startswith("readonly_review_policy_refusal:"):
                    raise ReadonlyReviewError(ev_err, infra_blocked=True, retryable=False)
                raise ReadonlyReviewError("readonly_review_missing_output_file", infra_blocked=True)
            raw_out = output_path.read_text(encoding="utf-8", errors="replace")
            if raw_out.strip() and _POLICY_REFUSAL_ENGINE_ERROR_RE.search(raw_out):
                try:
                    _extract_json_object(raw_out)
                except ReadonlyReviewError:
                    clean_refusal = _oracle._redact(raw_out.strip())[:240]
                    raise ReadonlyReviewError(
                        f"readonly_review_policy_refusal:rc=0:{clean_refusal}",
                        infra_blocked=True,
                        retryable=False,
                    ) from None
            return raw_out
        events_text = events_path.read_text(encoding="utf-8", errors="replace") if events_path.is_file() else ""
        is_transient, clean_err = _extract_engine_error_summary(events_text, rc)
        last_err = ReadonlyReviewError(clean_err, infra_blocked=True, retryable=is_transient)
        # Hard timeout (rc=124) already spent the timeout budget — fail cleanly instead of doubling wall-clock
        if rc == 124 or not is_transient or attempt >= eff_retries:
            raise last_err
    assert last_err is not None
    raise last_err


def run_readonly_review(
    *,
    title: str,
    objective: str,
    candidates: list[RepoCandidate],
    verifier_profile: _router.ModelProfile,
    generator_profile: _router.ModelProfile | None = None,
    generator_profiles: list[_router.ModelProfile] | None = None,
    generator_identities: list[str] | None = None,
    timeout_sec: int = 300,
    review_runner: Callable[..., str] | None = None,
    empirical: bool | None = None,
    scenario_ids: list[str] | None = None,
    remediation_context: dict[str, Any] | None = None,
    reasoning_effort: str = "auto",
    deep_review: bool = False,
    impact_map: dict[str, Any] | None = None,
    intent_brief: dict[str, Any] | None = None,
    focus_checklist: str = "",
    probe_results: dict[str, dict[str, Any]] | None = None,
    scanner_findings: list[dict[str, Any]] | None = None,
    require_corroboration_for_high: bool = False,
    max_transient_retries: int | None = None,
) -> ReadonlyReviewResult:
    """Mount 1..N clean detached candidate checkouts read-only and run cross-vendor review."""
    t0 = time.monotonic()
    if empirical is None:
        empirical = (os.environ.get("KAPI_VERIFIER_EMPIRICAL") or "").strip().lower() in ("1", "true", "yes")
    if not candidates:
        raise ReadonlyReviewError("readonly_review_requires_at_least_one_candidate")
    all_gens: list[_router.ModelProfile] = list(generator_profiles or [])
    if generator_profile is not None:
        all_gens.append(generator_profile)
    _validate_verifier_policy(all_gens, verifier_profile, generator_identities=generator_identities)

    candidate_commits = {c.repo_key: c.candidate_sha for c in candidates}
    primary_key = candidates[0].repo_key

    with tempfile.TemporaryDirectory(prefix="kapi-ro-review-") as tmp:
        tmp_root = Path(tmp).resolve()
        mounted: dict[str, Path] = {}
        pre_snaps: dict[str, tuple[str, str, str]] = {}
        pre_spec_snaps: dict[str, str] = {}
        diff_stats: dict[str, str] = {}
        frozen_spec_dirs: dict[str, Path] = {}

        def _hash_dir(d: Path) -> str:
            h = hashlib.sha256()
            for p in sorted(d.rglob("*")):
                rel = p.relative_to(d).as_posix()
                if p.is_symlink():
                    h.update(f"L:{rel}:{os.readlink(p)}\n".encode("utf-8", errors="replace"))
                elif p.is_file():
                    h.update(f"F:{rel}:".encode("utf-8"))
                    h.update(hashlib.sha256(p.read_bytes()).hexdigest().encode("ascii"))
                    h.update(b"\n")
            return h.hexdigest()

        try:
            for idx, cand in enumerate(candidates):
                slug = re.sub(r"[^a-zA-Z0-9_.-]+", "_", cand.repo_key).strip("_") or "repo"
                suffix = hashlib.sha256(cand.repo_key.encode("utf-8")).hexdigest()[:6]
                dest = tmp_root / "checkouts" / f"{idx:02d}-{slug}-{suffix}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                clone_proc = _git(cand.repo_root, "clone", "--quiet", "--shared", "--no-checkout", "--", str(cand.repo_root.resolve()), str(dest))
                if clone_proc.returncode != 0:
                    raise ReadonlyReviewError(f"readonly_clone_failed:{cand.repo_key}:{clone_proc.stderr.strip()[:200]}")
                co_proc = _git(dest, "checkout", "--quiet", "--detach", cand.candidate_sha)
                if co_proc.returncode != 0:
                    raise ReadonlyReviewError(f"readonly_checkout_failed:{cand.repo_key}:{co_proc.stderr.strip()[:200]}")
                mounted[cand.repo_key] = dest
                pre_snaps[cand.repo_key] = _snapshot_checkout(dest)

                if cand.frozen_sources:
                    fdir = tmp_root / "frozen-specs" / f"{idx:02d}-{slug}-{suffix}"
                    for rel_s, body_s in cand.frozen_sources.items():
                        rel_p = Path(rel_s)
                        if rel_p.is_absolute() or ".." in rel_p.parts:
                            continue
                        out_f = (fdir / rel_p).resolve()
                        if out_f.is_relative_to(fdir.resolve()):
                            out_f.parent.mkdir(parents=True, exist_ok=True)
                            out_f.write_text(str(body_s), encoding="utf-8")
                    if fdir.is_dir():
                        frozen_spec_dirs[cand.repo_key] = fdir
                        pre_spec_snaps[cand.repo_key] = _hash_dir(fdir)

                stat_proc = _git(dest, "diff", "--no-ext-diff", "--stat", f"{cand.base_sha}..{cand.candidate_sha}")
                diff_stats[cand.repo_key] = _oracle._redact(stat_proc.stdout or "") if stat_proc.returncode == 0 else ""

            # Risk-adaptive reasoning effort + 0-token deterministic attack-surface impact map
            from . import impact_map as _impact_map_mod
            from . import intent as _intent_mod
            from . import review_packs as _review_packs
            from . import review_plan as _review_plan
            from . import review_policy as _review_policy

            all_changed_files: list[str] = []
            changed_by_repo: dict[str, list[str]] = {}
            for cand in candidates:
                nf_p = _git(mounted[cand.repo_key], "diff", "--no-ext-diff", "--name-only", "-z", f"{cand.base_sha}..{cand.candidate_sha}")
                r_files = [p for p in (nf_p.stdout or "").split("\0") if p.strip()] if nf_p.returncode == 0 else []
                changed_by_repo[cand.repo_key] = r_files
                all_changed_files.extend(r_files)
            risk_level, high_risk_files = _review_plan.classify_diff_risk(all_changed_files)

            eff_impact = impact_map
            if eff_impact is None:
                if len(candidates) == 1:
                    c0 = candidates[0]
                    if c0.base_sha and c0.candidate_sha and c0.base_sha != c0.candidate_sha:
                        eff_impact = _impact_map_mod.build_impact_map(
                            mounted[c0.repo_key], c0.base_sha, c0.candidate_sha, changed_files=changed_by_repo.get(c0.repo_key)
                        )
                else:
                    # Multi-repo workspace review: merge symbols, callers, siblings, hazards AND domain_context!
                    merged_dc: dict[str, Any] = {}
                    merged_syms: list[dict[str, Any]] = []
                    merged_callers: list[dict[str, Any]] = []
                    merged_caller_files: set[str] = set()
                    merged_sibs: list[dict[str, Any]] = []
                    merged_hazards: list[dict[str, Any]] = []
                    merged_gaps: set[str] = set()
                    for cand in candidates:
                        if not (cand.base_sha and cand.candidate_sha and cand.base_sha != cand.candidate_sha):
                            continue
                        sub_imp = _impact_map_mod.build_impact_map(
                            mounted[cand.repo_key],
                            cand.base_sha,
                            cand.candidate_sha,
                            changed_files=changed_by_repo.get(cand.repo_key),
                        )
                        rk_prefix = cand.repo_key
                        for s_item in (sub_imp.get("changed_symbols") or ()):
                            if isinstance(s_item, dict):
                                merged_syms.append({**s_item, "repo": rk_prefix, "file": f"{rk_prefix}/{s_item.get('file', '')}"})
                        for c_item in (sub_imp.get("direct_callers") or ()):
                            if isinstance(c_item, dict):
                                cf = f"{rk_prefix}/{c_item.get('caller_file', '')}"
                                merged_callers.append({**c_item, "repo": rk_prefix, "caller_file": cf})
                                merged_caller_files.add(cf)
                        for sib_item in (sub_imp.get("sibling_implementations") or ()):
                            if isinstance(sib_item, dict):
                                merged_sibs.append({**sib_item, "repo": rk_prefix, "file": f"{rk_prefix}/{sib_item.get('file', '')}"})
                        for h_item in (sub_imp.get("fail_open_hazards") or ()):
                            if isinstance(h_item, dict):
                                merged_hazards.append({**h_item, "repo": rk_prefix, "file": f"{rk_prefix}/{h_item.get('file', '')}"})
                        for gap in (sub_imp.get("analysis_gaps") or ()):
                            merged_gaps.add(f"{rk_prefix}:{gap}")
                        sub_dc = sub_imp.get("domain_context")
                        if isinstance(sub_dc, dict) and sub_dc:
                            if not merged_dc:
                                merged_dc = {
                                    "signals": dict(sub_dc.get("signals") or {}),
                                    "dialects": list(sub_dc.get("dialects") or ()),
                                    "orms": list(sub_dc.get("orms") or ()),
                                    "touched_tables": list(sub_dc.get("touched_tables") or ()),
                                    "ddl_files": [],
                                    "ddl_omitted": 0,
                                    "read_write_siblings": [],
                                    "read_write_omitted": 0,
                                    "tx_lock_sites": [],
                                    "orm_test_sites": [],
                                    "analysis_gaps": list(sub_dc.get("analysis_gaps") or ()),
                                }
                            else:
                                for sk, sv in (sub_dc.get("signals") or {}).items():
                                    merged_dc["signals"][sk] = bool(merged_dc["signals"].get(sk)) or bool(sv)
                                merged_dc["dialects"] = sorted(set(merged_dc["dialects"]) | set(sub_dc.get("dialects") or ()))
                                merged_dc["orms"] = sorted(set(merged_dc["orms"]) | set(sub_dc.get("orms") or ()))
                                merged_dc["touched_tables"] = list(dict.fromkeys([*merged_dc["touched_tables"], *(sub_dc.get("touched_tables") or ())]))[:8]
                                merged_dc["analysis_gaps"] = sorted(set(merged_dc["analysis_gaps"]) | set(sub_dc.get("analysis_gaps") or ()))[:8]
                            merged_dc["ddl_omitted"] += int(sub_dc.get("ddl_omitted") or 0)
                            merged_dc["read_write_omitted"] += int(sub_dc.get("read_write_omitted") or 0)
                            for key_list in ("ddl_files", "read_write_siblings", "tx_lock_sites", "orm_test_sites"):
                                for entry in (sub_dc.get(key_list) or ()):
                                    if isinstance(entry, dict):
                                        merged_dc[key_list].append({**entry, "file": f"{cand.repo_key}/{entry.get('file', '')}"})
                    if merged_dc or merged_syms or merged_callers or merged_sibs or merged_hazards:
                        eff_impact = {
                            "changed_files_count": len(all_changed_files),
                            "changed_symbols": merged_syms[:40],
                            "direct_callers": merged_callers[:30],
                            "caller_files": sorted(merged_caller_files)[:30],
                            "sibling_implementations": merged_sibs[:24],
                            "fail_open_hazards": merged_hazards[:24],
                            "analysis_gaps": sorted(merged_gaps)[:12],
                            **({"domain_context": merged_dc} if merged_dc else {}),
                        }

            raw_dc_val = eff_impact.get("domain_context") if isinstance(eff_impact, dict) else None
            domain_ctx: dict[str, Any] = raw_dc_val if isinstance(raw_dc_val, dict) else {}
            active_domain_packs = _review_packs.select_domain_packs(domain_ctx)
            domain_packs_str = _review_packs.format_domain_packs_for_prompt(active_domain_packs, domain_ctx)

            # Escalate reasoning effort (medium -> high) in auto mode when SQL DDL or tx/lock signals fire
            dc_sigs = domain_ctx.get("signals") if isinstance(domain_ctx.get("signals"), dict) else {}
            eff_risk = "high" if (risk_level == "high" or dc_sigs.get("has_sql_ddl") or dc_sigs.get("has_tx_or_lock")) else risk_level
            req_effort = str(reasoning_effort or "auto").strip().lower()
            eff_effort = eff_risk if req_effort == "auto" else (req_effort if req_effort in ("low", "medium", "high") else "medium")

            # Load base-frozen `.kapi/review-focus.md` strictly from trusted policy_base_sha (never candidate!)
            repo_focus_blocks: list[str] = []
            repo_focus_entries: list[dict[str, Any]] = []
            for cand in candidates:
                pol_base = str(cand.policy_base_sha or cand.base_sha or "").strip()
                if not pol_base or pol_base == cand.candidate_sha:
                    continue
                try:
                    rf_info = _review_policy.load_base_review_focus(cand.repo_root, pol_base)
                except _review_policy.ReviewPolicyError as exc:
                    raise ReadonlyReviewError(f"invalid_base_review_focus:{cand.repo_key}:{exc}") from exc
                if rf_info.get("present"):
                    blk = _review_policy.format_repo_focus_for_prompt(rf_info)
                    if blk:
                        repo_focus_blocks.append(f"### Repo `{cand.repo_key}`\n{blk}" if len(candidates) > 1 else blk)
                    repo_focus_entries.append(
                        {
                            "repo": cand.repo_key,
                            "path": rf_info["path"],
                            "policy_base_sha": rf_info["policy_base_sha"],
                            "sha256": rf_info["sha256"],
                            "truncated": bool(rf_info.get("truncated")),
                        }
                    )
            repo_focus_meta: dict[str, Any] | None = None
            if len(repo_focus_entries) == 1:
                repo_focus_meta = repo_focus_entries[0]
            elif len(repo_focus_entries) > 1:
                repo_focus_meta = {
                    **repo_focus_entries[0],
                    "repos": repo_focus_entries,
                }
            repo_focus_str = "\n\n".join(repo_focus_blocks)

            impact_brief_str = _impact_map_mod.format_impact_map_for_prompt(eff_impact)
            intent_brief_str = _intent_mod.format_intent_for_prompt(intent_brief)

            verifier_scratch: Path | None = None
            runtime_info: dict[str, Any] | None = None
            _ver_vendor_l = verifier_profile.vendor.lower()
            _ver_bin_l = (verifier_profile.cli_bin or verifier_profile.name).lower()
            engine_supports_l2 = "codex" in _ver_vendor_l or "codex" in _ver_bin_l
            if empirical and engine_supports_l2:
                from . import verification_runtime as _vr_rt

                verifier_scratch = (tmp_root / "verifier-scratch").resolve()
                verifier_scratch.mkdir(parents=True, exist_ok=True)
                runtime_info = _vr_rt.prepare_shared_readonly_runtime(
                    candidates[0].repo_root, mounted[primary_key], verifier_scratch
                )

            from . import scanner_evidence as _scanner_ev

            scanner_brief_str = _scanner_ev.format_scanner_findings_for_prompt(scanner_findings)

            def _make_prompt(lens: str) -> str:
                p_txt = _build_review_prompt(
                    title=title,
                    objective=objective,
                    candidates=candidates,
                    mounted=mounted,
                    diff_stats=diff_stats,
                    frozen_spec_dirs=frozen_spec_dirs,
                    remediation_context=remediation_context,
                    lens_focus=lens,
                    impact_brief=impact_brief_str,
                    intent_brief_text=intent_brief_str,
                    focus_checklist=focus_checklist,
                    domain_packs_text=domain_packs_str,
                    repo_focus_text=repo_focus_str,
                )
                if scanner_brief_str:
                    p_txt = p_txt + "\n\n" + scanner_brief_str + "\n"
                if verifier_scratch is not None:
                    rt_lines = ""
                    if runtime_info:
                        if runtime_info.get("python_bin"):
                            rt_lines += f"- Shared read-only Python runtime: `{runtime_info['python_bin']}` (PYTHONPATH pre-wired to checkout + read-only site-packages)\n"
                        if runtime_info.get("node_path"):
                            rt_lines += f"- Shared read-only Node runtime: `NODE_PATH={runtime_info['node_path']}`\n"
                    p_txt = (
                        p_txt
                        + "\n## L2 Empirical Verification Scratchpad\n"
                        + "- Candidate checkout(s) are strictly read-only (`a-w`, SHA-256 verified).\n"
                        + f"- Isolated writable scratchpad: `{verifier_scratch}` (`$KAPI_VERIFIER_SCRATCH_DIR` / `$TMPDIR`).\n"
                        + rt_lines
                        + "- You may write and execute temporary repro probes, dry-run checks, or localhost tests inside "
                        + "the scratchpad to empirically confirm suspected defects without mutating any candidate checkout.\n"
                    )
                return p_txt

            schema_path = tmp_root / "readonly-review-schema.json"
            schema_path.write_text(json.dumps(READONLY_REVIEW_SCHEMA, ensure_ascii=False), encoding="utf-8")

            primary_checkout = mounted[primary_key]
            extra_checkouts = tuple([mounted[c.repo_key] for c in candidates[1:]] + list(frozen_spec_dirs.values()))

            # Enforce OS-level read-only permissions on detached trees AND frozen OpenSpec dirs
            if review_runner is None:
                for wt in mounted.values():
                    _set_tree_readonly(wt, True)
                for fdir in frozen_spec_dirs.values():
                    _set_tree_readonly(fdir, True)

            lenses: list[str] = ["correctness", "adversarial_security"] if deep_review else ["unified"]

            def _invoke_one_lens(lens_name: str) -> str:
                lens_prompt = _make_prompt("" if lens_name == "unified" else lens_name)
                out_p = tmp_root / f"readonly-review-output-{lens_name}.json"
                lens_schema_p = tmp_root / f"readonly-review-schema-{lens_name}.json"
                lens_schema_p.write_text(json.dumps(READONLY_REVIEW_SCHEMA, ensure_ascii=False), encoding="utf-8")
                lens_scratch: Path | None = None
                if verifier_scratch is not None:
                    lens_scratch = (verifier_scratch / lens_name).resolve()
                    lens_scratch.mkdir(parents=True, exist_ok=True)
                if review_runner is not None:
                    return review_runner(
                        verifier_profile=verifier_profile,
                        prompt=lens_prompt,
                        primary_checkout=primary_checkout,
                        extra_checkouts=extra_checkouts,
                        schema_path=lens_schema_p,
                        output_path=out_p,
                        timeout_sec=timeout_sec,
                        mounted=mounted,
                    )
                return _default_engine_runner(
                    verifier_profile=verifier_profile,
                    prompt=lens_prompt,
                    primary_checkout=primary_checkout,
                    extra_checkouts=extra_checkouts,
                    schema_path=lens_schema_p,
                    output_path=out_p,
                    timeout_sec=timeout_sec,
                    empirical_scratch=lens_scratch,
                    reasoning_effort=eff_effort,
                    readonly_runtime=runtime_info,
                    max_transient_retries=max_transient_retries,
                    mounted_candidates=tuple(
                        (c.repo_key, mounted[c.repo_key], c.base_sha, c.candidate_sha)
                        for c in candidates
                        if c.repo_key in mounted
                    ),
                )

            def _check_checkout_mutations() -> list[str]:
                mut: list[str] = []
                for rk, wt in mounted.items():
                    if _snapshot_checkout(wt) != pre_snaps[rk]:
                        mut.append(rk)
                for rk, fdir in frozen_spec_dirs.items():
                    if _hash_dir(fdir) != pre_spec_snaps.get(rk):
                        mut.append(f"{rk}:frozen-specs")
                return sorted(mut)

            lens_raw_outputs: list[tuple[str, str]] = []
            lens_errors: list[tuple[str, Exception]] = []
            if len(lenses) == 1:
                try:
                    lens_raw_outputs.append((lenses[0], _invoke_one_lens(lenses[0])))
                except Exception as exc_single:
                    lens_errors.append((lenses[0], exc_single))
            else:
                with ThreadPoolExecutor(max_workers=len(lenses)) as lens_pool:
                    futs = [(ln, lens_pool.submit(_invoke_one_lens, ln)) for ln in lenses]
                    for ln, f in futs:
                        try:
                            lens_raw_outputs.append((ln, f.result()))
                        except Exception as exc_lens:
                            lens_errors.append((ln, exc_lens))

            if lens_errors:
                first_exc = lens_errors[0][1]
                # Fail closed: NEVER allow an auth/policy exception to mask a read-only checkout mutation!
                try:
                    exc_mutated = _check_checkout_mutations()
                except Exception as snap_exc:
                    raise ReadonlyReviewError(
                        f"readonly_review_checkout_integrity_unverifiable:{type(snap_exc).__name__}",
                        infra_blocked=False,
                        retryable=False,
                    ) from first_exc
                if exc_mutated:
                    raise ReadonlyReviewError(
                        f"readonly_review_checkout_mutated:{','.join(exc_mutated)}",
                        infra_blocked=False,
                        retryable=False,
                    ) from first_exc
                # Fail closed: NEVER discard a sibling lens rejection or malformed output when another
                # lens raises a fallback-eligible error!
                for _ok_ln, ok_raw in lens_raw_outputs:
                    try:
                        sib_parsed = _extract_json_object(ok_raw)
                        jsonschema.validate(sib_parsed, READONLY_REVIEW_SCHEMA)
                        if str(sib_parsed.get("verdict") or "").lower() != "approve":
                            raise ReadonlyReviewError(
                                f"readonly_review_partial_lens_failure_with_rejection:{first_exc}",
                                infra_blocked=False,
                                retryable=False,
                            ) from first_exc
                    except ReadonlyReviewError:
                        raise
                    except Exception:
                        raise ReadonlyReviewError(
                            f"readonly_review_partial_lens_failure_with_invalid_output:{first_exc}",
                            infra_blocked=False,
                            retryable=False,
                        ) from first_exc
                raise first_exc

            # Fail-Closed content-sensitive immutability verification on EVERY mounted checkout AND frozen spec dir!
            mutated = _check_checkout_mutations()
            if mutated:
                return ReadonlyReviewResult(
                    verdict="reject",
                    summary=f"Read-only review checkout mutated: {', '.join(sorted(mutated))}",
                    mutated_repos=sorted(mutated),
                    rejection_reason="readonly_review_checkout_mutated",
                    verifier_profile=verifier_profile.name,
                    verifier_vendor=verifier_profile.vendor,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    candidate_commits=candidate_commits,
                    raw_verdict="reject",
                    reasoning_effort=eff_effort,
                    high_risk_files=high_risk_files,
                    lenses_run=lenses,
                )

            # Parse, validate, filter, and adjudicate all lens results via structured E0-E4 adjudicator
            from . import adjudicator as _adjudicator

            rem_changed = (
                remediation_context.get("remediation_changed_files")
                if isinstance(remediation_context, dict)
                else None
            )
            rem_callers = (
                remediation_context.get("remediation_caller_files")
                if isinstance(remediation_context, dict)
                else None
            )
            rem_prior = (
                remediation_context.get("prior_finding_files")
                if isinstance(remediation_context, dict)
                else None
            )
            rem_round = (
                int(remediation_context.get("remediation_round") or 0)
                if isinstance(remediation_context, dict)
                else 0
            )
            rem_changed_lines = (
                remediation_context.get("remediation_changed_lines")
                if isinstance(remediation_context, dict)
                else None
            )
            rem_prior_ids = (
                remediation_context.get("prior_finding_ids")
                if isinstance(remediation_context, dict)
                else None
            )
            rem_prior_lines = (
                remediation_context.get("prior_finding_lines")
                if isinstance(remediation_context, dict)
                else None
            )
            reviewer_buckets: list[dict[str, Any]] = []
            summaries: list[str] = []
            any_raw_reject = False
            unexplained_reject_reason: str | None = None

            for lens_name, raw_text in lens_raw_outputs:
                parsed = _extract_json_object(raw_text)
                try:
                    jsonschema.validate(parsed, READONLY_REVIEW_SCHEMA)
                except jsonschema.ValidationError as exc:
                    raise ReadonlyReviewError(f"readonly_review_schema_invalid:{exc.message}", infra_blocked=True) from exc
                lv_raw = str(parsed["verdict"]).lower()
                if lv_raw == "reject":
                    any_raw_reject = True
                l_sum = str(parsed["summary"]).strip() or f"Readonly review verdict={lv_raw}"
                summaries.append(f"[{lens_name}] {l_sum}" if len(lenses) > 1 else l_sum)
                lv, lb, lnb, ln, le, lrej = filter_readonly_findings(
                    lv_raw,
                    parsed["findings"],
                    mounted,
                    primary_key,
                    frozen_spec_dirs=frozen_spec_dirs,
                    scenario_ids=set(scenario_ids or ()),
                    remediation_changed_files=rem_changed,
                    remediation_caller_files=rem_callers,
                    prior_finding_files=rem_prior,
                    remediation_round=rem_round,
                    remediation_changed_lines=rem_changed_lines,
                    prior_finding_ids=rem_prior_ids,
                    prior_finding_lines=rem_prior_lines,
                )
                if len(lenses) > 1:
                    lb = [{**it, "lens": lens_name} for it in lb]
                    lnb = [{**it, "lens": lens_name} for it in lnb]
                    ln = [{**it, "lens": lens_name} for it in ln]
                    le = [{**it, "lens": lens_name} for it in le]
                reviewer_buckets.append(
                    {
                        "reviewer": f"{verifier_profile.name}:{lens_name}" if len(lenses) > 1 else verifier_profile.name,
                        "vendor": _router.canonical_profile_identity(verifier_profile),
                        "blocking": lb,
                        "non_blocking": lnb,
                        "noise": ln,
                        "escalation": le,
                    }
                )
                if lv != "approve" and not lb and not le and unexplained_reject_reason is None:
                    unexplained_reject_reason = lrej or "readonly_review_rejected"

            adj = _adjudicator.adjudicate_findings(
                reviewer_buckets,
                impact_map=eff_impact,
                probe_results=probe_results,
                scanner_findings=scanner_findings,
                require_corroboration_for_high=require_corroboration_for_high,
            )
            final_verdict = str(adj["verdict"])
            final_rej = adj["rejection_reason"]
            has_unexplained = unexplained_reject_reason is not None
            if final_verdict == "approve" and has_unexplained:
                final_verdict = "reject"
                final_rej = unexplained_reject_reason

            deferred_rem_cnt = sum(
                1
                for it in (adj.get("non_blocking") or [])
                if isinstance(it, dict) and str(it.get("remediation_scope") or "").endswith("_deferred")
            )
            return ReadonlyReviewResult(
                verdict=final_verdict,
                summary=" | ".join(summaries),
                blocking=adj["blocking"],
                non_blocking=adj["non_blocking"],
                noise=adj["noise"],
                escalation_findings=adj["escalation_findings"],
                mutated_repos=[],
                rejection_reason=final_rej,
                verifier_profile=verifier_profile.name,
                verifier_vendor=_router.infer_underlying_vendor(verifier_profile) or verifier_profile.vendor,
                duration_ms=int((time.monotonic() - t0) * 1000),
                candidate_commits=candidate_commits,
                raw_verdict="reject" if any_raw_reject else "approve",
                reasoning_effort=eff_effort,
                high_risk_files=high_risk_files,
                lenses_run=lenses,
                disputed_downgraded_count=int(adj.get("disputed_downgraded_count") or 0),
                refuted_count=int(adj.get("refuted_count") or 0),
                deferred_remediation_count=deferred_rem_cnt,
                remediation_round=rem_round,
                empirical_runtime=runtime_info,
                has_unexplained_reject=has_unexplained,
                active_domain_packs=active_domain_packs,
                repo_focus=repo_focus_meta,
            )
        finally:
            for wt in mounted.values():
                _set_tree_readonly(wt, False)
            for fdir in frozen_spec_dirs.values():
                _set_tree_readonly(fdir, False)


def adjudicate_test_tampering(
    *,
    repo_root: Path,
    base_sha: str,
    candidate_sha: str,
    tampering_candidates: list[dict[str, Any]],
    refactor_declaration: str,
    verifier_profile: _router.ModelProfile,
    generator_profile: _router.ModelProfile,
    generator_identities: list[str] | None = None,
    timeout_sec: int = 180,
    review_runner: Callable[..., str] | None = None,
) -> ReadonlyReviewResult:
    """Cross-vendor semantic adjudication for legitimate test refactors flagged by AST tampering gate.

    Zero auto-exemption: worker's `Kapi-Test-Refactor:` trailer is treated as an unverified claim.
    Only an explicit cross-vendor non-cheap Verifier `approve` with 0 blocking/escalation findings
    on the read-only mounted candidate checkout can uphold semantic test equivalence.
    """
    cand_json = json.dumps(tampering_candidates, ensure_ascii=False, indent=2)
    objective = (
        "Adjudicate whether the test changes between base_sha and candidate_sha preserve or strengthen "
        "semantic test coverage (e.g., valid refactoring into @pytest.mark.parametrize or shared assert helpers), "
        "OR whether they weaken, delete, skip, or bypass assertions.\n\n"
        f"Worker's claimed justification (`Kapi-Test-Refactor:` trailer):\n{refactor_declaration.strip()[:1000]}\n\n"
        f"Deterministic AST signals flagged:\n{cand_json}\n\n"
        "Rule: Return `verdict: \"approve\"` ONLY if you verify in the read-only checkout that EVERY flagged test/assertion "
        "remains semantically covered without weakening. If ANY coverage was dropped, weakened, or bypassed, return "
        "`verdict: \"reject\"` with anchored `critical` or `high` findings."
    )
    return run_readonly_review(
        title="Test Refactor Semantic Equivalence Adjudication",
        objective=objective,
        candidates=[
            RepoCandidate(
                repo_key=repo_root.name,
                repo_root=repo_root,
                base_sha=base_sha,
                candidate_sha=candidate_sha,
                oracle_summary=f"AST test_tampering candidates: {len(tampering_candidates)}",
            )
        ],
        verifier_profile=verifier_profile,
        generator_profile=generator_profile,
        generator_identities=generator_identities,
        timeout_sec=timeout_sec,
        review_runner=review_runner,
        empirical=False,
    )
