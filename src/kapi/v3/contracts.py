"""Compile a fresh or continued OpenSpec change into immutable inputs.

The authorizing copy lives in the goal store. A checkout receives only public
specifications and their index, never Oracle configuration or holdout material.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

from .registry import scan_secrets
from .. import _legacy

SNAPSHOT_DIR = _legacy.SPEC_SNAPSHOT_DIR
_MAX_SNAPSHOT = 4 * 1024 * 1024
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_SECTION = re.compile(
    r"^##\s+(?:(ADDED|MODIFIED|REMOVED|RENAMED)\s+)?Requirements\s*$", re.M | re.I
)
_REQUIREMENT = re.compile(r"^###\s+Requirement:[ \t]*(.+?)\s*$", re.M | re.I)
_SCENARIO = re.compile(r"^####\s+Scenario:[ \t]*(.+?)\s*$", re.M | re.I)


def digest(value: Any) -> str:
    data = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(data.encode()).hexdigest()


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        timeout=60,
        text=True,
        errors="replace",
    )
    if proc.returncode:
        raise ValueError(f"contract_git_error:{args[0]}:{proc.stderr.strip()[:300]}")
    return proc.stdout.strip()


def resolve_base(repo_root: Path, base_branch: str) -> str:
    return _git(
        repo_root,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{base_branch}^{{commit}}",
    )


def require_descendant(repo_root: Path, base: str, sha: str) -> None:
    if sha != base:
        _git(repo_root, "merge-base", "--is-ancestor", base, sha)


def _check_entrypoint(command: str, root: Path, protected: dict[str, str]) -> None:
    """A repository script explicitly invoked by the command must be pinned too.

    This is a configuration check, not a shell parser. Imported dependencies
    and indirect entry points belong in the project's declared protection set.
    """
    for word in shlex.split(command):
        if word.startswith("-") or "=" in word:
            continue
        path = Path(word)
        if path.is_absolute():
            continue
        if path.as_posix() in protected:
            return
        if len(word) > 255:
            continue
        source = root / path
        if source.is_file() and (
            source.suffix in {".py", ".sh", ".js", ".mjs", ".cjs", ".ts", ".rb"}
            or os.access(source, os.X_OK)
        ):
            raise ValueError(f"contract_unprotected_oracle_entrypoint:{word}")


_UNSAFE_GLOB_CHARS = frozenset("?[]")


def canonicalize_scope_rule(raw: str, *, strict: bool = True) -> tuple[str, str]:
    """Canonical single-source scope grammar returning ``(normalized_prefix, mode)``.

    Supported forms (fail-closed on all other glob/traversal/absolute inputs):
    - ``.``, ``*``, ``**``, ``**/*`` -> ``("", "repo_wildcard")``
    - ``dir``, ``dir/``, ``dir/**``, ``dir/**/*`` -> ``("dir", "subtree")``
    - ``dir/*`` -> ``("dir", "direct_children")``
    """
    if not isinstance(raw, str) or "\0" in raw or any(ord(c) < 32 for c in raw):
        raise ValueError(f"contract_invalid_path:{raw!r}")
    if "\\" in raw:
        raise ValueError(f"contract_invalid_path:{raw!r}")
    s = raw.strip()
    if not s:
        if strict:
            raise ValueError(f"contract_invalid_path:{raw!r}")
        return ("", "repo_wildcard")
    if s in (".", "*", "**", "**/*"):
        return ("", "repo_wildcard")
    if s.startswith("/") or (len(s) >= 2 and s[1] == ":" and s[0].isalpha()):
        if strict:
            raise ValueError(f"contract_invalid_path:{raw!r}")
        return ("", "repo_wildcard")
    mode = "subtree"
    if s.endswith("/**/*"):
        s = s[:-5]
    elif s.endswith("/**"):
        s = s[:-3]
    elif s.endswith("/*"):
        s = s[:-2]
        mode = "direct_children"
    s = s.rstrip("/")
    while s.startswith("./"):
        s = s[2:]
    if not s or s == ".":
        return ("", "repo_wildcard") if mode == "subtree" else ("", "direct_children")
    if "*" in s or any(ch in _UNSAFE_GLOB_CHARS for ch in s):
        raise ValueError(f"unsupported_write_scope_glob:{raw!r}")
    parts = [p for p in s.split("/") if p and p != "."]
    if not parts or any(p == ".." or p.casefold() == ".git" for p in parts):
        raise ValueError(f"contract_invalid_path:{raw!r}")
    return ("/".join(parts), mode)


def format_canonical_scope(raw: str, *, strict: bool = True) -> str:
    prefix, mode = canonicalize_scope_rule(raw, strict=strict)
    if mode == "repo_wildcard":
        return "."
    if mode == "direct_children":
        return f"{prefix}/*" if prefix else "./*"
    return prefix


