"""Unified Deterministic Scanner Evidence Bridge & Diff-Scoped Secret Gate (`scanner_evidence.py`).

Pure Python stdlib (zero mandatory external deps). Normalizes:
- SARIF 2.1.0 bounded subset (Gitleaks, Semgrep, golangci-lint, CodeQL CI SARIF, etc.)
- Native JSON from `gitleaks`, `ast-grep` (`sg`), `squawk` (PostgreSQL DDL), `semgrep`, `nilaway`
- Built-in always-on stdlib diff-scoped secret scanner (fallback when `gitleaks` is absent)

Key Zero-Trust Guarantees:
1. Secret redaction runs BEFORE any finding is returned, persisted, or injected into prompts.
2. Diff-scoped line filtering prevents pre-existing legacy debt from blocking clean PRs.
3. Missing optional binaries emit `skipped_missing_binary` (or `infra_blocked` when `required=True`).
4. Static analysis NEVER auto-promotes to `E3` (capped at `E2`).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from .review_plan import normalize_finding_path

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

# High-confidence secret patterns for built-in diff-scoped secret gate & redaction.
_SECRET_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AWS access key ID"),
    ("stripe-secret-key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}\b"), "Stripe API secret key"),
    ("github-pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}\b|\bgithub_pat_[0-9A-Za-z_]{22,}\b"), "GitHub personal access token"),
    ("slack-token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{12,}\b"), "Slack API token"),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "Google API key"),
    ("private-key-pem", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"), "Private key PEM block"),
    ("openai-anthropic-key", re.compile(r"\bsk-(?:proj-|ant-api\d*-)?[0-9A-Za-z_-]{24,}\b"), "OpenAI / Anthropic API secret key"),
    (
        "db-uri-credentials",
        re.compile(r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis)://[^/\s:@\"']+:[^/\s@\"']{6,}@[A-Za-z0-9._-]+"),
        "Database URI with embedded password",
    ),
)

_PLACEHOLDER_MARKERS = (
    "example",
    "placeholder",
    "your_",
    "your-",
    "changeme",
    "dummy",
    "fake",
    "redacted",
    "xxxxxx",
    "000000",
    "123456",
    "password",
    "secret_here",
    "<password>",
    "${",
)

_REDACTED_TOKEN = "[REDACTED_SECRET]"


def redact_secret_text(text: str) -> str:
    """Scrub all high-confidence secret substrings before persistence or prompt injection."""
    out = str(text or "")
    for _rule, pat, _desc in _SECRET_RULES:
        out = pat.sub(_REDACTED_TOKEN, out)
    # Also redact explicit Bearer/JWT tokens
    out = re.sub(r"\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{8,}\b", _REDACTED_TOKEN, out)
    out = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}", rf"\1{_REDACTED_TOKEN}", out)
    return out


def _looks_like_placeholder(match_text: str, line_text: str) -> bool:
    low_m = match_text.lower()
    low_l = line_text.lower()
    # Real PEM headers and real-shaped AKIA/Stripe/GitHub keys on non-doc lines shouldn't be skipped
    # solely for containing "test" (Stripe has sk_test_!). Only skip obvious template placeholders.
    if any(p in low_m for p in _PLACEHOLDER_MARKERS):
        return True
    if "localhost" in low_m or "127.0.0.1" in low_m:
        # Local dev DB URIs like postgres://dev:devpass@localhost:5432/app are low-risk unless real cloud creds
        if "://" in low_m and not any(k in low_m for k in ("prod", "rds.", "amazonaws", "supabase", "neon.tech")):
            return True
    if "kapi-placeholder" in low_l:
        return True
    return False


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), "-c", "core.hooksPath=/dev/null", "--literal-pathspecs", *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        check=False,
    )


def extract_added_diff_lines(
    repo_root: Path, base_sha: str, head_sha: str
) -> dict[str, dict[int, str]]:
    """Return `{rel_path: {lineno_1based: added_line_text}}` strictly for `base_sha..head_sha`."""
    if not base_sha or not head_sha or base_sha == head_sha:
        return {}
    if base_sha.startswith("-") or head_sha.startswith("-"):
        return {}
    proc = _git(repo_root, "diff", "--no-ext-diff", "--no-renames", "-U0", f"{base_sha}..{head_sha}")
    if proc.returncode != 0:
        return {}
    added: dict[str, dict[int, str]] = {}
    cur_file = ""
    cur_line = 0
    for ln in (proc.stdout or "").splitlines():
        if ln.startswith("+++ "):
            raw_p = ln[4:].strip()
            if raw_p == "/dev/null":
                cur_file = ""
            else:
                if raw_p.startswith("b/"):
                    raw_p = raw_p[2:]
                cur_file = normalize_finding_path(raw_p)
            continue
        m = _HUNK_HEADER_RE.match(ln)
        if m and cur_file:
            cur_line = int(m.group(1))
            continue
        if cur_file and ln.startswith("+") and not ln.startswith("+++"):
            added.setdefault(cur_file, {})[cur_line] = ln[1:]
            cur_line += 1
    return added


def _norm_severity(raw: str | None) -> str:
    val = str(raw or "medium").strip().lower()
    if val in ("critical", "crit", "blocker"):
        return "critical"
    if val in ("error", "high", "err"):
        return "high"
    if val in ("warning", "warn", "medium"):
        return "medium"
    return "low"


def _make_finding(
    *,
    tool: str,
    rule_id: str,
    file_path: str,
    line: int,
    severity: str,
    message: str,
    defect_type: str = "bug",
    in_diff: bool = True,
    blocking: bool = False,
) -> dict[str, Any]:
    rel = normalize_finding_path(file_path)
    safe_msg = redact_secret_text(message).strip()[:320]
    sev = _norm_severity(severity)
    # Static analysis evidence cap: NEVER auto-assign E3!
    ev_level = "E2" if (rel and line >= 1 and in_diff and sev in ("critical", "high")) else ("E1" if rel else "E0")
    return {
        "tool": tool,
        "rule_id": str(rule_id or "unknown"),
        "file": rel,
        "line": int(line) if isinstance(line, int) and line >= 1 else 0,
        "severity": sev,
        "defect_type": defect_type,
        "message": safe_msg,
        "in_diff": bool(in_diff),
        "blocking": bool(blocking),
        "provenance": "deterministic_scanner",
        "evidence_level": ev_level,
    }


def _line_in_diff(rel: str, line: int, diff_lines: dict[str, dict[int, str]] | None) -> bool:
    if diff_lines is None:
        return True
    file_map = diff_lines.get(rel)
    if not file_map:
        return False
    if line <= 0:
        return True
    # Allow +/-1 line drift for multi-line AST/SQL findings anchored on hunk boundary
    return any((line + d) in file_map for d in (0, -1, 1))


# ============================================================
# Pure-Stdlib Structured Parsers (SARIF 2.1.0 + Tool JSON)
# ============================================================


def parse_sarif_2_1(
    raw_text: str,
    *,
    default_tool: str = "sarif",
    diff_lines: dict[str, dict[int, str]] | None = None,
    blocking_severities: tuple[str, ...] = ("critical", "high"),
    defect_type: str = "bug",
) -> list[dict[str, Any]]:
    """Parse a bounded SARIF 2.1.0 document using Python stdlib `json` only."""
    try:
        doc = json.loads(raw_text)
    except json.JSONDecodeError:
        return []
    if not isinstance(doc, dict):
        return []
    runs = doc.get("runs")
    if not isinstance(runs, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, int]] = set()
    blk_set = {_norm_severity(s) for s in blocking_severities}

    for run in runs:
        if not isinstance(run, dict):
            continue
        driver = ((run.get("tool") or {}).get("driver") or {}) if isinstance(run.get("tool"), dict) else {}
        tool_name = str(driver.get("name") or default_tool).strip().lower()
        is_secret_tool = "gitleaks" in tool_name or "secret" in tool_name
        eff_dtype = "security" if is_secret_tool else defect_type
        for res in run.get("results") or ():
            if not isinstance(res, dict):
                continue
            rule_id = str(res.get("ruleId") or "sarif-rule")
            sev = _norm_severity(res.get("level") or ("error" if is_secret_tool else "warning"))
            msg_obj = res.get("message")
            raw_msg = str(msg_obj.get("text") or msg_obj.get("markdown") or "") if isinstance(msg_obj, dict) else str(msg_obj or "")
            if is_secret_tool:
                raw_msg = f"Potential secret detected by {tool_name} ({rule_id})"
            locs = res.get("locations") or []
            file_p = ""
            line_no = 0
            if isinstance(locs, list) and locs and isinstance(locs[0], dict):
                phys = locs[0].get("physicalLocation") or {}
                if isinstance(phys, dict):
                    art = phys.get("artifactLocation") or {}
                    reg = phys.get("region") or {}
                    if isinstance(art, dict):
                        file_p = str(art.get("uri") or "")
                    if isinstance(reg, dict) and isinstance(reg.get("startLine"), int):
                        line_no = int(reg["startLine"])
            rel = normalize_finding_path(file_p)
            if not rel:
                continue
            in_diff = _line_in_diff(rel, line_no, diff_lines)
            key = (tool_name, rule_id, rel, line_no)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                _make_finding(
                    tool=tool_name,
                    rule_id=rule_id,
                    file_path=rel,
                    line=line_no,
                    severity="critical" if is_secret_tool else sev,
                    message=raw_msg or f"{tool_name}:{rule_id}",
                    defect_type=eff_dtype,
                    in_diff=in_diff,
                    blocking=bool(in_diff and (("critical" if is_secret_tool else sev) in blk_set)),
                )
            )
    return out


def parse_gitleaks_json(
    raw_text: str,
    *,
    diff_lines: dict[str, dict[int, str]] | None = None,
) -> list[dict[str, Any]]:
    """Parse native Gitleaks JSON output — strictly NEVER reads or retains `Secret` or `Match`!"""
    try:
        items = json.loads(raw_text)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        rule_id = str(it.get("RuleID") or it.get("rule_id") or "gitleaks-secret")
        rel = normalize_finding_path(str(it.get("File") or it.get("file") or ""))
        line_no = int(it.get("StartLine") or it.get("line") or 0)
        if not rel:
            continue
        in_diff = _line_in_diff(rel, line_no, diff_lines)
        key = (rule_id, rel, line_no)
        if key in seen:
            continue
        seen.add(key)
        desc = str(it.get("Description") or f"Secret matched rule {rule_id}")
        out.append(
            _make_finding(
                tool="gitleaks",
                rule_id=rule_id,
                file_path=rel,
                line=line_no,
                severity="critical",
                message=f"{desc} ({_REDACTED_TOKEN})",
                defect_type="security",
                in_diff=in_diff,
                blocking=in_diff,
            )
        )
    return out


def parse_ast_grep_json(
    raw_text: str,
    *,
    diff_lines: dict[str, dict[int, str]] | None = None,
    blocking_severities: tuple[str, ...] = ("critical", "high"),
) -> list[dict[str, Any]]:
    """Parse `sg scan --json` output into normalized findings."""
    try:
        items = json.loads(raw_text)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    blk_set = {_norm_severity(s) for s in blocking_severities}
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        rule_id = str(it.get("ruleId") or "ast-grep-rule")
        rel = normalize_finding_path(str(it.get("file") or ""))
        rng = it.get("range") or {}
        start = rng.get("start") if isinstance(rng, dict) else {}
        # ast-grep lines are 0-indexed in JSON
        raw_ln = start.get("line") if isinstance(start, dict) else None
        line_no = int(raw_ln) + 1 if isinstance(raw_ln, int) else 0
        if not rel:
            continue
        in_diff = _line_in_diff(rel, line_no, diff_lines)
        key = (rule_id, rel, line_no)
        if key in seen:
            continue
        seen.add(key)
        sev = _norm_severity(it.get("severity") or "error")
        msg = str(it.get("message") or f"ast-grep matched {rule_id}")
        out.append(
            _make_finding(
                tool="ast-grep",
                rule_id=rule_id,
                file_path=rel,
                line=line_no,
                severity=sev,
                message=msg,
                defect_type="bug",
                in_diff=in_diff,
                blocking=bool(in_diff and sev in blk_set),
            )
        )
    return out


def parse_squawk_json(
    raw_text: str,
    *,
    diff_lines: dict[str, dict[int, str]] | None = None,
    blocking_severities: tuple[str, ...] = ("critical", "high"),
) -> list[dict[str, Any]]:
    """Parse `squawk --reporter json` PostgreSQL migration lint output."""
    try:
        items = json.loads(raw_text)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    blk_set = {_norm_severity(s) for s in blocking_severities}
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        rule_id = str(it.get("rule_name") or it.get("rule") or "squawk-rule")
        rel = normalize_finding_path(str(it.get("file") or ""))
        line_no = int(it.get("line") or 0)
        if not rel:
            continue
        in_diff = _line_in_diff(rel, line_no, diff_lines)
        key = (rule_id, rel, line_no)
        if key in seen:
            continue
        seen.add(key)
        sev = _norm_severity(it.get("level") or "high")
        msg = str(it.get("message") or f"Squawk migration hazard: {rule_id}")
        out.append(
            _make_finding(
                tool="squawk",
                rule_id=rule_id,
                file_path=rel,
                line=line_no,
                severity=sev,
                message=msg,
                defect_type="data_loss",
                in_diff=in_diff,
                blocking=bool(in_diff and sev in blk_set),
            )
        )
    return out


def parse_semgrep_json(
    raw_text: str,
    *,
    diff_lines: dict[str, dict[int, str]] | None = None,
    blocking_severities: tuple[str, ...] = ("critical", "high"),
) -> list[dict[str, Any]]:
    """Parse `semgrep --json` output into normalized findings."""
    try:
        doc = json.loads(raw_text)
    except json.JSONDecodeError:
        return []
    if not isinstance(doc, dict):
        return []
    results = doc.get("results")
    if not isinstance(results, list):
        return []
    blk_set = {_norm_severity(s) for s in blocking_severities}
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for it in results:
        if not isinstance(it, dict):
            continue
        rule_id = str(it.get("check_id") or "semgrep-rule")
        rel = normalize_finding_path(str(it.get("path") or ""))
        start = it.get("start") or {}
        line_no = int(start.get("line") or 0) if isinstance(start, dict) else 0
        if not rel:
            continue
        in_diff = _line_in_diff(rel, line_no, diff_lines)
        key = (rule_id, rel, line_no)
        if key in seen:
            continue
        seen.add(key)
        extra = it.get("extra") or {}
        sev = _norm_severity(extra.get("severity") if isinstance(extra, dict) else "warning")
        msg = str((extra.get("message") if isinstance(extra, dict) else "") or f"Semgrep matched {rule_id}")
        out.append(
            _make_finding(
                tool="semgrep",
                rule_id=rule_id,
                file_path=rel,
                line=line_no,
                severity=sev,
                message=msg,
                defect_type="security" if "security" in rule_id.lower() else "bug",
                in_diff=in_diff,
                blocking=bool(in_diff and sev in blk_set),
            )
        )
    return out


# ============================================================
# Always-On Default Diff-Scoped Secret Gate
# ============================================================


def scan_diff_secrets_builtin(
    diff_lines: dict[str, dict[int, str]],
) -> list[dict[str, Any]]:
    """Pure-stdlib diff-scoped secret scanner (strictly redacted before returning)."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for rel, lines_map in sorted(diff_lines.items()):
        # Skip binary-looking lockfiles and docs examples
        if rel.endswith((".lock", ".sum", ".svg", ".png", ".jpg")):
            continue
        for lineno, text in sorted(lines_map.items()):
            for rule_id, pat, desc in _SECRET_RULES:
                m = pat.search(text)
                if not m:
                    continue
                if _looks_like_placeholder(m.group(0), text):
                    continue
                key = (rule_id, rel, lineno)
                if key in seen:
                    continue
                seen.add(key)
                out.append(
                    _make_finding(
                        tool="kapi-secret-gate",
                        rule_id=rule_id,
                        file_path=rel,
                        line=lineno,
                        severity="critical",
                        message=f"Committed {desc} detected in diff ({_REDACTED_TOKEN})",
                        defect_type="security",
                        in_diff=True,
                        blocking=True,
                    )
                )
    return out


