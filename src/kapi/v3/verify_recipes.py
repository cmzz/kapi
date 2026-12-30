"""Declarative `.kapi/verify.toml` verification recipes for Kapi v1.1.

Provides a zero-trust, shell-free-by-default declarative recipe runner:
1. Parses `.kapi/verify.toml` (or `[cross_repo]` sections from `.kapi/workspace.toml`).
2. Defaults strictly to ``argv`` list execution with ``shell=False``; optional
   ``shell_cmd`` is permitted ONLY when declared in a SHA-256 protected config file.
3. Automatically collects ``protected_paths`` covering the recipe config file,
   explicit ``protect_paths``, and any repo-internal scripts referenced by commands,
   failing closed on symlinks in any path component.
4. Requires at least one ``required = true`` check so all-optional configs can
   never vacuously pass.
5. Enforces Fail-Closed preflight checks (``requires_bin`` on top-level, preflight
   checks, and regular checks, plus bare ``argv[0]`` binaries and ``preflight_argv``):
   missing required executables return ``infra_blocked=True`` at both preflight and runtime.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from .. import _legacy
from .registry import scan_secrets

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_SCRIPT_SUFFIXES = frozenset({".py", ".sh", ".bash", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl"})
_CONFIG_SUFFIXES = frozenset({".toml", ".ini", ".cfg", ".json", ".yaml", ".yml"})
# Must stay strictly under oracle._MAX_ARTIFACT (64 * 1024 bytes) including truncation suffix.
_MAX_EVIDENCE_BYTES = 60 * 1024


class VerifyRecipeError(ValueError):
    """Raised when `.kapi/verify.toml` is malformed, unsafe, or escapes the repo."""


_VALID_TIERS = frozenset({"stage", "final", "both"})
_VALID_SCOPES = frozenset({"stage", "final", "baseline"})


@dataclass(frozen=True)
class VerifyCheck:
    name: str
    argv: tuple[str, ...] | None = None
    shell_cmd: str | None = None
    cwd: str = "."
    timeout_sec: int = 300
    required: bool = True
    requires_bin: tuple[str, ...] = ()
    preflight_argv: tuple[str, ...] | None = None
    protect_paths: tuple[str, ...] = ()
    tier: str = "both"  # "stage" | "final" | "both"
    origin: str = "primary"  # "primary" | "ratchet" | "supplemental"

    def applies_to_scope(self, scope: str | None) -> bool:
        if scope == "stage":
            return self.tier in ("stage", "both")
        return True

    def to_dict(self) -> dict[str, Any]:
        out = {
            "name": self.name,
            "argv": list(self.argv) if self.argv is not None else None,
            "shell_cmd": self.shell_cmd,
            "cwd": self.cwd,
            "timeout_sec": self.timeout_sec,
            "required": self.required,
            "requires_bin": list(self.requires_bin),
            "preflight_argv": list(self.preflight_argv) if self.preflight_argv is not None else None,
            "protect_paths": list(self.protect_paths),
        }
        if self.tier != "both":
            out["tier"] = self.tier
        if self.origin != "primary":
            out["origin"] = self.origin
        return out


@dataclass(frozen=True)
class DepsConfig:
    """Zero-trust isolated CoW dependency cache config (never symlinks writable host deps)."""

    mode: str = "none"  # "none" | "cow_cache" | "cow_only"
    paths: tuple[str, ...] = ()
    lockfiles: tuple[str, ...] = ()
    install_argv: tuple[str, ...] | None = None
    timeout_sec: int = 300
    workspaces: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "mode": self.mode,
            "paths": list(self.paths),
            "lockfiles": list(self.lockfiles),
            "install_argv": list(self.install_argv) if self.install_argv is not None else None,
            "timeout_sec": self.timeout_sec,
        }
        if self.workspaces:
            out["workspaces"] = list(self.workspaces)
        return out


@dataclass(frozen=True)
class VerifyConfig:
    version: int
    source_path: str | None
    checks: tuple[VerifyCheck, ...]
    preflight_requires_bin: tuple[str, ...] = ()
    preflight_checks: tuple[VerifyCheck, ...] = ()
    prepare_checks: tuple[VerifyCheck, ...] = ()
    protected_paths: tuple[str, ...] = ()
    detected_stack: str | None = None
    deps: DepsConfig | None = None
    replace_baseline: bool = False
    allow_uncovered_changed_tests: bool = False
    scanners: tuple[dict[str, Any], ...] = ()
    baseline_preserved: bool = False

    def required_recipe_ids(self, scope: str | None = None) -> list[str]:
        return sorted(f"recipe:{c.name}" for c in self.checks if c.required and c.applies_to_scope(scope))

    def to_dict(self) -> dict[str, Any]:
        out = {
            "version": self.version,
            "source_path": self.source_path,
            "detected_stack": self.detected_stack,
            "preflight_requires_bin": list(self.preflight_requires_bin),
            "preflight_checks": [c.to_dict() for c in self.preflight_checks],
            "checks": [c.to_dict() for c in self.checks],
            "protected_paths": list(self.protected_paths),
        }
        if self.prepare_checks:
            out["prepare"] = [c.to_dict() for c in self.prepare_checks]
        if self.deps is not None:
            out["deps"] = self.deps.to_dict()
        if self.replace_baseline:
            out["replace_baseline"] = True
        if self.allow_uncovered_changed_tests:
            out["allow_uncovered_changed_tests"] = True
        if self.scanners:
            out["scanners"] = [dict(s) for s in self.scanners]
        if self.baseline_preserved:
            out["baseline_preserved"] = True
        return out


def _clean_rel_path(raw: str, *, allow_dot: bool = False) -> str:
    if not isinstance(raw, str) or not raw.strip() or "\\" in raw or "\0" in raw:
        raise VerifyRecipeError(f"verify_invalid_path:{raw!r}")
    p = Path(raw)
    if p.is_absolute() or ".." in p.parts or any(part.casefold() == ".git" for part in p.parts):
        raise VerifyRecipeError(f"verify_path_escapes_root:{raw}")
    norm = p.as_posix()
    if norm == "." and not allow_dot:
        raise VerifyRecipeError("verify_protect_dot_forbidden")
    return norm


def _resolve_inside(root: Path, rel: str, *, allow_dot: bool = False) -> Path:
    norm = _clean_rel_path(rel, allow_dot=allow_dot)
    root_res = root.resolve()
    raw_target = root_res if norm == "." else root_res / norm
    if norm != ".":
        cur = root_res
        for part in Path(norm).parts:
            cur = cur / part
            if cur.is_symlink():
                raise VerifyRecipeError(f"verify_symlink_forbidden:{norm}")
    resolved = raw_target.resolve()
    try:
        resolved.relative_to(root_res)
    except ValueError as exc:
        raise VerifyRecipeError(f"verify_path_escapes_root:{norm}") from exc
    return resolved


def _validate_argv(raw: Any, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw or any(not isinstance(x, str) or not x for x in raw):
        raise VerifyRecipeError(f"verify_invalid_argv:{label}")
    joined = " ".join(raw)
    if scan_secrets(joined):
        raise VerifyRecipeError(f"verify_sensitive_config:{label}")
    return tuple(raw)


def _validate_str_list(raw: Any, label: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or any(not isinstance(x, str) or not x.strip() for x in raw):
        raise VerifyRecipeError(f"verify_invalid_list:{label}")
    return tuple(x.strip() for x in raw)


_CHECKER_TOOLS: frozenset[str] = frozenset({
    "ruff", "mypy", "flake8", "pylint", "pyright", "black", "isort", "bandit",
    "eslint", "biome", "prettier", "tsc", "pytest", "vitest", "jest", "mocha",
    "unittest",
})
_CHECKER_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "go": frozenset({"test", "vet"}),
    "cargo": frozenset({"test", "check", "clippy"}),
}
_SHELL_BINS: frozenset[str] = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_WRAPPER_TOOLS: frozenset[str] = frozenset({
    "uv", "poetry", "pdm", "pipenv", "npx", "pnpx", "pnpm", "npm", "yarn", "bunx", "bun", "env", "time", "timeout",
})
_CONFIG_FLAGS: frozenset[str] = frozenset({
    "-c", "--config", "--config-file", "--pyproject", "--settings", "--project",
    "--rcfile", "--tsconfig", "--ini", "-o",
})
_CONFIG_FILENAMES: frozenset[str] = frozenset({
    "pyproject.toml", "pytest.ini", "setup.cfg", "ruff.toml", ".ruff.toml",
    "mypy.ini", ".mypy.ini", "tsconfig.json", "package.json", "go.mod", "Cargo.toml",
})


def has_unquoted_shell_ops(cmd: str) -> bool:
    """Return True iff `cmd` contains unquoted shell control/redirection/substitution operators."""
    in_single = False
    in_double = False
    escaped = False
    n = len(cmd)
    i = 0
    while i < n:
        ch = cmd[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = not in_double
            i += 1
            continue
        if in_double:
            if ch == "`" or (ch == "$" and i + 1 < n and cmd[i + 1] == "("):
                return True
            i += 1
            continue
        # Outside all quotes:
        if ch in (";", "|", "&", ">", "<", "`"):
            return True
        if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
            return True
        i += 1
    return False


def _has_unquoted_pipe(cmd: str) -> bool:
    """Return True iff `cmd` contains an unquoted single pipe `|` (not `||`), even next to `(`/`)`."""
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single and not in_double and ch == "|":
            if i + 1 < n and cmd[i + 1] == "|":
                i += 2
                continue
            return True
        i += 1
    return False


def tokenize_shell_for_discovery(cmd: str) -> list[str]:
    """Tokenize a shell command preserving unquoted operators and newlines as separate tokens."""
    out: list[str] = []
    # Split unquoted newlines cleanly by letting shlex treat \n as punctuation rather than whitespace.
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    for tok in lexer:
        out.append(tok)
    return out


def _subcommand_is_builtin_checker(sub_tokens: list[str], root_res: Path, base_dir: Path) -> bool:
    """Return True iff sub_tokens invokes a known non-repo checker/test-runner (never a repo-local script)."""
    i = 0
    n = len(sub_tokens)
    while i < n:
        tok = sub_tokens[i]
        if "=" in tok and not tok.startswith("-"):
            i += 1
            continue
        base = Path(tok).name.lower()
        # Repo-local executable wrappers (e.g. `./scripts/pytest`, `bin/ruff`) must ALWAYS be pinned!
        if "/" in tok or "\\" in tok or (base_dir / tok).exists() or (root_res / tok).exists():
            return False
        if base in _WRAPPER_TOOLS:
            i += 1
            while i < n:
                nxt = sub_tokens[i]
                if nxt in ("run", "exec", "x"):
                    i += 1
                    continue
                if nxt.startswith("-"):
                    i += 1
                    if nxt in ("--extra", "--group", "--with", "--python", "--directory", "-C", "--cwd", "-p") and i < n:
                        i += 1
                    continue
                break
            continue
        if base.startswith("python") and i + 2 < n and sub_tokens[i + 1] == "-m":
            mod = Path(sub_tokens[i + 2]).name.lower()
            return mod in _CHECKER_TOOLS
        if base in _CHECKER_SUBCOMMANDS:
            subcmd = sub_tokens[i + 1].lower() if i + 1 < n else ""
            return subcmd in _CHECKER_SUBCOMMANDS[base]
        return base in _CHECKER_TOOLS
    return False


def _is_shell_c_flag(tok: str) -> bool:
    return bool(re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", tok))


def _split_shell_subcommands(tokens: list[str]) -> list[list[str]]:
    """Split a token stream into sub-commands at shell control operators (`&&`, `||`, `;`, `|`, `\\n`).

    Preserves `-c <script>` (and combined flags like `-ec`, `-ce`, `-lc`) payloads intact for
    `sh`/`bash`/`zsh` so recursive `tokenize_shell_for_discovery` parses nested commands accurately.
    """
    groups: list[list[str]] = []
    cur: list[str] = []
    for raw_tok in tokens:
        if not raw_tok:
            continue
        if cur and _is_shell_c_flag(cur[-1]):
            # Strip leading KEY=VAL env prefixes when checking if this subcommand invokes a shell (`FOO=1 sh -c ...`)
            _cmd_idx = 0
            while _cmd_idx < len(cur) - 1 and _ENV_ASSIGN_RE.match(cur[_cmd_idx]):
                _cmd_idx += 1
            if Path(cur[_cmd_idx]).name.lower() in _SHELL_BINS:
                cur.append(raw_tok)
                continue
        if raw_tok in ("&&", "||", ";", "|", "(", ")", "\n"):
            if cur:
                groups.append(cur)
                cur = []
            continue
        pieces = re.split(r"(&&|\|\||[;|()\n])", raw_tok)
        for piece in pieces:
            p = piece.strip()
            if not p:
                continue
            if p in ("&&", "||", ";", "|", "(", ")"):
                if cur:
                    groups.append(cur)
                    cur = []
            else:
                cur.append(p)
    if cur:
        groups.append(cur)
    return groups


def discover_referenced_scripts(tokens: list[str], root: Path, cwd_rel: str = ".", *, _depth: int = 0) -> set[str]:
    """Identify repo-internal scripts & config files invoked by a check command so they get SHA-256 pinned.

    For known non-repo linters/typecheckers/test-runners (`ruff`, `mypy`, `pytest`, `go test`, `cargo test`, etc.),
    pins only explicit config files (e.g. `-c pytest.toml`, `--config=ruff.toml`) and NEVER auto-locks target
    source or test files passed as positional arguments. For script interpreters (`python scripts/x.py`,
    `bash scripts/verify`, `go run scripts/verify.go`, `./scripts/pytest`, `sh -c "..."`), pins every referenced
    repo-internal script/file recursively.

    Fail-closed on symlinks in any pinned path component (never swallows VerifyRecipeError).
    """
    if _depth > 3:
        return set()
    root_res = root.resolve()
    base_dir = _resolve_inside(root_res, cwd_rel, allow_dot=True)
    found: set[str] = set()

    def _pin_candidate(tok: str) -> None:
        if not tok or tok.startswith("-") or "=" in tok or len(tok) > 255:
            return
        p = Path(tok)
        if p.is_absolute():
            try:
                p_res = p.resolve()
            except OSError:
                return
            if p_res.is_relative_to(root_res):
                rel_in_root = p_res.relative_to(root_res).as_posix()
                if rel_in_root not in (".", ""):
                    resolved = _resolve_inside(root_res, rel_in_root, allow_dot=False)
                    if resolved.is_file():
                        found.add(resolved.relative_to(root_res).as_posix())
            return
        if ".." in p.parts:
            cand_raw = base_dir / p
            if cand_raw.exists() or cand_raw.is_symlink():
                raise VerifyRecipeError(f"verify_script_escapes_root:{tok}")
            return
        raw_rel = p.as_posix() if cwd_rel == "." else (Path(cwd_rel) / p).as_posix()
        if raw_rel in (".", ""):
            return
        cand = root_res / raw_rel
        if not cand.exists() and not cand.is_symlink():
            return
        resolved = _resolve_inside(root_res, raw_rel, allow_dot=False)
        if not resolved.is_file():
            return
        found.add(resolved.relative_to(root_res).as_posix())

    for sub in _split_shell_subcommands(tokens):
        if not sub:
            continue
        _env_idx = 0
        while _env_idx < len(sub) - 1 and _ENV_ASSIGN_RE.match(sub[_env_idx]):
            _env_idx += 1
        eff_sub = sub[_env_idx:]
        if not eff_sub:
            continue
        first_bin = Path(eff_sub[0]).name.lower()
        c_idx = next((i for i, t in enumerate(eff_sub[1:], start=1) if _is_shell_c_flag(t)), None)
        if first_bin in _SHELL_BINS and c_idx is not None:
            if c_idx + 1 < len(eff_sub):
                nested_cmd = eff_sub[c_idx + 1]
                try:
                    nested_toks = tokenize_shell_for_discovery(nested_cmd)
                except ValueError:
                    nested_toks = nested_cmd.split()
                found.update(discover_referenced_scripts(nested_toks, root_res, cwd_rel, _depth=_depth + 1))
                # Also pin any trailing positional arguments passed to `sh -c '...' _ scripts/check.py`!
                for trailing in eff_sub[c_idx + 2 :]:
                    _pin_candidate(trailing)
                continue
        is_checker = _subcommand_is_builtin_checker(eff_sub, root_res, base_dir)
        expect_cfg_next = False
        for tok in eff_sub:
            if expect_cfg_next:
                expect_cfg_next = False
                _pin_candidate(tok)
                continue
            if tok.startswith("-"):
                if "=" in tok:
                    flag, rhs = tok.split("=", 1)
                    if rhs and (not is_checker or flag in _CONFIG_FLAGS or "config" in flag.lower()):
                        _pin_candidate(rhs)
                elif tok in _CONFIG_FLAGS:
                    expect_cfg_next = True
                continue
            if not is_checker:
                _pin_candidate(tok)
            else:
                name_low = Path(tok).name.lower()
                if (
                    name_low in _CONFIG_FILENAMES
                    or name_low.endswith((".toml", ".ini", ".cfg"))
                    or ".config." in name_low
                ):
                    _pin_candidate(tok)
    return found


def _parse_check_table(
    raw: Any,
    *,
    allow_shell_cmd: bool,
    idx: int,
    prefix: str = "check",
) -> VerifyCheck:
    if not isinstance(raw, dict):
        raise VerifyRecipeError(f"verify_invalid_{prefix}_entry:{idx}")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise VerifyRecipeError(f"verify_missing_{prefix}_name:{idx}")
    name = name.strip()
    has_argv = "argv" in raw and raw["argv"] is not None
    has_shell = "shell_cmd" in raw and raw["shell_cmd"] is not None
    if has_argv == has_shell:
        raise VerifyRecipeError(f"verify_check_must_specify_exactly_one_of_argv_or_shell_cmd:{name}")
    argv: tuple[str, ...] | None = None
    shell_cmd: str | None = None
    if has_argv:
        argv = _validate_argv(raw["argv"], name)
    else:
        if not allow_shell_cmd:
            raise VerifyRecipeError(f"verify_shell_cmd_forbidden:{name}")
        sc = raw["shell_cmd"]
        if not isinstance(sc, str) or not sc.strip():
            raise VerifyRecipeError(f"verify_invalid_shell_cmd:{name}")
        if scan_secrets(sc):
            raise VerifyRecipeError(f"verify_sensitive_config:{name}")
        shell_cmd = sc.strip()

    cwd = _clean_rel_path(str(raw.get("cwd", ".")), allow_dot=True)
    timeout_raw = raw.get("timeout_sec", 300)
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, int) or timeout_raw < 1 or timeout_raw > 3600:
        raise VerifyRecipeError(f"verify_invalid_timeout:{name}")
    required = raw.get("required", True)
    if not isinstance(required, bool):
        raise VerifyRecipeError(f"verify_invalid_required:{name}")
    requires_bin = _validate_str_list(raw.get("requires_bin"), f"{name}.requires_bin")
    preflight_argv: tuple[str, ...] | None = None
    if raw.get("preflight_argv") is not None:
        preflight_argv = _validate_argv(raw["preflight_argv"], f"{name}.preflight_argv")
    protect_paths = tuple(_clean_rel_path(p) for p in _validate_str_list(raw.get("protect_paths"), f"{name}.protect_paths"))
    tier = str(raw.get("tier", "both")).strip().lower()
    if tier not in _VALID_TIERS:
        raise VerifyRecipeError(f"verify_invalid_tier:{name}:{tier!r}")

    origin = str(raw.get("origin") or ("ratchet" if name.startswith("ratchet-") else "primary")).strip().lower()
    if origin not in ("primary", "ratchet", "supplemental"):
        origin = "primary"

    return VerifyCheck(
        name=name,
        argv=argv,
        shell_cmd=shell_cmd,
        cwd=cwd,
        timeout_sec=timeout_raw,
        required=required,
        requires_bin=requires_bin,
        preflight_argv=preflight_argv,
        protect_paths=protect_paths,
        tier=tier,
        origin=origin,
    )


def parse_verify_data(
    data: dict[str, Any],
    *,
    root: Path,
    source_path: str | None,
    allow_shell_cmd: bool = True,
) -> VerifyConfig:
    """Parse already-loaded TOML/JSON data into a validated VerifyConfig."""
    version = data.get("version", 1)
    if type(version) is not int or version != 1:
        raise VerifyRecipeError(f"verify_unsupported_version:{version!r}")

    preflight_tbl = data.get("preflight") or {}
    if not isinstance(preflight_tbl, dict):
        raise VerifyRecipeError("verify_invalid_preflight_section")
    pf_bins = _validate_str_list(preflight_tbl.get("requires_bin"), "preflight.requires_bin")
    pf_raw = preflight_tbl.get("checks") or []
    if not isinstance(pf_raw, list):
        raise VerifyRecipeError("verify_invalid_preflight_checks")
    pf_checks = tuple(
        _parse_check_table(entry, allow_shell_cmd=False, idx=i, prefix="preflight")
        for i, entry in enumerate(pf_raw)
    )
    prep_raw = data.get("prepare") or []
    if not isinstance(prep_raw, list):
        raise VerifyRecipeError("verify_invalid_prepare_section")
    prep_checks = tuple(
        _parse_check_table(entry, allow_shell_cmd=False, idx=i, prefix="prepare")
        for i, entry in enumerate(prep_raw)
    )

    raw_checks = data.get("check") or data.get("checks") or []
    if not isinstance(raw_checks, list) or not raw_checks:
        raise VerifyRecipeError("verify_no_checks_defined")
    checks: list[VerifyCheck] = []
    seen_names: set[str] = set()
    for i, entry in enumerate(raw_checks):
        chk = _parse_check_table(entry, allow_shell_cmd=allow_shell_cmd, idx=i, prefix="check")
        if chk.name in seen_names:
            raise VerifyRecipeError(f"verify_duplicate_check_name:{chk.name}")
        seen_names.add(chk.name)
        checks.append(chk)

    if not any(c.required for c in checks):
        raise VerifyRecipeError("verify_requires_at_least_one_required_check")
    if any(c.tier != "both" for c in checks):
        if not any(c.required and c.applies_to_scope("stage") for c in checks):
            raise VerifyRecipeError("verify_tier_missing_required_stage_checks")
        if not any(c.required and c.applies_to_scope("final") for c in checks):
            raise VerifyRecipeError("verify_tier_missing_required_final_checks")

    protected: set[str] = set()
    if source_path:
        protected.add(_clean_rel_path(source_path))
    extra_top_protect = _validate_str_list(data.get("protect_paths"), "protect_paths")
    for p in extra_top_protect:
        protected.add(_clean_rel_path(p))

    for chk in (*pf_checks, *prep_checks, *checks):
        _resolve_inside(root, chk.cwd, allow_dot=True)
        for p in chk.protect_paths:
            _resolve_inside(root, p)
            protected.add(p)
        if chk.argv:
            protected.update(discover_referenced_scripts(list(chk.argv), root, chk.cwd))
        elif chk.shell_cmd:
            try:
                shell_tokens = tokenize_shell_for_discovery(chk.shell_cmd)
            except ValueError as exc:
                raise VerifyRecipeError(f"verify_unparseable_shell_cmd:{chk.name}") from exc
            protected.update(discover_referenced_scripts(shell_tokens, root, chk.cwd))
        if chk.preflight_argv:
            # Discover preflight scripts independently so main checker classification never hides them!
            protected.update(discover_referenced_scripts(list(chk.preflight_argv), root, chk.cwd))

    deps_cfg: DepsConfig | None = None
    raw_deps = data.get("deps")
    if isinstance(raw_deps, dict):
        d_mode = str(raw_deps.get("mode") or "none").strip().lower()
        if d_mode not in ("none", "cow_cache", "cow_only"):
            raise VerifyRecipeError(f"verify_invalid_deps_mode:{d_mode}")
        if d_mode != "none":
            d_paths = tuple(_clean_rel_path(p) for p in _validate_str_list(raw_deps.get("paths"), "deps.paths"))
            d_locks = tuple(_clean_rel_path(p) for p in _validate_str_list(raw_deps.get("lockfiles"), "deps.lockfiles"))
            if not d_paths or not d_locks:
                raise VerifyRecipeError("verify_deps_requires_paths_and_lockfiles")
            d_install = _validate_argv(raw_deps["install_argv"], "deps.install_argv") if raw_deps.get("install_argv") is not None else None
            d_to = int(raw_deps.get("timeout_sec") or 300)
            if d_to < 1 or d_to > 3600:
                raise VerifyRecipeError("verify_invalid_deps_timeout")
            d_ws = tuple(dict.fromkeys(_clean_rel_path(w) for w in _validate_str_list(raw_deps.get("workspaces"), "deps.workspaces")))
            deps_cfg = DepsConfig(
                mode=d_mode, paths=d_paths, lockfiles=d_locks, install_argv=d_install, timeout_sec=d_to, workspaces=d_ws
            )

    raw_replace = data.get("replace_baseline", False)
    if not isinstance(raw_replace, bool):
        raise VerifyRecipeError("verify_invalid_replace_baseline_bool")
    replace_baseline = raw_replace
    raw_allow_uncov = data.get("allow_uncovered_changed_tests", False)
    if not isinstance(raw_allow_uncov, bool):
        raise VerifyRecipeError("verify_invalid_allow_uncovered_changed_tests_bool")
    allow_uncovered = raw_allow_uncov
    raw_scanners = data.get("scanner") or data.get("scanners") or []
    if not isinstance(raw_scanners, list):
        raise VerifyRecipeError("verify_invalid_scanner_section")
    scanners_out: list[dict[str, Any]] = []
    for s_idx, s_raw in enumerate(raw_scanners):
        if not isinstance(s_raw, dict):
            raise VerifyRecipeError(f"verify_invalid_scanner_entry:{s_idx}")
        s_tool = str(s_raw.get("tool") or "").strip().lower()
        if not s_tool:
            raise VerifyRecipeError(f"verify_scanner_missing_tool:{s_idx}")
        s_entry: dict[str, Any] = {
            "tool": s_tool,
            "name": str(s_raw.get("name") or s_tool).strip(),
            "format": str(s_raw.get("format") or "").strip().lower(),
            "scope": str(s_raw.get("scope") or "diff").strip().lower(),
            "required": bool(s_raw.get("required", False)),
            "enabled": bool(s_raw.get("enabled", True)),
            "timeout_sec": int(s_raw.get("timeout_sec") or 60),
            "cwd": _clean_rel_path(str(s_raw.get("cwd", ".")), allow_dot=True),
        }
        _resolve_inside(root, s_entry["cwd"], allow_dot=True)
        if s_raw.get("argv") is not None:
            s_argv = list(_validate_argv(s_raw["argv"], f"scanner.{s_tool}.argv"))
            s_entry["argv"] = s_argv
            # Protect any repo-local scanner scripts so candidate PRs cannot tamper with scanners!
            protected.update(discover_referenced_scripts(s_argv, root, s_entry["cwd"]))
        if s_raw.get("sarif_path") is not None:
            s_entry["sarif_path"] = _clean_rel_path(str(s_raw["sarif_path"]))
            _resolve_inside(root, s_entry["sarif_path"])
        if s_raw.get("blocking_severities") is not None:
            s_entry["blocking_severities"] = list(
                _validate_str_list(s_raw["blocking_severities"], f"scanner.{s_tool}.blocking_severities")
            )
        if s_raw.get("config") is not None:
            s_entry["config"] = _clean_rel_path(str(s_raw["config"]))
            _resolve_inside(root, s_entry["config"])
            protected.add(s_entry["config"])
        scanners_out.append(s_entry)

    return VerifyConfig(
        version=version,
        source_path=source_path,
        checks=tuple(checks),
        preflight_requires_bin=pf_bins,
        preflight_checks=pf_checks,
        prepare_checks=prep_checks,
        protected_paths=tuple(sorted(protected)),
        deps=deps_cfg,
        replace_baseline=replace_baseline,
        allow_uncovered_changed_tests=allow_uncovered,
        scanners=tuple(scanners_out),
    )


def serialize_checks_spec(config: VerifyConfig) -> str:
    """Serialize a shell-free VerifyConfig check list for inline `--checks-json` oracle commands."""
    payload = {
        "version": 1,
        "preflight": {
            "requires_bin": list(config.preflight_requires_bin),
            "checks": [c.to_dict() for c in config.preflight_checks],
        },
        **({"prepare": [c.to_dict() for c in config.prepare_checks]} if config.prepare_checks else {}),
        "checks": [
            {
                "name": c.name,
                "argv": list(c.argv),
                "cwd": c.cwd,
                "timeout_sec": c.timeout_sec,
                "required": c.required,
                "requires_bin": list(c.requires_bin),
                "preflight_argv": list(c.preflight_argv) if c.preflight_argv else None,
                "protect_paths": list(c.protect_paths),
                **({"tier": c.tier} if c.tier != "both" else {}),
            }
            for c in config.checks
            if c.argv is not None
        ],
        **({"deps": config.deps.to_dict()} if config.deps is not None else {}),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def parse_checks_spec(raw_json: str, root: Path) -> VerifyConfig:
    """Parse an inline `--checks-json` payload (strictly shell_cmd=False)."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise VerifyRecipeError(f"verify_checks_json_invalid:{exc}") from exc
    if not isinstance(data, dict):
        raise VerifyRecipeError("verify_checks_json_must_be_object")
    return parse_verify_data(data, root=root, source_path=None, allow_shell_cmd=False)