def scope_matches_path(scope: str, git_path: str, *, case_insensitive: bool = False) -> bool:
    prefix, mode = canonicalize_scope_rule(scope, strict=True)
    gp = git_path.casefold() if case_insensitive else git_path
    pf = prefix.casefold() if case_insensitive else prefix
    if mode == "repo_wildcard":
        return True
    if mode == "direct_children":
        if not pf:
            return "/" not in gp
        if not gp.startswith(pf + "/"):
            return False
        rest = gp[len(pf) + 1 :]
        return bool(rest) and "/" not in rest
    return gp == pf or gp.startswith(pf + "/")


def scope_contains(parent: str, child: str) -> bool:
    p_pf, p_mode = canonicalize_scope_rule(parent, strict=True)
    c_pf, c_mode = canonicalize_scope_rule(child, strict=True)
    if p_mode == "repo_wildcard":
        return True
    if c_mode == "repo_wildcard":
        return False
    if p_mode == "direct_children":
        if c_mode == "direct_children":
            return p_pf == c_pf
        return scope_matches_path(parent, c_pf) and False  # subtree cannot fit inside direct_children
    # parent is subtree(p_pf)
    return c_pf == p_pf or c_pf.startswith(p_pf + "/")


def scopes_overlap(scope_a: str, scope_b: str) -> bool:
    a_pf, a_mode = canonicalize_scope_rule(scope_a, strict=True)
    b_pf, b_mode = canonicalize_scope_rule(scope_b, strict=True)
    if a_mode == "repo_wildcard" or b_mode == "repo_wildcard":
        return True
    if a_pf == b_pf:
        return True
    if a_mode == "subtree" and b_pf.startswith(a_pf + "/"):
        return True
    if b_mode == "subtree" and a_pf.startswith(b_pf + "/"):
        return True
    if a_mode == "direct_children" and scope_matches_path(scope_a, b_pf):
        return True
    if b_mode == "direct_children" and scope_matches_path(scope_b, a_pf):
        return True
    return False


def _relative(name: str) -> str:
    if not isinstance(name, str) or not name.strip() or "\\" in name or "\0" in name:
        raise ValueError("contract_invalid_path")
    path = Path(name)
    if (
        path.is_absolute()
        or ".." in path.parts
        or any(p.casefold() == ".git" for p in path.parts)
    ):
        raise ValueError(f"contract_invalid_path:{name}")
    return path.as_posix()


def _inside(path: str, parent: str) -> bool:
    return scope_matches_path(parent, path)


def _reserved(contract: dict, path: str) -> bool:
    # Check case-insensitively as well on macOS and other folding filesystems.
    allow_self = bool(contract.get("allow_kapi_source_edits"))
    protected = [
        *([] if allow_self else ["src/kapi"]),
        *_legacy.spec_snapshot_dirs(),
        ".kapi/review-focus.md",
        *contract["protected_paths"],
        *contract["sources"],
    ]
    return any(scope_matches_path(name, path, case_insensitive=True) for name in protected)


def validate_scopes(contract: dict, write_scopes: list[str] | None = None) -> list[str]:
    """An omitted task scope inherits its goal. Empty goal scope is read-only."""
    allowed = [format_canonical_scope(a) for a in contract["write_scopes"]]
    scopes = allowed if write_scopes is None else write_scopes
    if not isinstance(scopes, list):
        raise ValueError("contract_invalid_scopes")
    result = sorted({format_canonical_scope(s) for s in scopes})
    for path in result:
        pf, _mode = canonicalize_scope_rule(path)
        check_target = pf or "."
        if (pf and _reserved(contract, check_target)) or not any(scope_contains(a, path) for a in allowed):
            raise ValueError(f"contract_scope_exceeded:{path}")
    return result


def check_paths(
    contract: dict, changed_files: list[str], write_scopes: list[str] | None = None
) -> None:
    """Check both sides of renames. Callers use Git --no-renames."""
    validate_contract(contract)
    allowed = validate_scopes(contract, write_scopes)
    for raw in changed_files:
        name = _relative(raw)
        if _reserved(contract, name) or not any(
            scope_matches_path(scope, name) for scope in allowed
        ):
            raise ValueError(f"contract_write_forbidden:{name}")


def _source_file(root: Path, rel: str) -> Path:
    path = root / _relative(rel)
    if path.resolve() != path or path.is_symlink():
        raise ValueError(f"contract_symlink:{rel}")
    return path


def _id(title: str) -> str:
    name = "-".join(unicodedata.normalize("NFKC", title.strip()).casefold().split())
    if not name:
        raise ValueError("contract_empty_heading")
    return name.replace("%", "%25").replace("/", "%2F")


