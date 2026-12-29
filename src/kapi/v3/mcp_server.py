"""Ultra-thin pure-stdlib JSON-RPC 2.0 stdio MCP server for Kapi v1.5.0.

Zero external dependencies (pure Python stdlib: ``hashlib``, ``inspect``, ``json``,
``os``, ``pathlib``, ``sys``, ``typing``).

Security Redline (BYOB §10):
- Exposes **at most 5** low-tax read/propose tools:
  1. ``kapi_inbox_list``
  2. ``kapi_decision_inspect``
  3. ``kapi_goal_status``
  4. ``kapi_task_next``
  5. ``kapi_task_submit``
- **NEVER** exposes any approval-signing, budget-mutating, or goal-resuming tool
  to MCP agents. Human approvals MUST be executed by a human in ``kapi hub`` or
  ``kapi inbox decide``.
- Truncates tool outputs cleanly (<= 12,000 chars with head+tail marker) so MCP
  never bloats host agent context.
"""

from __future__ import annotations

import inspect
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any, Callable

from .. import __version__
from . import digest as _digest
from . import host_driver as _host_driver
from .store import ConflictError, KapiStore, NotFoundError, default_db_path

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "kapi-mcp"
MAX_TOOL_OUTPUT_CHARS = 12_000
MAX_FRAME_BYTES = 8 * 1024 * 1024

HUMAN_APPROVAL_POLICY = ("Approvals MUST be executed by a human in `kapi hub` or `kapi inbox decide`, never via MCP.")

# JSON-RPC 2.0 standard error codes
_ERR_PARSE = -32700
_ERR_INVALID_REQUEST = -32600
_ERR_METHOD_NOT_FOUND = -32601
_ERR_INVALID_PARAMS = -32602
_ERR_INTERNAL = -32603


# Exactly 5 compact tool schemas for minimal context holding cost.
TOOLS: list[dict[str, Any]] = [
    {
        "name": "kapi_inbox_list",
        "description": ("List prioritized Kapi human inbox items (approvals, blockers, deliverables) " "across local/remote stores. Read-only."),
        "inputSchema": {
            "type": "object",
            "properties": {"include_remote": {"type": "boolean", "default": True}, "include_delivered": {"type": "boolean", "default": True}},
            "additionalProperties": False,
        },
    },
    {
        "name": "kapi_decision_inspect",
        "description": (
            "Inspect an inbox decision item (facts_digest, needed_usd shortfall, "
            "and human CLI/Hub instructions). Read-only; approvals require a human."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"item_id": {"type": "string"}, "include_remote": {"type": "boolean", "default": True}},
            "required": ["item_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "kapi_goal_status",
        "description": ("Return authoritative Kapi goal digest (phase, budget, acceptance, tasks) " "plus parallel wave/ready summary."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal_id": {"type": "string"},
                "db_path": {"type": "string"},
                "format": {"type": "string", "enum": ["json", "markdown"], "default": "json"},
                "since": {"type": "string"},
            },
            "required": ["goal_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "kapi_task_next",
        "description": ("List DAG-ready selectable tasks (respecting max_concurrency and disjoint " "write_scopes) and blocked ready tasks."),
        "inputSchema": {
            "type": "object",
            "properties": {"goal_id": {"type": "string"}, "db_path": {"type": "string"}, "max_count": {"type": "integer", "minimum": 1}},
            "required": ["goal_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "kapi_task_submit",
        "description": (
            "Propose/submit a checked-out host-native attempt (requires valid lease_token) "
            "for independent Oracle verification and serial Merge Queue promotion. "
            "Never signs human approvals."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"goal_id": {"type": "string"}, "attempt_id": {"type": "string"}, "lease_token": {"type": "string"}, "db_path": {"type": "string"}},
            "required": ["goal_id", "attempt_id", "lease_token"],
            "additionalProperties": False,
        },
    },
]

_ADVISORY_TOOL: dict[str, Any] = {
    "name": "kapi_goal_advise",
    "description": (
        "Read or propose a non-blocking Layer-5 goal-drift observation (info/warning/critical "
        "with evidence_ref). Strictly advisory: never approves decisions, mutates contracts, or blocks promotion."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "add"], "default": "list"},
            "goal_id": {"type": "string"},
            "db_path": {"type": "string"},
            "severity": {"type": "string", "enum": ["info", "warning", "critical"], "default": "info"},
            "message": {"type": "string"},
            "evidence_ref": {"type": "string"},
            "source": {"type": "string", "default": "orca-advisor"},
            "open_only": {"type": "boolean", "default": True},
        },
        "required": ["goal_id"],
        "additionalProperties": False,
    },
}

_ADVISORY_READONLY_TOOL: dict[str, Any] = {
    "name": "kapi_goal_advise",
    "description": (
        "Strictly read-only listing of Layer-5 goal-drift advisories (action='list' only; "
        "writes are forbidden in --readonly mode — use `kapi mcp --advisor` to write advisories)."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list"], "default": "list"},
            "goal_id": {"type": "string"},
            "db_path": {"type": "string"},
            "open_only": {"type": "boolean", "default": True},
        },
        "required": ["goal_id"],
        "additionalProperties": False,
    },
}

