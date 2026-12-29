"""Diff-Scoped Mutation Testing Deep Lane & Ratchet Hardening Bridge (`mutation.py`).

Pure Python stdlib (zero mandatory external deps). Solves behavioral Oracle collapse
("code logic broken, yet test suite stays green") WITHOUT taxing the daily-driver
`kapi gate` fast path:
- Invoked explicitly via `kapi gate --mutate sampled|full` or `kapi checks harden`.
- Includes a built-in zero-dependency Python AST diff-scoped sampled mutator operating
  inside an isolated detached worktree (never mutating the caller's working tree).
- Supports optional native external diff-scoped adapters when installed locally:
  `cargo-mutants --in-diff` (Rust), `stryker` (JS/TS), `gremlins` (Go), `mutmut` (Python).
- Surviving mutants NEVER block merges directly (avoiding equivalent-mutant noise);
  instead they produce test-adequacy diagnostics and concrete Ratchet regression-test
  drafts (`draft_ratchet_from_mutants`) to turn one-time mutation cost into permanent
  0-token checks!
"""

from __future__ import annotations

import ast
import copy
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .scanner_evidence import extract_added_diff_lines
from .verify_recipes import split_leading_env_argv

_SKIP_MUTATION_PREFIXES = ("tests/", "test/", "docs/", "openspec/", ".kapi/", "scripts/")


@dataclass(frozen=True)
class MutantCandidate:
    mutant_id: str
    file: str
    line: int
    operator: str
    original: str
    mutated: str
    mutated_source: str


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), "-c", "core.hooksPath=/dev/null", "--literal-pathspecs", *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        check=False,
    )


# High-signal AST operator flips (using AST node replacement + `ast.unparse`, never blind string replace!)
_CMP_AST_FLIPS: dict[type[ast.cmpop], tuple[str, type[ast.cmpop]]] = {
    ast.Lt: ("boundary_lt_to_lte", ast.LtE),
    ast.LtE: ("boundary_lte_to_lt", ast.Lt),
    ast.Gt: ("boundary_gt_to_gte", ast.GtE),
    ast.GtE: ("boundary_gte_to_gt", ast.Gt),
    ast.Eq: ("equality_eq_to_neq", ast.NotEq),
    ast.NotEq: ("equality_neq_to_eq", ast.Eq),
    ast.Is: ("identity_is_to_is_not", ast.IsNot),
    ast.IsNot: ("identity_is_not_to_is", ast.Is),
}


def _replace_span_in_source(source: str, node: ast.AST, replacement: str) -> str | None:
    """Replace exact AST node line/col span in source text."""
    s_ln = getattr(node, "lineno", None)
    e_ln = getattr(node, "end_lineno", None)
    s_col = getattr(node, "col_offset", None)
    e_col = getattr(node, "end_col_offset", None)
    if not (isinstance(s_ln, int) and isinstance(e_ln, int) and isinstance(s_col, int) and isinstance(e_col, int)):
        return None
    lines = source.splitlines(keepends=True)
    if s_ln < 1 or e_ln > len(lines):
        return None
    if s_ln == e_ln:
        ln_b = lines[s_ln - 1].encode("utf-8")
        new_ln = ln_b[:s_col] + replacement.encode("utf-8") + ln_b[e_col:]
        lines[s_ln - 1] = new_ln.decode("utf-8", errors="replace")
        return "".join(lines)
    start_b = lines[s_ln - 1].encode("utf-8")[:s_col]
    end_b = lines[e_ln - 1].encode("utf-8")[e_col:]
    merged = (start_b + replacement.encode("utf-8") + end_b).decode("utf-8", errors="replace")
    return "".join([*lines[: s_ln - 1], merged, *lines[e_ln:]])