def _blocks(pattern: re.Pattern, text: str):
    matches = list(pattern.finditer(text))
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        yield (match[1] or "").strip(), text[match.end() : end].strip()


def _structure(text: str) -> str:
    """Mask fenced examples. OpenSpec 1.x show --json omits heading names."""
    lines: list[str] = []
    fence = ""
    for line in text.splitlines():
        if fence:
            if line.strip().startswith(fence):
                fence = ""
            elif line.startswith("#"):
                # Keep example content in the bound scenario while preventing
                # Markdown inside a code fence from becoming an actual ID.
                line = " " + line
        elif match := re.match(r"^\s*(`{3,}|~{3,})", line):
            fence = match[1]
        lines.append(line)
    if fence:
        raise ValueError("contract_unterminated_fence")
    return "\n".join(lines)


def predict_impact(scenarios: list[dict], delta: list[dict]) -> dict[str, str]:
    """Shadow comparison only. This intentionally cannot restrict verifier input."""
    direct = {row["id"] for row in delta}
    capabilities = {key.split("/", 1)[0] for key in direct}
    return {
        row["id"]: "direct" if row["id"] in direct else "same_capability"
        for row in scenarios
        if row["id"].split("/", 1)[0] in capabilities
    }


def _operations(cap: str, delta: str):
    """Yield each unambiguous operation once, including its original wording."""
    touched: set[str] = set()
    text = _structure(delta)
    for line in text.splitlines():
        if re.match(r"^#{1,6}[ \t]+(?:Requirement|Scenario)\b", line, re.I):
            if not (_SCENARIO.fullmatch(line) or _REQUIREMENT.fullmatch(line)):
                raise ValueError(f"contract_bad_heading:{line}")
        if line.startswith("## ") and not _SECTION.fullmatch(line):
            raise ValueError(f"contract_unknown_section:{line}")
    sections = list(_blocks(_SECTION, text))
    header = _SECTION.split(text, maxsplit=1)[0]
    if not sections or _REQUIREMENT.search(header) or _SCENARIO.search(header):
        raise ValueError(f"contract_missing_delta:{cap}")
    for operation, section in sections:
        operation = operation.upper()
        if not operation:
            raise ValueError(f"contract_missing_operation:{cap}")
        if operation == "RENAMED":
            rows = []
            for line in section.splitlines():
                if not line.strip():
                    continue
                match = re.fullmatch(
                    r"\s*[-*]?\s*(FROM|TO):\s*`?(?:###\s+Requirement:\s*)?([^`]+?)`?\s*",
                    line,
                    re.I,
                )
                if not match or match[1].upper() != ("TO" if len(rows) % 2 else "FROM"):
                    raise ValueError(f"contract_invalid_rename:{cap}")
                rows.append(match[2].strip())
            if not rows or len(rows) % 2:
                raise ValueError(f"contract_invalid_rename:{cap}")
            requirements = list(zip(rows[::2], rows[1::2]))
        else:
            requirements = list(_blocks(_REQUIREMENT, section))
            if not requirements or _SCENARIO.search(
                section[: _REQUIREMENT.search(section).start()]
            ):
                raise ValueError(f"contract_missing_requirement:{cap}")
        for title, body in requirements:
            key = _id(title)
            if key in touched:
                raise ValueError(f"contract_duplicate_requirement:{cap}/{key}")
            touched.add(key)
            if operation == "RENAMED":
                destination = _id(body)
                if destination in touched:
                    raise ValueError(
                        f"contract_duplicate_requirement:{cap}/{destination}"
                    )
                touched.add(destination)
            yield operation, title, body


