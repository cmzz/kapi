"""Single-command OpenSpec-to-Goal launcher (`kapi goal from-spec`) for Kapi v1.1.

Eliminates the multi-step friction that previously caused agents/users to bypass
`kapi-goal` in favor of bare subagents:
1. Two-pass deterministic `tasks.md` DAG compiler supporting original markdown
   task IDs (`1.1`, `T1`, etc.) AND slugs, validating against unresolved
   dependencies, self-dependencies, and cycles, with complete wave barriers.
2. Resolves verification configuration in priority order:
   `--verify-config` -> `.kapi/verify.toml` -> `--test-cmd` (with `shlex.split`
   and automatic repo-script SHA-256 discovery) -> stack auto-detection
   (serializing ALL detected checks via `--checks-json`), compiling an honest
   `coverage_mode = "command_gate"` contract bound to exact `required_recipe_ids`.
3. Runs Fail-Closed preflight before creating/starting the goal.
4. Defaults to track-only observability budget (`budget_policy="observe"`,
   recording token/USD spend without blocking work on coding-plan subscriptions),
   canonical strong profiles (`claude` / `codex`), and auto-activates Orca inside active Orca terminals.
"""

from __future__ import annotations

import hashlib
import re
import shlex
import shutil
import subprocess
import tempfile
from contextlib import ExitStack
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

from . import contracts, host, oracle_adapter, router, verify_recipes
from .store import default_db_path

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_SECTION_NUM_RE = re.compile(r"^(\d+)\b")
_SECTION_DEPENDS_RE = re.compile(r"(?i)\bdepends\s+on\s*:\s*([^);\n]+)")
_SECTION_CLAUSE_RE = re.compile(
    r"(?i)^sections?\s+\d+(?:\s*(?:,\s*and\b|,|&|\+|\band\b)\s*(?:sections?\s+)?\d+)*$"
)
_TASK_LINE_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s*(.*)$")
_DEPENDS_RE = re.compile(r"(?i)\bdepends[_-]on\s*:\s*(.+?)(?=\s*\bwrite[_-]scopes?\s*:|$)")
_SCOPE_RE = re.compile(r"(?i)\bwrite[_-]scopes?\s*:\s*([^)\n]+?)(?=\s*\bdepends[_-]on\s*:|\)|$)")
_TASK_ID_PREFIX_RE = re.compile(r"^(T?\d+(?:\.\d+)*)\b[:.)\-\s]*")
_EXTERNAL_RUNTIME_KW_RE = re.compile(r"(?i)\b(docker|docker-compose|testcontainers|postgres|postgresql|mysql|mariadb|minio|redis|kafka|mongodb|containers?)\b")
_NO_DEPS_TOKENS = frozenset({"none", "null", "empty", "-"})

DEFAULT_EFFECTIVENESS_TOTAL_USD = 200.0
DEFAULT_EFFECTIVENESS_DAILY_USD = 100.0


def _parse_section_heading_deps(
    section_order: list[str], *, done_section_nums: set[str] | None = None
) -> dict[str, list[str] | None]:
    """Parse explicit section-level ``Depends on: Section N`` / ``Sections 4 & 5`` hints.

    Fails closed on unresolved, ambiguous, self-referential, or partially-parsed explicit
    section clauses. Returns ``None`` only for headings without an explicit ``Depends on:``
    hint so legacy ``tasks.md`` files keep the default sequential wave barrier.
    """
    num_counts: dict[str, int] = {}
    num_to_sec: dict[str, str] = {}
    sec_to_num: dict[str, str] = {}
    for sec in section_order:
        m_num = _SECTION_NUM_RE.match(sec.strip())
        if m_num:
            num = m_num.group(1)
            num_counts[num] = num_counts.get(num, 0) + 1
            num_to_sec[num] = sec
            sec_to_num[sec] = num
    done_nums = done_section_nums or set()

    out: dict[str, list[str] | None] = {}
    for sec in section_order:
        dep_matches = list(_SECTION_DEPENDS_RE.finditer(sec))
        if not dep_matches:
            out[sec] = None
            continue
        deps: list[str] = []
        saw_explicit = False
        saw_none = False
        own_num = sec_to_num.get(sec)
        for m_dep in dep_matches:
            body = re.split(
                r"(?i),\s*(?:parallelizable|can\s+run\s+in\s+parallel)\b", m_dep.group(1).strip(), maxsplit=1
            )[0].strip()
            if re.fullmatch(r"(?i)(?:none|null|empty|-)", body):
                saw_none = True
                saw_explicit = True
                continue
            if not re.search(r"(?i)\bsections?\b", body):
                continue
            if not _SECTION_CLAUSE_RE.fullmatch(body):
                raise ValueError(f"from_spec_invalid_section_dependency:{sec}:{body}")
            saw_explicit = True
            for n in dict.fromkeys(re.findall(r"\d+", body)):
                if own_num is not None and n == own_num:
                    raise ValueError(f"from_spec_self_section_dependency:{sec}->{n}")
                if num_counts.get(n, 0) > 1:
                    raise ValueError(f"from_spec_ambiguous_section_dependency:{sec}->{n}")
                if n in num_to_sec:
                    if num_to_sec[n] not in deps:
                        deps.append(num_to_sec[n])
                elif n in done_nums:
                    continue
                else:
                    raise ValueError(f"from_spec_unresolved_section_dependency:{sec}->{n}")
        if saw_none and deps:
            raise ValueError(f"from_spec_invalid_section_dependency:{sec}:conflicting_none_and_sections")
        out[sec] = deps if saw_explicit else None
    return out