_ALLOWED_TOOL_NAMES: frozenset[str] = frozenset(tool["name"] for tool in TOOLS)
READONLY_TOOLS: list[dict[str, Any]] = [t for t in TOOLS if t["name"] != "kapi_task_submit"] + [_ADVISORY_READONLY_TOOL]
_READONLY_TOOL_NAMES: frozenset[str] = frozenset(tool["name"] for tool in READONLY_TOOLS)
ADVISOR_TOOLS: list[dict[str, Any]] = [t for t in TOOLS if t["name"] != "kapi_task_submit"] + [_ADVISORY_TOOL]
_ADVISOR_TOOL_NAMES: frozenset[str] = frozenset(tool["name"] for tool in ADVISOR_TOOLS)
GATE_TOOLS: list[dict[str, Any]] = [
    {
        "name": "kapi_gate_run",
        "description": (
            "Run Kapi zero-trust verification gate (clean-checkout Oracle, anti-tamper, impact map, "
            "optional cross-vendor/panel review, or non-mutating --preflight advisory). Never mutates repo or signs approvals."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_root": {"type": "string"},
                "base_ref": {"type": "string"},
                "verify_config": {"type": "string"},
                "auto_deps": {"type": "boolean", "default": False},
                "review_engine": {"type": "string", "enum": ["off", "codex", "claude", "agy"], "default": "off"},
                "panel": {
                    "type": "string",
                    "enum": ["off", "auto", "heterogeneous"],
                    "description": "Risk-gated heterogeneous review panel (defaults to 'auto' when review_engine != 'off', 'off' otherwise)",
                },
                "author_vendor": {"type": "string"},
                "preflight": {"type": "boolean", "default": False},
                "review_only": {"type": "boolean", "default": False},
                "parallel_review": {"type": "boolean", "default": True},
                "deep_review": {"type": "boolean", "default": False},
                "empirical": {"type": "boolean", "default": False},
                "intent_text": {"type": "string"},
                "focus_text": {"type": "string"},
                "spec_change": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "kapi_gate_status",
        "description": (
            "Read latest stateful `kapi gate` session history, finding lineage, and pass/fail receipts. Read-only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_root": {"type": "string"},
                "base_sha": {"type": "string"},
                "session_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "default": 5},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "kapi_project_pulse",
        "description": (
            "Return a fast, strictly read-only, 0-LLM-token live project pulse across all sibling git worktrees "
            "(base branch freshness vs origin, active worktrees, unmerged branches, OpenSpec changes, and recent gate receipts)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_root": {"type": "string"},
                "base_branch": {"type": "string"},
                "days": {"type": "integer", "minimum": 1, "default": 7},
                "max_branches": {"type": "integer", "minimum": 1, "default": 12},
                "format": {"type": "string", "enum": ["json", "markdown"], "default": "json"},
            },
            "additionalProperties": False,
        },
    },
]
MAX_OPEN_ADVISORIES_PER_GOAL = 50


class _InvalidParamsError(ValueError):
    """Raised when MCP request or tool arguments fail schema validation."""


def truncate_tool_output(text: str, max_chars: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    """Truncate text to at most ``max_chars`` preserving head + tail with a clear marker."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text

    total = len(text)
    # Upper bound on marker length since omitted < total.
    est_marker = f"\n...[truncated {total} chars; total {total} chars, limit {max_chars}]...\n"
    if len(est_marker) >= max_chars:
        return text[:max_chars]

    budget = max_chars - len(est_marker)
    head_len = int(budget * 0.65)
    tail_len = budget - head_len
    omitted = total - head_len - tail_len
    marker = f"\n...[truncated {omitted} chars; total {total} chars, limit {max_chars}]...\n"

    # Guarantee strict <= max_chars invariant even in edge cases.
    excess = head_len + len(marker) + tail_len - max_chars
    if excess > 0:
        trim_tail = min(tail_len, excess)
        tail_len -= trim_tail
        excess -= trim_tail
        head_len = max(0, head_len - excess)
        omitted = total - head_len - tail_len
        marker = f"\n...[truncated {omitted} chars; total {total} chars, limit {max_chars}]...\n"

    head = text[:head_len] if head_len > 0 else ""
    tail = text[-tail_len:] if tail_len > 0 else ""
    out = f"{head}{marker}{tail}"
    return out[:max_chars] if len(out) > max_chars else out


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_text_result(text: str, *, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": truncate_tool_output(text, MAX_TOOL_OUTPUT_CHARS)}], "isError": is_error}


def _tool_json_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    return _tool_text_result(raw, is_error=is_error)


def _check_extra_keys(arguments: dict[str, Any], allowed: set[str]) -> None:
    extra = sorted(set(arguments.keys()) - allowed)
    if extra:
        raise _InvalidParamsError(f"unexpected argument(s): {', '.join(extra)}")


def _require_str(arguments: dict[str, Any], key: str) -> str:
    val = arguments.get(key)
    if not isinstance(val, str) or not val.strip():
        raise _InvalidParamsError(f"argument {key!r} must be a non-empty string")
    return val.strip()


def _optional_str(arguments: dict[str, Any], key: str) -> str | None:
    if key not in arguments or arguments[key] is None:
        return None
    val = arguments[key]
    if not isinstance(val, str) or not val.strip():
        raise _InvalidParamsError(f"argument {key!r} must be a non-empty string when provided")
    return val.strip()


def _optional_bool(arguments: dict[str, Any], key: str, default: bool) -> bool:
    if key not in arguments or arguments[key] is None:
        return default
    val = arguments[key]
    if not isinstance(val, bool):
        raise _InvalidParamsError(f"argument {key!r} must be a boolean")
    return val


def _optional_pos_int(arguments: dict[str, Any], key: str) -> int | None:
    if key not in arguments or arguments[key] is None:
        return None
    val = arguments[key]
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise _InvalidParamsError(f"argument {key!r} must be an integer >= 1")
    return val


def _resolve_db_path(arg_db_path: str | None, default_db: Path | None) -> Path:
    if arg_db_path:
        return Path(arg_db_path).expanduser()
    if default_db is not None:
        return Path(default_db).expanduser()
    env_db = (os.environ.get("KAPI_DB_PATH") or "").strip()
    if env_db:
        return Path(env_db).expanduser()
    cwd_db = default_db_path(Path.cwd())
    if cwd_db.is_file():
        return cwd_db
    return default_db_path()


def _to_plain_dict(obj: Any) -> Any:
    if isinstance(obj, dict):
        return dict(obj)
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    if hasattr(obj, "__dict__"):
        return dict(vars(obj))
    return obj


def _is_delivered_item(item: dict[str, Any]) -> bool:
    kind = str(item.get("kind") or "").lower()
    category = str(item.get("category") or item.get("section") or "").lower()
    priority = str(item.get("priority") or "").upper()
    return kind == "delivered" or category == "delivered" or priority == "P2"


def _call_with_supported_kwargs(
    fn: Callable[..., Any], candidate_kwargs: dict[str, Any]
) -> tuple[Any, set[str]]:
    """Invoke ``fn`` passing only keyword arguments its signature accepts."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**candidate_kwargs), set(candidate_kwargs.keys())

    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if accepts_var_kw:
        accepted = {k: v for k, v in candidate_kwargs.items() if v is not None}
    else:
        accepted = {k: v for k, v in candidate_kwargs.items() if k in sig.parameters and (v is not None or sig.parameters[k].default is None)}
    return fn(**accepted), set(accepted.keys())


def _authorize_db_path(
    arg_db: str | None,
    configured_db: Path | None,
    *,
    lock_db_path: bool = False,
    restrict_to_home: bool = False,
) -> tuple[Path, dict[str, Any] | None]:
    """Resolve and authorize a requested SQLite db_path across all MCP tools."""
    from .. import _legacy as _legacy

    resolved_db = _resolve_db_path(arg_db, configured_db).resolve()
    cfg_db = Path(configured_db).expanduser().resolve() if configured_db is not None else None
    if arg_db is not None:
        if lock_db_path and cfg_db is not None:
            if resolved_db != cfg_db:
                return resolved_db, _tool_json_result(
                    {"ok": False, "error": "db_path_not_authorized", "db_path": str(resolved_db)},
                    is_error=True,
                )
        elif restrict_to_home:
            allowed_home = _legacy.home_dir().resolve()
            if not (resolved_db == cfg_db or resolved_db.is_relative_to(allowed_home)):
                return resolved_db, _tool_json_result(
                    {"ok": False, "error": "db_path_not_authorized", "db_path": str(resolved_db)},
                    is_error=True,
                )
    if not resolved_db.is_file():
        return resolved_db, _tool_json_result(
            {"ok": False, "error": "db_not_found", "db_path": str(resolved_db)},
            is_error=True,
        )
    return resolved_db, None


def _collect_inbox(
    *,
    include_remote: bool,
    include_delivered: bool,
    db_path: Path | None,
    registry_path: Path | None,
    nodes_path: Path | None,
    inbox_provider: Callable[..., Any] | None,
    read_only: bool = False,
) -> dict[str, Any]:
    candidate_kwargs: dict[str, Any] = {
        "include_remote": include_remote,
        "include_delivered": include_delivered,
        "registry_path": registry_path,
        "nodes_path": nodes_path,
        "db_path": db_path,
        "local_stores": [db_path] if db_path is not None else None,
        "read_only": read_only,
    }

    if inbox_provider is not None:
        raw, passed = _call_with_supported_kwargs(inbox_provider, candidate_kwargs)
    else:
        from . import hub as _hub

        raw, passed = _call_with_supported_kwargs(_hub.collect_inbox, candidate_kwargs)

    if isinstance(raw, list):
        payload: dict[str, Any] = {"ok": True, "items": [_to_plain_dict(x) for x in raw]}
    elif isinstance(raw, dict):
        payload = dict(raw)
        if "items" in payload and isinstance(payload["items"], list):
            payload["items"] = [_to_plain_dict(x) for x in payload["items"]]
        else:
            combined: list[dict[str, Any]] = []
            for bucket in ("needs_you", "approvals", "blockers", "delivered"):
                val = payload.get(bucket)
                if isinstance(val, list):
                    combined.extend(_to_plain_dict(x) for x in val)
            payload["items"] = combined
        payload.setdefault("ok", True)
    else:
        payload = {"ok": True, "items": [], "raw": _to_plain_dict(raw)}

    if not include_delivered and "include_delivered" not in passed:
        payload["items"] = [it for it in payload["items"] if not _is_delivered_item(it)]

    payload.setdefault("human_approval_policy", HUMAN_APPROVAL_POLICY)
    hub_base = (os.environ.get("KAPI_HUB_URL") or "http://127.0.0.1:8770").rstrip("/")
    payload.setdefault("hub_url", f"{hub_base}/#inbox")
    return payload


def _extract_item_id(item: dict[str, Any]) -> str:
    for key in ("item_id", "id", "decision_id", "approval_id"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _find_inbox_item(items: list[dict[str, Any]], target_id: str) -> dict[str, Any] | None:
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in ("item_id", "id", "decision_id", "approval_id"):
            val = item.get(key)
            if isinstance(val, str) and val == target_id:
                return item
    return None


def _tool_inbox_list(
    arguments: dict[str, Any],
    *,
    db_path: Path | None,
    registry_path: Path | None,
    nodes_path: Path | None,
    inbox_provider: Callable[..., Any] | None,
    lock_db_path: bool = False,
    read_only: bool = False,
) -> dict[str, Any]:
    _check_extra_keys(arguments, {"include_remote", "include_delivered"})
    include_remote = False if lock_db_path else _optional_bool(arguments, "include_remote", True)
    include_delivered = _optional_bool(arguments, "include_delivered", True)
    payload = _collect_inbox(
        include_remote=include_remote,
        include_delivered=include_delivered,
        db_path=db_path,
        registry_path=registry_path,
        nodes_path=nodes_path,
        inbox_provider=inbox_provider,
        read_only=read_only,
    )
    return _tool_json_result(payload, is_error=False)


def _tool_decision_inspect(
    arguments: dict[str, Any],
    *,
    db_path: Path | None,
    registry_path: Path | None,
    nodes_path: Path | None,
    inbox_provider: Callable[..., Any] | None,
    lock_db_path: bool = False,
    read_only: bool = False,
) -> dict[str, Any]:
    _check_extra_keys(arguments, {"item_id", "include_remote"})
    item_id = _require_str(arguments, "item_id")
    include_remote = False if lock_db_path else _optional_bool(arguments, "include_remote", True)

    inbox = _collect_inbox(
        include_remote=include_remote,
        include_delivered=True,
        db_path=db_path,
        registry_path=registry_path,
        nodes_path=nodes_path,
        inbox_provider=inbox_provider,
        read_only=read_only,
    )
    item = _find_inbox_item(inbox.get("items") or [], item_id)
    if item is None:
        return _tool_json_result(
            {"ok": False, "error": "decision_not_found", "item_id": item_id, "human_approval_policy": HUMAN_APPROVAL_POLICY},
            is_error=True,
        )

    matched_id = _extract_item_id(item) or item_id
    raw_shortfall = item.get("budget_shortfall")
    shortfall: dict[str, Any] = raw_shortfall if isinstance(raw_shortfall, dict) else {}
    raw_details = item.get("details")
    details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}

    needed_usd = item.get("needed_usd")
    if needed_usd is None:
        needed_usd = shortfall.get("needed_usd")
    if needed_usd is None:
        needed_usd = details.get("needed_usd")

    suggested_add_usd = item.get("suggested_add_usd")
    if suggested_add_usd is None:
        suggested_add_usd = shortfall.get("suggested_add_usd")
    if suggested_add_usd is None:
        suggested_add_usd = details.get("suggested_add_usd")

    facts_digest = item.get("facts_digest")
    default_hub = (os.environ.get("KAPI_HUB_URL") or "http://127.0.0.1:8770").rstrip("/")
    hub_base = (
        str(item.get("hub_url")).strip()
        if isinstance(item.get("hub_url"), str) and str(item.get("hub_url")).strip()
        else f"{default_hub}/#item/{matched_id}"
    )

    def _build_cli_cmd(decision_val: str, *, include_budget: bool = False) -> str:
        parts = [
            "kapi",
            "inbox",
            "decide",
            "--goal-id",
            str(item.get("goal_id") or ""),
            "--revision",
            str(item.get("goal_revision") if item.get("goal_revision") is not None else 0),
            "--decision",
            decision_val,
            "--idempotency-key",
            f"human-{decision_val}-{str(item.get('goal_id') or 'goal')[:12]}-r{item.get('goal_revision') or 0}",
        ]
        dec_id = item.get("decision_id") or item.get("approval_id")
        if dec_id and str(item.get("category") or item.get("kind") or "") != "delivered":
            parts.extend(["--approval-id", str(dec_id)])
        parts.extend(["--item-id", str(matched_id)])
        node_val = str(item.get("node_id") or "local").strip() or "local"
        if node_val != "local":
            parts.extend(["--node", node_val])
        if isinstance(facts_digest, str) and facts_digest.strip():
            parts.extend(["--facts-digest", facts_digest.strip()])
        if (include_budget and isinstance(suggested_add_usd, (int, float)) and not isinstance(suggested_add_usd, bool) and suggested_add_usd > 0):
            parts.extend(["--add-total-budget-usd", str(suggested_add_usd)])
        return " ".join(shlex.quote(p) for p in parts)

    is_delivered = str(item.get("category") or item.get("kind") or "").strip().lower() == "delivered"
    dec_id_raw = item.get("decision_id") or item.get("approval_id")
    has_approval_id = bool(dec_id_raw) and not is_delivered

    raw_actions = item.get("allowed_actions")
    norm_actions: list[str] = []
    if not is_delivered and isinstance(raw_actions, list):
        for act in raw_actions:
            a = str(act).strip().lower()
            if a == "approve":
                a = "approved"
            elif a == "reject":
                a = "rejected"
            if a in ("approved", "rejected") and not has_approval_id:
                continue
            if a in ("approved", "rejected", "resume", "retry_failed", "pause") and a not in norm_actions:
                norm_actions.append(a)
    if not is_delivered and not norm_actions:
        norm_actions = ["approved", "rejected"] if has_approval_id else ["resume", "retry_failed"]

    cli_commands = {act: _build_cli_cmd(act, include_budget=(act in ("approved", "resume", "retry_failed"))) for act in norm_actions}
    cli_approve = cli_commands.get("approved") or cli_commands.get("resume")
    cli_reject = cli_commands.get("rejected") or cli_commands.get("pause")

    result = {
        "ok": True,
        "item_id": matched_id,
        "goal_id": item.get("goal_id"),
        "goal_revision": item.get("goal_revision"),
        "node_id": item.get("node_id", "local"),
        "kind": item.get("kind"),
        "priority": item.get("priority"),
        "title": item.get("title"),
        "facts_digest": facts_digest,
        "needed_usd": needed_usd,
        "suggested_add_usd": suggested_add_usd,
        "budget_shortfall": shortfall or None,
        "rounds_shortfall": item.get("rounds_shortfall"),
        "allowed_actions": norm_actions,
        "human_action_required": not is_delivered,
        "mcp_approval_forbidden": True,
        "instructions": {
            "policy": HUMAN_APPROVAL_POLICY,
            "cli_approve": cli_approve,
            "cli_reject": cli_reject,
            "cli_commands": cli_commands,
            "hub_command": "kapi hub",
            "hub_url": hub_base,
        },
        "item": item,
    }
    return _tool_json_result(result, is_error=False)


def _build_parallel_wave_summary(store: KapiStore, goal_id: str) -> dict[str, Any]:
    try:
        ready_info = _host_driver.list_ready_tasks(store, goal_id)
    except (ConflictError, ValueError) as exc:
        return {"available": False, "error": str(exc)}
    return {
        "available": True,
        "max_concurrency": ready_info["max_concurrency"],
        "inflight_count": ready_info["inflight_count"],
        "ready_count": ready_info["ready_count"],
        "selectable_count": len(ready_info["selectable_tasks"]),
        "selectable_tasks": ready_info["selectable_tasks"],
        "blocked_ready_tasks": ready_info["blocked_ready_tasks"],
    }


def _tool_goal_status(
    arguments: dict[str, Any],
    *,
    db_path: Path | None,
    lock_db_path: bool = False,
    restrict_to_home: bool = False,
    read_only: bool = False,
) -> dict[str, Any]:
    _check_extra_keys(arguments, {"goal_id", "db_path", "format", "since"})
    goal_id = _require_str(arguments, "goal_id")
    arg_db = _optional_str(arguments, "db_path")
    fmt = _optional_str(arguments, "format") or "json"
    since = _optional_str(arguments, "since")
    if fmt not in ("json", "markdown"):
        raise _InvalidParamsError("argument 'format' must be 'json' or 'markdown'")

    resolved_db, err = _authorize_db_path(arg_db, db_path, lock_db_path=lock_db_path, restrict_to_home=restrict_to_home)
    if err is not None:
        return err

    store = KapiStore(resolved_db, read_only=read_only)
    try:
        parallel_wave = _build_parallel_wave_summary(store, goal_id)
        if fmt == "markdown":
            md = _digest.render_digest_markdown(store, goal_id)
            if parallel_wave.get("available"):
                sel = parallel_wave["selectable_tasks"]
                blk = parallel_wave["blocked_ready_tasks"]
                wave_lines = [
                    "",
                    "## Parallel Wave & Ready Summary",
                    (
                        f"- **Concurrency**: `{parallel_wave['inflight_count']}` inflight / "
                        f"`{parallel_wave['max_concurrency']}` max | "
                        f"**Ready**: `{parallel_wave['ready_count']}` "
                        f"(`{parallel_wave['selectable_count']}` selectable, `{len(blk)}` blocked)"
                    ),
                ]
                for task in sel:
                    wave_lines.append(f"- Selectable `{task['task_id']}`: {task['subject']} " f"(scopes: `{', '.join(task.get('write_scopes') or [])}`)")
                for b in blk:
                    wave_lines.append(f"- Blocked `{b.get('task_id')}`: {b.get('reason') or b.get('blocked_reason') or 'scope/concurrency'}")
                md = md.rstrip() + "\n" + "\n".join(wave_lines) + "\n"
            return _tool_text_result(md, is_error=False)

        digest_data = _digest.build_incremental_digest(store, goal_id, since=since)
    except NotFoundError as exc:
        return _tool_json_result({"ok": False, "error": "goal_not_found", "goal_id": goal_id, "detail": str(exc)}, is_error=True)

    return _tool_json_result({"ok": True, "goal_id": goal_id, "digest": digest_data, "parallel_wave": parallel_wave}, is_error=False)


def _tool_task_next(
    arguments: dict[str, Any],
    *,
    db_path: Path | None,
    lock_db_path: bool = False,
    restrict_to_home: bool = False,
    read_only: bool = False,
) -> dict[str, Any]:
    _check_extra_keys(arguments, {"goal_id", "db_path", "max_count"})
    goal_id = _require_str(arguments, "goal_id")
    arg_db = _optional_str(arguments, "db_path")
    max_count = _optional_pos_int(arguments, "max_count")

    resolved_db, err = _authorize_db_path(arg_db, db_path, lock_db_path=lock_db_path, restrict_to_home=restrict_to_home)
    if err is not None:
        return err

    store = KapiStore(resolved_db, read_only=read_only)
    try:
        ready = _host_driver.list_ready_tasks(store, goal_id, max_count=max_count)
    except NotFoundError as exc:
        return _tool_json_result({"ok": False, "error": "goal_not_found", "goal_id": goal_id, "detail": str(exc)}, is_error=True)
    except (ConflictError, ValueError) as exc:
        return _tool_json_result({"ok": False, "error": "task_next_failed", "goal_id": goal_id, "detail": str(exc)}, is_error=True)
    return _tool_json_result(ready, is_error=False)


def _tool_task_submit(
    arguments: dict[str, Any],
    *,
    db_path: Path | None,
    lock_db_path: bool = False,
) -> dict[str, Any]:
    _check_extra_keys(arguments, {"goal_id", "attempt_id", "lease_token", "db_path"})
    goal_id = _require_str(arguments, "goal_id")
    attempt_id = _require_str(arguments, "attempt_id")
    lease_token = _require_str(arguments, "lease_token")
    arg_db = _optional_str(arguments, "db_path")

    resolved_db, err = _authorize_db_path(arg_db, db_path, lock_db_path=lock_db_path)
    if err is not None:
        return err

    store = KapiStore(resolved_db)
    try:
        res = _host_driver.submit_attempt(store, goal_id, attempt_id, lease_token)
    except NotFoundError as exc:
        return _tool_json_result({"ok": False, "error": "not_found", "goal_id": goal_id, "attempt_id": attempt_id, "detail": str(exc)}, is_error=True)
    except (ConflictError, ValueError) as exc:
        return _tool_json_result({"ok": False, "error": "conflict", "goal_id": goal_id, "attempt_id": attempt_id, "detail": str(exc)}, is_error=True)

    # Normalize status & next_ready_tasks even on early seal/scratch rejections.
    status = res.get("attempt_status")
    if not status:
        status = "verified" if res.get("ok") else "rejected"
    next_ready = res.get("next_ready_tasks")
    blocked_ready = res.get("blocked_ready_tasks")
    if next_ready is None:
        try:
            ready_info = _host_driver.list_ready_tasks(store, goal_id)
            next_ready = ready_info["selectable_tasks"]
            blocked_ready = ready_info["blocked_ready_tasks"]
        except Exception:
            next_ready = []
            blocked_ready = []

    compact: dict[str, Any] = {
        "ok": bool(res.get("ok")),
        "status": status,
        "attempt_status": status,
        "action": res.get("action"),
        "goal_id": res.get("goal_id", goal_id),
        "goal_phase": res.get("goal_phase"),
        "goal_revision": res.get("goal_revision"),
        "task_id": res.get("task_id"),
        "attempt_id": res.get("attempt_id", attempt_id),
        "candidate_commit": res.get("candidate_commit"),
        "rejection_reason": res.get("rejection_reason"),
        "evidence_review": res.get("evidence_review"),
        "archived_patch": res.get("archived_patch"),
        "report_summary": res.get("report_summary"),
        "next_ready_tasks": next_ready,
        "blocked_ready_tasks": blocked_ready or [],
    }
    return _tool_json_result(compact, is_error=False)


def _tool_goal_advise(
    arguments: dict[str, Any],
    *,
    db_path: Path | None,
    allow_write: bool = False,
    lock_db_path: bool = False,
    pinned_source: str | None = None,
    max_open_advisories: int = MAX_OPEN_ADVISORIES_PER_GOAL,
) -> dict[str, Any]:
    import sqlite3

    from . import constraints as _constraints

    _check_extra_keys(
        arguments,
        {"action", "goal_id", "db_path", "severity", "message", "evidence_ref", "source", "open_only"},
    )
    goal_id = _require_str(arguments, "goal_id")
    action = (_optional_str(arguments, "action") or "list").lower()
    if action not in ("list", "add"):
        raise _InvalidParamsError("argument 'action' must be 'list' or 'add'")
    if action == "add" and not allow_write:
        return _tool_json_result(
            {
                "ok": False,
                "error": "readonly_mode_forbids_advisory_write",
                "hint": "Use `kapi mcp --advisor` to grant scoped Layer-5 advisory write access.",
            },
            is_error=True,
        )
    arg_db = _optional_str(arguments, "db_path")
    resolved_db, err = _authorize_db_path(arg_db, db_path, lock_db_path=lock_db_path, restrict_to_home=True)
    if err is not None:
        return err
    if action == "list":
        open_only = _optional_bool(arguments, "open_only", True)
        conn = sqlite3.connect(f"{resolved_db.resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            if conn.execute("SELECT 1 FROM goals WHERE goal_id = ?", (goal_id,)).fetchone() is None:
                return _tool_json_result({"ok": False, "error": "goal_not_found", "goal_id": goal_id}, is_error=True)
            advs = _constraints.list_advisories(conn, goal_id, open_only=open_only)
        finally:
            conn.close()
        return _tool_json_result({"ok": True, "goal_id": goal_id, "advisories": advs})
    store = KapiStore(resolved_db)
    try:
        sev = _optional_str(arguments, "severity") or "info"
        msg = _require_str(arguments, "message")
        ev_ref = _optional_str(arguments, "evidence_ref") or ""
        if pinned_source is not None:
            src = (pinned_source.strip() or "advisor-mcp")[:64]
        else:
            src = (_optional_str(arguments, "source") or "advisor-mcp")[:64]
        rec = store.add_advisory(
            goal_id,
            severity=sev,
            message=msg,
            evidence_ref=ev_ref,
            source=src,
            max_open=int(max_open_advisories),
        )
        return _tool_json_result({"ok": True, "advisory": rec, "advisory_only": True, "source_pinned": pinned_source is not None})
    except (NotFoundError, ValueError) as exc:
        err_str = str(exc)
        if err_str.startswith("advisory_open_limit_reached"):
            return _tool_json_result(
                {"ok": False, "error": "advisory_open_limit_reached", "limit": int(max_open_advisories), "detail": err_str},
                is_error=True,
            )
        return _tool_json_result({"ok": False, "error": err_str}, is_error=True)


def _tool_gate_run(arguments: dict[str, Any]) -> dict[str, Any]:
    from . import gate as _gate

    # P0-1: MCP gate NEVER accepts untrusted caller `test_cmd` (strictly uses base_sha `.kapi/verify.toml` or auto-detect)
    _check_extra_keys(
        arguments,
        {
            "repo_root",
            "base_ref",
            "verify_config",
            "auto_deps",
            "review_engine",
            "panel",
            "author_vendor",
            "preflight",
            "review_only",
            "parallel_review",
            "deep_review",
            "empirical",
            "intent_text",
            "focus_text",
            "spec_change",
        },
    )
    repo_root = Path(_optional_str(arguments, "repo_root") or str(Path.cwd())).expanduser().resolve()
    eff_review = _optional_str(arguments, "review_engine") or "off"
    raw_panel = _optional_str(arguments, "panel")
    eff_panel = raw_panel if raw_panel is not None else ("auto" if eff_review != "off" else "off")
    try:
        res = _gate.run_gate(
            repo_root,
            base_ref=_optional_str(arguments, "base_ref"),
            verify_config_rel=_optional_str(arguments, "verify_config"),
            auto_deps=_optional_bool(arguments, "auto_deps", False),
            review_engine=eff_review,
            panel_mode=eff_panel,
            author_vendor=_optional_str(arguments, "author_vendor"),
            preflight=_optional_bool(arguments, "preflight", False),
            review_only=_optional_bool(arguments, "review_only", False),
            parallel_review=_optional_bool(arguments, "parallel_review", True),
            deep_review=_optional_bool(arguments, "deep_review", False),
            empirical=_optional_bool(arguments, "empirical", False),
            intent_text=_optional_str(arguments, "intent_text"),
            focus_text=_optional_str(arguments, "focus_text"),
            spec_change=_optional_str(arguments, "spec_change"),
        )
    except (ValueError, FileNotFoundError) as exc:
        return _tool_json_result({"ok": False, "passed": False, "error": str(exc)}, is_error=True)
    return _tool_json_result(res, is_error=False)


def _tool_gate_status(arguments: dict[str, Any]) -> dict[str, Any]:
    from . import gate_session as _gate_session

    _check_extra_keys(arguments, {"repo_root", "base_sha", "session_id", "limit"})
    repo_raw = _optional_str(arguments, "repo_root")
    res = _gate_session.get_latest_gate_status(
        repo_root=Path(repo_raw).expanduser().resolve() if repo_raw else None,
        base_sha=_optional_str(arguments, "base_sha"),
        session_id=_optional_str(arguments, "session_id"),
        limit=_optional_pos_int(arguments, "limit") or 5,
    )
    return _tool_json_result(res, is_error=False)


def _tool_project_pulse(arguments: dict[str, Any]) -> dict[str, Any]:
    from . import lifecycle as _lifecycle

    _check_extra_keys(arguments, {"repo_root", "base_branch", "days", "max_branches", "format"})
    repo_raw = _optional_str(arguments, "repo_root") or str(Path.cwd())
    fmt = (_optional_str(arguments, "format") or "json").lower()
    if fmt not in ("json", "markdown"):
        raise _InvalidParamsError("argument 'format' must be 'json' or 'markdown'")
    try:
        pulse = _lifecycle.build_project_pulse(
            Path(repo_raw).expanduser().resolve(),
            base_branch=_optional_str(arguments, "base_branch"),
            days=_optional_pos_int(arguments, "days") or 7,
            max_branches=_optional_pos_int(arguments, "max_branches") or 12,
        )
    except ValueError as exc:
        return _tool_json_result({"ok": False, "error": str(exc)}, is_error=True)
    if fmt == "markdown":
        return _tool_text_result(_lifecycle.format_pulse_markdown(pulse), is_error=False)
    return _tool_json_result(pulse, is_error=False)


def handle_jsonrpc_message(
    msg: dict[str, Any],
    *,
    db_path: Path | None = None,
    registry_path: Path | None = None,
    nodes_path: Path | None = None,
    inbox_provider: Callable[..., Any] | None = None,
    readonly: bool = False,
    advisor: bool = False,
    advisor_source: str | None = None,
    include_gate: bool = False,
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message and return a response dict or ``None`` for notifications."""
    if readonly and advisor:
        raise ValueError("cannot combine readonly and advisor modes")
    if not isinstance(msg, dict):
        return _jsonrpc_error(None, _ERR_INVALID_REQUEST, "Invalid Request: expected JSON object")

    has_id = "id" in msg
    req_id = msg.get("id")
    if has_id and (isinstance(req_id, bool) or not isinstance(req_id, (str, int, type(None)))):
        return _jsonrpc_error(None, _ERR_INVALID_REQUEST, "Invalid Request: id must be string, integer, or null")

    if msg.get("jsonrpc") != "2.0":
        return _jsonrpc_error(req_id if has_id else None, _ERR_INVALID_REQUEST, "Invalid Request: jsonrpc must be '2.0'")

    method = msg.get("method")
    if not isinstance(method, str) or not method.strip():
        return _jsonrpc_error(req_id if has_id else None, _ERR_INVALID_REQUEST, "Invalid Request: missing method")

    # JSON-RPC 2.0 notifications (messages without "id") never receive a response.
    if not has_id:
        return None
    if method == "notifications/initialized":
        return None

    if advisor:
        active_tools = list(ADVISOR_TOOLS)
        mode_desc = "Scoped Kapi Layer-5 advisor MCP bridge (read + advisory-only writes; no submit/approval mutations). "
    elif readonly:
        active_tools = list(READONLY_TOOLS)
        mode_desc = "Strictly read-only Kapi MCP bridge (zero SQLite writes; no advisory/submit/approval mutations). "
    else:
        active_tools = list(TOOLS)
        mode_desc = "Ultra-thin Kapi read/propose MCP bridge (5 tools). "
    if include_gate:
        if readonly or advisor:
            active_tools.extend([t for t in GATE_TOOLS if t["name"] in ("kapi_gate_status", "kapi_project_pulse")])
        else:
            active_tools.extend(GATE_TOOLS)
    active_names = frozenset(t["name"] for t in active_tools)

    if method == "initialize":
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": mode_desc + HUMAN_APPROVAL_POLICY,
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": active_tools})

    if method == "tools/call":
        params = msg.get("params")
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, _ERR_INVALID_PARAMS, "Invalid params: expected object")
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return _jsonrpc_error(req_id, _ERR_INVALID_PARAMS, "Invalid params: missing tool name")
        tool_name = tool_name.strip()

        if tool_name not in active_names:
            return _jsonrpc_error(
                req_id,
                _ERR_METHOD_NOT_FOUND,
                f"tool_not_found_or_forbidden: {tool_name}",
                data={"error": "tool_not_found_or_forbidden", "tool": tool_name, "allowed_tools": [t["name"] for t in active_tools], "policy": HUMAN_APPROVAL_POLICY},
            )

        raw_args = params.get("arguments")
        if raw_args is None:
            arguments: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            arguments = raw_args
        else:
            return _jsonrpc_error(req_id, _ERR_INVALID_PARAMS, "Invalid params: arguments must be an object")

        lock_db = bool((advisor or readonly) and db_path is not None)
        restrict_home = bool(advisor or readonly)
        eff_pinned_source = ((advisor_source or "").strip() or "advisor-mcp") if advisor else None
        try:
            if tool_name == "kapi_inbox_list":
                res = _tool_inbox_list(
                    arguments,
                    db_path=db_path,
                    registry_path=registry_path,
                    nodes_path=nodes_path,
                    inbox_provider=inbox_provider,
                    lock_db_path=lock_db,
                    read_only=bool(readonly),
                )
            elif tool_name == "kapi_decision_inspect":
                res = _tool_decision_inspect(
                    arguments,
                    db_path=db_path,
                    registry_path=registry_path,
                    nodes_path=nodes_path,
                    inbox_provider=inbox_provider,
                    lock_db_path=lock_db,
                    read_only=bool(readonly),
                )
            elif tool_name == "kapi_goal_status":
                res = _tool_goal_status(
                    arguments,
                    db_path=db_path,
                    lock_db_path=lock_db,
                    restrict_to_home=restrict_home,
                    read_only=bool(readonly),
                )
            elif tool_name == "kapi_task_next":
                res = _tool_task_next(
                    arguments,
                    db_path=db_path,
                    lock_db_path=lock_db,
                    restrict_to_home=restrict_home,
                    read_only=bool(readonly),
                )
            elif tool_name == "kapi_task_submit":
                res = _tool_task_submit(arguments, db_path=db_path, lock_db_path=lock_db)
            elif tool_name == "kapi_goal_advise":
                res = _tool_goal_advise(
                    arguments,
                    db_path=db_path,
                    allow_write=bool(advisor),
                    lock_db_path=lock_db,
                    pinned_source=eff_pinned_source,
                )
            elif tool_name == "kapi_gate_run":
                res = _tool_gate_run(arguments)
            elif tool_name == "kapi_gate_status":
                res = _tool_gate_status(arguments)
            elif tool_name == "kapi_project_pulse":
                res = _tool_project_pulse(arguments)
            else:  # pragma: no cover - guarded by active_names
                return _jsonrpc_error(req_id, _ERR_METHOD_NOT_FOUND, f"tool_not_found_or_forbidden: {tool_name}")
        except _InvalidParamsError as exc:
            return _jsonrpc_error(req_id, _ERR_INVALID_PARAMS, str(exc))
        except Exception as exc:  # pragma: no cover - defensive runtime boundary
            print(f"[kapi-mcp] unexpected error in {tool_name}: {exc}", file=sys.stderr)
            return _jsonrpc_error(req_id, _ERR_INTERNAL, f"Internal error: {type(exc).__name__}")

        return _jsonrpc_result(req_id, res)

    if not has_id:
        return None
    return _jsonrpc_error(req_id, _ERR_METHOD_NOT_FOUND, f"Method not found: {method}")


def _read_exact_utf8_bytes_from_text_stream(stream: Any, byte_length: int) -> str:
    """Read ``byte_length`` UTF-8 bytes from a text stream without over-reading past the frame."""
    chunks: list[str] = []
    remaining = byte_length
    while remaining > 0:
        # Worst-case UTF-8 char is 4 bytes, so max(1, remaining // 4) chars never overshoots.
        n_chars = max(1, remaining // 4)
        chunk = stream.read(n_chars)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk.encode("utf-8"))
    return "".join(chunks)


def _read_next_raw_message(stream: Any) -> tuple[str | None, str | None]:
    """Read next JSON-RPC payload supporting both newline-delimited JSON and Content-Length framing.

    Returns ``(raw_json_str, frame_error)``. Returns ``(None, None)`` on clean EOF.
    """
    while True:
        raw_line = stream.readline(MAX_FRAME_BYTES + 1)
        if raw_line == "" or raw_line == b"":
            return None, None
        is_bytes = isinstance(raw_line, (bytes, bytearray))
        ends_nl = raw_line.endswith(b"\n") if is_bytes else raw_line.endswith("\n")
        raw_byte_len = len(raw_line) if is_bytes else len(raw_line.encode("utf-8"))
        if raw_byte_len > MAX_FRAME_BYTES:
            if not ends_nl:
                # Drain remainder of oversized line so framing recovers cleanly.
                while True:
                    extra = stream.readline(65536)
                    if not extra or (extra.endswith(b"\n") if is_bytes else extra.endswith("\n")):
                        break
            return None, f"Message line exceeds MAX_FRAME_BYTES ({MAX_FRAME_BYTES})"
        line = raw_line.decode("utf-8", errors="replace") if is_bytes else raw_line
        stripped = line.strip()
        if not stripped:
            continue

        if stripped.lower().startswith(("content-length:", "content-type:")):
            headers: dict[str, str] = {}
            cur_line = stripped
            header_count = 0
            while True:
                header_count += 1
                if header_count > 64:
                    return None, "Too many headers in Content-Length frame"
                if ":" in cur_line:
                    k, v = cur_line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
                hdr_line = stream.readline(8192)
                if hdr_line == "" or hdr_line == b"":
                    return None, "Unexpected EOF while reading Content-Length headers"
                hdr_is_bytes = isinstance(hdr_line, (bytes, bytearray))
                hdr_len = len(hdr_line) if hdr_is_bytes else len(hdr_line.encode("utf-8"))
                if hdr_len > 8192 or (hdr_len == 8192 and not (hdr_line.endswith(b"\n") if hdr_is_bytes else hdr_line.endswith("\n"))):
                    return None, "Content-Length header line exceeds 8192 bytes"
                hdr_text = (hdr_line.decode("utf-8", errors="replace") if isinstance(hdr_line, (bytes, bytearray)) else hdr_line)
                if hdr_text.strip() == "":
                    break
                cur_line = hdr_text.strip()

            val_str = headers.get("content-length")
            if val_str is None:
                return None, "Missing Content-Length header"
            try:
                content_length = int(val_str)
            except ValueError:
                return None, f"Invalid Content-Length header: {val_str!r}"
            if content_length < 0 or content_length > MAX_FRAME_BYTES:
                return None, f"Content-Length out of bounds: {content_length}"

            if is_bytes:
                body_bytes = stream.read(content_length)
                if not body_bytes:
                    return None, "Unexpected EOF while reading Content-Length body"
                return body_bytes.decode("utf-8", errors="replace"), None
            body_text = _read_exact_utf8_bytes_from_text_stream(stream, content_length)
            if not body_text:
                return None, "Unexpected EOF while reading Content-Length body"
            return body_text, None

        # Newline-delimited JSON message
        return stripped, None


def _write_jsonrpc_line(stream: Any, payload: dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        stream.write(line)
    except TypeError:
        stream.write(line.encode("utf-8"))
    flush = getattr(stream, "flush", None)
    if callable(flush):
        flush()


def serve_stdio(
    stdin: Any = None,
    stdout: Any = None,
    *,
    db_path: Path | None = None,
    registry_path: Path | None = None,
    nodes_path: Path | None = None,
    inbox_provider: Callable[..., Any] | None = None,
    readonly: bool = False,
    advisor: bool = False,
    advisor_source: str | None = None,
    include_gate: bool = False,
) -> int:
    """Run the JSON-RPC 2.0 MCP server loop on stdio, exiting ``0`` cleanly on EOF."""
    if readonly and advisor:
        raise ValueError("cannot combine --readonly and --advisor modes")
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout

    while True:
        raw_msg, frame_err = _read_next_raw_message(in_stream)
        if frame_err is not None:
            print(f"[kapi-mcp] framing error: {frame_err}", file=sys.stderr)
            _write_jsonrpc_line(out_stream, _jsonrpc_error(None, _ERR_PARSE, f"Parse error: {frame_err}"))
            continue
        if raw_msg is None:
            return 0

        try:
            parsed = json.loads(raw_msg)
        except json.JSONDecodeError as exc:
            print(f"[kapi-mcp] JSON parse error: {exc}", file=sys.stderr)
            _write_jsonrpc_line(out_stream, _jsonrpc_error(None, _ERR_PARSE, f"Parse error: {exc.msg}"))
            continue

        try:
            response = handle_jsonrpc_message(
                parsed,
                db_path=db_path,
                registry_path=registry_path,
                nodes_path=nodes_path,
                inbox_provider=inbox_provider,
                readonly=readonly,
                advisor=advisor,
                advisor_source=advisor_source,
                include_gate=include_gate,
            )
        except Exception as exc:  # pragma: no cover - defensive boundary
            print(f"[kapi-mcp] unhandled server error: {exc}", file=sys.stderr)
            req_id = parsed.get("id") if isinstance(parsed, dict) else None
            response = _jsonrpc_error(req_id, _ERR_INTERNAL, f"Internal error: {type(exc).__name__}")

        if response is not None:
            _write_jsonrpc_line(out_stream, response)