def _scenarios(
    cap: str,
    delta: str,
    original: str | None,
    *,
    history: tuple[str, ...] = (),
    continued: bool = False,
) -> list[dict]:
    """Apply frozen deltas over the original master before reading a new change."""
    old: dict[str, str | None] = {}
    for title, body in _blocks(_REQUIREMENT, _structure(original or "")):
        if _id(title) in old:
            raise ValueError(f"contract_duplicate_requirement:{cap}/{title}")
        old[_id(title)] = body
    # Replay accepted texts, never reconstruct a requirement from its scenario IDs.
    # Retired names remain reserved because their migration checks still run.
    for accepted in history:
        for operation, title, body in _operations(cap, accepted):
            key = _id(title)
            if operation == "RENAMED":
                old[_id(body)] = old[key]
            old[key] = None if operation in ("REMOVED", "RENAMED") else body

    output: list[dict] = []

    def add(title: str, label: str, operation: str, details: str):
        output.append(
            {
                "id": f"{_id(cap)}/{_id(title)}/{_id(label)}",
                "operation": operation,
                "requirement": title,
                "scenario": label,
                "text": details,
            }
        )

    for operation, title, body in _operations(cap, delta):
        key = _id(title)
        prior = old.get(key)
        if operation != "ADDED" and prior is None:
            raise ValueError(f"contract_unknown_requirement:{cap}/{key}")
        if continued and operation == "ADDED" and key in old:
            raise ValueError(f"contract_duplicate_requirement:{cap}/{key}")
        if operation in ("REMOVED", "RENAMED"):
            destination = _id(body) if operation == "RENAMED" else None
            if destination in old:
                raise ValueError(f"contract_duplicate_requirement:{cap}/{destination}")
            label = f"renamed-to-{destination}" if destination else "removed"
            add(title, label, operation, f"{prior}\n{operation}: {body}")
            if not (continued and destination and prior and _SCENARIO.search(prior)):
                continue
            # A rename must prove the migration AND keep the former behaviors.
            title, body = body, prior
        cases = list(_blocks(_SCENARIO, body))
        if not cases:
            raise ValueError(f"contract_missing_scenarios:{cap}/{key}")
        intro = _SCENARIO.split(body, maxsplit=1)[0].strip()
        for label, details in cases:
            if not details:
                raise ValueError(f"contract_empty_scenario:{cap}/{key}/{label}")
            add(title, label, operation, f"{intro}\n\n{details}".strip())
    return output


def _changes(parent: dict) -> list[str]:
    return parent["series"]["changes"] if "series" in parent else [parent["change"]]


def _read_spec(
    repo: Path, change: str, parent: dict | None = None
) -> tuple[dict[str, str], list[dict]]:
    changes = _changes(parent) if parent else []
    if change.casefold() in {name.casefold() for name in changes}:
        raise ValueError(f"contract_duplicate_change:{change}")
    prefix = f"openspec/changes/{change}"
    spec_dir = _source_file(repo, f"{prefix}/specs")
    if not spec_dir.is_dir():
        raise ValueError(f"contract_missing_specs:{change}")
    sources = dict(parent["sources"]) if parent else {}
    total = sum(len(content.encode()) for content in sources.values())
    capabilities = {
        rel.split("/")[-2].casefold(): rel.split("/")[-2]
        for rel in sources
        if rel.endswith("/spec.md")
    }

    def read(rel: str) -> str:
        nonlocal total
        path = _source_file(repo, rel)
        if not path.is_file():
            raise ValueError(f"contract_missing_spec_file:{rel}")
        total += path.stat().st_size
        if total > _MAX_SNAPSHOT:
            raise ValueError("contract_snapshot_too_large")
        text = path.read_bytes().decode()
        if scan_secrets(text):
            raise ValueError(f"contract_sensitive_spec:{rel}")
        sources[rel] = text
        return text

    for name in ("proposal.md", "design.md", "tasks.md"):
        rel = f"{prefix}/{name}"
        if _source_file(repo, rel).exists():
            read(rel)
    for directory in sorted(spec_dir.iterdir()):
        if directory.is_symlink():
            raise ValueError(f"contract_symlink:{directory.name}")
        if not directory.is_dir():
            continue
        cap = directory.name
        if not _NAME.fullmatch(cap):
            raise ValueError(f"contract_invalid_capability:{cap}")
        if capabilities.setdefault(cap.casefold(), cap) != cap:
            raise ValueError(f"contract_ambiguous_capability:{cap}")
        read(f"{prefix}/specs/{cap}/spec.md")
        master = f"openspec/specs/{cap}/spec.md"
        if not any(
            f"openspec/changes/{name}/specs/{cap}/spec.md" in sources
            for name in changes
        ):
            if _source_file(repo, master).exists():
                read(master)
    return sources, _frozen_delta(sources, change, parent)


def _frozen_delta(sources: dict, change: str, parent: dict | None) -> list[dict]:
    """Parse only the confirmed snapshot. Never re-open files in the writer transaction."""
    changes = _changes(parent) if parent else []
    prefix = f"openspec/changes/{change}/specs/"
    caps = sorted(
        rel[len(prefix) : -len("/spec.md")]
        for rel in sources
        if rel.startswith(prefix) and rel.endswith("/spec.md")
    )
    scenarios = []
    for cap in caps:
        if not _NAME.fullmatch(cap):
            raise ValueError("contract_invalid_capability")
        delta = sources[f"{prefix}{cap}/spec.md"]
        master = f"openspec/specs/{cap}/spec.md"
        history = tuple(
            sources[rel]
            for name in changes
            if (rel := f"openspec/changes/{name}/specs/{cap}/spec.md") in sources
        )
        if history and parent["sources"].get(master) != sources.get(master):
            raise ValueError("contract_frozen_master_changed")
        scenarios.extend(
            _scenarios(
                cap, delta, sources.get(master), history=history, continued=bool(parent)
            )
        )
    if not scenarios:
        raise ValueError("contract_missing_scenarios")
    seen = set()
    for row in scenarios:
        if row["id"] in seen:
            raise ValueError(f"contract_duplicate_scenario:{row['id']}")
        seen.add(row["id"])
    return scenarios