def load_verify_config(repo_root: Path, config_rel: str = ".kapi/verify.toml") -> VerifyConfig:
    """Load and validate `.kapi/verify.toml` (or `.kapi/config.toml` `[verify]` section) from a repository root."""
    root = Path(repo_root).resolve()
    rel = _clean_rel_path(config_rel)
    target = _resolve_inside(root, rel)
    if not target.is_file():
        raise FileNotFoundError(f"verify_config_not_found:{rel}")
    raw_text = target.read_text(encoding="utf-8")
    if scan_secrets(raw_text):
        raise VerifyRecipeError(f"verify_sensitive_config:{rel}")
    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise VerifyRecipeError(f"verify_toml_invalid:{rel}:{exc}") from exc
    if "check" not in data and "checks" not in data and isinstance(data.get("verify"), dict):
        return _parse_kapi_config_verify_section(data["verify"], root=root, source_path=rel)
    return parse_verify_data(data, root=root, source_path=rel, allow_shell_cmd=True)


def _parse_kapi_config_verify_section(
    verify_tbl: dict[str, Any],
    *,
    root: Path,
    source_path: str,
) -> VerifyConfig:
    """Convert `.kapi/config.toml` `[verify]` commands (`typecheck`/`lint`/`test`/`build`) into VerifyConfig."""
    checks_data: list[dict[str, Any]] = []
    timeout_raw = verify_tbl.get("test_timeout_sec")
    timeout_sec = timeout_raw if (isinstance(timeout_raw, int) and not isinstance(timeout_raw, bool) and 1 <= timeout_raw <= 3600) else 300
    for key in ("typecheck", "lint", "test", "build"):
        if key not in verify_tbl or verify_tbl[key] is None:
            continue
        cmd = verify_tbl[key]
        if not isinstance(cmd, str) or not cmd.strip():
            raise VerifyRecipeError(f"verify_config_invalid_command:{source_path}:{key}")
        checks_data.append({
            "name": f"config-{key}",
            "shell_cmd": cmd.strip(),
            "timeout_sec": timeout_sec,
            "required": True,
        })
    if not checks_data:
        raise VerifyRecipeError(f"verify_config_no_verify_commands:{source_path}")
    cfg = parse_verify_data(
        {"version": 1, "check": checks_data},
        root=root,
        source_path=source_path,
        allow_shell_cmd=True,
    )
    return VerifyConfig(
        version=cfg.version,
        source_path=cfg.source_path,
        checks=cfg.checks,
        preflight_requires_bin=cfg.preflight_requires_bin,
        preflight_checks=cfg.preflight_checks,
        protected_paths=cfg.protected_paths,
        detected_stack="kapi-config",
    )