def parse_spec_tasks_dag(
    tasks_text: str,
    *,
    change: str,
    section_barriers: bool = True,
    batch_by_section: bool = False,
) -> list[dict[str, Any]]:
    """Two-pass deterministic `tasks.md` DAG compiler (pending items only).

    Supports explicit `depends_on:` referencing original OpenSpec IDs (`1.1`, `T2`)
    or generated `task_key`s, rejects unresolved/self/cyclic dependencies fail-closed,
    and applies complete wave barriers between markdown sections when no explicit
    dependency is specified.
    """
    raw_items: list[dict[str, Any]] = []
    current_section = ""
    seen_keys: set[str] = set()
    alias_to_key: dict[str, str] = {}
    done_aliases: set[str] = set()
    done_section_nums: set[str] = set()
    idx = 0

    # Pass 1: collect all pending tasks, section groupings, and source-ID aliases
    for raw_line in tasks_text.splitlines():
        m_head = _HEADING_RE.match(raw_line)
        if m_head:
            heading = m_head.group(2).strip()
            if heading:
                current_section = heading
            continue

        m_task = _TASK_LINE_RE.match(raw_line)
        if not m_task:
            continue
        done = m_task.group(1).lower() == "x"
        text = m_task.group(2).strip()
        if not text:
            continue

        m_id = _TASK_ID_PREFIX_RE.match(text)
        source_id = m_id.group(1).strip() if m_id else None
        if done:
            if source_id:
                done_aliases.add(source_id.lower())
            m_sec_num = _SECTION_NUM_RE.match(current_section.strip()) if current_section else None
            if m_sec_num:
                done_section_nums.add(m_sec_num.group(1))
            continue

        idx += 1
        clean_subject = _TASK_ID_PREFIX_RE.sub("", text).strip() or text
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", clean_subject.lower()).strip("-")[:32] or f"item-{idx}"
        task_key = f"t{idx:02d}-{slug}"
        while task_key in seen_keys:
            task_key = f"{task_key}-{idx}"
        seen_keys.add(task_key)

        alias_to_key[task_key.lower()] = task_key
        if source_id:
            alias_to_key[source_id.lower()] = task_key

        explicit_deps: list[str] = []
        explicit_no_deps = False
        m_dep = _DEPENDS_RE.search(text)
        if m_dep:
            dep_body = m_dep.group(1).strip()
            if dep_body.lower() in ("[]", "()", "none", "null", "-"):
                explicit_no_deps = True
            else:
                for tok in re.split(r"[,;\s]+", dep_body):
                    t = tok.strip().strip("[](){}\"'`.,;")
                    if t:
                        explicit_deps.append(t)
                if explicit_deps and all(t.lower() in _NO_DEPS_TOKENS for t in explicit_deps):
                    explicit_deps = []
                    explicit_no_deps = True
                elif dep_body and not explicit_deps:
                    raise ValueError(f"from_spec_invalid_dependency_syntax:{task_key}:{dep_body}")

        write_scopes: list[str] = []
        m_sc = _SCOPE_RE.search(text)
        if m_sc:
            raw_scope_str = m_sc.group(1).strip()
            for raw_s in re.split(r"[,;]+", raw_scope_str):
                s = raw_s.strip().strip("`\"'()[]")
                if not s:
                    continue
                # Validate eagerly via canonical scope grammar (fail-closed on unsupported globs)
                write_scopes.append(contracts.format_canonical_scope(s, strict=True))
            if not write_scopes:
                raise ValueError(f"from_spec_empty_write_scope:{task_key}:{raw_scope_str!r}")

        desc_parts = [f"OpenSpec change `{change}`"]
        if current_section:
            desc_parts.append(f"Section: {current_section}")
        desc_parts.append(f"Task: {text}")
        raw_items.append(
            {
                "task_key": task_key,
                "source_id": source_id,
                "subject": clean_subject[:120],
                "description": "\n".join(desc_parts),
                "section": current_section,
                "explicit_deps": explicit_deps,
                "explicit_no_deps": explicit_no_deps,
                "write_scopes": write_scopes,
                "priority": 100 + idx,
            }
        )

    # Pass 2: resolve dependencies, apply complete section wave barriers, validate DAG
    section_keys: dict[str, list[str]] = {}
    section_order: list[str] = []
    for item in raw_items:
        sec = item["section"]
        if sec not in section_keys:
            section_keys[sec] = []
            section_order.append(sec)
        section_keys[sec].append(item["task_key"])

    prev_section_for: dict[str, str | None] = {}
    for i, sec in enumerate(section_order):
        prev_section_for[sec] = section_order[i - 1] if i > 0 else None
    section_heading_deps = _parse_section_heading_deps(section_order, done_section_nums=done_section_nums)

    tasks: list[dict[str, Any]] = []
    graph: dict[str, list[str]] = {}
    for item in raw_items:
        tk = item["task_key"]
        resolved_deps: list[str] = []
        if item["explicit_deps"]:
            for raw_dep in item["explicit_deps"]:
                dl = raw_dep.lower()
                if dl in done_aliases:
                    continue
                target = alias_to_key.get(dl)
                if target is None:
                    raise ValueError(f"from_spec_unresolved_dependency:{tk}->{raw_dep}")
                if target == tk:
                    raise ValueError(f"from_spec_self_dependency:{tk}")
                if target not in resolved_deps:
                    resolved_deps.append(target)
        elif section_barriers and not item.get("explicit_no_deps"):
            explicit_sec_deps = section_heading_deps.get(item["section"])
            if explicit_sec_deps is not None:
                for dep_sec in explicit_sec_deps:
                    for dk in section_keys.get(dep_sec, []):
                        if dk not in resolved_deps:
                            resolved_deps.append(dk)
            else:
                prev_sec = prev_section_for.get(item["section"])
                if prev_sec is not None:
                    # Full wave barrier: tasks in wave N wait for all tasks in wave N-1
                    resolved_deps = list(section_keys[prev_sec])

        graph[tk] = resolved_deps
        tasks.append(
            {
                "task_key": tk,
                "subject": item["subject"],
                "description": item["description"],
                "section": item["section"],
                "depends_on": resolved_deps,
                "write_scopes": item["write_scopes"],
                "priority": item["priority"],
            }
        )

    # Validate acyclic DAG and return in topological order so parents always precede children
    try:
        topo_order = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError(f"from_spec_dependency_cycle:{exc}") from exc
    by_key = {t["task_key"]: t for t in tasks}
    ordered = [by_key[k] for k in topo_order]
    if not batch_by_section:
        return ordered
    return _contract_dag_by_section(ordered, change=change)


