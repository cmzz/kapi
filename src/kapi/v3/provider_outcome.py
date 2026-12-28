"""Pure provider failure classification and pre-inference zero-token evidence verification.

Shared by `cli_events.py`, `router.py`, `daemon.py`, and `scheduler.py` so synchronous and
parallel execution paths enforce identical authentication and billing-safety policies.
"""

from __future__ import annotations

import math
from typing import Any

AUTH_FAILURE_CODES: tuple[str, ...] = (
    "auth_required",
    "permission_denied",
    "quota_or_rate_limit",
    "model_unavailable",
)

_PRE_INF_ALLOWED_TYPES: frozenset[str] = frozenset(
    {"error", "turn.failed", "system", "thread.started", "session.started", "session.created"}
)

_TOKEN_COUNT_KEYS: frozenset[str] = frozenset(
    {
        "input_tokens",
        "prompt_tokens",
        "output_tokens",
        "completion_tokens",
        "total_tokens",
        "reasoning_tokens",
        "cached_input_tokens",
        "cached_tokens",
        "prompt_cache_hit_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "inputTokens",
        "outputTokens",
        "cacheReadInputTokens",
        "cacheCreationInputTokens",
    }
)

_COST_KEYS: frozenset[str] = frozenset(
    {
        "total_cost_usd",
        "cost_usd",
        "costUSD",
        "cost",
        "step_cost_usd",
    }
)

_USAGE_CONTAINER_KEYS: frozenset[str] = frozenset(
    {
        "usage",
        "tokens",
        "billing",
        "modelUsage",
        "model_usage",
    }
)

_CLAUDE_AUTH_ERROR_CODES: frozenset[str] = frozenset(
    {
        "authentication_failed",
        "authentication_error",
        "auth_required",
        "oauth_expired",
        "login_expired",
        "unauthorized",
        "unauthenticated",
    }
)

_DISALLOWED_ASSISTANT_BLOCK_TYPES: frozenset[str] = frozenset(
    {
        "tool_use",
        "tool_call",
        "server_tool_use",
        "tool_result",
        "thinking",
        "redacted_thinking",
    }
)


def classify_claude_structured_auth_envelope(event: Any) -> str:
    """Recognize documented Claude CLI structured auth error envelopes without scanning model prose."""
    if not isinstance(event, dict):
        return ""
    if event.get("_json_dup_conflict"):
        return ""
    raw_err = event.get("error")
    if isinstance(raw_err, str) and raw_err.strip().lower() in _CLAUDE_AUTH_ERROR_CODES:
        return "auth_required"
    if isinstance(raw_err, dict):
        err_type = str(raw_err.get("type") or raw_err.get("code") or "").strip().lower()
        if err_type in _CLAUDE_AUTH_ERROR_CODES:
            return "auth_required"
    api_params = event.get("api_error_params")
    if isinstance(api_params, dict) and (
        api_params.get("login_expired") is True
        or api_params.get("auth_failed") is True
        or api_params.get("oauth_expired") is True
    ):
        return "auth_required"
    return ""


def _is_strict_zero_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    f = float(val)
    return math.isfinite(f) and f == 0.0


def _usage_map_strictly_zero(usage: Any, *, _depth: int = 0) -> bool:
    """Return True iff `usage` is a dict/list whose numeric token/cost metrics are all strictly zero."""
    if _depth > 6:
        return False
    if isinstance(usage, list):
        return all(_usage_map_strictly_zero(item, _depth=_depth + 1) for item in usage)
    if not isinstance(usage, dict):
        return False
    if usage.get("_json_dup_conflict"):
        return False
    for k, v in usage.items():
        if k in _TOKEN_COUNT_KEYS or k in _COST_KEYS:
            if v is not None and not _is_strict_zero_number(v):
                return False
        elif isinstance(v, (dict, list)):
            if not _usage_map_strictly_zero(v, _depth=_depth + 1):
                return False
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and not _is_strict_zero_number(v):
            return False
    return True