def is_ratchet_only_verify_config(cfg: VerifyConfig) -> bool:
    """Return True when a verify config holds ONLY promoted Ratchet checks without explicit baseline replacement."""
    if cfg.replace_baseline or not cfg.checks:
        return False
    return all(c.origin == "ratchet" or c.name.startswith("ratchet-") for c in cfg.checks)


def _detect_baseline_without_verify_toml(
    root: Path,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> VerifyConfig | None:
    """Detect repository baseline verification config from `.kapi/config.toml` or stack markers."""
    if (root / ".kapi" / "config.toml").is_file():
        try:
            return load_verify_config(root, ".kapi/config.toml")
        except VerifyRecipeError as exc:
            if not str(exc).startswith("verify_config_no_verify_commands:"):
                raise
    return _detect_stack_verify_config(root, which_fn=which_fn)


def compose_verify_configs(
    baseline: VerifyConfig,
    overlay: VerifyConfig,
) -> VerifyConfig:
    """Compose primary baseline checks with Ratchet-only `.kapi/verify.toml` checks (deduplicated)."""
    merged_checks: list[VerifyCheck] = []
    seen_names: set[str] = set()
    seen_cmds: set[tuple[str, str]] = set()

    def _cmd_key(c: VerifyCheck) -> tuple[str, str]:
        cmd = " ".join(c.argv) if c.argv is not None else (c.shell_cmd or "")
        return (c.cwd, " ".join(cmd.split()))

    for c in baseline.checks:
        ck = _cmd_key(c)
        if c.name not in seen_names and ck not in seen_cmds:
            merged_checks.append(c)
            seen_names.add(c.name)
            seen_cmds.add(ck)
    for c in overlay.checks:
        ck = _cmd_key(c)
        if ck in seen_cmds:
            continue
        name = c.name if c.name not in seen_names else f"overlay-{c.name}"
        merged_checks.append(
            VerifyCheck(
                name=name,
                argv=c.argv,
                shell_cmd=c.shell_cmd,
                cwd=c.cwd,
                timeout_sec=c.timeout_sec,
                required=c.required,
                requires_bin=c.requires_bin,
                preflight_argv=c.preflight_argv,
                protect_paths=c.protect_paths,
                tier=c.tier,
                origin=c.origin,
            )
        )
        seen_names.add(name)
        seen_cmds.add(ck)

    return VerifyConfig(
        version=overlay.version,
        source_path=overlay.source_path or baseline.source_path,
        checks=tuple(merged_checks),
        preflight_requires_bin=tuple(dict.fromkeys((*baseline.preflight_requires_bin, *overlay.preflight_requires_bin))),
        preflight_checks=tuple((*baseline.preflight_checks, *overlay.preflight_checks)),
        prepare_checks=tuple((*baseline.prepare_checks, *overlay.prepare_checks)),
        protected_paths=tuple(sorted(set((*baseline.protected_paths, *overlay.protected_paths)))),
        detected_stack=overlay.detected_stack or baseline.detected_stack,
        deps=overlay.deps or baseline.deps,
        replace_baseline=overlay.replace_baseline,
        allow_uncovered_changed_tests=overlay.allow_uncovered_changed_tests or baseline.allow_uncovered_changed_tests,
        scanners=tuple((*baseline.scanners, *overlay.scanners)),
        baseline_preserved=True,
    )


def detect_default_verify_config(
    repo_root: Path,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> VerifyConfig | None:
    """Zero-config verification stack detector that preserves primary baseline even after Ratchet promotions."""
    root = Path(repo_root).resolve()

    if (root / ".kapi" / "verify.toml").is_file():
        vt_cfg = load_verify_config(root, ".kapi/verify.toml")
        if is_ratchet_only_verify_config(vt_cfg):
            baseline = _detect_baseline_without_verify_toml(root, which_fn=which_fn)
            if baseline is not None:
                return compose_verify_configs(baseline, vt_cfg)
        return vt_cfg

    return _detect_baseline_without_verify_toml(root, which_fn=which_fn)


def _detect_stack_verify_config(
    root: Path,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> VerifyConfig | None:

    if (root / "go.mod").is_file():
        return VerifyConfig(
            version=1,
            source_path=None,
            detected_stack="go",
            checks=(
                VerifyCheck(
                    name="go-test",
                    argv=("go", "test", "./..."),
                    requires_bin=("go",),
                ),
            ),
            protected_paths=("go.mod",),
        )

    if (root / "package.json").is_file():
        try:
            pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pkg = {}
        scripts = pkg.get("scripts") if isinstance(pkg, dict) else {}
        if not isinstance(scripts, dict):
            scripts = {}
        pm = "pnpm" if (root / "pnpm-lock.yaml").is_file() and which_fn("pnpm") else "npm"
        checks: list[VerifyCheck] = []
        for script_name in ("typecheck", "test", "build"):
            if isinstance(scripts.get(script_name), str) and scripts[script_name].strip():
                argv = (pm, "run", script_name) if pm == "npm" else (pm, script_name)
                checks.append(VerifyCheck(name=f"node-{script_name}", argv=argv, requires_bin=(pm,)))
        if checks:
            return VerifyConfig(
                version=1,
                source_path=None,
                detected_stack="node",
                checks=tuple(checks),
                protected_paths=("package.json",),
            )

    for marker in ("pyproject.toml", "pytest.ini", "setup.cfg"):
        if (root / marker).is_file():
            if (root / "uv.lock").is_file() and which_fn("uv"):
                uv_extra: tuple[str, ...] = ()
                pyproj_path = root / "pyproject.toml"
                if pyproj_path.is_file():
                    try:
                        pyproj = tomllib.loads(pyproj_path.read_text(encoding="utf-8"))
                        opt_deps = (pyproj.get("project") or {}).get("optional-dependencies")
                        if isinstance(opt_deps, dict):
                            if "dev" in opt_deps:
                                uv_extra = ("--extra", "dev")
                            elif "test" in opt_deps:
                                uv_extra = ("--extra", "test")
                    except (OSError, tomllib.TOMLDecodeError):
                        pass
                argv = ("uv", "run", *uv_extra, "pytest", "-q")
                req_bins: tuple[str, ...] = ("uv",)
            else:
                argv = (sys.executable, "-m", "pytest", "-q")
                req_bins = ()
            return VerifyConfig(
                version=1,
                source_path=None,
                detected_stack="python",
                checks=(
                    VerifyCheck(
                        name="pytest",
                        argv=argv,
                        requires_bin=req_bins,
                    ),
                ),
                protected_paths=(marker,),
            )

    return None


_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(.*)$")
_NODE_NOISE_LINE_RE = re.compile(
    r"(?:DeprecationWarning:|ExperimentalWarning:|node --trace-deprecation|CVEs are not issued for)"
)
_FORBIDDEN_ENV_EXACT = frozenset({
    "PATH",
    "IFS",
    "BASH_ENV",
    "ENV",
    "PYTHONSTARTUP",
    "PYTHONHOME",
    "NODE_OPTIONS",
    "RUBYOPT",
    "PERL5OPT",
})
_FORBIDDEN_ENV_PREFIXES = ("LD_", "DYLD_", "GIT_", "KAPI_")


def split_leading_env_argv(argv: Sequence[str]) -> tuple[dict[str, str], tuple[str, ...]]:
    """Split POSIX leading ``KEY=VALUE`` assignments off an ``argv`` sequence safely.

    Only strips assignments when at least one non-assignment executable token follows;
    otherwise returns ``({}, tuple(argv))`` so fail-closed binary checks reject bare assignments.
    Rejects dangerous loader/interpreter/override env vars, secret-bearing values, and
    non-repo-relative ``PYTHONPATH`` segments.
    """
    env_updates: dict[str, str] = {}
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if not isinstance(tok, str) or not _ENV_ASSIGN_RE.match(tok):
            break
        key, _, val = tok.partition("=")
        env_updates[key] = val
        idx += 1
    if idx == 0 or idx >= len(argv):
        return {}, tuple(argv)
    for key, val in env_updates.items():
        ku = key.upper()
        if ku in _FORBIDDEN_ENV_EXACT or any(ku.startswith(pfx) for pfx in _FORBIDDEN_ENV_PREFIXES):
            raise VerifyRecipeError(f"verify_forbidden_env_var:{key}")
        if scan_secrets(f"{key}={val}"):
            raise VerifyRecipeError(f"verify_sensitive_env_var:{key}")
        if ku == "PYTHONPATH":
            for seg in val.split(os.pathsep):
                seg_s = seg.strip()
                if not seg_s:
                    continue
                if seg_s.startswith(("~", "/")) or Path(seg_s).is_absolute() or ".." in Path(seg_s).parts:
                    raise VerifyRecipeError(f"verify_unsafe_pythonpath:{seg_s}")
    return env_updates, tuple(argv[idx:])


def _summarize_install_failure(
    stdout: str | None,
    stderr: str | None,
    *,
    max_chars: int = 1200,
) -> str:
    """Combine stdout+stderr, filter Node deprecation boilerplate when real errors exist, redact secrets, and tail."""
    from . import oracle as _oracle

    parts: list[str] = []
    out_s = (stdout or "").strip()
    err_s = (stderr or "").strip()
    if out_s:
        parts.append(out_s)
    if err_s:
        parts.append(err_s)
    combined = "\n".join(parts).strip()
    if not combined:
        return ""
    lines = [ln for ln in combined.splitlines() if ln.strip()]
    signal_lines = [ln for ln in lines if not _NODE_NOISE_LINE_RE.search(ln)]
    chosen_lines = signal_lines if signal_lines else lines
    # Redact line-by-line so a single secret-bearing line becomes `[redacted]` without erasing neighboring diagnostics
    redacted = "\n".join(_oracle._redact(ln) for ln in chosen_lines)
    if len(redacted) > max_chars:
        redacted = redacted[-max_chars:]
    return redacted


def _check_bin_exists(bin_name: str, which_fn: Callable[[str], str | None], *, cwd: Path | None = None) -> bool:
    p = Path(bin_name)
    if p.is_absolute():
        return p.is_file() and os.access(p, os.X_OK)
    if "/" in bin_name:
        if cwd is not None:
            cand = cwd / p
            return cand.is_file() and os.access(cand, os.X_OK)
        return False
    return bool(which_fn(bin_name))


def _bin_provided_by_deps(bin_name: str, cwd: Path, wt: Path, deps: DepsConfig | None) -> bool:
    if deps is None or deps.mode == "none" or not ("/" in bin_name or "\\" in bin_name):
        return False
    try:
        rel_bin = (cwd / bin_name).resolve().relative_to(wt.resolve()).as_posix()
    except ValueError:
        return False
    ws_list = deps.workspaces if deps.workspaces else (".",)
    for ws in ws_list:
        for dp in deps.paths:
            prefix = dp if ws == "." else f"{ws}/{dp}"
            if rel_bin == prefix or rel_bin.startswith(prefix + "/"):
                return True
    return False


def run_preflight(
    config: VerifyConfig,
    worktree: Path,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    env: dict[str, str] | None = None,
    scope: str | None = None,
    deps_materialized: bool = False,
) -> dict[str, Any]:
    """Fail-Closed preflight for required binaries (including preflight checks & argv[0]) and probes."""
    wt = Path(worktree).resolve()
    run_env = os.environ.copy() if env is None else dict(env)
    missing_bins: list[str] = []
    failed_preflight: list[dict[str, Any]] = []
    warnings: list[str] = []
    active_preflight = [pf for pf in config.preflight_checks if pf.applies_to_scope(scope)]
    active_prepare = [pr for pr in config.prepare_checks if pr.applies_to_scope(scope)]
    active_checks = [c for c in config.checks if c.applies_to_scope(scope)]

    def _record_missing(b: str, required: bool, context: str) -> None:
        if required:
            if b not in missing_bins:
                missing_bins.append(b)
        else:
            warnings.append(f"optional_missing_bin:{context}:{b}")

    for b in config.preflight_requires_bin:
        if not _check_bin_exists(b, which_fn, cwd=wt):
            _record_missing(b, True, "preflight")

    for pf in active_preflight:
        pf_cwd = _resolve_inside(wt, pf.cwd, allow_dot=True)
        for b in pf.requires_bin:
            if not _check_bin_exists(b, which_fn, cwd=pf_cwd):
                _record_missing(b, pf.required, f"preflight:{pf.name}")
        if pf.argv:
            try:
                _, pf_cmd_argv = split_leading_env_argv(pf.argv)
            except VerifyRecipeError as exc:
                failed_preflight.append({"name": pf.name, "argv": list(pf.argv), "detail": str(exc)})
                continue
            if not _check_bin_exists(pf_cmd_argv[0], which_fn, cwd=pf_cwd):
                _record_missing(pf_cmd_argv[0], pf.required, f"preflight:{pf.name}")

    for chk in (*active_prepare, *active_checks):
        chk_cwd = _resolve_inside(wt, chk.cwd, allow_dot=True)
        for b in chk.requires_bin:
            if not deps_materialized and _bin_provided_by_deps(b, chk_cwd, wt, config.deps):
                continue
            if not _check_bin_exists(b, which_fn, cwd=chk_cwd):
                _record_missing(b, chk.required, chk.name)
        if chk.argv:
            try:
                _, chk_cmd_argv = split_leading_env_argv(chk.argv)
            except VerifyRecipeError as exc:
                failed_preflight.append({"name": chk.name, "argv": list(chk.argv), "detail": str(exc)})
                continue
            if not (not deps_materialized and _bin_provided_by_deps(chk_cmd_argv[0], chk_cwd, wt, config.deps)):
                if not _check_bin_exists(chk_cmd_argv[0], which_fn, cwd=chk_cwd):
                    _record_missing(chk_cmd_argv[0], chk.required, chk.name)
        if chk.preflight_argv:
            try:
                _, chk_pf_argv = split_leading_env_argv(chk.preflight_argv)
            except VerifyRecipeError as exc:
                failed_preflight.append({"name": f"{chk.name}:preflight", "argv": list(chk.preflight_argv), "detail": str(exc)})
                continue
            if not (not deps_materialized and _bin_provided_by_deps(chk_pf_argv[0], chk_cwd, wt, config.deps)):
                if not _check_bin_exists(chk_pf_argv[0], which_fn, cwd=chk_cwd):
                    _record_missing(chk_pf_argv[0], chk.required, f"{chk.name}:preflight")

    def _run_probe(name: str, argv: tuple[str, ...], cwd_rel: str, timeout_sec: int, required: bool) -> None:
        cwd = _resolve_inside(wt, cwd_rel, allow_dot=True)
        try:
            probe_env_overrides, probe_argv = split_leading_env_argv(argv)
        except VerifyRecipeError as exc:
            if required:
                failed_preflight.append({"name": name, "argv": list(argv), "detail": str(exc)})
            else:
                warnings.append(f"optional_preflight_failed:{name}:{exc}")
            return
        probe_env = {**run_env, **probe_env_overrides} if probe_env_overrides else run_env
        try:
            proc = runner(
                list(probe_argv),
                cwd=str(cwd),
                shell=False,
                env=probe_env,
                capture_output=True,
                text=True,
                timeout=min(timeout_sec, 60),
                check=False,
            )
            ok = proc.returncode == 0
            detail = _summarize_install_failure(proc.stdout, proc.stderr, max_chars=400)
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok = False
            detail = str(exc)
        if not ok:
            if required:
                failed_preflight.append({"name": name, "argv": list(argv), "detail": detail})
            else:
                warnings.append(f"optional_preflight_failed:{name}:{detail}")

    for pf in active_preflight:
        pf_cwd = _resolve_inside(wt, pf.cwd, allow_dot=True)
        if pf.argv:
            try:
                _, pf_cmd_argv = split_leading_env_argv(pf.argv)
            except VerifyRecipeError:
                continue
            if not (pf.required and missing_bins) and not (
                not deps_materialized and _bin_provided_by_deps(pf_cmd_argv[0], pf_cwd, wt, config.deps)
            ):
                _run_probe(pf.name, pf.argv, pf.cwd, pf.timeout_sec, pf.required)

    for chk in (*active_prepare, *active_checks):
        chk_cwd = _resolve_inside(wt, chk.cwd, allow_dot=True)
        if chk.preflight_argv:
            try:
                _, chk_pf_argv = split_leading_env_argv(chk.preflight_argv)
            except VerifyRecipeError:
                continue
            if not (chk.required and missing_bins) and not (
                not deps_materialized and _bin_provided_by_deps(chk_pf_argv[0], chk_cwd, wt, config.deps)
            ):
                _run_probe(f"{chk.name}:preflight", chk.preflight_argv, chk.cwd, chk.timeout_sec, chk.required)

    infra_blocked = bool(missing_bins or failed_preflight)
    reasons: list[str] = []
    if missing_bins:
        reasons.append("missing_bin=" + ",".join(sorted(set(missing_bins))))
    if failed_preflight:
        reasons.append("preflight_failed=" + ",".join(f["name"] for f in failed_preflight))

    return {
        "ok": not infra_blocked,
        "infra_blocked": infra_blocked,
        "rejection_reason": ("infra_blocked:" + ";".join(reasons)) if infra_blocked else None,
        "missing_bins": sorted(set(missing_bins)),
        "failed_preflight": failed_preflight,
        "warnings": warnings,
    }


def _safe_filename(idx: int, name: str) -> str:
    slug = _SAFE_NAME_RE.sub("-", name).strip("-.") or "check"
    return f"recipe-{idx:02d}-{slug[:48]}.log"


_FAIL_LINE_RE = re.compile(
    r"(?i)(?:^|\s)(?:FAIL|FAILED|ERROR|AssertionError|Traceback|Command failed|error TS\d+|ELIFECYCLE|✗|×|❯)"
)


def _decode_stream(val: str | bytes | None) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _truncate_utf8_bytes(
    text: str,
    max_bytes: int = _MAX_EVIDENCE_BYTES,
    *,
    head_ratio: float = 0.15,
) -> bytes:
    """Truncate text cleanly on UTF-8 boundaries preserving head + tail strictly under max_bytes."""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return encoded
    if max_bytes <= 0:
        return b""
    omitted_est = len(encoded) - max_bytes
    marker = f"\n...[truncated {omitted_est} bytes]...\n".encode("utf-8")
    if len(marker) >= max_bytes:
        return encoded[:max_bytes].decode("utf-8", errors="ignore").encode("utf-8")
    budget = max_bytes - len(marker)
    head_budget = int(budget * max(0.0, min(1.0, head_ratio)))
    tail_budget = budget - head_budget
    head = encoded[:head_budget].decode("utf-8", errors="ignore").encode("utf-8") if head_budget > 0 else b""
    tail = encoded[-tail_budget:].decode("utf-8", errors="ignore").encode("utf-8") if tail_budget > 0 else b""
    out = head + marker + tail
    if len(out) > max_bytes:
        out = out[:max_bytes].decode("utf-8", errors="ignore").encode("utf-8")
    return out


def _extract_failure_excerpt(stdout_text: str, stderr_text: str, max_bytes: int = 4096) -> str:
    """Diagnostic-only failure line extractor (never affects pass/fail verdicts)."""
    hits: list[str] = []
    for label, src in (("stderr", stderr_text), ("stdout", stdout_text)):
        lines = src.splitlines()
        for idx, line in enumerate(lines):
            if _FAIL_LINE_RE.search(line):
                ctx = lines[max(0, idx - 1) : min(len(lines), idx + 3)]
                block = "\n".join(ctx)
                if block and (not hits or hits[-1] != block):
                    hits.append(f"[{label}] {block}")
                if len(hits) >= 24:
                    break
        if len(hits) >= 24:
            break
    if not hits:
        return ""
    return _truncate_utf8_bytes("\n".join(hits), max_bytes=max_bytes, head_ratio=0.5).decode("utf-8", errors="ignore")


def _format_evidence_bytes(
    header: str,
    stdout_text: str,
    stderr_text: str,
    *,
    passed: bool,
    max_bytes: int = _MAX_EVIDENCE_BYTES,
) -> bytes:
    """Budgeted UTF-8 evidence formatter: header + diagnostic failure excerpt + independent stdout/stderr."""
    raw = header + "--- stdout ---\n" + stdout_text + "\n--- stderr ---\n" + stderr_text + "\n"
    raw_b = raw.encode("utf-8", errors="replace")
    if len(raw_b) <= max_bytes:
        return raw_b
    hdr_b = _truncate_utf8_bytes(header, max_bytes=min(4096, max_bytes // 4), head_ratio=1.0)
    rem = max(0, max_bytes - len(hdr_b) - 128)
    excerpt_b = b""
    if not passed and rem > 2048:
        ex = _extract_failure_excerpt(stdout_text, stderr_text, max_bytes=min(4096, rem // 4))
        if ex:
            excerpt_b = f"--- failure_excerpt ---\n{ex}\n".encode("utf-8")
            rem = max(0, rem - len(excerpt_b))
    err_raw_b = stderr_text.encode("utf-8", errors="replace")
    err_quota = min(len(err_raw_b), max(rem // 3, min(12288, rem // 2))) if err_raw_b else 0
    out_quota = max(0, rem - err_quota)
    out_b = _truncate_utf8_bytes(stdout_text, max_bytes=out_quota, head_ratio=0.15)
    err_b = _truncate_utf8_bytes(stderr_text, max_bytes=err_quota, head_ratio=0.15) if err_quota else b""
    assembled = hdr_b + excerpt_b + b"--- stdout ---\n" + out_b + b"\n--- stderr ---\n" + err_b + b"\n"
    if len(assembled) > max_bytes:
        return _truncate_utf8_bytes(assembled.decode("utf-8", errors="ignore"), max_bytes=max_bytes, head_ratio=0.2)
    return assembled


_MANIFEST_SEED_FILES = (
    "package.json",
    "pnpm-workspace.yaml",
    "pnpm-lock.yaml",
    "package-lock.json",
    "yarn.lock",
    "bun.lockb",
    "bun.lock",
    ".npmrc",
    ".yarnrc.yml",
    ".pnpmfile.cjs",
    "pnpmfile.cjs",
    "pyproject.toml",
    "uv.lock",
    "requirements.txt",
)


def _strip_yaml_comment(line: str) -> str:
    """Strip `# ...` comments outside single/double YAML quotes."""
    in_s = False
    in_d = False
    esc = False
    for idx, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if in_d and ch == "\\":
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _split_yaml_mapping_kv(line: str) -> tuple[str, str] | None:
    """Split a YAML mapping `key: value` outside quotes (colon followed by whitespace or EOL)."""
    in_s = False
    in_d = False
    esc = False
    for idx, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if in_d and ch == "\\":
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == ":" and not in_s and not in_d:
            if idx + 1 == len(line) or line[idx + 1].isspace():
                return line[:idx].strip().strip("'\""), line[idx + 1:].strip()
    return None


def _parse_yaml_flow_list(raw: str) -> list[str]:
    """Parse a single-line YAML flow sequence like `['apps/*', \"packages/*\"]`."""
    s = raw.strip()
    if not (s.startswith("[") and s.endswith("]")):
        return []
    inner = s[1:-1]
    items: list[str] = []
    cur: list[str] = []
    in_s = False
    in_d = False
    esc = False
    for ch in inner:
        if esc:
            cur.append(ch)
            esc = False
            continue
        if in_d and ch == "\\":
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
            continue
        if ch == '"' and not in_s:
            in_d = not in_d
            continue
        if ch == "," and not in_s and not in_d:
            val = "".join(cur).strip()
            if val:
                items.append(val)
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _parse_pnpm_workspace_yaml_seeds(yaml_text: str) -> tuple[list[str], list[str], list[str]]:
    """Pure-stdlib parser for `pnpm-workspace.yaml` extracting `(include_globs, exclude_globs, patch_paths)`.

    Handles header comments, quoted values with trailing comments, inline flow arrays
    (`packages: ["apps/*", "packages/*"]`), and `patchedDependencies` mappings cleanly.
    """
    include_globs: list[str] = []
    exclude_globs: list[str] = []
    patch_paths: list[str] = []
    section: str | None = None

    def _add_pkg_glob(raw_val: str) -> None:
        val = raw_val.strip().strip("'\"").strip()
        if not val:
            return
        if val.startswith("!"):
            exclude_globs.append(val[1:].strip().rstrip("/"))
        else:
            include_globs.append(val.rstrip("/"))

    for raw_line in yaml_text.splitlines():
        no_comment = _strip_yaml_comment(raw_line)
        stripped = no_comment.strip()
        if not stripped:
            continue
        indent = len(no_comment) - len(no_comment.lstrip(" \t"))
        if section == "packages" and stripped.startswith("-"):
            val = stripped[1:].strip()
            _add_pkg_glob(val)
            continue
        if indent == 0:
            kv = _split_yaml_mapping_kv(stripped)
            if kv is None:
                section = None
                continue
            key, rest = kv
            if key == "packages":
                if rest.startswith("[") and rest.endswith("]"):
                    for it in _parse_yaml_flow_list(rest):
                        _add_pkg_glob(it)
                    section = None
                elif not rest:
                    section = "packages"
                else:
                    section = None
            elif key == "patchedDependencies":
                section = "patchedDependencies" if not rest else None
            else:
                section = None
            continue
        if section == "patchedDependencies":
            kv = _split_yaml_mapping_kv(stripped)
            if kv is not None:
                _k, v = kv
                val = v.strip().strip("'\"").strip()
                if val:
                    patch_paths.append(val)
    return include_globs, exclude_globs, patch_paths


def _compile_segment_glob_re(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX path glob where `*` matches within one path segment and `**` crosses segments."""
    i = 0
    n = len(pattern)
    parts: list[str] = ["^"]
    while i < n:
        if pattern[i : i + 3] == "**/":
            parts.append("(?:.*/)?")
            i += 3
        elif pattern[i : i + 2] == "**":
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _glob_matches_rel(rel: str, pattern: str, *, allow_subtree_prefix: bool = False) -> bool:
    """Match a POSIX relative path against a segment-aware workspace glob.

    Single `*` NEVER crosses `/`. `allow_subtree_prefix=True` is used ONLY for exclude globs
    so `!packages/ignored` excludes `packages/ignored/sub` while `apps/*` never over-matches
    nested fixtures inside `apps/web/test/fixtures/a`.
    """
    pat = pattern.strip().rstrip("/")
    while pat.startswith("./"):
        pat = pat[2:]
    if not pat:
        return False
    if pat == "**" or rel == pat:
        return True
    if _compile_segment_glob_re(pat).match(rel):
        return True
    if allow_subtree_prefix and rel.startswith(pat + "/"):
        return True
    return False


def _expand_workspace_package_jsons(
    worktree: Path,
    include_globs: list[str],
    exclude_globs: list[str],
    *,
    max_manifests: int = 256,
) -> list[str]:
    """Resolve monorepo workspace `package.json` relative paths safely inside `worktree`.

    Prunes `node_modules` and `.git` during traversal (never walks `node_modules`), rejects
    symlink escapes, and fails closed if manifest count exceeds `max_manifests`.
    """
    clean_includes: list[str] = []
    for pat in include_globs:
        cp = pat.strip().rstrip("/")
        while cp.startswith("./"):
            cp = cp[2:]
        if cp and ".." not in Path(cp).parts and not cp.startswith("/"):
            clean_includes.append(cp)
    if not clean_includes:
        return []

    clean_excludes: list[str] = []
    for ex in exclude_globs:
        ce = ex.strip().rstrip("/")
        while ce.startswith("./"):
            ce = ce[2:]
        if ce:
            clean_excludes.append(ce)

    found: list[str] = []
    root_res = worktree.resolve()
    for dirpath, dirnames, filenames in os.walk(root_res, topdown=True, followlinks=False):
        dp = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in ("node_modules", ".git") and not (dp / d).is_symlink()
        )
        if "package.json" not in filenames:
            continue
        pkg_f = dp / "package.json"
        if pkg_f.is_symlink() or not pkg_f.is_file():
            continue
        rel_dir = "" if dp == root_res else dp.relative_to(root_res).as_posix()
        if not rel_dir:
            continue  # root package.json is handled separately
        rel_pkg = f"{rel_dir}/package.json"
        if not any(_glob_matches_rel(rel_dir, inc) or _glob_matches_rel(rel_pkg, inc) for inc in clean_includes):
            continue
        if any(
            _glob_matches_rel(rel_dir, ex, allow_subtree_prefix=True)
            or _glob_matches_rel(rel_pkg, ex, allow_subtree_prefix=True)
            for ex in clean_excludes
        ):
            continue
        try:
            _assert_no_symlink_components_inside(worktree, rel_pkg)
        except VerifyRecipeError:
            continue
        found.append(rel_pkg)
        if len(found) > max_manifests:
            raise VerifyRecipeError(f"dep_workspace_manifest_limit_exceeded:{max_manifests}")
    return sorted(found)


def _collect_dep_seed_files(worktree: Path, deps: DepsConfig) -> list[str]:
    """Collect ALL deterministic manifest, workspace `package.json`, and `patches/` files needed to install deps.

    Used symmetrically by BOTH `_compute_dep_cache_key` and `_ensure_dep_cache` so any change to
    lockfiles, workspace manifests, or pnpm `patchedDependencies` invalidates the cache AND gets
    copied into the isolated staging directory before running the package manager.
    """
    seeds: list[str] = []
    seen: set[str] = set()

    def _add_if_regular(rel: str) -> None:
        clean = str(rel or "").strip()
        while clean.startswith("./"):
            clean = clean[2:]
        if not clean or clean in seen or clean.startswith("/") or ".." in Path(clean).parts:
            return
        try:
            target = _assert_no_symlink_components_inside(worktree, clean)
        except VerifyRecipeError:
            return
        if target.is_file() and not target.is_symlink():
            seen.add(clean)
            seeds.append(clean)

    for rel in _MANIFEST_SEED_FILES:
        _add_if_regular(rel)

    ws_includes: list[str] = []
    ws_excludes: list[str] = []
    patch_refs: list[str] = []

    pkg_path = worktree / "package.json"
    if pkg_path.is_file() and not pkg_path.is_symlink():
        try:
            pkg_data = json.loads(pkg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pkg_data = None
        if isinstance(pkg_data, dict):
            for patched_map in (
                (pkg_data.get("pnpm") or {}).get("patchedDependencies")
                if isinstance(pkg_data.get("pnpm"), dict)
                else None,
                pkg_data.get("patchedDependencies"),
            ):
                if isinstance(patched_map, dict):
                    for pval in patched_map.values():
                        if isinstance(pval, str) and pval.strip():
                            patch_refs.append(pval.strip())
            raw_ws = pkg_data.get("workspaces")
            ws_list = raw_ws if isinstance(raw_ws, list) else (raw_ws.get("packages") if isinstance(raw_ws, dict) else None)
            if isinstance(ws_list, list):
                for item in ws_list:
                    if isinstance(item, str) and item.strip():
                        s_item = item.strip()
                        if s_item.startswith("!"):
                            ws_excludes.append(s_item[1:].strip().rstrip("/"))
                        else:
                            ws_includes.append(s_item.rstrip("/"))

    pnpm_ws_path = worktree / "pnpm-workspace.yaml"
    if pnpm_ws_path.is_file() and not pnpm_ws_path.is_symlink():
        try:
            inc, exc, p_refs = _parse_pnpm_workspace_yaml_seeds(pnpm_ws_path.read_text(encoding="utf-8"))
            ws_includes.extend(inc)
            ws_excludes.extend(exc)
            patch_refs.extend(p_refs)
        except OSError:
            pass

    for pref in sorted(set(patch_refs)):
        _add_if_regular(pref)

    # Also include regular non-symlink `patches/*.patch` files (covers patch-package & implicit pnpm patches)
    patches_dir = worktree / "patches"
    if patches_dir.is_dir() and not patches_dir.is_symlink():
        try:
            for pf in sorted(patches_dir.rglob("*.patch")):
                if pf.is_file() and not pf.is_symlink():
                    _add_if_regular(pf.relative_to(worktree).as_posix())
        except OSError:
            pass

    if ws_includes:
        for ws_pkg in _expand_workspace_package_jsons(worktree, ws_includes, ws_excludes):
            _add_if_regular(ws_pkg)

    return sorted(seeds)


def _compute_dep_tree_digest(root: Path, rel_paths: tuple[str, ...]) -> str:
    """Deterministic manifest digest + symlink escape verification for a cached dependency tree."""
    h = hashlib.sha256()
    root_res = root.resolve()
    for rel in sorted(rel_paths):
        base = root_res / rel
        if base.is_symlink() or not base.is_dir():
            raise VerifyRecipeError(f"dep_cache_missing_or_symlink:{rel}")
        for dirpath, dirnames, filenames in os.walk(base, topdown=True, followlinks=False):
            dirnames.sort()
            filenames.sort()
            dp = Path(dirpath)
            for name in (*dirnames, *filenames):
                child = dp / name
                rel_child = child.relative_to(root_res).as_posix()
                if child.is_symlink():
                    try:
                        target_res = child.resolve()
                    except OSError as exc:
                        raise VerifyRecipeError(f"dep_cache_broken_symlink:{rel_child}") from exc
                    if not target_res.is_relative_to(root_res):
                        raise VerifyRecipeError(f"dep_cache_symlink_escape:{rel_child}")
                    h.update(f"L:{rel_child}->{target_res.relative_to(root_res).as_posix()}\n".encode("utf-8"))
                elif child.is_file():
                    st = child.stat()
                    h.update(f"F:{rel_child}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
                elif child.is_dir():
                    h.update(f"D:{rel_child}\n".encode("utf-8"))
    return h.hexdigest()


def _copy_isolated_tree(src: Path, dst: Path, *, cow_only: bool) -> str:
    """Copy a cached dependency directory into a clean checkout using CoW clone (never symlinks/hardlinks)."""
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform == "darwin":
            proc = subprocess.run(["cp", "-c", "-R", str(src), str(dst)], capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                return "apfs_cow"
            if cow_only:
                raise VerifyRecipeError(f"dep_cow_clone_failed:{proc.stderr.strip()}")
            shutil.rmtree(dst, ignore_errors=True)
        elif sys.platform.startswith("linux"):
            flag = "--reflink=always" if cow_only else "--reflink=auto"
            proc = subprocess.run(["cp", "-a", flag, str(src), str(dst)], capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                return "linux_reflink"
            if cow_only:
                raise VerifyRecipeError(f"dep_reflink_failed:{proc.stderr.strip()}")
            shutil.rmtree(dst, ignore_errors=True)
        elif cow_only:
            raise VerifyRecipeError(f"dep_cow_unsupported_platform:{sys.platform}")
        shutil.copytree(src, dst, symlinks=True)
        return "isolated_copy"
    except VerifyRecipeError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise VerifyRecipeError(f"dep_copy_failed:{exc}") from exc


def _detect_single_js_dir_deps(pkg_dir: Path, repo_root: Path) -> tuple[str, tuple[str, ...]] | None:
    pkg = pkg_dir / "package.json"
    if pkg.is_symlink() or not pkg.is_file():
        return None
    rel_nm = (pkg_dir / "node_modules").relative_to(repo_root).as_posix()
    tr = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--error-unmatch", "--", rel_nm],
        capture_output=True, text=True, check=False,
    )
    if tr.returncode == 0:
        return None
    candidates: list[tuple[str, tuple[str, ...]]] = [
        ("pnpm-lock.yaml", ("pnpm", "install", "--frozen-lockfile", "--prefer-offline", "--ignore-scripts")),
        ("package-lock.json", ("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund")),
        ("yarn.lock", ("yarn", "install", "--frozen-lockfile", "--ignore-scripts")),
        ("bun.lock", ("bun", "install", "--frozen-lockfile", "--ignore-scripts")),
        ("bun.lockb", ("bun", "install", "--frozen-lockfile", "--ignore-scripts")),
    ]
    present = [(lf, argv, pkg_dir / lf) for lf, argv in candidates if (pkg_dir / lf).exists() or (pkg_dir / lf).is_symlink()]
    if len(present) != 1:
        return None
    lf, argv, lf_path = present[0]
    if lf_path.is_symlink() or not lf_path.is_file() or shutil.which(argv[0]) is None:
        return None
    return lf, argv


def detect_auto_deps(repo_root: Path) -> DepsConfig | None:
    """Detect unambiguous JS/TS lockfile (root OR uniform monorepo subdirs) for safe `--auto-deps` CoW caching."""
    root = Path(repo_root).resolve()
    pkg = root / "package.json"
    if pkg.is_symlink():
        return None
    if pkg.is_file():
        found = _detect_single_js_dir_deps(root, root)
        if found is None:
            return None
        lf, argv = found
        return DepsConfig(mode="cow_cache", paths=("node_modules",), lockfiles=(lf,), install_argv=argv, timeout_sec=300)
    # Monorepo sub-package auto-detection (e.g., server/ + web/) when root has no package.json
    sub_matches: list[tuple[str, str, tuple[str, ...]]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
            continue
        if (child / "package.json").is_symlink():
            return None
        if not (child / "package.json").is_file():
            continue
        m = _detect_single_js_dir_deps(child, root)
        if m is None:
            return None
        sub_matches.append((child.name, m[0], m[1]))
    if not sub_matches:
        return None
    lfs = {m[1] for m in sub_matches}
    if len(lfs) != 1:
        return None
    return DepsConfig(
        mode="cow_cache",
        paths=("node_modules",),
        lockfiles=(sub_matches[0][1],),
        install_argv=sub_matches[0][2],
        timeout_sec=300,
        workspaces=tuple(m[0] for m in sub_matches),
    )


def _compute_dep_cache_key(worktree: Path, deps: DepsConfig) -> str:
    h = hashlib.sha256()
    node_ver = ""
    if (worktree / "package.json").is_file() and not (worktree / "package.json").is_symlink():
        for rt_bin, rt_flag in (("node", "-v"), ("bun", "--version")):
            if shutil.which(rt_bin):
                try:
                    nv = subprocess.run([rt_bin, rt_flag], capture_output=True, text=True, timeout=3, check=False)
                    if nv.returncode == 0 and nv.stdout.strip():
                        node_ver = f"{rt_bin}:{nv.stdout.strip()}"
                        break
                except (OSError, subprocess.TimeoutExpired):
                    pass
    h.update(f"dep_cache_schema=v2|platform={sys.platform}|arch={platform.machine()}|py={sys.version_info[:2]}|node={node_ver}\n".encode("utf-8"))
    h.update(f"paths={list(deps.paths)}|install={list(deps.install_argv or ())}\n".encode("utf-8"))
    hashed: set[str] = set()
    for lf in sorted(deps.lockfiles):
        p = _resolve_inside(worktree, lf)
        if not p.is_file():
            raise VerifyRecipeError(f"dep_lockfile_missing:{lf}")
        h.update(f"lock:{lf}:".encode("utf-8"))
        h.update(hashlib.sha256(p.read_bytes()).digest())
        hashed.add(lf)
    # Hash EVERY consumed manifest, workspace package.json, and patch seed file so any edit invalidates cache!
    for rel in _collect_dep_seed_files(worktree, deps):
        if rel in hashed:
            continue
        src_f = worktree / rel
        if src_f.is_file() and not src_f.is_symlink():
            _resolve_inside(worktree, rel)
            h.update(f"seed:{rel}:".encode("utf-8"))
            h.update(hashlib.sha256(src_f.read_bytes()).digest())
            hashed.add(rel)
    return h.hexdigest()[:32]


def _ensure_dep_cache(
    worktree: Path,
    deps: DepsConfig,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    cache_root: Path | None = None,
) -> tuple[Path, str, str, bool]:
    """Return ``(cache_dir, cache_key, manifest_digest, cache_hit)`` from Kapi-managed dep cache."""
    key = _compute_dep_cache_key(worktree, deps)
    base = (cache_root or (_legacy.home_dir() / "dep-cache")).resolve()
    base.mkdir(parents=True, exist_ok=True)
    lock_file = base / f".{key}.lock"
    target = base / key
    manifest_file = target / ".kapi-dep-manifest.json"
    with lock_file.open("a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            if target.is_dir() and manifest_file.is_file():
                try:
                    man = json.loads(manifest_file.read_text(encoding="utf-8"))
                    expected = str(man.get("digest") or "")
                    man_paths = tuple(str(p) for p in (man.get("paths") or deps.paths))
                    actual = _compute_dep_tree_digest(target, man_paths)
                    if expected and actual == expected:
                        return target, key, expected, True
                except Exception:
                    pass
                shutil.rmtree(target, ignore_errors=True)
            if not deps.install_argv:
                raise VerifyRecipeError(f"dep_cache_miss:{key}")
            staging = Path(tempfile.mkdtemp(prefix=f"kapi-dep-stage-{key[:8]}-", dir=str(base)))
            try:
                copied_seeds: set[str] = set()
                seed_files = _collect_dep_seed_files(worktree, deps)
                for rel in (*deps.lockfiles, *seed_files):
                    if rel in copied_seeds:
                        continue
                    src_f = worktree / rel
                    if src_f.is_file() and not src_f.is_symlink():
                        dst_f = staging / rel
                        dst_f.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_f, dst_f)
                        copied_seeds.add(rel)
                env = os.environ.copy()
                dep_env_overrides, dep_install_argv = split_leading_env_argv(deps.install_argv)
                if dep_env_overrides:
                    env.update(dep_env_overrides)
                env["KAPI_DEP_CACHE_BUILD"] = "1"
                try:
                    proc = runner(
                        list(dep_install_argv),
                        cwd=str(staging),
                        shell=False,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=deps.timeout_sec,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise VerifyRecipeError(f"dep_cache_install_error:{exc}") from exc
                if proc.returncode != 0:
                    detail = _summarize_install_failure(proc.stdout, proc.stderr, max_chars=1200)
                    raise VerifyRecipeError(
                        f"dep_cache_install_failed:rc={proc.returncode}:{detail}"
                    )
                effective_paths: list[str] = list(deps.paths)
                if "node_modules" in deps.paths:
                    for rel_seed in seed_files:
                        if rel_seed.endswith("/package.json"):
                            ws_nm = f"{Path(rel_seed).parent.as_posix()}/node_modules"
                            ws_nm_dir = staging / ws_nm
                            if ws_nm not in effective_paths and ws_nm_dir.is_dir() and not ws_nm_dir.is_symlink():
                                effective_paths.append(ws_nm)
                effective_paths_t = tuple(sorted(set(effective_paths)))
                digest = _compute_dep_tree_digest(staging, effective_paths_t)
                (staging / ".kapi-dep-manifest.json").write_text(
                    json.dumps({"key": key, "digest": digest, "paths": list(effective_paths_t)}, ensure_ascii=True),
                    encoding="utf-8",
                )
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
                os.replace(staging, target)
                return target, key, digest, False
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
                raise
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _assert_no_symlink_components_inside(worktree: Path, rel: str) -> Path:
    """Validate every path component of ``rel`` has zero symlinks and resolves inside ``worktree``."""
    wt_res = worktree.resolve()
    cur = wt_res
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            raise VerifyRecipeError(f"dep_path_symlink_component_forbidden:{rel}")
    parent_res = cur.parent.resolve()
    if not parent_res.is_relative_to(wt_res):
        raise VerifyRecipeError(f"dep_path_parent_escapes_worktree:{rel}")
    return cur


def _materialize_deps(
    worktree: Path,
    deps: DepsConfig,
    protected_paths: tuple[str, ...],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    cache_root: Path | None = None,
) -> tuple[dict[str, Any], Callable[[], None]]:
    """Materialize isolated CoW deps into clean checkout; return ``(meta, cleanup_fn)``.

    Never mutates shared Git metadata (e.g. ``$GIT_COMMON_DIR/info/exclude``) and validates
    every parent path component against symlink escapes before both write and cleanup.
    """
    wt_res = worktree.resolve()
    prot_set = set(protected_paths)
    ws_targets = deps.workspaces if deps.workspaces else (".",)
    planned: list[tuple[str, Path, list[tuple[str, str, Path]]]] = []
    for ws in ws_targets:
        ws_dir = wt_res if ws == "." else _assert_no_symlink_components_inside(wt_res, ws)
        if not ws_dir.is_dir():
            raise VerifyRecipeError(f"dep_workspace_missing:{ws}")
        ws_dsts: list[tuple[str, str, Path]] = []
        for rel in deps.paths:
            full_rel = rel if ws == "." else f"{ws}/{rel}"
            if full_rel in prot_set or any(full_rel.startswith(p + "/") or p.startswith(full_rel + "/") for p in prot_set):
                raise VerifyRecipeError(f"dep_path_overlaps_protected:{full_rel}")
            dst = _assert_no_symlink_components_inside(wt_res, full_rel)
            try:
                tracked = subprocess.run(
                    ["git", "-C", str(wt_res), "ls-files", "--error-unmatch", "--", full_rel],
                    capture_output=True, text=True, check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise VerifyRecipeError(f"dep_git_probe_failed:{exc}") from exc
            if tracked.returncode == 0:
                raise VerifyRecipeError(f"dep_path_git_tracked_forbidden:{full_rel}")
            if dst.exists() or dst.is_symlink():
                raise VerifyRecipeError(f"dep_path_already_exists:{full_rel}")
            ws_dsts.append((rel, full_rel, dst))
        planned.append((ws, ws_dir, ws_dsts))

    methods: list[str] = []
    created: list[tuple[str, Path]] = []
    cache_checks: list[tuple[Path, Path, str, str, tuple[str, ...]]] = []
    hits: list[bool] = []
    keys: list[str] = []
    digests: list[str] = []
    try:
        for ws, ws_dir, ws_dsts in planned:
            cache_dir, key, digest, hit = _ensure_dep_cache(ws_dir, deps, runner=runner, cache_root=cache_root)
            lock_file = cache_dir.parent / f".{key}.lock"
            # Also materialize any monorepo per-workspace `node_modules` recorded in `.kapi-dep-manifest.json`
            planned_rels = {rel for rel, _fr, _dst in ws_dsts}
            extra_dsts: list[tuple[str, str, Path]] = []
            man_paths_for_check: tuple[str, ...] = tuple(deps.paths)
            man_f = cache_dir / ".kapi-dep-manifest.json"
            if man_f.is_file():
                try:
                    man_obj = json.loads(man_f.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise VerifyRecipeError(f"dep_cache_manifest_unreadable:{key}:{exc}") from exc
                if not isinstance(man_obj, dict):
                    raise VerifyRecipeError(f"dep_cache_manifest_invalid:{key}")
                if isinstance(man_obj.get("paths"), list) and man_obj["paths"]:
                    man_paths_for_check = tuple(str(p) for p in man_obj["paths"])
                for m_rel in man_obj.get("paths") or []:
                    m_rel_s = str(m_rel or "").strip()
                    if not m_rel_s or m_rel_s in planned_rels:
                        continue
                    full_rel = m_rel_s if ws == "." else f"{ws}/{m_rel_s}"
                    if full_rel in prot_set or any(full_rel.startswith(p + "/") or p.startswith(full_rel + "/") for p in prot_set):
                        raise VerifyRecipeError(f"dep_path_overlaps_protected:{full_rel}")
                    dst = _assert_no_symlink_components_inside(wt_res, full_rel)
                    try:
                        tracked = subprocess.run(
                            ["git", "-C", str(wt_res), "ls-files", "--error-unmatch", "--", full_rel],
                            capture_output=True, text=True, check=False,
                        )
                    except (OSError, subprocess.SubprocessError) as exc:
                        raise VerifyRecipeError(f"dep_git_probe_failed:{exc}") from exc
                    if tracked.returncode == 0:
                        raise VerifyRecipeError(f"dep_path_git_tracked_forbidden:{full_rel}")
                    if dst.exists() or dst.is_symlink():
                        raise VerifyRecipeError(f"dep_path_already_exists:{full_rel}")
                    extra_dsts.append((m_rel_s, full_rel, dst))
            cache_checks.append((cache_dir, lock_file, key, digest, man_paths_for_check))
            hits.append(hit)
            keys.append(key)
            digests.append(digest)
            for rel, full_rel, dst in (*ws_dsts, *extra_dsts):
                _assert_no_symlink_components_inside(wt_res, full_rel)
                method = _copy_isolated_tree(cache_dir / rel, dst, cow_only=(deps.mode == "cow_only"))
                methods.append(method)
                created.append((full_rel, dst))
    except Exception:
        for full_rel, p in created:
            try:
                _assert_no_symlink_components_inside(wt_res, full_rel)
                if p.is_symlink():
                    p.unlink(missing_ok=True)
                elif p.exists():
                    shutil.rmtree(p, ignore_errors=True)
            except VerifyRecipeError:
                pass
        raise

    def _cleanup() -> None:
        for full_rel, p in created:
            try:
                _assert_no_symlink_components_inside(wt_res, full_rel)
                if p.is_symlink():
                    p.unlink(missing_ok=True)
                elif p.exists():
                    shutil.rmtree(p, ignore_errors=True)
            except VerifyRecipeError:
                pass
        for cache_dir, lock_file, key, digest, check_paths in cache_checks:
            with lock_file.open("a+") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_SH)
                try:
                    after_digest = _compute_dep_tree_digest(cache_dir, check_paths)
                finally:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            if after_digest != digest:
                raise VerifyRecipeError(f"dep_cache_tampered:{key}")

    meta = {
        "key": keys[0] if len(keys) == 1 else ",".join(keys),
        "digest": digests[0] if len(digests) == 1 else ",".join(digests),
        "cache_hit": all(hits),
        "methods": sorted(set(methods)),
        "paths": [full_rel for full_rel, _ in created],
        **({"workspaces": list(deps.workspaces)} if deps.workspaces else {}),
    }
    return meta, _cleanup


def _snapshot_untracked_files(wt: Path) -> set[str] | None:
    proc = subprocess.run(
        ["git", "-C", str(wt), "ls-files", "--others", "--exclude-standard", "-z"],
        capture_output=True, check=False,
    )
    if proc.returncode != 0:
        return None
    return {p.decode("utf-8", errors="replace") for p in proc.stdout.split(b"\x00") if p}


def run_verify_recipes(
    config: VerifyConfig,
    worktree: Path,
    artifacts_dir: Path,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    extra_env: dict[str, str] | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    """Execute configured recipes matching ``scope`` and emit per-check SHA-256 evidence files."""
    t0 = time.monotonic()
    if scope is not None and scope not in _VALID_SCOPES:
        return {
            "passed": False,
            "infra_blocked": True,
            "rejection_reason": f"infra_blocked:verify_invalid_scope:{scope!r}",
            "preflight": {"infra_blocked": True, "rejection_reason": f"infra_blocked:verify_invalid_scope:{scope!r}"},
            "checks": [],
            "duration_ms": 0,
        }
    wt = Path(worktree).resolve()
    art = Path(artifacts_dir).resolve()
    art.mkdir(parents=True, exist_ok=True)
    run_env = os.environ.copy()
    run_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if extra_env:
        run_env.update(extra_env)

    deps_meta: dict[str, Any] | None = None
    deps_cleanup: Callable[[], None] | None = None
    if config.deps is not None and config.deps.mode != "none":
        try:
            deps_meta, deps_cleanup = _materialize_deps(wt, config.deps, config.protected_paths, runner=runner)
        except (VerifyRecipeError, OSError) as exc:
            return {
                "passed": False,
                "infra_blocked": True,
                "rejection_reason": f"infra_blocked:{exc}",
                "preflight": {"infra_blocked": True, "rejection_reason": f"infra_blocked:{exc}"},
                "checks": [],
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }

    pre_untracked = _snapshot_untracked_files(wt) if config.prepare_checks else None
    try:
        res = _run_verify_recipes_inner(
            config, wt, art, run_env=run_env, which_fn=which_fn, runner=runner, t0=t0, deps_meta=deps_meta, scope=scope
        )
    finally:
        if pre_untracked is not None:
            post_untracked = _snapshot_untracked_files(wt)
            if post_untracked is not None:
                prot_set = set(config.protected_paths)
                for rel in sorted(post_untracked - pre_untracked):
                    if rel in prot_set or any(rel.startswith(p + "/") for p in prot_set):
                        continue
                    try:
                        target = _assert_no_symlink_components_inside(wt, rel)
                        if target.is_file() and not target.is_symlink():
                            target.unlink(missing_ok=True)
                    except (VerifyRecipeError, OSError):
                        pass
        if deps_cleanup is not None:
            try:
                deps_cleanup()
            except (VerifyRecipeError, OSError) as exc:
                return {
                    "passed": False,
                    "infra_blocked": True,
                    "rejection_reason": f"infra_blocked:{exc}",
                    "preflight": {"infra_blocked": True, "rejection_reason": f"infra_blocked:{exc}"},
                    "checks": [],
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }
    return res


def _run_verify_recipes_inner(
    config: VerifyConfig,
    wt: Path,
    art: Path,
    *,
    run_env: dict[str, str],
    which_fn: Callable[[str], str | None],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    t0: float,
    deps_meta: dict[str, Any] | None,
    scope: str | None = None,
) -> dict[str, Any]:

    preflight = run_preflight(
        config, wt, which_fn=which_fn, runner=runner, env=run_env, scope=scope, deps_materialized=True
    )
    if preflight["infra_blocked"]:
        return {
            "passed": False,
            "infra_blocked": True,
            "rejection_reason": preflight["rejection_reason"],
            "preflight": preflight,
            "checks": [],
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    # Run deterministic [[prepare]] codegen steps (e.g., payload generate:types / prisma generate)
    # AFTER CoW deps materialization and BEFORE verification checks; failures classify as infra_prereq_missing.
    for prep in [p for p in config.prepare_checks if p.applies_to_scope(scope)]:
        prep_cwd = _resolve_inside(wt, prep.cwd, allow_dot=True)
        prep_env_overrides, prep_cmd_argv = split_leading_env_argv(prep.argv or ())
        prep_env = {**run_env, **prep_env_overrides} if prep_env_overrides else run_env
        try:
            p_proc = runner(
                list(prep_cmd_argv),
                cwd=str(prep_cwd),
                shell=False,
                env=prep_env,
                capture_output=True,
                text=True,
                timeout=prep.timeout_sec,
                check=False,
            )
            p_ok = p_proc.returncode == 0
            p_tail = _summarize_install_failure(p_proc.stdout, p_proc.stderr, max_chars=1200)
        except (OSError, subprocess.TimeoutExpired) as exc:
            p_ok = False
            p_tail = str(exc)
        if not p_ok and prep.required:
            reason = f"infra_blocked:infra_prereq_missing:prepare:{prep.name}:{p_tail}"
            return {
                "passed": False,
                "infra_blocked": True,
                "rejection_reason": reason,
                "preflight": preflight,
                "checks": [],
                "deps": deps_meta,
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }

    results: list[dict[str, Any]] = []
    all_required_passed = True
    required_executed = 0
    zero_executed_recipes: list[str] = []

    from . import test_evidence as _test_evidence

    active_checks = [c for c in config.checks if c.applies_to_scope(scope)]
    for idx, chk in enumerate(active_checks, start=1):
        evidence_name = _safe_filename(idx, chk.name)
        evidence_path = art / evidence_name
        c0 = time.monotonic()
        cwd = _resolve_inside(wt, chk.cwd, allow_dot=True)

        # Skip optional checks whose prerequisites are absent
        opt_missing = [b for b in chk.requires_bin if not _check_bin_exists(b, which_fn, cwd=cwd)]
        chk_env_overrides: dict[str, str] = {}
        chk_cmd_argv: tuple[str, ...] = ()
        if chk.argv is not None:
            chk_env_overrides, chk_cmd_argv = split_leading_env_argv(chk.argv)
            if chk_cmd_argv and not _check_bin_exists(chk_cmd_argv[0], which_fn, cwd=cwd):
                opt_missing.append(chk_cmd_argv[0])
        if opt_missing and not chk.required:
            body = f"recipe={chk.name}\nstatus=skipped_optional\nmissing_bin={','.join(sorted(set(opt_missing)))}\n"
            body_bytes = _truncate_utf8_bytes(body)
            evidence_path.write_bytes(body_bytes)
            results.append({
                "id": f"recipe:{chk.name}",
                "name": chk.name,
                "passed": False,
                "required": False,
                "skipped": True,
                "exit_code": 127,
                "duration_ms": 0,
                "evidence": evidence_name,
                "sha256": hashlib.sha256(body_bytes).hexdigest(),
            })
            continue

        exit_code = 1
        stdout_text = ""
        stderr_text = ""
        error_note = ""
        try:
            if chk.argv is not None:
                chk_env = {**run_env, **chk_env_overrides} if chk_env_overrides else run_env
                proc = runner(
                    list(chk_cmd_argv),
                    cwd=str(cwd),
                    shell=False,
                    env=chk_env,
                    capture_output=True,
                    text=True,
                    timeout=chk.timeout_sec,
                    check=False,
                )
            else:
                assert chk.shell_cmd is not None
                has_pipe = _has_unquoted_pipe(chk.shell_cmd)
                bash_bin = "/bin/bash" if Path("/bin/bash").is_file() else which_fn("bash")
                if has_pipe:
                    if not bash_bin:
                        # Fail-closed: never silently drop pipefail semantics on pipelines!
                        if chk.required:
                            return {
                                "passed": False,
                                "infra_blocked": True,
                                "rejection_reason": f"infra_blocked:missing_bash_for_pipefail={chk.name}",
                                "preflight": preflight,
                                "checks": results,
                            }
                        exit_code = 127
                        stderr_text = "bash not found; cannot enforce pipefail for pipeline shell_cmd"
                        stdout_text = ""
                    else:
                        # Enforce pipefail so pipelines like `pytest | tee out.log` cannot mask a failing first stage!
                        proc = runner(
                            [bash_bin, "-o", "pipefail", "-c", chk.shell_cmd],
                            cwd=str(cwd),
                            shell=False,
                            env=run_env,
                            capture_output=True,
                            text=True,
                            timeout=chk.timeout_sec,
                            check=False,
                        )
                        exit_code = int(proc.returncode)
                        stdout_text = proc.stdout or ""
                        stderr_text = proc.stderr or ""
                else:
                    proc = runner(
                        chk.shell_cmd,
                        cwd=str(cwd),
                        shell=True,
                        env=run_env,
                        capture_output=True,
                        text=True,
                        timeout=chk.timeout_sec,
                        check=False,
                    )
                    exit_code = int(proc.returncode)
                    stdout_text = proc.stdout or ""
                    stderr_text = proc.stderr or ""
            if chk.argv is not None:
                exit_code = int(proc.returncode)
                stdout_text = proc.stdout or ""
                stderr_text = proc.stderr or ""
        except FileNotFoundError as exc:
            if chk.required:
                return {
                    "passed": False,
                    "infra_blocked": True,
                    "rejection_reason": f"infra_blocked:missing_executable={chk.name}:{exc}",
                    "preflight": preflight,
                    "checks": results,
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }
            exit_code = 127
            error_note = str(exc)
        except subprocess.TimeoutExpired as exc:
            exit_code = 124
            error_note = f"timeout after {chk.timeout_sec}s"
            stdout_text = _decode_stream(getattr(exc, "stdout", None))
            stderr_text = _decode_stream(getattr(exc, "stderr", None))
        except OSError as exc:
            exit_code = 127
            error_note = str(exc)

        cmd_desc = " ".join(chk.argv) if chk.argv is not None else (chk.shell_cmd or "")
        te = _test_evidence.extract_test_evidence(
            cmd_desc,
            stdout_text,
            stderr_text,
            exit_code=exit_code,
            cwd=cwd,
        )
        zero_exec_fail = bool(
            chk.required
            and exit_code == 0
            and te.get("is_test_runner")
            and te.get("zero_executed")
        )
        passed = (exit_code == 0) and not zero_exec_fail
        if zero_exec_fail:
            zero_executed_recipes.append(chk.name)
            error_note = (error_note + "; " if error_note else "") + "zero_tests_executed_fake_green"
        if chk.required:
            required_executed += 1
            if not passed:
                all_required_passed = False

        header = (
            f"recipe={chk.name}\n"
            f"origin={chk.origin}\n"
            f"required={chk.required}\n"
            f"cwd={chk.cwd}\n"
            f"command={cmd_desc}\n"
            f"exit_code={exit_code}\n"
        )
        if error_note:
            header += f"error={error_note}\n"
        encoded = _format_evidence_bytes(header, stdout_text, stderr_text, passed=passed)
        evidence_path.write_bytes(encoded)
        sha = hashlib.sha256(encoded).hexdigest()

        results.append({
            "id": f"recipe:{chk.name}",
            "name": chk.name,
            "origin": chk.origin,
            "passed": passed,
            "required": chk.required,
            "skipped": False,
            "exit_code": exit_code,
            "duration_ms": int((time.monotonic() - c0) * 1000),
            "evidence": evidence_name,
            "sha256": sha,
            "test_evidence": te,
        })

    if required_executed == 0:
        return {
            "passed": False,
            "infra_blocked": True,
            "rejection_reason": "infra_blocked:no_required_checks_executed",
            "preflight": preflight,
            "checks": results,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    rej_reason: str | None = None
    if not all_required_passed:
        rej_reason = "oracle_zero_tests_executed" if zero_executed_recipes else "verify_recipes_failed"

    out: dict[str, Any] = {
        "passed": all_required_passed,
        "infra_blocked": False,
        "rejection_reason": rej_reason,
        "preflight": preflight,
        "checks": results,
        "zero_executed_recipes": zero_executed_recipes,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    }
    if deps_meta is not None:
        out["deps"] = deps_meta
    return out
