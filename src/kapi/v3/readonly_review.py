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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import jsonschema

from .. import engines as _engines
from .. import pipeline as _pipeline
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
                        "enum": [
                            "contract-break",
                            "bug",
                            "security",
                            "missing-requirement",
                            "regression",
                            "infra-oracle-gap",
                            "style",
                            "noise",
                        ],
                    },
                    "repo": {"type": "string"},
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "issue": {"type": "string"},
                    "fix": {"type": "string"},
                },
            },
        },
    },
}

_STYLE_DEFECT_TYPES = frozenset({"style", "noise"})
_STYLE_ISSUE_RE = re.compile(
    r"(?i)\b(style|formatting|naming convention|nit|nitpick|whitespace|comment wording|typo)\b"
)


class ReadonlyReviewError(ValueError):
    """Raised when readonly sandboxed review configuration violates Kapi invariants."""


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
    diff_p = subprocess.run(
        ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "diff", "HEAD"],
        capture_output=True,
        timeout=60,
        check=False,
    )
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
    """Return True if a non-cheap CLI profile can run read-only sandboxed review (Codex/Claude)."""
    if verifier_profile.adapter != "cli" or is_cheap_or_mimo_verifier(verifier_profile):
        return False
    vendor_l = verifier_profile.vendor.lower()
    bin_l = (verifier_profile.cli_bin or "").lower()
    return (
        "codex" in vendor_l
        or "codex" in bin_l
        or "anthropic" in vendor_l
        or "claude" in bin_l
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
    """Enforce Generation ⊥ Verification (canonical upstream) and forbid cheap/MiMo verifiers."""
    if is_cheap_or_mimo_verifier(verifier_profile):
        raise ReadonlyReviewError(
            f"readonly_verifier_cheap_forbidden:{verifier_profile.name} (tier={verifier_profile.tier})"
        )
    for gp in generator_profiles:
        gen_ident = _router.canonical_profile_identity(gp)
        if _router.identities_conflict(gen_ident, verifier_profile):
            raise ReadonlyReviewError(
                f"readonly_cross_vendor_violation:generator={gp.name}({gen_ident}),verifier={verifier_profile.name}"
            )
    for raw_ident in generator_identities or ():
        ident = str(raw_ident or "").strip()
        if ident and _router.identities_conflict(ident, verifier_profile):
            raise ReadonlyReviewError(
                f"readonly_cross_vendor_violation:generator_identity={ident},verifier={verifier_profile.name}"
            )


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        raise ReadonlyReviewError("readonly_review_empty_output")
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            parsed = json.loads(text[start : end + 1])
        else:
            raise ReadonlyReviewError(f"readonly_review_invalid_json:{exc}") from exc
    if not isinstance(parsed, dict):
        raise ReadonlyReviewError("readonly_review_non_object_json")
    return parsed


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
    dtype = str(finding.get("defect_type") or "").lower()
    raw_file = finding.get("file")
    if dtype == "missing-requirement" and scenario_ids:
        valid_sids = {s for s in scenario_ids if isinstance(s, str) and s.strip()}
        if isinstance(raw_file, str) and raw_file.strip().startswith("openspec:"):
            sid = raw_file.strip()[len("openspec:") :].strip()
            if sid and sid in valid_sids:
                return True
    if not isinstance(raw_file, str) or not raw_file.strip() or raw_file.strip() in ("-", "N/A", "none"):
        return False
    raw_line = finding.get("line")
    if isinstance(raw_line, bool) or not isinstance(raw_line, int) or raw_line < 1:
        return False
    rel_clean = raw_file.strip()
    repo_key = finding.get("repo")
    if not isinstance(repo_key, str) or repo_key not in mounted:
        matched_key = next((rk for rk in mounted if rel_clean.startswith(rk + "/")), None)
        repo_key = matched_key or default_repo_key
    root = mounted[repo_key].resolve()
    rel = rel_clean[len(repo_key) + 1 :] if rel_clean.startswith(repo_key + "/") else rel_clean
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        return False
    candidate = (root / p).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    if candidate.is_file():
        return True
    if dtype == "missing-requirement" and frozen_spec_dirs and repo_key in frozen_spec_dirs:
        froot = frozen_spec_dirs[repo_key].resolve()
        fcand = (froot / p).resolve()
        try:
            fcand.relative_to(froot)
        except ValueError:
            return False
        if fcand.is_file():
            return True
    return False


def filter_readonly_findings(
    raw_verdict: str,
    raw_findings: list[dict[str, Any]],
    mounted: dict[str, Path],
    default_repo_key: str,
    *,
    frozen_spec_dirs: dict[str, Path] | None = None,
    scenario_ids: set[str] | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Deterministically classify findings into blocking, non_blocking, noise, and escalation_findings."""
    blocking: list[dict[str, Any]] = []
    non_blocking: list[dict[str, Any]] = []
    noise: list[dict[str, Any]] = []
    escalation: list[dict[str, Any]] = []

    for row in raw_findings:
        if not isinstance(row, dict):
            continue
        sev = str(row.get("severity") or "medium").lower()
        dtype = str(row.get("defect_type") or "bug").lower()
        issue = str(row.get("issue") or "")
        anchored = _resolve_finding_anchor(
            row,
            mounted,
            default_repo_key,
            frozen_spec_dirs=frozen_spec_dirs,
            scenario_ids=scenario_ids,
        )
        is_style = dtype in _STYLE_DEFECT_TYPES or (dtype == "bug" and bool(_STYLE_ISSUE_RE.search(issue)) and not anchored)

        enriched = {
            **row,
            "severity": sev,
            "defect_type": dtype,
            "anchored": anchored,
        }
        if sev == "critical":
            if anchored and not is_style:
                blocking.append(enriched)
            else:
                escalation.append({**enriched, "escalation_reason": "unanchored_or_unverified_critical"})
        elif sev == "high":
            if anchored and not is_style:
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
        if noise and not raw_findings_had_substance(raw_findings, noise):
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
) -> str:
    """Invoke the REAL CodexEngine or ClaudeEngine (L1 strict read-only, or L2 empirical scratch)."""
    vendor_l = verifier_profile.vendor.lower()
    bin_l = (verifier_profile.cli_bin or verifier_profile.name).lower()
    events_path = output_path.parent / "readonly-review.events.log"
    pt = portable_timeout or _pipeline._portable_timeout_bin(None)

    if "codex" in vendor_l or "codex" in bin_l:
        raw_bin = verifier_profile.cli_bin or "codex"
        resolved_bin = shutil.which(raw_bin) or (raw_bin if Path(raw_bin).is_file() else None)
        if not resolved_bin:
            raise ReadonlyReviewError(f"readonly_review_binary_missing:{raw_bin}")
        strict_schema = _schema.to_codex_strict_schema(READONLY_REVIEW_SCHEMA)
        schema_path.write_text(json.dumps(strict_schema, ensure_ascii=False), encoding="utf-8")
        engine: _engines.ReviewEngine = _engines.CodexEngine(
            resolved_bin,
            model=verifier_profile.model or None,
            reasoning_effort="medium",
        )
    elif "anthropic" in vendor_l or "claude" in bin_l:
        raw_bin = verifier_profile.cli_bin or "claude"
        resolved_bin = shutil.which(raw_bin) or (raw_bin if Path(raw_bin).is_file() else None)
        if not resolved_bin:
            raise ReadonlyReviewError(f"readonly_review_binary_missing:{raw_bin}")
        engine = _engines.ClaudeEngine(
            resolved_bin,
            model=verifier_profile.model or None,
        )
    else:
        raise ReadonlyReviewError(f"readonly_review_unsupported_engine:{verifier_profile.name}")

    inputs = _engines.ReviewRunInputs(
        repo_root=primary_checkout,
        schema_path=schema_path,
        focus_text=prompt,
        review_out=output_path,
        events_out=events_path,
        timeout_sec=timeout_sec,
        portable_timeout=pt,
        extra_dirs=extra_checkouts,
        readonly=True,
        empirical_scratch=empirical_scratch,
    )
    rc = engine.run(inputs)
    if rc != 0:
        tail = events_path.read_text(encoding="utf-8", errors="replace")[-400:] if events_path.is_file() else ""
        raise ReadonlyReviewError(f"readonly_review_engine_failed:rc={rc}:{tail}")
    if not output_path.is_file():
        raise ReadonlyReviewError("readonly_review_missing_output_file")
    return output_path.read_text(encoding="utf-8", errors="replace")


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
                clone_proc = _git(
                    cand.repo_root,
                    "clone",
                    "--quiet",
                    "--shared",
                    "--no-checkout",
                    "--",
                    str(cand.repo_root.resolve()),
                    str(dest),
                )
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

            prompt = _build_review_prompt(
                title=title,
                objective=objective,
                candidates=candidates,
                mounted=mounted,
                diff_stats=diff_stats,
                frozen_spec_dirs=frozen_spec_dirs,
            )
            verifier_scratch: Path | None = None
            # Only advertise & provision L2 empirical scratchpad when the verifier engine actually
            # supports OS-sandboxed L2 execution (Codex). Claude keeps Bash disabled in readonly=True.
            _ver_vendor_l = verifier_profile.vendor.lower()
            _ver_bin_l = (verifier_profile.cli_bin or verifier_profile.name).lower()
            engine_supports_l2 = "codex" in _ver_vendor_l or "codex" in _ver_bin_l
            if empirical and engine_supports_l2:
                verifier_scratch = (tmp_root / "verifier-scratch").resolve()
                verifier_scratch.mkdir(parents=True, exist_ok=True)
                prompt = (
                    prompt
                    + "\n## L2 Empirical Verification Scratchpad\n"
                    + f"- Candidate checkout(s) are strictly read-only (`a-w`, SHA-256 verified).\n"
                    + f"- Isolated writable scratchpad: `{verifier_scratch}` (`$KAPI_VERIFIER_SCRATCH_DIR` / `$TMPDIR`).\n"
                    + "- You may write and execute temporary repro probes, dry-run checks, or localhost tests inside "
                    + "the scratchpad to empirically confirm suspected defects without mutating any candidate checkout.\n"
                )
            schema_path = tmp_root / "readonly-review-schema.json"
            output_path = tmp_root / "readonly-review-output.json"
            schema_path.write_text(json.dumps(READONLY_REVIEW_SCHEMA, ensure_ascii=False), encoding="utf-8")

            primary_checkout = mounted[primary_key]
            extra_checkouts = tuple(
                [mounted[c.repo_key] for c in candidates[1:]] + list(frozen_spec_dirs.values())
            )

            # Enforce OS-level read-only permissions on detached trees AND frozen OpenSpec dirs
            if review_runner is None:
                for wt in mounted.values():
                    _set_tree_readonly(wt, True)
                for fdir in frozen_spec_dirs.values():
                    _set_tree_readonly(fdir, True)

            if review_runner is not None:
                raw_text = review_runner(
                    verifier_profile=verifier_profile,
                    prompt=prompt,
                    primary_checkout=primary_checkout,
                    extra_checkouts=extra_checkouts,
                    schema_path=schema_path,
                    output_path=output_path,
                    timeout_sec=timeout_sec,
                    mounted=mounted,
                )
            else:
                raw_text = _default_engine_runner(
                    verifier_profile=verifier_profile,
                    prompt=prompt,
                    primary_checkout=primary_checkout,
                    extra_checkouts=extra_checkouts,
                    schema_path=schema_path,
                    output_path=output_path,
                    timeout_sec=timeout_sec,
                    empirical_scratch=verifier_scratch,
                )

            # Fail-Closed content-sensitive immutability verification on EVERY mounted checkout AND frozen spec dir!
            mutated: list[str] = []
            for rk, wt in mounted.items():
                if _snapshot_checkout(wt) != pre_snaps[rk]:
                    mutated.append(rk)
            for rk, fdir in frozen_spec_dirs.items():
                if _hash_dir(fdir) != pre_spec_snaps.get(rk):
                    mutated.append(f"{rk}:frozen-specs")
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
                )

            parsed = _extract_json_object(raw_text)
            try:
                jsonschema.validate(parsed, READONLY_REVIEW_SCHEMA)
            except jsonschema.ValidationError as exc:
                raise ReadonlyReviewError(f"readonly_review_schema_invalid:{exc.message}") from exc
            raw_verdict = str(parsed["verdict"]).lower()
            summary = str(parsed["summary"]).strip() or f"Readonly review verdict={raw_verdict}"
            raw_findings = parsed["findings"]

            verdict, blocking, non_blocking, noise, escalation, rej = filter_readonly_findings(
                raw_verdict,
                raw_findings,
                mounted,
                primary_key,
                frozen_spec_dirs=frozen_spec_dirs,
                scenario_ids=set(scenario_ids or ()),
            )
            return ReadonlyReviewResult(
                verdict=verdict,
                summary=summary,
                blocking=blocking,
                non_blocking=non_blocking,
                noise=noise,
                escalation_findings=escalation,
                mutated_repos=[],
                rejection_reason=rej,
                verifier_profile=verifier_profile.name,
                verifier_vendor=verifier_profile.vendor,
                duration_ms=int((time.monotonic() - t0) * 1000),
                candidate_commits=candidate_commits,
                raw_verdict=raw_verdict,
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
