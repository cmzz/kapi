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

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .registry import scan_secrets

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_SCRIPT_SUFFIXES = frozenset({".py", ".sh", ".bash", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl"})
_CONFIG_SUFFIXES = frozenset({".toml", ".ini", ".cfg", ".json", ".yaml", ".yml"})
# Must stay strictly under oracle._MAX_ARTIFACT (64 * 1024 bytes) including truncation suffix.
_MAX_EVIDENCE_BYTES = 60 * 1024


class VerifyRecipeError(ValueError):
    """Raised when `.kapi/verify.toml` is malformed, unsafe, or escapes the repo."""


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

    def to_dict(self) -> dict[str, Any]:
        return {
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


@dataclass(frozen=True)
class VerifyConfig:
    version: int
    source_path: str | None
    checks: tuple[VerifyCheck, ...]
    preflight_requires_bin: tuple[str, ...] = ()
    preflight_checks: tuple[VerifyCheck, ...] = ()
    protected_paths: tuple[str, ...] = ()
    detected_stack: str | None = None

    def required_recipe_ids(self) -> list[str]:
        return sorted(f"recipe:{c.name}" for c in self.checks if c.required)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "source_path": self.source_path,
            "detected_stack": self.detected_stack,
            "preflight_requires_bin": list(self.preflight_requires_bin),
            "preflight_checks": [c.to_dict() for c in self.preflight_checks],
            "checks": [c.to_dict() for c in self.checks],
            "protected_paths": list(self.protected_paths),
        }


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
        if cur and _is_shell_c_flag(cur[-1]) and Path(cur[0]).name.lower() in _SHELL_BINS:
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
        first_bin = Path(sub[0]).name.lower()
        c_idx = next((i for i, t in enumerate(sub[1:], start=1) if _is_shell_c_flag(t)), None)
        if first_bin in _SHELL_BINS and c_idx is not None:
            if c_idx + 1 < len(sub):
                nested_cmd = sub[c_idx + 1]
                try:
                    nested_toks = tokenize_shell_for_discovery(nested_cmd)
                except ValueError:
                    nested_toks = nested_cmd.split()
                found.update(discover_referenced_scripts(nested_toks, root_res, cwd_rel, _depth=_depth + 1))
                # Also pin any trailing positional arguments passed to `sh -c '...' _ scripts/check.py`!
                for trailing in sub[c_idx + 2 :]:
                    _pin_candidate(trailing)
                continue
        is_checker = _subcommand_is_builtin_checker(sub, root_res, base_dir)
        expect_cfg_next = False
        for tok in sub:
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

    protected: set[str] = set()
    if source_path:
        protected.add(_clean_rel_path(source_path))
    extra_top_protect = _validate_str_list(data.get("protect_paths"), "protect_paths")
    for p in extra_top_protect:
        protected.add(_clean_rel_path(p))

    for chk in (*pf_checks, *checks):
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

    return VerifyConfig(
        version=version,
        source_path=source_path,
        checks=tuple(checks),
        preflight_requires_bin=pf_bins,
        preflight_checks=pf_checks,
        protected_paths=tuple(sorted(protected)),
    )


def serialize_checks_spec(config: VerifyConfig) -> str:
    """Serialize a shell-free VerifyConfig check list for inline `--checks-json` oracle commands."""
    payload = {
        "version": 1,
        "preflight": {
            "requires_bin": list(config.preflight_requires_bin),
            "checks": [c.to_dict() for c in config.preflight_checks],
        },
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
            }
            for c in config.checks
            if c.argv is not None
        ],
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


def detect_default_verify_config(
    repo_root: Path,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> VerifyConfig | None:
    """Zero-config verification stack detector when `.kapi/verify.toml` is absent."""
    root = Path(repo_root).resolve()

    if (root / ".kapi" / "verify.toml").is_file():
        return load_verify_config(root, ".kapi/verify.toml")

    if (root / ".kapi" / "config.toml").is_file():
        try:
            return load_verify_config(root, ".kapi/config.toml")
        except VerifyRecipeError as exc:
            # Only fall through to stack auto-detection when `.kapi/config.toml` has no `[verify]` commands.
            # Any validation/security failure (secrets, symlinks, invalid TOML) MUST fail closed!
            if not str(exc).startswith("verify_config_no_verify_commands:"):
                raise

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


def run_preflight(
    config: VerifyConfig,
    worktree: Path,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Fail-Closed preflight for required binaries (including preflight checks & argv[0]) and probes."""
    wt = Path(worktree).resolve()
    run_env = os.environ.copy() if env is None else dict(env)
    missing_bins: list[str] = []
    failed_preflight: list[dict[str, Any]] = []
    warnings: list[str] = []

    def _record_missing(b: str, required: bool, context: str) -> None:
        if required:
            if b not in missing_bins:
                missing_bins.append(b)
        else:
            warnings.append(f"optional_missing_bin:{context}:{b}")

    for b in config.preflight_requires_bin:
        if not _check_bin_exists(b, which_fn, cwd=wt):
            _record_missing(b, True, "preflight")

    for pf in config.preflight_checks:
        pf_cwd = _resolve_inside(wt, pf.cwd, allow_dot=True)
        for b in pf.requires_bin:
            if not _check_bin_exists(b, which_fn, cwd=pf_cwd):
                _record_missing(b, pf.required, f"preflight:{pf.name}")
        if pf.argv and not _check_bin_exists(pf.argv[0], which_fn, cwd=pf_cwd):
            _record_missing(pf.argv[0], pf.required, f"preflight:{pf.name}")

    for chk in config.checks:
        chk_cwd = _resolve_inside(wt, chk.cwd, allow_dot=True)
        for b in chk.requires_bin:
            if not _check_bin_exists(b, which_fn, cwd=chk_cwd):
                _record_missing(b, chk.required, chk.name)
        if chk.argv and not _check_bin_exists(chk.argv[0], which_fn, cwd=chk_cwd):
            _record_missing(chk.argv[0], chk.required, chk.name)
        if chk.preflight_argv and not _check_bin_exists(chk.preflight_argv[0], which_fn, cwd=chk_cwd):
            _record_missing(chk.preflight_argv[0], chk.required, f"{chk.name}:preflight")

    def _run_probe(name: str, argv: tuple[str, ...], cwd_rel: str, timeout_sec: int, required: bool) -> None:
        cwd = _resolve_inside(wt, cwd_rel, allow_dot=True)
        try:
            proc = runner(
                list(argv),
                cwd=str(cwd),
                shell=False,
                env=run_env,
                capture_output=True,
                text=True,
                timeout=min(timeout_sec, 60),
                check=False,
            )
            ok = proc.returncode == 0
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok = False
            detail = str(exc)
        if not ok:
            if required:
                failed_preflight.append({"name": name, "argv": list(argv), "detail": detail})
            else:
                warnings.append(f"optional_preflight_failed:{name}:{detail}")

    for pf in config.preflight_checks:
        if pf.argv and not (pf.required and missing_bins):
            _run_probe(pf.name, pf.argv, pf.cwd, pf.timeout_sec, pf.required)

    for chk in config.checks:
        if chk.preflight_argv and not (chk.required and missing_bins):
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


def _truncate_utf8_bytes(text: str, max_bytes: int = _MAX_EVIDENCE_BYTES) -> bytes:
    """Truncate text cleanly on a valid UTF-8 codepoint boundary strictly under oracle._MAX_ARTIFACT."""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return encoded
    suffix = b"\n...[truncated]\n"
    head = encoded[: max(0, max_bytes - len(suffix))].decode("utf-8", errors="ignore").encode("utf-8")
    return head + suffix


def run_verify_recipes(
    config: VerifyConfig,
    worktree: Path,
    artifacts_dir: Path,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute all configured recipes and emit per-check SHA-256 evidence files."""
    t0 = time.monotonic()
    wt = Path(worktree).resolve()
    art = Path(artifacts_dir).resolve()
    art.mkdir(parents=True, exist_ok=True)
    run_env = os.environ.copy()
    run_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if extra_env:
        run_env.update(extra_env)

    preflight = run_preflight(config, wt, which_fn=which_fn, runner=runner, env=run_env)
    if preflight["infra_blocked"]:
        return {
            "passed": False,
            "infra_blocked": True,
            "rejection_reason": preflight["rejection_reason"],
            "preflight": preflight,
            "checks": [],
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    results: list[dict[str, Any]] = []
    all_required_passed = True
    required_executed = 0

    for idx, chk in enumerate(config.checks, start=1):
        evidence_name = _safe_filename(idx, chk.name)
        evidence_path = art / evidence_name
        c0 = time.monotonic()
        cwd = _resolve_inside(wt, chk.cwd, allow_dot=True)

        # Skip optional checks whose prerequisites are absent
        opt_missing = [b for b in chk.requires_bin if not _check_bin_exists(b, which_fn, cwd=cwd)]
        if chk.argv and not _check_bin_exists(chk.argv[0], which_fn, cwd=cwd):
            opt_missing.append(chk.argv[0])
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
                proc = runner(
                    list(chk.argv),
                    cwd=str(cwd),
                    shell=False,
                    env=run_env,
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
        except subprocess.TimeoutExpired:
            exit_code = 124
            error_note = f"timeout after {chk.timeout_sec}s"
        except OSError as exc:
            exit_code = 127
            error_note = str(exc)

        passed = exit_code == 0
        if chk.required:
            required_executed += 1
            if not passed:
                all_required_passed = False

        cmd_desc = " ".join(chk.argv) if chk.argv is not None else (chk.shell_cmd or "")
        header = (
            f"recipe={chk.name}\n"
            f"required={chk.required}\n"
            f"cwd={chk.cwd}\n"
            f"command={cmd_desc}\n"
            f"exit_code={exit_code}\n"
        )
        if error_note:
            header += f"error={error_note}\n"
        combined = header + "--- stdout ---\n" + stdout_text + "\n--- stderr ---\n" + stderr_text + "\n"
        encoded = _truncate_utf8_bytes(combined)
        evidence_path.write_bytes(encoded)
        sha = hashlib.sha256(encoded).hexdigest()

        results.append({
            "id": f"recipe:{chk.name}",
            "name": chk.name,
            "passed": passed,
            "required": chk.required,
            "skipped": False,
            "exit_code": exit_code,
            "duration_ms": int((time.monotonic() - c0) * 1000),
            "evidence": evidence_name,
            "sha256": sha,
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

    return {
        "passed": all_required_passed,
        "infra_blocked": False,
        "rejection_reason": None if all_required_passed else "verify_recipes_failed",
        "preflight": preflight,
        "checks": results,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    }
