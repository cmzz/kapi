"""Cross-node remote Goal registry, Git anchoring, and thin transport layer (Kapi v1.4.0).

Zero external dependencies (pure Python stdlib + Git + existing Kapi v3 modules).

Zero-Trust & Anti-Split-Brain invariants:
- Single authoritative control plane: each remote Goal is owned exclusively by the
  destination always-on node's SQLite WAL database (`KapiStore`). The initiating
  laptop persists only a read-only receipt (`~/.kapi/remote-receipts.json`).
- Secret-free `~/.kapi/nodes.toml`: stores only `token_env` environment variable
  names; rejects inline tokens/passwords/API keys, control characters, and unsafe
  public hosts unless explicitly opted in.
- Exact Git anchoring: refuses dirty local worktrees (`dirty_worktree_refused`),
  verifies `repo_canonical_key` on destination (`repo_identity_mismatch`), transfers
  exact `base_sha` via `refs/kapi-transfer/<submission_id>` or temporary `git bundle`,
  and verifies exact commit SHA on `fetch_result` (`result_sha_mismatch`).
- Thin 6-verb `RemoteNodeTransport`: `OrcaPairedTransport`, `SshTransport`, and
  `KapiHttpTransport`, with zero `shell=True` and zero mutation of `orca_client.py`.
"""

from __future__ import annotations

import base64
import binascii
from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import inspect
import json
import os
import re
import secrets
import shlex
import subprocess
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable

from .. import __version__, _legacy
from . import always_on as _always_on
from . import control_plane as _control_plane
from . import from_spec as _from_spec
from . import orca_client as _orca_client
from . import router as _router
from .store import ConflictError, KapiStore, NotFoundError

VALID_TRANSPORTS = frozenset({"orca_paired", "ssh", "http"})
VALID_REMOTE_RUNTIMES = frozenset({"local", "orca"})

_NODE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_ENV_VAR_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_ORCA_SENTINEL_BEGIN = "__KAPI_REMOTE_JSON_BEGIN__"
_ORCA_SENTINEL_END = "__KAPI_REMOTE_JSON_END__"


@contextmanager
def _remote_submit_lock(db_path: Path):
    """Exclusive OS-level flock serializing remote_accept per SQLite DB to eliminate TOCTOU races."""
    lock_path = Path(db_path).resolve().parent / f"{Path(db_path).resolve().stem}.submit.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable 3xx redirects so Authorization Bearer headers can never leak cross-host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "HTTP redirects are disabled for Bearer auth security",
            headers,
            fp,
        )


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler).open


def _default_http_open(req: urllib.request.Request, *, timeout: float = 30.0) -> Any:
    return _NO_REDIRECT_OPENER(req, timeout=timeout)
_SUBMISSION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_SCP_REMOTE_RE = re.compile(r"^(?:[^@/\s]+@)?([a-zA-Z0-9._-]+):(.+)$")
_SAFE_REF_SEG_RE = re.compile(r"[^a-zA-Z0-9._-]+")

_FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "token",
        "bearer_token",
        "auth_token",
        "access_token",
        "password",
        "passwd",
        "secret",
        "api_key",
        "apikey",
        "private_key",
        "ssh_password",
        "webhook_secret",
    }
)

DEFAULT_MAX_BUNDLE_BYTES = 10 * 1024 * 1024
DEFAULT_HEARTBEAT_STALE_SEC = 30.0