def _is_narrow_scoped(task: dict[str, Any]) -> bool:
    scopes = list(task.get("write_scopes") or [])
    if not scopes:
        return False
    return all(contracts.canonicalize_scope_rule(s)[1] != "repo_wildcard" for s in scopes)


def _contract_dag_by_section(
    ordered: list[dict[str, Any]], *, change: str
) -> list[dict[str, Any]]:
    """Contract tightly coupled tasks in the same markdown section into 1 macro hot-session task.

    Zero-trust invariants (enforced fail-closed):
    - Never merges explicitly narrow-scoped tasks with unscoped or wildcard (`.`/`*`) tasks.
    - Guarantees acyclicity by splitting a section into cycle-free sub-batches whenever an
      intermediate external node sits on a dependency path between two tasks in the same section.
    - Remaps all external dependencies and re-validates acyclic DAG via TopologicalSorter.
    """
    # Maintain exact contracted-bucket ancestor sets so merging NEVER creates a cycle (even across interleaved sections)
    groups: list[tuple[str, list[dict[str, Any]]]] = []
    bucket_idx_of: dict[str, int] = {}
    bucket_ancestors: list[set[int]] = []
    latest_bucket_idx: dict[tuple[str, bool], int] = {}
    for t in ordered:
        dep_buckets = {bucket_idx_of[d] for d in (t.get("depends_on") or []) if d in bucket_idx_of}
        t_anc_buckets: set[int] = set(dep_buckets)
        for db in dep_buckets:
            t_anc_buckets.update(bucket_ancestors[db])
        sec = str(t.get("section") or "").strip()
        if not sec:
            idx_new = len(groups)
            groups.append((t["task_key"], [t]))
            bucket_ancestors.append(t_anc_buckets)
            bucket_idx_of[t["task_key"]] = idx_new
            continue
        narrow = _is_narrow_scoped(t)
        gkey = (sec, narrow)
        cand_idx = latest_bucket_idx.get(gkey)
        can_merge = False
        if cand_idx is not None:
            # Merging t into cand_idx creates a cycle iff any dep bucket (other than cand_idx) already has cand_idx as an ancestor.
            can_merge = not any(cand_idx in bucket_ancestors[db] for db in dep_buckets if db != cand_idx)
        if can_merge and cand_idx is not None:
            groups[cand_idx][1].append(t)
            bucket_idx_of[t["task_key"]] = cand_idx
            added_anc = t_anc_buckets - {cand_idx}
            bucket_ancestors[cand_idx].update(added_anc)
            for j in range(len(groups)):
                if cand_idx in bucket_ancestors[j]:
                    bucket_ancestors[j].update(added_anc)
        else:
            idx_new = len(groups)
            groups.append((f"{sec}::{'scoped' if narrow else 'wide'}", [t]))
            bucket_ancestors.append(t_anc_buckets)
            latest_bucket_idx[gkey] = idx_new
            bucket_idx_of[t["task_key"]] = idx_new

    old_to_new: dict[str, str] = {}
    contracted: list[dict[str, Any]] = []
    seen_macro: set[str] = set()
    for idx, (_glabel, members) in enumerate(groups, start=1):
        if len(members) == 1:
            m = dict(members[0])
            old_to_new[m["task_key"]] = m["task_key"]
            contracted.append(m)
            continue
        sec_name = members[0]["section"]
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", sec_name.lower()).strip("-")[:28] or f"sec-{idx}"
        macro_key = f"s{idx:02d}-{slug}"
        while macro_key in seen_macro:
            macro_key = f"{macro_key}-{idx}"
        seen_macro.add(macro_key)
        for m in members:
            old_to_new[m["task_key"]] = macro_key
        merged_scopes = sorted({s for m in members for s in (m.get("write_scopes") or [])})
        bullet_lines = [f"- [{m['task_key']}] {m['subject']}" for m in members]
        desc = (
            f"OpenSpec change `{change}` (batched hot-session section: {sec_name}, {len(members)} steps)\n"
            + "\n".join(bullet_lines)
        )
        contracted.append({
            "task_key": macro_key,
            "subject": f"{sec_name} ({len(members)} steps)"[:120],
            "description": desc,
            "section": sec_name,
            "depends_on": [d for m in members for d in (m.get("depends_on") or [])],
            "write_scopes": merged_scopes,
            "priority": min(int(m["priority"]) for m in members),
            "batched_members": [m["task_key"] for m in members],
        })

    new_graph: dict[str, list[str]] = {}
    for node in contracted:
        nk = node["task_key"]
        remapped: list[str] = []
        for dep in node["depends_on"]:
            tgt = old_to_new.get(dep)
            if tgt is None:
                raise ValueError(f"from_spec_batch_unresolved_dep:{nk}->{dep}")
            if tgt != nk and tgt not in remapped:
                remapped.append(tgt)
        node["depends_on"] = remapped
        new_graph[nk] = remapped
    try:
        new_order = list(TopologicalSorter(new_graph).static_order())
    except CycleError as exc:
        raise ValueError(f"from_spec_batch_dependency_cycle:{exc}") from exc
    by_new = {n["task_key"]: n for n in contracted}
    return [by_new[k] for k in new_order]