def generate_python_diff_mutants(
    rel_path: str,
    source: str,
    changed_lines: set[int],
    *,
    max_per_file: int = 12,
) -> list[MutantCandidate]:
    """Generate high-value single-site AST mutations strictly on changed executable lines."""
    if not changed_lines:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    src_lines = source.splitlines()
    mutants: list[MutantCandidate] = []
    seen_sources: set[str] = set()

    def _add(line: int, op: str, orig: str, mut: str, new_src: str | None) -> None:
        if not new_src or new_src == source or new_src in seen_sources:
            return
        try:
            ast.parse(new_src)
        except SyntaxError:
            return
        seen_sources.add(new_src)
        mid = f"mut-{len(mutants) + 1:03d}-{Path(rel_path).stem}-L{line}-{op}"
        mutants.append(
            MutantCandidate(
                mutant_id=mid,
                file=rel_path,
                line=line,
                operator=op,
                original=orig.strip()[:120],
                mutated=mut.strip()[:120],
                mutated_source=new_src,
            )
        )

    for node in ast.walk(tree):
        if len(mutants) >= max_per_file:
            break
        ln = getattr(node, "lineno", 0)
        if ln not in changed_lines:
            continue

        # 1. Comparison boundary & equality flips (`<` <-> `<=`, `==` <-> `!=`, `is` <-> `is not`)
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            op_type = type(node.ops[0])
            if op_type in _CMP_AST_FLIPS:
                op_name, new_op_cls = _CMP_AST_FLIPS[op_type]
                orig_seg = ast.get_source_segment(source, node) or ""
                cloned = copy.deepcopy(node)
                cloned.ops = [new_op_cls()]
                mut_seg = ast.unparse(cloned)
                _add(ln, op_name, orig_seg, mut_seg, _replace_span_in_source(source, node, mut_seg))
                continue

        # 2. Boolean operator flip (`and` <-> `or`)
        if isinstance(node, ast.BoolOp):
            orig_seg = ast.get_source_segment(source, node) or ""
            cloned = copy.deepcopy(node)
            if isinstance(node.op, ast.And):
                cloned.op = ast.Or()
                mut_seg = ast.unparse(cloned)
                _add(ln, "bool_and_to_or", orig_seg, mut_seg, _replace_span_in_source(source, node, mut_seg))
                continue
            if isinstance(node.op, ast.Or):
                cloned.op = ast.And()
                mut_seg = ast.unparse(cloned)
                _add(ln, "bool_or_to_and", orig_seg, mut_seg, _replace_span_in_source(source, node, mut_seg))
                continue

        # 3. Boolean literal flip (`True` <-> `False`)
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            orig_lit = "True" if node.value else "False"
            mut_lit = "False" if node.value else "True"
            _add(ln, "bool_const_flip", orig_lit, mut_lit, _replace_span_in_source(source, node, mut_lit))
            continue

        # 4. Arithmetic operator flip (`+` <-> `-`)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
            orig_seg = ast.get_source_segment(source, node) or ""
            cloned = copy.deepcopy(node)
            if isinstance(node.op, ast.Add):
                cloned.op = ast.Sub()
                mut_seg = ast.unparse(cloned)
                _add(ln, "arith_add_to_sub", orig_seg, mut_seg, _replace_span_in_source(source, node, mut_seg))
                continue
            if isinstance(node.op, ast.Sub):
                cloned.op = ast.Add()
                mut_seg = ast.unparse(cloned)
                _add(ln, "arith_sub_to_add", orig_seg, mut_seg, _replace_span_in_source(source, node, mut_seg))
                continue

        # 5. Return value mutation (`return <non-None expr>` -> `return None`)
        if isinstance(node, ast.Return) and node.value is not None:
            if not (isinstance(node.value, ast.Constant) and node.value.value is None):
                line_txt = src_lines[ln - 1] if 1 <= ln <= len(src_lines) else ""
                _add(ln, "return_to_none", line_txt, "return None", _replace_span_in_source(source, node, "return None"))
                continue

    return mutants[:max_per_file]