def _event_has_strictly_zero_billing_fields(obj: Any, *, _depth: int = 0) -> bool:
    """Recursively verify ANY raw event (including nested dicts/lists) carries strictly zero
    cost, tokens, billing, usage, modelUsage, and duration_api_ms.

    Prevents pre-dedup billable events (`tokens.input`, `billing.total_cost_usd`, `error.usage`,
    etc.) from being overwritten by a trailing zeroed `result` on the same session_id.
    """
    if _depth > 6:
        return False
    if isinstance(obj, list):
        return all(_event_has_strictly_zero_billing_fields(el, _depth=_depth + 1) for el in obj)
    if not isinstance(obj, dict):
        return True
    if obj.get("_json_dup_conflict"):
        return False
    for k, v in obj.items():
        if k in _COST_KEYS or k in _TOKEN_COUNT_KEYS or k == "duration_api_ms":
            if v is not None and not _is_strict_zero_number(v):
                return False
        elif k in _USAGE_CONTAINER_KEYS:
            if v is not None and not _usage_map_strictly_zero(v, _depth=_depth + 1):
                return False
        elif isinstance(v, (dict, list)) and not _event_has_strictly_zero_billing_fields(v, _depth=_depth + 1):
            return False
    return True


def _num_turns_is_valid_for_pre_inf(
    event: dict[str, Any],
    *,
    protocol: str,
    claude_auth_envelope_seen: bool,
) -> bool:
    """Validate `num_turns` on EVERY raw event (never only deduped `decoded.billing`)."""
    nt = event.get("num_turns")
    if nt is None:
        return True
    if isinstance(nt, bool) or not isinstance(nt, (int, float)) or not math.isfinite(float(nt)):
        return False
    if nt < 0:
        return False
    if nt == 0:
        return True
    ev_type = str(event.get("type") or "").strip().lower()
    return bool(
        protocol == "claude"
        and ev_type == "result"
        and event.get("is_error") is True
        and float(nt) == 1.0
        and claude_auth_envelope_seen
        and ("duration_api_ms" not in event or event["duration_api_ms"] is None or _is_strict_zero_number(event.get("duration_api_ms")))
    )


def is_claude_api_error_assistant_event(event: Any) -> bool:
    """Return True strictly for Claude CLI's synthetic `type='assistant'` API error wrapper."""
    if not isinstance(event, dict):
        return False
    if event.get("_json_dup_conflict"):
        return False
    if str(event.get("type") or "").strip().lower() != "assistant":
        return False
    if event.get("is_api_error_message") is not True:
        return False
    if not _event_has_strictly_zero_billing_fields(event):
        return False
    msg = event.get("message")
    if isinstance(msg, dict):
        msg_model = msg.get("model")
        if msg_model is not None and str(msg_model).strip() not in ("", "<synthetic>"):
            return False
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and str(blk.get("type") or "").strip().lower() in _DISALLOWED_ASSISTANT_BLOCK_TYPES:
                    return False
    return bool(classify_claude_structured_auth_envelope(event) or event.get("error"))


def _billing_record_is_zero_error(
    rec: Any,
    *,
    protocol: str,
    claude_auth_envelope_seen: bool,
) -> bool:
    """Return True iff a billing record is an error envelope with provably zero usage and spend."""
    if not isinstance(rec, dict) or rec.get("_json_dup_conflict"):
        return False
    ev_type = str(rec.get("type") or "").strip().lower()
    is_err = rec.get("is_error") is True or ev_type in ("error", "turn.failed")
    if not is_err:
        return False
    if not _event_has_strictly_zero_billing_fields(rec):
        return False
    return _num_turns_is_valid_for_pre_inf(
        rec, protocol=protocol, claude_auth_envelope_seen=claude_auth_envelope_seen
    )