def compute_parallel_waves(
    dag_tasks: list[dict[str, Any]],
    *,
    max_concurrency: int,
) -> dict[str, Any]:
    """Summarize topological parallel waves and diagnose any serialization bottlenecks."""
    if not dag_tasks:
        return {"max_concurrency": max(1, int(max_concurrency or 1)), "optimistic_wildcards": True, "waves": [], "max_wave_width": 0, "serial_reasons": []}

    depth: dict[str, int] = {}
    for t in dag_tasks:
        deps = [d for d in (t.get("depends_on") or []) if d in depth]
        depth[t["task_key"]] = (max(depth[d] for d in deps) + 1) if deps else 1

    grouped: dict[int, list[str]] = {}
    for t in dag_tasks:
        w = depth[t["task_key"]]
        grouped.setdefault(w, []).append(t["task_key"])

    waves = [{"wave": w, "count": len(keys), "task_keys": keys} for w, keys in sorted(grouped.items())]
    max_wave_width = max((w["count"] for w in waves), default=0)
    serial_reasons: list[str] = []
    cap = max(1, int(max_concurrency or 1))
    if cap <= 1 and max_wave_width > 1:
        serial_reasons.append("max_concurrency=1_caps_parallel_waves")
    if len(dag_tasks) > 1 and max_wave_width == 1:
        sections = [t.get("section") or "" for t in dag_tasks]
        if len(set(sections)) == len(dag_tasks):
            serial_reasons.append("each_task_in_separate_section_wave_barrier: group independent tasks under the same markdown heading to run them in parallel")
        else:
            serial_reasons.append("linear_depends_on_chain")
    return {"max_concurrency": cap, "optimistic_wildcards": True, "waves": waves, "max_wave_width": max_wave_width, "serial_reasons": serial_reasons}


def _kw_covered_by_oracle(kw: str, oracle_haystack: str) -> bool:
    if kw in oracle_haystack:
        return True
    if kw == "postgresql" and "postgres" in oracle_haystack:
        return True
    if kw in ("container", "containers") and ("docker" in oracle_haystack or "testcontainers" in oracle_haystack or "container" in oracle_haystack):
        return True
    return False