def _compose(
    predecessor: dict, change: str, delta: list[dict]
) -> tuple[list[dict], dict]:
    """Replace complete requirements, retaining every other obligation in order."""
    parent = predecessor["contract"]
    before = {r["id"]: r for r in parent["scenarios"]}
    existing = {key.rsplit("/", 1)[0] for key in before}
    if any(
        r["operation"] == "ADDED" and r["id"].rsplit("/", 1)[0] in existing
        for r in delta
    ):
        raise ValueError("contract_duplicate_requirement")
    prior_origins = parent.get("series", {}).get("origins", {})
    touched = {row["id"].rsplit("/", 1)[0] for row in delta}
    scenarios = [
        dict(row) for key, row in before.items() if key.rsplit("/", 1)[0] not in touched
    ]
    origins = {r["id"]: prior_origins.get(r["id"], parent["change"]) for r in scenarios}
    for row in delta:
        key = row["id"]
        if key in before and row["operation"] in ("RENAMED", "REMOVED"):
            raise ValueError(f"contract_migration_id_collision:{key}")
        origins[key] = change
    scenarios.extend(delta)
    fields = ("requirement", "scenario", "text")
    changed = {
        r["id"]
        for r in delta
        if r["id"] in before
        and any(r[field] != before[r["id"]][field] for field in fields)
    }
    retired = before.keys() - origins.keys()
    reasons = predict_impact(scenarios, delta)
    return scenarios, {
        "parent_goal": predecessor["goal_id"],
        "parent_revision": predecessor["revision"],
        "parent_digest": parent["contract_digest"],
        "changes": [*_changes(parent), change],
        "origins": origins,
        "added": sorted(origins.keys() - before.keys()),
        "changed": sorted(changed),
        "retired": sorted(retired),
        "previous": {
            key: {
                "origin": prior_origins.get(key, parent["change"]),
                **{field: before[key][field] for field in fields},
            }
            for key in sorted(changed | retired)
        },
        "requires_acceptance": bool(changed or retired)
        or any(r["operation"] != "ADDED" for r in delta),
        "predicted": sorted(reasons),
        "unassessed": sorted(origins.keys() - reasons.keys()),
        "reasons": reasons,
    }


def _exclusions(sources, change, parent):
    proposal = sources.get(f"openspec/changes/{change}/proposal.md", "")
    exclusions = re.search(
        r"^##[ \t]+(?:Non[- ]Goals|非目标)\s*$(.*?)(?=^##\s|\Z)",
        proposal,
        re.M | re.S | re.I,
    )
    exclusions_text = exclusions[1].strip() if exclusions else ""
    if parent is not None:
        exclusions_text = "\n\n".join(
            part for part in (parent["exclusions"], exclusions_text) if part
        )
    return exclusions_text


def validate_composition(predecessor: dict, contract: dict) -> None:
    """Re-derive the child from its frozen inputs even for direct Python callers."""
    parent = predecessor["contract"]
    sources = contract["sources"]
    change = contract["change"]
    if (
        not _NAME.fullmatch(change)
        or change == "archive"
        or change.casefold() in {name.casefold() for name in _changes(parent)}
    ):
        raise ValueError("contract_invalid_change_id")
    if any(sources.get(rel) != body for rel, body in parent["sources"].items()):
        raise ValueError("contract_parent_sources_changed")
    rows, series = _compose(predecessor, change, _frozen_delta(sources, change, parent))
    if (
        contract["scenarios"] != rows
        or contract["scenario_ids"] != [row["id"] for row in rows]
        or contract["series"] != series
        or contract["exclusions"] != _exclusions(sources, change, parent)
    ):
        raise ValueError("contract_composition_mismatch")
    criteria = [
        "oracle_cmd",
        "oracle_version",
        "protected_paths",
        "protected_hashes",
        "holdout_hashes",
        "holdout_enabled",
        "metric_direction",
        "target_metric",
        "verifier_review_mode",
    ]
    if "coverage_mode" in parent or "coverage_mode" in contract:
        criteria.append("coverage_mode")
    if "required_recipe_ids" in parent or "required_recipe_ids" in contract:
        criteria.append("required_recipe_ids")
    if "stage_required_recipe_ids" in parent or "stage_required_recipe_ids" in contract:
        criteria.append("stage_required_recipe_ids")
    if digest({key: contract.get(key) for key in criteria}) != parent["oracle_digest"]:
        raise ValueError("contract_oracle_drift")