class RemoteNodeError(RuntimeError):
    """Structured fail-closed error for remote node configuration, Git anchoring, or transport."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = str(code or "remote_node_error")
        self.details = dict(details or {})
        super().__init__(message or self.code)


def _reject_control_chars(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise RemoteNodeError("invalid_node_config", f"{field_name} must be a string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise RemoteNodeError(
            "invalid_node_config",
            f"{field_name} contains forbidden control characters or newlines",
        )
    return value


def _validate_control_plane_url(url: str, *, allow_unsafe_host: bool = False) -> str:
    clean = _reject_control_chars(url, "control_plane_url").strip()
    if not clean:
        return ""
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RemoteNodeError(
            "invalid_node_config",
            f"control_plane_url must be http:// or https:// with a valid host: {clean!r}",
        )
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise RemoteNodeError(
            "invalid_node_config",
            "control_plane_url must not contain credentials, query strings, or fragments",
        )
    try:
        _ = parsed.port
    except ValueError as exc:
        raise RemoteNodeError("invalid_node_config", f"control_plane_url has invalid port: {clean!r}") from exc
    try:
        _control_plane.validate_bind_host(
            parsed.hostname,
            token="x" * _control_plane.MIN_TOKEN_LENGTH,
            allow_unsafe_bind=bool(allow_unsafe_host),
        )
    except ValueError as exc:
        raise RemoteNodeError("invalid_node_config", str(exc)) from exc
    return clean.rstrip("/")


@dataclass(frozen=True)
class NodeConfig:
    """Secret-free configuration for a registered remote always-on Kapi node."""

    name: str
    transport: str  # "orca_paired" | "ssh" | "http"
    orca_environment: str = ""
    ssh_target: str = ""
    remote_repo_root: str = ""
    remote_runtime: str = "local"  # "local" | "orca"
    control_plane_url: str = ""
    token_env: str = ""
    default_generator: str = ""
    default_verifier: str = ""
    db_path: str = ""
    allow_unsafe_host: bool = False

    def __post_init__(self) -> None:
        str_fields = (
            "name",
            "transport",
            "orca_environment",
            "ssh_target",
            "remote_repo_root",
            "remote_runtime",
            "control_plane_url",
            "token_env",
            "default_generator",
            "default_verifier",
            "db_path",
        )
        for fname in str_fields:
            val = getattr(self, fname)
            _reject_control_chars(val, fname)
            object.__setattr__(self, fname, val.strip())

        if not _NODE_NAME_RE.fullmatch(self.name):
            raise RemoteNodeError(
                "invalid_node_config",
                f"Node name {self.name!r} must match {_NODE_NAME_RE.pattern}",
            )
        if self.transport not in VALID_TRANSPORTS:
            raise RemoteNodeError(
                "invalid_node_config",
                f"Unsupported transport {self.transport!r}; expected one of {sorted(VALID_TRANSPORTS)}",
            )
        if self.remote_runtime not in VALID_REMOTE_RUNTIMES:
            raise RemoteNodeError(
                "invalid_node_config",
                f"Unsupported remote_runtime {self.remote_runtime!r}; expected 'local' or 'orca'",
            )
        if self.token_env and not _ENV_VAR_RE.fullmatch(self.token_env):
            raise RemoteNodeError(
                "invalid_node_config",
                f"token_env {self.token_env!r} must be a valid uppercase env var name (never an inline token)",
            )
        if self.control_plane_url:
            validated_url = _validate_control_plane_url(
                self.control_plane_url,
                allow_unsafe_host=bool(self.allow_unsafe_host),
            )
            object.__setattr__(self, "control_plane_url", validated_url)

        if self.transport == "orca_paired":
            if not self.orca_environment:
                raise RemoteNodeError(
                    "invalid_node_config",
                    "orca_paired transport requires non-empty orca_environment",
                )
            if self.orca_environment.startswith("-") or any(ch.isspace() for ch in self.orca_environment):
                raise RemoteNodeError(
                    "invalid_node_config",
                    f"Invalid orca_environment {self.orca_environment!r}",
                )
        elif self.transport == "ssh":
            if not self.ssh_target:
                raise RemoteNodeError(
                    "invalid_node_config",
                    "ssh transport requires non-empty ssh_target",
                )
            if self.ssh_target.startswith("-") or any(ch.isspace() for ch in self.ssh_target):
                raise RemoteNodeError(
                    "invalid_node_config",
                    f"Invalid ssh_target {self.ssh_target!r}: must not start with '-' or contain spaces",
                )
        elif self.transport == "http":
            if not self.control_plane_url:
                raise RemoteNodeError(
                    "invalid_node_config",
                    "http transport requires non-empty control_plane_url",
                )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        try:
            os.chmod(target, mode)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _check_no_forbidden_secret_keys(mapping: Mapping[str, Any], *, context: str) -> None:
    for key in mapping:
        norm = str(key).strip().lower()
        if norm in _FORBIDDEN_SECRET_KEYS or norm.endswith("_token") or norm.endswith("_secret") or norm.endswith("_password"):
            if norm != "token_env":
                raise RemoteNodeError(
                    "invalid_node_config",
                    f"Forbidden inline secret key {key!r} in {context}; use token_env instead",
                )


def _toml_quote(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _render_nodes_toml(nodes: Mapping[str, NodeConfig]) -> str:
    lines: list[str] = [
        "# Kapi v1.4.0 remote node registry (secret-free: use token_env, never inline tokens)",
        "",
    ]
    for name in sorted(nodes):
        cfg = nodes[name]
        lines.append(f"[nodes.{_toml_quote(cfg.name)}]")
        lines.append(f"transport = {_toml_quote(cfg.transport)}")
        for field_name in (
            "orca_environment",
            "ssh_target",
            "remote_repo_root",
            "remote_runtime",
            "control_plane_url",
            "token_env",
            "default_generator",
            "default_verifier",
            "db_path",
        ):
            val = getattr(cfg, field_name)
            if val or field_name == "remote_runtime":
                lines.append(f"{field_name} = {_toml_quote(val)}")
        if cfg.allow_unsafe_host:
            lines.append("allow_unsafe_host = true")
        lines.append("")
    return "\n".join(lines)


def default_nodes_path() -> Path:
    return _legacy.home_dir() / "nodes.toml"


def load_nodes(path: Path | None = None) -> dict[str, NodeConfig]:
    """Load and strictly validate all registered remote nodes from `~/.kapi/nodes.toml`."""
    target = Path(path).expanduser() if path is not None else default_nodes_path()
    if not target.is_file():
        return {}
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RemoteNodeError("invalid_node_config", f"Failed to parse {target}: {exc}") from exc

    if not isinstance(raw, dict):
        raise RemoteNodeError("invalid_node_config", f"Invalid nodes.toml structure in {target}")
    _check_no_forbidden_secret_keys(raw, context="nodes.toml")

    nodes_table = raw.get("nodes")
    if nodes_table is None:
        return {}
    if not isinstance(nodes_table, dict):
        raise RemoteNodeError("invalid_node_config", "[nodes] in nodes.toml must be a table")

    allowed_fields = {
        "transport",
        "orca_environment",
        "ssh_target",
        "remote_repo_root",
        "remote_runtime",
        "control_plane_url",
        "token_env",
        "default_generator",
        "default_verifier",
        "db_path",
        "allow_unsafe_host",
    }
    result: dict[str, NodeConfig] = {}
    for name, entry in nodes_table.items():
        if not isinstance(entry, dict):
            raise RemoteNodeError("invalid_node_config", f"[nodes.{name}] must be a table")
        _check_no_forbidden_secret_keys(entry, context=f"nodes.{name}")
        unknown = set(entry.keys()) - allowed_fields
        if unknown:
            raise RemoteNodeError(
                "invalid_node_config",
                f"Unknown keys in [nodes.{name}]: {sorted(unknown)}",
            )
        kwargs: dict[str, Any] = {"name": str(name)}
        for k, v in entry.items():
            if k == "allow_unsafe_host":
                if not isinstance(v, bool):
                    raise RemoteNodeError("invalid_node_config", f"nodes.{name}.allow_unsafe_host must be boolean")
                kwargs[k] = v
            else:
                if not isinstance(v, str):
                    raise RemoteNodeError("invalid_node_config", f"nodes.{name}.{k} must be a string")
                kwargs[k] = v
        if "transport" not in kwargs:
            raise RemoteNodeError("invalid_node_config", f"nodes.{name} missing required 'transport'")
        cfg = NodeConfig(**kwargs)
        result[cfg.name] = cfg
    return result


def save_node(cfg: NodeConfig, path: Path | None = None) -> Path:
    """Atomically save or update a node in `~/.kapi/nodes.toml` with `0o600` permissions."""
    target = Path(path).expanduser() if path is not None else default_nodes_path()
    nodes = load_nodes(target)
    nodes[cfg.name] = cfg
    _atomic_write_text(target, _render_nodes_toml(nodes), mode=0o600)
    return target


def remove_node(name: str, path: Path | None = None) -> bool:
    """Remove a node by name from `~/.kapi/nodes.toml`. Returns True if removed."""
    target = Path(path).expanduser() if path is not None else default_nodes_path()
    if not target.is_file():
        return False
    nodes = load_nodes(target)
    if name not in nodes:
        return False
    del nodes[name]
    _atomic_write_text(target, _render_nodes_toml(nodes), mode=0o600)
    return True


def get_node(name: str, path: Path | None = None) -> NodeConfig:
    """Fetch a registered node by name or raise `RemoteNodeError('node_not_found')`."""
    nodes = load_nodes(path)
    if name not in nodes:
        raise RemoteNodeError("node_not_found", f"Remote node {name!r} is not registered")
    return nodes[name]


def _adhoc_node_name(prefix: str, target: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", target).strip(".-_")[:40] or "node"
    digest = hashlib.sha256(target.encode("utf-8")).hexdigest()[:6]
    candidate = f"{prefix}-{slug}-{digest}"[:64]
    return candidate


def resolve_node_spec(
    spec: str,
    *,
    nodes_path: Path | None = None,
    remote_repo_root: str = "",
    remote_runtime: str | None = None,
    token_env: str = "",
) -> NodeConfig:
    """Resolve either a registered node name or an ad-hoc `orca:`, `ssh:`, or `http(s)://` spec."""
    raw = _reject_control_chars(spec, "node_spec").strip()
    if not raw:
        raise RemoteNodeError("invalid_node_config", "Node specification must not be empty")

    eff_runtime = remote_runtime if remote_runtime is not None else "local"

    if raw.startswith("orca:"):
        env_name = raw[len("orca:") :].strip()
        return NodeConfig(
            name=_adhoc_node_name("orca", env_name or "paired"),
            transport="orca_paired",
            orca_environment=env_name,
            remote_repo_root=remote_repo_root,
            remote_runtime=eff_runtime,
            token_env=token_env,
        )
    if raw.startswith("ssh:"):
        ssh_target = raw[len("ssh:") :].strip()
        return NodeConfig(
            name=_adhoc_node_name("ssh", ssh_target or "host"),
            transport="ssh",
            ssh_target=ssh_target,
            remote_repo_root=remote_repo_root,
            remote_runtime=eff_runtime,
            token_env=token_env,
        )
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urllib.parse.urlparse(raw)
        host_label = parsed.hostname or "http"
        return NodeConfig(
            name=_adhoc_node_name("http", host_label),
            transport="http",
            control_plane_url=raw,
            token_env=token_env or "KAPI_CONTROL_PLANE_TOKEN",
            remote_repo_root=remote_repo_root,
            remote_runtime=eff_runtime,
        )

    cfg = get_node(raw, path=nodes_path)
    updates: dict[str, Any] = {}
    if remote_repo_root:
        updates["remote_repo_root"] = remote_repo_root
    if remote_runtime is not None:
        updates["remote_runtime"] = remote_runtime
    if token_env:
        updates["token_env"] = token_env
    return replace(cfg, **updates) if updates else cfg


# ---------------------------------------------------------------------------
# 2. Read-Only Local Receipt Tracker (`~/.kapi/remote-receipts.json`)
# ---------------------------------------------------------------------------


def default_receipts_path() -> Path:
    return _legacy.home_dir() / "remote-receipts.json"


def _load_receipts_raw(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RemoteNodeError("invalid_receipts_file", f"Failed to read {path}: {exc}") from exc
    if isinstance(data, list):
        return [dict(item) for item in data if isinstance(item, dict)]
    if isinstance(data, dict) and isinstance(data.get("receipts"), list):
        return [dict(item) for item in data["receipts"] if isinstance(item, dict)]
    return []


def record_remote_receipt(receipt: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    """Atomically upsert a read-only remote submission receipt (`0o600`)."""
    target = Path(path).expanduser() if path is not None else default_receipts_path()
    entry = dict(receipt)
    now = time.time()
    entry.setdefault("recorded_at", now)
    entry["updated_at"] = now

    items = _load_receipts_raw(target)
    sub_id = str(entry.get("submission_id") or "").strip()
    gid = str(entry.get("goal_id") or entry.get("remote_goal_id") or "").strip()

    replaced = False
    for idx, existing in enumerate(items):
        ex_sub = str(existing.get("submission_id") or "").strip()
        ex_gid = str(existing.get("goal_id") or existing.get("remote_goal_id") or "").strip()
        if (sub_id and ex_sub == sub_id) or (gid and ex_gid == gid):
            merged = dict(existing)
            merged.update(entry)
            merged["recorded_at"] = existing.get("recorded_at", entry["recorded_at"])
            items[idx] = merged
            entry = merged
            replaced = True
            break
    if not replaced:
        items.append(entry)

    payload = json.dumps({"version": 1, "receipts": items}, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_text(target, payload, mode=0o600)
    return dict(entry)


def list_remote_receipts(path: Path | None = None) -> list[dict[str, Any]]:
    """List read-only remote receipts newest-first."""
    target = Path(path).expanduser() if path is not None else default_receipts_path()
    items = _load_receipts_raw(target)
    return sorted(
        items,
        key=lambda r: float(r.get("updated_at") or r.get("recorded_at") or 0.0),
        reverse=True,
    )


def get_remote_receipt(goal_or_submission_id: str, path: Path | None = None) -> dict[str, Any] | None:
    """Look up a local remote receipt by `goal_id`, `remote_goal_id`, or `submission_id`."""
    needle = str(goal_or_submission_id or "").strip()
    if not needle:
        return None
    for item in list_remote_receipts(path):
        if needle in (
            str(item.get("goal_id") or "").strip(),
            str(item.get("remote_goal_id") or "").strip(),
            str(item.get("submission_id") or "").strip(),
        ):
            return item
    return None


# ---------------------------------------------------------------------------
# 3. Exact Git Anchoring, Dirty Check & Bundle Helpers
# ---------------------------------------------------------------------------


def _run_git(
    repo_root: Path,
    *args: str,
    timeout_sec: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout_sec,
        check=False,
    )


def _safe_ref_segment(raw: str) -> str:
    cleaned = _SAFE_REF_SEG_RE.sub("-", str(raw or "").strip()).strip("-.")
    return cleaned[:96] or "default"


def _strip_git_suffix(path_str: str) -> str:
    s = path_str.rstrip("/")
    if s.lower().endswith(".git"):
        s = s[:-4]
    return s.rstrip("/")


def normalize_git_remote_url(url: str) -> str:
    """Normalize SSH / SCP / HTTPS / local Git remote URLs to a canonical identity key."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        scheme = (parsed.scheme or "").lower()
        if scheme == "file":
            resolved = _strip_git_suffix(Path(parsed.path).resolve().as_posix())
            return f"local:{resolved}"
        host = (parsed.hostname or "").lower()
        try:
            port = parsed.port
        except ValueError:
            port = None
        if (scheme, port) in (("ssh", 22), ("http", 80), ("https", 443), ("git", 9418)):
            port = None
        path_part = _strip_git_suffix(parsed.path.lstrip("/")).lower()
        host_part = f"{host}:{port}" if port else host
        return f"{host_part}/{path_part}" if path_part else host_part

    scp_match = _SCP_REMOTE_RE.match(raw)
    if scp_match and not raw.startswith(("/", "./", "../")):
        host = scp_match.group(1).lower()
        path_part = _strip_git_suffix(scp_match.group(2).lstrip("/")).lower()
        return f"{host}/{path_part}" if path_part else host

    resolved_local = _strip_git_suffix(Path(raw).expanduser().resolve().as_posix())
    return f"local:{resolved_local}"


def compute_repo_canonical_key(repo_root: Path) -> str:
    """Compute canonical repo identity: normalized `origin` URL or `root:<first_root_commit_sha>`."""
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise RemoteNodeError("repo_not_found", f"Repository directory does not exist: {root}")
    chk = _run_git(root, "rev-parse", "--is-inside-work-tree")
    if chk.returncode != 0 or chk.stdout.strip().lower() != "true":
        raise RemoteNodeError("not_a_git_repo", f"Not a Git repository: {root}")

    origin = _run_git(root, "remote", "get-url", "origin")
    if origin.returncode == 0 and origin.stdout.strip():
        return normalize_git_remote_url(origin.stdout.strip())

    roots = _run_git(root, "rev-list", "--max-parents=0", "--reverse", "HEAD")
    if roots.returncode != 0:
        raise RemoteNodeError("empty_git_repo", f"Repository has no commits: {root}")
    first_line = next((ln.strip().lower() for ln in roots.stdout.splitlines() if ln.strip()), "")
    if not _SHA40_RE.fullmatch(first_line):
        raise RemoteNodeError("empty_git_repo", f"Unable to determine root commit for {root}")
    return f"root:{first_line}"


def resolve_head_sha(repo_root: Path) -> str:
    """Resolve exact 40-hex `HEAD` commit SHA in `repo_root`."""
    root = Path(repo_root).resolve()
    proc = _run_git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if proc.returncode != 0:
        raise RemoteNodeError("invalid_head_sha", f"Cannot resolve HEAD commit in {root}: {proc.stderr.strip()}")
    sha = proc.stdout.strip().lower()
    if not _SHA40_RE.fullmatch(sha):
        raise RemoteNodeError("invalid_head_sha", f"Unexpected HEAD SHA {sha!r}")
    return sha


def _commit_exists(repo_root: Path, sha: str) -> bool:
    clean = str(sha or "").strip().lower()
    if not _SHA40_RE.fullmatch(clean):
        return False
    proc = _run_git(repo_root, "rev-parse", "--verify", "--end-of-options", f"{clean}^{{commit}}")
    return proc.returncode == 0 and proc.stdout.strip().lower() == clean


def assert_clean_worktree(repo_root: Path) -> None:
    """Fail closed with `dirty_worktree_refused` if `repo_root` has any uncommitted changes."""
    root = Path(repo_root).resolve()
    proc = _run_git(root, "status", "--porcelain")
    if proc.returncode != 0:
        raise RemoteNodeError("not_a_git_repo", f"git status failed in {root}: {proc.stderr.strip()}")
    if proc.stdout.strip():
        raise RemoteNodeError(
            "dirty_worktree_refused",
            "Local worktree has uncommitted changes; commit before submitting to a remote node",
        )


