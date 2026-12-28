"""Progressive checkpoint planning, remediation-aware review context, risk classification,
and changed-test coverage guard.

Solves Big-Bang final review whack-a-mole and Oracle blind spots without altering DDL_31:
1. Fingerprints structured review findings and builds delta-prioritized remediation context
   (`prev_rejected_sha..candidate_sha` + prior blocking findings) from the NEWEST compatible
   final rejection while preserving full `frozen_base..candidate_sha` cumulative safety authority
   for `critical` findings.
2. Evaluates risk-based progressive checkpoints (`--verifier-review progressive`) capped at
   `MAX_PROGRESSIVE_CHECKPOINTS` using unbounded chronological store queries.
3. Classifies high-risk diff surfaces for risk-adaptive Codex reasoning effort (`medium` -> `high`).
4. Detects newly added/modified test files omitted from narrowed `.kapi/verify.toml` commands.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from pathlib import Path
from typing import Any

MAX_PROGRESSIVE_CHECKPOINTS: int = 2
PROGRESSIVE_DIFF_LINES_THRESHOLD: int = 1200
PROGRESSIVE_FILES_THRESHOLD: int = 15
PROGRESSIVE_HIGH_RISK_LINES_THRESHOLD: int = 150

_HIGH_RISK_PATH_RE = re.compile(
    r"(?:^|/)(?:migrations?|schemas?|sql|auth|security|rbac|permissions?|contracts?|openapi|proto|kb_retrieve|revocation|crypto|billing|payments?|sessions?|tokens?)"
    r"|\.(?:sql|prisma|graphql|proto)$"
    r"|(?:^|/)(?:schema|models|types|store|router|permissions|auth|security|browse)\.[a-z0-9]+$",
    re.IGNORECASE,
)

_PY_TEST_FILE_RE = re.compile(r"(?:^|/)(?:test_[^/]+\.py|[^/]+_test\.py)$", re.IGNORECASE)
_JS_TEST_FILE_RE = re.compile(r"\.(?:test|spec)\.(?:ts|tsx|js|jsx|mjs|cjs)$", re.IGNORECASE)
_GO_TEST_FILE_RE = re.compile(r"_test\.go$", re.IGNORECASE)
_RS_TEST_FILE_RE = re.compile(r"_test\.rs$", re.IGNORECASE)


def normalize_finding_path(raw_file: Any, *, repo_key: str = "") -> str:
    """Normalize a repo-relative finding path with `posixpath.normpath` for deterministic matching."""
    text = str(raw_file or "").strip().replace("\\", "/")
    if not text:
        return ""
    norm = posixpath.normpath(text)
    if norm in (".", "..") or norm.startswith("../"):
        return ""
    norm = norm.lstrip("/")
    if repo_key and norm.startswith(repo_key + "/"):
        norm = norm[len(repo_key) + 1 :]
        norm = posixpath.normpath(norm).lstrip("/")
    return "" if norm in (".", "..") else norm


def fingerprint_finding(finding: dict[str, Any], *, default_repo_key: str = "") -> str:
    """Return a stable 16-hex fingerprint for a review finding (used for history/dedup, never security suppression)."""
    repo = str(finding.get("repo") or default_repo_key or "").strip().lower()
    rel = normalize_finding_path(finding.get("file"), repo_key=repo).lower()
    dtype = str(finding.get("defect_type") or "bug").strip().lower()
    issue_norm = re.sub(r"\s+", " ", str(finding.get("issue") or "").strip().lower())[:160]
    raw = f"{repo}|{rel}|{dtype}|{issue_norm}"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def classify_diff_risk(changed_files: list[str]) -> tuple[str, list[str]]:
    """Classify diff risk level (`'high'` vs `'medium'`) and return matched high-risk file paths."""
    matched: list[str] = []
    for raw in changed_files:
        norm = normalize_finding_path(raw)
        if norm and _HIGH_RISK_PATH_RE.search(norm):
            matched.append(norm)
    matched_unique = sorted(set(matched))
    return ("high" if matched_unique else "medium"), matched_unique


def _classify_test_file_family(norm_path: str) -> str:
    """Return collectible test runner family (`python`|`js_ts`|`go`|`rust`) or `''` for non-test/fixture files.

    Explicitly excludes `conftest.py`, `__init__.py`, `helpers.py`, and fixture data modules so
    `pytest` is never invoked directly on non-collectible supporting files (exit code 5).
    """
    if not norm_path:
        return ""
    if _PY_TEST_FILE_RE.search(norm_path):
        return "python"
    if _JS_TEST_FILE_RE.search(norm_path):
        return "js_ts"
    if _GO_TEST_FILE_RE.search(norm_path):
        return "go"
    if _RS_TEST_FILE_RE.search(norm_path):
        return "rust"
    return ""


def detect_uncovered_changed_tests(
    changed_files: list[str],
    verify_commands: list[str],
    *,
    command_cwds: list[str] | None = None,
) -> list[str]:
    """Return collectible changed/added test files excluded by narrowed test commands, computed per runner family.

    - Only evaluates collectible test modules (`test_*.py`, `*_test.py`, `*.test|spec.{ts,tsx,js,jsx}`, `*_test.go|rs`).
    - Evaluates coverage independently per language/runner family so `npm test` NEVER masks uncovered `.py` tests.
    - Normalizes `./` prefixes and working directories, and treats narrowed selectors (`::test_a`, `-k`, `-m`)
      conservatively as NOT covering the whole file.
    """
    import shlex as _shlex

    by_family: dict[str, list[str]] = {}
    for raw in changed_files:
        norm = normalize_finding_path(raw)
        fam = _classify_test_file_family(norm)
        if fam:
            by_family.setdefault(fam, []).append(norm)
    if not by_family:
        return []

    family_runner_res: dict[str, re.Pattern[str]] = {
        "python": re.compile(r"\b(?:pytest|unittest)\b", re.IGNORECASE),
        "js_ts": re.compile(r"\b(?:vitest|jest|mocha|npm\s+test|pnpm\s+test|bun\s+test|yarn\s+test)\b", re.IGNORECASE),
        "go": re.compile(r"\bgo\s+test\b", re.IGNORECASE),
        "rust": re.compile(r"\bcargo\s+test\b", re.IGNORECASE),
    }
    cwds = list(command_cwds or [])
    while len(cwds) < len(verify_commands):
        cwds.append(".")

    uncovered: list[str] = []
    for fam, files in by_family.items():
        runner_re = family_runner_res[fam]
        fam_cmds = [
            (str(cmd or "").strip(), normalize_finding_path(cwds[i]) if cwds[i] not in (".", "./", "") else "")
            for i, cmd in enumerate(verify_commands)
            if runner_re.search(str(cmd or ""))
        ]
        if not fam_cmds:
            continue

        covered_set: set[str] = set()
        for cmd, cmd_cwd in fam_cmds:
            try:
                toks = _shlex.split(cmd)
            except ValueError:
                toks = cmd.split()
            has_filter_flag = any(
                t in ("-k", "-m", "-t", "--grep", "--testNamePattern")
                or t.startswith(("-k=", "-m=", "-t=", "--grep="))
                for t in toks
            )
            # Extract explicit path/node args (skip flags & runner binary prefix tokens)
            explicit_paths: list[str] = []
            has_node_selector = False
            skip_next = False
            for tok in toks:
                if skip_next:
                    skip_next = False
                    continue
                if tok in ("-k", "-m", "-t", "-c", "-o", "--extra", "--group", "--config", "--rootdir", "--ignore"):
                    skip_next = True
                    continue
                if tok.startswith("-") or tok in ("&&", "||", ";", "|", "uv", "run", "pytest", "vitest", "jest", "mocha", "npm", "pnpm", "bun", "yarn", "go", "cargo", "test", "python", "python3"):
                    continue
                if "::" in tok:
                    has_node_selector = True
                    continue
                norm_tok = normalize_finding_path(tok)
                if not norm_tok:
                    continue
                if _classify_test_file_family(norm_tok) == fam or norm_tok.startswith(("tests/", "test/", "__tests__/")) or norm_tok in ("tests", "test", "__tests__"):
                    full_arg = f"{cmd_cwd}/{norm_tok}" if cmd_cwd else norm_tok
                    explicit_paths.append(normalize_finding_path(full_arg))

            if not explicit_paths and not has_node_selector and not has_filter_flag:
                # Broad runner covers every changed test in this family under cmd_cwd
                for tf in files:
                    if not cmd_cwd or tf.startswith(cmd_cwd + "/"):
                        covered_set.add(tf)
                continue

            if not has_filter_flag:
                for tf in files:
                    for ep in explicit_paths:
                        if tf == ep or tf.startswith(ep.rstrip("/") + "/"):
                            covered_set.add(tf)
                            break

        for tf in sorted(set(files)):
            if tf not in covered_set:
                uncovered.append(tf)
    return sorted(set(uncovered))


def extract_remediation_context(
    store: Any,
    goal_id: str,
    repo_root: Path,
    candidate_sha: str,
    *,
    current_attempt_id: str | None = None,
    default_repo_key: str = "",
) -> dict[str, Any] | None:
    """Extract prior rejected FINAL review findings & deterministic remediation delta.

    Fixes:
    - P0-02: Selects the NEWEST rejected final attempt (never oldest!).
    - P1-01: Restricts history strictly to prior `kind == 'final'` cumulative reviews so an
      intermediate progressive rejection never contaminates the first cumulative final review.
    - P1-02: Returns `None` if `prev_rejected_sha` cannot be diffed against `candidate_sha`,
      keeping prompt instructions and deterministic filtering 100% consistent.
    """
    from . import daemon as _daemon
    from . import oracle as _oracle

    tasks_by_id = {str(t["task_id"]): t for t in store.list_tasks(goal_id)}
    all_atts = sorted(
        store.list_attempts(goal_id),
        key=lambda a: (float(a.get("created_at") or 0.0), str(a.get("attempt_id") or "")),
        reverse=True,
    )
    prev_rejected: dict[str, Any] | None = None
    for att in all_atts:
        if current_attempt_id and att.get("attempt_id") == current_attempt_id:
            continue
        t_row = tasks_by_id.get(str(att.get("task_id") or ""))
        if t_row is not None and t_row.get("kind") != "final":
            continue
        er = att.get("evidence_review")
        if not isinstance(er, dict):
            continue
        # Only qualify trustworthy completed reviews that rejected with structured blocking findings
        # (never `readonly_review_checkout_mutated`, `unanchored_critical_escalation`, or empty findings).
        er_rej = str(er.get("rejection_reason") or att.get("rejection_reason") or "").strip()
        if er.get("status") == "reject" and er_rej == "readonly_review_blocking_findings":
            ro_chk = er.get("readonly_review")
            if isinstance(ro_chk, dict) and ro_chk.get("blocking"):
                prev_rejected = att
                break

    if prev_rejected is None:
        return None

    prev_sha = str(prev_rejected.get("candidate_commit") or "").strip()
    if not prev_sha or not candidate_sha or candidate_sha == "no-git-commit":
        return None

    remediation_changed_files: set[str] | None = None
    remediation_diff_stat = ""
    if prev_sha == candidate_sha:
        remediation_changed_files = set()
    else:
        nf = _daemon._git(
            ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", f"{prev_sha}..{candidate_sha}"],
            repo_root,
        )
        if nf.returncode != 0:
            # Unavailable baseline -> fall back consistently to full cumulative review (prompt + filter)
            return None
        remediation_changed_files = {
            normalize_finding_path(p)
            for p in (nf.stdout or "").split("\0")
            if p.strip()
        }
        st = _daemon._git(["diff", "--no-ext-diff", "--stat", f"{prev_sha}..{candidate_sha}"], repo_root)
        if st.returncode == 0:
            remediation_diff_stat = _oracle._redact(st.stdout or "")[:2000]

    er_raw = prev_rejected.get("evidence_review")
    er_obj: dict[str, Any] = er_raw if isinstance(er_raw, dict) else {}
    ro_raw = er_obj.get("readonly_review")
    ro_obj: dict[str, Any] = ro_raw if isinstance(ro_raw, dict) else {}
    raw_prior = list(ro_obj.get("blocking") or []) + list(ro_obj.get("escalation_findings") or [])
    repo_k = default_repo_key or repo_root.name

    prior_findings: list[dict[str, Any]] = []
    prior_files: set[str] = set()
    for row in raw_prior:
        if not isinstance(row, dict):
            continue
        rel = normalize_finding_path(row.get("file"), repo_key=str(row.get("repo") or repo_k))
        if rel:
            prior_files.add(rel)
        prior_findings.append(
            {
                "finding_id": str(row.get("finding_id") or fingerprint_finding(row, default_repo_key=repo_k)),
                "severity": str(row.get("severity") or "high").lower(),
                "defect_type": str(row.get("defect_type") or "bug").lower(),
                "file": rel or str(row.get("file") or ""),
                "line": row.get("line"),
                "issue": _oracle._redact(str(row.get("issue") or ""))[:280],
                "fix": _oracle._redact(str(row.get("fix") or ""))[:220],
            }
        )

    if not prior_findings:
        return None

    return {
        "prev_rejected_attempt_id": str(prev_rejected.get("attempt_id") or ""),
        "prev_rejected_sha": prev_sha,
        "remediation_changed_files": remediation_changed_files,
        "prior_finding_files": prior_files,
        "prior_findings": prior_findings[:24],
        "remediation_diff_stat": remediation_diff_stat,
    }


def last_progressive_checkpoint(
    store: Any,
    goal_id: str,
    *,
    contract_base_sha: str,
    contract_digest: str = "",
) -> tuple[str, int]:
    """Return ``(last_accepted_review_base_sha, completed_checkpoint_count)`` via unbounded SQL query."""
    return store.get_progressive_checkpoint_state(
        goal_id,
        contract_base_sha=contract_base_sha,
        contract_digest=contract_digest,
    )


def _diff_numstat_metrics(repo_root: Path, base_sha: str, cand_sha: str) -> tuple[list[str], int, list[str]] | None:
    """Return ``(changed_files, total_substantive_lines, high_risk_files)`` or ``None`` on Git failure."""
    from . import daemon as _daemon

    if not base_sha or not cand_sha or cand_sha == "no-git-commit":
        return None
    if base_sha == cand_sha:
        return [], 0, []
    proc = _daemon._git(["diff", "--no-ext-diff", "--numstat", f"{base_sha}..{cand_sha}"], repo_root)
    if proc.returncode != 0:
        return None
    files: list[str] = []
    high_risk: list[str] = []
    total_lines = 0
    for ln in (proc.stdout or "").splitlines():
        parts = ln.split("\t")
        if len(parts) < 3:
            continue
        added_s, deleted_s, rel = parts[0], parts[1], parts[2].strip()
        if not rel:
            continue
        files.append(rel)
        if _HIGH_RISK_PATH_RE.search(rel):
            high_risk.append(rel)
        if added_s.isdigit():
            total_lines += int(added_s)
        if deleted_s.isdigit():
            total_lines += int(deleted_s)
    return files, total_lines, high_risk


def should_run_progressive_checkpoint(
    store: Any,
    goal: dict[str, Any],
    task_id: str,
    repo_root: Path,
    candidate_sha: str,
) -> tuple[bool, str, str]:
    """Decide whether a progressive intermediate integration review should run on this code task.

    Returns ``(should_run, reason, review_base_sha)``.
    Small changes pay zero extra review latency; large or schema/security-touching waves trigger
    up to `MAX_PROGRESSIVE_CHECKPOINTS` early integration reviews before the cumulative `final` pass.
    Transient Git numstat failures fail-safe (`should_run=True`) rather than silently skipping review.
    """
    contract_raw = goal.get("contract")
    contract: dict[str, Any] = contract_raw if isinstance(contract_raw, dict) else {}
    policy_raw = contract.get("policy")
    policy_map: dict[str, Any] = policy_raw if isinstance(policy_raw, dict) else {}
    policy_mode = str(policy_map.get("verifier_review") or "").strip().lower()
    if policy_mode != "progressive":
        return False, "not_progressive", ""
    task = store.get_task(task_id)
    if task.get("kind", "code") != "code":
        return False, "non_code_task", ""

    tasks = [t for t in store.list_tasks(goal["goal_id"]) if t["status"] != "obsolete"]
    remaining_other_code = sum(
        1
        for t in tasks
        if t.get("kind", "code") == "code" and t["task_id"] != task_id and t["status"] != "verified"
    )
    if remaining_other_code == 0 and contract:
        # Let the dedicated `kind='final'` task perform the cumulative review without double-reviewing.
        return False, "deferred_to_final", ""

    base_sha = str(contract.get("base_sha") or goal.get("base_sha") or "").strip()
    if not base_sha or not candidate_sha or candidate_sha == "no-git-commit":
        return False, "missing_sha", ""
    digest = str(contract.get("contract_digest") or "")
    review_base, completed = last_progressive_checkpoint(
        store, goal["goal_id"], contract_base_sha=base_sha, contract_digest=digest
    )
    if completed >= MAX_PROGRESSIVE_CHECKPOINTS:
        return False, "checkpoint_cap_reached", ""

    metrics = _diff_numstat_metrics(repo_root, review_base, candidate_sha)
    if metrics is None:
        return True, "git_metrics_unavailable_fail_safe", review_base
    files, total_lines, high_risk = metrics
    if high_risk and total_lines >= PROGRESSIVE_HIGH_RISK_LINES_THRESHOLD:
        return True, f"high_risk_surface:{len(high_risk)}_files_{total_lines}_lines", review_base
    if total_lines >= PROGRESSIVE_DIFF_LINES_THRESHOLD:
        return True, f"diff_size:{total_lines}_lines", review_base
    if len(files) >= PROGRESSIVE_FILES_THRESHOLD:
        return True, f"file_count:{len(files)}_files", review_base
    return False, "below_threshold", ""