def run_diff_secret_scan(
    repo_root: Path,
    base_sha: str,
    head_sha: str,
    *,
    diff_lines: dict[str, dict[int, str]] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    use_gitleaks: bool = True,
) -> dict[str, Any]:
    """Run always-on diff-scoped secret scan (`gitleaks` when installed + built-in stdlib guard)."""
    t0 = time.monotonic()
    added = diff_lines if diff_lines is not None else extract_added_diff_lines(repo_root, base_sha, head_sha)
    findings: list[dict[str, Any]] = []
    engine_used = "builtin_regex"
    gitleaks_bin = which_fn("gitleaks") if use_gitleaks else None

    if gitleaks_bin and base_sha and head_sha and base_sha != head_sha:
        with tempfile.TemporaryDirectory(prefix="kapi-gitleaks-") as td:
            rep = Path(td) / "gitleaks.json"
            try:
                proc = subprocess.run(
                    [
                        gitleaks_bin,
                        "git",
                        "--no-banner",
                        "--redact=100",
                        "--report-format",
                        "json",
                        "--report-path",
                        str(rep),
                        f"--log-opts={base_sha}..{head_sha}",
                        str(repo_root),
                    ],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=20,
                    check=False,
                )
                # Gitleaks exits 0 (clean) or 1 (leaks found); >1 indicates CLI error
                if proc.returncode in (0, 1) and rep.is_file():
                    engine_used = "gitleaks+builtin"
                    findings.extend(
                        parse_gitleaks_json(rep.read_text(encoding="utf-8", errors="replace"), diff_lines=added)
                    )
            except (OSError, subprocess.TimeoutExpired):
                pass

    # Always run built-in stdlib guard as well (dedup by file + line)
    seen_loc = {(f["file"], f["line"]) for f in findings}
    for bf in scan_diff_secrets_builtin(added):
        if (bf["file"], bf["line"]) not in seen_loc:
            findings.append(bf)
            seen_loc.add((bf["file"], bf["line"]))

    in_diff_blocking = [f for f in findings if f.get("in_diff") and f.get("blocking")]
    return {
        "tool": "secret-gate",
        "engine": engine_used,
        "status": "findings" if in_diff_blocking else "clean",
        "passed": len(in_diff_blocking) == 0,
        "findings": in_diff_blocking,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    }