def compute_submission_digest(payload: dict[str, Any]) -> str:
    """Deterministic SHA-256 hex digest over all immutable Goal submission fields."""
    raw_conc = payload.get("max_concurrency")
    max_conc = int(raw_conc) if (raw_conc is not None and not isinstance(raw_conc, bool)) else None
    raw_scopes = payload.get("write_scopes")
    if isinstance(raw_scopes, (list, tuple, set)):
        scopes = sorted(str(s) for s in raw_scopes)
    else:
        scopes = []
    canonical = {
        "repo_canonical_key": str(payload.get("repo_canonical_key") or ""),
        "base_sha": str(payload.get("base_sha") or "").strip().lower(),
        "change": str(payload.get("change") or ""),
        "generator": str(payload.get("generator") or ""),
        "verifier": str(payload.get("verifier") or ""),
        "verifier_review": str(payload.get("verifier_review") or "milestone"),
        "budget_policy": str(payload.get("budget_policy") or "observe"),
        "remote_runtime": str(payload.get("remote_runtime") or "local"),
        "max_concurrency": max_conc,
        "verify_config": str(payload.get("verify_config") or ""),
        "test_cmd": str(payload.get("test_cmd") or ""),
        "write_scopes": scopes,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def create_git_bundle_b64(
    repo_root: Path,
    ref_or_sha: str,
    *,
    max_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
) -> str:
    """Create a standalone git bundle for `ref_or_sha` in a temp dir and return base64 text."""
    root = Path(repo_root).resolve()
    target = _reject_control_chars(str(ref_or_sha or "").strip(), "ref_or_sha")
    if not target:
        raise RemoteNodeError("invalid_bundle_ref", "ref_or_sha must not be empty")

    rev = _run_git(root, "rev-parse", "--verify", "--end-of-options", f"{target}^{{commit}}")
    if rev.returncode != 0:
        raise RemoteNodeError("base_sha_mismatch", f"Cannot resolve {target!r} in {root}: {rev.stderr.strip()}")
    resolved_sha = rev.stdout.strip().lower()

    temp_ref: str | None = None
    bundle_ref = target
    # `git bundle create` requires a ref name rather than a raw commit SHA.
    head_proc = _run_git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if head_proc.returncode == 0 and head_proc.stdout.strip().lower() == resolved_sha and target in ("HEAD", resolved_sha):
        bundle_ref = "HEAD"
    else:
        show_ref = _run_git(root, "show-ref", "--verify", "--quiet", target)
        if show_ref.returncode != 0:
            # Check if target is a local branch name
            branch_ref = f"refs/heads/{target}"
            if _run_git(root, "show-ref", "--verify", "--quiet", branch_ref).returncode == 0:
                bundle_ref = branch_ref
            else:
                temp_ref = f"refs/kapi-tmp/bundle-{secrets.token_hex(8)}"
                upd = _run_git(root, "update-ref", temp_ref, resolved_sha)
                if upd.returncode != 0:
                    raise RemoteNodeError("bundle_failed", f"Failed to create temp ref for bundle: {upd.stderr.strip()}")
                bundle_ref = temp_ref

    tmp_dir = Path(tempfile.mkdtemp(prefix="kapi-bundle-create-"))
    bundle_path = tmp_dir / "transfer.bundle"
    try:
        proc = _run_git(root, "bundle", "create", str(bundle_path), bundle_ref)
        if proc.returncode != 0 or not bundle_path.is_file():
            raise RemoteNodeError("bundle_failed", f"git bundle create failed: {proc.stderr.strip()}")
        size = bundle_path.stat().st_size
        if size > int(max_bytes):
            raise RemoteNodeError(
                "bundle_too_large",
                f"Git bundle size ({size} bytes) exceeds limit ({max_bytes} bytes)",
            )
        return base64.b64encode(bundle_path.read_bytes()).decode("ascii")
    finally:
        if temp_ref is not None:
            _run_git(root, "update-ref", "-d", temp_ref)
        try:
            bundle_path.unlink(missing_ok=True)
            tmp_dir.rmdir()
        except OSError:
            pass


def _validate_target_ref(target_ref: str) -> str:
    clean = _reject_control_chars(str(target_ref or "").strip(), "target_ref")
    if not clean.startswith("refs/") or ".." in clean or any(ch.isspace() for ch in clean):
        raise RemoteNodeError("invalid_target_ref", f"Invalid target_ref {target_ref!r}")
    return clean


def apply_git_bundle_b64(
    repo_root: Path,
    bundle_b64: str,
    *,
    expected_sha: str,
    target_ref: str,
    max_bytes: int = DEFAULT_MAX_BUNDLE_BYTES * 2,
) -> str:
    """Decode a base64 git bundle, fetch into `repo_root`, verify `expected_sha`, and update `target_ref`."""
    root = Path(repo_root).resolve()
    exp_sha = str(expected_sha or "").strip().lower()
    if not _SHA40_RE.fullmatch(exp_sha):
        raise RemoteNodeError("base_sha_mismatch", f"Invalid expected_sha: {expected_sha!r}")
    safe_ref = _validate_target_ref(target_ref)

    if not isinstance(bundle_b64, str) or not bundle_b64.strip():
        raise RemoteNodeError("invalid_bundle", "Empty bundle_b64 payload")
    try:
        raw_bytes = base64.b64decode(bundle_b64.encode("ascii"), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise RemoteNodeError("invalid_bundle", f"Malformed base64 bundle: {exc}") from exc
    if len(raw_bytes) > int(max_bytes):
        raise RemoteNodeError("bundle_too_large", f"Decoded bundle exceeds {max_bytes} bytes")

    tmp_dir = Path(tempfile.mkdtemp(prefix="kapi-bundle-apply-"))
    bundle_path = tmp_dir / "incoming.bundle"
    try:
        bundle_path.write_bytes(raw_bytes)
        heads_proc = _run_git(root, "bundle", "list-heads", str(bundle_path))
        if heads_proc.returncode != 0:
            raise RemoteNodeError("invalid_bundle", f"Invalid git bundle: {heads_proc.stderr.strip()}")

        matched_ref: str | None = None
        first_ref: str | None = None
        for line in heads_proc.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2:
                continue
            head_sha, head_ref = parts[0].lower(), parts[1].strip()
            if first_ref is None:
                first_ref = head_ref
            if head_sha == exp_sha:
                matched_ref = head_ref
                break

        fetch_src = matched_ref or first_ref
        if not fetch_src:
            raise RemoteNodeError("base_sha_mismatch", "Bundle contains no heads")

        tmp_fetch_ref = f"refs/kapi-tmp/fetch-{secrets.token_hex(8)}"
        try:
            fetch_proc = _run_git(
                root,
                "fetch",
                "--no-tags",
                str(bundle_path),
                f"+{fetch_src}:{tmp_fetch_ref}",
            )
            if fetch_proc.returncode != 0:
                raise RemoteNodeError("bundle_apply_failed", f"git fetch from bundle failed: {fetch_proc.stderr.strip()}")

            if not _commit_exists(root, exp_sha):
                raise RemoteNodeError(
                    "base_sha_mismatch",
                    f"Bundle did not provide expected commit {exp_sha}",
                )
            upd = _run_git(root, "update-ref", safe_ref, exp_sha)
            if upd.returncode != 0:
                raise RemoteNodeError("bundle_apply_failed", f"Failed to update {safe_ref}: {upd.stderr.strip()}")
            verify_ref = _run_git(root, "rev-parse", "--verify", "--end-of-options", f"{safe_ref}^{{commit}}")
            if verify_ref.returncode != 0 or verify_ref.stdout.strip().lower() != exp_sha:
                raise RemoteNodeError("base_sha_mismatch", f"Ref {safe_ref} did not resolve to {exp_sha}")
            return exp_sha
        finally:
            _run_git(root, "update-ref", "-d", tmp_fetch_ref)
    finally:
        try:
            bundle_path.unlink(missing_ok=True)
            tmp_dir.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 4. Compatibility Adapters (Parallel T1.1 store/always_on integration)
# ---------------------------------------------------------------------------


def _read_scheduler_heartbeat(db_path: Path, *, max_stale_sec: float | None = None) -> dict[str, Any]:
    """Read scheduler heartbeat via `always_on.read_scheduler_heartbeat` (with clean file fallback)."""
    reader = getattr(_always_on, "read_scheduler_heartbeat", None)
    if callable(reader):
        kwargs: dict[str, Any] = {}
        if max_stale_sec is not None:
            kwargs["max_stale_sec"] = float(max_stale_sec)
        hb = dict(reader(db_path, **kwargs))
        hb["alive"] = bool(hb.get("alive", False))
        if not hb["alive"] and not hb.get("reason"):
            hb["reason"] = "remote_scheduler_not_running"
        return hb

    # Standalone fallback when Task 1.1's always_on heartbeat helper is not merged yet.
    resolved = Path(db_path).resolve()
    hb_path = resolved.parent / f"{resolved.stem}.heartbeat.json"
    stale_limit = float(max_stale_sec) if max_stale_sec is not None else DEFAULT_HEARTBEAT_STALE_SEC
    if not hb_path.is_file():
        return {
            "alive": False,
            "reason": "remote_scheduler_not_running",
            "mode": None,
            "age_sec": None,
            "heartbeat_path": str(hb_path),
        }
    try:
        data = json.loads(hb_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "alive": False,
            "reason": "remote_scheduler_not_running",
            "mode": None,
            "age_sec": None,
            "heartbeat_path": str(hb_path),
        }
    mode = str(data.get("mode") or "")
    ts = float(data.get("updated_at") or data.get("ts") or 0.0)
    age = max(0.0, time.time() - ts) if ts > 0 else float("inf")
    if mode in ("http_only", "http-only"):
        return {
            "alive": False,
            "reason": "remote_scheduler_http_only",
            "mode": mode,
            "age_sec": age,
            "pid": data.get("pid"),
            "active_goals": data.get("active_goals", 0),
            "heartbeat_path": str(hb_path),
        }
    if age > stale_limit:
        return {
            "alive": False,
            "reason": "remote_scheduler_not_running",
            "mode": mode or "scheduler",
            "age_sec": age,
            "stale": True,
            "pid": data.get("pid"),
            "active_goals": data.get("active_goals", 0),
            "heartbeat_path": str(hb_path),
        }
    return {
        "alive": True,
        "reason": "ok",
        "mode": mode or "scheduler",
        "age_sec": age,
        "pid": data.get("pid"),
        "active_goals": data.get("active_goals", 0),
        "heartbeat_path": str(hb_path),
    }


def _check_remote_submission(
    store: Any,
    *,
    submission_id: str,
    payload_digest: str,
) -> dict[str, Any] | None:
    """Check idempotent submission record on store; raise ConflictError on digest mismatch."""
    checker = getattr(store, "check_remote_submission", None)
    if callable(checker):
        return checker(submission_id=submission_id, payload_digest=payload_digest)
    getter = getattr(store, "get_remote_submission", None)
    if callable(getter):
        existing = getter(submission_id)
        if existing is None:
            return None
        stored_digest = str(existing.get("payload_digest") or "")
        if not hmac.compare_digest(stored_digest, payload_digest):
            raise ConflictError(
                f"remote submission conflict for {submission_id!r}: payload_digest mismatch"
            )
        return existing
    return None


def _record_remote_submission(
    store: Any,
    *,
    submission_id: str,
    payload_digest: str,
    goal_id: str,
    repo_canonical_key: str,
    base_sha: str,
    change: str,
    source_node: str = "",
    transport: str = "",
) -> dict[str, Any] | None:
    """Persist remote submission record via `store.record_remote_submission` (signature-adaptive)."""
    recorder = getattr(store, "record_remote_submission", None)
    if not callable(recorder):
        return None
    full_kwargs = {
        "submission_id": submission_id,
        "payload_digest": payload_digest,
        "goal_id": goal_id,
        "repo_canonical_key": repo_canonical_key,
        "base_sha": base_sha,
        "change": change,
        "change_name": change,
        "source_node": source_node,
        "source_host": source_node,
        "transport": transport,
    }
    try:
        sig = inspect.signature(recorder)
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            call_kwargs = {
                "submission_id": submission_id,
                "payload_digest": payload_digest,
                "goal_id": goal_id,
                "repo_canonical_key": repo_canonical_key,
                "base_sha": base_sha,
                "change": change,
                "source_node": source_node,
                "transport": transport,
            }
        else:
            call_kwargs = {k: v for k, v in full_kwargs.items() if k in params}
    except (TypeError, ValueError):
        call_kwargs = {
            "submission_id": submission_id,
            "payload_digest": payload_digest,
            "goal_id": goal_id,
            "repo_canonical_key": repo_canonical_key,
            "base_sha": base_sha,
        }
    return recorder(**call_kwargs)


# ---------------------------------------------------------------------------
# 5. Destination-Side Server Handlers (`kapi remote ...` & HTTP API)
# ---------------------------------------------------------------------------


def remote_probe(
    *,
    store: KapiStore,
    repo_root: Path,
    expected_repo_key: str | None = None,
    expected_base_sha: str | None = None,
    generator: str | None = None,
    verifier: str | None = None,
    remote_runtime: str = "local",
    require_scheduler: bool = True,
    max_stale_sec: float | None = None,
) -> dict[str, Any]:
    """Destination readiness probe verifying scheduler heartbeat, repo identity, and profiles."""
    errors: list[dict[str, str]] = []
    hb = _read_scheduler_heartbeat(store.db_path, max_stale_sec=max_stale_sec)
    if require_scheduler and not hb.get("alive"):
        code = str(hb.get("reason") or "remote_scheduler_not_running")
        errors.append({"code": code, "message": f"Remote scheduler is not ready ({code})"})

    if remote_runtime not in VALID_REMOTE_RUNTIMES:
        errors.append(
            {
                "code": "invalid_remote_runtime",
                "message": f"Unsupported remote_runtime {remote_runtime!r}",
            }
        )

    root = Path(repo_root).expanduser().resolve()
    actual_repo_key: str | None = None
    base_sha_present = False
    try:
        actual_repo_key = compute_repo_canonical_key(root)
        if expected_repo_key and actual_repo_key != expected_repo_key:
            errors.append(
                {
                    "code": "repo_identity_mismatch",
                    "message": (
                        f"Destination repo canonical key {actual_repo_key!r} does not match "
                        f"expected {expected_repo_key!r}"
                    ),
                }
            )
        if expected_base_sha:
            base_sha_present = _commit_exists(root, expected_base_sha)
    except RemoteNodeError as exc:
        errors.append({"code": exc.code, "message": str(exc)})

    resolved_gen: str | None = None
    resolved_ver: str | None = None
    profile_readiness: dict[str, Any] = {}
    profiles = _router.load_goal_profiles(root) if root.is_dir() else _router.load_profiles()
    if generator or verifier:
        eff_gen = generator or ("claude" if "claude" in profiles else "deepseek")
        eff_ver = verifier or ("codex" if "codex" in profiles else "claude")
        try:
            gen_p, ver_p = _router.assert_cross_vendor(eff_gen, eff_ver, profiles)
            resolved_gen = gen_p.name
            resolved_ver = ver_p.name
            gen_issue = _router.profile_issue(gen_p, "worker")
            ver_issue = _router.profile_issue(ver_p, "worker")
            profile_readiness = {
                "cross_vendor_ok": True,
                "generator": gen_p.name,
                "verifier": ver_p.name,
                "generator_issue": gen_issue,
                "verifier_issue": ver_issue,
            }
        except (_router.CrossVendorViolationError, _router.RouterError) as exc:
            profile_readiness = {"cross_vendor_ok": False, "error": str(exc)}
            errors.append({"code": "cross_vendor_violation", "message": str(exc)})

    ready = len(errors) == 0
    return {
        "ok": ready,
        "ready": ready,
        "error": errors[0]["code"] if errors else None,
        "message": errors[0]["message"] if errors else None,
        "errors": errors,
        "kapi_version": __version__,
        "scheduler": hb,
        "repo_root": str(root),
        "repo_canonical_key": actual_repo_key,
        "base_sha_present": base_sha_present,
        "remote_runtime": remote_runtime,
        "generator": resolved_gen,
        "verifier": resolved_ver,
        "profile_readiness": profile_readiness,
    }


def remote_accept(
    *,
    store: KapiStore,
    payload: dict[str, Any],
    require_scheduler: bool = True,
    skip_preflight: bool = False,
) -> dict[str, Any]:
    """Destination idempotent Goal acceptance handler (replay-safe, SHA-verified)."""
    if not isinstance(payload, dict):
        raise RemoteNodeError("invalid_submission_payload", "Submission payload must be a JSON object")

    required = ("submission_id", "payload_digest", "repo_root", "repo_canonical_key", "base_sha", "change")
    missing = [k for k in required if not str(payload.get(k) or "").strip()]
    if missing:
        raise RemoteNodeError(
            "invalid_submission_payload",
            f"Missing required submission fields: {', '.join(missing)}",
        )

    submission_id = _reject_control_chars(str(payload["submission_id"]).strip(), "submission_id")
    if not _SUBMISSION_ID_RE.fullmatch(submission_id):
        raise RemoteNodeError("invalid_submission_payload", f"Invalid submission_id: {submission_id!r}")
    supplied_digest = str(payload["payload_digest"]).strip().lower()
    base_sha = str(payload["base_sha"]).strip().lower()
    if not _SHA40_RE.fullmatch(base_sha):
        raise RemoteNodeError("base_sha_mismatch", f"Invalid base_sha: {base_sha!r}")

    expected_digest = compute_submission_digest(payload)
    if not hmac.compare_digest(expected_digest, supplied_digest):
        raise RemoteNodeError(
            "payload_digest_mismatch",
            "Submitted payload_digest does not match canonical payload digest",
        )

    # Serialize concurrent remote_accept calls per DB to prevent TOCTOU double-create & orphan goals
    with _remote_submit_lock(store.db_path):
        # Idempotency check INSIDE lock BEFORE launching or mutating Git state
        existing = _check_remote_submission(
            store,
            submission_id=submission_id,
            payload_digest=expected_digest,
        )
        if existing is not None:
            existing_gid = str(existing.get("goal_id") or "")
            existing_goal = None
            if existing_gid:
                try:
                    existing_goal = store.get_goal(existing_gid)
                except NotFoundError:
                    existing_goal = None
            return {
                "ok": True,
                "replayed": True,
                "submission_id": submission_id,
                "payload_digest": expected_digest,
                "goal_id": existing_gid,
                "accepted_sha": str(existing.get("base_sha") or base_sha),
                "goal": existing_goal,
            }

        if require_scheduler:
            hb = _read_scheduler_heartbeat(store.db_path)
            if not hb.get("alive"):
                code = str(hb.get("reason") or "remote_scheduler_not_running")
                raise RemoteNodeError(code, f"Remote scheduler is not running ({code})")

        repo_root = Path(_reject_control_chars(str(payload["repo_root"]).strip(), "repo_root")).expanduser().resolve()
        expected_repo_key = str(payload["repo_canonical_key"]).strip()
        actual_repo_key = compute_repo_canonical_key(repo_root)
        if actual_repo_key != expected_repo_key:
            raise RemoteNodeError(
                "repo_identity_mismatch",
                f"Destination repo key {actual_repo_key!r} does not match submitted key {expected_repo_key!r}",
            )

        target_ref = f"refs/kapi-remote-base/{_safe_ref_segment(submission_id)}"
        created_target_ref = False
        created_goal_id: str | None = None
        try:
            if not _commit_exists(repo_root, base_sha):
                transfer_ref = str(payload.get("transfer_ref") or "").strip()
                if transfer_ref:
                    if not transfer_ref.startswith("refs/kapi-transfer/") or ".." in transfer_ref:
                        raise RemoteNodeError("invalid_transfer_ref", f"Invalid transfer_ref: {transfer_ref!r}")
                    _run_git(repo_root, "fetch", "--no-tags", "origin", f"+{transfer_ref}:{target_ref}")
                    created_target_ref = True

            if not _commit_exists(repo_root, base_sha):
                bundle_b64 = payload.get("bundle_b64")
                if bundle_b64:
                    apply_git_bundle_b64(
                        repo_root,
                        str(bundle_b64),
                        expected_sha=base_sha,
                        target_ref=target_ref,
                    )
                    created_target_ref = True

            if not _commit_exists(repo_root, base_sha):
                raise RemoteNodeError(
                    "base_sha_mismatch",
                    f"Commit {base_sha} is not present on destination repository {repo_root}",
                )

            upd = _run_git(repo_root, "update-ref", target_ref, base_sha)
            if upd.returncode != 0:
                raise RemoteNodeError("base_sha_mismatch", f"Failed to pin {target_ref} to {base_sha}: {upd.stderr.strip()}")
            created_target_ref = True

            change = _reject_control_chars(str(payload["change"]).strip(), "change")
            # If the destination mirror is clean and behind base_sha (fast-forward only) while missing the
            # newly committed OpenSpec change directory, fast-forward cleanly so from_spec sees the exact snapshot.
            if not (repo_root / "openspec" / "changes" / change).is_dir():
                st = _run_git(repo_root, "status", "--porcelain")
                if st.returncode == 0 and not st.stdout.strip():
                    anc = _run_git(repo_root, "merge-base", "--is-ancestor", "HEAD", base_sha)
                    if anc.returncode == 0:
                        _run_git(repo_root, "merge", "--ff-only", base_sha)

            remote_runtime = str(payload.get("remote_runtime") or "local").strip()
            if remote_runtime not in VALID_REMOTE_RUNTIMES:
                raise RemoteNodeError("invalid_remote_runtime", f"Unsupported remote_runtime {remote_runtime!r}")

            raw_scopes = payload.get("write_scopes")
            write_scopes = [str(s) for s in raw_scopes] if (isinstance(raw_scopes, list) and raw_scopes) else None
            raw_conc = payload.get("max_concurrency")
            max_concurrency = int(raw_conc) if (raw_conc is not None and not isinstance(raw_conc, bool)) else None

            launched = _from_spec.launch_from_spec(
                repo_root=repo_root,
                change=change,
                base_branch=target_ref,
                verify_config_rel=str(payload["verify_config"]).strip() if payload.get("verify_config") else None,
                test_cmd=str(payload["test_cmd"]).strip() if payload.get("test_cmd") else None,
                write_scopes=write_scopes,
                generator=str(payload["generator"]).strip() if payload.get("generator") else None,
                verifier=str(payload["verifier"]).strip() if payload.get("verifier") else None,
                verifier_review=str(payload.get("verifier_review") or "milestone").strip(),
                budget_policy=str(payload.get("budget_policy") or "observe").strip(),
                execution_runtime=remote_runtime,
                max_concurrency=max_concurrency,
                yes=True,
                db_path=store.db_path,
                request_id=f"remote-{submission_id}",
                skip_preflight=skip_preflight,
            )
            if not launched.get("ok"):
                raise RemoteNodeError(
                    str(launched.get("error") or "launch_failed"),
                    str(launched.get("message") or "Destination launch_from_spec failed"),
                    details={"launch": launched},
                )

            goal = launched["goal"]
            goal_id = str(goal["goal_id"])
            created_goal_id = goal_id
            rec = _record_remote_submission(
                store,
                submission_id=submission_id,
                payload_digest=expected_digest,
                goal_id=goal_id,
                repo_canonical_key=actual_repo_key,
                base_sha=base_sha,
                change=change,
                source_node=str(payload.get("source_node") or payload.get("transport") or "remote-client").strip() or "remote-client",
                transport=str(payload.get("transport") or ""),
            )
            return {
                "ok": True,
                "replayed": bool((rec or {}).get("replayed", False)),
                "submission_id": submission_id,
                "payload_digest": expected_digest,
                "goal_id": goal_id,
                "accepted_sha": base_sha,
                "goal": goal,
            }
        except Exception:
            if created_goal_id:
                try:
                    cur_g = store.get_goal(created_goal_id)
                    if cur_g["phase"] not in ("verified", "aborted"):
                        store.update_goal_phase(
                            created_goal_id,
                            expected_revision=int(cur_g["revision"]),
                            phase="aborted",
                            blocked_code="remote_accept_rollback",
                            blocked_message="Aborted orphan goal after remote_accept failure",
                        )
                except Exception:
                    pass
            if created_target_ref:
                _run_git(repo_root, "update-ref", "-d", target_ref)
            raise


def remote_status(*, store: KapiStore, goal_id: str) -> dict[str, Any]:
    """Return authoritative Goal status, latest checkpoint, task counts, and scheduler health."""
    goal = store.get_goal(goal_id)
    tasks = store.list_tasks(goal_id)
    counts: dict[str, int] = {}
    for t in tasks:
        st = str(t.get("status") or "unknown")
        counts[st] = counts.get(st, 0) + 1
    snap = store.get_budget_snapshot(goal_id)
    latest_cp = (
        store.get_latest_checkpoint(goal_id)
        if hasattr(store, "get_latest_checkpoint")
        else (store.list_checkpoints(goal_id)[-1] if store.list_checkpoints(goal_id) else None)
    )
    hb = _read_scheduler_heartbeat(store.db_path)
    return {
        "ok": True,
        "goal_id": goal["goal_id"],
        "title": goal.get("title"),
        "phase": goal.get("phase"),
        "revision": goal.get("revision"),
        "goal_branch": goal.get("goal_branch"),
        "base_branch": goal.get("base_branch"),
        "blocked_code": goal.get("blocked_code"),
        "blocked_message": goal.get("blocked_message"),
        "rounds_completed": goal.get("rounds_completed"),
        "max_rounds": goal.get("max_rounds"),
        "best_checkpoint_id": goal.get("best_checkpoint_id"),
        "latest_checkpoint": (
            {
                "checkpoint_id": latest_cp.get("checkpoint_id"),
                "commit_sha": latest_cp.get("commit_sha"),
                "created_at": latest_cp.get("created_at"),
            }
            if latest_cp
            else None
        ),
        "tasks_total": len(tasks),
        "tasks_summary": counts,
        "budget": {
            "total_used_usd": snap.total_used_usd,
            "total_budget_usd": snap.total_budget_usd,
            "today_used_usd": snap.today_used_usd,
            "daily_used_usd": snap.today_used_usd,
            "daily_budget_usd": snap.daily_budget_usd,
        },
        "scheduler": hb,
        "goal": goal,
    }


def remote_cancel(
    *,
    store: KapiStore,
    goal_id: str,
    expected_revision: int,
    reason: str = "remote_cancel",
) -> dict[str, Any]:
    """Pause/cancel a remote Goal with strict compare-and-set revision check."""
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
        raise RemoteNodeError("invalid_revision", "expected_revision must be an integer")
    updated = store.update_goal_phase(
        goal_id,
        expected_revision=expected_revision,
        phase="paused",
        blocked_code="remote_cancel",
        blocked_message=str(reason or "remote_cancel")[:300],
    )
    return {
        "ok": True,
        "goal_id": updated["goal_id"],
        "phase": updated["phase"],
        "revision": updated["revision"],
        "goal": updated,
    }


def remote_export_bundle(
    *,
    store: KapiStore,
    goal_id: str,
    max_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
) -> dict[str, Any]:
    """Export base64 git bundle of a Goal's verified checkpoint or `goal_branch` tip."""
    goal = store.get_goal(goal_id)
    repo_root = Path(goal["repo_root"]).expanduser().resolve()
    goal_branch = str(goal.get("goal_branch") or "").strip()
    latest_cp = (
        store.get_latest_checkpoint(goal_id)
        if hasattr(store, "get_latest_checkpoint")
        else (store.list_checkpoints(goal_id)[-1] if store.list_checkpoints(goal_id) else None)
    )

    commit_sha = ""
    bundle_source = ""
    verified = False
    if latest_cp and latest_cp.get("commit_sha"):
        cp_sha = str(latest_cp["commit_sha"]).strip().lower()
        if _commit_exists(repo_root, cp_sha):
            commit_sha = cp_sha
            bundle_source = cp_sha
            verified = True
    if not commit_sha and goal_branch:
        rev = _run_git(repo_root, "rev-parse", "--verify", "--end-of-options", f"{goal_branch}^{{commit}}")
        if rev.returncode == 0:
            tip = rev.stdout.strip().lower()
            if _SHA40_RE.fullmatch(tip):
                commit_sha = tip
                bundle_source = goal_branch
    if not commit_sha:
        raise RemoteNodeError(
            "no_exportable_commit",
            f"Goal {goal_id} has neither a verified checkpoint nor an existing goal_branch commit",
        )

    bundle_b64 = create_git_bundle_b64(repo_root, bundle_source, max_bytes=max_bytes)
    return {
        "ok": True,
        "goal_id": goal["goal_id"],
        "phase": goal.get("phase"),
        "goal_branch": goal_branch,
        "commit_sha": commit_sha,
        "verified": verified,
        "checkpoint_id": latest_cp.get("checkpoint_id") if latest_cp else None,
        "bundle_b64": bundle_b64,
    }


def remote_decisions(
    *,
    store: KapiStore,
    include_delivered: bool = True,
    goal_id: str | None = None,
) -> dict[str, Any]:
    """Destination handler projecting this node's authoritative store into Hub inbox items."""
    from . import hub as _hub

    return _hub.collect_inbox(
        local_stores=[store.db_path],
        include_remote=False,
        include_delivered=bool(include_delivered),
        goal_id=goal_id,
    )


def remote_decide(
    *,
    store: KapiStore,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Destination handler executing an authoritative CAS Hub decision on this node's store."""
    if not isinstance(payload, dict):
        raise RemoteNodeError("invalid_decision_payload", "Decision payload must be a JSON object")
    from . import hub as _hub

    return _hub.execute_hub_decision(
        item_id=payload.get("item_id"),
        node_id="local",
        db_path=store.db_path,
        goal_id=str(payload.get("goal_id") or ""),
        decision_id=payload.get("decision_id"),
        decision=str(payload.get("decision") or ""),
        expected_revision=payload.get("expected_revision"),  # type: ignore[arg-type]
        facts_digest=payload.get("facts_digest"),
        idempotency_key=payload.get("idempotency_key"),  # type: ignore[arg-type]
        add_total_budget_usd=payload.get("add_total_budget_usd"),
        add_daily_budget_usd=payload.get("add_daily_budget_usd"),
        add_max_rounds=payload.get("add_max_rounds"),
        retry_failed_tasks=payload.get("retry_failed_tasks", False),
        resume_goal=payload.get("resume_goal", True),
        note=str(payload.get("note") or ""),
        caller_host=str(payload.get("caller_host") or "hub"),
    )


# ---------------------------------------------------------------------------
# 6. 6-Verb RemoteNodeTransport ABC + 3 Transports + High-Level Orchestrators
# ---------------------------------------------------------------------------


def _prepare_repo_sync(
    repo_root: Path,
    base_sha: str,
    submission_id: str,
    *,
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
) -> dict[str, Any]:
    """Sync exact `base_sha` via shared `origin` transfer ref when possible, else base64 git bundle."""
    root = Path(repo_root).resolve()
    sha = str(base_sha or "").strip().lower()
    if not _commit_exists(root, sha):
        raise RemoteNodeError("base_sha_mismatch", f"Commit {sha!r} not found in local repo {root}")

    transfer_ref = f"refs/kapi-transfer/{_safe_ref_segment(submission_id)}"
    origin = _run_git(root, "remote", "get-url", "origin")
    if origin.returncode == 0 and origin.stdout.strip():
        push = _run_git(root, "push", "--no-verify", "origin", f"{sha}:{transfer_ref}")
        if push.returncode == 0:
            return {
                "method": "transfer_ref",
                "transfer_ref": transfer_ref,
                "bundle_b64": None,
                "base_sha": sha,
            }

    bundle_b64 = create_git_bundle_b64(root, sha, max_bytes=max_bundle_bytes)
    return {
        "method": "bundle",
        "transfer_ref": None,
        "bundle_b64": bundle_b64,
        "base_sha": sha,
    }


def _apply_fetched_result(
    *,
    node: NodeConfig,
    remote_goal_id: str,
    local_repo: Path,
    expected_sha: str,
    goal_branch: str = "",
    bundle_b64: str | None = None,
    phase: str | None = None,
    verified: bool = False,
) -> dict[str, Any]:
    """Fetch remote result into `refs/kapi-remote/<node>/<goal_id>` with strict SHA verification."""
    root = Path(local_repo).resolve()
    exp_sha = str(expected_sha or "").strip().lower()
    if not _SHA40_RE.fullmatch(exp_sha):
        raise RemoteNodeError("result_sha_mismatch", f"Remote returned invalid commit SHA: {expected_sha!r}")

    local_ref = f"refs/kapi-remote/{_safe_ref_segment(node.name)}/{_safe_ref_segment(remote_goal_id)}"
    method = "already_present"

    if bundle_b64:
        try:
            apply_git_bundle_b64(root, bundle_b64, expected_sha=exp_sha, target_ref=local_ref)
        except RemoteNodeError as exc:
            if exc.code == "base_sha_mismatch":
                raise RemoteNodeError("result_sha_mismatch", str(exc)) from exc
            raise
        method = "bundle"
    else:
        if not _commit_exists(root, exp_sha):
            if goal_branch:
                _run_git(root, "fetch", "--no-tags", "origin", f"+{goal_branch}:{local_ref}")
                method = "origin_fetch"
        if not _commit_exists(root, exp_sha):
            raise RemoteNodeError(
                "result_sha_mismatch",
                f"Expected remote result commit {exp_sha} could not be fetched into {root}",
            )
        upd = _run_git(root, "update-ref", local_ref, exp_sha)
        if upd.returncode != 0:
            raise RemoteNodeError("transport_failed", f"Failed to update {local_ref}: {upd.stderr.strip()}")

    verify = _run_git(root, "rev-parse", "--verify", "--end-of-options", f"{local_ref}^{{commit}}")
    actual_sha = verify.stdout.strip().lower() if verify.returncode == 0 else ""
    if actual_sha != exp_sha:
        raise RemoteNodeError(
            "result_sha_mismatch",
            f"Fetched ref {local_ref} resolved to {actual_sha!r}, expected {exp_sha!r}",
        )

    return {
        "ok": True,
        "node": node.name,
        "goal_id": remote_goal_id,
        "local_ref": local_ref,
        "commit_sha": exp_sha,
        "goal_branch": goal_branch,
        "phase": phase,
        "verified": verified,
        "method": method,
    }


def _parse_json_stdout(stdout: str, stderr: str, *, context: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        raise RemoteNodeError("transport_failed", f"{context} returned empty output: {stderr.strip()[:240]}")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Handle leading non-JSON banner lines by trying the last JSON object line
        parsed = None
        for line in reversed(text.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = json.loads(s)
                    break
                except json.JSONDecodeError:
                    continue
        if parsed is None:
            raise RemoteNodeError(
                "transport_failed",
                f"{context} returned non-JSON output: {text[:240]}",
            )
    if not isinstance(parsed, dict):
        raise RemoteNodeError("transport_failed", f"{context} expected JSON object, got {type(parsed).__name__}")
    return parsed


def _unwrap_transport_error(data: dict[str, Any], *, allow_not_ready: bool = False) -> dict[str, Any]:
    if allow_not_ready:
        return data
    if data.get("ok") is False:
        code = str(data.get("error") or data.get("code") or "transport_failed")
        msg = str(data.get("message") or code)
        if code == "conflict":
            raise ConflictError(msg)
        raise RemoteNodeError(code, msg, details=data)
    return data


class RemoteNodeTransport(ABC):
    """6-verb abstract transport contract for cross-node Goal execution."""

    def __init__(self, node: NodeConfig) -> None:
        self.node = node

    @abstractmethod
    def probe(self, repo_ctx: dict[str, Any]) -> dict[str, Any]:
        """Probe remote scheduler liveness, repo canonical key, and profile readiness."""

    def sync_repo(self, repo_root: Path, base_sha: str, submission_id: str) -> dict[str, Any]:
        """Prepare exact `base_sha` transfer via shared remote or standalone git bundle."""
        return _prepare_repo_sync(repo_root, base_sha, submission_id)

    @abstractmethod
    def submit_goal(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Submit an idempotent Goal payload to the remote node."""

    @abstractmethod
    def status(self, remote_goal_id: str) -> dict[str, Any]:
        """Query authoritative Goal status on the remote node."""

    @abstractmethod
    def cancel(self, remote_goal_id: str, expected_revision: int, reason: str = "remote_cancel") -> dict[str, Any]:
        """Pause/cancel a remote Goal with compare-and-set revision fencing."""

    @abstractmethod
    def fetch_result(self, remote_goal_id: str, local_repo: Path) -> dict[str, Any]:
        """Fetch and SHA-verify a remote Goal's result commit into `local_repo`."""

    def list_decisions(
        self,
        *,
        include_delivered: bool = True,
        goal_id: str | None = None,
    ) -> dict[str, Any]:
        """List actionable Hub decision items from this remote node."""
        raise NotImplementedError("list_decisions is not implemented by this transport")

    def get_decision(
        self,
        item_id: str,
        *,
        include_delivered: bool = True,
    ) -> dict[str, Any]:
        """Fetch a single Hub decision item from this remote node."""
        needle = str(item_id or "").strip()
        alt = (
            "local:" + needle[len(f"{self.node.name}:") :]
            if needle.startswith(f"{self.node.name}:")
            else needle
        )
        listing = self.list_decisions(include_delivered=include_delivered)
        for item in listing.get("items") or []:
            if isinstance(item, dict) and str(item.get("item_id") or "") in (needle, alt):
                return {"ok": True, "item": item}
        raise NotFoundError(f"remote decision item not found: {item_id}")

    def decide_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute an owner-routed CAS decision on this remote node."""
        raise NotImplementedError("decide_decision is not implemented by this transport")


class OrcaPairedTransport(RemoteNodeTransport):
    """Transport #1: invoke destination `kapi remote ...` over an Orca paired server."""

    def __init__(
        self,
        node: NodeConfig,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        orca_bin: str | None = None,
        timeout_sec: float = 60.0,
    ) -> None:
        if node.transport != "orca_paired":
            raise RemoteNodeError("invalid_node_config", f"OrcaPairedTransport requires transport='orca_paired'")
        super().__init__(node)
        self.runner = runner
        self.orca_bin = orca_bin or _orca_client.resolve_orca_executable()
        self.timeout_sec = float(timeout_sec)

    def _verify_paired_environment(self) -> dict[str, Any]:
        cmd = [self.orca_bin, "environment", "list", "--json"]
        try:
            proc = self.runner(
                cmd,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=self.timeout_sec,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RemoteNodeError("transport_failed", f"Failed to list Orca environments: {exc}") from exc

        if proc.returncode != 0:
            raise RemoteNodeError(
                "transport_failed",
                f"orca environment list failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:240]}",
            )
        try:
            parsed = json.loads((proc.stdout or "").strip() or "{}")
        except json.JSONDecodeError as exc:
            raise RemoteNodeError("transport_failed", f"Invalid JSON from orca environment list: {exc}") from exc

        envs: list[Any]
        if isinstance(parsed, list):
            envs = parsed
        elif isinstance(parsed, dict):
            container = parsed.get("result") if isinstance(parsed.get("result"), dict) else parsed
            envs = list(
                container.get("environments")
                or container.get("data")
                or container.get("items")
                or parsed.get("environments")
                or parsed.get("data")
                or parsed.get("items")
                or []
            )
        else:
            envs = []

        target = self.node.orca_environment
        for entry in envs:
            if not isinstance(entry, dict):
                continue
            identifiers = {
                str(entry.get("name") or "").strip(),
                str(entry.get("id") or "").strip(),
                str(entry.get("slug") or "").strip(),
                str(entry.get("environment") or "").strip(),
            }
            if target in identifiers:
                if entry.get("connected") is False or entry.get("online") is False or str(entry.get("status") or "").lower() in ("offline", "disconnected"):
                    raise RemoteNodeError(
                        "paired_environment_offline",
                        f"Orca paired environment {target!r} is offline/disconnected",
                    )
                return entry
        raise RemoteNodeError(
            "paired_environment_not_found",
            f"Orca paired environment {target!r} not found in `orca environment list`",
        )

    def _invoke_remote(
        self,
        subcommand: str,
        payload: dict[str, Any],
        *,
        allow_not_ready: bool = False,
    ) -> dict[str, Any]:
        self._verify_paired_environment()
        remote_argv = ["kapi"]
        if self.node.db_path:
            remote_argv.extend(["--db", self.node.db_path])
        remote_argv.extend(["remote", subcommand, "--json"])

        stdin_json = json.dumps(payload, ensure_ascii=True)
        payload_b64 = base64.b64encode(stdin_json.encode("utf-8")).decode("ascii")
        # Pass payload self-contained into remote PTY via `exec python3 -c` so the login shell
        # process is replaced (required for `orca terminal wait --for exit` to terminate promptly),
        # and build the sentinel strings via concatenation so PTY command echo never matches them.
        b_mid = len(_ORCA_SENTINEL_BEGIN) // 2
        e_mid = len(_ORCA_SENTINEL_END) // 2
        b_expr = f"{_ORCA_SENTINEL_BEGIN[:b_mid]!r}+{_ORCA_SENTINEL_BEGIN[b_mid:]!r}"
        e_expr = f"{_ORCA_SENTINEL_END[:e_mid]!r}+{_ORCA_SENTINEL_END[e_mid:]!r}"
        py_wrapper = (
            "import base64,json,subprocess,sys;"
            f"argv={json.dumps(remote_argv, ensure_ascii=True)};"
            f"data=base64.b64decode({payload_b64!r});"
            "p=subprocess.run(argv,input=data,capture_output=True);"
            f"sys.stdout.write('\\n'+({b_expr})+p.stdout.decode('utf-8','replace').strip()+({e_expr})+'\\n');"
            "sys.stdout.flush();"
            "sys.exit(p.returncode)"
        )
        remote_cmd = f"exec {shlex.join(['python3', '-c', py_wrapper])}"
        cmd = [
            self.orca_bin,
            "terminal",
            "create",
            "--environment",
            self.node.orca_environment,
            "--title",
            f"Kapi Remote: {subcommand}",
            "--json",
            "--command",
            remote_cmd,
        ]
        try:
            proc = self.runner(
                cmd,
                input=stdin_json,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=self.timeout_sec,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RemoteNodeError("transport_failed", f"Orca remote invocation failed: {exc}") from exc

        parsed = _parse_json_stdout(proc.stdout, proc.stderr, context=f"orca remote {subcommand}")

        # Real Orca `terminal create --json` is asynchronous and returns `result.terminal.handle`.
        # Complete the deterministic wait -> read -> sentinel-extract -> close lifecycle.
        res_obj = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
        term_obj = res_obj.get("terminal") if isinstance(res_obj.get("terminal"), dict) else {}
        term_handle = str(term_obj.get("handle") or "").strip()
        if term_handle:
            wait_ms = max(5000, int(self.timeout_sec * 1000))
            try:
                wait_cmd = [
                    self.orca_bin,
                    "terminal",
                    "wait",
                    "--environment",
                    self.node.orca_environment,
                    "--terminal",
                    term_handle,
                    "--for",
                    "exit",
                    "--timeout-ms",
                    str(wait_ms),
                    "--json",
                ]
                w_proc = self.runner(
                    wait_cmd,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=self.timeout_sec + 5.0,
                    check=False,
                )
                if w_proc.returncode != 0:
                    raise RemoteNodeError(
                        "transport_failed",
                        f"orca terminal wait failed (rc={w_proc.returncode}): {(w_proc.stderr or w_proc.stdout).strip()[:240]}",
                    )
                read_cmd = [
                    self.orca_bin,
                    "terminal",
                    "read",
                    "--environment",
                    self.node.orca_environment,
                    "--terminal",
                    term_handle,
                    "--limit",
                    "500",
                    "--json",
                ]
                r_proc = self.runner(
                    read_cmd,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=30.0,
                    check=False,
                )
                if r_proc.returncode != 0:
                    raise RemoteNodeError(
                        "transport_failed",
                        f"orca terminal read failed (rc={r_proc.returncode}): {(r_proc.stderr or r_proc.stdout).strip()[:240]}",
                    )
                r_parsed = _parse_json_stdout(r_proc.stdout, r_proc.stderr, context=f"orca terminal read {subcommand}")
                r_res = r_parsed.get("result") if isinstance(r_parsed.get("result"), dict) else r_parsed
                r_term = r_res.get("terminal") if isinstance(r_res.get("terminal"), dict) else {}
                tail_lines = r_term.get("tail") if isinstance(r_term.get("tail"), list) else []
                joined = "".join(str(ln) for ln in tail_lines)
                s_idx = joined.rfind(_ORCA_SENTINEL_BEGIN)
                e_idx = joined.rfind(_ORCA_SENTINEL_END)
                if s_idx == -1 or e_idx == -1 or e_idx <= s_idx:
                    raise RemoteNodeError(
                        "transport_failed",
                        f"orca remote {subcommand} produced no structured sentinel payload in terminal output",
                    )
                inner_raw = joined[s_idx + len(_ORCA_SENTINEL_BEGIN) : e_idx].strip()
                parsed = _parse_json_stdout(inner_raw, "", context=f"orca remote {subcommand} inner")
                if not parsed.get("ok", True) and not (allow_not_ready and "ready" in parsed):
                    code = str(parsed.get("error") or parsed.get("code") or "transport_failed")
                    msg = str(parsed.get("message") or f"orca remote {subcommand} failed")
                    if code == "conflict":
                        raise ConflictError(msg)
                    raise RemoteNodeError(code, msg, details=parsed)
                return _unwrap_transport_error(parsed, allow_not_ready=allow_not_ready)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RemoteNodeError(
                    "transport_failed",
                    f"orca terminal {subcommand} wait/read failed: {exc}",
                ) from exc
            finally:
                try:
                    self.runner(
                        [
                            self.orca_bin,
                            "terminal",
                            "close",
                            "--environment",
                            self.node.orca_environment,
                            "--terminal",
                            term_handle,
                            "--json",
                        ],
                        capture_output=True,
                        text=True,
                        errors="replace",
                        timeout=10.0,
                        check=False,
                    )
                except Exception:
                    pass

        # Fallback for direct-JSON mock runners in unit tests
        for key in ("output", "stdout"):
            nested = parsed.get(key)
            if isinstance(nested, str) and nested.strip().startswith("{"):
                try:
                    inner = json.loads(nested)
                    if isinstance(inner, dict):
                        parsed = inner
                        break
                except json.JSONDecodeError:
                    pass
        if isinstance(parsed.get("result"), dict) and "ok" not in parsed:
            parsed = parsed["result"]

        if proc.returncode != 0 and not (allow_not_ready and "ready" in parsed):
            code = str(parsed.get("error") or parsed.get("code") or "transport_failed")
            msg = str(parsed.get("message") or proc.stderr.strip() or f"orca exited with {proc.returncode}")
            if code == "conflict":
                raise ConflictError(msg)
            raise RemoteNodeError(code, msg, details=parsed)
        return _unwrap_transport_error(parsed, allow_not_ready=allow_not_ready)

    def probe(self, repo_ctx: dict[str, Any]) -> dict[str, Any]:
        req = dict(repo_ctx)
        if not req.get("repo_root") and self.node.remote_repo_root:
            req["repo_root"] = self.node.remote_repo_root
        req.setdefault("remote_runtime", self.node.remote_runtime)
        return self._invoke_remote("probe", req, allow_not_ready=True)

    def submit_goal(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._invoke_remote("accept", payload)

    def status(self, remote_goal_id: str) -> dict[str, Any]:
        return self._invoke_remote("status", {"goal_id": remote_goal_id})

    def cancel(
        self,
        remote_goal_id: str,
        expected_revision: int,
        reason: str = "remote_cancel",
    ) -> dict[str, Any]:
        return self._invoke_remote(
            "cancel",
            {
                "goal_id": remote_goal_id,
                "expected_revision": int(expected_revision),
                "reason": reason,
            },
        )

    def fetch_result(self, remote_goal_id: str, local_repo: Path) -> dict[str, Any]:
        exported = self._invoke_remote("export-bundle", {"goal_id": remote_goal_id})
        return _apply_fetched_result(
            node=self.node,
            remote_goal_id=remote_goal_id,
            local_repo=local_repo,
            expected_sha=str(exported.get("commit_sha") or ""),
            goal_branch=str(exported.get("goal_branch") or ""),
            bundle_b64=exported.get("bundle_b64"),
            phase=exported.get("phase"),
            verified=bool(exported.get("verified", False)),
        )

    def list_decisions(
        self,
        *,
        include_delivered: bool = True,
        goal_id: str | None = None,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {"include_delivered": bool(include_delivered)}
        if goal_id:
            req["goal_id"] = str(goal_id)
        return self._invoke_remote("decisions", req)

    def get_decision(
        self,
        item_id: str,
        *,
        include_delivered: bool = True,
    ) -> dict[str, Any]:
        return super().get_decision(item_id, include_delivered=include_delivered)

    def decide_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._invoke_remote("decide", dict(payload))


class SshTransport(RemoteNodeTransport):
    """Transport #2: invoke destination `kapi remote ...` over OpenSSH with JSON on stdin."""

    def __init__(
        self,
        node: NodeConfig,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        ssh_bin: str = "ssh",
        timeout_sec: float = 60.0,
    ) -> None:
        if node.transport != "ssh":
            raise RemoteNodeError("invalid_node_config", "SshTransport requires transport='ssh'")
        super().__init__(node)
        self.runner = runner
        self.ssh_bin = ssh_bin
        self.timeout_sec = float(timeout_sec)

    def _invoke_remote(
        self,
        subcommand: str,
        payload: dict[str, Any],
        *,
        allow_not_ready: bool = False,
    ) -> dict[str, Any]:
        remote_argv = ["kapi"]
        if self.node.db_path:
            remote_argv.extend(["--db", self.node.db_path])
        remote_argv.extend(["remote", subcommand, "--json"])
        cmd = [
            self.ssh_bin,
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "--",
            self.node.ssh_target,
            shlex.join(remote_argv),
        ]

        stdin_json = json.dumps(payload, ensure_ascii=True)
        try:
            proc = self.runner(
                cmd,
                input=stdin_json,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=self.timeout_sec,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RemoteNodeError("transport_failed", f"SSH invocation failed: {exc}") from exc

        if proc.returncode != 0 and not (proc.stdout or "").strip():
            raise RemoteNodeError(
                "transport_failed",
                f"ssh exited with {proc.returncode}: {(proc.stderr or '').strip()[:240]}",
            )
        parsed = _parse_json_stdout(proc.stdout, proc.stderr, context=f"ssh remote {subcommand}")
        if proc.returncode != 0 and not (allow_not_ready and "ready" in parsed):
            code = str(parsed.get("error") or parsed.get("code") or "transport_failed")
            msg = str(parsed.get("message") or proc.stderr.strip() or f"ssh exited with {proc.returncode}")
            if code == "conflict":
                raise ConflictError(msg)
            raise RemoteNodeError(code, msg, details=parsed)
        return _unwrap_transport_error(parsed, allow_not_ready=allow_not_ready)

    def probe(self, repo_ctx: dict[str, Any]) -> dict[str, Any]:
        req = dict(repo_ctx)
        if not req.get("repo_root") and self.node.remote_repo_root:
            req["repo_root"] = self.node.remote_repo_root
        req.setdefault("remote_runtime", self.node.remote_runtime)
        return self._invoke_remote("probe", req, allow_not_ready=True)

    def submit_goal(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._invoke_remote("accept", payload)

    def status(self, remote_goal_id: str) -> dict[str, Any]:
        return self._invoke_remote("status", {"goal_id": remote_goal_id})

    def cancel(
        self,
        remote_goal_id: str,
        expected_revision: int,
        reason: str = "remote_cancel",
    ) -> dict[str, Any]:
        return self._invoke_remote(
            "cancel",
            {
                "goal_id": remote_goal_id,
                "expected_revision": int(expected_revision),
                "reason": reason,
            },
        )

    def fetch_result(self, remote_goal_id: str, local_repo: Path) -> dict[str, Any]:
        exported = self._invoke_remote("export-bundle", {"goal_id": remote_goal_id})
        return _apply_fetched_result(
            node=self.node,
            remote_goal_id=remote_goal_id,
            local_repo=local_repo,
            expected_sha=str(exported.get("commit_sha") or ""),
            goal_branch=str(exported.get("goal_branch") or ""),
            bundle_b64=exported.get("bundle_b64"),
            phase=exported.get("phase"),
            verified=bool(exported.get("verified", False)),
        )

    def list_decisions(
        self,
        *,
        include_delivered: bool = True,
        goal_id: str | None = None,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {"include_delivered": bool(include_delivered)}
        if goal_id:
            req["goal_id"] = str(goal_id)
        return self._invoke_remote("decisions", req)

    def get_decision(
        self,
        item_id: str,
        *,
        include_delivered: bool = True,
    ) -> dict[str, Any]:
        return super().get_decision(item_id, include_delivered=include_delivered)

    def decide_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._invoke_remote("decide", dict(payload))


class KapiHttpTransport(RemoteNodeTransport):
    """Transport #3: talk directly to an authenticated `kapi serve` HTTP Control Plane."""

    def __init__(
        self,
        node: NodeConfig,
        *,
        opener: Callable[..., Any] = _default_http_open,
        env: Mapping[str, str] | None = None,
        timeout_sec: float = 30.0,
    ) -> None:
        if node.transport != "http":
            raise RemoteNodeError("invalid_node_config", "KapiHttpTransport requires transport='http'")
        super().__init__(node)
        self.opener = opener
        self.env = env
        self.timeout_sec = float(timeout_sec)

    def _resolve_token(self) -> str:
        env_map = self.env if self.env is not None else os.environ
        env_key = self.node.token_env or "KAPI_CONTROL_PLANE_TOKEN"
        token = str(env_map.get(env_key) or "").strip()
        if not token:
            raise RemoteNodeError(
                "missing_control_plane_token",
                f"Bearer token env var {env_key!r} is missing or empty",
            )
        return token

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        allow_not_ready: bool = False,
    ) -> dict[str, Any]:
        token = self._resolve_token()
        url = f"{self.node.control_plane_url.rstrip('/')}{path}"
        if query:
            clean_q = {k: str(v) for k, v in query.items() if v is not None and str(v) != ""}
            if clean_q:
                url = f"{url}?{urllib.parse.urlencode(clean_q)}"

        headers = {"Authorization": f"Bearer {token}"}
        data_bytes: bytes | None = None
        if method.upper() == "POST":
            headers["Content-Type"] = "application/json"
            headers["X-Kapi-Action"] = "1"
            data_bytes = json.dumps(body or {}, ensure_ascii=True).encode("utf-8")

        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
        status_code = 200
        raw_text = ""
        try:
            resp = self.opener(req, timeout=self.timeout_sec)
            if isinstance(resp, tuple) and len(resp) == 2:
                status_code = int(resp[0])
                raw_text = resp[1].decode("utf-8", errors="replace") if isinstance(resp[1], bytes) else str(resp[1])
            elif hasattr(resp, "__enter__"):
                with resp as fh:
                    status_code = int(getattr(fh, "status", getattr(fh, "code", 200)))
                    raw_text = fh.read().decode("utf-8", errors="replace")
            else:
                status_code = int(getattr(resp, "status", getattr(resp, "code", 200)))
                raw_body = resp.read()
                raw_text = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, bytes) else str(raw_body)
        except urllib.error.HTTPError as exc:
            status_code = int(exc.code)
            try:
                raw_text = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw_text = ""
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise RemoteNodeError("transport_failed", f"HTTP request to {path} failed: {exc}") from exc

        parsed: dict[str, Any] = {}
        if raw_text.strip():
            try:
                obj = json.loads(raw_text)
                if isinstance(obj, dict):
                    parsed = obj
            except json.JSONDecodeError:
                parsed = {}

        if 300 <= status_code < 400:
            raise RemoteNodeError("redirect_refused", f"HTTP {status_code} redirect refused on {path}")
        if status_code == 409 and parsed.get("error") in (None, "", "conflict"):
            raise ConflictError(str(parsed.get("message") or parsed.get("error") or "HTTP 409 conflict"))
        if status_code >= 400 and not (allow_not_ready and "ready" in parsed):
            code = str(parsed.get("error") or f"http_{status_code}")
            msg = str(parsed.get("message") or f"HTTP {status_code} on {path}")
            raise RemoteNodeError(code, msg, details=parsed)
        if not parsed:
            raise RemoteNodeError("transport_failed", f"Empty or non-JSON HTTP {status_code} response from {path}")
        return _unwrap_transport_error(parsed, allow_not_ready=allow_not_ready)

    def probe(self, repo_ctx: dict[str, Any]) -> dict[str, Any]:
        query = {
            "repo_root": repo_ctx.get("repo_root") or self.node.remote_repo_root or None,
            "repo_canonical_key": repo_ctx.get("repo_canonical_key") or repo_ctx.get("expected_repo_key"),
            "base_sha": repo_ctx.get("base_sha") or repo_ctx.get("expected_base_sha"),
            "generator": repo_ctx.get("generator"),
            "verifier": repo_ctx.get("verifier"),
            "remote_runtime": repo_ctx.get("remote_runtime") or self.node.remote_runtime,
        }
        return self._request_json("GET", "/api/v1/node/capabilities", query=query, allow_not_ready=True)

    def submit_goal(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("POST", "/api/v1/goals/submit", body=payload)

    def status(self, remote_goal_id: str) -> dict[str, Any]:
        listing = self._request_json("GET", "/api/goals")
        goals = listing.get("goals") if isinstance(listing.get("goals"), list) else []
        for g in goals:
            if isinstance(g, dict) and str(g.get("goal_id") or "") == remote_goal_id:
                return {"ok": True, "goal_id": remote_goal_id, "goal": g, **g}
        raise RemoteNodeError("goal_not_found", f"Remote goal {remote_goal_id!r} not found")

    def cancel(
        self,
        remote_goal_id: str,
        expected_revision: int,
        reason: str = "remote_cancel",
    ) -> dict[str, Any]:
        encoded_gid = urllib.parse.quote(remote_goal_id, safe="")
        return self._request_json(
            "POST",
            f"/api/goals/{encoded_gid}/pause",
            body={"expected_revision": int(expected_revision), "reason": reason},
        )

    def fetch_result(self, remote_goal_id: str, local_repo: Path) -> dict[str, Any]:
        encoded_gid = urllib.parse.quote(remote_goal_id, safe="")
        try:
            exported = self._request_json("GET", f"/api/v1/goals/{encoded_gid}/bundle")
            return _apply_fetched_result(
                node=self.node,
                remote_goal_id=remote_goal_id,
                local_repo=local_repo,
                expected_sha=str(exported.get("commit_sha") or ""),
                goal_branch=str(exported.get("goal_branch") or ""),
                bundle_b64=exported.get("bundle_b64"),
                phase=exported.get("phase"),
                verified=bool(exported.get("verified", False)),
            )
        except RemoteNodeError as exc:
            if exc.code not in ("http_404", "not_found"):
                raise
        st = self.status(remote_goal_id)
        latest_cp = st.get("latest_checkpoint") if isinstance(st.get("latest_checkpoint"), dict) else {}
        commit_sha = str(st.get("commit_sha") or latest_cp.get("commit_sha") or "").strip()
        goal_branch = str(st.get("goal_branch") or (st.get("goal") or {}).get("goal_branch") or "").strip()
        bundle_b64 = st.get("bundle_b64")
        if not commit_sha:
            raise RemoteNodeError(
                "no_exportable_commit",
                f"Remote goal {remote_goal_id} status does not expose a verified commit_sha",
            )
        return _apply_fetched_result(
            node=self.node,
            remote_goal_id=remote_goal_id,
            local_repo=local_repo,
            expected_sha=commit_sha,
            goal_branch=goal_branch,
            bundle_b64=bundle_b64,
            phase=st.get("phase"),
            verified=bool(latest_cp.get("commit_sha") == commit_sha or st.get("phase") == "verified"),
        )

    def list_decisions(
        self,
        *,
        include_delivered: bool = True,
        goal_id: str | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {
            "include_remote": "0",
            "include_delivered": "1" if include_delivered else "0",
        }
        if goal_id:
            query["goal_id"] = str(goal_id)
        return self._request_json("GET", "/api/v1/inbox", query=query)

    def get_decision(
        self,
        item_id: str,
        *,
        include_delivered: bool = True,
    ) -> dict[str, Any]:
        raw_id = str(item_id or "").strip()
        if raw_id.startswith(f"{self.node.name}:"):
            raw_id = "local:" + raw_id[len(f"{self.node.name}:") :]
        encoded = urllib.parse.quote(raw_id, safe="")
        try:
            return self._request_json(
                "GET",
                f"/api/v1/inbox/{encoded}",
                query={"include_remote": "0", "include_delivered": "1" if include_delivered else "0"},
            )
        except RemoteNodeError as exc:
            if exc.code in ("http_404", "not_found"):
                raise NotFoundError(str(exc)) from exc
            raise

    def decide_decision(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("POST", "/api/v1/inbox/decide", body=dict(payload))


def make_transport(node: NodeConfig, **kwargs: Any) -> RemoteNodeTransport:
    """Instantiate the concrete `RemoteNodeTransport` matching `node.transport`."""
    if node.transport == "orca_paired":
        return OrcaPairedTransport(node, **kwargs)
    if node.transport == "ssh":
        return SshTransport(node, **kwargs)
    if node.transport == "http":
        return KapiHttpTransport(node, **kwargs)
    raise RemoteNodeError("invalid_node_config", f"Unsupported transport: {node.transport!r}")


def submit_goal_to_node(
    *,
    node: NodeConfig,
    repo_root: Path,
    change: str,
    generator: str | None = None,
    verifier: str | None = None,
    verifier_review: str = "milestone",
    budget_policy: str = "observe",
    remote_runtime: str | None = None,
    max_concurrency: int | None = None,
    verify_config: str | None = None,
    test_cmd: str | None = None,
    write_scopes: list[str] | None = None,
    submission_id: str | None = None,
    yes: bool = False,
    transport: RemoteNodeTransport | None = None,
    receipts_path: Path | None = None,
) -> dict[str, Any]:
    """End-to-end client orchestrator: dirty guard -> probe -> sync -> idempotent submit -> receipt."""
    root = Path(repo_root).expanduser().resolve()
    assert_clean_worktree(root)
    repo_key = compute_repo_canonical_key(root)
    base_sha = resolve_head_sha(root)

    eff_runtime = remote_runtime or node.remote_runtime or "local"
    eff_gen = generator or node.default_generator or ""
    eff_ver = verifier or node.default_verifier or ""
    eff_remote_repo = node.remote_repo_root or str(root)
    eff_scopes = sorted(str(s) for s in write_scopes) if write_scopes is not None else None

    payload_core: dict[str, Any] = {
        "repo_root": eff_remote_repo,
        "repo_canonical_key": repo_key,
        "base_sha": base_sha,
        "change": str(change).strip(),
        "generator": eff_gen,
        "verifier": eff_ver,
        "verifier_review": str(verifier_review or "milestone").strip(),
        "budget_policy": str(budget_policy or "observe").strip(),
        "remote_runtime": eff_runtime,
        "max_concurrency": max_concurrency,
        "verify_config": str(verify_config or "").strip(),
        "test_cmd": str(test_cmd or "").strip(),
        "write_scopes": eff_scopes,
        "source_node": os.uname().nodename if hasattr(os, "uname") else "local",
        "transport": node.transport,
    }
    digest = compute_submission_digest(payload_core)
    sub_id = str(submission_id).strip() if submission_id else f"sub-{digest[:16]}"

    tx = transport if transport is not None else make_transport(node)
    probe_res = tx.probe(
        {
            "repo_root": eff_remote_repo,
            "repo_canonical_key": repo_key,
            "expected_repo_key": repo_key,
            "base_sha": base_sha,
            "expected_base_sha": base_sha,
            "generator": eff_gen or None,
            "verifier": eff_ver or None,
            "remote_runtime": eff_runtime,
        }
    )
    if not probe_res.get("ready"):
        raise RemoteNodeError(
            str(probe_res.get("error") or "remote_not_ready"),
            str(probe_res.get("message") or "Remote node is not ready to accept Goals"),
            details={"probe": probe_res},
        )

    if not yes:
        return {
            "ok": True,
            "mode": "preview",
            "node": node.name,
            "transport": node.transport,
            "submission_id": sub_id,
            "payload_digest": digest,
            "repo_canonical_key": repo_key,
            "base_sha": base_sha,
            "remote_repo_root": eff_remote_repo,
            "remote_runtime": eff_runtime,
            "probe": probe_res,
        }

    if probe_res.get("base_sha_present"):
        sync_res: dict[str, Any] = {
            "method": "already_present",
            "transfer_ref": None,
            "bundle_b64": None,
            "base_sha": base_sha,
        }
    else:
        sync_res = tx.sync_repo(root, base_sha, sub_id)

    submit_payload = dict(payload_core)
    submit_payload["submission_id"] = sub_id
    submit_payload["payload_digest"] = digest
    if sync_res.get("transfer_ref"):
        submit_payload["transfer_ref"] = sync_res["transfer_ref"]
    if sync_res.get("bundle_b64"):
        submit_payload["bundle_b64"] = sync_res["bundle_b64"]

    resp = tx.submit_goal(submit_payload)
    goal_id = str(resp.get("goal_id") or "")
    receipt = record_remote_receipt(
        {
            "submission_id": sub_id,
            "payload_digest": digest,
            "goal_id": goal_id,
            "node": node.name,
            "transport": node.transport,
            "repo_canonical_key": repo_key,
            "local_repo_root": str(root),
            "remote_repo_root": eff_remote_repo,
            "base_sha": base_sha,
            "change": payload_core["change"],
            "remote_runtime": eff_runtime,
            "replayed": bool(resp.get("replayed", False)),
        },
        path=receipts_path,
    )
    return {
        "ok": True,
        "mode": "submitted",
        "node": node.name,
        "transport": node.transport,
        "submission_id": sub_id,
        "payload_digest": digest,
        "goal_id": goal_id,
        "replayed": bool(resp.get("replayed", False)),
        "accepted_sha": str(resp.get("accepted_sha") or base_sha),
        "sync_method": sync_res.get("method"),
        "probe": probe_res,
        "response": resp,
        "receipt": receipt,
    }


def fetch_goal_from_node(
    *,
    node: NodeConfig,
    remote_goal_id: str,
    local_repo: Path,
    transport: RemoteNodeTransport | None = None,
) -> dict[str, Any]:
    """Fetch a remote Goal's verified result commit into `local_repo`."""
    tx = transport if transport is not None else make_transport(node)
    return tx.fetch_result(remote_goal_id, Path(local_repo).expanduser().resolve())