def validate_contract(contract: dict) -> None:
    """Check the authority snapshot even after crash recovery."""
    if (
        not isinstance(contract, dict)
        or not contract.get("sources")
        or not contract.get("scenario_ids")
    ):
        raise ValueError("contract_snapshot_missing")
    payload = {k: v for k, v in contract.items() if k != "contract_digest"}
    if digest(payload) != contract.get("contract_digest"):
        raise ValueError("contract_snapshot_corrupt")


def _public_files(contract: dict) -> dict[str, str]:
    validate_contract(contract)
    manifest = {
        k: contract[k]
        for k in (
            "change",
            "base_sha",
            "contract_digest",
            "scenarios",
            "write_scopes",
            "metric_direction",
            "target_metric",
            "exclusions",
        )
    }
    if "series" in contract:
        # Workers need the source index, never the prediction or historical verdicts.
        manifest["series"] = {
            key: contract["series"][key] for key in ("changes", "origins")
        }
    return {
        ".gitignore": "*\n",
        "manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2),
        **contract["sources"],
    }


def expose_snapshot(contract: dict, worktree: Path) -> Path:
    """Materialize the authoritative public files without staging them in Git."""
    files = _public_files(contract)
    root = _source_file(Path(worktree).resolve(), SNAPSHOT_DIR)
    root.mkdir(exist_ok=True)
    for rel, content in files.items():
        path = _source_file(root, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if not path.is_file():
                raise ValueError(f"contract_snapshot_conflict:{rel}")
            if path.read_bytes() == content.encode():
                continue
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(content.encode())
            os.fchmod(tmp.fileno(), 0o444)
        os.replace(tmp.name, path)
    return root


def _exposed_snapshot_name(wt_root: Path) -> str:
    """Snapshot dir actually present: the new name, or the legacy one exposed by Kapi <= 1.0.0."""
    new = wt_root / SNAPSHOT_DIR
    old = wt_root / _legacy.LEGACY_SPEC_SNAPSHOT_DIR
    new_present = new.exists() or new.is_symlink()
    old_present = old.exists() or old.is_symlink()
    if new_present and old_present:
        raise ValueError("contract_snapshot_tampered:ambiguous_snapshot_dirs")
    return _legacy.LEGACY_SPEC_SNAPSHOT_DIR if old_present else SNAPSHOT_DIR


def remove_snapshot(contract: dict, worktree: Path) -> None:
    """Only remove the files Kapi itself created. Reject unrelated content."""
    files = _public_files(contract)
    wt_root = Path(worktree).resolve()
    root = _source_file(wt_root, _exposed_snapshot_name(wt_root))
    if not root.exists():
        return
    for item in sorted(root.rglob("*"), reverse=True):
        rel = item.relative_to(root).as_posix()
        if item.is_symlink():
            raise ValueError(f"contract_snapshot_conflict:{rel}")
        if item.is_dir():
            item.rmdir()
        elif rel in files and item.read_bytes() == files[rel].encode():
            item.unlink()
        else:
            raise ValueError(f"contract_snapshot_conflict:{rel}")
    root.rmdir()


class SnapshotCleanupError(OSError):
    """Raised when `.kapi-spec` content verified intact, but post-check filesystem unlink/rmdir failed."""


def verify_and_remove_exposed_snapshot(contract: dict, worktree: Path) -> None:
    """Verify every exposed snapshot file remains intact (no deletion, edit, extra file, or symlink), then remove."""
    files = _public_files(contract)
    wt_root = Path(worktree).resolve()
    raw_root = wt_root / _exposed_snapshot_name(wt_root)
    if raw_root.is_symlink() or not raw_root.exists() or not raw_root.is_dir():
        raise ValueError("contract_snapshot_tampered:root_missing_or_symlink")
    expected_dirs: set[str] = set()
    for rel, expected_text in files.items():
        cur = raw_root
        parts = Path(rel).parts
        for idx, part in enumerate(parts):
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"contract_snapshot_tampered:{rel}")
            if idx + 1 < len(parts):
                expected_dirs.add(Path(*parts[: idx + 1]).as_posix())
        if not cur.is_file() or cur.read_bytes() != expected_text.encode("utf-8"):
            raise ValueError(f"contract_snapshot_tampered:{rel}")
    all_items = sorted(raw_root.rglob("*"), reverse=True)
    for item in all_items:
        rel = item.relative_to(raw_root).as_posix()
        if item.is_symlink():
            raise ValueError(f"contract_snapshot_tampered:{rel}")
        if item.is_dir():
            if rel not in expected_dirs:
                raise ValueError(f"contract_snapshot_tampered:{rel}")
        elif rel not in files:
            raise ValueError(f"contract_snapshot_tampered:{rel}")
    # Inventory and contents verified 100% intact; any subsequent unlink/rmdir error is an infrastructure cleanup fault.
    for item in all_items:
        rel = item.relative_to(raw_root).as_posix()
        try:
            if item.is_dir():
                item.rmdir()
            else:
                item.unlink()
        except OSError as exc:
            raise SnapshotCleanupError(f"contract_snapshot_cleanup_failed:{rel}") from exc
    try:
        raw_root.rmdir()
    except OSError as exc:
        raise SnapshotCleanupError("contract_snapshot_cleanup_failed:root_not_empty") from exc