def detect_from_spec_warnings(
    dag_tasks: list[dict[str, Any]],
    *,
    oracle_cmd: str,
    verify_source: str,
    parallelism: dict[str, Any],
    verify_commands: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Detect high-risk structural mismatches before Goal creation (never blocks launch)."""
    warnings: list[dict[str, Any]] = []
    extra_cmds = " ".join(verify_commands or [])
    oracle_haystack = f"{oracle_cmd} {verify_source} {extra_cmds}".lower()

    flagged_tasks: list[str] = []
    matched_kws: set[str] = set()
    for t in dag_tasks:
        txt = f"{t.get('subject', '')}\n{t.get('description', '')}"
        kws = {m.group(1).lower() for m in _EXTERNAL_RUNTIME_KW_RE.finditer(txt)}
        missing_in_oracle = {kw for kw in kws if not _kw_covered_by_oracle(kw, oracle_haystack)}
        if missing_in_oracle:
            flagged_tasks.append(str(t.get("task_key") or ""))
            matched_kws.update(missing_in_oracle)

    if flagged_tasks:
        warnings.append(
            {
                "code": "oracle_external_runtime_mismatch",
                "severity": "warning",
                "tasks": flagged_tasks,
                "detected_keywords": sorted(matched_kws),
                "message": (
                    "Some tasks mention external containers/services "
                    f"({', '.join(sorted(matched_kws))}) not referenced in the Oracle command "
                    f"({verify_source}). Clean-checkout Oracle runs that skip container tests "
                    "may cause cross-vendor final review to flag an infra-oracle-gap."
                ),
                "hint": (
                    "Wire the integration check into `--test-cmd` / `.kapi/verify.toml` if available "
                    "in clean checkouts, or move live container verification outside Kapi code tasks."
                ),
            }
        )

    if parallelism.get("serial_reasons"):
        reasons = list(parallelism["serial_reasons"])
        if any("section_wave_barrier" in r for r in reasons):
            hint = ("Pass `--no-section-barriers` or add `depends_on: none` on independent tasks " "in `tasks.md` to unlock parallel waves.")
        elif any("max_concurrency=1" in r for r in reasons):
            hint = "Pass `--max-concurrency 4` to allow parallel wave dispatch."
        else:
            hint = "Relax unnecessary `depends_on:` chains in `tasks.md` to widen parallel waves."
        warnings.append(
            {
                "code": "serialized_task_graph",
                "severity": "info",
                "serial_reasons": reasons,
                "message": ("Task DAG currently serializes to max_wave_width=" f"{parallelism.get('max_wave_width')} ({', '.join(reasons)})."),
                "hint": hint,
            }
        )
    return warnings


def resolve_verification_plan(
    repo_root: Path,
    *,
    verify_config_rel: str | None = None,
    test_cmd: str | None = None,
    protected_paths: list[str] | None = None,
    requires_bin: list[str] | None = None,
) -> dict[str, Any]:
    """Resolve `.kapi/verify.toml`, explicit `--test-cmd`, or auto-detected stack verification."""
    root = Path(repo_root).resolve()
    extra_protected = list(protected_paths or [])

    if verify_config_rel:
        cfg = verify_recipes.load_verify_config(root, verify_config_rel)
        oracle_cmd = oracle_adapter.build_adapter_command(verify_config=verify_config_rel)
        prot = sorted(set(cfg.protected_paths) | set(extra_protected))
        source = verify_config_rel
    elif test_cmd:
        tokens = shlex.split(test_cmd)
        if not tokens:
            raise ValueError("from_spec_empty_test_cmd")
        has_shell_ops = verify_recipes.has_unquoted_shell_ops(test_cmd)
        disc_tokens = verify_recipes.tokenize_shell_for_discovery(test_cmd) if has_shell_ops else tokens
        discovered_scripts = verify_recipes.discover_referenced_scripts(disc_tokens, root, ".")
        chk = (
            verify_recipes.VerifyCheck(name="command-gate", shell_cmd=test_cmd, requires_bin=tuple(requires_bin or ()))
            if has_shell_ops
            else verify_recipes.VerifyCheck(name="command-gate", argv=tuple(tokens), requires_bin=tuple(requires_bin or ()))
        )
        cfg = verify_recipes.VerifyConfig(
            version=1,
            source_path=None,
            checks=(chk,),
            preflight_requires_bin=tuple(requires_bin or ()),
            protected_paths=tuple(sorted(discovered_scripts | set(extra_protected))),
        )
        oracle_cmd = oracle_adapter.build_adapter_command(test_cmd=test_cmd, requires_bin=requires_bin, use_shell=has_shell_ops)
        prot = sorted(set(cfg.protected_paths))
        if not prot:
            for candidate in ("pyproject.toml", "go.mod", "package.json", "Makefile"):
                if (root / candidate).is_file():
                    prot = [candidate]
                    break
        source = "test-cmd"
    else:
        cfg = verify_recipes.detect_default_verify_config(root)
        if cfg is None:
            raise ValueError("from_spec_no_verify_config: add `.kapi/verify.toml` or pass `--test-cmd`")
        if cfg.source_path:
            oracle_cmd = oracle_adapter.build_adapter_command(verify_config=cfg.source_path)
            source = cfg.source_path
        elif len(cfg.checks) == 1 and cfg.checks[0].argv is not None:
            first_chk = cfg.checks[0]
            cmd_str = shlex.join(first_chk.argv)
            oracle_cmd = oracle_adapter.build_adapter_command(test_cmd=cmd_str, requires_bin=list(first_chk.requires_bin))
            source = f"auto:{cfg.detected_stack or 'default'}"
        else:
            # Preserve ALL detected checks (e.g. Node typecheck + test + build)
            oracle_cmd = oracle_adapter.build_adapter_command(checks_json=verify_recipes.serialize_checks_spec(cfg))
            source = f"auto:{cfg.detected_stack or 'default'}"
        prot = sorted(set(cfg.protected_paths) | set(extra_protected))

    if not prot:
        raise ValueError("from_spec_no_protected_paths: provide `--protected-path` or `.kapi/verify.toml`")

    return {"config": cfg, "oracle_cmd": oracle_cmd, "protected_paths": prot, "source": source, "coverage_mode": "command_gate"}


def _detect_current_branch(repo_root: Path) -> str:
    proc = subprocess.run(["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        br = proc.stdout.strip()
        if br and br != "HEAD":
            return br
    return "main"


def _effective_profiles(
    repo_root: Path,
    *,
    generator: str | None,
    verifier: str | None,
    execution_runtime: str,
    caller_host: str | None = None,
) -> tuple[str, str, dict[str, router.ModelProfile]]:
    profiles = router.load_goal_profiles(repo_root)
    if generator and verifier:
        return (router.resolve_profile(generator, profiles).name, router.resolve_profile(verifier, profiles).name, profiles)
    claude_bin = (profiles["claude"].cli_bin if "claude" in profiles else None) or "claude"
    codex_bin = (profiles["codex"].cli_bin if "codex" in profiles else None) or "codex"
    agy_bin = (profiles["agy"].cli_bin if "agy" in profiles else None) or "agy"
    has_claude = bool(shutil.which(claude_bin))
    claude_ready = bool(has_claude and "claude" in profiles and router.is_claude_cli_logged_in(claude_bin))
    has_codex = bool(shutil.which(codex_bin))
    has_agy = bool("agy" in profiles and shutil.which(agy_bin))

    if generator:
        gen = router.resolve_profile(generator, profiles).name
    elif execution_runtime == "orca":
        if claude_ready:
            gen = "claude"
        elif has_agy:
            gen = "agy"
        else:
            gen = "claude" if (has_claude and "claude" in profiles) else ("codex" if "codex" in profiles else "claude")
    else:
        if caller_host == "agy" and has_agy:
            gen = "agy"
        elif claude_ready:
            gen = "claude"
        elif has_agy:
            gen = "agy"
        else:
            gen = "claude" if (has_claude and "claude" in profiles) else "deepseek"

    if verifier:
        ver = router.resolve_profile(verifier, profiles).name
    else:
        if has_codex and "codex" in profiles:
            ver = "codex"
        elif claude_ready:
            ver = "claude"
        elif has_agy:
            ver = "agy"
        else:
            ver = "claude" if "claude" in profiles else "codex"

    gen_p = router.resolve_profile(gen, profiles)
    ver_p = router.resolve_profile(ver, profiles)
    if router.identities_conflict(router.canonical_profile_identity(gen_p), ver_p):
        if router.infer_underlying_vendor(gen_p) == "openai":
            ver = "agy" if (has_agy and not claude_ready) else "claude"
        else:
            ver = "codex"
    return gen, ver, profiles


def _resolve_commit_sha(repo_root: Path, ref: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "-c", "core.hooksPath=/dev/null", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return proc.stdout.strip().lower()
    return None


def launch_from_spec(
    *,
    repo_root: Path,
    change: str,
    base_branch: str | None = None,
    base_ref: str | None = None,
    verify_config_rel: str | None = None,
    test_cmd: str | None = None,
    protected_paths: list[str] | None = None,
    requires_bin: list[str] | None = None,
    write_scopes: list[str] | None = None,
    generator: str | None = None,
    verifier: str | None = None,
    verifier_review: str = "final",
    budget_policy: str = "observe",
    total_budget_usd: float = DEFAULT_EFFECTIVENESS_TOTAL_USD,
    daily_budget_usd: float = DEFAULT_EFFECTIVENESS_DAILY_USD,
    max_rounds: int = 100,
    max_no_progress: int = 8,
    execution_runtime: str = "auto",
    max_concurrency: int | None = None,
    yes: bool = False,
    db_path: Path | None = None,
    caller_host: str | None = None,
    request_id: str | None = None,
    skip_preflight: bool = False,
    allow_kapi_source_edits: bool = False,
    section_barriers: bool = True,
    batch_by_section: bool = False,
    auto_deps: bool = False,
    sync_base: bool = False,
) -> dict[str, Any]:
    """Preview (default) or atomically launch (`yes=True`) a durable Goal from an OpenSpec change."""
    if not isinstance(change, str) or not contracts._NAME.fullmatch(change) or ".." in change:
        raise ValueError(f"invalid_change_name:{change!r}")
    eff_verifier_review = str(verifier_review or "final").strip().lower()
    if eff_verifier_review not in ("off", "final", "progressive", "milestone", "always"):
        raise ValueError(f"invalid verifier_review: {verifier_review!r}")
    # Store DDL/validation accepts ('off', 'milestone', 'always'); both 'final' and 'progressive' map
    # to 'milestone' in goals.verifier_review_mode while preserving exact mode in contract.policy.verifier_review.
    store_review_mode = "milestone" if eff_verifier_review in ("final", "progressive") else eff_verifier_review
    root = Path(repo_root).resolve()
    if allow_kapi_source_edits:
        contracts.assert_external_kapi_install(root)
    eff_branch = (base_ref or "").strip() or base_branch or _detect_current_branch(root)
    explicit_ref = bool((base_ref or "").strip() or (base_branch and base_branch.startswith("refs/")))

    base_sync_info: dict[str, Any] | None = None
    if sync_base:
        if explicit_ref:
            raise ValueError(f"from_spec_sync_base_incompatible_with_explicit_ref:{eff_branch}")
        from . import lifecycle as _lifecycle

        topo = _lifecycle._resolve_repo_topology(root)
        base_sync_info = _lifecycle._sync_base_branch_ff_only(topo["main_wt"], topo["worktrees"], eff_branch, fetch=True)

    with ExitStack() as stack:
        inspect_root = root
        compile_base = eff_branch
        change_dir = root / "openspec" / "changes" / change
        force_synced_checkout = bool(sync_base and base_sync_info is not None)
        if explicit_ref or force_synced_checkout or not change_dir.is_dir():
            target_sha = (
                str(base_sync_info["after_sha"])
                if (force_synced_checkout and base_sync_info and base_sync_info.get("after_sha"))
                else _resolve_commit_sha(root, eff_branch)
            )
            head_sha = _resolve_commit_sha(root, "HEAD")
            if target_sha and (not change_dir.is_dir() or ((explicit_ref or force_synced_checkout) and target_sha != head_sha)):
                tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="kapi-from-spec-ref-"))).resolve()
                clean = tmp_dir / "repo"
                clone_proc = subprocess.run(
                    ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "clone", "--quiet", "--shared", "--no-checkout", "--", str(root), str(clean)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if clone_proc.returncode == 0:
                    co_proc = subprocess.run(
                        ["git", "-C", str(clean), "-c", "core.hooksPath=/dev/null", "checkout", "--quiet", "--detach", target_sha],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if co_proc.returncode == 0:
                        inspect_root = clean
                        compile_base = target_sha
                    elif explicit_ref or force_synced_checkout:
                        raise RuntimeError(f"from_spec_ref_checkout_failed:{target_sha[:12]}")
                elif explicit_ref or force_synced_checkout:
                    raise RuntimeError(f"from_spec_ref_clone_failed:{target_sha[:12]}")

        change_dir = inspect_root / "openspec" / "changes" / change
        if not change_dir.is_dir():
            raise FileNotFoundError(f"openspec_change_not_found:{root / 'openspec' / 'changes' / change}")

        tasks_md = change_dir / "tasks.md"
        if tasks_md.is_file():
            dag_tasks = parse_spec_tasks_dag(
                tasks_md.read_text(encoding="utf-8", errors="replace"),
                change=change,
                section_barriers=bool(section_barriers),
                batch_by_section=bool(batch_by_section),
            )
        else:
            dag_tasks = []
        if not dag_tasks:
            dag_tasks = [
                {
                    "task_key": "t01-implement-change",
                    "subject": f"Implement {change}",
                    "description": f"Implement all OpenSpec requirements for `{change}`.",
                    "section": "",
                    "depends_on": [],
                    "write_scopes": [],
                    "priority": 100,
                }
            ]

        vplan = resolve_verification_plan(
            inspect_root,
            verify_config_rel=verify_config_rel,
            test_cmd=test_cmd,
            protected_paths=protected_paths,
            requires_bin=requires_bin,
        )
        if auto_deps and vplan.get("config") is not None and vplan["config"].deps is None:
            detected_deps = verify_recipes.detect_auto_deps(inspect_root)
            if detected_deps is not None:
                orig_cfg = vplan["config"]
                new_cfg = verify_recipes.VerifyConfig(
                    version=orig_cfg.version,
                    source_path=orig_cfg.source_path,
                    checks=orig_cfg.checks,
                    preflight_requires_bin=orig_cfg.preflight_requires_bin,
                    preflight_checks=orig_cfg.preflight_checks,
                    prepare_checks=orig_cfg.prepare_checks,
                    protected_paths=orig_cfg.protected_paths,
                    detected_stack=orig_cfg.detected_stack,
                    deps=detected_deps,
                )
                vplan["config"] = new_cfg
                if str(vplan["source"]).startswith("auto:") and all(c.argv is not None for c in new_cfg.checks):
                    vplan["oracle_cmd"] = oracle_adapter.build_adapter_command(
                        checks_json=verify_recipes.serialize_checks_spec(new_cfg),
                        requires_bin=list(new_cfg.preflight_requires_bin) or None,
                    )
                else:
                    parsed_a = oracle_adapter.parse_adapter_command_args(vplan["oracle_cmd"])
                    if parsed_a is not None and not parsed_a.auto_deps:
                        vplan["oracle_cmd"] = f"{vplan['oracle_cmd']} --auto-deps"
        preflight = (
            {"ok": True, "infra_blocked": False, "missing_bins": [], "failed_preflight": [], "warnings": []}
            if skip_preflight
            else verify_recipes.run_preflight(vplan["config"], inspect_root)
        )
        if preflight["infra_blocked"]:
            return {"ok": False, "infra_blocked": True, "error": "infra_blocked", "message": preflight["rejection_reason"], "preflight": preflight}

        from . import lease_policy as _lease_policy

        env_probe = host.detect_environment()
        eff_rt, runtime_resolution = _lease_policy.resolve_runtime_with_reason(execution_runtime, env_probe)
        eff_conc = max_concurrency if max_concurrency is not None else 4
        resolved_caller = host.resolve_caller_host(caller_host)
        eff_gen, eff_ver, profiles = _effective_profiles(
            inspect_root,
            generator=generator,
            verifier=verifier,
            execution_runtime=eff_rt,
            caller_host=resolved_caller,
        )
        roles, readiness = host.routing(eff_gen, eff_ver, None, store_review_mode, budget_policy, profiles, execution_runtime=eff_rt, coverage_mode="command_gate")
        policy = {
            "title": change,
            "objective": f"Implement and verify OpenSpec change `{change}`",
            "base_branch": eff_branch,
            "total_budget_usd": total_budget_usd,
            "daily_budget_usd": daily_budget_usd,
            "max_no_progress_rounds": max_no_progress,
            "max_rounds": max_rounds,
            "generator_profile": roles["worker"]["name"],
            "verifier_profile": router.resolve_profile(eff_ver, profiles).name,
            "planner_profile": None,
            "verifier_review": eff_verifier_review,
            "budget_policy": budget_policy,
            "execution_runtime": eff_rt,
            "max_concurrency": eff_conc,
            "roles": roles,
            "repo_root": str(root),
            "verify_source": vplan["source"],
            "batch_by_section": bool(batch_by_section),
            "auto_deps": bool(auto_deps),
        }
        eff_write_scopes = ["."] if write_scopes is None else list(write_scopes)
        contract = contracts.compile_contract(
            inspect_root,
            change,
            base_branch=compile_base,
            oracle_cmd=vplan["oracle_cmd"],
            protected_paths=vplan["protected_paths"],
            verifier_review_mode=store_review_mode,
            write_scopes=eff_write_scopes,
            coverage_mode="command_gate",
            policy=policy,
            allow_kapi_source_edits=bool(allow_kapi_source_edits),
        )

    parallelism = compute_parallel_waves(dag_tasks, max_concurrency=eff_conc)
    verify_cmd_list: list[str] = []
    if vplan.get("config") is not None:
        for chk in getattr(vplan["config"], "checks", None) or []:
            parts: list[str] = []
            c_argv = getattr(chk, "argv", None)
            if isinstance(c_argv, (list, tuple)) and c_argv:
                parts.append(" ".join(str(x) for x in c_argv))
            c_shell = getattr(chk, "shell_cmd", None)
            if isinstance(c_shell, str) and c_shell.strip():
                parts.append(c_shell.strip())
            c_pre = getattr(chk, "preflight_argv", None)
            if isinstance(c_pre, (list, tuple)) and c_pre:
                parts.append(" ".join(str(x) for x in c_pre))
            c_bins = getattr(chk, "requires_bin", None)
            if isinstance(c_bins, (list, tuple)) and c_bins:
                parts.append(" ".join(str(x) for x in c_bins))
            if parts:
                verify_cmd_list.append(" ".join(parts))
    warnings = detect_from_spec_warnings(
        dag_tasks,
        oracle_cmd=vplan["oracle_cmd"],
        verify_source=vplan["source"],
        parallelism=parallelism,
        verify_commands=verify_cmd_list,
    )
    if not explicit_ref:
        try:
            from . import lifecycle as _lifecycle

            fresh = _lifecycle._branch_behind_ahead(root, eff_branch)
            if int(fresh.get("behind") or 0) > 0:
                warnings.append(
                    {
                        "code": "base_branch_behind_remote",
                        "severity": "warning",
                        "base_branch": eff_branch,
                        "behind_commits": int(fresh["behind"]),
                        "remote_ref": fresh.get("remote_ref"),
                        "message": (
                            f"Local base branch `{eff_branch}` is {int(fresh['behind'])} commit(s) behind "
                            f"`{fresh.get('remote_ref')}`."
                        ),
                        "hint": "Re-run with `--sync-base` (or `git pull --ff-only`) to start from latest upstream code.",
                    }
                )
        except Exception:
            pass

    preview = {
        "change": change,
        "repo_root": str(root),
        "base_branch": eff_branch,
        "base_sha": contract["base_sha"],
        "coverage_mode": contract.get("coverage_mode", "command_gate"),
        "required_recipe_ids": contract.get("required_recipe_ids", []),
        "verify_source": vplan["source"],
        "protected_paths": contract["protected_paths"],
        "execution_runtime": eff_rt,
        "runtime_resolution": runtime_resolution,
        "max_concurrency": eff_conc,
        "generator": policy["generator_profile"],
        "verifier": policy["verifier_profile"],
        "verifier_review": eff_verifier_review,
        "budget_policy": budget_policy,
        "total_budget_usd": total_budget_usd,
        "daily_budget_usd": daily_budget_usd,
        "scenarios_count": len(contract["scenario_ids"]),
        "tasks_count": len(dag_tasks),
        "parallelism": parallelism,
        "warnings": warnings,
        "tasks": [
            {
                "task_key": t["task_key"],
                "subject": t["subject"],
                "depends_on": t["depends_on"],
                "write_scopes": t["write_scopes"] if t["write_scopes"] else eff_write_scopes,
            }
            for t in dag_tasks
        ],
        "contract_digest": contract["contract_digest"],
        "preflight": preflight,
        **({"base_sync": base_sync_info} if base_sync_info is not None else {}),
    }

    if not yes:
        next_parts = ["kapi", "goal", "from-spec", "--change", shlex.quote(change)]
        if verify_config_rel:
            next_parts.extend(["--verify-config", shlex.quote(verify_config_rel)])
        if test_cmd:
            next_parts.extend(["--test-cmd", shlex.quote(test_cmd)])
        if batch_by_section:
            next_parts.append("--batch-by-section")
        if auto_deps:
            next_parts.append("--auto-deps")
        if not section_barriers:
            next_parts.append("--no-section-barriers")
        if execution_runtime != "auto":
            next_parts.extend(["--runtime", shlex.quote(execution_runtime)])
        if max_concurrency is not None:
            next_parts.extend(["--max-concurrency", str(int(max_concurrency))])
        if eff_verifier_review != "final":
            next_parts.extend(["--verifier-review", shlex.quote(eff_verifier_review)])
        next_parts.append("--yes")
        return {
            "ok": True,
            "mode": "preview",
            "preview": preview,
            "warnings": warnings,
            "readiness": readiness,
            "environment": env_probe,
            "next_command": " ".join(next_parts),
        }

    store_path = Path(db_path) if db_path else default_db_path(root)
    store = host.HostStore(store_path, resolved_caller)
    req_id = (request_id or "").strip() or f"from-spec-{change}-{hashlib.sha256(contract['contract_digest'].encode()).hexdigest()[:12]}"

    goal = store.create_goal(
        repo_root=root,
        title=policy["title"],
        objective=policy["objective"],
        oracle_cmd=vplan["oracle_cmd"],
        base_branch=eff_branch,
        protected_paths=contract["protected_paths"],
        protected_hashes=contract["protected_hashes"],
        verifier_review_mode=store_review_mode,
        total_budget_usd=total_budget_usd,
        daily_budget_usd=daily_budget_usd,
        max_no_progress_rounds=max_no_progress,
        max_rounds=max_rounds,
        generator_profile=policy["generator_profile"],
        verifier_profile=policy["verifier_profile"],
        budget_policy=budget_policy,
        execution_runtime=eff_rt,
        max_concurrency=eff_conc,
        contract=contract,
        request_id=req_id,
        profile_hash=roles["worker"]["fingerprint"],
        host=resolved_caller,
    )

    goal_id = goal["goal_id"]
    key_to_task_id: dict[str, str] = {}
    created_tasks: list[dict[str, Any]] = []
    existing_tasks = store.list_tasks(goal_id)
    for et in existing_tasks:
        ek = et.get("item_key") or et.get("task_key")
        if ek:
            key_to_task_id[ek] = et["task_id"]

    is_fresh_launch = not bool(goal.get("start_key"))
    if is_fresh_launch:
        for t in dag_tasks:
            if t["task_key"] in key_to_task_id:
                continue
            dep_ids = [key_to_task_id[dk] for dk in t["depends_on"] if dk in key_to_task_id]
            task_scopes = t["write_scopes"] if t["write_scopes"] else eff_write_scopes
            created = store.add_task(
                goal_id,
                subject=t["subject"],
                description=t["description"],
                kind="code",
                depends_on=dep_ids,
                priority=t["priority"],
                task_key=t["task_key"],
                write_scopes=task_scopes,
            )
            key_to_task_id[t["task_key"]] = created["task_id"]
            created_tasks.append(created)

        plan_digest = store.plan_digest(goal_id)
        goal = store.start(goal_id, plan_digest, f"start-{req_id}", resolved_caller)
        try:
            store.record_event(
                goal_id,
                "goal.provenance",
                _lease_policy.build_provenance_payload(
                    entrypoint="goal.from_spec",
                    runtime_resolution=runtime_resolution,
                    effective_max_concurrency=eff_conc,
                    budget_policy=budget_policy,
                    verifier_review=eff_verifier_review,
                    generator_profile=policy["generator_profile"],
                    verifier_profile=policy["verifier_profile"],
                    caller_host=resolved_caller,
                ),
            )
        except Exception:
            pass

    # Atomically supersede older untouched 0-attempt active duplicate goals ONLY on fresh launches
    # (never on idempotent `request_id` replays!).
    superseded_empty_goals: list[str] = []
    active_sibling_goals: list[str] = []
    if is_fresh_launch and str(goal.get("phase") or "") == "active":
        try:
            superseded_empty_goals, sib_rows = store.supersede_empty_goals_for_replacement(
                replacement_goal_id=goal_id,
                repo_root=root,
                base_branch=eff_branch,
                title=policy["title"],
            )
            for sib in sib_rows:
                sgid = str(sib.get("goal_id") or "")
                if sgid:
                    active_sibling_goals.append(sgid)
                    warnings.append(
                        {
                            "code": "active_sibling_goal_exists",
                            "severity": "warning",
                            "goal_id": sgid,
                            "rounds_completed": int(sib.get("rounds_completed") or 0),
                            "attempts": int(sib.get("attempts") or 0),
                            "message": (
                                f"Active sibling goal `{sgid}` already exists on `{eff_branch}` "
                                f"(rounds={int(sib.get('rounds_completed') or 0)}, attempts={int(sib.get('attempts') or 0)})."
                            ),
                        }
                    )
        except Exception:
            pass

    # Best-effort registration of real non-ephemeral local stores in ~/.kapi/hub.toml (never raises)
    try:
        from . import hub as _hub

        _hub.register_local_store(store.db_path, root)
    except Exception:
        pass

    return {
        "ok": True,
        "mode": "launched",
        "goal": goal,
        "tasks_created": len(created_tasks),
        "preview": preview,
        "warnings": warnings,
        "readiness": readiness,
        **({"superseded_empty_goals": superseded_empty_goals} if superseded_empty_goals else {}),
        **({"active_sibling_goals": active_sibling_goals} if active_sibling_goals else {}),
        "next_command": f"kapi daemon run --goal-id {goal_id} --exit-on-block",
    }