def evaluate_pre_inference_auth_failure(
    *,
    protocol: str,
    ok: bool,
    budget_err: str,
    cli_auth_code: str,
    structured: bool,
    raw_out: str,
    decoded: Any,
    min_known_cost: float,
    exact_cost: float | None,
    has_cli_out: bool,
    has_cli_tool: bool,
    has_cli_activity: bool,
    split_jsonl_lines: Any,
    loads_billing_json: Any,
    classify_text: Any,
) -> tuple[bool, bool]:
    """Verify whether a failed CLI run is a provable zero-inference authentication failure."""
    if ok or budget_err or not cli_auth_code:
        return False, False
    if min_known_cost != 0.0 or (exact_cost is not None and exact_cost != 0.0):
        return False, False
    if getattr(decoded, "delegation_seen", False):
        return False, False
    if float(getattr(decoded, "notice_usd_floor", 0.0) or 0.0) > 0.0:
        return False, False
    if not structured and raw_out:
        return False, False

    has_unparseable_json_line = False
    has_non_error_structured_event = False
    claude_auth_envelope_seen = False
    parsed_dicts: list[dict[str, Any]] = []

    if structured and raw_out:
        for raw_ln in split_jsonl_lines(raw_out):
            s_ln = raw_ln.strip()
            if not s_ln:
                continue
            if s_ln.startswith(("{", "[")):
                try:
                    parsed_obj = loads_billing_json(s_ln)
                except ValueError:
                    has_unparseable_json_line = True
                    break
                if isinstance(parsed_obj, dict):
                    if parsed_obj.get("_json_dup_conflict"):
                        has_unparseable_json_line = True
                        break
                    if not _event_has_strictly_zero_billing_fields(parsed_obj):
                        has_non_error_structured_event = True
                        break
                    ev_type = str(parsed_obj.get("type") or "").strip().lower()
                    if ev_type == "system" and parsed_obj.get("model") is not None:
                        if str(parsed_obj.get("subtype") or "").strip().lower() != "init":
                            has_non_error_structured_event = True
                            break
                    is_err_res = ev_type == "result" and parsed_obj.get("is_error") is True
                    is_claude_err_asst = protocol == "claude" and is_claude_api_error_assistant_event(parsed_obj)
                    if protocol == "claude" and (
                        classify_claude_structured_auth_envelope(parsed_obj)
                        or (is_err_res and classify_text(str(parsed_obj.get("result") or "")) in AUTH_FAILURE_CODES)
                    ):
                        claude_auth_envelope_seen = True
                    if not (ev_type in _PRE_INF_ALLOWED_TYPES or is_err_res or is_claude_err_asst):
                        has_non_error_structured_event = True
                        break
                    parsed_dicts.append(parsed_obj)
                else:
                    has_non_error_structured_event = True
                    break
            else:
                if not classify_text(s_ln):
                    has_non_error_structured_event = True
                    break

    if has_unparseable_json_line or has_non_error_structured_event:
        return False, False

    # Validate `num_turns` across EVERY raw event (pre-dedup!)
    for ev_obj in parsed_dicts:
        if not _num_turns_is_valid_for_pre_inf(
            ev_obj, protocol=protocol, claude_auth_envelope_seen=claude_auth_envelope_seen
        ):
            return False, False

    billing_records = list(getattr(decoded, "billing", None) or ())
    for b in billing_records:
        if not _billing_record_is_zero_error(
            b,
            protocol=protocol,
            claude_auth_envelope_seen=claude_auth_envelope_seen,
        ):
            return False, False

    all_billing_errors = bool(billing_records) and all(
        isinstance(b, dict) and b.get("is_error") is True for b in billing_records
    )
    has_non_error_output = bool(
        has_cli_tool
        or has_cli_activity
        or ((bool(getattr(decoded, "output", "")) or has_cli_out) and not (structured and all_billing_errors))
    )
    if has_non_error_output:
        return False, False

    inference_models = set(getattr(decoded, "inference_models", set()) or ())
    init_models = set(getattr(decoded, "init_models", set()) or ())
    all_models = set(getattr(decoded, "models", set()) or ())
    if not inference_models and not init_models and all_models:
        inference_models = set(all_models)

    if inference_models:
        return False, False
    if init_models:
        if protocol == "claude" and claude_auth_envelope_seen:
            return True, True
        return False, False

    return True, False