def assert_external_kapi_install(repo_root: str | Path) -> None:
    """Zero-Trust self-iteration guard: live Kapi package must be installed strictly outside repo_root."""
    repo = Path(repo_root).resolve()
    running_kapi_file = Path(__file__).resolve()
    if running_kapi_file.is_relative_to(repo):
        raise ValueError("contract_self_edit_requires_external_kapi_install")


def compile_contract(
    repo_root: str | Path,
    change: str,
    *,
    base_branch: str = "main",
    oracle_cmd: str,
    protected_paths: list[str] | None = None,
    holdout_dir: str | Path | None = None,
    metric_direction: str = "higher",
    target_metric: float | None = None,
    verifier_review_mode: str = "off",
    write_scopes: list[str] | None = None,
    expect_digest: str | None = None,
    oracle_version: str = "1",
    coverage_mode: str = "strict_v2",
    policy: dict | None = None,
    predecessor: dict | None = None,
    allow_kapi_source_edits: bool = False,
) -> dict[str, Any]:
    """Preview or confirm a snapshot, resolving the base ref only once per call."""
    from . import oracle

    if (
        not isinstance(change, str)
        or not _NAME.fullmatch(change)
        or change == "archive"
    ):
        raise ValueError("contract_invalid_change_id")
    if coverage_mode not in ("strict_v2", "command_gate"):
        raise ValueError("contract_invalid_coverage_mode")
    if not protected_paths or not oracle_cmd.strip():
        raise ValueError("contract_requires_protected_oracle")
    if metric_direction not in ("higher", "lower") or (
        target_metric is not None
        and (isinstance(target_metric, bool) or not math.isfinite(target_metric))
    ):
        raise ValueError("contract_invalid_metric")
    if scan_secrets(oracle_cmd) or scan_secrets(json.dumps(policy)):
        raise ValueError("contract_sensitive_configuration")
    repo = Path(repo_root).resolve()
    if allow_kapi_source_edits:
        assert_external_kapi_install(repo)
    sha = resolve_base(repo, base_branch)
    parent = None
    if predecessor is not None:
        parent = predecessor.get("contract")
        validate_contract(parent)
        if predecessor["repo_root"] != str(repo):
            raise ValueError("contract_repository_mismatch")
        if sha != predecessor["working_sha"]:
            raise ValueError("contract_base_mismatch")
        require_descendant(repo, parent["base_sha"], sha)
        write_scopes = validate_scopes(parent, write_scopes)
        if target_metric == parent["target_metric"]:
            # SQLite REAL normalizes 30 to 30.0. Preserve the confirmed JSON number.
            target_metric = parent["target_metric"]
    sources, scenarios = _read_spec(repo, change, parent)
    exclusions_text = _exclusions(sources, change, parent)
    if predecessor is not None:
        scenarios, series = _compose(predecessor, change, scenarios)
    holdout = Path(holdout_dir).resolve() if holdout_dir else None
    if holdout and (repo.is_relative_to(holdout) or holdout.is_relative_to(repo)):
        raise ValueError("contract_holdout_must_be_external")
    protected = sorted({_relative(p) for p in protected_paths})
    if "." in protected:
        raise ValueError("contract_protect_specific_files")
    with tempfile.TemporaryDirectory(prefix="kapi-preview-") as tmp:
        # An independent checkout never stages or resets the user's changes.
        clean = Path(tmp).resolve() / "repo"
        _git(
            repo,
            "clone",
            "--quiet",
            "--shared",
            "--no-checkout",
            "--",
            str(repo),
            str(clean),
        )
        _git(clean, "checkout", "--quiet", "--detach", sha)
        if any((clean / d).exists() or (clean / d).is_symlink() for d in _legacy.spec_snapshot_dirs()):
            raise ValueError("contract_reserved_snapshot_path")
        required_recipe_ids: list[str] | None = None
        stage_required_recipe_ids: list[str] | None = None
        if coverage_mode == "command_gate":
            from . import oracle_adapter, verify_recipes

            expanded_protected = set(protected)
            adapter_args = oracle_adapter.parse_adapter_command_args(oracle_cmd)
            if adapter_args is not None:
                cfg = oracle_adapter.resolve_config_for_adapter(
                    clean,
                    verify_config_rel=adapter_args.verify_config,
                    test_cmd=adapter_args.test_cmd,
                    checks_json=adapter_args.checks_json,
                    requires_bin=adapter_args.requires_bin,
                    use_shell=adapter_args.shell,
                    auto_deps=adapter_args.auto_deps,
                )
                expanded_protected.update(cfg.protected_paths)
                required_recipe_ids = cfg.required_recipe_ids("final")
                stage_ids = cfg.required_recipe_ids("stage")
                if stage_ids != required_recipe_ids:
                    stage_required_recipe_ids = stage_ids
            else:
                for rel in list(protected):
                    if rel.endswith("verify.toml"):
                        cfg = verify_recipes.load_verify_config(clean, rel)
                        expanded_protected.update(cfg.protected_paths)
                        required_recipe_ids = cfg.required_recipe_ids("final")
                        stage_ids = cfg.required_recipe_ids("stage")
                        if stage_ids != required_recipe_ids:
                            stage_required_recipe_ids = stage_ids
            if not required_recipe_ids:
                raise ValueError("contract_command_gate_requires_recipe_ids")
            if stage_required_recipe_ids is not None and not stage_required_recipe_ids:
                raise ValueError("contract_command_gate_missing_stage_recipe_ids")
            protected = sorted(expanded_protected)
        from . import review_policy as _review_policy

        review_focus_meta = _review_policy.load_base_review_focus(clean, sha)
        if review_focus_meta.get("present") and _review_policy.REVIEW_FOCUS_REL not in protected:
            protected = sorted(set(protected) | {_review_policy.REVIEW_FOCUS_REL})
        for rel in protected:
            _source_file(clean, rel)
        hashes = oracle.snapshot_protected_hashes(clean, protected)
        if not hashes or oracle.verify_protected_hashes(
            clean, hashes, protected_paths=protected
        ):
            raise ValueError("contract_invalid_protected_files")
        _check_entrypoint(oracle_cmd, clean, hashes)
        holdout_hashes = oracle.snapshot_holdout_hashes(holdout) if holdout else {}
        criteria = {
            "oracle_cmd": oracle_cmd,
            "oracle_version": oracle_version,
            "protected_paths": protected,
            "protected_hashes": hashes,
            "holdout_hashes": holdout_hashes,
            "holdout_enabled": bool(holdout),
            "metric_direction": metric_direction,
            "target_metric": target_metric,
            "verifier_review_mode": verifier_review_mode,
        }
        if coverage_mode != "strict_v2":
            criteria["coverage_mode"] = coverage_mode
        if required_recipe_ids is not None:
            criteria["required_recipe_ids"] = required_recipe_ids
        if stage_required_recipe_ids is not None:
            criteria["stage_required_recipe_ids"] = stage_required_recipe_ids
        changed = []
        for name, text in sources.items():
            base_file = _source_file(clean, name)
            if not base_file.is_file() or base_file.read_bytes() != text.encode():
                changed.append(name)
        contract = {
            **criteria,
            "oracle_digest": digest(criteria),
            "change": change,
            "base_sha": sha,
            "scenarios": scenarios,
            "scenario_ids": [row["id"] for row in scenarios],
            "sources": sources,
            "uncommitted": sorted(changed),
            "exclusions": exclusions_text,
            "write_scopes": sorted({format_canonical_scope(s) for s in write_scopes or []}),
            "policy_version": 2,
            "policy": policy or {},
        }
        if allow_kapi_source_edits:
            contract["allow_kapi_source_edits"] = True
        if review_focus_meta.get("present"):
            contract["review_focus"] = {
                "path": _review_policy.REVIEW_FOCUS_REL,
                "policy_base_sha": sha,
                "sha256": review_focus_meta.get("sha256"),
            }
        if predecessor is not None:
            if contract["oracle_digest"] != parent["oracle_digest"] or (
                str(holdout or "") != (predecessor.get("holdout_dir") or "")
            ):
                raise ValueError("contract_oracle_drift")
            contract["series"] = series
        validate_scopes(contract)
        contract["contract_digest"] = digest(contract)
        if expect_digest is not None and expect_digest != contract["contract_digest"]:
            raise ValueError("contract_preview_changed")
        if coverage_mode == "strict_v2":
            oracle.describe_contract(clean, contract, holdout)
        return contract
