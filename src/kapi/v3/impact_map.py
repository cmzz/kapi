"""0-Token Deterministic Change Impact & Sibling Attack-Surface Graph (`impact_map.py`).

Pre-computes structured semantic context from `base_sha..candidate_sha` in sub-second time
before any LLM reviewer spends a token:
1. Changed symbols (Python AST exact hunk overlap + TS/JS/Go/Rust deterministic extractors).
2. 1-hop reverse callers across the repo (bounded `git grep` — also fed into remediation scope
   so regressions in untouched caller files are never silently deferred).
3. Sibling implementations (same-file & same-module peer classes/handlers/tools).
4. Fail-open & silent-fallback hazard radar on added/modified diff lines.
5. Explicit `analysis_gaps` documenting where only heuristic/text matching applied.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path
from typing import Any

from .review_plan import normalize_finding_path

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

_TS_JS_SYMBOL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:function\s+([A-Za-z_$][A-Za-z0-9_$]*)"
    r"|class\s+([A-Za-z_$][A-Za-z0-9_$]*)"
    r"|(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>)"
)
_GO_SYMBOL_RE = re.compile(
    r"^\s*(?:func\s+(?:\([^)]+\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\(|type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?:struct|interface)\b)"
)
_RS_SYMBOL_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_][A-Za-z0-9_]*)"
)

_FAIL_OPEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("nullable_guard_branch", re.compile(r"\bif\s+[A-Za-z_][A-Za-z0-9_.]*\s+is\s+not\s+None\b")),
    ("getattr_none_default", re.compile(r"\bgetattr\([^,]+,\s*[^,]+,\s*None\s*\)")),
    ("broad_except_pass", re.compile(r"\bexcept(?:\s+Exception)?\s*:\s*(?:pass|return\b)")),
    ("inline_lint_disable", re.compile(r"(?:#\s*noqa\b|eslint-disable|ast-grep-ignore|nosemgrep|@ts-ignore|@ts-expect-error)", re.IGNORECASE)),
    ("js_optional_fallback", re.compile(r"\?\?\s*(?:true|['\"]allow|['\"]ok|\[\]|\{\})")),
)

_MAX_SYMBOLS = 40
_MAX_CALLERS = 30
_MAX_SIBLINGS = 24
_MAX_HAZARDS = 24


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), "-c", "core.hooksPath=/dev/null", "--literal-pathspecs", *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        check=False,
    )


def _git_show_file(repo_root: Path, ref: str, rel_path: str) -> str | None:
    proc = _git(repo_root, "show", f"{ref}:{rel_path}")
    return proc.stdout if proc.returncode == 0 else None


def _changed_line_ranges_and_added(
    repo_root: Path, base_sha: str, candidate_sha: str, rel_path: str
) -> tuple[list[tuple[int, int]], list[tuple[int, str]]]:
    """Return `(hunk_ranges_1based, added_lines_with_lineno)` for one file in `base..cand`."""
    proc = _git(repo_root, "diff", "--no-ext-diff", "--no-renames", "-U0", f"{base_sha}..{candidate_sha}", "--", rel_path)
    if proc.returncode != 0:
        return [], []
    ranges: list[tuple[int, int]] = []
    added: list[tuple[int, str]] = []
    cur_line = 0
    for ln in (proc.stdout or "").splitlines():
        m = _HUNK_HEADER_RE.match(ln)
        if m:
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            end = start + max(1, count) - 1
            ranges.append((start, end))
            cur_line = start
            continue
        if ln.startswith("+") and not ln.startswith("+++"):
            added.append((cur_line, ln[1:]))
            cur_line += 1
    return ranges, added


def _overlaps(start: int, end: int, ranges: list[tuple[int, int]]) -> bool:
    for r_start, r_end in ranges:
        if start <= r_end and r_start <= end:
            return True
    return False


def _extract_python_symbols(
    rel_path: str, source: str, ranges: list[tuple[int, int]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return `(changed_symbols, sibling_symbols)` for a Python source file using `ast`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [], []
    changed: list[dict[str, Any]] = []
    siblings: list[dict[str, Any]] = []
    changed_classes: set[str] = set()
    all_top: list[tuple[str, str, int, int]] = []
    class_methods: dict[str, list[tuple[str, int, int]]] = {}

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            s_ln = int(node.lineno)
            e_ln = int(getattr(node, "end_lineno", s_ln) or s_ln)
            all_top.append((node.name, "function", s_ln, e_ln))
            if _overlaps(s_ln, e_ln, ranges):
                changed.append({
                    "file": rel_path,
                    "symbol": node.name,
                    "kind": "function",
                    "line": s_ln,
                    "end_line": e_ln,
                    "resolution": "python_ast",
                    "confidence": "resolved",
                })
        elif isinstance(node, ast.ClassDef):
            c_start = int(node.lineno)
            c_end = int(getattr(node, "end_lineno", c_start) or c_start)
            all_top.append((node.name, "class", c_start, c_end))
            methods: list[tuple[str, int, int]] = []
            class_hit = False
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    ms = int(sub.lineno)
                    me = int(getattr(sub, "end_lineno", ms) or ms)
                    methods.append((sub.name, ms, me))
                    if _overlaps(ms, me, ranges):
                        class_hit = True
                        changed.append({
                            "file": rel_path,
                            "symbol": f"{node.name}.{sub.name}",
                            "kind": "method",
                            "line": ms,
                            "end_line": me,
                            "resolution": "python_ast",
                            "confidence": "resolved",
                        })
            class_methods[node.name] = methods
            if class_hit or _overlaps(c_start, c_end, ranges):
                changed_classes.add(node.name)
                if not class_hit:
                    changed.append({
                        "file": rel_path,
                        "symbol": node.name,
                        "kind": "class",
                        "line": c_start,
                        "end_line": c_end,
                        "resolution": "python_ast",
                        "confidence": "resolved",
                    })

    # Siblings: (a) untouched peer classes in the SAME file (e.g. KbListDocsTool -> KbGetOutlineTool!)
    #           (b) untouched peer methods inside changed classes
    changed_sym_names = {c["symbol"] for c in changed}
    if changed_classes:
        for name, kind, s_ln, e_ln in all_top:
            if kind == "class" and name not in changed_classes:
                siblings.append({
                    "file": rel_path,
                    "symbol": name,
                    "kind": "sibling_class",
                    "line": s_ln,
                    "end_line": e_ln,
                    "relation": f"peer_class_of:{','.join(sorted(changed_classes)[:3])}",
                })
        for cname in sorted(changed_classes):
            for mname, ms, me in class_methods.get(cname, ()):
                fq = f"{cname}.{mname}"
                if fq not in changed_sym_names and not mname.startswith("__"):
                    siblings.append({
                        "file": rel_path,
                        "symbol": fq,
                        "kind": "sibling_method",
                        "line": ms,
                        "end_line": me,
                        "relation": f"peer_method_in:{cname}",
                    })
    elif changed:
        # Top-level function changed -> list untouched peer functions in same module with shared prefix
        prefixes = {c["symbol"].split("_", 1)[0] for c in changed if "_" in c["symbol"]}
        for name, kind, s_ln, e_ln in all_top:
            if kind == "function" and name not in changed_sym_names:
                if not prefixes or name.split("_", 1)[0] in prefixes:
                    siblings.append({
                        "file": rel_path,
                        "symbol": name,
                        "kind": "sibling_function",
                        "line": s_ln,
                        "end_line": e_ln,
                        "relation": "same_module_peer",
                    })
    return changed, siblings


def _find_brace_block_end_line(lines: list[str], start_1based: int, max_line: int) -> int:
    """Compute brace-balanced block end line for JS/TS/Go/Rust definitions (far more accurate than `start + 80`)."""
    depth = 0
    saw_open = False
    limit = min(len(lines), max_line)
    for ln_no in range(start_1based, limit + 1):
        txt = lines[ln_no - 1]
        for ch in txt:
            if ch == "{":
                depth += 1
                saw_open = True
            elif ch == "}":
                depth -= 1
                if saw_open and depth <= 0:
                    return ln_no
    return min(limit, start_1based + 80)


def _extract_regex_symbols(
    rel_path: str, source: str, ranges: list[tuple[int, int]], pat: re.Pattern[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    src_lines = source.splitlines()
    defs: list[tuple[str, int]] = []
    for idx, ln in enumerate(src_lines, start=1):
        m = pat.match(ln)
        if m:
            sym = next((g for g in m.groups() if g), "")
            if sym:
                defs.append((sym, idx))
    changed: list[dict[str, Any]] = []
    siblings: list[dict[str, Any]] = []
    for i, (sym, start) in enumerate(defs):
        next_start = (defs[i + 1][1] - 1) if (i + 1 < len(defs)) else len(src_lines)
        end = _find_brace_block_end_line(src_lines, start, max(start, next_start))
        if _overlaps(start, end, ranges):
            changed.append({
                "file": rel_path,
                "symbol": sym,
                "kind": "symbol",
                "line": start,
                "end_line": end,
                "resolution": "brace_heuristic",
                "confidence": "heuristic",
            })
        else:
            siblings.append({
                "file": rel_path,
                "symbol": sym,
                "kind": "sibling_symbol",
                "line": start,
                "end_line": end,
                "relation": "same_file_peer",
            })
    return changed, siblings if changed else []


def _extract_python_same_file_callers(
    rel_path: str, source: str, changed_symbols: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Find direct same-file Python AST calls to changed symbols (with import/alias tracking)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    targets: dict[str, tuple[str, int, int]] = {}
    for s in changed_symbols:
        if s.get("file") != rel_path:
            continue
        raw_sym = str(s.get("symbol") or "")
        leaf = raw_sym.split(".")[-1]
        if leaf and len(leaf) >= 4 and not leaf.startswith("__"):
            targets[leaf] = (raw_sym, int(s.get("line") or 0), int(s.get("end_line") or s.get("line") or 0))
    if not targets:
        return []
    src_lines = source.splitlines()
    found: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = ""
        if isinstance(node.func, ast.Name):
            callee = node.func.id
        elif isinstance(node.func, ast.Attribute):
            callee = node.func.attr
        if callee not in targets:
            continue
        raw_sym, s_ln, e_ln = targets[callee]
        c_ln = int(getattr(node, "lineno", 0) or 0)
        # Exclude recursive self-calls inside the symbol's own body
        if s_ln <= c_ln <= e_ln:
            continue
        snippet = src_lines[c_ln - 1].strip()[:120] if 1 <= c_ln <= len(src_lines) else callee
        found.append({
            "symbol": raw_sym,
            "caller_file": rel_path,
            "caller_line": c_ln,
            "snippet": snippet,
            "resolution": "python_ast_same_file",
            "confidence": "resolved",
        })
    return found


def _verify_python_ast_callsite(source: str, leaf: str, target_line: int) -> tuple[str, str]:
    """Verify whether a grep hit in a Python caller file is a genuine AST Call (with import/alias awareness)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return "text_callsite", "heuristic"
    aliases: set[str] = {leaf}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for al in node.names:
                if al.name == leaf:
                    aliases.add(al.asname or al.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and int(getattr(node, "lineno", 0) or 0) == target_line:
            callee = ""
            if isinstance(node.func, ast.Name):
                callee = node.func.id
            elif isinstance(node.func, ast.Attribute):
                callee = node.func.attr
            if callee in aliases:
                return "python_ast_callsite", "resolved"
    return "text_callsite", "heuristic"


def _load_optional_scip_callers(
    repo_root: Path, candidate_sha: str, changed_symbols: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Consume optional pre-generated `.kapi/scip.json` index if present and matching candidate_sha."""
    scip_path = repo_root / ".kapi" / "scip.json"
    if scip_path.is_symlink() or not scip_path.is_file() or not scip_path.resolve().is_relative_to(repo_root.resolve()):
        return []
    try:
        import json as _json

        data = _json.loads(scip_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    idx_sha = str(data.get("commit_sha") or "").strip()
    if idx_sha and candidate_sha and not candidate_sha.startswith(idx_sha):
        return []
    sym_names = {str(s.get("symbol") or "").split(".")[-1] for s in changed_symbols if s.get("symbol")}
    out: list[dict[str, Any]] = []
    for ref in data.get("references") or ():
        if not isinstance(ref, dict):
            continue
        sym = str(ref.get("symbol") or "")
        leaf = sym.split(".")[-1]
        if leaf in sym_names:
            cf = normalize_finding_path(ref.get("caller_file") or ref.get("file"))
            cln = int(ref.get("caller_line") or ref.get("line") or 0)
            if cf and cln >= 1:
                out.append({
                    "symbol": sym,
                    "caller_file": cf,
                    "caller_line": cln,
                    "snippet": str(ref.get("snippet") or sym)[:120],
                    "resolution": "scip_index",
                    "confidence": "resolved",
                })
    return out[:_MAX_CALLERS]


def _find_reverse_callers(
    repo_root: Path,
    candidate_sha: str,
    changed_symbols: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Find 1-hop reverse callers across `candidate_sha` via fast bounded `git grep`."""
    callers: list[dict[str, Any]] = []
    caller_files: set[str] = set()
    seen_sym_names: set[str] = set()

    for sym_info in changed_symbols:
        raw_sym = str(sym_info.get("symbol") or "")
        leaf = raw_sym.split(".")[-1]
        if not leaf or len(leaf) < 4 or leaf.startswith("__") or leaf in seen_sym_names:
            continue
        if leaf in ("main", "run", "get", "set", "init", "test", "load", "save", "close", "open", "read", "write"):
            continue
        seen_sym_names.add(leaf)
        src_file = str(sym_info.get("file") or "")
        # Search committed tree at candidate_sha (works even without checkout mutation!)
        proc = _git(repo_root, "grep", "-n", "-I", "-F", "-e", f"{leaf}(", candidate_sha, "--")
        if proc.returncode != 0:
            continue
        per_sym = 0
        for ln in (proc.stdout or "").splitlines():
            # Format: <sha>:<path>:<lineno>:<snippet>
            parts = ln.split(":", 3)
            if len(parts) < 4:
                continue
            c_file = normalize_finding_path(parts[1])
            if not c_file or c_file == src_file:
                continue
            if c_file.startswith(("docs/", "openspec/")):
                continue
            try:
                c_line = int(parts[2])
            except ValueError:
                continue
            snippet = parts[3].strip()[:120]
            # Ignore definition lines (`def foo(`, `function foo(`)
            if re.match(rf"^(?:async\s+)?(?:def|function|func|fn)\s+{re.escape(leaf)}\s*\(", snippet):
                continue
            res_kind = "text_callsite"
            conf = "heuristic"
            if c_file.endswith(".py"):
                c_src = _git_show_file(repo_root, candidate_sha, c_file)
                if c_src is not None:
                    res_kind, conf = _verify_python_ast_callsite(c_src, leaf, c_line)
            callers.append({
                "symbol": raw_sym,
                "caller_file": c_file,
                "caller_line": c_line,
                "snippet": snippet,
                "resolution": res_kind,
                "confidence": conf,
            })
            caller_files.add(c_file)
            per_sym += 1
            if per_sym >= 6 or len(callers) >= _MAX_CALLERS:
                break
        if len(callers) >= _MAX_CALLERS:
            break
    return callers, sorted(caller_files)


def build_impact_map(
    repo_root: Path,
    base_sha: str,
    candidate_sha: str,
    *,
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    """Compute a deterministic, bounded 0-token attack-surface & impact graph for `base_sha..candidate_sha`."""
    if (base_sha and base_sha.startswith("-")) or (candidate_sha and candidate_sha.startswith("-")):
        return {
            "changed_files_count": 0,
            "changed_symbols": [],
            "direct_callers": [],
            "caller_files": [],
            "sibling_implementations": [],
            "fail_open_hazards": [],
            "analysis_gaps": ["invalid_git_ref_rejected"],
        }
    root = Path(repo_root).resolve()
    files = list(changed_files or [])
    if not files and base_sha and candidate_sha and base_sha != candidate_sha:
        nf = _git(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", f"{base_sha}..{candidate_sha}")
        if nf.returncode == 0:
            files = [normalize_finding_path(p) for p in (nf.stdout or "").split("\0") if p.strip()]
    else:
        files = [normalize_finding_path(p) for p in files if normalize_finding_path(p)]

    changed_symbols: list[dict[str, Any]] = []
    siblings: list[dict[str, Any]] = []
    hazards: list[dict[str, Any]] = []
    analysis_gaps: list[str] = []
    same_file_callers: list[dict[str, Any]] = []

    for rel in files[:40]:
        if rel.startswith(("docs/", "openspec/", ".kapi/")) or rel.endswith((".md", ".lock", ".json", ".toml", ".yaml", ".yml")):
            continue
        ranges, added_lines = _changed_line_ranges_and_added(root, base_sha, candidate_sha, rel)
        if not ranges and not added_lines:
            continue

        # Fail-open / silent-fallback hazard radar on newly added/modified lines
        for lineno, text in added_lines:
            for h_kind, h_pat in _FAIL_OPEN_PATTERNS:
                if h_pat.search(text):
                    hazards.append({
                        "kind": h_kind,
                        "file": rel,
                        "line": lineno,
                        "snippet": text.strip()[:120],
                    })
                    if len(hazards) >= _MAX_HAZARDS:
                        break
            if len(hazards) >= _MAX_HAZARDS:
                break

        source = _git_show_file(root, candidate_sha, rel)
        if source is None:
            continue
        if rel.endswith(".py"):
            cs, sibs = _extract_python_symbols(rel, source, ranges)
            changed_symbols.extend(cs)
            siblings.extend(sibs)
            if cs:
                same_file_callers.extend(_extract_python_same_file_callers(rel, source, cs))
        elif rel.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
            cs, sibs = _extract_regex_symbols(rel, source, ranges, _TS_JS_SYMBOL_RE)
            changed_symbols.extend(cs)
            siblings.extend(sibs)
            analysis_gaps.append(f"regex_symbol_extraction:{rel}")
        elif rel.endswith(".go"):
            cs, sibs = _extract_regex_symbols(rel, source, ranges, _GO_SYMBOL_RE)
            changed_symbols.extend(cs)
            siblings.extend(sibs)
            analysis_gaps.append(f"regex_symbol_extraction:{rel}")
        elif rel.endswith(".rs"):
            cs, sibs = _extract_regex_symbols(rel, source, ranges, _RS_SYMBOL_RE)
            changed_symbols.extend(cs)
            siblings.extend(sibs)
            analysis_gaps.append(f"regex_symbol_extraction:{rel}")

    changed_symbols = changed_symbols[:_MAX_SYMBOLS]
    siblings = siblings[:_MAX_SIBLINGS]
    hazards = hazards[:_MAX_HAZARDS]
    direct_callers, caller_files = _find_reverse_callers(root, candidate_sha, changed_symbols)
    scip_callers = _load_optional_scip_callers(root, candidate_sha, changed_symbols)
    if same_file_callers or scip_callers:
        seen_c = {(c["symbol"], c["caller_file"], c["caller_line"]) for c in direct_callers}
        for extra_c in (*scip_callers, *same_file_callers):
            ck = (extra_c["symbol"], extra_c["caller_file"], extra_c["caller_line"])
            if ck not in seen_c and len(direct_callers) < _MAX_CALLERS:
                direct_callers.append(extra_c)
                seen_c.add(ck)
                if extra_c["caller_file"] not in caller_files:
                    caller_files.append(extra_c["caller_file"])
        caller_files = sorted(set(caller_files))

    from . import domain_signals as _domain_signals

    domain_ctx = _domain_signals.extract_domain_context(root, base_sha, candidate_sha, changed_files=files)

    result: dict[str, Any] = {
        "changed_files_count": len(files),
        "changed_symbols": changed_symbols,
        "direct_callers": direct_callers,
        "caller_files": caller_files,
        "sibling_implementations": siblings,
        "fail_open_hazards": hazards,
        "analysis_gaps": sorted(set(analysis_gaps))[:12],
    }
    if domain_ctx:
        result["domain_context"] = domain_ctx
    return result


def _pack_lines_within_budget(sections: list[list[str]], max_chars: int) -> str:
    """Pack complete markdown lines across sections without ever mid-line slicing."""
    out: list[str] = []
    used = 0
    for sec in sections:
        if not sec:
            continue
        for ln in sec:
            add = len(ln) + (1 if out else 0)
            if used + add > max_chars:
                return "\n".join(out)
            out.append(ln)
            used += add
    return "\n".join(out)


def format_impact_map_for_prompt(impact: dict[str, Any] | None) -> str:
    """Format an impact map into a compact, bounded reviewer briefing block."""
    if not isinstance(impact, dict):
        return ""
    syms = impact.get("changed_symbols") or []
    callers = impact.get("direct_callers") or []
    sibs = impact.get("sibling_implementations") or []
    hazards = impact.get("fail_open_hazards") or []
    raw_dc = impact.get("domain_context")
    domain_ctx: dict[str, Any] = raw_dc if isinstance(raw_dc, dict) and raw_dc else {}
    if not (syms or callers or sibs or hazards or domain_ctx):
        return ""

    # Non-SQL fast path: byte-identical legacy formatting (0 extra bytes!)
    if not domain_ctx:
        lines = ["## Pre-Computed Attack-Surface & Impact Map (0-Token Deterministic Analysis)"]
        if syms:
            lines.append("- **Changed Symbols**:")
            for s in syms[:16]:
                lines.append(f"  - `{s['file']}:{s['line']}` `{s['symbol']}` ({s['kind']})")
        if callers:
            lines.append("- **1-Hop Direct Callers (Check Contract & Regression Parity)**:")
            for c in callers[:14]:
                lines.append(f"  - `{c['caller_file']}:{c['caller_line']}` calls `{c['symbol']}` — `{c['snippet']}`")
        if sibs:
            lines.append("- **Sibling Implementations Checklist (MANDATORY Same-Invariant Sweep Targets)**:")
            for sb in sibs[:14]:
                lines.append(f"  - `{sb['file']}:{sb['line']}` `{sb['symbol']}` ({sb['relation']})")
        if hazards:
            lines.append("- **Fail-Open / Silent-Fallback Radar (Audit Every Branch Below)**:")
            for hz in hazards[:12]:
                lines.append(f"  - `{hz['file']}:{hz['line']}` [{hz['kind']}] `{hz['snippet']}`")
        gaps = impact.get("analysis_gaps") or []
        if gaps:
            lines.append(f"- **Static Analysis Limits**: {', '.join(gaps[:6])} (dynamic/reflection dispatch requires manual inspection)")
        return "\n".join(lines)[:3200]

    # Section-budgeted formatter when persistence `domain_context` is active (<= 3600 chars, no mid-line cuts!)
    sections: list[list[str]] = [["## Pre-Computed Attack-Surface & Impact Map (0-Token Deterministic Analysis)"]]

    # Prioritize persistence/DDL/read-write evidence first so it is NEVER starved by symbol lists
    dom_lines: list[str] = []
    tables = domain_ctx.get("touched_tables") or []
    ddl_files = domain_ctx.get("ddl_files") or []
    rw_sibs = domain_ctx.get("read_write_siblings") or []
    tx_sites = domain_ctx.get("tx_lock_sites") or []
    orm_sites = domain_ctx.get("orm_test_sites") or []
    if tables:
        dom_lines.append(f"- **Touched Persistence Tables/Models**: {', '.join(f'`{t}`' for t in tables[:8])}")
    if ddl_files:
        dom_lines.append("- **Repo DDL / Schema Entry Points (Inspect Real Indexes & Nullability Here)**:")
        for d in ddl_files[:6]:
            tbl_tag = f" [table={d['table']}]" if d.get("table") else ""
            dom_lines.append(f"  - `{d['file']}:{d['line']}`{tbl_tag} `{str(d.get('snippet') or '')[:90]}`")
        ddl_om = max(0, len(ddl_files) - 6) + int(domain_ctx.get("ddl_omitted") or 0)
        if ddl_om > 0:
            dom_lines.append(f"  - *(+{ddl_om} additional schema/migration file(s) omitted)*")
    if rw_sibs:
        dom_lines.append("- **Read/Write Sibling Paths (Advisory Parity Targets — Verify End-to-End Consistency)**:")
        for rw in rw_sibs[:8]:
            dom_lines.append(
                f"  - `{rw['file']}:{rw['line']}` [{rw['relation']}:`{rw['table']}`] `{str(rw.get('snippet') or '')[:85]}`"
            )
        rw_om = max(0, len(rw_sibs) - 8) + int(domain_ctx.get("read_write_omitted") or 0)
        if rw_om > 0:
            dom_lines.append(f"  - *(+{rw_om} additional reader/cache reference(s) omitted)*")
    if tx_sites:
        dom_lines.append("- **Transaction / Lock / Isolation Sites**:")
        for tx in tx_sites[:6]:
            dom_lines.append(f"  - `{tx['file']}:{tx['line']}` ({tx.get('side', '+')}) `{str(tx.get('snippet') or '')[:85]}`")
    if orm_sites:
        dom_lines.append("- **ORM / Test-Framework Fidelity Sites**:")
        for osite in orm_sites[:5]:
            dom_lines.append(f"  - `{osite['file']}:{osite['line']}` ({osite.get('side', '+')}) `{str(osite.get('snippet') or '')[:85]}`")
    if dom_lines:
        sections.append(dom_lines)

    if syms:
        s_lines = ["- **Changed Symbols**:"]
        for s in syms[:10]:
            s_lines.append(f"  - `{s['file']}:{s['line']}` `{s['symbol']}` ({s['kind']})")
        sections.append(s_lines)
    if callers:
        c_lines = ["- **1-Hop Direct Callers**:"]
        for c in callers[:8]:
            c_lines.append(f"  - `{c['caller_file']}:{c['caller_line']}` calls `{c['symbol']}` — `{str(c.get('snippet') or '')[:80]}`")
        sections.append(c_lines)
    if sibs:
        sb_lines = ["- **Sibling Implementations**:"]
        for sb in sibs[:8]:
            sb_lines.append(f"  - `{sb['file']}:{sb['line']}` `{sb['symbol']}` ({sb['relation']})")
        sections.append(sb_lines)
    if hazards:
        h_lines = ["- **Fail-Open / Silent-Fallback Radar**:"]
        for hz in hazards[:8]:
            h_lines.append(f"  - `{hz['file']}:{hz['line']}` [{hz['kind']}] `{str(hz.get('snippet') or '')[:85]}`")
        sections.append(h_lines)

    all_gaps = list(dict.fromkeys([*(impact.get("analysis_gaps") or ()), *(domain_ctx.get("analysis_gaps") or ())]))
    if all_gaps:
        sections.append([f"- **Static Analysis Limits**: {', '.join(all_gaps[:6])}"])

    return _pack_lines_within_budget(sections, 3600)