def _run_test_argv(
    argv: list[str],
    *,
    cwd: Path,
    timeout_sec: int,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[str, int, int]:
    """Run test command safely without shell=True; disables .pyc writes to avoid stale bytecode poisoning!"""
    t0 = time.monotonic()
    try:
        env_overrides, cmd_argv = split_leading_env_argv(tuple(argv))
    except Exception:
        env_overrides, cmd_argv = {}, tuple(argv)
    if not cmd_argv:
        return "invalid", 127, 0
    run_env = {**os.environ, **env_overrides, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        proc = runner(
            list(cmd_argv),
            cwd=str(cwd),
            shell=False,
            env=run_env,
            capture_output=True,
            text=True,
            timeout=max(2, int(timeout_sec)),
            check=False,
        )
        ms = int((time.monotonic() - t0) * 1000)
        rc = int(proc.returncode)
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if rc == 0:
            return "passed", rc, ms
        if "SyntaxError:" in out or "IndentationError:" in out:
            return "invalid", rc, ms
        return "failed", rc, ms
    except subprocess.TimeoutExpired:
        return "timeout", 124, int((time.monotonic() - t0) * 1000)
    except OSError:
        return "invalid", 127, int((time.monotonic() - t0) * 1000)


def run_python_ast_diff_mutations(
    repo_root: Path,
    base_sha: str,
    head_sha: str,
    *,
    test_argv: list[str],
    test_cwd: str = ".",
    mutant_budget: int = 12,
    per_mutant_timeout_sec: int = 20,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Run built-in pure-stdlib Python AST diff-scoped mutation testing in an isolated detached worktree."""
    t0 = time.monotonic()
    repo = Path(repo_root).resolve()
    added_lines = extract_added_diff_lines(repo, base_sha, head_sha)
    py_targets = {
        rel: set(lmap.keys())
        for rel, lmap in added_lines.items()
        if rel.endswith(".py")
        and not rel.startswith(_SKIP_MUTATION_PREFIXES)
        and not Path(rel).name.startswith("test_")
        and not rel.endswith("_test.py")
    }
    if not py_targets:
        return {
            "ok": True,
            "engine": "kapi-python-ast-mutator",
            "status": "skipped_no_changed_python_source",
            "total_mutants": 0,
            "killed": 0,
            "survived": 0,
            "timeout": 0,
            "invalid": 0,
            "mutation_score": None,
            "survivors": [],
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    with tempfile.TemporaryDirectory(prefix="kapi-mutate-") as td:
        wt = Path(td) / "wt"
        add_p = _git(repo, "worktree", "add", "--detach", str(wt), head_sha)
        if add_p.returncode != 0:
            return {
                "ok": False,
                "engine": "kapi-python-ast-mutator",
                "status": "worktree_error",
                "error": add_p.stderr.strip()[:200],
                "total_mutants": 0,
                "killed": 0,
                "survived": 0,
                "timeout": 0,
                "invalid": 0,
                "mutation_score": None,
                "survivors": [],
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
        try:
            # Scrub any stale __pycache__ directories inside the fresh worktree
            for pyc_dir in wt.rglob("__pycache__"):
                if pyc_dir.is_dir() and not pyc_dir.is_symlink():
                    shutil.rmtree(pyc_dir, ignore_errors=True)
            eff_cwd = (wt / test_cwd).resolve() if test_cwd and test_cwd != "." else wt
            if not eff_cwd.is_relative_to(wt.resolve()):
                eff_cwd = wt

            # 1. Verify passing baseline before injecting any mutant!
            base_outcome, base_rc, base_ms = _run_test_argv(
                test_argv, cwd=eff_cwd, timeout_sec=max(per_mutant_timeout_sec, 60), runner=runner
            )
            if base_outcome != "passed":
                return {
                    "ok": False,
                    "engine": "kapi-python-ast-mutator",
                    "status": "baseline_failed",
                    "baseline_exit_code": base_rc,
                    "total_mutants": 0,
                    "killed": 0,
                    "survived": 0,
                    "timeout": 0,
                    "invalid": 0,
                    "mutation_score": None,
                    "survivors": [],
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }

            # 2. Collect diff-scoped candidates up to budget (skipping symlinks fail-closed!)
            candidates: list[MutantCandidate] = []
            originals: dict[str, str] = {}
            for rel, lines_set in sorted(py_targets.items()):
                fp = wt / rel
                if fp.is_symlink() or not fp.is_file() or not fp.resolve().is_relative_to(wt.resolve()):
                    continue
                src = fp.read_text(encoding="utf-8", errors="replace")
                originals[rel] = src
                rem = max(0, mutant_budget - len(candidates))
                if rem <= 0:
                    break
                candidates.extend(generate_python_diff_mutants(rel, src, lines_set, max_per_file=rem))

            eff_timeout = max(5, min(per_mutant_timeout_sec, max(8, (base_ms // 1000) * 4 + 5)))
            killed = 0
            survived = 0
            timeouts = 0
            invalid = 0
            survivors: list[dict[str, Any]] = []
            details: list[dict[str, Any]] = []

            for cand in candidates[:mutant_budget]:
                fp = wt / cand.file
                if fp.is_symlink() or not fp.resolve().is_relative_to(wt.resolve()):
                    invalid += 1
                    continue
                try:
                    fp.write_text(cand.mutated_source, encoding="utf-8")
                    outcome, rc, m_ms = _run_test_argv(test_argv, cwd=eff_cwd, timeout_sec=eff_timeout, runner=runner)
                finally:
                    fp.write_text(originals[cand.file], encoding="utf-8")

                if outcome == "failed":
                    status = "killed"
                    killed += 1
                elif outcome == "passed":
                    status = "survived"
                    survived += 1
                    survivors.append({
                        "mutant_id": cand.mutant_id,
                        "file": cand.file,
                        "line": cand.line,
                        "operator": cand.operator,
                        "original": cand.original,
                        "mutated": cand.mutated,
                        "status": "survived",
                        "suggested_ratchet_hint": (
                            f"Add a focused regression test asserting behavior at {cand.file}:{cand.line} "
                            f"that fails when `{cand.original}` is mutated to `{cand.mutated}`."
                        ),
                    })
                elif outcome == "timeout":
                    status = "timeout"
                    timeouts += 1
                else:
                    status = "invalid"
                    invalid += 1
                details.append({
                    "mutant_id": cand.mutant_id,
                    "file": cand.file,
                    "line": cand.line,
                    "operator": cand.operator,
                    "status": status,
                    "duration_ms": m_ms,
                })

            denom = killed + survived
            score = round(killed / denom, 4) if denom > 0 else None
            return {
                "ok": True,
                "engine": "kapi-python-ast-mutator",
                "status": "completed",
                "baseline_ms": base_ms,
                "total_mutants": len(details),
                "killed": killed,
                "survived": survived,
                "timeout": timeouts,
                "invalid": invalid,
                "mutation_score": score,
                "survivors": survivors,
                "details": details,
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
        finally:
            _git(repo, "worktree", "remove", "--force", str(wt))


def run_diff_mutation_suite(
    repo_root: Path,
    base_sha: str,
    head_sha: str,
    *,
    mode: str = "sampled",
    mutant_budget: int = 12,
    test_argv: list[str] | None = None,
    test_cwd: str = ".",
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Run opt-in diff-scoped mutation testing in an isolated detached worktree at `head_sha`."""
    if mode not in ("sampled", "full"):
        raise ValueError(f"invalid_mutation_mode:{mode!r}")
    repo = Path(repo_root).resolve()
    eff_budget = max(1, int(mutant_budget if mode == "sampled" else max(mutant_budget, 60)))

    # 1. Native Rust `cargo-mutants --in-diff` (runs inside detached worktree at head_sha!)
    if (repo / "Cargo.toml").is_file() and which_fn("cargo-mutants"):
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="kapi-cargo-mutants-") as td:
            wt = Path(td) / "wt"
            if _git(repo, "worktree", "add", "--detach", str(wt), head_sha).returncode != 0:
                return {"ok": False, "engine": "cargo-mutants", "status": "worktree_error", "survived": 0, "survivors": [], "duration_ms": int((time.monotonic() - t0) * 1000)}
            try:
                diff_file = Path(td) / "changes.diff"
                diff_p = _git(repo, "diff", "--no-ext-diff", f"{base_sha}..{head_sha}")
                diff_file.write_text(diff_p.stdout or "", encoding="utf-8")
                out_dir = Path(td) / "mutants.out"
                proc = runner(
                    ["cargo", "mutants", "--in-diff", str(diff_file), "--output", str(out_dir), "--no-times"],
                    cwd=str(wt),
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
                missed = []
                missed_json = out_dir / "missed.txt"
                if missed_json.is_file():
                    missed = [ln.strip() for ln in missed_json.read_text(encoding="utf-8").splitlines() if ln.strip()]
                return {
                    "ok": proc.returncode in (0, 2),
                    "engine": "cargo-mutants",
                    "status": "completed",
                    "survived": len(missed),
                    "survivors": [{"mutant_id": f"cargo-{i+1}", "description": m, "status": "survived"} for i, m in enumerate(missed[:eff_budget])],
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }
            finally:
                _git(repo, "worktree", "remove", "--force", str(wt))

    # 2. Native Go `gremlins` (runs inside detached worktree at head_sha!)
    if (repo / "go.mod").is_file() and which_fn("gremlins"):
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="kapi-gremlins-") as td:
            wt = Path(td) / "wt"
            if _git(repo, "worktree", "add", "--detach", str(wt), head_sha).returncode != 0:
                return {"ok": False, "engine": "gremlins", "status": "worktree_error", "survived": 0, "survivors": [], "duration_ms": int((time.monotonic() - t0) * 1000)}
            try:
                proc = runner(
                    ["gremlins", "unleash", "--diff", base_sha],
                    cwd=str(wt),
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
                lived = re.findall(r"LIVED\s+(.+)", proc.stdout or "")
                return {
                    "ok": proc.returncode in (0, 1),
                    "engine": "gremlins",
                    "status": "completed",
                    "survived": len(lived),
                    "survivors": [{"mutant_id": f"go-{i+1}", "description": m.strip(), "status": "survived"} for i, m in enumerate(lived[:eff_budget])],
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }
            finally:
                _git(repo, "worktree", "remove", "--force", str(wt))

    # 3. Default built-in zero-dependency Python AST diff-scoped mutator
    eff_test_argv = list(test_argv or [])
    if not eff_test_argv:
        if (repo / "uv.lock").is_file() and which_fn("uv"):
            eff_test_argv = ["uv", "run", "pytest", "-q"]
        else:
            py = which_fn("pytest")
            eff_test_argv = [py, "-q"] if py else ["python3", "-m", "pytest", "-q"]

    return run_python_ast_diff_mutations(
        repo,
        base_sha,
        head_sha,
        test_argv=eff_test_argv,
        test_cwd=test_cwd,
        mutant_budget=eff_budget,
        runner=runner,
    )


def draft_ratchet_candidates_from_mutants(mutation_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Bridge surviving mutants into structured Ratchet regression-test hardening candidates."""
    survivors = mutation_result.get("survivors") or []
    drafts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, s in enumerate(survivors, start=1):
        if not isinstance(s, dict):
            continue
        file_p = str(s.get("file") or "")
        line_no = int(s.get("line") or 0)
        op = str(s.get("operator") or "mutant")
        orig = str(s.get("original") or s.get("description") or "")
        mut = str(s.get("mutated") or "")
        digest_tail = hashlib.sha256(f"{file_p}|{line_no}|{op}|{orig}|{mut}|{idx}".encode("utf-8")).hexdigest()[:6]
        slug = re.sub(r"[^a-z0-9]+", "-", f"{Path(file_p).stem or 'mutant'}-l{line_no}-{op}".lower()).strip("-")[:38]
        cid = f"harden-{slug or idx}-{digest_tail}"
        if cid in seen_ids:
            cid = f"{cid}-{idx}"
        seen_ids.add(cid)
        drafts.append({
            "check_id": cid,
            "layer": "L3",
            "engine": "regression-test",
            "target_file": file_p,
            "target_line": line_no,
            "operator": op,
            "original": orig,
            "mutated": mut,
            "proof_hint": s.get("suggested_ratchet_hint") or f"Write a test that kills mutant {orig} -> {mut}",
        })
    return drafts