# ============================================================
# Configured Optional Scanner Execution (from base verify.toml)
# ============================================================


def run_configured_scanners(
    repo_root: Path,
    base_sha: str,
    head_sha: str,
    scanners: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    *,
    changed_files: list[str] | None = None,
    diff_lines: dict[str, dict[int, str]] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Execute base-policy declared deterministic scanners with diff-scoping & safe missing-binary handling."""
    t0 = time.monotonic()
    added = diff_lines if diff_lines is not None else extract_added_diff_lines(repo_root, base_sha, head_sha)
    files = list(changed_files or sorted(added.keys()))
    scanner_statuses: list[dict[str, Any]] = []
    all_findings: list[dict[str, Any]] = []
    blocking_findings: list[dict[str, Any]] = []
    infra_blocked = False
    infra_reason: str | None = None

    for entry in scanners:
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        tool = str(entry.get("tool") or "").strip().lower()
        name = str(entry.get("name") or tool)
        required = bool(entry.get("required", False))
        timeout_sec = max(5, min(int(entry.get("timeout_sec") or 60), 300))
        blk_sevs = tuple(entry.get("blocking_severities") or ("critical", "high"))
        fmt = str(entry.get("format") or "").strip().lower()
        root_res = repo_root.resolve()
        raw_cwd = repo_root / str(entry.get("cwd") or ".")
        if raw_cwd.is_symlink() or not raw_cwd.resolve().is_relative_to(root_res):
            infra_blocked = True
            infra_reason = f"infra_blocked:scanner_cwd_escapes_root:{name}"
            scanner_statuses.append({"name": name, "tool": tool, "status": "scanner_error", "error": "cwd_escapes_root", "required": required, "findings_count": 0, "duration_ms": 0})
            continue
        cwd = raw_cwd.resolve()
        s0 = time.monotonic()

        # Special case: consume pre-existing SARIF file (e.g. from CI CodeQL) — reject symlinks/escapes!
        if tool == "sarif-file":
            s_rel = str(entry.get("sarif_path") or "")
            raw_sp = (repo_root / s_rel) if s_rel else None
            if raw_sp is not None and (raw_sp.is_symlink() or not raw_sp.resolve().is_relative_to(root_res)):
                infra_blocked = True
                infra_reason = f"infra_blocked:scanner_sarif_escapes_root:{name}"
                scanner_statuses.append({"name": name, "tool": tool, "status": "scanner_error", "error": "sarif_path_escapes_root", "required": required, "findings_count": 0, "duration_ms": 0})
                continue
            s_path = raw_sp.resolve() if raw_sp is not None else None
            if s_path is None or not s_path.is_file():
                status = "skipped_missing_file"
                if required:
                    infra_blocked = True
                    infra_reason = f"infra_blocked:scanner_missing_sarif:{name}"
                scanner_statuses.append({"name": name, "tool": tool, "status": status, "required": required, "findings_count": 0, "duration_ms": 0})
                continue
            raw_sarif_text = s_path.read_text(encoding="utf-8", errors="replace")
            try:
                sarif_doc = json.loads(raw_sarif_text)
            except json.JSONDecodeError as exc:
                if required:
                    infra_blocked = True
                    infra_reason = f"infra_blocked:scanner_invalid_sarif:{name}:{exc}"
                scanner_statuses.append({"name": name, "tool": tool, "status": "scanner_error", "error": "invalid_sarif_json", "required": required, "findings_count": 0, "duration_ms": int((time.monotonic() - s0) * 1000)})
                continue
            if not isinstance(sarif_doc, dict) or not isinstance(sarif_doc.get("runs"), list):
                if required:
                    infra_blocked = True
                    infra_reason = f"infra_blocked:scanner_invalid_sarif_schema:{name}"
                scanner_statuses.append({"name": name, "tool": tool, "status": "scanner_error", "error": "invalid_sarif_schema", "required": required, "findings_count": 0, "duration_ms": int((time.monotonic() - s0) * 1000)})
                continue
            parsed = parse_sarif_2_1(
                raw_sarif_text,
                default_tool=name,
                diff_lines=added,
                blocking_severities=blk_sevs,
            )
            in_diff = [f for f in parsed if f.get("in_diff")]
            all_findings.extend(in_diff)
            blocking_findings.extend(f for f in in_diff if f.get("blocking"))
            scanner_statuses.append({
                "name": name,
                "tool": tool,
                "status": "findings" if in_diff else "clean",
                "required": required,
                "findings_count": len(in_diff),
                "duration_ms": int((time.monotonic() - s0) * 1000),
            })
            continue

        # Determine command argv
        argv = list(entry.get("argv") or [])
        if not argv:
            if tool == "ast-grep":
                sg_bin = which_fn("sg") or which_fn("ast-grep")
                if not sg_bin:
                    argv = ["sg"]
                else:
                    argv = [sg_bin, "scan", "--json"]
                    if entry.get("config"):
                        argv += ["--config", str(entry["config"])]
                    target_files = [f for f in files if (repo_root / f).is_file()]
                    if not target_files:
                        scanner_statuses.append({"name": name, "tool": tool, "status": "skipped_no_matching_files", "required": required, "findings_count": 0, "duration_ms": 0})
                        continue
                    argv.extend(["--", *target_files])
                fmt = fmt or "ast-grep-json"
            elif tool == "squawk":
                sql_files = [f for f in files if f.lower().endswith(".sql") and (repo_root / f).is_file()]
                if not sql_files:
                    scanner_statuses.append({"name": name, "tool": tool, "status": "skipped_no_matching_files", "required": required, "findings_count": 0, "duration_ms": 0})
                    continue
                argv = ["squawk", "--reporter", "json", "--", *sql_files]
                fmt = fmt or "squawk-json"
            elif tool == "semgrep":
                if not entry.get("config"):
                    if required:
                        infra_blocked = True
                        infra_reason = f"infra_blocked:scanner_misconfigured:{name}:missing_local_rules_config"
                    scanner_statuses.append({"name": name, "tool": tool, "status": "skipped_no_local_rules", "required": required, "findings_count": 0, "duration_ms": 0})
                    continue
                argv = ["semgrep", "--json", "--quiet", "--metrics=off", "--config", str(entry["config"])]
                if base_sha:
                    argv += ["--baseline-commit", base_sha]
                fmt = fmt or "semgrep-json"
            elif tool == "golangci-lint":
                go_files = [f for f in files if f.lower().endswith(".go")]
                if not go_files:
                    scanner_statuses.append({"name": name, "tool": tool, "status": "skipped_no_matching_files", "required": required, "findings_count": 0, "duration_ms": 0})
                    continue
                argv = ["golangci-lint", "run", "--output.sarif.path=stdout"]
                if base_sha:
                    argv.append(f"--new-from-rev={base_sha}")
                fmt = fmt or "sarif"
            elif tool == "gitleaks":
                argv = ["gitleaks", "git", "--no-banner", "--redact=100", "--report-format", "json", "--report-path", "-", f"--log-opts={base_sha}..{head_sha}", "."]
                fmt = fmt or "gitleaks-json"
            else:
                if required:
                    infra_blocked = True
                    infra_reason = f"infra_blocked:scanner_unsupported_tool:{name}:{tool}"
                scanner_statuses.append({"name": name, "tool": tool, "status": "skipped_unsupported_tool", "required": required, "findings_count": 0, "duration_ms": 0})
                continue

        exe = argv[0]
        resolved: str | None = None
        if "/" in exe:
            ep = Path(exe)
            cand_ep = ep if ep.is_absolute() else (cwd / ep)
            if cand_ep.is_file():
                resolved = str(cand_ep.resolve())
        else:
            resolved = which_fn(exe)
        if not resolved:
            if required:
                infra_blocked = True
                infra_reason = f"infra_blocked:scanner_missing_binary:{name}:{exe}"
            scanner_statuses.append({
                "name": name,
                "tool": tool,
                "status": "skipped_missing_binary",
                "missing_binary": exe,
                "required": required,
                "findings_count": 0,
                "duration_ms": int((time.monotonic() - s0) * 1000),
            })
            continue

        exec_argv = [resolved, *argv[1:]]
        try:
            proc = runner(
                exec_argv,
                cwd=str(cwd),
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            if required:
                infra_blocked = True
                infra_reason = f"infra_blocked:scanner_exec_failed:{name}:{exc}"
            scanner_statuses.append({
                "name": name,
                "tool": tool,
                "status": "scanner_error",
                "error": redact_secret_text(str(exc))[:200],
                "required": required,
                "findings_count": 0,
                "duration_ms": int((time.monotonic() - s0) * 1000),
            })
            continue

        raw_out = proc.stdout or ""
        # Detect parser format
        eff_fmt = fmt
        if not eff_fmt:
            if tool == "ast-grep":
                eff_fmt = "ast-grep-json"
            elif tool == "squawk":
                eff_fmt = "squawk-json"
            elif tool == "semgrep":
                eff_fmt = "semgrep-json"
            elif tool == "gitleaks":
                eff_fmt = "gitleaks-json"
            else:
                eff_fmt = "sarif"

        parsed_findings: list[dict[str, Any]] = []
        parse_ok = True
        if raw_out.strip():
            try:
                json.loads(raw_out)
            except json.JSONDecodeError:
                parse_ok = False
            if parse_ok:
                if eff_fmt == "sarif":
                    parsed_findings = parse_sarif_2_1(raw_out, default_tool=tool, diff_lines=added, blocking_severities=blk_sevs)
                elif eff_fmt == "gitleaks-json":
                    parsed_findings = parse_gitleaks_json(raw_out, diff_lines=added)
                elif eff_fmt == "ast-grep-json":
                    parsed_findings = parse_ast_grep_json(raw_out, diff_lines=added, blocking_severities=blk_sevs)
                elif eff_fmt == "squawk-json":
                    parsed_findings = parse_squawk_json(raw_out, diff_lines=added, blocking_severities=blk_sevs)
                elif eff_fmt == "semgrep-json":
                    parsed_findings = parse_semgrep_json(raw_out, diff_lines=added, blocking_severities=blk_sevs)
                else:
                    parsed_findings = parse_sarif_2_1(raw_out, default_tool=tool, diff_lines=added, blocking_severities=blk_sevs)
                if proc.returncode not in (0, 1) and not parsed_findings:
                    parse_ok = False
        elif proc.returncode != 0:
            parse_ok = False

        if not parse_ok:
            if required:
                infra_blocked = True
                infra_reason = f"infra_blocked:scanner_error:{name}:rc={proc.returncode}"
            scanner_statuses.append({
                "name": name,
                "tool": tool,
                "status": "scanner_error",
                "exit_code": int(proc.returncode),
                "required": required,
                "findings_count": 0,
                "duration_ms": int((time.monotonic() - s0) * 1000),
            })
            continue

        in_diff = [f for f in parsed_findings if f.get("in_diff")]
        all_findings.extend(in_diff)
        blocking_findings.extend(f for f in in_diff if f.get("blocking"))
        scanner_statuses.append({
            "name": name,
            "tool": tool,
            "status": "findings" if in_diff else "clean",
            "required": required,
            "findings_count": len(in_diff),
            "duration_ms": int((time.monotonic() - s0) * 1000),
        })

    return {
        "passed": (not infra_blocked) and len(blocking_findings) == 0,
        "infra_blocked": infra_blocked,
        "rejection_reason": infra_reason if infra_blocked else ("scanner_blocking_findings" if blocking_findings else None),
        "scanners": scanner_statuses,
        "findings": all_findings,
        "blocking_findings": blocking_findings,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    }


def format_scanner_findings_for_prompt(findings: list[dict[str, Any]] | None, *, max_items: int = 12) -> str:
    """Format redacted deterministic scanner findings for LLM reviewer pre-seeding."""
    if not findings:
        return ""
    lines = ["## Deterministic Scanner Findings (Diff-Scoped, Pre-Verified Static Evidence)"]
    for f in findings[:max_items]:
        loc = f"{f.get('file')}:{f.get('line')}" if f.get("line") else str(f.get("file") or "")
        msg = redact_secret_text(str(f.get("message") or ""))[:180]
        lines.append(
            f"- [{f.get('severity', 'medium').upper()}] `{f.get('tool')}/{f.get('rule_id')}` @ `{loc}` — {msg}"
        )
    return "\n".join(lines)
